"""
BetsAPI Soccer Crawler - Cào trận đấu thật + events chi tiết

Workflow:
  1. Mở https://betsapi.com/cip/soccer
  2. Lấy danh sách trận từ table#tbl_inplay
  3. Lọc bỏ Esoccer (chỉ lấy trận thật)
  4. Vào từng trận, cào events (corners, goals, halftime...)
  5. Lưu kết quả

Cách chạy:
    python crawler_nodriver.py
"""

import asyncio
import json
import os
import re
from datetime import datetime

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


def parse_inplay_table(html):
    """Parse table#tbl_inplay, lọc bỏ esoccer."""
    soup = BeautifulSoup(html, "lxml")
    table = soup.find("table", id="tbl_inplay")

    if not table:
        print("[!] Không tìm thấy table#tbl_inplay!")
        # Thử tìm bảng khác
        tables = soup.find_all("table")
        print(f"[*] Tìm thấy {len(tables)} bảng khác")
        for t in tables:
            tid = t.get("id", "")
            tcls = " ".join(t.get("class", []))
            print(f"    - id='{tid}' class='{tcls}'")
        return []

    matches = []
    rows = table.find_all("tr")
    print(f"[*] Table có {len(rows)} rows")

    for row in rows:
        cells = row.find_all("td")
        if len(cells) < 5:
            continue

        # Lấy thông tin từ các cell
        league_cell = cells[0]
        time_cell = cells[1]
        home_cell = cells[2]
        score_cell = cells[3]
        away_cell = cells[4]

        league_name = league_cell.get_text(strip=True)

        # Bỏ qua esoccer
        if is_esoccer(league_name):
            continue

        # Lấy link trận đấu từ score cell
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

        # Lấy odds nếu có (cells 5, 6, 7)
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

    # Tìm ul.list-group.list-group-flush
    event_lists = soup.find_all("ul", class_="list-group")

    for ul in event_lists:
        items = ul.find_all("li", class_="list-group-item")
        for li in items:
            text = li.get_text(strip=True)
            if not text:
                continue

            # Xác định side (home/away/neutral)
            classes = li.get("class", [])
            if "bl-home" in classes:
                side = "home"
            elif "bl-away" in classes:
                side = "away"
            else:
                side = "neutral"

            # Xác định event type từ icon
            img = li.find("img")
            icon = ""
            if img:
                src = img.get("src", "")
                # Extract icon type: ev/1.svg = corner, ev/2.svg = goal, etc.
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

            # Parse thời gian và nội dung
            minute = ""
            event_text = text
            time_match = re.match(r"(\d+)'?\s*[-–]\s*(.*)", text)
            if time_match:
                minute = time_match.group(1)
                event_text = time_match.group(2).strip()

            # Parse event chi tiết
            event = {
                "raw": text,
                "side": side,
                "minute": minute,
                "type": icon,
                "detail": event_text,
            }

            # Phân tích thêm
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

    # Title
    h1 = soup.find("h1")
    if h1:
        info["title"] = h1.get_text(strip=True)

    # Tìm thêm thông tin thống kê nếu có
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
    print("=" * 60)
    print("  BetsAPI Soccer Crawler - Real Matches + Events")
    print("  URL: " + SOCCER_URL)
    print("  Bỏ qua: Esoccer")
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

    # === BƯỚC 3: Lấy danh sách trận từ tbl_inplay ===
    print("\n[3] Đọc bảng trận đấu in-play...")
    html = await page.get_content()

    matches = parse_inplay_table(html)
    print(f"[✓] Tìm thấy {len(matches)} trận thật (đã lọc bỏ Esoccer)")

    if not matches:
        print("[!] Không tìm thấy trận nào. Lưu HTML raw để debug...")
        save_json({"html": html[:100000]}, "debug_raw_html.json")
        browser.stop()
        return

    # Hiển thị danh sách trận
    print("\n" + "-" * 60)
    for i, m in enumerate(matches):
        print(f"  {i+1}. [{m['league']}] {m['home']} {m['score']} {m['away']} ({m['time']})")
    print("-" * 60)

    # Lưu danh sách trận
    save_json(matches, "matches_inplay.json")

    # === BƯỚC 4: Vào từng trận lấy events ===
    print(f"\n[4] Cào chi tiết events cho {len(matches)} trận...")

    results = []

    for i, match in enumerate(matches):
        if not match["match_url"]:
            print(f"\n  [{i+1}/{len(matches)}] {match['home']} vs {match['away']} - SKIP (no URL)")
            continue

        print(f"\n  [{i+1}/{len(matches)}] {match['home']} vs {match['away']}...")

        try:
            # Navigate đến trang trận
            page = await browser.get(match["match_url"])
            await asyncio.sleep(PAGE_LOAD_WAIT)

            # Lấy HTML
            match_html = await page.get_content()

            # Parse events
            events = parse_match_events(match_html)
            match_info = parse_match_info(match_html)

            result = {
                **match,
                "info": match_info,
                "events": events,
                "events_count": len(events),
                "scraped_at": datetime.now().isoformat(),
            }

            # Tóm tắt events
            corners = [e for e in events if e.get("category") == "corner"]
            goals = [e for e in events if e.get("category") == "goal"]
            cards = [e for e in events if e.get("category") in ("card", "red_card")]

            print(f"       Events: {len(events)} | Goals: {len(goals)} | Corners: {len(corners)} | Cards: {len(cards)}")

            # In ra vài events đầu
            for ev in events[:3]:
                print(f"       → {ev['raw']}")
            if len(events) > 3:
                print(f"       → ... và {len(events) - 3} events khác")

            results.append(result)

        except Exception as e:
            print(f"       [!] Lỗi: {e}")
            results.append({**match, "error": str(e), "events": []})

        # Delay giữa các request
        await asyncio.sleep(REQUEST_DELAY)

    # === BƯỚC 5: Lưu kết quả ===
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"matches_events_{timestamp}.json"
    save_json(results, filename)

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

    # === TỔNG KẾT ===
    total_events = sum(r.get("events_count", 0) for r in results)
    total_goals = sum(
        len([e for e in r.get("events", []) if e.get("category") == "goal"])
        for r in results
    )
    total_corners = sum(
        len([e for e in r.get("events", []) if e.get("category") == "corner"])
        for r in results
    )

    print("\n" + "=" * 60)
    print("  KẾT QUẢ TỔNG HỢP")
    print("=" * 60)
    print(f"  Trận đấu thật  : {len(matches)}")
    print(f"  Trận đã cào    : {len(results)}")
    print(f"  Tổng events    : {total_events}")
    print(f"  Tổng goals     : {total_goals}")
    print(f"  Tổng corners   : {total_corners}")
    print(f"  Output file    : output/{filename}")
    print("=" * 60)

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
