"""
Phương án 3: Scheduler - Tự động cào định kỳ.
Chạy nodriver để refresh cookies, rồi dùng curl_cffi cào nhanh.

Cách chạy:
    python crawler_scheduler.py
    python crawler_scheduler.py --interval 1800    # Cào mỗi 30 phút
    python crawler_scheduler.py --once              # Chạy 1 lần
"""

import asyncio
import argparse
import json
import os
import time
import sys
from datetime import datetime

import nodriver as uc
from curl_cffi import requests as curl_requests
from bs4 import BeautifulSoup

from config import (
    BASE_URL,
    SOCCER_URL,
    CLOUDFLARE_WAIT,
    PAGE_LOAD_WAIT,
    REQUEST_DELAY,
    HEADLESS,
    BROWSER_ARGS,
    OUTPUT_DIR,
    COOKIES_FILE,
    PROXY,
)


class BetsAPICrawler:
    """Crawler class kết hợp nodriver + curl_cffi."""

    def __init__(self):
        self.cookies = []
        self.user_agent = None
        self.session = None
        self.cookie_age = None

    async def refresh_cookies(self):
        """Mở browser, bypass CF, lấy cookies mới."""
        print("\n[COOKIE] Đang refresh cookies bằng nodriver...")

        browser_config = uc.Config()
        browser_config.headless = HEADLESS
        for arg in BROWSER_ARGS:
            browser_config.add_argument(arg)
        if PROXY:
            browser_config.add_argument(f"--proxy-server={PROXY}")

        browser = await uc.start(config=browser_config)

        try:
            page = await browser.get(SOCCER_URL)

            # Chờ bypass Cloudflare
            for i in range(CLOUDFLARE_WAIT):
                await page.sleep(1)
                content = await page.get_content()

                cf_indicators = [
                    "Checking your browser", "Just a moment",
                    "Verify you are human", "cf-challenge",
                ]
                if not any(ind in content for ind in cf_indicators):
                    print(f"[COOKIE] Bypass CF thành công sau {i+1}s")
                    break

                try:
                    await page.verify_cf()
                except Exception:
                    pass

            await page.sleep(PAGE_LOAD_WAIT)

            # Lấy cookies
            raw_cookies = await page.send(uc.cdp.network.get_cookies())
            self.cookies = []
            for c in raw_cookies:
                self.cookies.append({
                    "name": c.name,
                    "value": c.value,
                    "domain": c.domain,
                    "path": c.path,
                })

            # Lấy User-Agent
            self.user_agent = await page.evaluate("navigator.userAgent")

            # Lưu cookies
            with open(COOKIES_FILE, "w") as f:
                json.dump(self.cookies, f, indent=2)

            self.cookie_age = time.time()
            print(f"[COOKIE] Đã refresh {len(self.cookies)} cookies")

        finally:
            browser.stop()

    def create_session(self):
        """Tạo curl_cffi session mới."""
        self.session = curl_requests.Session(impersonate="chrome124")

        for cookie in self.cookies:
            self.session.cookies.set(
                cookie["name"], cookie["value"],
                domain=cookie.get("domain", ".betsapi.com"),
            )

        if self.user_agent:
            self.session.headers["User-Agent"] = self.user_agent

        self.session.headers.update({
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        })

        if PROXY:
            self.session.proxies = {"https": PROXY, "http": PROXY}

    def cookies_expired(self, max_age=900):
        """Kiểm tra cookies đã hết hạn chưa (default 15 phút)."""
        if not self.cookie_age:
            return True
        return (time.time() - self.cookie_age) > max_age

    def fetch(self, url, label=""):
        """Fetch 1 URL."""
        try:
            resp = self.session.get(url, timeout=30)
            if resp.status_code == 403 or "challenge-platform" in resp.text:
                print(f"[!] CF blocked: {label}")
                return None
            if resp.status_code != 200:
                print(f"[!] HTTP {resp.status_code}: {label}")
                return None
            return BeautifulSoup(resp.text, "lxml")
        except Exception as e:
            print(f"[!] Error: {e}")
            return None

    def parse_soccer(self, soup):
        """Parse trang soccer chính."""
        data = {
            "timestamp": datetime.now().isoformat(),
            "leagues": [],
            "matches": [],
        }

        if not soup:
            return data

        # Tables
        for table in soup.find_all("table"):
            for row in table.find_all("tr"):
                cells = row.find_all(["td", "th"])
                if cells:
                    data["matches"].append({
                        "cells": [c.get_text(strip=True) for c in cells],
                        "links": [
                            {"text": a.get_text(strip=True), "href": a.get("href", "")}
                            for a in row.find_all("a", href=True)
                        ],
                    })

        # League links
        for a in soup.find_all("a", href=True):
            href = a.get("href", "")
            text = a.get_text(strip=True)
            if text and ("/l/" in href or "/league/" in href):
                data["leagues"].append({
                    "name": text,
                    "url": BASE_URL + href if href.startswith("/") else href,
                })

        return data

    async def run_cycle(self):
        """Chạy 1 chu kỳ cào."""
        cycle_start = datetime.now()
        print(f"\n{'='*60}")
        print(f"  CYCLE bắt đầu: {cycle_start.strftime('%Y-%m-%d %H:%M:%S')}")
        print(f"{'='*60}")

        # Refresh cookies nếu cần
        if self.cookies_expired():
            await self.refresh_cookies()
            self.create_session()

        # Cào trang chính
        soup = self.fetch(SOCCER_URL, "Soccer main")
        if not soup:
            print("[!] Fetch thất bại - thử refresh cookies...")
            await self.refresh_cookies()
            self.create_session()
            soup = self.fetch(SOCCER_URL, "Soccer main (retry)")

        if not soup:
            print("[!!!] Vẫn thất bại! Bỏ qua cycle này.")
            return

        data = self.parse_soccer(soup)

        # Cào chi tiết leagues
        league_details = []
        for league in data["leagues"][:5]:
            detail_soup = self.fetch(league["url"], league["name"])
            if detail_soup:
                league_details.append({
                    "name": league["name"],
                    "url": league["url"],
                    "html_len": len(str(detail_soup)),
                    "tables": len(detail_soup.find_all("table")),
                })
            time.sleep(REQUEST_DELAY)

        # Lưu kết quả
        os.makedirs(OUTPUT_DIR, exist_ok=True)
        timestamp = cycle_start.strftime("%Y%m%d_%H%M%S")

        result = {
            "cycle_start": cycle_start.isoformat(),
            "cycle_end": datetime.now().isoformat(),
            "soccer": data,
            "league_details": league_details,
        }

        filename = f"cycle_{timestamp}.json"
        filepath = os.path.join(OUTPUT_DIR, filename)
        with open(filepath, "w", encoding="utf-8") as f:
            json.dump(result, f, indent=2, ensure_ascii=False)

        print(f"\n[✓] Cycle hoàn thành!")
        print(f"    Leagues: {len(data['leagues'])}")
        print(f"    Matches: {len(data['matches'])}")
        print(f"    Details: {len(league_details)}")
        print(f"    File: {filepath}")


async def main():
    parser = argparse.ArgumentParser(description="BetsAPI Scheduler Crawler")
    parser.add_argument("--interval", type=int, default=1800,
                        help="Khoảng thời gian giữa các lần cào (giây, default=1800)")
    parser.add_argument("--once", action="store_true",
                        help="Chỉ chạy 1 lần")
    args = parser.parse_args()

    crawler = BetsAPICrawler()

    if args.once:
        await crawler.run_cycle()
    else:
        print(f"[*] Chạy liên tục, interval = {args.interval}s")
        print(f"[*] Nhấn Ctrl+C để dừng")
        while True:
            try:
                await crawler.run_cycle()
                print(f"\n[*] Chờ {args.interval}s cho cycle tiếp theo...")
                await asyncio.sleep(args.interval)
            except KeyboardInterrupt:
                print("\n[*] Dừng bởi người dùng.")
                break
            except Exception as e:
                print(f"\n[!] Lỗi cycle: {e}")
                print(f"[*] Thử lại sau {args.interval}s...")
                await asyncio.sleep(args.interval)


if __name__ == "__main__":
    asyncio.run(main())
