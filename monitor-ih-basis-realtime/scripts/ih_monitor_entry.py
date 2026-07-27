from __future__ import annotations

import os
import sys
from pathlib import Path


PROJECT_ROOT = Path(r"C:\Users\liang\Documents\Codex\2026-07-01\ru\铜铝监控")
SKILL_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_ROOT = Path(__file__).resolve().parent

os.environ["IH_BASIS_PROJECT_ROOT"] = str(PROJECT_ROOT)
os.environ["IH_BASIS_RUNTIME_SOURCE"] = str(SKILL_ROOT)
if str(SCRIPT_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPT_ROOT))

from ih_basis.__main__ import main


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
