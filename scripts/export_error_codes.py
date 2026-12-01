"""Write the API error-code registry to app/core/error_codes.json (finding C-3).

The frontend keeps a copy (``src/services/apiErrorCodes.json``) and requires an
interface translation for every code in it. Run this script after changing
``app/core/problem.py`` and copy the file to the frontend repository.

    python -m scripts.export_error_codes          # rewrite app/core/error_codes.json
    python -m scripts.export_error_codes --check  # fail when the file is stale
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from app.core.problem import DOMAIN_ERROR_CODES, STATUS_CODE_NAMES

TARGET = Path(__file__).resolve().parents[1] / "app" / "core" / "error_codes.json"


def build() -> dict:
    return {
        "status_codes": {str(status): name for status, name in sorted(STATUS_CODE_NAMES.items())},
        "domain_codes": sorted(DOMAIN_ERROR_CODES),
        "prefixes": ["agent_", "http_"],
    }


def render() -> str:
    return json.dumps(build(), indent=2, ensure_ascii=False) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    text = render()
    if args.check:
        if not TARGET.exists() or TARGET.read_text(encoding="utf-8").replace("\r\n", "\n") != text:
            print("app/core/error_codes.json is stale; run: python -m scripts.export_error_codes", file=sys.stderr)
            return 1
        return 0
    TARGET.write_text(text, encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
