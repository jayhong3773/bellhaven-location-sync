import os
from pathlib import Path

SITE_BASE = os.environ.get("BH_SITE_BASE", "https://analyst-assessment-production.up.railway.app")
API_BASE = os.environ.get("BH_API_BASE", SITE_BASE + "/api/v1")
# Token: env var (a GitHub Actions secret in CI), else a git-ignored local .token file.
_tok_file = Path(__file__).parent / ".token"
API_TOKEN = os.environ.get("BH_API_TOKEN") or (_tok_file.read_text().strip() if _tok_file.exists() else "")
if not API_TOKEN:
    raise SystemExit("Set BH_API_TOKEN or create bellhaven/.token")
DB_PATH = Path(os.environ.get("BH_DB_PATH", Path(__file__).parent / "data" / "proposals.db"))
BELLHAVEN_PARENT_NAME = "Bellhaven Senior Living (Parent Account)"
