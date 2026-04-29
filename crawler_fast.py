"""
Phương án 2: Hybrid - Dùng nodriver lấy cookies (cf_clearance),
rồi dùng curl_cffi (giả lập TLS fingerprint) để gửi request nhanh.

Ưu điểm: 
  - Nhanh hơn nhiều (không cần render JS cho mỗi request)
  - Ít tốn RAM
  - Có thể cào song song

Nhược điểm:
  - Cookie cf_clearance có thời hạn (~15-30 phút), cần refresh
  - Trang nào render bằng JS sẽ không lấy được dữ liệu

Workflow:
  1. Chạy crawler_nodriver.py trước để lấy cookies
  2. Chạy script này để cào nhanh bằng curl_cffi

Cách chạy:
    python crawler_fast.py
"""

import json
import os
import time
from datetime import datetime

from curl_cffi import requests as curl_requests
from bs4 import BeautifulSoup

from config import (
    BASE_URL,
    SOCCER_URL,
    REQUEST_DELAY,
    OUTPUT_DIR,
    COOKIES_FILE,
    PROXY,
)


def load_cookies(filepath=COOKIES_FILE):
    """Load cookies đã lưu từ nodriver (bao gồm cf_clearance)."""
    if not os.path.exists(filepath):
        print(f"[!] File cookies không tồn tại: {filepath}")
        print("[!] Chạy crawler_nodriver.py trước để lấy cookies!")
        return None

    with open(filepath, "r", encoding="utf-8") as f:
        cookies = json.load(f)

    print(f"[✓] Đã load {len(cookies)} cookies")

    # Kiểm tra cf_clearance
    cf_cookie = next((c for c in cookies if c["name"] == "cf_clearance"), None)
    if cf_cookie:
        print(f"[✓] Tìm thấy cf_clearance cookie")
    else:
        print("[!] CẢNH BÁO: Không tìm thấy cf_clearance cookie!")
        print("[!] Có thể cần chạy lại crawler_nodriver.py")

    return cookies


def load_user_agent():
    """Load User-Agent đã lưu."""
    ua_file = os.path.join(OUTPUT_DIR, "user_agent.json")
    if os.path.exists(ua_file):
        with open(ua_file, "r") as f:
            data = json.load(f)
            return data.get("user_agent")
    return None


def create_session(cookies, user_agent=None):
    """Tạo curl_cffi session với cookies và browser impersonation."""
    # Dùng impersonate để giả lập TLS/JA3 fingerprint của Chrome
    session = curl_requests.Session(impersonate="chrome124")

    # Set cookies
    if cookies:
        for cookie in cookies:
            session.cookies.set(
                cookie["name"],
                cookie["value"],
                domain=cookie.get("domain", ".betsapi.com"),
                path=cookie.get("path", "/"),
            )

    # Override User-Agent nếu có (phải khớp với browser đã lấy cookie)
    if user_agent:
        session.headers.update({"User-Agent": user_agent})

    # Thêm headers giống browser thật
    session.headers.update({
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9,vi;q=0.8",
        "Accept-Encoding": "gzip, deflate, br",
        "Connection": "keep-alive",
        "Upgrade-Insecure-Requests": "1",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-User": "?1",
    })

    # Proxy
    if PROXY:
        session.proxies = {"https": PROXY, "http": PROXY}

    return session


def fetch_page(session, url, label=""):
    """Fetch 1 trang và trả về BeautifulSoup object."""
    print(f"[*] Fetching: {url} {f'({label})' if label else ''}")

    try:
        response = session.get(url, timeout=30)

        # Kiểm tra response
        if response.status_code == 403:
            print(f"[!] 403 Forbidden - Cookie cf_clearance có thể hết hạn!")
            print(f"[!] Chạy lại crawler_nodriver.py để lấy cookies mới")
            return None

        if response.status_code != 200:
            print(f"[!] HTTP {response.status_code}")
            return None

        # Kiểm tra có phải trang Cloudflare challenge không
        if "challenge-platform" in response.text or "Just a moment" in response.text:
            print(f"[!] Vẫn bị Cloudflare challenge! Cookie có thể hết hạn.")
            return None

        soup = BeautifulSoup(response.text, "lxml")
        print(f"[✓] OK - {len(response.text)} chars")
        return soup

    except Exception as e:
        print(f"[!] Lỗi: {e}")
        return None


def parse_soccer_data(soup):
    """Parse dữ liệu từ trang Soccer."""
    data = {
        "scraped_at": datetime.now().isoformat(),
        "leagues": [],
        "matches": [],
        "events": [],
    }

    if not soup:
        return data

    # Parse bảng dữ liệu
    tables = soup.find_all("table")
    for table in tables:
        rows = table.find_all("tr")
        for row in rows:
            cells = row.find_all(["td", "th"])
            if cells:
                row_data = {
                    "cells": [cell.get_text(strip=True) for cell in cells],
                    "links": [
                        {"text": a.get_text(strip=True), "href": a.get("href", "")}
                        for a in row.find_all("a", href=True)
                    ]
                }
                data["matches"].append(row_data)

    # Parse links giải đấu
    for link in soup.find_all("a", href=True):
        href = link.get("href", "")
        text = link.get_text(strip=True)
        if text and ("/l/" in href or "/league/" in href):
            full_url = BASE_URL + href if href.startswith("/") else href
            data["leagues"].append({"name": text, "url": full_url})

    # Parse events/matches nếu có
    event_divs = soup.find_all(["div", "tr"], class_=lambda x: x and any(
        k in str(x).lower() for k in ["event", "match", "game", "fixture"]
    ))
    for ev in event_divs:
        event_text = ev.get_text(separator=" | ", strip=True)
        if event_text:
            data["events"].append(event_text)

    return data


def scrape_league_page(session, url, league_name):
    """Cào chi tiết 1 giải đấu."""
    soup = fetch_page(session, url, league_name)
    if not soup:
        return None

    data = {
        "league": league_name,
        "url": url,
        "scraped_at": datetime.now().isoformat(),
        "matches": [],
    }

    # Parse cụ thể hơn cho trang giải đấu
    tables = soup.find_all("table")
    for table in tables:
        rows = table.find_all("tr")
        for row in rows:
            cells = row.find_all(["td", "th"])
            if cells:
                match_info = {
                    "data": [c.get_text(strip=True) for c in cells],
                    "links": [
                        {"text": a.get_text(strip=True), "href": a.get("href", "")}
                        for a in row.find_all("a", href=True)
                    ],
                }
                data["matches"].append(match_info)

    return data


def scrape_match_page(session, url, match_name=""):
    """Cào chi tiết 1 trận đấu (odds, stats, etc.)."""
    soup = fetch_page(session, url, match_name)
    if not soup:
        return None

    data = {
        "match": match_name,
        "url": url,
        "scraped_at": datetime.now().isoformat(),
        "odds": [],
        "stats": [],
        "info": {},
    }

    # Tìm title/thông tin trận
    title = soup.find("h1") or soup.find("h2")
    if title:
        data["info"]["title"] = title.get_text(strip=True)

    # Tìm odds tables
    for table in soup.find_all("table"):
        table_class = " ".join(table.get("class", []))
        rows = table.find_all("tr")
        table_data = []
        for row in rows:
            cells = row.find_all(["td", "th"])
            if cells:
                table_data.append([c.get_text(strip=True) for c in cells])
        if table_data:
            data["odds"].append({
                "class": table_class,
                "rows": table_data,
            })

    return data


def save_results(data, filename):
    """Lưu kết quả."""
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    filepath = os.path.join(OUTPUT_DIR, filename)
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    print(f"[✓] Đã lưu: {filepath}")


def main():
    print("=" * 60)
    print("  BetsAPI Fast Crawler (curl_cffi)")
    print("  Dùng cookies từ nodriver + TLS fingerprint")
    print("=" * 60)

    # 1. Load cookies
    print("\n[1] Load cookies...")
    cookies = load_cookies()
    if not cookies:
        print("\n[!] Không có cookies. Chạy crawler_nodriver.py trước!")
        return

    user_agent = load_user_agent()

    # 2. Tạo session
    print("\n[2] Tạo session curl_cffi...")
    session = create_session(cookies, user_agent)

    # 3. Test - fetch trang chính
    print(f"\n[3] Test fetch: {SOCCER_URL}")
    soup = fetch_page(session, SOCCER_URL, "Soccer Main")

    if not soup:
        print("\n[!] Không fetch được! Nguyên nhân khả dĩ:")
        print("    1. Cookie cf_clearance đã hết hạn (~15-30 phút)")
        print("    2. IP bị Cloudflare block")
        print("    3. Trang yêu cầu JS rendering")
        print("\n[!] Giải pháp: Chạy lại crawler_nodriver.py để lấy cookies mới")
        return

    # 4. Parse dữ liệu
    print("\n[4] Parse dữ liệu...")
    soccer_data = parse_soccer_data(soup)
    save_results(soccer_data, "soccer_fast.json")

    # 5. Cào các giải đấu
    if soccer_data["leagues"]:
        print(f"\n[5] Cào chi tiết giải đấu ({min(10, len(soccer_data['leagues']))} giải)...")
        all_leagues = []
        for i, league in enumerate(soccer_data["leagues"][:10]):
            result = scrape_league_page(session, league["url"], league["name"])
            if result:
                all_leagues.append(result)
            time.sleep(REQUEST_DELAY)

        save_results(all_leagues, "leagues_fast.json")

    # 6. Tổng kết
    print("\n" + "=" * 60)
    print("  KẾT QUẢ")
    print("=" * 60)
    print(f"  Leagues: {len(soccer_data['leagues'])}")
    print(f"  Matches: {len(soccer_data['matches'])}")
    print(f"  Events:  {len(soccer_data['events'])}")
    print(f"  Output:  {OUTPUT_DIR}/")
    print("=" * 60)


if __name__ == "__main__":
    main()
