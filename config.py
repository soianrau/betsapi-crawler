"""
Cấu hình cho BetsAPI Crawler
"""

# URL gốc
BASE_URL = "https://betsapi.com"

# Các trang cần cào
SOCCER_URL = f"{BASE_URL}/cip/soccer/"

# Thời gian chờ (giây)
CLOUDFLARE_WAIT = 10       # Chờ Cloudflare challenge giải quyết
PAGE_LOAD_WAIT = 5          # Chờ trang load xong
REQUEST_DELAY = 2           # Delay giữa các request

# Browser settings
HEADLESS = False            # False = mở trình duyệt thật (dễ bypass CF hơn)
BROWSER_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--no-first-run",
    "--no-default-browser-check",
]

# Output
OUTPUT_DIR = "output"
COOKIES_FILE = "cf_cookies.json"

# Proxy (nếu cần - residential proxy tốt hơn datacenter)
# PROXY = "socks5://user:pass@host:port"
PROXY = None
