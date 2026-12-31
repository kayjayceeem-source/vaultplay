"""Synthetic gallery-dl listing process for tests. Never contacts Instagram."""
from __future__ import annotations

import json
import sys


def main() -> int:
    section = "reels"
    if "--section" in sys.argv:
        section = sys.argv[sys.argv.index("--section") + 1]
    mode = "ok"
    if "--mode" in sys.argv:
        mode = sys.argv[sys.argv.index("--mode") + 1]
    if mode == "rate_zero":
        print(json.dumps({"type": "error", "category": "rate_limit"}), flush=True)
        return 0
    prefix = "R" if section == "reels" else "P"
    count = 14 if section == "reels" else 2
    emitted = 0
    for i in range(count):
        print(json.dumps({
            "type": "item",
            "code": f"{prefix}{i:02d}",
            "section": section,
            "pinned": False,
            "kind": "video",
        }), flush=True)
        emitted += 1
        if emitted % 12 == 0:
            print(json.dumps({"type": "chunk", "count": 12}), flush=True)
            line = sys.stdin.readline()
            if line.strip() == "stop":
                return 0
    print(json.dumps({"type": "done", "count": emitted}), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
