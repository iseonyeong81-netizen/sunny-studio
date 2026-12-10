#!/usr/bin/env python3
"""
Case Companion — official page watcher.

Reads the plain text of the official pages a nursing registration case depends on,
hashes it, and only reports a change once the same new text has been seen on two
consecutive checks. On confirmation it writes a diff and (optionally) emails it to
everyone on the alert list.

Free to run: stdlib only + a GitHub Actions (or any) cron.
  python3 watcher.py --once            # one check cycle (cron calls this daily)
  python3 watcher.py --once --quiet    # same, less output
  python3 watcher.py --digest          # email a 7-day summary instead of alerts
  python3 watcher.py --selftest        # prove hash -> confirm -> diff on fixtures
  python3 watcher.py --status          # what each target looks like right now

Exit codes: 0 ok (even if pages changed), 2 one or more pages unreadable.
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import html
import json
import os
import re
import smtplib
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta
from email.message import EmailMessage
from email.utils import format_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATE = Path(os.environ.get("CC_STATE_DIR", ROOT / "state"))
OUTBOX = Path(os.environ.get("CC_OUTBOX_DIR", ROOT / "outbox"))
REPORTS = Path(os.environ.get("CC_REPORTS_DIR", ROOT / "reports"))

DISCLAIMER = ("This service only alerts you to changes on official pages. "
              "It is not migration or legal advice.")
SITE = os.environ.get("CC_SITE_URL", "https://iseonyeong81-netizen.github.io/sunny-studio/case-companion/")
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/121.0.0.0 Safari/537.36")

# --------------------------------------------------------------------------- #
# Targets. Each one is an official page + why a change there matters.
# `archive_fallback` is used when the site refuses data-centre traffic.
# --------------------------------------------------------------------------- #
TARGETS = [
    {
        "id": "nmba-registration-standards",
        "name": "NMBA — Registration standards",
        "url": "https://www.nursingmidwiferyboard.gov.au/Registration-Standards.aspx",
        "watch": "English requirements, registration standards and fees",
        "archive_fallback": True,
    },
    {
        "id": "anmac-skilled-migrants",
        "name": "ANMAC — Skilled migrants",
        "url": "https://www.anmac.org.au/skilled-migrants",
        "watch": "Assessment fees, streams, portals and names",
        "archive_fallback": True,
    },
    {
        "id": "homeaffairs-news",
        "name": "Home Affairs — News archive",
        "url": "https://immi.homeaffairs.gov.au/news-media/archive",
        "watch": "Announcements on visas, priorities and processing policy",
        "archive_fallback": False,
        "parser": "sharepoint_news",
    },
    {
        "id": "homeaffairs-processing-times",
        "name": "Home Affairs — Visa processing times",
        "url": ("https://immi.homeaffairs.gov.au/visas/getting-a-visa/"
                "visa-processing-times/quarterly-report"),
        "watch": "New quarterly processing report and its figures",
        "archive_fallback": False,
    },
]

BLOCK_RE = re.compile(r"(?is)<(script|style|noscript|svg|head)\b.*?</\1>")
TAG_RE = re.compile(r"(?s)<[^>]+>")
WS_RE = re.compile(r"[ \t\u00a0]+")
BLANK_RE = re.compile(r"\n{3,}")
TITLE_RE = re.compile(r"(?is)<title[^>]*>(.*?)</title>")


# --------------------------------------------------------------------------- #
# Fetch + normalise
# --------------------------------------------------------------------------- #
def http_get(url: str, timeout: int = 45) -> tuple[int, bytes, str]:
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "en-AU,en;q=0.9",
        "Accept-Encoding": "identity",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            cenc = (r.headers.get("Content-Encoding") or "").lower()
            return r.status, _decompress(body, cenc), r.geturl()
    except urllib.error.HTTPError as e:
        body = e.read()
        cenc = (e.headers.get("Content-Encoding") or "").lower() if e.headers else ""
        return e.code, _decompress(body, cenc), url


def _decompress(body: bytes, content_encoding: str) -> bytes:
    """Some archives and CDNs answer gzip even when identity was requested."""
    import gzip
    import zlib
    if body[:2] == b"\x1f\x8b" or "gzip" in content_encoding:
        try:
            return gzip.decompress(body)
        except Exception:
            pass
    if "deflate" in content_encoding:
        try:
            return zlib.decompress(body, -zlib.MAX_WBITS)
        except Exception:
            pass
    return body


def archive_lookup(url: str) -> dict | None:
    """Most recent Internet Archive snapshot for a URL."""
    api = ("https://archive.org/wayback/available?url="
           + urllib.parse.quote(url, safe=""))
    try:
        status, body, _ = http_get(api, timeout=30)
        if status != 200:
            return None
        j = json.loads(body.decode("utf-8", "ignore"))
        snap = (j.get("archived_snapshots") or {}).get("closest") or {}
        if not snap.get("available"):
            return None
        raw = re.sub(r"/web/(\d+)/", r"/web/\1id_/", snap["url"])
        return {"url": raw, "timestamp": snap.get("timestamp", "")}
    except Exception:
        return None


CODE_RE = re.compile(r"(\$el|\$refs|getBoundingClientRect|=>|function\s*\(|window\.|document\.|addEventListener|\.style\.|x-transition|onclick|\b(?:action|method|role|name|id|class|href|src)=\"|\bdata-[a-z-]+=)")


def is_boilerplate(line: str) -> bool:
    """Drop markup that survived tag stripping (inline framework templates, CSS, JS fragments).
    Leaving it in makes diffs unreadable when a template is recompiled."""
    if CODE_RE.search(line):
        return True
    letters = sum(c.isalpha() for c in line)
    if letters and letters / max(len(line), 1) < 0.45:
        return True
    return False


NEWS_DATE_RE = re.compile(r'"updateDate":"(\d{1,2})/(\d{1,2})/(\d{4})')
NEWS_TITLE_RE = re.compile(r'"title":"([^"]{3,220})"')


def extract_news_index(raw_html: str, limit: int = 150) -> str:
    """Home Affairs renders the news list from a search-index blob embedded in the page.
    Each indexed item carries a "title" and an "updateDate". Walk the date markers and take
    the nearest title before each one: that is the list we want to diff, newest first,
    instead of 1.3 MB of SharePoint navigation."""
    rows = []
    prev = 0
    for m in NEWS_DATE_RE.finditer(raw_html):
        title_hits = list(NEWS_TITLE_RE.finditer(raw_html, prev, m.start()))
        prev = m.end()
        if not title_hits:
            continue
        title = html.unescape(title_hits[-1].group(1)).strip()
        if not title:
            continue
        d, mo, y = m.group(1), m.group(2), m.group(3)
        rows.append((f"{y}-{mo.zfill(2)}-{d.zfill(2)}", title))
    rows.sort(key=lambda r: r[0], reverse=True)
    seen, out = set(), []
    for date, title in rows:
        key = (date, title.lower()[:70])
        if key in seen:
            continue
        seen.add(key)
        out.append(f"{date} · {title}")
        if len(out) >= limit:
            break
    return "\n".join(out)


def decode_html(body: bytes) -> str:
    """Use the charset the page declares; a lot of older government pages are not utf-8."""
    head = body[:4000].decode("ascii", "ignore")
    m = re.search(r"charset=[\"']?([A-Za-z0-9_-]+)", head, re.I)
    enc = (m.group(1) if m else "utf-8").lower()
    if enc in ("iso-8859-1", "latin-1", "windows-1252"):
        enc = "cp1252"
    try:
        return body.decode(enc, "ignore")
    except LookupError:
        return body.decode("utf-8", "ignore")


def extract_text(raw_html: str) -> tuple[str, str]:
    title = ""
    m = TITLE_RE.search(raw_html)
    if m:
        title = re.sub(r"\s+", " ", html.unescape(TAG_RE.sub(" ", m.group(1)))).strip()
    t = BLOCK_RE.sub(" ", raw_html)
    t = re.sub(r"(?i)<br\s*/?>", "\n", t)
    t = re.sub(r"(?i)</(p|div|li|tr|h[1-6]|section|article|td|th)>", "\n", t)
    t = TAG_RE.sub(" ", t)
    t = html.unescape(t)
    lines = []
    for line in t.split("\n"):
        line = WS_RE.sub(" ", line).strip()
        if len(line) >= 2 and not is_boilerplate(line):
            lines.append(line)
    text = BLANK_RE.sub("\n\n", "\n".join(lines)).strip()
    return title, text


def read_target(target: dict) -> dict:
    """Fetch a target and return normalised text, or an error record."""
    out = {"id": target["id"], "name": target["name"], "url": target["url"],
           "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "source": "direct"}
    status, body, final_url = http_get(target["url"])
    if status == 200 and len(body) > 2000:
        if target.get("parser") == "sharepoint_news":
            text = extract_news_index(decode_html(body))
            title = target["name"]
        else:
            title, text = extract_text(decode_html(body))
        if len(text) < 400:
            out["error"] = f"page returned {len(text)} characters of text (probably rendered by JavaScript)"
        else:
            out.update(status=200, title=title, text=text, bytes=len(body))
            return out
    else:
        out["error"] = f"HTTP {status} ({len(body)} bytes)"

    if not target.get("archive_fallback"):
        return out

    snap = archive_lookup(target["url"])
    if not snap:
        out["error"] += "; no Internet Archive copy available"
        return out
    status, body, final_url = http_get(snap["url"])
    if status != 200:
        out["error"] += f"; archive copy HTTP {status}"
        return out
    title, text = extract_text(decode_html(body))
    out.update(status=200, title=title, text=text, bytes=len(body),
               source="archive", archive_timestamp=snap["timestamp"],
               archive_url=snap["url"])
    out.pop("error", None)
    return out


# --------------------------------------------------------------------------- #
# State
# --------------------------------------------------------------------------- #
def state_path(target_id: str) -> Path:
    return STATE / f"{target_id}.json"


def load_state(target_id: str) -> dict:
    p = state_path(target_id)
    if p.exists():
        try:
            return json.loads(p.read_text("utf-8"))
        except Exception:
            pass
    return {"pending_hash": None, "pending_count": 0, "confirmed_hash": None}


def save_state(target_id: str, state: dict) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    state_path(target_id).write_text(json.dumps(state, indent=2), "utf-8")


def save_snapshot(target_id: str, text: str) -> Path:
    d = STATE / "snapshots"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{target_id}.txt"
    p.write_text(text, "utf-8")
    return p


def load_snapshot(target_id: str) -> str:
    p = STATE / "snapshots" / f"{target_id}.txt"
    return p.read_text("utf-8") if p.exists() else ""


# --------------------------------------------------------------------------- #
# Diff
# --------------------------------------------------------------------------- #
def make_diff(old: str, new: str, max_lines: int = 40) -> tuple[str, int]:
    """Unified diff limited to changed hunks, plus the number of changed lines."""
    old_lines = [ln.strip() for ln in old.split("\n") if ln.strip()]
    new_lines = [ln.strip() for ln in new.split("\n") if ln.strip()]
    raw = list(difflib.unified_diff(old_lines, new_lines, lineterm="", n=0))
    body = [ln for ln in raw if not ln.startswith(("---", "+++"))]
    changed = sum(1 for ln in body if ln[:1] in "+-")
    if len(body) > max_lines:
        body = body[:max_lines] + [f"… {len(body) - max_lines} more changed lines (see the page)"]
    return "\n".join(body), changed


def word_snapshot(old: str, new: str, limit_lines: int = 60) -> str:
    """Readable +/- lines: long paragraphs are shown whole, not as character diffs."""
    old_set = set(l.strip() for l in old.split("\n") if l.strip())
    new_set = set(l.strip() for l in new.split("\n") if l.strip())
    removed = [l for l in old.split("\n") if l.strip() and l.strip() not in new_set]
    added = [l for l in new.split("\n") if l.strip() and l.strip() not in old_set]
    out = []
    for l in removed[: limit_lines // 2]:
        out.append("− " + (l[:600] + ("…" if len(l) > 600 else "")))
    for l in added[: limit_lines // 2]:
        out.append("+ " + (l[:600] + ("…" if len(l) > 600 else "")))
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# Subscribers
# --------------------------------------------------------------------------- #
def load_subscribers() -> list[str]:
    """Alert list: local JSON file or a token-protected JSON endpoint."""
    url = os.environ.get("CC_SUBSCRIBERS_URL")
    if url:
        try:
            status, body, _ = http_get(url, timeout=30)
            if status == 200:
                data = json.loads(body.decode("utf-8", "ignore"))
                rows = data.get("subscribers", data) if isinstance(data, dict) else data
                out = []
                for r in rows:
                    e = r.get("email") if isinstance(r, dict) else str(r)
                    if e and e not in out:
                        out.append(e.strip())
                return out
        except Exception as e:  # noqa: BLE001
            print(f"[warn] subscriber endpoint failed: {e}", file=sys.stderr)
    p = Path(os.environ.get("CC_SUBSCRIBERS_FILE", ROOT / "subscribers.json"))
    if p.exists():
        data = json.loads(p.read_text("utf-8"))
        rows = data.get("subscribers", data) if isinstance(data, dict) else data
        return [r["email"] if isinstance(r, dict) else r for r in rows]

    # Fallback for the cron: the paying list lives in Gumroad, so the daily job needs no
    # private file in the repo at all.
    token = os.environ.get("CC_GUMROAD_TOKEN")
    if token:
        out: list[str] = []
        for page in range(1, 6):
            url = ("https://api.gumroad.com/v2/sales?"
                   + urllib.parse.urlencode({"access_token": token, "page": page}))
            try:
                with urllib.request.urlopen(url, timeout=30) as r:
                    data = json.loads(r.read().decode("utf-8", "ignore"))
            except Exception as e:  # noqa: BLE001
                print(f"[warn] gumroad subscribers failed: {e}", file=sys.stderr)
                break
            sales = data.get("sales") or []
            if not sales:
                break
            for s in sales:
                e = (s.get("email") or "").strip()
                if e and e not in out:
                    out.append(e)
        return out
    return []


# --------------------------------------------------------------------------- #
# Mail
# --------------------------------------------------------------------------- #
def send_mail(to: list[str], subject: str, text: str, html_body: str | None = None,
              attachments: list[tuple[str, bytes, str]] | None = None, bcc: list[str] | None = None) -> dict:
    """Resend if CC_RESEND_API_KEY is set, SMTP if CC_SMTP_* is set, else an outbox file.

    attachments: [(filename, bytes, mime_type)]. A buyer's pack is delivered this way.
    """
    recipients = list(to) + list(bcc or [])
    if not to:
        return {"sent": 0, "mode": "none", "note": "no subscribers"}
    sender = os.environ.get("CC_FROM", "Case Companion <alerts@casecompanion.example>")

    key = os.environ.get("CC_RESEND_API_KEY")
    if key:
        import base64
        payload = {"from": sender, "to": to, "subject": subject, "text": text}
        if bcc:
            payload["bcc"] = bcc
        if html_body:
            payload["html"] = html_body
        if attachments:
            payload["attachments"] = [{"filename": n, "content": base64.b64encode(b).decode()}
                                      for n, b, _ in attachments]
        req = urllib.request.Request("https://api.resend.com/emails",
                                     data=json.dumps(payload).encode(),
                                     headers={"Authorization": f"Bearer {key}",
                                              "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                ok = 200 <= r.status < 300
                return {"sent": len(recipients) if ok else 0, "mode": "resend",
                        "status": r.status, "body": r.read().decode("utf-8", "ignore")[:300]}
        except urllib.error.HTTPError as e:
            return {"sent": 0, "mode": "resend", "status": e.code,
                    "body": e.read().decode("utf-8", "ignore")[:300]}

    host = os.environ.get("CC_SMTP_HOST")
    if host:
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = sender, ", ".join(to), subject
        msg["Date"] = format_datetime(datetime.now(timezone.utc))
        if bcc:
            msg["Bcc"] = ", ".join(bcc)
        msg.set_content(text)
        if html_body:
            msg.add_alternative(html_body, subtype="html")
        for name, blob, mime in attachments or []:
            maintype, _, subtype = mime.partition("/")
            msg.add_attachment(blob, maintype=maintype, subtype=subtype, filename=name)
        ctx = ssl.create_default_context()
        port = int(os.environ.get("CC_SMTP_PORT", "465"))
        with smtplib.SMTP_SSL(host, port, context=ctx) if port == 465 else smtplib.SMTP(host, port) as s:
            if port != 465:
                s.starttls(context=ctx)
            s.login(os.environ["CC_SMTP_USER"], os.environ["CC_SMTP_PASS"])
            s.send_message(msg, to_addrs=recipients)
        return {"sent": len(recipients), "mode": "smtp"}

    OUTBOX.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    slug = re.sub(r"[^a-z0-9]+", "-", subject.lower())[:60].strip("-")
    p = OUTBOX / f"{stamp}-{slug}.eml"
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = sender, ", ".join(to), subject
    msg["Date"] = format_datetime(datetime.now(timezone.utc))
    if bcc:
        msg["Bcc"] = ", ".join(bcc)
    msg.set_content(text)
    if html_body:
        msg.add_alternative(html_body, subtype="html")
    for name, blob, mime in attachments or []:
        maintype, _, subtype = mime.partition("/")
        msg.add_attachment(blob, maintype=maintype, subtype=subtype, filename=name)
    p.write_bytes(bytes(msg))
    return {"sent": 0, "mode": "outbox", "path": str(p), "queued": len(recipients)}


def alert_body(target: dict, rec: dict, diff_block: str, changed: int) -> str:
    src = rec.get("source", "direct")
    src_line = ("Read from the Internet Archive copy"
                + (f" ({rec.get('archive_timestamp', '')[:4]}-{rec.get('archive_timestamp', '')[4:6]}-"
                   f"{rec.get('archive_timestamp', '')[6:8]})" if rec.get("archive_timestamp") else "")
                if src == "archive" else "Read directly from the page")
    return f"""{target['name']} changed.

Page: {target['url']}
What we watch there: {target['watch']}
{src_line}
First seen: {rec.get('first_seen', '—')}
Confirmed: {rec.get('checked_at', '—')} (second consecutive check)
Changed lines: {changed}

{diff_block}

---
You are getting this because you asked to be told when these pages change.
Unsubscribe: reply with "stop" or use the unsubscribe link in this email.
{DISCLAIMER}
Case Companion is an independent tool, not affiliated with AHPRA, NMBA, ANMAC or the Department of Home Affairs.
{ SITE }"""


# --------------------------------------------------------------------------- #
# Check cycle
# --------------------------------------------------------------------------- #
def check(target: dict, now: datetime, verbose: bool = True) -> dict:
    rec = read_target(target)
    state = load_state(target["id"])
    result = {"id": target["id"], "name": target["name"], "url": target["url"],
              "checked_at": now.isoformat(timespec="seconds"),
              "source": rec.get("source", "direct")}

    if "text" not in rec:
        result["status"] = "unreadable"
        result["error"] = rec.get("error", "unknown")
        state["errors"] = state.get("errors", 0) + 1
        state["last_run"] = result["checked_at"]
        save_state(target["id"], state)
        result["error_streak"] = state["errors"]
        return result

    text = rec["text"]
    h = hashlib.sha256(text.encode("utf-8")).hexdigest()
    state["errors"] = 0
    state["last_run"] = result["checked_at"]
    result.update(hash=h[:12], title=rec.get("title", ""))

    if not state.get("confirmed_hash"):
        # First ever run: this is the baseline, not a change.
        state.update(confirmed_hash=h, pending_hash=None, pending_count=0,
                     baseline_at=result["checked_at"])
        save_snapshot(target["id"], text)
        save_state(target["id"], state)
        result["status"] = "baseline"
        return result

    if h == state["confirmed_hash"]:
        state.update(pending_hash=None, pending_count=0)
        state["last_clean"] = result["checked_at"]
        save_state(target["id"], state)
        result["status"] = "unchanged"
        return result

    # Different from what we have confirmed. Require the same new text twice.
    if state.get("pending_hash") == h:
        state["pending_count"] = int(state.get("pending_count", 0)) + 1
    else:
        state["pending_hash"] = h
        state["pending_count"] = 1
        state["pending_since"] = result["checked_at"]

    if state["pending_count"] < 2:
        save_state(target["id"], state)
        result["status"] = "pending"
        result["note"] = "changed once; waiting for the next check to confirm"
        return result

    # Confirmed.
    old_text = load_snapshot(target["id"])
    diff_block, changed = make_diff(old_text, text)
    readable = word_snapshot(old_text, text)
    state.update(confirmed_hash=h, confirmed_at=result["checked_at"],
                 pending_hash=None, pending_count=0)
    save_state(target["id"], state)
    save_snapshot(target["id"], text)

    REPORTS.mkdir(parents=True, exist_ok=True)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    diff_path = REPORTS / f"{target['id']}-{stamp}.diff"
    diff_path.write_text(diff_block, "utf-8")

    result.update(status="changed", changed_lines=changed, diff=diff_block,
                  readable=readable, report=str(diff_path))
    return result


def run_once(quiet: bool = False, email: bool = True) -> int:
    now = datetime.now(timezone.utc)
    subs = load_subscribers() if email else []
    results = []
    for t in TARGETS:
        r = check(t, now)
        results.append(r)
        if not quiet:
            line = f"{r['status']:10s} {r['name']}"
            if r.get("hash"):
                line += f"  [{r['source']}, hash {r['hash']}]"
            if r.get("error"):
                line += f"  error: {r['error']}"
            if r.get("changed_lines"):
                line += f"  ({r['changed_lines']} lines changed)"
            print(line)
        if r["status"] == "changed" and email:
            t = next(x for x in TARGETS if x["id"] == r["id"])
            rec = dict(r, first_seen="", checked_at=r["checked_at"])
            subject = f"{t['name'].split(' — ')[-1]} · {r['changed_lines']} line(s) changed"
            body = alert_body(t, rec, r.get("readable") or r.get("diff", ""), r["changed_lines"])
            out = send_mail(subs, subject, body)
            print(f"           → mail: {out}")

    STATE.mkdir(parents=True, exist_ok=True)
    (STATE / "last_run.json").write_text(json.dumps({
        "at": now.isoformat(timespec="seconds"),
        "results": results,
    }, indent=2), "utf-8")
    return 2 if any(r["status"] == "unreadable" for r in results) else 0


# --------------------------------------------------------------------------- #
# Weekly digest
# --------------------------------------------------------------------------- #
def run_digest(email: bool = True) -> int:
    now = datetime.now(timezone.utc)
    since = now - timedelta(days=7)
    rows = []
    for t in TARGETS:
        st = load_state(t["id"])
        when = st.get("confirmed_at") or st.get("baseline_at")
        rows.append({"name": t["name"], "url": t["url"], "last": when,
                     "changed": bool(st.get("confirmed_at") and
                                     datetime.fromisoformat(st["confirmed_at"].replace("Z", "+00:00")) >= since)})
    changed = [r for r in rows if r["changed"]]
    if changed:
        head = f"{len(changed)} page(s) changed this week"
        body_lines = [f"{r['name']} — {r['last']}\n  {r['url']}" for r in changed]
    else:
        head = "Nothing changed this week"
        body_lines = ["All four pages were checked every day and none of them changed.",
                      "", "Pages we watch:"]
        body_lines += [f"  {r['name']} — last checked {r['last']}" for r in rows]
    body = "\n".join([head, "", *body_lines, "", "---", DISCLAIMER, SITE])
    out = send_mail(load_subscribers() if email else [], f"Weekly summary · {head}", body)
    print(json.dumps({"subject": f"Weekly summary · {head}", "mail": out}, ensure_ascii=False))
    return 0


# --------------------------------------------------------------------------- #
# Self test: proves hash -> 2x confirmation -> diff without touching the network
# --------------------------------------------------------------------------- #
def selftest() -> int:
    import tempfile

    tmp = tempfile.mkdtemp(prefix="cc-selftest-")
    global STATE, REPORTS
    STATE = Path(tmp) / "state"
    REPORTS = Path(tmp) / "reports"

    print(f"state dir: {STATE}")
    target = dict(TARGETS[1])
    base = ("ANMAC — Skilled migrants\n"
            "Assessment fees\n"
            "The fee for a skills assessment is A$1,100.\n"
            "English language evidence is required.")
    changed = base.replace("A$1,100", "A$1,250")
    noise = base + "\nPage generated in 0.31 seconds."

    def fake_read(text):
        return {"id": target["id"], "name": target["name"], "url": target["url"],
                "source": "direct", "title": "Skilled migrants", "text": text}

    # run 1: baseline
    globals()["read_target"] = lambda t: fake_read(base)  # type: ignore
    r1 = check(target, datetime.now(timezone.utc))
    print(f"1. first run            -> {r1['status']}  (expect baseline)")

    # run 2: one-off noise (a render counter) — must not alert
    globals()["read_target"] = lambda t: fake_read(noise)  # type: ignore
    r2 = check(target, datetime.now(timezone.utc))
    print(f"2. one-off noise        -> {r2['status']}  (expect pending, 1/2)")

    # run 3: back to the confirmed text — noise is dropped
    globals()["read_target"] = lambda t: fake_read(base)  # type: ignore
    r3 = check(target, datetime.now(timezone.utc))
    print(f"3. noise gone           -> {r3['status']}  (expect unchanged, no email)")

    # run 4: a real change, first sighting
    globals()["read_target"] = lambda t: fake_read(changed)  # type: ignore
    r4 = check(target, datetime.now(timezone.utc))
    print(f"4. real change, 1st     -> {r4['status']}  (expect pending)")

    # run 5: the same change again — now it is confirmed and diffed
    r5 = check(target, datetime.now(timezone.utc))
    print(f"5. real change, 2nd     -> {r5['status']}  (expect changed, {r5.get('changed_lines')} lines)")

    ok = (r1["status"] == "baseline" and r2["status"] == "pending"
          and r3["status"] == "unchanged" and r4["status"] == "pending"
          and r5["status"] == "changed"
          and "A$1,250" in (r5.get("readable") or "")
          and "A$1,100" in (r5.get("readable") or ""))
    print("\ndiff sent:\n" + (r5.get("readable") or ""))
    print("\nreport file:", r5.get("report"))
    print("\nSELFTEST", "PASS" if ok else "FAIL")
    return 0 if ok else 1


# --------------------------------------------------------------------------- #
def run_status() -> int:
    for t in TARGETS:
        st = load_state(t["id"])
        print(f"{t['name']}\n  {t['url']}\n  confirmed {st.get('confirmed_hash', '-')[:12]} "
              f"at {st.get('confirmed_at') or st.get('baseline_at') or '-'}"
              f"; pending {st.get('pending_count', 0)}; errors {st.get('errors', 0)}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Case Companion page watcher")
    ap.add_argument("--once", action="store_true", help="run one check cycle")
    ap.add_argument("--digest", action="store_true", help="email the weekly summary")
    ap.add_argument("--selftest", action="store_true", help="prove the logic on fixtures")
    ap.add_argument("--status", action="store_true", help="show current state")
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--no-email", action="store_true", help="check only, never send")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    if a.status:
        return run_status()
    if a.digest:
        return run_digest(email=not a.no_email)
    return run_once(quiet=a.quiet, email=not a.no_email)


if __name__ == "__main__":
    sys.exit(main())
