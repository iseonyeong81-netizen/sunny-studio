#!/usr/bin/env python3
"""Case Companion — fulfilment worker. Nobody has to be awake for an order.

Polls the Gumroad sales API, and for every sale it has not seen before:
  1. builds the dated Case Pack PDF from the text we last captured from the official pages,
  2. emails it to the buyer with a copy of the disclaimer,
  3. puts the buyer on the alert list (12 months),
  4. records the sale so it never goes out twice.

No operator step. Run it from cron every few minutes:

  CC_GUMROAD_TOKEN=... python3 fulfill.py --poll

Try the whole chain without a Gumroad account (writes the email to outbox/ and the PDF to packs/):

  python3 fulfill.py --simulate --email you@example.com --product pack

Check what it is configured to do:

  python3 fulfill.py --check
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pack as packmod  # noqa: E402
import watcher  # noqa: E402

ROOT = Path(__file__).resolve().parent
PROCESSED = ROOT / "state" / "processed_sales.json"
PACKS = Path(os.environ.get("CC_PACKS_DIR", ROOT / "packs"))
SUBS = Path(os.environ.get("CC_SUBSCRIBERS_FILE", ROOT / "subscribers.json"))
GUMROAD_API = "https://api.gumroad.com/v2"

PACK_PERMALINK = os.environ.get("CC_PRODUCT_PACK", "casepack")
MONTHLY_PERMALINK = os.environ.get("CC_PRODUCT_MONTHLY", "alerts")


# --------------------------------------------------------------------------- #
def ensure_snapshots(max_age_hours: float = 6.0) -> bool:
    """A pack must quote today's page text, so refresh the captured text if it is missing or
    stale. This is what makes the order path independent of the daily check's cache."""
    import time
    stale = False
    for t in watcher.TARGETS:
        snap = watcher.STATE / "snapshots" / f"{t['id']}.txt"
        if not snap.exists() or (time.time() - snap.stat().st_mtime) > max_age_hours * 3600:
            stale = True
    if stale:
        print("refreshing captured page text before building the pack…")
        watcher.run_once(quiet=True, email=False)
    return stale


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_json(p: Path, default):
    try:
        return json.loads(p.read_text("utf-8"))
    except Exception:
        return default


def save_json(p: Path, data) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=2, ensure_ascii=False), "utf-8")


def add_subscriber(email: str, plan: str) -> dict:
    """The buyer becomes an alert subscriber in the same breath as the purchase."""
    email = email.strip()
    data = load_json(SUBS, {"subscribers": []})
    rows = data["subscribers"] if isinstance(data, dict) else data
    if not isinstance(rows, list):
        rows = []
    for r in rows:
        e = r.get("email") if isinstance(r, dict) else r
        if str(e).lower() == email.lower():
            if isinstance(r, dict):
                r["plan"] = plan
                r["renewed"] = now_iso()
            save_json(SUBS, {"subscribers": rows})
            return {"added": False, "existing": True, "total": len(rows)}
    rows.append({"email": email, "plan": plan, "added": now_iso(),
                 "active_until": (datetime.now(timezone.utc) + timedelta(days=365)).date().isoformat()})
    save_json(SUBS, {"subscribers": rows})

    # Optional: mirror to a private store the cron reads (Google Apps Script / Sheet).
    url = os.environ.get("CC_SUBSCRIBERS_URL")
    if url and os.environ.get("CC_SUBSCRIBERS_WRITE", "1") == "1":
        try:
            body = urllib.parse.urlencode({"email": email, "plan": plan}).encode()
            urllib.request.urlopen(urllib.request.Request(url, data=body), timeout=20).read()
        except Exception as e:  # noqa: BLE001
            print(f"[warn] subscriber mirror failed: {e}", file=sys.stderr)
    return {"added": True, "total": len(rows)}


# --------------------------------------------------------------------------- #
def pack_email(buyer: str, info: dict) -> tuple[str, str]:
    subject = "Your Case Companion pack (dated today)"
    body = f"""Hi,

Your Early-Bird Case Pack is attached. It was generated at the time of this email from the
text we last captured from the official pages, so every excerpt carries the date it was read.

What is inside
  1. The four pages, logged — the exact URL, how it was read, and when
  2. What the pages said on the day the pack was made — short verbatim excerpts, each with
     the official source link
  3. Your source sheet — the same four links, to verify yourself
  4. How you will know when any of it changes

You are already on the alert list: roughly 12 months of change emails — instant on ANMAC and
the two Home Affairs pages, and the free weekly digest for NMBA, which is read through the
Internet Archive copy and can be 1–2 days behind. Nothing else to set up. Unsubscribe from
any email, one click.

If the attachment is missing or will not open, reply to this email and it is re-sent
automatically — you do not need to explain anything.

---
{watcher.DISCLAIMER}
We are not a registered migration agent (MARA). Case Companion is an independent tool and is
not affiliated with AHPRA, NMBA, ANMAC or the Department of Home Affairs.
{watcher.SITE}
"""
    return subject, body


def monthly_email(buyer: str) -> tuple[str, str]:
    subject = "You are on the list — instant alerts are on"
    body = f"""Hi,

Instant alerts are active for this address. Every day we read the ANMAC skilled migration page,
the Home Affairs news archive and the Home Affairs quarterly processing report. When the text
changes twice in a row, you get one email: the changed lines, the page, and both dates.

NMBA is read through the Internet Archive copy, which can be 1–2 days behind, so NMBA changes
reach you in the free weekly digest instead of the instant alert — every digest says which copy
it read.

Nothing else to do. Cancel any time from the footer of any email.

---
{watcher.DISCLAIMER}
{watcher.SITE}
"""
    return subject, body


def fulfil_sale(sale: dict, dry: bool = True) -> dict:
    email = (sale.get("email") or "").strip()
    product = (sale.get("product_permalink") or sale.get("product_name") or "").lower()
    sale_id = str(sale.get("id") or sale.get("sale_id") or f"sim-{now_iso()}")
    if not email or "@" not in email:
        return {"sale": sale_id, "status": "skipped", "why": "no buyer email on the sale"}

    is_pack = PACK_PERMALINK.lower() in product or "pack" in product
    plan = "pack" if is_pack else "alerts"
    result = {"sale": sale_id, "email": email, "product": product, "plan": plan, "at": now_iso()}

    attachments = None
    if is_pack:
        ensure_snapshots()
        out = PACKS / f"case-pack-{sale_id[:12]}.pdf"
        info = packmod.build(out, buyer_email=email)
        attachments = [(out.name, out.read_bytes(), "application/pdf")]
        result["pack"] = info
        subject, body = pack_email(email, info)
    else:
        subject, body = monthly_email(email)

    mail = watcher.send_mail([email], subject, body, attachments=attachments, bcc=None)
    result["mail"] = mail
    result["subscriber"] = add_subscriber(email, plan)
    result["status"] = "delivered" if mail.get("mode") != "outbox" else "delivered-to-outbox"
    return result


# --------------------------------------------------------------------------- #
def gumroad_call(path: str, token: str, params: dict | None = None) -> dict:
    q = {"access_token": token, **(params or {})}
    url = f"{GUMROAD_API}/{path}?{urllib.parse.urlencode(q)}"
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            return json.loads(r.read().decode("utf-8", "ignore"))
    except urllib.error.HTTPError as e:
        return {"success": False, "status": e.code,
                "body": e.read().decode("utf-8", "ignore")[:300]}


def poll() -> int:
    token = os.environ.get("CC_GUMROAD_TOKEN")
    if not token:
        print("CC_GUMROAD_TOKEN is not set — nothing to poll. Use --simulate to test the chain.")
        return 3
    state = load_json(PROCESSED, {"sales": []})
    done = {s["id"] for s in state.get("sales", [])}
    resp = gumroad_call("sales", token, {"page": 1})
    if not resp.get("success"):
        print(f"[error] Gumroad: {resp}")
        return 1
    new = [s for s in resp.get("sales", []) if str(s.get("id")) not in done]
    print(f"{len(resp.get('sales', []))} sale(s) on page 1, {len(new)} new")
    for sale in new:
        r = fulfil_sale(sale)
        print(json.dumps(r, ensure_ascii=False)[:400])
        state.setdefault("sales", []).append({"id": str(sale.get("id")), "at": r["at"],
                                              "email": r["email"], "plan": r["plan"],
                                              "status": r["status"]})
        save_json(PROCESSED, state)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--poll", action="store_true", help="deliver new Gumroad sales")
    ap.add_argument("--simulate", action="store_true", help="run the whole chain on a fake sale")
    ap.add_argument("--email", default="test-buyer@example.com")
    ap.add_argument("--product", default="pack", choices=["pack", "alerts"])
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()

    if a.check:
        print(json.dumps({
            "gumroad_token": bool(os.environ.get("CC_GUMROAD_TOKEN")),
            "pack_permalink": PACK_PERMALINK,
            "monthly_permalink": MONTHLY_PERMALINK,
            "mail_transport": ("resend" if os.environ.get("CC_RESEND_API_KEY")
                               else "smtp" if os.environ.get("CC_SMTP_HOST") else "outbox (nothing is sent)"),
            "from": os.environ.get("CC_FROM", "Case Companion <alerts@casecompanion.example>"),
            "subscribers_file": str(SUBS),
            "subscribers": len(load_json(SUBS, {"subscribers": []}).get("subscribers", [])),
            "processed_sales": len(load_json(PROCESSED, {"sales": []}).get("sales", [])),
        }, indent=2))
        return 0

    if a.simulate:
        sale = {"id": f"sim-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}",
                "email": a.email,
                "product_permalink": PACK_PERMALINK if a.product == "pack" else MONTHLY_PERMALINK,
                "price": 2900 if a.product == "pack" else 900,
                "created_at": now_iso()}
        r = fulfil_sale(sale)
        print(json.dumps(r, ensure_ascii=False, indent=2))
        return 0

    return poll()


if __name__ == "__main__":
    sys.exit(main())
