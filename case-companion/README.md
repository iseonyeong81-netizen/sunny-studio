# Case Companion

Daily change alerts for the official pages an overseas-qualified nurse or midwife depends on
during an Australian registration case: **NMBA registration standards**, **ANMAC skilled
migration**, and **Home Affairs** (news archive + quarterly processing report).

This repo is both the landing page (GitHub Pages) and the machinery behind it.

> This service only alerts you to changes on official pages. It is not migration or legal advice.
> Not a registered migration agent (MARA). Not affiliated with AHPRA, NMBA, ANMAC or the
> Department of Home Affairs.

---

## What runs, and what it costs

| Piece | File | Cost | Runs |
| --- | --- | --- | --- |
| Landing page + email capture | `index.html` | 0 | GitHub Pages |
| Page watcher (hash → 2× confirm → diff) | `case-companion/app/watcher.py` | 0 | GitHub Actions cron |
| Alert + digest email | inside `watcher.py` | 0 | Resend free tier (100/day) or SMTP |
| Order fulfilment (pack PDF → email → subscribe) | `case-companion/app/fulfill.py`, `case-companion/app/pack.py` | 0 | GitHub Actions cron |
| Intake list | Google Form → `subscribers.json` / endpoint | 0 | — |
| Payments | Gumroad (10% + $0.50, no monthly fee) | % only | — |

No paid domain, no hosting bill, no form service. The only non-free component is Gumroad's
per-sale fee once a product is live.

## How the watcher decides something is a change

1. The page is fetched, scripts and navigation are stripped, and the readable text is hashed.
2. A hash that differs from the confirmed baseline is stored as **pending**. Nothing is sent.
3. Only if the **same new text appears on the next check** does it count. Then it writes a diff
   (`reports/`) and emails the changed lines, the URL and both dates.
4. If the text goes back to the baseline, the pending state is dropped — one-off counters,
   rotating banners and timestamps never reach a subscriber.

This is why a page that says "last updated just now" is not a false alarm every day.

### One page needs a different route

`nursingmidwiferyboard.gov.au` (and `ahpra.gov.au`) sit behind a bot filter that answers
data-centre traffic with **HTTP 403** — verified from both a Linux host and a real Chrome
session. The watcher therefore reads that page through the **Internet Archive's most recent
copy** (`archive_fallback: true` on the target) and every email states which copy it read.
Typical lag: a day or two. Everything else is read directly.

## Zero-touch fulfilment

```
buyer pays on Gumroad
        │
        ├─ fulfill.py --poll (every 10 min)
        │     ├─ builds the dated Case Pack PDF from the text captured today
        │     ├─ emails it to the buyer (attachment) + the disclaimer
        │     ├─ adds the buyer to the alert list (12 months)
        │     └─ records the sale id → never sends twice
        │
        └─ watcher.py --once (daily)
              └─ emails everyone on the list only when a page really changed
```

There is no step where a person reads an order, makes a file, or forwards anything. If the
mail transport is not configured yet, `send_mail` writes the exact message to `outbox/` instead
of sending, so the chain can be tested end to end without an account:

```bash
python3 case-companion/app/fulfill.py --simulate --email you@example.com --product pack
python3 case-companion/app/fulfill.py --check
python3 case-companion/app/watcher.py --selftest          # hash → 2× confirm → diff, on fixtures
python3 app/tools/demo_change.py           # same, but on the real text we captured
```

## One-time setup (three things, then nothing)

1. **Gumroad** — create the two products, paste their URLs into the `GUMROAD` object at the
   bottom of `index.html` (leave empty to keep the early-access buttons), then in the same
   workflow set the repo secret `CC_GUMROAD_TOKEN` (Gumroad → Settings → Advanced → access
   token) and optionally `CC_PRODUCT_PACK` / `CC_PRODUCT_MONTHLY` (product permalinks).
2. **Mail** — either `CC_RESEND_API_KEY` (free tier, 100 emails/day) plus `CC_FROM`, or
   `CC_SMTP_HOST` / `CC_SMTP_PORT` / `CC_SMTP_USER` / `CC_SMTP_PASS`.
3. **Subscriber list for the cron** — the daily job reads the paying list from Gumroad, so
   nothing is needed there. Free-form signups arrive in the Google Form; point
   `CC_SUBSCRIBERS_URL` at a private JSON endpoint (an Apps Script web app over the response
   sheet works and costs nothing) if you want them in the same daily email.

Until these exist, the workflows run and exit 0 without sending anything.

## Commands

```bash
python3 case-companion/app/watcher.py --once            # one check cycle (the daily cron)
python3 case-companion/app/watcher.py --once --quiet    # same, one line per page
python3 case-companion/app/watcher.py --digest          # weekly summary email
python3 case-companion/app/watcher.py --status          # baseline hash + last confirmation per page
python3 case-companion/app/watcher.py --selftest        # prove the confirm/diff logic
python3 case-companion/app/fulfill.py --poll            # deliver new Gumroad sales
python3 case-companion/app/fulfill.py --simulate ...    # deliver a fake sale to outbox/
python3 case-companion/app/pack.py --out packs/pack.pdf --email buyer@example.com
```

## Files

```
index.html          landing page (Pages root)
case-companion/app/watcher.py      fetcher, hash confirm, diff, mail, subscribers
case-companion/app/pack.py         Case Pack PDF — short verbatim excerpts (1–2 sentences) + the official URL
case-companion/app/fulfill.py      Gumroad poll → pack → email → subscribe → mark done
app/tools/demo_change.py   real-content end-to-end demo
ops/watch.yml       daily check + weekly digest workflow (copy to .github/workflows/)
ops/fulfill.yml     10-minute order workflow (copy to .github/workflows/)
state/              baselines, snapshots, processed sales  (git-ignored)
reports/            diff files                              (git-ignored)
outbox/             messages written when no transport is set (git-ignored)
```

## Limits worth knowing

- The watcher sees **plain page text**. It does not log in, submit forms or read behind a
  login (VEVO, ImmiAccount, ANMAC portal).
- The Interactive visa-processing-times tool builds its numbers client-side, so the quarterly
  report is what is watched there; the numbers inside the tool are not scraped.
- Page markup changes are the maintenance cost: if a site is rebuilt, `read_target` may need a
  new selector. `--status` shows `unreadable` instead of failing silently, and the email says so.
- The pack quotes **short excerpts**: one or two sentences per section, capped, each with the
  official URL to read the rest. It does not reprint the watched pages, which keeps a paid PDF
  clear of copying a government page wholesale; what you buy is the dated log and the links.
- Nothing here gives advice. It reports what an official page said, and when.
