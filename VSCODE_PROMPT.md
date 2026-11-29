Paste everything below the line into Claude in VS Code, with this folder open.

---

This folder holds a weekly data fetch for my investment dashboard: `fetch.py`, a GitHub Actions workflow, `requirements.txt` and a README. It was written in a sandbox that could not reach the data sites, so the parsers have been tested only against made-up samples. Please:

1. Create a Python virtual environment, install `requirements.txt`, and run `python fetch.py --selftest`.
2. Run `python fetch.py --stdout` and go through every row that is not `ok`. For each failure, fetch the real page or file, find out why, and fix the parser. Typical causes: changed page markup on the iShares pages, Yahoo needing different headers, Stooq now needing an API key, AAII blocking automated downloads, or the multpl table layout.
   - Never make a row pass by estimating, hard-coding a value, reusing an old figure or loosening a check. If a source can't be read reliably, leave the row failing and tell me why.
   - When you fix a parser, add a test to `selftest()` using a short excerpt of the real page.
   - Check that each figure matches what the site shows in a browser: value, date and currency (the ETF prices must be in pounds, not pence).
3. Once it's clean, create a **public** GitHub repository called `buy-the-dip-data` under my account. It must be public so the weekly review can read it without a password; it holds only public market data. Commit everything (including `data/latest.json` from a real run) and push.
4. In the repository's Settings → Actions → General, make sure workflows have "Read and write permissions". Then trigger "Weekly fetch" from the Actions tab, and check that it finishes and commits `data/latest.json`.
5. Tell me the repository's URL, which rows are `ok`, `check` or `failed`, and what you changed.
