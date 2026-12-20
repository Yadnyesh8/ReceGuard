"""The site on Vercel: accounts and /mcp. The pages in web/static come from the CDN."""

import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPO), str(REPO / "web")]

from server import create_app  # noqa: E402

app = create_app(os.environ["DATABASE_URL"], host="0.0.0.0")
