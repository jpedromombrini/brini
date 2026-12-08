from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
for location in (ROOT, ROOT / "scripts", ROOT / "scripts" / "validation"):
    if str(location) not in sys.path:
        sys.path.insert(0, str(location))
