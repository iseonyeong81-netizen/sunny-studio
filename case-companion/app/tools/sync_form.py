#!/usr/bin/env python3
"""Pull the landing-page signups (Google Form responses) into subscribers.json.

Run it wherever the Google connection lives (this workspace, or a scheduled action).
In GitHub Actions there is no Google login, so the daily job reads the paying list from
Gumroad instead — or point CC_SUBSCRIBERS_URL at a private JSON endpoint (see README).

  python3 app/tools/sync_form.py
  python3 app/tools/sync_form.py --form <formId>
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SUBS = ROOT / "subscribers.json"
DEFAULT_FORM = "157zkzOWtW_bHvM0PAbzd3oKktS-kkcQkjfeqOOD4bj0"
EMAIL_Q = "530d408f"      # "Your email"
PLAN_Q = "36e24afb"       # "What would you like first?"
SRC_Q = "2e96e229"        # "How did you find us? (optional)" — filled from ?src= on the landing page


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--form", default=DEFAULT_FORM)
    a = ap.parse_args()

    out = subprocess.run(["gog", "forms", "responses", "list", a.form],
                         capture_output=True, text=True)
    raw = out.stdout
    i = raw.find("{")
    if i < 0:
        print("could not read responses:", out.stderr[:300] or raw[:300])
        return 1
    data = json.loads(raw[i:])
    responses = data.get("data", {}).get("responses") or []

    rows = []
    for r in responses:
        ans = r.get("answers", {})
        email = (ans.get(EMAIL_Q, {}).get("textAnswers", {}).get("answers") or [{}])[0].get("value", "")
        plan = (ans.get(PLAN_Q, {}).get("textAnswers", {}).get("answers") or [{}])[0].get("value", "")
        src = (ans.get(SRC_Q, {}).get("textAnswers", {}).get("answers") or [{}])[0].get("value", "")
        if email and "@" in email:
            rows.append({"email": email.strip(), "plan": plan, "src": src, "added": r.get("createTime", ""),
                         "active_until": (datetime.now(timezone.utc) + timedelta(days=365)).date().isoformat()})

    data_old = {"subscribers": []}
    if SUBS.exists():
        try:
            data_old = json.loads(SUBS.read_text("utf-8"))
        except Exception:
            pass
    existing = {s["email"].lower(): s for s in data_old.get("subscribers", []) if isinstance(s, dict)}
    added = 0
    for r in rows:
        if r["email"].lower() not in existing:
            existing[r["email"].lower()] = r
            added += 1
    SUBS.write_text(json.dumps({"subscribers": list(existing.values())}, indent=2, ensure_ascii=False), "utf-8")
    print(json.dumps({"form_responses": len(responses), "new": added,
                      "subscribers_total": len(existing), "file": str(SUBS)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
