# Prometheon

Open-source anti-counterfeiting research tool. A rights holder (or a researcher) registers a protected product — brand,
name, retail price, official images — and Prometheon finds likely counterfeit listings on public marketplace search
results, captures each one as an evidence record, and ranks it by an **infringement-risk score**.

Live: https://prometheon.onrender.com · Method: `/about`

## What it does
- **Discovery** from public search results (AliExpress, Made-in-China.com; eBay via the official Browse API when keys are set).
  robots.txt checked on every request, ≥4 s between requests per site, 6 h result cache. Sites with captchas, logins
  or bot blocks are skipped and listed — never evaded.
- **Evidence capture**: platform, seller (where exposed), URL, title, price, listing image (SHA-256 + thumbnail),
  capture time in UTC and America/New_York, sighting history.
- **Risk score (0–100)**: weighted visual similarity (CLIP ViT-B/32, int8 ONNX on CPU), price anomaly vs retail,
  trademark terms in title, counterfeit-seller phrasing ("1:1", "replica", "AAA", "mirror", "batch" …), with
  dampening for third-party accessory wording ("lid for Brand X").
- **Sorting** by risk, similarity, price, platform. **Exports**: CSV, JSON, printable takedown report with a
  clearly-labelled DRAFT notice template.
- **Public by design**: no login. Product pages show each listing's link and seller ID (clickable, with copy buttons), per the owner's
  2026-12-10 request; individual listing pages still mask them. The CSV, JSON and printable evidence report carry
  full URLs, seller IDs and seller URLs for rights-holder review. Per-IP rate limits
  (salted IP hashes only) and per-scan logging.
- **Accounts later**: `current_user()` in `app.py` is the single hook (returns `None` today). Rate tiers, logging,
  `products.owner_id` and the `users` table already accept a user. A researcher-account version (signup, seller
  history pages, cross-platform seller linking, JSON API) exists in commit `edaa936` for re-enabling.

Scores are indicators, not legal determinations. Only the rights holder or their authorized agent can file takedowns.

## Stack ($0)
Flask + gunicorn on Render's free web tier, Render free Postgres (SQLite fallback for local dev), ONNX Runtime CPU.

```bash
python -m venv .venv && . .venv/bin/activate && ./build.sh
SECRET_KEY=dev python app.py   # http://localhost:8000 (SQLite)
pytest -q tests
```

Env vars: `SECRET_KEY`, `DATABASE_URL` (optional; SQLite otherwise; Render free Postgres expires after 30 days), `EBAY_CLIENT_ID` / `EBAY_CLIENT_SECRET` (optional).
