# Modified for Molnheim.
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WEBSITE = "https://molnheim.kladhest.se"
REPOSITORY = "https://github.com/frossmant/molnheim"
VERSION = (ROOT / "VERSION").read_text().strip()
try:
    REVISION = (ROOT / "REVISION").read_text().strip() or "unknown"
except FileNotFoundError:
    REVISION = "unknown"
