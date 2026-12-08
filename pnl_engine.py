"""
pnl_engine.py
Pure-pandas P&L engine: turns a trade (as stored in the database) plus a
price panel into a daily cumulative-return path, and builds the Global
Market Portfolio (GMP) benchmark return series.

No Bloomberg, database, or Streamlit imports here, so it can be tested
offline and reused by update_pnl.py (weekly job on the Bloomberg laptop).

SCORING RULES (the assumptions the whole feature rests on)
----------------------------------------------------------
1. Entry price: the close on the first trading day ON OR AFTER the trade's
   start_date (the final-submission timestamp, in US/Eastern). Later
   submissions on weekends/holidays are therefore priced at the next close.
   Every leg of a trade uses the same entry date.
2. Leg return = direction * (P_t / P_entry - 1), direction = +1 Long, -1 Short.
   (Price change only: no carry, coupons, roll or financing.)
3. Trade return = sum(weight_i * leg_return_i). Two-leg trades use
   weight_1 = leg1 exposure %, weight_2 = 1 - weight_1. One-leg trades
   have weight 1.
4. Limits, checked on daily closes, in percentage points of return:
     * one-leg trade ........ single_leg_gain / single_leg_loss on the trade
     * two legs, joint ...... joint_gain / joint_loss on the combined trade
     * two legs, per-leg .... leg1_gain/leg1_loss and leg2_gain/leg2_loss,
                              each on that leg's own return
   When a limit is hit the position (or that leg) is closed and its return
   is frozen. LIMIT_FILL decides the exit level: "limit" (default) exits AT
   the limit level, like a resting order; "close" exits at the breaching
   close, which can be worse than the limit after a gap.
5. A trade also closes at the close of its end_date, if one was set.
6. Returns are scored through the latest date in the price calendar.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

BASE_DIR = Path(__file__).resolve().parent
GMP_WEIGHTS_PATH = BASE_DIR / "data" / "gmp_weights.csv"
GMP_SNAPSHOT_DATE = "2022-06-30"   # DWS Research Institute, "The global market portfolio" (July 2022), Figure 2

YELLOW_KEYS = {"EQUITY": "Equity", "INDEX": "Index", "CURNCY": "Curncy", "COMDTY": "Comdty",
               "CORP": "Corp", "GOVT": "Govt", "MUNI": "Muni", "PFD": "Pfd",
               "MTGE": "Mtge", "LOAN": "Loan", "M-MKT": "M-Mkt"}


_FRAC = {"\u00bc": 0.25, "\u00bd": 0.5, "\u00be": 0.75, "\u215b": 0.125,
         "\u215c": 0.375, "\u215d": 0.625, "\u215e": 0.875}
_COUPON = re.compile(r"(?<=\s)(\d+)\s+(?:(\d+)/(\d+)|([\u00bc\u00bd\u00be\u215b-\u215e]))(?=\s+\d{1,2}/\d{1,2}/\d{2,4}\b)")


def _coupon_to_decimal(m: "re.Match") -> str:
    whole = int(m.group(1))
    frac = _FRAC[m.group(4)] if m.group(4) else int(m.group(2)) / int(m.group(3))
    return f"{whole + frac:.6f}".rstrip("0").rstrip(".")


def normalize_ticker(t: str | None) -> str | None:
    """Collapses whitespace, fixes the case of the yellow key
    ('... COMDTY' -> '... Comdty'), and rewrites fractional bond coupons the
    way Bloomberg expects ('T 4 \u00be 09/30/28 Govt' -> 'T 4.75 09/30/28 Govt',
    'FRTR 9 1/2 07/15/35 Govt' -> 'FRTR 9.5 07/15/35 Govt'). The stored
    ticker is never changed; this only affects pricing."""
    if t is None or (isinstance(t, float) and np.isnan(t)):
        return None
    t = re.sub(r"\s+", " ", str(t).strip())
    if not t:
        return None
    head, _, last = t.rpartition(" ")
    if head and last.upper() in YELLOW_KEYS:
        t = f"{head} {YELLOW_KEYS[last.upper()]}"
    return _COUPON.sub(_coupon_to_decimal, t)


def _num(v) -> float | None:
    try:
        if v is None:
            return None
        f = float(v)
        return None if np.isnan(f) else f
    except (TypeError, ValueError):
        return None


@dataclass
class Leg:
    ticker: str
    sign: int                 # +1 long, -1 short
    weight: float             # share of the trade (sums to 1 across legs)
    tp: float | None = None   # take-profit, decimal (e.g. 0.185), applied to this leg
    sl: float | None = None   # stop-loss, decimal, negative


@dataclass
class TradeSpec:
    trade_id: int
    start: pd.Timestamp                     # tz-naive US/Eastern calendar date
    end: pd.Timestamp | None
    legs: list[Leg]
    joint_tp: float | None = None
    joint_sl: float | None = None
    problems: list[str] = field(default_factory=list)


def _limits(gain, loss) -> tuple[float | None, float | None]:
    g, l = _num(gain), _num(loss)
    tp = abs(g) / 100.0 if g not in (None, 0) else None
    sl = -abs(l) / 100.0 if l not in (None, 0) else None
    return tp, sl


def spec_from_trade(tr) -> TradeSpec:
    """Builds a TradeSpec from a trades-table row (dict-like)."""
    get = (lambda k: tr[k]) if not isinstance(tr, dict) else (lambda k: tr.get(k))
    start = pd.Timestamp(get("start_date"))
    if start.tzinfo is None:
        start = start.tz_localize("UTC")
    start = start.tz_convert("US/Eastern").tz_localize(None).normalize()
    end = None
    if get("end_date"):
        end = pd.Timestamp(str(get("end_date"))[:10])

    n = int(get("total_legs") or 1)
    sign = lambda d: -1 if str(d or "Long").strip().lower() == "short" else 1
    t1 = normalize_ticker(get("leg1_ticker"))
    t2 = normalize_ticker(get("leg2_ticker")) if n == 2 else None
    legs: list[Leg] = []
    spec = TradeSpec(trade_id=int(get("id")), start=start, end=end, legs=legs)

    if n == 2 and t2:
        e1 = _num(get("leg1_exposure_pct"))
        if e1 is None:
            e1 = 50.0
            spec.problems.append("leg 1 exposure missing; assumed 50/50")
        w1 = min(max(e1, 0.0), 100.0) / 100.0
        l1 = Leg(t1, sign(get("leg1_direction")), w1)
        l2 = Leg(t2, sign(get("leg2_direction")), 1.0 - w1)
        if str(get("joint_limit_flag") or "").strip().lower() == "yes":
            spec.joint_tp, spec.joint_sl = _limits(get("joint_gain"), get("joint_loss"))
        else:
            l1.tp, l1.sl = _limits(get("leg1_gain"), get("leg1_loss"))
            l2.tp, l2.sl = _limits(get("leg2_gain"), get("leg2_loss"))
        legs += [l1, l2]
    else:
        l1 = Leg(t1, sign(get("leg1_direction")), 1.0)
        l1.tp, l1.sl = _limits(get("single_leg_gain"), get("single_leg_loss"))
        legs.append(l1)
    return spec


def trade_tickers(spec: TradeSpec) -> list[str]:
    return [l.ticker for l in spec.legs if l.ticker]


def compute_trade_path(spec: TradeSpec, px: pd.DataFrame, calendar: pd.DatetimeIndex,
                       limit_fill: str = "limit") -> dict:
    """Returns {'state','base_date','last_date','exit_reason','note','path'}.

    px:        price panel, columns = normalized tickers, already reindexed to
               `calendar` and forward-filled across holidays.
    calendar:  the trading-day index every series is scored on; its last date
               is the as-of date.
    path:      DataFrame indexed by date with columns trade_ret, leg1_ret,
               leg2_ret (cumulative, decimal), from the entry date through the
               exit date (or as-of date if the trade is still open).
    """
    out = {"state": "no_data", "base_date": None, "last_date": None,
           "exit_reason": None, "note": "", "path": None}
    notes = list(spec.problems)

    missing = [l.ticker for l in spec.legs if not l.ticker or l.ticker not in px.columns
               or px[l.ticker].dropna().empty]
    if missing:
        out["note"] = "no price data for: " + ", ".join(str(m) for m in missing)
        return out

    asof = calendar[-1]
    if spec.start > asof:
        out.update(state="pending", note="starts after the latest price date")
        return out

    # Entry date: first calendar day >= start where every leg has a price.
    cand = calendar[calendar >= spec.start]
    panel = px.loc[cand, [l.ticker for l in spec.legs]]
    ok = panel.notna().all(axis=1)
    if not ok.any():
        out["note"] = "no common price date on/after the start date"
        return out
    base = ok.idxmax()
    if (base - spec.start).days > 7:
        notes.append(f"entry priced {base.date()} (first common price after {spec.start.date()})")

    last_allowed = asof
    if spec.end is not None:
        elig = calendar[calendar <= spec.end]
        last_allowed = elig[-1] if len(elig) else base
        last_allowed = max(min(last_allowed, asof), base)
    dates = calendar[(calendar >= base) & (calendar <= last_allowed)]

    p = px.loc[dates, [l.ticker for l in spec.legs]].to_numpy(dtype=float)
    p0 = p[0]
    n, k = p.shape
    raw = np.column_stack([l.sign * (p[:, i] / p0[i] - 1.0) for i, l in enumerate(spec.legs)])
    weights = np.array([l.weight for l in spec.legs])

    leg_ret = raw.copy()
    leg_closed_at = [None] * k            # index at which each leg closed (inclusive)
    exit_reason = "open"

    # per-leg limits
    for i, leg in enumerate(spec.legs):
        for t in range(1, n):
            r = raw[t, i]
            hit = None
            if leg.tp is not None and r >= leg.tp:
                hit = ("take_profit", leg.tp)
            elif leg.sl is not None and r <= leg.sl:
                hit = ("stop_loss", leg.sl)
            if hit:
                frozen = hit[1] if limit_fill == "limit" else r
                leg_ret[t:, i] = frozen
                leg_closed_at[i] = t
                if k == 1:
                    exit_reason = hit[0]
                break

    trade_ret = leg_ret @ weights
    closed_idx = None
    if k == 1:
        closed_idx = leg_closed_at[0]
    elif all(c is not None for c in leg_closed_at):
        closed_idx = max(leg_closed_at)
        exit_reason = "leg_limits"

    # joint limit (two-leg trade)
    if spec.joint_tp is not None or spec.joint_sl is not None:
        for t in range(1, n):
            r = trade_ret[t]
            hit = None
            if spec.joint_tp is not None and r >= spec.joint_tp:
                hit = ("take_profit", spec.joint_tp)
            elif spec.joint_sl is not None and r <= spec.joint_sl:
                hit = ("stop_loss", spec.joint_sl)
            if hit:
                level = hit[1] if limit_fill == "limit" else r
                trade_ret[t:] = level
                closed_idx = t
                exit_reason = hit[0]
                break

    end_idx = n - 1
    if closed_idx is not None:
        end_idx = closed_idx
    elif spec.end is not None and spec.end <= asof:
        exit_reason = "end_date"

    path = pd.DataFrame(
        {"trade_ret": trade_ret[: end_idx + 1],
         "leg1_ret": leg_ret[: end_idx + 1, 0],
         "leg2_ret": leg_ret[: end_idx + 1, 1] if k == 2 else np.nan},
        index=dates[: end_idx + 1],
    )
    if not np.isfinite(path["trade_ret"]).all():
        out["note"] = "non-finite return (check prices)"
        return out
    out.update(state="ok", base_date=base, last_date=path.index[-1],
               exit_reason=exit_reason, note="; ".join(notes), path=path)
    return out


# ---------------------------------------------------------------------------
# GMP benchmark
# ---------------------------------------------------------------------------

def load_gmp_weights(path: Path = GMP_WEIGHTS_PATH) -> pd.DataFrame:
    w = pd.read_csv(path, keep_default_na=False)
    w["weight"] = w["weight"].astype(float)
    w["weight"] /= w["weight"].sum()
    return w


def gmp_daily_returns(tri: pd.DataFrame, weights: pd.Series, method: str = "market_cap",
                      snapshot: str = GMP_SNAPSHOT_DATE) -> pd.Series:
    """Daily GMP return from a total-return-index panel (USD, columns = ETF tickers).

    method="market_cap": the snapshot weights are set on `snapshot` and then
        drift with prices (buy-and-hold), so w_i(t) ~ w_i * TRI_i(t)/TRI_i(snapshot).
        The return on day t uses the weights at the close of t-1.
    method="fixed_mix": the snapshot weights are restored every day.
    A sleeve with no price on a given day is dropped and the rest renormalised.
    """
    cols = [c for c in weights.index if c in tri.columns]
    tri = tri[cols].astype(float)
    w0 = weights.reindex(cols)
    rets = tri.pct_change(fill_method=None)
    if method == "fixed_mix":
        w = pd.DataFrame(np.tile(w0.to_numpy(), (len(tri), 1)), index=tri.index, columns=cols)
    elif method == "market_cap":
        snap = pd.Timestamp(snapshot)
        pre = tri.loc[:snap]
        if pre.empty:
            raise ValueError("price history must start on/before the GMP snapshot date")
        base = pre.ffill().iloc[-1]
        rel = tri.loc[snap:].div(base)             # growth since the snapshot
        w = rel.mul(w0, axis=1)
        w = w.reindex(tri.index)
    else:
        raise ValueError(f"unknown GMP method: {method}")
    w_lag = w.shift(1)                              # weights at the previous close
    avail = rets.notna() & w_lag.notna()
    wv = w_lag.where(avail, 0.0)
    wv = wv.div(wv.sum(axis=1).replace(0, np.nan), axis=0)
    r = (wv * rets.fillna(0.0)).sum(axis=1, min_count=1)
    r[wv.sum(axis=1) == 0] = np.nan
    return r.dropna().rename("gmp_ret")


# ---------------------------------------------------------------------------
# Ticker aliases (price one ticker as another, e.g. discontinued LIBOR swaps -> SOFR)
# ---------------------------------------------------------------------------
ALIASES_PATH = BASE_DIR / "data" / "ticker_aliases.csv"


def load_aliases(path: Path = ALIASES_PATH) -> dict[str, str]:
    """{normalized from_ticker: normalized to_ticker}. Missing file = no aliases."""
    if not Path(path).exists():
        return {}
    df = pd.read_csv(path, keep_default_na=False)
    return {normalize_ticker(a): normalize_ticker(b)
            for a, b in zip(df["from_ticker"], df["to_ticker"]) if a and b}


def apply_aliases(specs: list[TradeSpec], aliases: dict[str, str]) -> None:
    """Rewrites leg tickers in place and records a note on the trade. The
    stored (student-typed) ticker in the database is never changed."""
    for spec in specs:
        for leg in spec.legs:
            new = aliases.get(leg.ticker)
            if new and new != leg.ticker:
                spec.problems.append(f"priced as {new} (alias for {leg.ticker})")
                leg.ticker = new
