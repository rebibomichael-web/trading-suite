#!/usr/bin/env python3
"""Which tickers get their own section in the v2 digest (criteria amendment 4, F3).

TSLA and the indices always; otherwise the swing watchlist and the holdings, both from
the PRIVATE trading-data repo. This repo is public: only ticker names are written, to a
file outside the workspace, and only a count is ever printed.

    python scripts/digest_scope.py TRADING_DATA_DIR OUT.json

Watchlist = the stock keys of swing/ohlcv_cache.json (the whole swing universe;
swing/universe.json holds only the changes to the default list). Holdings = the newest
journal/fidelity/Portfolio_Positions_*.csv that has a Quantity column (a gain/loss export
can carry the same name), options counted as their underlying.
"""
import csv
import datetime as dt
import glob
import json
import os
import re
import sys

ALWAYS = {"TSLA", "SPY", "QQQ", "S&P 500", "Nasdaq", "IWM", "DIA", "Dow"}
ENV = "DIGEST_SCOPE_FILE"


def watchlist(root):
    with open(os.path.join(root, "swing", "ohlcv_cache.json")) as fh:
        return set(json.load(fh)["stocks"])


def holdings(root):
    dated = []
    for path in glob.glob(os.path.join(root, "journal", "fidelity", "Portfolio_Positions_*.csv")):
        m = re.search(r"_([A-Z][a-z]{2}-\d\d-\d{4})", os.path.basename(path))
        if m:
            dated.append((dt.datetime.strptime(m[1], "%b-%d-%Y"), path))
    for _, path in sorted(dated, reverse=True):
        with open(path, encoding="utf-8-sig", newline="") as fh:
            rows = list(csv.DictReader(fh))
        if not rows or "Quantity" not in rows[0]:
            continue
        held = set()
        for r in rows:
            sym = (r.get("Symbol") or "").strip()
            option = re.match(r"-?([A-Z]{1,6})\d{6}[CP]", sym)
            if option:
                held.add(option[1])
            elif re.fullmatch(r"[A-Z.]{1,6}", sym) and (r.get("Quantity") or "").strip():
                held.add(sym)
        return held
    raise FileNotFoundError("no positions export with a Quantity column")


def load():
    """The scope for this run. Without the list: TSLA and the indices only."""
    try:
        with open(os.environ[ENV]) as fh:
            listed = set(json.load(fh))
    except (KeyError, OSError, ValueError) as e:
        print(f"digest v2: no watchlist/holdings list ({type(e).__name__}): "
              "sections for TSLA and the indices only")
        listed = set()
    return ALWAYS | listed


def main():
    root, out = sys.argv[1:3]
    found = set()
    for name, read in (("watchlist", watchlist), ("holdings", holdings)):
        try:
            found |= read(root)
        except Exception as e:
            print(f"::warning::digest scope: {name} not readable ({type(e).__name__})")
    with open(out, "w") as fh:
        json.dump(sorted(found), fh)
    print(f"digest scope: {len(found)} tickers")


if __name__ == "__main__":
    main()
