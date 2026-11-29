#!/usr/bin/env python3
"""Weekly fetch for Tim's market-monitor dashboard.

Pulls each machine-readable indicator from a named source, records exactly where
and when each figure came from, runs sanity checks, and writes a candidate file.
Nothing here writes to the dashboard: Claude reviews the candidate file first.

Every row in the output carries:
  value     the figure (None if the fetch failed)
  asof      the date the figure refers to (YYYY-MM-DD)
  source    short name of the source; url is the exact address fetched
  status    "ok"      all checks passed
            "check"   a value was found but a check flagged it (see flags)
            "failed"  no usable value (see error)
  flags     list of plain-English reasons for "check"

Rules: never estimate, never fill a gap with an older figure, never loosen a
check to make a row pass. A failed row is a correct result.

Usage:
  python fetch.py                 # writes data/latest.json and data/<date>.json
  python fetch.py --only vix,hy_oas
  python fetch.py --selftest      # offline tests of parsers and checks
"""
from __future__ import annotations

import argparse
import datetime as dt
import html as html_lib
import io
import json
import math
import re
import sys
import traceback
from pathlib import Path

import pandas as pd
import requests

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
# FRED drops connections that send a browser User-Agent from a script (checked
# Nov 2026: reset with UA above, 200 with a plain client name). Say who we are.
FRED_HEADERS = {"User-Agent": "market-monitor/1.0 (weekly fetch; python-requests)"}
TIMEOUT = 30
DATA_DIR = Path(__file__).resolve().parent / "data"

# ---------------------------------------------------------------- settings --

ETFS = {
    # id prefix: (Yahoo symbol, Hargreaves Lansdown page, name)
    "swld": ("SWLD.L", "https://www.hl.co.uk/shares/shares-search-results/s/spdr-msci-world-ucits-etf-bgr32c9",
             "SPDR MSCI World UCITS ETF (SWLD, LSE, GBP)"),
    "lggg": ("LGGG.L", "https://www.hl.co.uk/shares/shares-search-results/l/l-and-g-global-equity-ucits-etf-usdgbp-acc-bf5cy25",
             "L&G Global Equity UCITS ETF (LGGG, LSE, GBP)"),
    "vwrl": ("VWRL.L", "https://www.hl.co.uk/shares/shares-search-results/v/vanguard-ftse-all-world-ucits-etf-usd-dist-b7nllh2",
             "Vanguard FTSE All-World UCITS ETF (VWRL, LSE, GBP)"),
}

# Maximum age in days of the figure's own date, relative to the run date.
MAX_AGE = {"etf": 5, "vix": 5, "hy_oas": 6, "breadth": 5, "aaii_bear": 9,
           "cape_spx": 40, "ilg_real": 9,
           "pe_msci": 45}  # MSCI factsheet: month-end figure, published a few days into the next month

# Plausible bounds. Outside these, the parser has probably read the wrong cell.
BOUNDS = {"vix": (5, 120), "hy_oas": (1, 25), "breadth": (0, 100),
          "aaii_bear": (5, 85), "cape_spx": (5, 60), "ilg_real": (-5, 8),
          "pe_msci": (5, 60), "etf": (1, 100000)}

# Week-on-week moves beyond these are flagged for a second look (not rejected).
MAX_WEEK_MOVE = {"etf": 0.12, "vix": 0.60, "hy_oas": 0.35, "breadth": 0.40,
                 "aaii_bear": 0.45, "cape_spx": 0.12, "ilg_real": 0.30,
                 "pe_msci": 0.15}

# Two sources for the same figure must agree within this fraction.
CROSS_TOL = {"etf": 0.015, "vix": 0.02}


def session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept-Language": "en-GB,en;q=0.9"})
    return s


S = session()


def get(url: str, **kw) -> requests.Response:
    r = S.get(url, timeout=TIMEOUT, **kw)
    r.raise_for_status()
    return r


def row(id_, value=None, asof=None, source="", url="", method="", unit="",
        detail=None, error=None):
    return {"id": id_, "value": value, "asof": asof, "unit": unit,
            "source": source, "url": url, "method": method,
            "status": "failed" if value is None else "ok", "flags": [],
            "error": error, "detail": detail or {}}


# ------------------------------------------------------------------ parsers --
# Parsers take raw text/bytes and return data, so they can be tested offline.

def parse_yahoo_chart(js: dict) -> tuple[pd.Series, str]:
    """Daily closes (index = date) and the currency code from a v8 chart reply."""
    res = js["chart"]["result"][0]
    cur = res["meta"].get("currency", "")
    ts = res["timestamp"]
    closes = res["indicators"]["quote"][0]["close"]
    tz = res["meta"].get("exchangeTimezoneName", "UTC")
    idx = pd.to_datetime(ts, unit="s", utc=True).tz_convert(tz).date
    s = pd.Series(closes, index=idx, dtype="float64").dropna()
    s = s[~s.index.duplicated(keep="last")]
    return s, cur


def to_gbp(series: pd.Series, currency: str) -> pd.Series:
    if currency == "GBp" or currency == "GBX":
        return series / 100.0
    if currency == "GBP":
        return series
    raise ValueError(f"unexpected currency {currency!r}")


def parse_hl_quote(html: str) -> dict:
    """Quote from a Hargreaves Lansdown share page, all prices in GBP.

    The page embeds its data as JSON (<script id="__NEXT_DATA__">). Under
    props.pageProps.investmentDetails: 'close' is the previous session's close and
    'change' is the last session's move from it, so close + change is the latest
    price; once the market has shut, that is the closing price. 'sell'/'buy' are
    the dealing spread, not a close. HL gives no date for these figures.
    """
    m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html, re.S)
    if not m:
        raise ValueError("no __NEXT_DATA__ on page")
    d = json.loads(m.group(1))["props"]["pageProps"]["investmentDetails"]

    def gbp(p: dict) -> float:
        cur = p.get("currency")
        if cur in ("GBX", "GBp"):
            return float(p["value"]) / 100.0
        if cur == "GBP":
            return float(p["value"])
        raise ValueError(f"unexpected HL currency {cur!r}")

    prev = gbp(d["close"])
    return {"epic": d.get("epicCode"), "currency": d["close"]["currency"],
            "previous_close": round(prev, 4), "last": round(prev + gbp(d["change"]["price"]), 4),
            "sell": round(gbp(d["sell"]), 4), "buy": round(gbp(d["buy"]), 4),
            "market_status": d["exchange"]["market_status"],
            "page_time": d["exchange"]["current_timestamp"]}


def parse_cboe_vix(text: str) -> tuple[dt.date, float]:
    df = pd.read_csv(io.StringIO(text))
    df.columns = [c.strip().upper() for c in df.columns]
    last = df.iloc[-1]
    return pd.to_datetime(last["DATE"]).date(), float(last["CLOSE"])


def parse_fred_csv(text: str) -> pd.Series:
    df = pd.read_csv(io.StringIO(text))
    date_col = df.columns[0]
    val_col = df.columns[1]
    df[val_col] = pd.to_numeric(df[val_col], errors="coerce")
    df = df.dropna(subset=[val_col])
    df[date_col] = pd.to_datetime(df[date_col]).dt.date
    return df.set_index(date_col)[val_col]


def parse_shiller_link(html: str) -> str:
    """The current ie_data.xls link on shillerdata.com's home page.

    The file's address carries a version that changes with each update, so it is
    read from the page each time. (Older fixed copies, e.g. econ.yale.edu, are stale.)
    """
    links = re.findall(r'href="([^"]*ie_data\.xls[^"]*)"', html)
    if not links:
        raise ValueError("no ie_data.xls link on shillerdata.com")
    if len(set(links)) > 1:
        raise ValueError(f"several ie_data.xls links on shillerdata.com: {sorted(set(links))}")
    u = html_lib.unescape(links[0])
    return "https:" + u if u.startswith("//") else u


def parse_shiller_rows(raw: pd.DataFrame) -> tuple[dt.date, float, dict]:
    """Latest CAPE from the 'Data' sheet of Shiller's ie_data.xls (read with header=None).

    The header row has 'Date' in the first column and 'CAPE' further along. Dates are
    stored as numbers, year.month: 2026.1 is October, 2026.11 November. The 'Date
    Fraction' column (year + (month - 0.5) / 12) must agree, which catches a misread month.
    """
    hdr = next((i for i in range(min(len(raw), 20)) if str(raw.iat[i, 0]).strip() == "Date"), None)
    if hdr is None:
        raise ValueError("no 'Date' header row")
    names = [str(x).strip() for x in raw.iloc[hdr].tolist()]
    if "CAPE" not in names or "Fraction" not in names:
        raise ValueError(f"header row lacks CAPE or Fraction: {names}")
    ci, fi = names.index("CAPE"), names.index("Fraction")
    df = raw.iloc[hdr + 1:, [0, fi, ci]].apply(pd.to_numeric, errors="coerce").dropna()
    if df.empty:
        raise ValueError("no CAPE values")
    ym, frac, cape = (float(x) for x in df.iloc[-1])
    year = int(ym)
    month = round((ym - year) * 100)
    if not 1 <= month <= 12 or abs(year + (month - 0.5) / 12 - frac) > 0.01:
        raise ValueError(f"date {ym} and date fraction {frac} disagree")
    prev = float(df.iloc[-2, 2]) if len(df) > 1 else None
    return dt.date(year, month, 1), cape, {"previous_month": prev}


def parse_shiller_xls(content: bytes) -> tuple[dt.date, float, dict]:
    return parse_shiller_rows(pd.read_excel(io.BytesIO(content), sheet_name="Data", header=None))


def parse_ishares_characteristic(html: str, datapoint: str, label: str) -> tuple[float, dt.date]:
    """Read one portfolio characteristic from an iShares product page.

    Since late 2026 the pages are React-rendered. Each figure in the table is
    tagged with a webqc-datapoint attribute, e.g. for 'fundamentalsAndRisk-realYield':
      <span webqc-datapoint="...-label">Real Yield ...</span>
      <div webqc-datapoint="...-asOf">as of 26/Nov/2026</div>
      <span webqc-datapoint="...">2.07</span>
    The page also embeds the same figure as JSON ({"formattedValue":"2.07",
    "formattedAsOfDate":"26/Nov/2026",...,"fullName":"fundamentalsAndRisk.realYield"}).
    We read the displayed figure, check its label reads as expected, and require the
    embedded copy (when present) to agree. (Searching for the label text alone no
    longer works: it first appears in a translation dictionary.)
    """
    dp = re.escape(datapoint)
    lab = re.search(rf'webqc-datapoint="{dp}-label"[^>]*>(.*?)<[^<>]*webqc-datapoint="{dp}-asOf"', html, re.S)
    if not lab:
        raise ValueError(f"datapoint {datapoint!r} not on page")
    shown = " ".join(re.sub(r"<[^>]*>", " ", re.sub(r"<svg.*?</svg>", "", lab.group(1), flags=re.S)).split())
    if shown != label:
        raise ValueError(f"datapoint {datapoint!r} is labelled {shown!r}, expected {label!r}")
    d = re.search(rf'webqc-datapoint="{dp}-asOf"[^>]*>\s*as of\s*([0-3]?\d/[A-Za-z]{{3}}/\d{{4}})\s*<', html)
    v = re.search(rf'<span[^>]*webqc-datapoint="{dp}"[^>]*>\s*(-?\d+(?:\.\d+)?)\s*%?\s*</span>', html)
    if not d or not v:
        raise ValueError(f"value or date for {label!r} not found")
    emb = re.search(r'\{"name":"[^"]*",[^{}]*"fullName":"%s"\}' % re.escape(datapoint.replace("-", ".", 1)),
                    html_lib.unescape(html))
    if emb:
        e = json.loads(emb.group(0))
        if (e.get("formattedValue"), e.get("formattedAsOfDate")) != (v.group(1), d.group(1)):
            raise ValueError(f"displayed {v.group(1)} ({d.group(1)}) and embedded "
                             f"{e.get('formattedValue')} ({e.get('formattedAsOfDate')}) disagree")
    asof = dt.datetime.strptime(d.group(1), "%d/%b/%Y").date()
    return float(v.group(1)), asof


def parse_msci_fundamentals(text: str) -> tuple[dt.date, float, dict]:
    """MSCI World P/E from page 1 of MSCI's index factsheet, as layout-mode text.

    Laid out, the performance table and the FUNDAMENTALS table share lines:
      INDEX PERFORMANCE ... (OCT 30, 2026)            FUNDAMENTALS  (OCT 30, 2026)
      ... 1 Mo ... Since                               Div Yld (%)  P/E  P/E Fwd  P/BV
      MSCI World   -0.75 ... 8.98 (8 returns)          1.54  22.29  17.38  4.06
    so the line labelled exactly 'MSCI World' carries 8 returns then 4 fundamentals.
    """
    if "MSCI World Index (USD)" not in text:
        raise ValueError("not the MSCI World Index (USD) factsheet")
    m = re.search(r"FUNDAMENTALS\s*\(([A-Z]{3})\s+(\d{1,2}),\s+(\d{4})\)", text)
    if not m:
        raise ValueError("FUNDAMENTALS heading not found")
    asof = dt.datetime.strptime(f"{m.group(1).title()} {m.group(2)} {m.group(3)}", "%b %d %Y").date()
    after = text[m.end():]
    if not re.search(r"Div Yld \(%\)\s+P/E\s+P/E Fwd\s+P/BV", after.split("MSCI World", 1)[0]):
        raise ValueError("fundamentals columns are not Div Yld, P/E, P/E Fwd, P/BV")
    line = re.search(r"^\s*MSCI World(\s+-?\d+(?:\.\d+)?)+\s*$", after, re.M)
    if not line:
        raise ValueError("no 'MSCI World' row after FUNDAMENTALS")
    nums = [float(x) for x in re.findall(r"-?\d+(?:\.\d+)?", line.group(0))]
    if len(nums) != 12:
        raise ValueError(f"'MSCI World' row has {len(nums)} numbers, expected 8 returns + 4 fundamentals")
    dy, pe, pe_fwd, pbv = nums[8:]
    return asof, pe, {"div_yield": dy, "pe_forward": pe_fwd, "price_to_book": pbv}


def parse_aaii_xls(content: bytes) -> tuple[dt.date, float, float | None]:
    """Latest (date, bearish %, previous week's bearish %) from AAII sentiment.xls."""
    raw = pd.read_excel(io.BytesIO(content), header=None)
    # Find the header row containing 'Bearish'.
    hdr = None
    for i in range(min(len(raw), 15)):
        vals = [str(x).strip().lower() for x in raw.iloc[i].tolist()]
        if "bearish" in vals:
            hdr = i
            break
    if hdr is None:
        raise ValueError("no 'Bearish' header row")
    df = raw.iloc[hdr + 1:].copy()
    df.columns = [str(x).strip().lower() for x in raw.iloc[hdr].tolist()]
    date_col = df.columns[0]
    df[date_col] = pd.to_datetime(df[date_col], errors="coerce")
    df["bearish"] = pd.to_numeric(df["bearish"], errors="coerce")
    df = df.dropna(subset=[date_col, "bearish"]).sort_values(date_col)
    last, prev = df.iloc[-1], (df.iloc[-2] if len(df) > 1 else None)
    f = lambda x: round(float(x) * 100, 1) if float(x) <= 1 else round(float(x), 1)
    return last[date_col].date(), f(last["bearish"]), (f(prev["bearish"]) if prev is not None else None)


def breadth_from_closes(closes: pd.DataFrame, min_valid=200) -> dict:
    """Share of columns whose last close is above their own 200-session simple average."""
    above = total = 0
    last_dates = []
    for col in closes.columns:
        s = closes[col].dropna()
        if len(s) < min_valid:
            continue
        ma = s.iloc[-200:].mean()
        total += 1
        last_dates.append(s.index[-1])
        if s.iloc[-1] > ma:
            above += 1
    if total == 0:
        raise ValueError("no constituents with 200 sessions of data")
    asof = pd.Series(last_dates).mode().iloc[0]
    stale = sum(1 for d in last_dates if d != asof)
    return {"above": above, "total": total, "pct": round(100 * above / total, 1),
            "asof": pd.Timestamp(asof).date(), "not_on_latest_date": stale}


# ----------------------------------------------------------------- fetchers --

def fetch_etf(prefix: str, yahoo: str, hl_url: str, name: str) -> list[dict]:
    url = (f"https://query2.finance.yahoo.com/v8/finance/chart/{yahoo}"
           "?range=13mo&interval=1d&includeAdjustedClose=true")
    lvl = row(f"{prefix}_level", source=f"Yahoo Finance chart data ({yahoo})", url=url,
              method="Latest daily close, converted to GBP", unit="GBP")
    peak = row(f"{prefix}_peak", source=f"Yahoo Finance chart data ({yahoo})", url=url,
               method="Highest daily close in the 52 weeks to the latest close", unit="GBP")
    try:
        s, cur = parse_yahoo_chart(get(url).json())
        s = to_gbp(s, cur)
        last_d = s.index[-1]
        window = s[s.index > last_d - dt.timedelta(days=364)]
        hi_d = window.idxmax()
        for r, v, d in ((lvl, s.iloc[-1], last_d), (peak, window.max(), last_d)):
            r.update(value=round(float(v), 4), asof=str(d), status="ok")
        lvl["detail"] = {"yahoo_currency": cur, "name": name,
                         "previous_closes": {str(k): round(float(v), 4) for k, v in s.iloc[-6:-1].items()}}
        peak["detail"] = {"high_set_on": str(hi_d), "sessions_in_window": int(len(window))}
    except Exception as e:  # noqa: BLE001
        for r in (lvl, peak):
            r["error"] = f"Yahoo: {e}"
        return [lvl, peak]

    # Cross-check against Hargreaves Lansdown. HL's prices carry no date, so both of
    # its figures must match: its latest price against Yahoo's latest close, and its
    # previous close against Yahoo's close the session before. Two matches pin the dates.
    try:
        q = parse_hl_quote(get(hl_url).text)
        lvl["detail"]["hl"] = {"url": hl_url, **q}
        ticker = yahoo.split(".")[0]
        if q["epic"] != ticker:
            raise ValueError(f"HL page is for {q['epic']!r}, expected {ticker!r}")
        if q["market_status"] != "close":
            lvl["flags"].append(f"HL shows the market {q['market_status']!r}, so its price is live, "
                                "not a close: second-source check skipped")
        else:
            for what, hv, yv, yd in (("latest", q["last"], float(s.iloc[-1]), s.index[-1]),
                                     ("previous", q["previous_close"], float(s.iloc[-2]), s.index[-2])):
                diff = abs(hv / yv - 1)
                lvl["detail"]["hl"][f"{what}_diff"] = round(diff, 4)
                if diff > CROSS_TOL["etf"]:
                    lvl["flags"].append(f"HL {what} close £{hv} and Yahoo's for {yd} £{round(yv, 4)} "
                                        f"differ by {diff:.1%}")
    except Exception as e:  # noqa: BLE001
        lvl["detail"]["hl"] = {"url": hl_url, "error": str(e)}
        lvl["flags"].append("second source (HL) unavailable, so the close is single-sourced")
    return [lvl, peak]


def fetch_vix() -> dict:
    url = "https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv"
    r = row("vix", source="Cboe VIX daily history", url=url, method="Latest daily close")
    try:
        d, v = parse_cboe_vix(get(url).text)
        r.update(value=round(v, 2), asof=str(d))
    except Exception as e:  # noqa: BLE001
        r["error"] = f"Cboe: {e}"
    furl = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=VIXCLS"
    try:
        fs = parse_fred_csv(get(furl, headers=FRED_HEADERS).text)
        r["detail"]["fred"] = {"url": furl, "latest": str(fs.index[-1]), "value": float(fs.iloc[-1])}
        if r["value"] is None:
            # Cboe failed: FRED is the same official Cboe close, published a day later.
            r.update(value=round(float(fs.iloc[-1]), 2), asof=str(fs.index[-1]),
                     source="FRED VIXCLS (Cboe close)", url=furl, error=None)
            r["flags"].append("Cboe file unavailable; used FRED's copy of the Cboe close")
        else:
            d = dt.date.fromisoformat(r["asof"])
            if d in fs.index:
                diff = abs(float(fs.loc[d]) / r["value"] - 1)
                if diff > CROSS_TOL["vix"]:
                    r["flags"].append(f"Cboe and FRED VIX for {d} differ by {diff:.1%}")
    except Exception as e:  # noqa: BLE001
        r["detail"]["fred"] = {"url": furl, "error": str(e)}
    return r


def fetch_hy_oas() -> dict:
    url = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=BAMLH0A0HYM2"
    r = row("hy_oas", source="FRED BAMLH0A0HYM2", url=url, unit="%",
            method="Latest daily value of the ICE BofA US High Yield OAS")
    try:
        s = parse_fred_csv(get(url, headers=FRED_HEADERS).text)
        r.update(value=round(float(s.iloc[-1]), 2), asof=str(s.index[-1]))
        r["detail"] = {"last_10": {str(k): float(v) for k, v in s.iloc[-10:].items()},
                       "max_last_60_sessions": float(s.iloc[-60:].max())}
    except Exception as e:  # noqa: BLE001
        r["error"] = f"FRED: {e}"
    return r


def fetch_cape() -> dict:
    # multpl.com (the previous source, which republishes this series) refused all
    # connections in Nov 2026, from both a home network and GitHub Actions.
    home = "https://shillerdata.com/"
    r = row("cape_spx", source="Robert Shiller, ie_data.xls (shillerdata.com)", url=home, unit="x",
            method="CAPE column, latest monthly row; dated the 1st of that month")
    try:
        url = parse_shiller_link(get(home).text)
        r["url"] = url
        d, v, det = parse_shiller_xls(get(url).content)
        r.update(value=round(v, 1), asof=str(d))
        r["detail"] = {"cape_unrounded": round(v, 4), **det,
                       "note": "Shiller's latest month uses a part-month price and estimated "
                               "CPI, and is revised later"}
    except Exception as e:  # noqa: BLE001
        r["error"] = f"Shiller: {e}"
    return r


ISHARES_QS = "?switchLocale=y&siteEntryPassthrough=true"


def fetch_ishares(id_, product_url, datapoint, label, source, method, unit) -> dict:
    url = product_url + ISHARES_QS
    r = row(id_, source=source, url=url, method=method, unit=unit)
    try:
        v, d = parse_ishares_characteristic(get(url).text, datapoint, label)
        r.update(value=round(v, 2), asof=str(d))
    except Exception as e:  # noqa: BLE001
        r["error"] = f"iShares: {e}"
    return r


def fetch_ilg_real() -> dict:
    return fetch_ishares(
        "ilg_real",
        "https://www.ishares.com/uk/individual/en/products/251717/ishares-indexlinked-gilts-ucits-etf",
        "fundamentalsAndRisk-realYield", "Real Yield",
        "iShares £ Index-Linked Gilts UCITS ETF (portfolio real yield)",
        "Portfolio characteristics: Real Yield", "%")


MSCI_WORLD_FACTSHEET = "https://www.msci.com/documents/10199/178e6643-6ae6-47b9-82be-e1fc565ededb"


def fetch_pe_msci() -> dict:
    # MSCI World trailing P/E from MSCI's own monthly index factsheet (USD).
    url = MSCI_WORLD_FACTSHEET
    r = row("pe_msci", source="MSCI World Index (USD) factsheet", url=url, unit="x",
            method="Fundamentals table, P/E (trailing), MSCI World row; month-end figure")
    try:
        from pypdf import PdfReader
        pdf = PdfReader(io.BytesIO(get(url).content))
        d, pe, det = parse_msci_fundamentals(pdf.pages[0].extract_text(extraction_mode="layout"))
        r.update(value=round(pe, 2), asof=str(d))
        r["detail"] = det
    except Exception as e:  # noqa: BLE001
        r["error"] = f"MSCI: {e}"
    return r


def fetch_aaii() -> dict:
    url = "https://www.aaii.com/files/surveys/sentiment.xls"
    r = row("aaii_bear", source="AAII Sentiment Survey (sentiment.xls)", url=url, unit="%",
            method="Bearish share in the latest weekly survey")
    try:
        d, bear, prev = parse_aaii_xls(get(url).content)
        r.update(value=bear, asof=str(d))
        r["detail"] = {"previous_week": prev}
    except Exception as e:  # noqa: BLE001
        r["error"] = f"AAII: {e}"
    return r


def sp500_tickers() -> tuple[list[str], str]:
    url = "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"
    tables = pd.read_html(io.StringIO(get(url).text))
    tick = tables[0]["Symbol"].astype(str).str.replace(".", "-", regex=False).tolist()
    return tick, url


def fetch_breadth() -> dict:
    r = row("breadth", source="Own calculation from Yahoo Finance daily closes",
            url="https://en.wikipedia.org/wiki/List_of_S%26P_500_companies", unit="%",
            method="Share of current S&P 500 members whose latest close is above "
                   "their 200-session simple moving average")
    try:
        import yfinance as yf
        tickers, _ = sp500_tickers()
        if not 490 <= len(tickers) <= 510:
            raise ValueError(f"constituent list has {len(tickers)} names")
        data = yf.download(tickers, period="14mo", interval="1d", auto_adjust=False,
                           threads=True, progress=False, group_by="column")
        b = breadth_from_closes(data["Close"])
        r.update(value=b["pct"], asof=str(b["asof"]))
        r["detail"] = {k: v for k, v in b.items() if k != "asof"}
        r["detail"]["constituents_listed"] = len(tickers)
        if b["total"] < 480:
            r["flags"].append(f"only {b['total']} of {len(tickers)} stocks had enough price history")
        if b["not_on_latest_date"] > 25:
            r["flags"].append(f"{b['not_on_latest_date']} stocks had no close on {b['asof']}")
    except Exception as e:  # noqa: BLE001
        r["error"] = f"breadth: {e}"
    return r


# ------------------------------------------------------------------- checks --

def kind(id_: str) -> str:
    return "etf" if id_.split("_")[0] in ETFS else id_


def apply_checks(rows: list[dict], run_date: dt.date, previous: dict[str, dict]) -> None:
    by_id = {r["id"]: r for r in rows}
    for r in rows:
        if r["value"] is None:
            r["status"] = "failed"
            continue
        k = kind(r["id"])
        v = r["value"]
        if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
            r.update(value=None, status="failed", error="value is not a number")
            continue
        lo, hi = BOUNDS.get(k, (-math.inf, math.inf))
        if not lo <= v <= hi:
            r["flags"].append(f"value {v} outside plausible range {lo}–{hi}")
        age = (run_date - dt.date.fromisoformat(r["asof"])).days
        if age > MAX_AGE.get(k, 9):
            r["flags"].append(f"figure is {age} days old (limit {MAX_AGE.get(k, 9)})")
        if age < 0:
            r["flags"].append("figure is dated in the future")
        p = previous.get(r["id"])
        if p and p.get("value"):
            move = v / p["value"] - 1
            r["detail"]["previous"] = {"value": p["value"], "asof": p.get("asof"),
                                       "change": round(move, 4)}
            if abs(move) > MAX_WEEK_MOVE.get(k, 0.5):
                r["flags"].append(f"changed {move:+.1%} since the previous run")
            if p.get("asof") == r["asof"] and p["value"] != v:
                r["flags"].append("same date as last run but a different value (source revised?)")

    # The peak can never be below the level.
    for pre in ETFS:
        lv, pk = by_id.get(f"{pre}_level"), by_id.get(f"{pre}_peak")
        if lv and pk and lv["value"] is not None and pk["value"] is not None:
            if pk["value"] < lv["value"] - 1e-9:
                pk["flags"].append("52-week high is below the latest close")
            lv["detail"]["drawdown"] = round(lv["value"] / pk["value"] - 1, 4)

    # The three funds hold overlapping global portfolios: their weekly moves
    # should be close. A big gap points to a bad price, not a real divergence.
    moves = {}
    for pre in ETFS:
        lv = by_id.get(f"{pre}_level")
        if lv and lv["value"] is not None and "previous" in lv["detail"]:
            moves[pre] = lv["detail"]["previous"]["change"]
    if len(moves) >= 2:
        spread = max(moves.values()) - min(moves.values())
        if spread > 0.03:
            txt = ", ".join(f"{k.upper()} {v:+.1%}" for k, v in moves.items())
            for pre in moves:
                by_id[f"{pre}_level"]["flags"].append(f"weekly moves disagree by {spread:.1%} ({txt})")

    for r in rows:
        if r["value"] is not None:
            r["status"] = "check" if r["flags"] else "ok"


# --------------------------------------------------------------------- main --

def run(only: set[str] | None) -> dict:
    run_date = dt.datetime.now(dt.timezone.utc).date()
    jobs = []
    for pre, (y, s, n) in ETFS.items():
        jobs.append((f"{pre}_level", lambda pre=pre, y=y, s=s, n=n: fetch_etf(pre, y, s, n)))
    jobs += [("vix", fetch_vix), ("hy_oas", fetch_hy_oas), ("cape_spx", fetch_cape),
             ("ilg_real", fetch_ilg_real), ("pe_msci", fetch_pe_msci),
             ("aaii_bear", fetch_aaii), ("breadth", fetch_breadth)]
    rows: list[dict] = []
    for id_, fn in jobs:
        if only and id_ not in only and id_.replace("_level", "") not in only:
            continue
        try:
            out = fn()
            rows.extend(out if isinstance(out, list) else [out])
        except Exception as e:  # noqa: BLE001  (a bug in one fetcher must not stop the rest)
            rows.append(row(id_, error=f"unhandled: {e}\n{traceback.format_exc(limit=3)}"))

    # Compare each row with its most recent good value from an earlier run,
    # so one failed week doesn't leave next week with nothing to compare against.
    previous: dict[str, dict] = {}
    for path in sorted(DATA_DIR.glob("20??-??-??.json"), reverse=True):
        if path.stem >= str(run_date):
            continue
        try:
            for r in json.loads(path.read_text())["rows"]:
                if r.get("value") is not None and r["id"] not in previous:
                    previous[r["id"]] = r
        except Exception:  # noqa: BLE001
            continue
    apply_checks(rows, run_date, previous)
    summary = {s: sum(1 for r in rows if r["status"] == s) for s in ("ok", "check", "failed")}
    return {"generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "run_date": str(run_date), "summary": summary, "rows": rows,
            "not_fetched_here": ["fms_cash", "fed", "earnings"],
            "note": "Candidate figures for review. Not written to the dashboard by this script."}


# ---------------------------------------------------------------- selftest --

def selftest() -> None:
    js = {"chart": {"result": [{"meta": {"currency": "GBp", "exchangeTimezoneName": "Europe/London"},
          "timestamp": [1764316800, 1764576000], "indicators": {"quote": [{"close": [11000.0, 11250.0]}]}}]}}
    s, cur = parse_yahoo_chart(js)
    assert cur == "GBp" and to_gbp(s, cur).iloc[-1] == 112.5
    try:
        to_gbp(s, "USD"); raise AssertionError("USD should be rejected")
    except ValueError:
        pass
    # Trimmed from the real HL LGGG page (fetched Sun 2026-11-29): quoted in pence (GBX).
    hl = ('<script id="__NEXT_DATA__" type="application/json">{"props":{"pageProps":{"investmentDetails":'
          '{"sedol":"BF5CY25","epicCode":"LGGG","sell":{"currency":"GBX","value":2010},'
          '"buy":{"currency":"GBX","value":2011},"change":{"percent":0.79,"price":{"currency":"GBX","value":15.8}},'
          '"close":{"value":1996.2,"currency":"GBX"},"currency":"GBX","exchange":{"auction_status":"close",'
          '"current_timestamp":"2026-11-29T13:55:33.000+00:00","is_trading_day":false,"market_status":"close"}}}}}</script>')
    q = parse_hl_quote(hl)
    # Yahoo's closes for 26 and 27 Nov were 1,996.2p and 2,012.0p.
    assert (q["epic"], q["previous_close"], q["last"], q["sell"], q["market_status"]) == ("LGGG", 19.962, 20.12, 20.10, "close"), q
    try:
        parse_hl_quote(hl.replace('"GBX"', '"USD"')); raise AssertionError("USD should be rejected")
    except ValueError:
        pass
    d, v = parse_cboe_vix("DATE,OPEN,HIGH,LOW,CLOSE\n11/26/2026,25,26,24,25.1\n11/27/2026,24,25,23,23.81\n")
    assert (str(d), v) == ("2026-11-27", 23.81)
    fs = parse_fred_csv("observation_date,BAMLH0A0HYM2\n2026-11-25,3.77\n2026-11-26,3.77\n2026-11-27,\n")
    assert str(fs.index[-1]) == "2026-11-26" and fs.iloc[-1] == 3.77
    # Excerpt of the real FRED file (fetched 2026-11-29).
    fs = parse_fred_csv("observation_date,BAMLH0A0HYM2\n2026-11-24,3.72\n2026-11-25,3.77\n2026-11-26,3.77\n")
    assert (str(fs.index[-1]), float(fs.iloc[-1])) == ("2026-11-26", 3.77)
    assert FRED_HEADERS["User-Agent"] != UA  # FRED resets browser-UA script requests
    # Real shillerdata.com link (2026-11-29) and header + last rows of ie_data.xls 'Data' sheet.
    assert parse_shiller_link('<a href="//img1.wsimg.com/blobby/go/e5e77e0b-59d1-44d9-ab25-4763ac982e53/downloads/'
                              '249997aa-1eef-4237-93ec-2d319f7881ab/ie_data.xls?ver=1794837439406">Data</a>') == (
        "https://img1.wsimg.com/blobby/go/e5e77e0b-59d1-44d9-ab25-4763ac982e53/downloads/"
        "249997aa-1eef-4237-93ec-2d319f7881ab/ie_data.xls?ver=1794837439406")
    nan = float("nan")
    sh = pd.DataFrame([
        [nan, "Comp.", "Dividend", "Earnings", "Price", nan, "Rate GS10", "Real", "Real", "Return", "Real", "Scaled", "P/E10 or"],
        ["Date", "P", "D", "E", "CPI", "Fraction", "Rate GS10", "Price", "Dividend", "Price", "Earnings", "Earnings", "CAPE"],
        [2026.09, 7669.414286, 81.9895, 295.5184, 337.511, 2026.708333, 4.99, 7712.549, 82.45, 5274730.2, 297.18, 203246.3, 40.268315],
        [2026.1, 7726.692727, nan, nan, 338.7765, 2026.791667, 5.13, 7741.124, nan, 5294273.2, nan, nan, 40.117401],
        [2026.11, 7619.38, nan, nan, 339.40925, 2026.875, 4.88, 7619.38, nan, 5211010.5, nan, nan, 39.374477],
        ["Note", nan, nan, nan, nan, nan, nan, nan, nan, nan, nan, nan, nan]])
    d, v, det = parse_shiller_rows(sh)
    assert (d, round(v, 2), round(det["previous_month"], 2)) == (dt.date(2026, 11, 1), 39.37, 40.12)
    d, _, _ = parse_shiller_rows(sh.iloc[:4])  # last row 2026.1 must read as October, not January
    assert d == dt.date(2026, 10, 1)
    try:
        bad = sh.copy(); bad.iat[4, 5] = 2026.125
        parse_shiller_rows(bad); raise AssertionError("month/fraction mismatch should fail")
    except ValueError:
        pass
    # Excerpts of the real iShares pages (fetched from GitHub Actions, 2026-11-29),
    # trimmed: label/as-of/value cells, plus the embedded JSON copy of the figure.
    ish = ('<th><span class="caption" webqc-datapoint="fundamentalsAndRisk-realYield-label"><span>Real<!-- --> </span>'
           '<span class="lastword-and-tip"><span>Yield</span><span class="tip-inline"><button aria-label="Real Yield More Info">'
           '<svg width="16" height="16"><path d="M8 16C10"></path></svg></button></span></span></span><span>'
           '<div class="as-of-date oneds-body-s-compact" webqc-datapoint="fundamentalsAndRisk-realYield-asOf" '
           'data-id="fundamentalsAndRisk-realYield-asOf">as of 26/Nov/2026</div></span></th>'
           '<td class="data oneds-body-l-bold" webqc-datapoint="fundamentalsAndRisk-realYield" tabindex="-1" '
           'data-id="fundamentalsAndRisk-realYield-data"><span class="" data-id="fundamentalsAndRisk-realYield-data" '
           'webqc-datapoint="fundamentalsAndRisk-realYield">2.07</span></td>'
           '<x data="{&quot;name&quot;:&quot;realYield&quot;,&quot;asOfDate&quot;:20261126,&quot;formattedAsOfDate&quot;:'
           '&quot;26/Nov/2026&quot;,&quot;formattedValue&quot;:&quot;2.07&quot;,&quot;label&quot;:&quot;Real Yield&quot;,'
           '&quot;value&quot;:2.06801,&quot;fullName&quot;:&quot;fundamentalsAndRisk.realYield&quot;}">')
    # The label text first appears in a translation dictionary; the parser must not be fooled by it.
    decoy = '&quot;label.yielddata.realyieldtomaturity&quot;:[{&quot;text&quot;:&quot;Real Yield to Maturity&quot;}]'
    assert parse_ishares_characteristic(decoy + ish, "fundamentalsAndRisk-realYield", "Real Yield") == (2.07, dt.date(2026, 11, 26))
    pe = ('<span class="caption" webqc-datapoint="fundamentalsAndRisk-priceEarnings-label"><span>P/E<!-- --> </span>'
          '<span class="lastword-and-tip"><span>Ratio</span></span></span><span><div class="as-of-date oneds-body-s-compact" '
          'webqc-datapoint="fundamentalsAndRisk-priceEarnings-asOf">as of 26/Nov/2026</div></span></th>'
          '<td class="data oneds-body-l-bold" webqc-datapoint="fundamentalsAndRisk-priceEarnings" tabindex="-1">'
          '<span class="" webqc-datapoint="fundamentalsAndRisk-priceEarnings">23.89</span></td>')
    assert parse_ishares_characteristic(pe, "fundamentalsAndRisk-priceEarnings", "P/E Ratio") == (23.89, dt.date(2026, 11, 26))
    for bad, why in ((pe, "P/E Ratio"), (ish.replace("&quot;2.07&quot;", "&quot;2.10&quot;"), "disagree")):
        try:
            parse_ishares_characteristic(bad, "fundamentalsAndRisk-priceEarnings" if bad is pe else "fundamentalsAndRisk-realYield",
                                         "Real Yield"); raise AssertionError(f"should fail: {why}")
        except ValueError:
            pass
    # Layout-mode text from page 1 of the real MSCI World factsheet (data as of 2026-10-30), trimmed.
    fx = ("Index Factsheet\nMSCI World Index (USD)\n"
          "INDEX PERFORMANCE — GROSS RETURNS   (%) (OCT 30, 2026)                     FUNDAMENTALS  (OCT 30, 2026)\n"
          "                                ANNUALIZED\n"
          "              1 Mo   3 Mo   1 Yr   YTD   3 Yr   5 Yr   10 Yr   Since       Div Yld (%)     P/E        P/E Fwd        P/BV\n"
          "                                                       Dec 31, 1987\n\n"
          "  MSCI World                             -0.75     0.66      12.53     11.25      22.80     10.99     13.50      8.98"
          "            1.54        22.29        17.38         4.06\n\n"
          "  MSCI Emerging Markets                  -8.04     -5.39     14.43     13.78      22.86      7.41      8.59      10.20"
          "           2.19        13.68         8.70         2.20\n")
    d, pe, det = parse_msci_fundamentals(fx)
    assert (d, pe, det["pe_forward"]) == (dt.date(2026, 10, 30), 22.29, 17.38), (d, pe, det)
    for bad in (fx.replace("P/E        P/E Fwd", "P/E Fwd        P/E"),   # columns swapped
                fx.replace("      8.98            1.54", "            1.54"),  # a number missing
                fx.replace("MSCI World Index (USD)", "MSCI ACWI Index (USD)")):
        try:
            parse_msci_fundamentals(bad); raise AssertionError("should fail")
        except ValueError:
            pass
    idx = pd.bdate_range("2025-09-01", periods=260)
    up = pd.Series(range(260), index=idx, dtype=float)
    down = pd.Series(range(260, 0, -1), index=idx, dtype=float)
    b = breadth_from_closes(pd.DataFrame({"A": up, "B": down, "C": up.iloc[:100]}))
    assert (b["above"], b["total"], b["pct"]) == (1, 2, 50.0), b
    rows = [row("vwrl_level", 110.0, "2026-11-27", unit="GBP"), row("vwrl_peak", 105.0, "2026-11-27"),
            row("swld_level", 40.0, "2026-11-27"), row("vix", 250.0, "2026-10-01")]
    prev = {"vwrl_level": {"value": 100.0, "asof": "2026-11-20"},
            "swld_level": {"value": 40.0, "asof": "2026-11-20"}}
    apply_checks(rows, dt.date(2026, 11, 28), prev)
    r = {x["id"]: x for x in rows}
    assert any("below the latest close" in f for f in r["vwrl_peak"]["flags"])
    assert any("disagree" in f for f in r["vwrl_level"]["flags"])
    assert any("outside plausible" in f for f in r["vix"]["flags"]) and any("days old" in f for f in r["vix"]["flags"])
    assert r["vix"]["status"] == "check"
    print("selftest passed")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", help="comma-separated row ids or ETF prefixes")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--stdout", action="store_true", help="print instead of writing files")
    a = ap.parse_args()
    if a.selftest:
        selftest()
        return 0
    out = run(set(a.only.split(",")) if a.only else None)
    text = json.dumps(out, indent=1, ensure_ascii=False, default=str)
    if a.stdout or a.only:
        print(text)
    else:
        DATA_DIR.mkdir(exist_ok=True)
        (DATA_DIR / f"{out['run_date']}.json").write_text(text)
        (DATA_DIR / "latest.json").write_text(text)
    print(json.dumps(out["summary"]), file=sys.stderr)
    for r in out["rows"]:
        if r["status"] != "ok":
            print(f"  {r['status']:6} {r['id']}: {r['error'] or '; '.join(r['flags'])}", file=sys.stderr)
    return 0  # failures are data, not a crash: the workflow should still commit the file


if __name__ == "__main__":
    sys.exit(main())
