"""
BetsAPI Soccer Crawler - Tìm và cào 1 trận theo tên đội

Workflow:
  1. Nhận tên đội từ CLI hoặc input
  2. Mở https://betsapi.com/cip/soccer
  3. Lấy danh sách trận từ table#tbl_inplay
  4. Tìm trận khớp tên đội (fuzzy matching)
  5. Hiển thị kết quả tìm, cho user chọn
  6. Vào trận được chọn, cào events chi tiết
  7. Lưu kết quả

Cách chạy:
    python crawler_single.py "Leganes"
    python crawler_single.py "Real Madrid"
    python crawler_single.py              (sẽ hỏi nhập tên đội)
"""

import asyncio
import json
import os
import re
import sys
from datetime import datetime
from difflib import SequenceMatcher

import nodriver as uc
from bs4 import BeautifulSoup

from config import (
    BASE_URL,
    SOCCER_URL,
    PAGE_LOAD_WAIT,
    REQUEST_DELAY,
    HEADLESS,
    BROWSER_ARGS,
    OUTPUT_DIR,
    COOKIES_FILE,
    PROXY,
)


def save_json(data, filename):
    """Lưu kết quả ra file JSON."""
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    filepath = os.path.join(OUTPUT_DIR, filename)
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    print(f"[✓] Đã lưu: {filepath}")
    return filepath


def is_esoccer(league_name):
    """Kiểm tra xem league có phải Esoccer không."""
    esoccer_keywords = ["esoccer", "e-soccer", "e soccer", "efootball", "e-football"]
    return any(kw in league_name.lower() for kw in esoccer_keywords)


def clean_team_name(name):
    """Loại bỏ ranking prefix/suffix như [17], (W), U20 để so sánh tốt hơn."""
    # Bỏ [số] ở đầu hoặc cuối
    cleaned = re.sub(r"\[\d+\]", "", name).strip()
    return cleaned


def normalize_for_search(text):
    """Chuẩn hóa text để tìm kiếm: lowercase, bỏ dấu, bỏ ký tự đặc biệt."""
    text = text.lower().strip()
    # Bỏ các ký tự đặc biệt
    text = re.sub(r"[^\w\s]", "", text)
    # Bỏ khoảng trắng thừa
    text = re.sub(r"\s+", " ", text)
    return text


def fuzzy_match(search_term, team_name, threshold=0.4):
    """So sánh fuzzy giữa search_term và team_name.
    
    Returns:
        float: Điểm khớp từ 0.0 đến 1.0
    """
    search_norm = normalize_for_search(search_term)
    team_norm = normalize_for_search(clean_team_name(team_name))
    
    # Exact substring match → điểm cao nhất
    if search_norm in team_norm:
        return 1.0
    if team_norm in search_norm:
        return 0.95
    
    # Từng từ trong search có trong team name?
    search_words = search_norm.split()
    team_words = team_norm.split()
    
    if search_words:
        word_matches = sum(
            1 for sw in search_words
            if any(sw in tw or tw in sw for tw in team_words)
        )
        word_score = word_matches / len(search_words)
        if word_score >= 0.5:
            return 0.7 + (word_score * 0.25)
    
    # SequenceMatcher fallback
    ratio = SequenceMatcher(None, search_norm, team_norm).ratio()
    return ratio


def find_matching_matches(matches, search_term):
    """Tìm các trận khớp với tên đội.
    
    Returns:
        list of (match, score, matched_side) sorted by score desc
    """
    results = []
    
    for match in matches:
        home_score = fuzzy_match(search_term, match["home"])
        away_score = fuzzy_match(search_term, match["away"])
        
        best_score = max(home_score, away_score)
        matched_side = "home" if home_score >= away_score else "away"
        
        if best_score >= 0.4:  # Ngưỡng tối thiểu
            results.append((match, best_score, matched_side))
    
    # Sắp xếp theo điểm giảm dần
    results.sort(key=lambda x: x[1], reverse=True)
    return results


def parse_inplay_table(html):
    """Parse table#tbl_inplay, lọc bỏ esoccer."""
    soup = BeautifulSoup(html, "lxml")
    table = soup.find("table", id="tbl_inplay")

    if not table:
        print("[!] Không tìm thấy table#tbl_inplay!")
        tables = soup.find_all("table")
        print(f"[*] Tìm thấy {len(tables)} bảng khác")
        for t in tables:
            tid = t.get("id", "")
            tcls = " ".join(t.get("class", []))
            print(f"    - id='{tid}' class='{tcls}'")
        return []

    matches = []
    rows = table.find_all("tr")

    for row in rows:
        cells = row.find_all("td")
        if len(cells) < 5:
            continue

        league_cell = cells[0]
        time_cell = cells[1]
        home_cell = cells[2]
        score_cell = cells[3]
        away_cell = cells[4]

        league_name = league_cell.get_text(strip=True)

        if is_esoccer(league_name):
            continue

        score_link = score_cell.find("a", href=True)
        match_url = ""
        if score_link:
            href = score_link.get("href", "")
            match_url = BASE_URL + href if href.startswith("/") else href

        match = {
            "league": league_name,
            "time": time_cell.get_text(strip=True),
            "home": home_cell.get_text(strip=True),
            "score": score_cell.get_text(strip=True),
            "away": away_cell.get_text(strip=True),
            "match_url": match_url,
            "odds": {},
        }

        if len(cells) > 5:
            match["odds"]["1"] = cells[5].get_text(strip=True)
        if len(cells) > 6:
            match["odds"]["X"] = cells[6].get_text(strip=True)
        if len(cells) > 7:
            match["odds"]["2"] = cells[7].get_text(strip=True)

        matches.append(match)

    return matches


def parse_match_events(html):
    """Parse events từ trang chi tiết trận đấu."""
    soup = BeautifulSoup(html, "lxml")
    events = []

    event_lists = soup.find_all("ul", class_="list-group")

    for ul in event_lists:
        items = ul.find_all("li", class_="list-group-item")
        for li in items:
            text = li.get_text(strip=True)
            if not text:
                continue

            classes = li.get("class", [])
            if "bl-home" in classes:
                side = "home"
            elif "bl-away" in classes:
                side = "away"
            else:
                side = "neutral"

            img = li.find("img")
            icon = ""
            if img:
                src = img.get("src", "")
                icon_match = re.search(r"ev/(\d+)\.svg", src)
                if icon_match:
                    icon_num = icon_match.group(1)
                    icon_map = {
                        "1": "corner",
                        "2": "goal",
                        "3": "yellow_card",
                        "4": "red_card",
                        "5": "substitution",
                        "6": "penalty",
                        "7": "own_goal",
                    }
                    icon = icon_map.get(icon_num, f"event_{icon_num}")

            minute = ""
            event_text = text
            time_match = re.match(r"(\d+)'?\s*[-–]\s*(.*)", text)
            if time_match:
                minute = time_match.group(1)
                event_text = time_match.group(2).strip()

            event = {
                "raw": text,
                "side": side,
                "minute": minute,
                "type": icon,
                "detail": event_text,
            }

            text_lower = text.lower()
            if "corner" in text_lower:
                event["category"] = "corner"
            elif "goal" in text_lower:
                event["category"] = "goal"
            elif "yellow" in text_lower or "card" in text_lower:
                event["category"] = "card"
            elif "red" in text_lower:
                event["category"] = "red_card"
            elif "half" in text_lower:
                event["category"] = "halftime"
            elif "substitution" in text_lower or "sub" in text_lower:
                event["category"] = "substitution"
            elif "penalty" in text_lower:
                event["category"] = "penalty"
            elif "score" in text_lower:
                event["category"] = "score"
            else:
                event["category"] = "other"

            events.append(event)

    return events


def parse_match_info(html):
    """Parse thông tin thêm từ trang chi tiết trận đấu."""
    soup = BeautifulSoup(html, "lxml")
    info = {}

    h1 = soup.find("h1")
    if h1:
        info["title"] = h1.get_text(strip=True)

    stats_tables = soup.find_all("table")
    for table in stats_tables:
        table_id = table.get("id", "")
        if "stat" in table_id.lower() or "stat" in " ".join(table.get("class", [])).lower():
            rows = table.find_all("tr")
            stats = []
            for row in rows:
                cells = row.find_all(["td", "th"])
                if cells:
                    stats.append([c.get_text(strip=True) for c in cells])
            if stats:
                info["stats"] = stats

    return info


async def main():
    # === Lấy tên đội từ argument hoặc input ===
    if len(sys.argv) > 1:
        search_team = " ".join(sys.argv[1:])
    else:
        search_team = input("🔍 Nhập tên đội cần tìm: ").strip()

    if not search_team:
        print("[!] Chưa nhập tên đội!")
        return

    print("=" * 60)
    print("  BetsAPI Soccer Crawler - Tìm 1 Trận Theo Tên Đội")
    print(f"  🔍 Tìm kiếm: \"{search_team}\"")
    print(f"  URL: {SOCCER_URL}")
    print("=" * 60)

    # === BƯỚC 1: Mở trình duyệt ===
    print("\n[1] Đang mở trình duyệt Chrome...")
    config = uc.Config()
    config.headless = HEADLESS
    for arg in BROWSER_ARGS:
        config.add_argument(arg)
    if PROXY:
        config.add_argument(f"--proxy-server={PROXY}")

    browser = await uc.start(config=config)
    page = await browser.get(SOCCER_URL)

    # === BƯỚC 2: Chờ bypass Cloudflare ===
    print("\n[2] Chờ Cloudflare...")
    print("    → Nếu thấy 'Verify you are human', hãy CLICK checkbox trong browser")

    max_wait = 60
    bypassed = False

    for i in range(max_wait):
        await asyncio.sleep(1)
        try:
            title = await page.evaluate("document.title")
            title_str = str(title) if title else ""
            cf_titles = ["just a moment", "attention required", "checking"]
            if title_str and not any(cf in title_str.lower() for cf in cf_titles):
                print(f"[✓] Cloudflare bypassed! Title: {title_str}")
                bypassed = True
                break
        except Exception:
            pass
        if i % 5 == 0:
            print(f"    Đang chờ... ({i}/{max_wait}s)")

    if not bypassed:
        print("[!] Timeout - tiếp tục thử...")

    await asyncio.sleep(PAGE_LOAD_WAIT)

    # === BƯỚC 3: Lấy danh sách trận ===
    print("\n[3] Đọc bảng trận đấu in-play...")
    html = await page.get_content()

    matches = parse_inplay_table(html)
    print(f"[✓] Tìm thấy {len(matches)} trận thật (đã lọc bỏ Esoccer)")

    if not matches:
        print("[!] Không tìm thấy trận nào. Lưu HTML raw để debug...")
        save_json({"html": html[:100000]}, "debug_raw_html.json")
        browser.stop()
        return

    # === BƯỚC 4: Tìm trận khớp tên đội ===
    print(f"\n[4] Tìm trận khớp với \"{search_team}\"...")
    found = find_matching_matches(matches, search_team)

    if not found:
        print(f"\n[!] Không tìm thấy trận nào khớp với \"{search_team}\"")
        print("\n📋 Danh sách tất cả trận đang diễn ra:")
        print("-" * 70)
        for i, m in enumerate(matches):
            print(f"  {i+1:2}. [{m['league']}] {m['home']} {m['score']} {m['away']} ({m['time']})")
        print("-" * 70)
        
        # Cho user thử lại hoặc chọn số
        retry = input("\n🔍 Nhập tên đội khác, hoặc số thứ tự trận, hoặc 'q' để thoát: ").strip()
        if retry.lower() == 'q':
            browser.stop()
            return
        
        if retry.isdigit():
            idx = int(retry) - 1
            if 0 <= idx < len(matches):
                found = [(matches[idx], 1.0, "manual")]
            else:
                print("[!] Số không hợp lệ!")
                browser.stop()
                return
        else:
            found = find_matching_matches(matches, retry)
            if not found:
                print(f"[!] Vẫn không tìm thấy trận khớp với \"{retry}\"")
                browser.stop()
                return

    # Hiển thị kết quả tìm kiếm
    print(f"\n🎯 Tìm thấy {len(found)} trận khớp:")
    print("-" * 70)
    for i, (m, score, side) in enumerate(found):
        match_indicator = "★" if score >= 0.7 else "☆"
        side_label = f"({side})" if side != "manual" else "(chọn)"
        score_pct = f"{score*100:.0f}%"
        print(f"  {i+1}. {match_indicator} [{score_pct}] [{m['league']}]")
        print(f"     {m['home']} {m['score']} {m['away']} ({m['time']}) {side_label}")
    print("-" * 70)

    # Chọn trận
    if len(found) == 1:
        selected_match = found[0][0]
        print(f"\n[✓] Tự động chọn trận duy nhất: {selected_match['home']} vs {selected_match['away']}")
    else:
        choice = input(f"\nChọn trận (1-{len(found)}, Enter = 1): ").strip()
        if not choice:
            choice = "1"
        if not choice.isdigit() or int(choice) < 1 or int(choice) > len(found):
            print("[!] Lựa chọn không hợp lệ!")
            browser.stop()
            return
        selected_match = found[int(choice) - 1][0]

    # === BƯỚC 5: Cào chi tiết trận đã chọn ===
    print(f"\n[5] Cào chi tiết trận: {selected_match['home']} vs {selected_match['away']}...")

    if not selected_match["match_url"]:
        print("[!] Trận này không có URL chi tiết!")
        browser.stop()
        return

    try:
        page = await browser.get(selected_match["match_url"])
        await asyncio.sleep(PAGE_LOAD_WAIT)

        match_html = await page.get_content()

        events = parse_match_events(match_html)
        match_info = parse_match_info(match_html)

        result = {
            **selected_match,
            "search_term": search_team,
            "info": match_info,
            "events": events,
            "events_count": len(events),
            "scraped_at": datetime.now().isoformat(),
        }

        # Tóm tắt
        corners = [e for e in events if e.get("category") == "corner"]
        goals = [e for e in events if e.get("category") == "goal"]
        cards = [e for e in events if e.get("category") in ("card", "red_card")]
        subs = [e for e in events if e.get("category") == "substitution"]

        print(f"\n{'=' * 60}")
        print(f"  📊 KẾT QUẢ CHI TIẾT")
        print(f"{'=' * 60}")
        print(f"  🏟  Trận: {selected_match['home']} vs {selected_match['away']}")
        print(f"  🏆 Giải: {selected_match['league']}")
        print(f"  ⏱  Thời gian: {selected_match['time']}")
        print(f"  📋 Tỉ số: {selected_match['score']}")
        print(f"  📊 Odds: 1={selected_match['odds'].get('1', 'N/A')} | X={selected_match['odds'].get('X', 'N/A')} | 2={selected_match['odds'].get('2', 'N/A')}")
        print(f"{'─' * 60}")
        print(f"  📈 THỐNG KÊ EVENTS:")
        print(f"     Tổng events : {len(events)}")
        print(f"     ⚽ Goals    : {len(goals)}")
        print(f"     🚩 Corners  : {len(corners)}")
        print(f"     🟨 Cards    : {len(cards)}")
        print(f"     🔄 Subs     : {len(subs)}")
        print(f"{'─' * 60}")

        if events:
            print(f"  📝 DANH SÁCH EVENTS:")
            for ev in events:
                side_icon = "🏠" if ev["side"] == "home" else ("✈️" if ev["side"] == "away" else "⚪")
                cat_icon = {
                    "corner": "🚩", "goal": "⚽", "card": "🟨",
                    "red_card": "🟥", "substitution": "🔄",
                    "penalty": "⚠️", "halftime": "⏸", "score": "📋",
                }.get(ev.get("category", ""), "•")
                minute_str = f"{ev['minute']}'" if ev["minute"] else "  "
                print(f"     {side_icon} {minute_str:>4} {cat_icon} {ev['detail'] or ev['raw']}")
        
        print(f"{'=' * 60}")

        # Lưu kết quả
        # Tạo filename an toàn từ tên đội
        safe_name = re.sub(r"[^\w\s-]", "", f"{selected_match['home']}_vs_{selected_match['away']}")
        safe_name = re.sub(r"\s+", "_", safe_name).strip("_")[:60]
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"match_{safe_name}_{timestamp}.json"
        save_json(result, filename)

    except Exception as e:
        print(f"[!] Lỗi khi cào chi tiết: {e}")
        import traceback
        traceback.print_exc()

    # Lưu cookies
    try:
        cookie_str = await page.evaluate("document.cookie")
        cookie_str = str(cookie_str) if cookie_str else ""
        cookies = []
        if cookie_str and cookie_str != "None":
            for pair in cookie_str.split(";"):
                pair = pair.strip()
                if "=" in pair:
                    name, value = pair.split("=", 1)
                    cookies.append({
                        "name": name.strip(),
                        "value": value.strip(),
                        "domain": ".betsapi.com",
                        "path": "/",
                    })
        with open(COOKIES_FILE, "w", encoding="utf-8") as f:
            json.dump(cookies, f, indent=2, ensure_ascii=False)
    except Exception:
        pass

    # Giữ browser mở
    print("\n[*] Nhấn Ctrl+C để đóng trình duyệt...")
    try:
        await asyncio.sleep(3600)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        browser.stop()


if __name__ == "__main__":
    uc.loop().run_until_complete(main())
