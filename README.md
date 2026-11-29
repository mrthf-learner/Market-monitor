# Market monitor data

A weekly fetch of the figures behind Tim's market-monitor dashboard. GitHub Actions runs
`fetch.py` every Saturday at 04:23 UTC and commits the result to `data/latest.json`
(plus a dated copy). Claude then reviews that file before anything reaches the dashboard.
This script never writes to the dashboard itself.

## What it fetches

| Row | Source | Second check |
|---|---|---|
| `swld_level`, `swld_peak` | Yahoo Finance daily closes, SWLD.L | Hargreaves Lansdown latest and previous close |
| `lggg_level`, `lggg_peak` | Yahoo Finance daily closes, LGGG.L | Hargreaves Lansdown latest and previous close |
| `vwrl_level`, `vwrl_peak` | Yahoo Finance daily closes, VWRL.L | Hargreaves Lansdown latest and previous close |
| `vix` | Cboe's own VIX history file | FRED VIXCLS |
| `hy_oas` | FRED BAMLH0A0HYM2 | – |
| `cape_spx` | Robert Shiller's `ie_data.xls` (linked from shillerdata.com), CAPE column, latest month | – |
| `ilg_real` | iShares £ Index-Linked Gilts ETF page, "Real Yield" | – |
| `pe_msci` | MSCI World Index (USD) monthly factsheet, Fundamentals "P/E" (month-end) | – |
| `aaii_bear` | AAII `sentiment.xls` | – |
| `breadth` | Calculated: S&P 500 members (Wikipedia) above their 200-day average, from Yahoo closes | – |

Not fetched (they need reading and judgement): BofA fund manager cash, Fed stance,
earnings revisions.

Prices are in GBP; Yahoo's pence quotes (GBp) are converted. The 52-week high is the
highest **daily close** in the 52 weeks to the latest close. VWRL pays dividends, so its
price drops slightly on each ex-dividend date; its drawdown is a price drawdown.

## Checks on every row

- **Freshness**: the figure's own date must be recent (5 days for prices, VIX and
  breadth; about a week for weekly and fund-page figures; 40 days for monthly CAPE;
  45 days for MSCI's month-end P/E, which appears a few days into the next month).
- **Plausible range**: catches the parser reading the wrong number.
- **Week-on-week move**: large moves are flagged for a second look, not rejected.
- **Second source**: ETF closes against Hargreaves Lansdown, VIX against FRED. HL's
  prices are undated, so both HL's latest price and its previous close must match
  Yahoo's last two closes. If HL shows the market open (a run during trading hours),
  its price is live, not a close, and the comparison is skipped and flagged.
- **Consistency**: each 52-week high must be at least the latest close, and the three
  funds' weekly moves must be within 3 percentage points of each other.

Each row ends up `ok`, `check` (a value with flags to review) or `failed` (no value, with
the error). A failed row is a correct result: the script never estimates or reuses an old
figure.

## Running it

```
pip install -r requirements.txt
python fetch.py --selftest          # offline tests
python fetch.py --only vix,swld     # quick look, prints to screen
python fetch.py                     # writes data/latest.json
```

To run it on GitHub now: Actions tab → "Weekly fetch" → "Run workflow".

## If a source breaks

Sites change their pages. Fix the parser for that source, and add a test to `selftest()`
using a trimmed copy of the real page. Do not loosen a check to make a row pass.
