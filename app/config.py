"""Environment-driven configuration. Secrets are NEVER hard-coded: set them in the environment."""
import os
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
# the default file name is kept from the old project name so existing databases are still found
DB_PATH = os.environ.get("FM_DB", str(BASE / "data" / "fanmillionaire.db"))

# Bachs payments. With no API key the app runs in MOCK mode (fake checkout, instant fake payouts).
BACHS_API_KEY = os.environ.get("BACHS_API_KEY", "").strip()
BACHS_WEBHOOK_SECRET = os.environ.get("BACHS_WEBHOOK_SECRET", "").strip()
BACHS_MODE = os.environ.get("BACHS_MODE", "live" if BACHS_API_KEY else "mock").lower()
if BACHS_MODE == "live" and not (BACHS_API_KEY and BACHS_WEBHOOK_SECRET):
    raise SystemExit("Bachs needs both BACHS_API_KEY and BACHS_WEBHOOK_SECRET")
# stops an old Paystack deployment from silently falling into free-money test mode
if os.environ.get("PAYSTACK_SECRET_KEY", "").strip() and not BACHS_API_KEY:
    raise SystemExit("Payments moved to Bachs: remove PAYSTACK_SECRET_KEY and set BACHS_API_KEY")

APP_URL = os.environ.get("APP_URL", "http://localhost:8000").rstrip("/")
COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "0") == "1"  # set to 1 behind HTTPS

ADMIN_EMAIL = os.environ.get("ADMIN_EMAIL", "admin@millionairefans.local").strip().lower()
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")  # if empty a random one is generated and printed once

TRUST_PROXY = os.environ.get("TRUST_PROXY", "0") == "1"  # 1 when behind nginx/Cloudflare/etc.

# Football data feed (football-data.org). Empty = demo data, nothing real is fetched.
FOOTBALL_API_KEY = os.environ.get("FOOTBALL_DATA_API_KEY", "").strip()

# Uploaded images (slides, league logos, winner photos). Keep this folder on persistent storage.
UPLOAD_DIR = os.environ.get("FM_UPLOADS", str(Path(DB_PATH).parent / "uploads"))
MAX_UPLOAD_BYTES = 4 * 1024 * 1024

SESSION_DAYS = 14

MAX_PASSWORD_LEN = 50

# Email (Google SMTP). Use a Google "app password" (needs 2-step verification), never your normal password.
SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "").strip()
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "").replace(" ", "")   # Google shows app passwords in groups of 4
MAIL_FROM_NAME = os.environ.get("MAIL_FROM_NAME", "Millionaire Fans").strip()
MAIL_DEBUG_LOG = os.environ.get("MAIL_DEBUG_LOG", "0") == "1"   # DEV ONLY: print emails (incl. reset links) to the log
