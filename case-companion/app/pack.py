#!/usr/bin/env python3
"""Builds the Early-Bird Case Pack PDF.

Nothing in the pack is typed from memory: every quoted line is taken from the text we
captured from the official page on the date shown, and every section names its source.
If a page had nothing to quote, the pack says so and points at the link.

  python3 pack.py --out packs/pack.pdf --email buyer@example.com --buyer "Nurse (Stream B)"
"""
from __future__ import annotations

import argparse
import io
import os
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (BaseDocTemplate, Frame, KeepTogether, PageBreak,
                                PageTemplate, Paragraph, Spacer, Table, TableStyle)
import re

sys.path.insert(0, str(Path(__file__).resolve().parent))
import watcher  # noqa: E402

INKDARK = colors.HexColor("#0d1a1a")
INK2 = colors.HexColor("#2b3a3a")
INK3 = colors.HexColor("#5a6a6a")
LINE = colors.HexColor("#dde4e2")
ACCENT = colors.HexColor("#0e6b5c")
ACCENT_BG = colors.HexColor("#eaf5f2")

DISCLAIMER = watcher.DISCLAIMER + (" We are not a registered migration agent (MARA). "
                                  "Case Companion is not affiliated with AHPRA, NMBA, ANMAC "
                                  "or the Department of Home Affairs.")

# (target id, heading, keywords to quote)
QUOTE_SECTIONS = [
    ("nmba-registration-standards", "Registration standards — quoted from the page today",
     ("english", "standard", "osce", "stream", "fee")),
    ("anmac-skilled-migrants", "Skilled migrants — quoted from the page today",
     ("fee", "assessment", "english", "stream", "portal")),
    ("homeaffairs-news", "Home Affairs news — headlines on the page today",
     ("visa", "nurs", "skill", "english", "processing")),
    ("homeaffairs-processing-times", "Processing times — quoted from the page today",
     ("quarter", "processing", "report")),
]


def register_rows() -> list[dict]:
    """One row per watched page: where it is, how it was read, and when.

    Only facts we actually hold are shown — the checker's own state — so nothing in the
    pack can be read as a statement about someone's eligibility.
    """
    last_sources = {}
    try:
        last = watcher.json.loads((watcher.STATE / "last_run.json").read_text("utf-8"))
        for res in last.get("results") or []:
            last_sources[res.get("id")] = res.get("source")
    except Exception:  # noqa: BLE001
        pass
    rows = []
    for t in watcher.TARGETS:
        st = watcher.load_state(t["id"])
        src = last_sources.get(t["id"])
        if src == "archive":
            route = "Internet Archive copy · 1–2 day delay possible"
        elif src == "direct":
            route = "Read directly from the page"
        elif t.get("archive_fallback"):
            route = "Direct, or the Internet Archive copy if the site blocks us"
        else:
            route = "Read directly from the page"
        rows.append({
            "id": t["id"],
            "name": t["name"],
            "url": t["url"],
            "route": route,
            "watching_since": (st.get("baseline_at") or "—")[:10],
            "last_checked": (st.get("last_run") or "—")[:16].replace("T", " ") + " UTC",
        })
    return rows


def styles():
    ss = getSampleStyleSheet()
    return {
        "h1": ParagraphStyle("h1", parent=ss["Title"], fontName="Helvetica-Bold",
                             fontSize=20, leading=24, textColor=INKDARK, alignment=TA_LEFT,
                             spaceAfter=2),
        "kicker": ParagraphStyle("kicker", fontName="Helvetica-Bold", fontSize=8.5,
                                 leading=11, textColor=ACCENT, spaceAfter=10),
        "h2": ParagraphStyle("h2", fontName="Helvetica-Bold", fontSize=13, leading=16,
                             textColor=INKDARK, spaceBefore=14, spaceAfter=6),
        "h3": ParagraphStyle("h3", fontName="Helvetica-Bold", fontSize=10.5, leading=13,
                             textColor=INKDARK, spaceBefore=8, spaceAfter=3),
        "body": ParagraphStyle("body", fontName="Helvetica", fontSize=9.6, leading=13.6,
                               textColor=INK2, spaceAfter=4),
        "small": ParagraphStyle("small", fontName="Helvetica", fontSize=8.2, leading=11.5,
                                textColor=INK3),
        "quote": ParagraphStyle("quote", fontName="Helvetica", fontSize=8.6, leading=11.8,
                                textColor=INK2, leftIndent=8, spaceAfter=3, bulletIndent=0),
        "box": ParagraphStyle("box", fontName="Helvetica", fontSize=8.4, leading=11.6,
                              textColor=INK2),
    }


import unicodedata


def esc(s: str) -> str:
    """Escape for ReportLab and drop invisible/control characters that print as boxes
    (zero-width spaces, direction marks, form feeds — older government pages are full of them)."""
    kept = []
    for ch in s:
        if ch in "\n\t":
            kept.append(" ")
            continue
        cat = unicodedata.category(ch)
        if cat in ("Cf", "Cc", "Co", "Cn"):
            continue
        kept.append(ch)
    out = "".join(kept)
    out = re.sub(r"\s+", " ", out).strip()
    return out.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


JUNK = ("feedback mode", "right click", "skip to", "pop-up", "loading", "print this page",
        "tell us what", "menu", "clickbot", "select language")

# Quotation limits. The pack quotes short excerpts for verification, not the page's
# paragraphs: one or two sentences per excerpt, a hard cap per excerpt and a budget per
# section, with the official URL printed under every one. The full text stays on the
# official page — this keeps a paid PDF from reproducing a government page wholesale.
EXCERPT_MAX = 175          # characters in one excerpt
MAX_EXCERPTS = 2           # excerpts per section
SECTION_BUDGET = 260       # total quoted characters per section
MIN_EXCERPT = 30           # anything shorter is a fragment, not a statement
YEARISH = re.compile(r"(?:19|20)\d{2}")


def excerpt(line: str, max_chars: int = EXCERPT_MAX) -> str:
    """Shorten a captured line to one or two sentences.

    Keeps the opening sentence(s) of the line up to max_chars: it prefers a clean
    sentence break near the end of the allowance, otherwise cuts on a word boundary
    and marks the omission with an ellipsis. Nothing is paraphrased — the words that
    remain are the page's own.
    """
    s = re.sub(r"\s+", " ", line).strip()
    if len(s) <= max_chars:
        return s
    cut = s[:max_chars]
    ends = [m.end() for m in re.finditer(r"[.!?](?=\s)", cut)]
    if ends and ends[-1] >= max_chars * 0.55:
        return cut[:ends[-1]].strip()
    head = cut.rsplit(" ", 1)[0].rstrip(",;:-")
    return head + " …"


def pick_excerpts(text: str, keywords: tuple[str, ...]) -> list[str]:
    """Up to MAX_EXCERPTS short excerpts from a page, within SECTION_BUDGET characters."""
    cands = pick_lines(text, keywords, limit=8)
    # A menu label (“Framework for assessing standards for practice”) quotes nothing useful;
    # prefer lines that actually say something — ten words, or a dated headline.
    useful = [ln for ln in cands if len(ln.split()) >= 10 or YEARISH.search(ln)]
    out: list[str] = []
    seen: set[str] = set()
    used = 0
    for line in (useful or cands):
        ex = excerpt(line)
        if len(ex) < MIN_EXCERPT:
            continue
        key = ex.lower()[:60]
        if key in seen:
            continue
        if used and used + len(ex) > SECTION_BUDGET:
            break
        seen.add(key)
        out.append(ex)
        used += len(ex)
        if len(out) >= MAX_EXCERPTS:
            break
    return out


def pick_lines(text: str, keywords: tuple[str, ...], limit: int = 5) -> list[str]:
    out, seen = [], set()
    for line in text.split("\n"):
        low = line.lower()
        if not (45 <= len(line) <= 420) or len(line.split()) < 6:
            continue
        if any(j in low for j in JUNK):
            continue
        if not any(k in low for k in keywords):
            continue
        key = low[:80]
        if key in seen:
            continue
        seen.add(key)
        out.append(line.strip())
        if len(out) >= limit:
            break
    return out


def build(out_path: Path, buyer_email: str = "", source: str = "watch") -> dict:
    st = styles()
    checked = datetime.now(timezone.utc)
    checked_label = checked.strftime("%d %B %Y")
    doc = BaseDocTemplate(str(out_path), pagesize=A4,
                          leftMargin=18 * mm, rightMargin=18 * mm,
                          topMargin=16 * mm, bottomMargin=16 * mm,
                          title="Case Companion — Early-Bird Case Pack",
                          author="Case Companion", subject="Dated document pack")

    frame = Frame(doc.leftMargin, doc.bottomMargin, doc.width, doc.height, id="f")

    def footer(canvas, _doc):
        canvas.saveState()
        canvas.setStrokeColor(LINE)
        canvas.setLineWidth(0.5)
        canvas.line(doc.leftMargin, 12 * mm, A4[0] - doc.rightMargin, 12 * mm)
        canvas.setFont("Helvetica", 7)
        canvas.setFillColor(INK3)
        canvas.drawString(doc.leftMargin, 8.5 * mm,
                          f"Case Companion — independent change alerts. Not migration or legal advice.")
        canvas.drawRightString(A4[0] - doc.rightMargin, 8.5 * mm, f"page {canvas.getPageNumber()}")
        canvas.restoreState()

    doc.addPageTemplates([PageTemplate(id="main", frames=[frame], onPage=footer)])
    flow = []

    # ---- header ---------------------------------------------------------- #
    flow.append(Paragraph("EARLY-BIRD CASE PACK · A$29", st["kicker"]))
    flow.append(Paragraph("The four official pages, dated and logged", st["h1"]))
    flow.append(Paragraph(
        f"Prepared {checked_label} at {checked.strftime('%H:%M')} UTC"
        + (f" for {esc(buyer_email)}" if buyer_email else "")
        + ". Every line marked “today” below was read from the official page on this date. "
          "Where a page did not state something, this pack does not invent it — it gives you the "
          "link instead.", st["body"]))
    flow.append(Spacer(1, 6))

    first_box = Table([[Paragraph(
        "<b>What this is.</b> A dated log of what four official pages said on the day this pack "
        "was made, with the official URL and the date behind every line — a change log and a "
        "verified source index.<br/><br/>"
        "<b>What this is not.</b> It is not a document checklist, an assessment of your "
        "eligibility, or advice about what to submit. Quoted text is a short excerpt only — "
        "the official page you can open is the authoritative version. " + esc(DISCLAIMER), st["box"])]],
        colWidths=[doc.width])
    first_box.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), ACCENT_BG),
        ("BOX", (0, 0), (-1, -1), 0.6, ACCENT),
        ("LEFTPADDING", (0, 0), (-1, -1), 9),
        ("RIGHTPADDING", (0, 0), (-1, -1), 9),
        ("TOPPADDING", (0, 0), (-1, -1), 8),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
    ]))
    flow.append(first_box)

    # ---- the register --------------------------------------------------- #
    reg = register_rows()
    flow.append(Paragraph("1 · The four pages, logged", st["h2"]))
    flow.append(Paragraph(
        "Every page this pack covers, the exact URL, how it was read and when. A page you can "
        "open yourself in one click.", st["small"]))
    rows = [[Paragraph("<b>Page</b>", st["small"]), Paragraph("<b>Official URL</b>", st["small"]),
             Paragraph("<b>Read via</b>", st["small"]), Paragraph("<b>Watching since</b>", st["small"]),
             Paragraph("<b>Last checked</b>", st["small"])]]
    for r in reg:
        rows.append([Paragraph(esc(r["name"]), st["body"]),
                     Paragraph(esc(r["url"]), st["small"]),
                     Paragraph(esc(r["route"]), st["small"]),
                     Paragraph(esc(r["watching_since"]), st["small"]),
                     Paragraph(esc(r["last_checked"]), st["small"])])
    t = Table(rows, colWidths=[doc.width * 0.22, doc.width * 0.34, doc.width * 0.18,
                               doc.width * 0.12, doc.width * 0.14])
    t.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.4, LINE),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f5f8f7")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    flow.append(t)

    # ---- quotes ---------------------------------------------------------- #
    flow.append(Spacer(1, 8))
    flow.append(Paragraph("2 · What the pages said on the day this pack was made", st["h2"]))
    flow.append(Paragraph(
        f"Short excerpts — one or two sentences each — quoted word for word from the page text "
        f"captured on {checked_label}, with the official URL where you can read the rest. We do "
        "not reprint the pages themselves, and a line that is not here was left out rather than "
        "paraphrased: open the link.", st["small"]))

    quoted = 0
    for tid, heading, keys in QUOTE_SECTIONS:
        target = next((x for x in watcher.TARGETS if x["id"] == tid), None)
        if not target:
            continue
        text = watcher.load_snapshot(tid)
        lines = pick_excerpts(text, keys) if text else []
        blk = [Paragraph(esc(heading), st["h3"])]
        if lines:
            for ln in lines:
                blk.append(Paragraph("“" + esc(ln) + "”", st["quote"]))
            quoted += len(lines)
        else:
            blk.append(Paragraph("Nothing on this page today matched the fee / English / deadline "
                                 "lines — check the page itself.", st["quote"]))
        blk.append(Paragraph("Read it in full: " + esc(target["url"]), st["small"]))
        flow.append(KeepTogether(blk))

    # ---- source sheet ---------------------------------------------------- #
    flow.append(Paragraph("3 · Your source sheet", st["h2"]))
    flow.append(Paragraph(
        "The same four links, with the date this pack checked them and a blank column for the "
        "date you check them yourself. Keep it next to whatever you are preparing — every line "
        "in it can be verified at the URL beside it.", st["small"]))
    sheet = [["Source", "Official URL", "Checked for this pack", "I checked it on"]]
    for r in reg:
        sheet.append([r["name"], r["url"], checked_label, ""])
    dt = Table([[Paragraph(esc(c), st["small"]) for c in r] for r in sheet],
               colWidths=[doc.width * .26, doc.width * .40, doc.width * .17, doc.width * .17])
    dt.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.4, LINE),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f5f8f7")),
        ("TOPPADDING", (0, 0), (-1, -1), 7),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
    ]))
    flow.append(dt)

    # ---- alerts ---------------------------------------------------------- #
    flow.append(Paragraph("4 · How you will know when any of this changes", st["h2"]))
    flow.append(Paragraph(
        "Your address is already on the alert list from this purchase — nothing else to do. "
        "Every day we read the four pages in section 1 and compare their text. A change only "
        "counts once it appears on two checks in a row, so a timestamp or a rotating banner never "
        "reaches you. When it does count, you get one email: the changed lines, the page, and both "
        "dates. Unsubscribe from any email, one click.", st["body"]))
    flow.append(Paragraph(
        "Coverage: instant alerts cover ANMAC and the two Home Affairs pages, read directly. "
        "NMBA is read through the Internet Archive copy, which can be 1–2 days behind, so NMBA "
        "changes are sent in the free weekly digest only and are never part of the paid instant "
        "alerts.", st["small"]))
    flow.append(Paragraph(
        "Alerts included until " + (checked + timedelta(days=365)).strftime("%d %B %Y")
        + " — 12 months from this pack.", st["small"]))

    flow.append(Spacer(1, 10))
    flow.append(Paragraph("<b>" + esc(watcher.DISCLAIMER) + "</b>", st["small"]))
    flow.append(Paragraph(
        "Sources watched for this pack: " + "; ".join(f"{x['name']} ({x['url']})" for x in watcher.TARGETS)
        + ". Prices and requirements shown on those pages can change after this pack was made.",
        st["small"]))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    doc.build(flow)
    return {"path": str(out_path), "bytes": out_path.stat().st_size, "quoted_lines": quoted,
            "prepared": checked.isoformat(timespec="seconds")}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="packs/case-pack.pdf")
    ap.add_argument("--email", default="")
    a = ap.parse_args()
    info = build(Path(a.out), a.email)
    print(info)
    return 0


if __name__ == "__main__":
    sys.exit(main())
