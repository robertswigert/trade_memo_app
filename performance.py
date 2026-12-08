"""
performance.py
Portfolio construction, risk/performance metrics and leaderboards built on the
stored P&L snapshot. Pure pandas/numpy (no Streamlit, no database), so the
numbers can be unit-tested and reproduced outside the app.

Conventions
-----------
* A trade's stored P&L is its CUMULATIVE return since inception, as a share of
  the trade's own notional (decimal). Its DAILY return is the day-over-day
  change in that figure, so each trade is a fixed-notional position.
* A trade is "live" from the day after its entry date through its exit date.
  Outside that window its daily return is NaN (not zero): it is not in the book.
* Class and team portfolios are rebalanced daily across the trades that are
  live that day:
    - Equal-weighted (EW): 1/N each.
    - Volatility-weighted (VW): weight ~ 1/sigma, where sigma is the trade's own
      trailing daily volatility (up to 20 days, at least 5, lagged one day so
      there is no look-ahead). Trades with too little history get the median
      sigma of their peers. sigma is floored and each weight is capped at
      5x equal weight, so one quiet trade cannot dominate the book.
* Annualisation uses 252 trading days. Sharpe uses a 0% risk-free rate.
  Samples of a few weeks are short: treat annualised figures as indicative.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

ANN = 252
VOL_WINDOW = 20
VOL_MIN_OBS = 5
SIGMA_FLOOR = 0.0005      # daily (about 0.8% annualised)
WEIGHT_CAP_MULT = 5.0
MIN_DAYS_FOR_RISK = 10    # below this, vol-based metrics are shown as n/a


# ---------------------------------------------------------------------------
# Assembling the panels
# ---------------------------------------------------------------------------

def cum_panel(daily: pd.DataFrame, col: str = "trade_ret") -> pd.DataFrame:
    """daily: long frame with trade_id, pnl_date, trade_ret[, leg1_ret, leg2_ret].
    Returns wide cumulative-return panel (date x trade_id), NaN when not live."""
    if daily.empty:
        return pd.DataFrame()
    d = daily.copy()
    d["pnl_date"] = pd.to_datetime(d["pnl_date"])
    return d.pivot(index="pnl_date", columns="trade_id", values=col).sort_index()


def daily_increments(cum: pd.DataFrame) -> pd.DataFrame:
    """Day-over-day change of cumulative return; NaN on the entry date and
    anywhere the trade is not live."""
    return cum.diff()


def ew_weights(inc: pd.DataFrame) -> pd.DataFrame:
    live = inc.notna()
    return live.astype(float).div(live.sum(axis=1).replace(0, np.nan), axis=0)


def _cap_row(raw: np.ndarray, live: np.ndarray, cap: float) -> np.ndarray:
    """Weights proportional to raw over the live names, no weight above cap
    (water-filling: the excess is spread over the uncapped names)."""
    w = np.where(live, raw, 0.0)
    w = w / w.sum()
    fixed = np.zeros_like(live, dtype=bool)
    for _ in range(20):
        over = (w > cap + 1e-12) & ~fixed
        if not over.any():
            break
        fixed |= over
        free = live & ~fixed
        if not free.any():
            break
        rem = 1.0 - cap * fixed.sum()
        w = np.where(fixed, cap, 0.0)
        w[free] = raw[free] / raw[free].sum() * rem
    return w


def vw_weights(inc: pd.DataFrame) -> pd.DataFrame:
    """Inverse-volatility weights across the trades live on each day."""
    live = inc.notna()
    sigma = inc.rolling(VOL_WINDOW, min_periods=VOL_MIN_OBS).std().shift(1).where(live)
    peer = sigma.median(axis=1)
    sigma = sigma.apply(lambda col: col.fillna(peer)).where(live).clip(lower=SIGMA_FLOOR)
    raw = (1.0 / sigma).to_numpy()
    lv = live.to_numpy()
    out = np.full(inc.shape, np.nan)
    for i in range(len(inc)):
        if not lv[i].any():
            continue
        r = raw[i]
        if not np.isfinite(r[lv[i]]).all():          # no usable sigma yet -> equal weights
            r = np.ones(len(r))
        cap = min(1.0, WEIGHT_CAP_MULT / lv[i].sum())
        out[i] = np.where(lv[i], _cap_row(r, lv[i], cap), np.nan)
    return pd.DataFrame(out, index=inc.index, columns=inc.columns)


def portfolio_returns(inc: pd.DataFrame, scheme: str) -> pd.Series:
    """Daily return of the daily-rebalanced portfolio of live trades.
    NaN on days when no trade is live."""
    if inc.empty:
        return pd.Series(dtype=float)
    w = ew_weights(inc) if scheme == "ew" else vw_weights(inc)
    r = (w * inc).sum(axis=1, min_count=1)
    return r.dropna()


def cumulative(r: pd.Series) -> pd.Series:
    return (1.0 + r).cumprod() - 1.0


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------

def max_drawdown(r: pd.Series) -> float:
    if r.empty:
        return float("nan")
    wealth = pd.concat([pd.Series([1.0]), (1.0 + r.reset_index(drop=True)).cumprod()], ignore_index=True)
    return float((wealth / wealth.cummax() - 1.0).min())


def metrics(r: pd.Series, bench: pd.Series | None = None) -> dict:
    """Performance and risk statistics for a daily return series, optionally
    against a benchmark series (aligned on dates). All values are decimals."""
    r = r.dropna()
    n = len(r)
    m: dict = {"days": n}
    if n == 0:
        return m
    m["total_return"] = float((1.0 + r).prod() - 1.0)
    m["best_day"] = float(r.max())
    m["worst_day"] = float(r.min())
    m["hit_rate"] = float((r > 0).mean())
    m["max_drawdown"] = max_drawdown(r)
    if n >= MIN_DAYS_FOR_RISK:
        sd = float(r.std())
        m["ann_vol"] = sd * np.sqrt(ANN)
        m["sharpe"] = float(r.mean() / sd * np.sqrt(ANN)) if sd > 0 else float("nan")
    if bench is not None:
        b = bench.reindex(r.index).dropna()
        a = r.reindex(b.index)
        m["bench_total_return"] = float((1.0 + b).prod() - 1.0) if len(b) else float("nan")
        m["excess_return"] = m["total_return"] - m["bench_total_return"] if len(b) else float("nan")
        if len(b) >= MIN_DAYS_FOR_RISK and b.std() > 0:
            cov = float(np.cov(a, b, ddof=1)[0, 1])
            m["beta"] = cov / float(b.var())
            m["correlation"] = float(a.corr(b))
            diff = a - b
            te = float(diff.std())
            m["tracking_error"] = te * np.sqrt(ANN)
            m["info_ratio"] = float(diff.mean() / te * np.sqrt(ANN)) if te > 0 else float("nan")
            m["alpha_ann"] = float((a.mean() - m["beta"] * b.mean()) * ANN)
    return m


METRIC_LABELS = [
    ("total_return", "Total return", "pct"),
    ("excess_return", "Excess return vs GMP", "pct"),
    ("ann_vol", "Annualised volatility", "pct"),
    ("sharpe", "Sharpe ratio (rf = 0)", "num"),
    ("max_drawdown", "Maximum drawdown", "pct"),
    ("beta", "Beta to GMP", "num"),
    ("correlation", "Correlation with GMP", "num"),
    ("tracking_error", "Tracking error vs GMP", "pct"),
    ("info_ratio", "Information ratio", "num"),
    ("alpha_ann", "Alpha vs GMP (annualised)", "pct"),
    ("hit_rate", "Days up (hit rate)", "pct"),
    ("best_day", "Best day", "pct"),
    ("worst_day", "Worst day", "pct"),
    ("days", "Trading days", "int"),
]


def fmt(v, kind: str) -> str:
    if v is None or (isinstance(v, float) and not np.isfinite(v)):
        return "n/a"
    if kind == "pct":
        return f"{v * 100:+.2f}%"
    if kind == "num":
        return f"{v:.2f}"
    return f"{int(v)}"


def fmt_plain_pct(v) -> str:
    if v is None or (isinstance(v, float) and not np.isfinite(v)):
        return "n/a"
    return f"{v * 100:.2f}%"


def metrics_table(columns: dict[str, dict]) -> pd.DataFrame:
    """columns: {'Class (equal-weighted)': metrics_dict, ...} -> display DataFrame."""
    rows = []
    unsigned = {"ann_vol", "max_drawdown", "tracking_error", "hit_rate"}
    for key, label, kind in METRIC_LABELS:
        row = {"Metric": label}
        for name, md in columns.items():
            v = md.get(key)
            if key in ("excess_return", "beta", "correlation", "tracking_error",
                       "info_ratio", "alpha_ann") and name == "GMP benchmark":
                row[name] = "—"
            elif key in unsigned and kind == "pct":
                row[name] = fmt_plain_pct(v)
            else:
                row[name] = fmt(v, kind)
        rows.append(row)
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# Per-trade and leaderboard tables
# ---------------------------------------------------------------------------

def per_trade_table(cum: pd.DataFrame, inc: pd.DataFrame, bench: pd.Series,
                    meta: pd.DataFrame, status: pd.DataFrame) -> pd.DataFrame:
    """One row per priced trade. meta is indexed by trade_id (team, section,
    trade_no, trade_title, legs); status is indexed by trade_id."""
    rows = []
    for tid in cum.columns:
        c = cum[tid].dropna()
        if c.empty:
            continue
        r = inc[tid].dropna()
        m = metrics(r, bench)
        st = status.loc[tid] if tid in status.index else None
        total = float(c.iloc[-1])
        # GMP over the same life of the trade (entry date -> last date)
        b = bench.loc[(bench.index > c.index[0]) & (bench.index <= c.index[-1])]
        bench_tot = float((1.0 + b).prod() - 1.0) if len(b) else float("nan")
        rows.append({
            "trade_id": tid,
            "total_return": total,
            "gmp_return": bench_tot,
            "excess_return": total - bench_tot if np.isfinite(bench_tot) else float("nan"),
            "days": int(len(r)),
            "ann_vol": m.get("ann_vol", float("nan")),
            "max_drawdown": float(((1 + c) / (1 + c).cummax() - 1).min()),
            "best_day": m.get("best_day", float("nan")),
            "worst_day": m.get("worst_day", float("nan")),
            "entry_date": c.index[0].date().isoformat(),
            "last_date": c.index[-1].date().isoformat(),
            "exit_reason": (st["exit_reason"] if st is not None else None),
        })
    out = pd.DataFrame(rows)
    if out.empty:
        return out
    return out.merge(meta, left_on="trade_id", right_index=True, how="left")


def team_table(cum: pd.DataFrame, inc: pd.DataFrame, bench: pd.Series,
               meta: pd.DataFrame) -> pd.DataFrame:
    """One row per (section, team): the team's equal-weighted book of its trades."""
    rows = []
    teams = meta.loc[meta.index.intersection(cum.columns)].groupby(["section", "team"])
    for (section, team), grp in teams:
        ids = [i for i in grp.index if i in inc.columns and inc[i].notna().any()]
        if not ids:
            continue
        r = portfolio_returns(inc[ids], "ew")
        if r.empty:
            continue
        m = metrics(r, bench)
        rows.append({
            "section": section, "team": team, "trades": len(ids),
            "total_return": m["total_return"],
            "excess_return": m.get("excess_return", float("nan")),
            "ann_vol": m.get("ann_vol", float("nan")),
            "sharpe": m.get("sharpe", float("nan")),
            "max_drawdown": m["max_drawdown"], "days": m["days"],
        })
    return pd.DataFrame(rows)


def top_n(df: pd.DataFrame, col: str = "total_return", n: int = 10) -> pd.DataFrame:
    if df.empty:
        return df
    t = df.sort_values(col, ascending=False).head(n).reset_index(drop=True)
    t.insert(0, "rank", range(1, len(t) + 1))
    return t
