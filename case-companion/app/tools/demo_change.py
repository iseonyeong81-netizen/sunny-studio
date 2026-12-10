#!/usr/bin/env python3
"""End-to-end proof with real content: take the text we actually captured from an
official page, inject one realistic edit, and run it through the watcher twice so
the second run confirms and produces the diff + the exact email that goes out.

Nothing in the live state is touched: it copies state to a temp dir first.

  python3 tools/demo_change.py                 # ANMAC
  python3 tools/demo_change.py nmba-registration-standards
"""
import json
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import watcher  # noqa: E402

NEW_LINE = ("From 1 January 2027, applicants must provide evidence of English language "
            "skills at the required standard before lodging an application.")

def main() -> int:
    tid = sys.argv[1] if len(sys.argv) > 1 else "anmac-skilled-migrants"
    target = next(t for t in watcher.TARGETS if t["id"] == tid)

    real_state = watcher.STATE
    tmp = Path(tempfile.mkdtemp(prefix="cc-demo-"))
    shutil.copytree(real_state, tmp / "state")
    watcher.STATE = tmp / "state"
    watcher.REPORTS = tmp / "reports"

    snap = watcher.load_snapshot(tid)
    if not snap:
        print(f"no snapshot for {tid}; run: python3 watcher.py --once")
        return 1
    edited = snap.replace("Upcoming changes", NEW_LINE + "\nUpcoming changes", 1) \
        if "Upcoming changes" in snap else snap + "\n" + NEW_LINE

    def fake(_target):
        return {"id": target["id"], "name": target["name"], "url": target["url"],
                "source": "direct", "title": "Skilled migrants", "text": edited}

    watcher.read_target = fake  # type: ignore

    now = datetime.now(timezone.utc)
    r1 = watcher.check(target, now)
    r2 = watcher.check(target, now)
    print(f"run 1 -> {r1['status']} (waiting for confirmation)")
    print(f"run 2 -> {r2['status']}, {r2.get('changed_lines')} changed lines\n")

    if r2["status"] != "changed":
        print("FAIL: change was not confirmed")
        return 1

    body = watcher.alert_body(target, {**r2, "first_seen": r2["checked_at"]},
                              r2["readable"], r2["changed_lines"])
    out = tmp / "alert.eml"
    subj = f"{target_name(target)} · {r2['changed_lines']} line(s) changed"
    out.write_text(f"Subject: {subj}\n\n{body}", "utf-8")
    print("--- email that would be sent -------------------------------------------")
    print(f"Subject: {subj}\n")
    print(body)
    print("-------------------------------------------------------------------------")
    print(f"saved: {out}")
    print(f"diff : {r2['report']}")
    print(json.dumps({"target": tid, "changed_lines": r2["changed_lines"]}, ensure_ascii=False))
    return 0


def target_name(t: dict) -> str:
    return t["name"].split(" — ")[-1]


if __name__ == "__main__":
    sys.exit(main())
