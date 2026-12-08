"""
update_pnl.py  --  weekly P&L update (run on the laptop that has Bloomberg).

What it does
------------
1. Reads every SUBMITTED trade from the app's database (the same Supabase
   database the web app uses; needs DATABASE_URL, see below).
2. Pulls prices from Bloomberg (xbbg):
     * trade tickers ........ PX_LAST (price change from entry, local currency)
     * Global Market Portfolio ETFs ... total-return index in USD
3. Recomputes every trade's full P&L path from its entry date (pnl_engine.py),
   including stop-loss / take-profit limits and end dates.
4. Replaces the P&L snapshot in the database in ONE transaction, so students
   never see a half-written update. The web app reads this snapshot; it never
   calls Bloomberg.
5. Saves an Excel report next to this script (pnl_reports/).

Because the whole history is recomputed on every run, the update is
idempotent: run it as often as you like, and corrections to a trade (new
ticker, end date, limits) flow through on the next run.

Setup (one time, on the Bloomberg laptop)
-----------------------------------------
    pip install xbbg pandas openpyxl psycopg2-binary
    Put DATABASE_URL=<same Supabase pooler URL as the Streamlit secret> in the
    .env file (see env_loader.py -- no admin rights or OS variables needed).

Usage
-----
    python update_pnl.py                    # normal weekly run
    python update_pnl.py --dry-run          # compute + Excel report, do NOT touch the database
    python update_pnl.py --asof 2026-12-04  # score through a given date
    python update_pnl.py --limit-fill close # exit limits at the breaching close, not at the limit
    python update_pnl.py --gmp-method fixed_mix
    python update_pnl.py --save-prices p.pkl     # keep the Bloomberg pull for offline reruns
    python update_pnl.py --load-prices p.pkl     # rerun without Bloomberg
"""
from __future__ import annotations

import argparse
import re
import sys
from datetime import date, datetime
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

# Load .env BEFORE importing db (db.py reads DATABASE_URL when imported).
try:
    import env_loader
    env_loader.load_env()
except ImportError:
    pass

import performance as perf
import pnl_engine as eng

GMP_FIELD = "TOT_RETURN_INDEX_GROSS_DVDS"
YIELD_GENERIC = re.compile(r"^(GT|GB|GJGB|GUKG|GDBR|GFRN|GSPT|GCAN)\w*\s+Govt$", re.I)


# ---------------------------------------------------------------------------
# Bloomberg access (the only part that needs a terminal)
# ---------------------------------------------------------------------------

def bdh_panel(tickers: list[str], field: str, start: pd.Timestamp, end: pd.Timestamp,
              **overrides) -> pd.DataFrame:
    """Wide DataFrame (date x ticker) of one field. Tickers Bloomberg could not
    return are simply absent from the columns. Fetches in chunks, and falls
    back to one-by-one if a chunk fails, so one bad ticker can't sink the run."""
    from xbbg import blp

    def _one(ts: list[str]) -> pd.DataFrame:
        df = blp.bdh(ts, field, start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d"), **overrides)
        if df is None or len(df) == 0:
            return pd.DataFrame()
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = [c[0] for c in df.columns]
        df.index = pd.to_datetime(df.index)
        return df

    frames = []
    for i in range(0, len(tickers), 40):
        chunk = tickers[i:i + 40]
        try:
            frames.append(_one(chunk))
        except Exception as exc:                      # noqa: BLE001
            print(f"  chunk failed ({exc}); retrying one at a time")
            for t in chunk:
                try:
                    frames.append(_one([t]))
                except Exception as exc2:             # noqa: BLE001
                    print(f"  no data for {t}: {exc2}")
    frames = [f for f in frames if not f.empty]
    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, axis=1, sort=True).sort_index()


def fetch_gmp_tri(gmp: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    """USD total-return index per GMP sleeve, columns = short tickers (VTI, ...)."""
    bbg_to_short = dict(zip(gmp["bbg_ticker"], gmp["ticker"]))
    tri = bdh_panel(list(bbg_to_short), GMP_FIELD, start, end, Currency="USD")
    tri = tri.rename(columns=bbg_to_short)
    # sleeves whose ETF has a short history are spliced onto a proxy (IBIT <- spot bitcoin)
    for _, row in gmp[gmp["backfill_bbg_ticker"].astype(str).str.len() > 0].iterrows():
        t, bf = row["ticker"], row["backfill_bbg_ticker"]
        proxy = bdh_panel([bf], "PX_LAST", start, end, Currency="USD")
        if proxy.empty:
            continue
        proxy = proxy.iloc[:, 0].reindex(tri.index.union(proxy.index)).ffill()
        if t not in tri.columns:
            tri[t] = np.nan
        first = tri[t].first_valid_index()
        if first is None:
            tri[t] = proxy.reindex(tri.index)
        else:
            scale = tri.loc[first, t] / proxy.loc[first]
            tri[t] = tri[t].fillna(proxy.reindex(tri.index) * scale)
    return tri.sort_index()


# ---------------------------------------------------------------------------
# Snapshot construction (no Bloomberg / DB; unit-testable)
# ---------------------------------------------------------------------------

def build_snapshot(trades: list[dict], px: pd.DataFrame, tri: pd.DataFrame,
                   gmp_weights: pd.DataFrame, asof: pd.Timestamp | None = None,
                   limit_fill: str = "limit", gmp_method: str = "market_cap"):
    """Returns (daily_rows, status_rows, bench_rows, report) where report is a
    dict of DataFrames for the Excel file. See pnl_engine for the scoring rules."""
    tri = tri.sort_index().ffill()
    w = gmp_weights.set_index("ticker")["weight"]
    cal_src = tri["VTI"].dropna().index if "VTI" in tri.columns else tri.dropna(how="all").index
    calendar = pd.DatetimeIndex(cal_src)
    if asof is not None:
        calendar = calendar[calendar <= asof]
    if len(calendar) == 0:
        raise ValueError("price calendar is empty")

    px = px.copy()
    px.columns = [eng.normalize_ticker(c) for c in px.columns]
    px = px.loc[:, ~px.columns.duplicated()]
    px = px.reindex(px.index.union(calendar)).sort_index().ffill().reindex(calendar)

    specs = [eng.spec_from_trade(t) for t in trades]
    eng.apply_aliases(specs, eng.load_aliases())
    daily_rows, status_rows, summaries, paths = [], [], [], {}
    last_valid = {c: px[c].last_valid_index() for c in px.columns}

    for spec in specs:
        res = eng.compute_trade_path(spec, px, calendar, limit_fill=limit_fill)
        note = res["note"]
        for leg in spec.legs:
            lv = last_valid.get(leg.ticker)
            if lv is not None and (calendar[-1] - lv).days > 10:
                note = (note + "; " if note else "") + f"{leg.ticker}: prices end {lv.date()} (expired/stale?)"
            if leg.ticker and YIELD_GENERIC.match(leg.ticker):
                note = (note + "; " if note else "") + f"{leg.ticker}: yield-quoted generic, % change is of the yield"
        status_rows.append((
            spec.trade_id, res["state"],
            res["base_date"].date().isoformat() if res["base_date"] is not None else None,
            res["last_date"].date().isoformat() if res["last_date"] is not None else None,
            res["exit_reason"], note or None))
        if res["path"] is not None:
            paths[spec.trade_id] = res["path"]
            for d, r in res["path"].iterrows():
                daily_rows.append((spec.trade_id, d.date().isoformat(), float(r.trade_ret),
                                   float(r.leg1_ret) if np.isfinite(r.leg1_ret) else None,
                                   float(r.leg2_ret) if np.isfinite(r.leg2_ret) else None))
        summaries.append({
            "trade_id": spec.trade_id, "state": res["state"], "entry": res["base_date"],
            "last_date": res["last_date"], "exit_reason": res["exit_reason"],
            "trade_return": (float(res["path"]["trade_ret"].iloc[-1]) if res["path"] is not None else np.nan),
            "note": note})

    # GMP benchmark from the first entry date onward
    gmp_r = eng.gmp_daily_returns(tri, w, method=gmp_method)
    first_base = min((p.index[0] for p in paths.values()), default=calendar[0])
    gmp_r = gmp_r[(gmp_r.index >= first_base) & (gmp_r.index <= calendar[-1])]
    bench_rows = [(d.date().isoformat(), float(v)) for d, v in gmp_r.items()]

    report = {"trades": pd.DataFrame(summaries), "gmp_daily": gmp_r.to_frame(), "calendar_end": calendar[-1]}
    return daily_rows, status_rows, bench_rows, report


# ---------------------------------------------------------------------------

def default_asof() -> pd.Timestamp:
    """Last COMPLETED close: today if it is past 4:30pm US/Eastern on a weekday,
    otherwise the previous day. (Avoids scoring on a half-finished intraday bar.)"""
    from zoneinfo import ZoneInfo
    now = datetime.now(ZoneInfo("America/New_York"))
    d = pd.Timestamp(now.date())
    if now.weekday() >= 5 or (now.hour, now.minute) < (16, 30):
        d -= pd.Timedelta(days=1)
    return d


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--asof", help="score through this date (YYYY-MM-DD); default = latest price date")
    ap.add_argument("--dry-run", action="store_true", help="do everything except write to the database")
    ap.add_argument("--limit-fill", choices=["limit", "close"], default="limit")
    ap.add_argument("--gmp-method", choices=["market_cap", "fixed_mix"], default="market_cap")
    ap.add_argument("--save-prices", help="pickle the Bloomberg pull here")
    ap.add_argument("--load-prices", help="use a pickle from --save-prices instead of Bloomberg")
    args = ap.parse_args()

    import db
    print(f"Database backend: {db.BACKEND}")
    if db.BACKEND != "postgres" and not args.dry_run:
        print("WARNING: no DATABASE_URL found, so this is the LOCAL sqlite file, not the live "
              "database. Add DATABASE_URL to your .env file.")

    trades = [dict(t) for t in db.all_trades() if t["status"] == "submitted" and t["start_date"]]
    print(f"{len(trades)} submitted trades")
    if not trades:
        print("Nothing to score.")
        return 0

    specs = [eng.spec_from_trade(t) for t in trades]
    aliases = eng.load_aliases()
    eng.apply_aliases(specs, aliases)
    if aliases:
        print(f"{len(aliases)} ticker alias(es) loaded from data/ticker_aliases.csv")
    gmp = eng.load_gmp_weights()
    asof = pd.Timestamp(args.asof) if args.asof else default_asof()
    print(f"Scoring through closes on or before {asof.date()}")
    start = min(s.start for s in specs) - pd.Timedelta(days=10)

    if args.load_prices:
        px, tri = pd.read_pickle(args.load_prices)
        print(f"Loaded cached prices from {args.load_prices}")
    else:
        tickers = sorted({t for s in specs for t in eng.trade_tickers(s) if t})
        print(f"Bloomberg: {len(tickers)} trade tickers, {len(gmp)} GMP sleeves ...")
        px = bdh_panel(tickers, "PX_LAST", start, asof)
        # market-cap GMP needs history back to the DWS snapshot date
        gmp_start = pd.Timestamp(eng.GMP_SNAPSHOT_DATE) - pd.Timedelta(days=10)
        tri = fetch_gmp_tri(gmp, gmp_start, asof)
        if args.save_prices:
            pd.to_pickle((px, tri), args.save_prices)
            print(f"Saved prices to {args.save_prices}")

    gmp_missing = [t for t in gmp["ticker"] if t not in tri.columns or tri[t].dropna().empty]
    print(f"GMP sleeves with data: {len(gmp) - len(gmp_missing)} of {len(gmp)}"
          + (f"  MISSING: {', '.join(gmp_missing)} (the rest are renormalised)" if gmp_missing else ""))

    daily_rows, status_rows, bench_rows, report = build_snapshot(
        trades, px, tri, gmp, asof=asof,
        limit_fill=args.limit_fill, gmp_method=args.gmp_method)

    t = report["trades"]
    n_ok = int((t["state"] == "ok").sum())
    n_pending = int((t["state"] == "pending").sum())
    n_missing = int((t["state"] == "no_data").sum())
    asof_date = report["calendar_end"].date().isoformat()
    print(f"\nScored through {asof_date}: {n_ok} priced, {n_pending} pending, {n_missing} with no data")
    if n_missing:
        bad = t[t["state"] == "no_data"].merge(
            pd.DataFrame(trades)[["id", "section", "team", "trade_no"]],
            left_on="trade_id", right_on="id")
        print("\nTrades with NO price data (fix the ticker via Instructor view > Correct a trade):")
        for _, r in bad.iterrows():
            print(f"  {r['section']} / {r['team']} #{r['trade_no']}: {r['note']}")
    notes = t[(t["state"] == "ok") & t["note"].astype(str).str.len().gt(0)]
    if len(notes):
        print(f"\n{len(notes)} priced trades carry notes (see the Excel report / Instructor view).")

    # Excel report
    out_dir = HERE / "pnl_reports"
    out_dir.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    xlsx = out_dir / f"pnl_report_{asof_date}_{stamp}.xlsx"
    meta = pd.DataFrame(trades)[["id", "section", "team", "trade_no", "trade_title"]].rename(columns={"id": "trade_id"})
    with pd.ExcelWriter(xlsx) as xw:
        t.merge(meta, on="trade_id").sort_values("trade_return", ascending=False).to_excel(
            xw, sheet_name="Trades", index=False)
        report["gmp_daily"].to_excel(xw, sheet_name="GMP daily")
    print(f"Excel report: {xlsx}")

    if args.dry_run:
        print("\n--dry-run: database NOT updated.")
        return 0

    note = f"limit_fill={args.limit_fill}; gmp={args.gmp_method}"
    db.init_db()
    db.replace_pnl_snapshot(
        daily_rows, status_rows, bench_rows,
        {"asof_date": asof_date, "n_trades": len(trades), "n_priced": n_ok,
         "n_missing": n_missing, "note": note})
    print(f"Database updated ({len(daily_rows)} daily rows, {len(bench_rows)} benchmark days).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
