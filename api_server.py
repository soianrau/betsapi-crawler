"""
BetsAPI Soccer Crawler - API Server

API nhận tên đội, tự tìm trận khớp nhất (>80%), cào events chi tiết.

Endpoints:
    POST /api/match                     → Tìm và cào 1 trận theo tên đội (JSON body)
    GET  /api/matches                   → Danh sách trận đang diễn ra
    GET  /api/health                    → Health check
    POST /api/browser/restart           → Restart browser session

Cách chạy:
    uvicorn api_server:app --host 0.0.0.0 --port 8000
"""

import asyncio
import json
import os
import re
import logging
from datetime import datetime
from difflib import SequenceMatcher
from contextlib import asynccontextmanager

import nodriver as uc
from bs4 import BeautifulSoup
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from config import (
    BASE_URL,
    SOCCER_URL,
    PAGE_LOAD_WAIT,
    BROWSER_ARGS,
    OUTPUT_DIR,
    COOKIES_FILE,
    PROXY,
)

# === Logging ===
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("betsapi")


# === Browser Manager ===
class BrowserManager:
    """Quản lý browser session dùng chung cho tất cả request."""

    def __init__(self):
        self.browser = None
        self.page = None
        self.is_ready = False
        self._lock = asyncio.Lock()
        self._cf_bypassed = False

    async def start(self):
        """Khởi động browser và bypass Cloudflare."""
        async with self._lock:
            if self.is_ready:
                return

            logger.info("🚀 Đang khởi động browser...")
            config = uc.Config()
            # Trên server Ubuntu, chạy headless
            config.headless = os.environ.get("HEADLESS", "true").lower() == "true"
            for arg in BROWSER_ARGS:
                config.add_argument(arg)
            # Thêm args cho server
            config.add_argument("--no-sandbox")
            config.add_argument("--disable-dev-shm-usage")
            config.add_argument("--disable-gpu")
            if PROXY:
                config.add_argument(f"--proxy-server={PROXY}")

            self.browser = await uc.start(config=config)
            self.page = await self.browser.get(SOCCER_URL)

            # Chờ bypass Cloudflare
            logger.info("⏳ Chờ Cloudflare bypass...")
            max_wait = 120
            for i in range(max_wait):
                await asyncio.sleep(1)
                try:
                    title = await self.page.evaluate("document.title")
                    title_str = str(title) if title else ""
                    cf_titles = ["just a moment", "attention required", "checking"]
                    if title_str and not any(cf in title_str.lower() for cf in cf_titles):
                        logger.info(f"✅ Cloudflare bypassed! Title: {title_str}")
                        self._cf_bypassed = True
                        break
                except Exception:
                    pass
                if i % 10 == 0:
                    logger.info(f"   Đang chờ CF... ({i}/{max_wait}s)")

            if not self._cf_bypassed:
                logger.warning("⚠️ Cloudflare chưa bypass, tiếp tục...")

            await asyncio.sleep(PAGE_LOAD_WAIT)
            self.is_ready = True
            logger.info("✅ Browser sẵn sàng!")

    async def stop(self):
        """Tắt browser."""
        async with self._lock:
            if self.browser:
                try:
                    self.browser.stop()
                except Exception:
                    pass
                self.browser = None
                self.page = None
                self.is_ready = False
                self._cf_bypassed = False
                logger.info("🛑 Browser đã tắt")

    async def restart(self):
        """Restart browser."""
        await self.stop()
        await self.start()

    async def get_page_content(self, url: str) -> str:
        """Navigate tới URL và lấy HTML content."""
        async with self._lock:
            if not self.is_ready:
                raise RuntimeError("Browser chưa sẵn sàng")
            self.page = await self.browser.get(url)
            await asyncio.sleep(PAGE_LOAD_WAIT)
            html = await self.page.get_content()
            return html


# Singleton browser manager
browser_mgr = BrowserManager()


# === Helper functions ===
def clean_team_name(name: str) -> str:
    """Loại bỏ ranking prefix/suffix như [17], (W), U20."""
    return re.sub(r"\[\d+\]", "", name).strip()


def normalize_for_search(text: str) -> str:
    """Chuẩn hóa text để tìm kiếm."""
    text = text.lower().strip()
    text = re.sub(r"[^\w\s]", "", text)
    text = re.sub(r"\s+", " ", text)
    return text


def fuzzy_match(search_term: str, team_name: str) -> float:
    """So sánh fuzzy, trả về điểm 0.0 - 1.0."""
    search_norm = normalize_for_search(search_term)
    team_norm = normalize_for_search(clean_team_name(team_name))

    if search_norm in team_norm:
        return 1.0
    if team_norm in search_norm:
        return 0.95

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

    return SequenceMatcher(None, search_norm, team_norm).ratio()


def is_esoccer(league_name: str) -> bool:
    esoccer_keywords = ["esoccer", "e-soccer", "e soccer", "efootball", "e-football"]
    return any(kw in league_name.lower() for kw in esoccer_keywords)


def parse_inplay_table(html: str) -> list[dict]:
    """Parse table#tbl_inplay, lọc bỏ esoccer."""
    soup = BeautifulSoup(html, "lxml")
    table = soup.find("table", id="tbl_inplay")

    if not table:
        logger.warning("Không tìm thấy table#tbl_inplay")
        return []

    matches = []
    rows = table.find_all("tr")

    for row in rows:
        cells = row.find_all("td")
        if len(cells) < 5:
            continue

        league_name = cells[0].get_text(strip=True)
        if is_esoccer(league_name):
            continue

        score_link = cells[3].find("a", href=True)
        match_url = ""
        if score_link:
            href = score_link.get("href", "")
            match_url = BASE_URL + href if href.startswith("/") else href

        match = {
            "league": league_name,
            "time": cells[1].get_text(strip=True),
            "home": cells[2].get_text(strip=True),
            "score": cells[3].get_text(strip=True),
            "away": cells[4].get_text(strip=True),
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


def parse_match_events(html: str) -> list[dict]:
    """Parse events từ trang chi tiết trận đấu."""
    soup = BeautifulSoup(html, "lxml")
    events = []

    for ul in soup.find_all("ul", class_="list-group"):
        for li in ul.find_all("li", class_="list-group-item"):
            text = li.get_text(strip=True)
            if not text:
                continue

            classes = li.get("class", [])
            side = "home" if "bl-home" in classes else ("away" if "bl-away" in classes else "neutral")

            icon = ""
            img = li.find("img")
            if img:
                src = img.get("src", "")
                icon_match = re.search(r"ev/(\d+)\.svg", src)
                if icon_match:
                    icon_map = {
                        "1": "corner", "2": "goal", "3": "yellow_card",
                        "4": "red_card", "5": "substitution", "6": "penalty", "7": "own_goal",
                    }
                    icon = icon_map.get(icon_match.group(1), f"event_{icon_match.group(1)}")

            minute = ""
            event_text = text
            time_match = re.match(r"(\d+)'?\s*[-–]\s*(.*)", text)
            if time_match:
                minute = time_match.group(1)
                event_text = time_match.group(2).strip()

            event = {"raw": text, "side": side, "minute": minute, "type": icon, "detail": event_text}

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


def parse_match_info(html: str) -> dict:
    """Parse thông tin thêm từ trang chi tiết."""
    soup = BeautifulSoup(html, "lxml")
    info = {}

    h1 = soup.find("h1")
    if h1:
        info["title"] = h1.get_text(strip=True)

    for table in soup.find_all("table"):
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


def find_best_match(matches: list[dict], search_term: str, threshold: float = 0.8):
    """Tìm trận khớp nhất với tên đội, trả về (match, score, side) hoặc None."""
    best = None
    best_score = 0.0
    best_side = ""

    for match in matches:
        home_score = fuzzy_match(search_term, match["home"])
        away_score = fuzzy_match(search_term, match["away"])

        if home_score >= away_score and home_score > best_score:
            best = match
            best_score = home_score
            best_side = "home"
        elif away_score > best_score:
            best = match
            best_score = away_score
            best_side = "away"

    if best and best_score >= threshold:
        return best, best_score, best_side
    return None


# === Request / Response Models ===
class MatchSearchRequest(BaseModel):
    team: str
    threshold: float = 0.8
    events: bool = True


class MatchResponse(BaseModel):
    success: bool
    search_term: str
    match_score: float
    matched_side: str
    match: dict
    events: list[dict]
    events_summary: dict
    info: dict
    scraped_at: str


class MatchListResponse(BaseModel):
    success: bool
    count: int
    matches: list[dict]
    scraped_at: str


class ErrorResponse(BaseModel):
    success: bool = False
    error: str
    search_term: str = ""
    available_matches: list[dict] = []


# === FastAPI App ===
@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup/Shutdown lifecycle."""
    logger.info("🔧 Starting API server...")
    # Start browser on startup
    try:
        await browser_mgr.start()
    except Exception as e:
        logger.error(f"❌ Lỗi khởi động browser: {e}")
    yield
    # Shutdown
    logger.info("🛑 Shutting down...")
    await browser_mgr.stop()


app = FastAPI(
    title="BetsAPI Soccer Crawler API",
    description="API cào trận đấu bóng đá từ BetsAPI theo tên đội",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/api/health")
async def health_check():
    """Health check endpoint."""
    return {
        "status": "ok",
        "browser_ready": browser_mgr.is_ready,
        "timestamp": datetime.now().isoformat(),
    }


@app.get("/api/matches", response_model=MatchListResponse)
async def get_all_matches():
    """Lấy danh sách tất cả trận đang diễn ra."""
    if not browser_mgr.is_ready:
        raise HTTPException(status_code=503, detail="Browser chưa sẵn sàng. Thử lại sau.")

    try:
        html = await browser_mgr.get_page_content(SOCCER_URL)
        matches = parse_inplay_table(html)

        return MatchListResponse(
            success=True,
            count=len(matches),
            matches=matches,
            scraped_at=datetime.now().isoformat(),
        )
    except Exception as e:
        logger.error(f"Lỗi lấy danh sách trận: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/match")
async def search_match(body: MatchSearchRequest):
    """
    Tìm và cào 1 trận theo tên đội.

    Request body (JSON):
    ```json
    {
        "team": "Leganes",
        "threshold": 0.8,
        "events": true
    }
    ```

    - **team** (bắt buộc): Tên đội cần tìm
    - **threshold** (mặc định 0.8): Ngưỡng fuzzy match tối thiểu (0.0 - 1.0)
    - **events** (mặc định true): Có cào events chi tiết không
    """
    team = body.team.strip()
    threshold = body.threshold
    fetch_events = body.events

    if len(team) < 2:
        raise HTTPException(status_code=422, detail="Tên đội phải có ít nhất 2 ký tự")

    if not browser_mgr.is_ready:
        raise HTTPException(status_code=503, detail="Browser chưa sẵn sàng. Thử lại sau.")

    logger.info(f'🔍 Tìm kiếm: "{team}" (threshold={threshold})')

    try:
        # Bước 1: Lấy danh sách trận
        html = await browser_mgr.get_page_content(SOCCER_URL)
        matches = parse_inplay_table(html)

        if not matches:
            raise HTTPException(status_code=404, detail="Không có trận nào đang diễn ra")

        # Bước 2: Tìm trận khớp nhất
        result = find_best_match(matches, team, threshold)

        if not result:
            # Trả về danh sách trận để user biết có gì
            all_scores = []
            for m in matches:
                h = fuzzy_match(team, m["home"])
                a = fuzzy_match(team, m["away"])
                best = max(h, a)
                side = "home" if h >= a else "away"
                all_scores.append({
                    "match": f"{m['home']} vs {m['away']}",
                    "league": m["league"],
                    "score": m["score"],
                    "time": m["time"],
                    "match_score": round(best, 3),
                    "matched_side": side,
                })
            all_scores.sort(key=lambda x: x["match_score"], reverse=True)

            return {
                "success": False,
                "error": f'Không tìm thấy trận nào khớp >= {threshold*100:.0f}% với "{team}"',
                "search_term": team,
                "threshold": threshold,
                "best_candidates": all_scores[:5],
                "total_matches": len(matches),
            }

        selected_match, match_score, matched_side = result
        logger.info(
            f"✅ Tìm thấy: {selected_match['home']} vs {selected_match['away']} "
            f"({match_score*100:.0f}% match on {matched_side})"
        )

        # Bước 3: Cào events chi tiết (nếu được yêu cầu)
        match_events = []
        match_info = {}
        events_summary = {}

        if fetch_events and selected_match.get("match_url"):
            match_html = await browser_mgr.get_page_content(selected_match["match_url"])
            match_events = parse_match_events(match_html)
            match_info = parse_match_info(match_html)

            corners = [e for e in match_events if e.get("category") == "corner"]
            goals = [e for e in match_events if e.get("category") == "goal"]
            cards = [e for e in match_events if e.get("category") in ("card", "red_card")]
            subs = [e for e in match_events if e.get("category") == "substitution"]

            events_summary = {
                "total": len(match_events),
                "goals": len(goals),
                "corners": len(corners),
                "cards": len(cards),
                "substitutions": len(subs),
            }

        response = {
            "success": True,
            "search_term": team,
            "match_score": round(match_score, 3),
            "matched_side": matched_side,
            "match": selected_match,
            "events": match_events,
            "events_summary": events_summary,
            "info": match_info,
            "scraped_at": datetime.now().isoformat(),
        }

        # Lưu file output (optional)
        try:
            os.makedirs(OUTPUT_DIR, exist_ok=True)
            safe_name = re.sub(r"[^\w\s-]", "", team)[:30]
            safe_name = re.sub(r"\s+", "_", safe_name)
            filename = f"api_match_{safe_name}_{datetime.now().strftime('%H%M%S')}.json"
            filepath = os.path.join(OUTPUT_DIR, filename)
            with open(filepath, "w", encoding="utf-8") as f:
                json.dump(response, f, indent=2, ensure_ascii=False)
            logger.info(f"💾 Đã lưu: {filepath}")
        except Exception:
            pass

        return response

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"❌ Lỗi: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/browser/restart")
async def restart_browser():
    """Restart browser session (dùng khi bị lỗi hoặc CF block)."""
    try:
        await browser_mgr.restart()
        return {"success": True, "message": "Browser đã restart thành công"}
    except Exception as e:
        logger.error(f"❌ Lỗi restart: {e}")
        raise HTTPException(status_code=500, detail=str(e))


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "api_server:app",
        host="0.0.0.0",
        port=8000,
        reload=False,
        log_level="info",
    )
