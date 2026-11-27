"""Run text-free, read-only WhatsApp diagnostics with the existing virtualenv."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from plugins._whatsapp_diagnostics import collect_diagnostics


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="Also write metadata JSON to this file (no chat text).")
    args = parser.parse_args()
    result = collect_diagnostics()
    rendered = json.dumps(result, ensure_ascii=True, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 1 if result.get("error") else 0


if __name__ == "__main__":
    raise SystemExit(main())
