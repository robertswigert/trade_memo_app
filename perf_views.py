"""
perf_views.py
Streamlit pages for P&L: the class view (what every logged-in team and the
instructor see) and the team view (a team's own trades). All numbers come
from the weekly snapshot that update_pnl.py writes to the database; nothing
here talks to Bloomberg.
"""
from __future__ import annotations

from dataclasses import dataclass

import altair as alt
import numpy as np
import pandas as pd
import streamlit as st

import db
import performance as perf

EXIT_TEXT = {
    "open": "Open", "end_date": "Closed (end date)", "take_profit": "Closed (take-profit)",
    "stop_loss": "Closed (stop-loss)", "leg_limits": "Closed (leg limits)",
}
COLORS = {"EW": "#009BDB", "VW": "#003A70", "GMP": "#6E7781", "CLASS": "#9DB7C9"}
FONT = "Arial"

BENCH_NOTE = (
    "**GMP** is the Global Market Portfolio benchmark: the DWS Research Institute "
    "(July 2022) market-weight mix of global equities, bonds and alternatives, built "
    "from 21 liquid ETFs (total return, USD). Its weights start from the June 2022 "
    "snapshot and drift with prices."
)
METHOD_NOTE = (
    "Each trade is scored on its percentage price change from entry (the close on the first "
    "trading day on/after submission), sign-adjusted for Long/Short, with your stop-loss / "
    "take-profit limits and end date applied. Portfolios are rebalanced daily across the "
    "trades that are open that day: **equal-weighted** gives each open trade the same weight; "
    "**volatility-weighted** weights each by 1/(its own trailing volatility), capped at 5x equal "
    "weight. Annualised figures use 252 days and a 0% risk-free rate; with only a few weeks of "
    "data they are indicative, not precise."
)


@dataclass
class Snapshot:
    cum: pd.DataFrame          # date x trade_id, cumulative return (NaN when not live)
    inc: pd.DataFrame          # daily increments
    legs: pd.DataFrame         # long: trade_id, pnl_date, leg1_ret, leg2_ret
    bench: pd.Series           # GMP daily return
    meta: pd.DataFrame         # index trade_id: section, team, trade_no, trade_title, legs
    status: pd.DataFrame       # index trade_id
    last_run: dict | None
    run_id: str


def _legs_text(t) -> str:
    s = f"{t['leg1_direction']} {t['leg1_ticker']}"
    if t["total_legs"] == 2 and t["leg2_ticker"]:
        s += f" / {t['leg2_direction']} {t['leg2_ticker']}"
    return s


@st.cache_data(ttl=300, show_spinner=False)
def load_snapshot(_nonce: int = 0) -> Snapshot | None:
    run = db.get_last_pnl_run()
    daily = pd.DataFrame([dict(r) for r in db.get_pnl_daily()])
    if run is None or daily.empty:
        return None
    trades = [dict(t) for t in db.all_trades() if t["status"] == "submitted"]
    meta = pd.DataFrame([{
        "trade_id": t["id"], "section": t["section"], "team": t["team"], "trade_no": t["trade_no"],
        "trade_title": t["trade_title"] or "(untitled)", "legs": _legs_text(t)} for t in trades])
    meta = meta.set_index("trade_id") if not meta.empty else pd.DataFrame(
        columns=["section", "team", "trade_no", "trade_title", "legs"])
    status = pd.DataFrame([dict(r) for r in db.get_pnl_status()])
    status = status.set_index("trade_id") if not status.empty else pd.DataFrame()
    bench = pd.DataFrame([dict(r) for r in db.get_pnl_benchmark()])
    bench = (pd.Series(bench["gmp_ret"].to_numpy(), index=pd.to_datetime(bench["bench_date"]))
             if not bench.empty else pd.Series(dtype=float))
    daily = daily[daily["trade_id"].isin(meta.index)]          # ignore rows of deleted trades
    cum = perf.cum_panel(daily)
    legs = daily[["trade_id", "pnl_date", "leg1_ret", "leg2_ret"]].copy()
    legs["pnl_date"] = pd.to_datetime(legs["pnl_date"])
    return Snapshot(cum=cum, inc=perf.daily_increments(cum), legs=legs, bench=bench, meta=meta,
                    status=status, last_run=dict(run), run_id=f"{run['id']}:{run['run_at']}")


def _header(snap: Snapshot) -> None:
    run = snap.last_run
    st.caption(
        f"Prices through **{run['asof_date']}** · updated weekly by the instructor "
        f"(last run {str(run['run_at'])[:16].replace('T', ' ')} UTC) · "
        f"{run['n_priced']} of {run['n_trades']} submitted trades priced"
    )


def _pct(v, signed=True) -> str:
    if v is None or not np.isfinite(v):
        return "n/a"
    return f"{v * 100:+.2f}%" if signed else f"{v * 100:.2f}%"


def _num(v) -> str:
    return "n/a" if v is None or not np.isfinite(v) else f"{v:.2f}"


def _chart(series: dict[str, pd.Series], colors: dict[str, str], height: int = 320):
    """series: name -> cumulative return Series (decimal). Plots all on one axis,
    each rebased to start at 0 on the first date shown."""
    frames = []
    for name, s in series.items():
        s = s.dropna()
        if s.empty:
            continue
        frames.append(pd.DataFrame({"date": s.index, "return": s.to_numpy(), "series": name}))
    if not frames:
        st.info("Not enough data to chart yet.")
        return
    df = pd.concat(frames)
    names = list(series)
    colors = [colors[n] for n in names]
    dash = [[4, 3] if "GMP" in n else [1, 0] for n in names]
    chart = (
        alt.Chart(df).mark_line(strokeWidth=2.2).encode(
            x=alt.X("date:T", title=None, axis=alt.Axis(format="%b %d")),
            y=alt.Y("return:Q", title="Cumulative return", axis=alt.Axis(format=".1%")),
            color=alt.Color("series:N", scale=alt.Scale(domain=names, range=colors),
                            legend=alt.Legend(title=None, orient="top")),
            strokeDash=alt.StrokeDash("series:N", scale=alt.Scale(domain=names, range=dash), legend=None),
            tooltip=[alt.Tooltip("date:T", title="Date"), alt.Tooltip("series:N", title=""),
                     alt.Tooltip("return:Q", title="Return", format="+.2%")],
        ).properties(height=height)
        .configure(font=FONT)
        .configure_axis(labelFont=FONT, titleFont=FONT, grid=True, gridColor="#E6EAEE")
        .configure_legend(labelFont=FONT, titleFont=FONT)
        .configure_view(strokeWidth=0)
    )
    st.altair_chart(chart, width="stretch")


def _book(snap: Snapshot, ids: list[int]):
    """EW and VW daily return series for a set of trades, plus aligned GMP."""
    inc = snap.inc[[i for i in ids if i in snap.inc.columns]]
    ew = perf.portfolio_returns(inc, "ew")
    vw = perf.portfolio_returns(inc, "vw")
    return ew, vw


def _cum_from(r: pd.Series) -> pd.Series:
    """Cumulative return series starting from 0 on the day before the first return."""
    if r.empty:
        return r
    c = perf.cumulative(r)
    start = r.index[0] - pd.tseries.offsets.BDay(1)
    return pd.concat([pd.Series([0.0], index=[start]), c])


def _show_names(viewer_team: str | None) -> tuple[bool, str | None]:
    return db.get_setting("lb_show_names", "1") == "1", viewer_team


def _mask(df: pd.DataFrame, show: bool, viewer: str | None, rank_col="rank") -> pd.DataFrame:
    """When names are hidden, replace other teams' names/titles (a viewer always sees their own)."""
    if show:
        return df
    df = df.copy()
    own = (df["team"] == viewer) if viewer else pd.Series(False, index=df.index)
    df["team"] = np.where(own, df["team"], "Team " + df[rank_col].astype(str))
    if "trade_title" in df:
        df["trade_title"] = np.where(own, df["trade_title"], "—")
    return df


# ---------------------------------------------------------------------------
# Class view
# ---------------------------------------------------------------------------

def class_performance(viewer_team: str | None = None, key_prefix: str = "class") -> None:
    snap = load_snapshot(st.session_state.get("pnl_nonce", 0))
    if snap is None:
        st.info("P&L has not been calculated yet. It is updated weekly once trades are live; check back after the first update.")
        return
    _header(snap)

    sections = sorted(snap.meta["section"].unique())
    choice = st.selectbox("Section", ["All sections", *sections], key=f"{key_prefix}_section")
    ids = [i for i in snap.meta.index if i in snap.cum.columns
           and (choice == "All sections" or snap.meta.loc[i, "section"] == choice)]
    ew, vw = _book(snap, ids)
    if ew.empty:
        st.info("No priced trades yet for this selection.")
        return

    gm = snap.bench.reindex(ew.index).dropna()
    st.markdown("#### Class portfolio vs the Global Market Portfolio")
    _chart({"Class, equal-weighted": _cum_from(ew), "Class, volatility-weighted": _cum_from(vw),
            "GMP benchmark": _cum_from(gm)},
           {"Class, equal-weighted": COLORS["EW"], "Class, volatility-weighted": COLORS["VW"],
            "GMP benchmark": COLORS["GMP"]})
    cols = {"Class (equal-weighted)": perf.metrics(ew, snap.bench),
            "Class (vol-weighted)": perf.metrics(vw, snap.bench),
            "GMP benchmark": perf.metrics(gm)}
    st.dataframe(perf.metrics_table(cols), hide_index=True, width="stretch", height=(len(perf.METRIC_LABELS) + 1) * 35 + 3)

    trades = perf.per_trade_table(snap.cum[ids], snap.inc[ids], snap.bench, snap.meta, snap.status)
    teams = perf.team_table(snap.cum[ids], snap.inc[ids], snap.bench, snap.meta)
    show, viewer = _show_names(viewer_team)

    if True:
        st.markdown("#### Top 10 trades")
        if trades.empty:
            st.caption("No scored trades yet.")
        else:
            t10 = perf.top_n(trades[trades["days"] >= 1])
            t10 = _mask(t10, show, viewer)
            st.dataframe(pd.DataFrame({
                "#": t10["rank"], "Team": t10["team"], "Trade": t10["trade_title"],
                "Return": t10["total_return"].map(_pct), "vs GMP": t10["excess_return"].map(_pct),
                "Days": t10["days"],
                "Status": t10["exit_reason"].map(lambda x: EXIT_TEXT.get(x, "Open")),
            }), hide_index=True, width="stretch")
    if True:
        st.markdown("#### Top 10 teams")
        if teams.empty:
            st.caption("No scored teams yet.")
        else:
            tt = perf.top_n(teams)
            tt = _mask(tt, show, viewer)
            st.dataframe(pd.DataFrame({
                "#": tt["rank"], "Team": tt["team"], "Section": tt["section"],
                "Return": tt["total_return"].map(_pct), "vs GMP": tt["excess_return"].map(_pct),
                "Trades": tt["trades"], "Ann. vol": tt["ann_vol"].map(lambda v: _pct(v, False)),
                "Sharpe": tt["sharpe"].map(_num),
            }), hide_index=True, width="stretch")
            st.caption("Team return = the team's own trades, equal-weighted, over each team's own "
                       "trading window; teams that started later have had less time.")

    with st.expander("How these numbers are calculated"):
        st.markdown(METHOD_NOTE)
        st.markdown(BENCH_NOTE)


# ---------------------------------------------------------------------------
# Team view
# ---------------------------------------------------------------------------

def team_performance(section: str, team: str) -> None:
    snap = load_snapshot(st.session_state.get("pnl_nonce", 0))
    if snap is None:
        st.info("P&L has not been calculated yet. It is updated weekly once trades are live; check back after the first update.")
        return
    _header(snap)

    mine = snap.meta[(snap.meta["section"] == section) & (snap.meta["team"] == team)].sort_values("trade_no")
    if mine.empty:
        st.info("Your team has no submitted trades yet. Performance appears here once a trade is submitted and priced.")
        return

    # Scoring status for each submitted trade
    unscored = []
    for tid, row in mine.iterrows():
        stt = snap.status.loc[tid] if tid in snap.status.index else None
        label = f"Trade #{row['trade_no']} – {row['trade_title']}"
        if stt is None:
            unscored.append(f"{label}: not yet scored (it will be included in the next weekly update).")
        elif stt["state"] == "pending":
            unscored.append(f"{label}: starts after the latest price date; it will appear in the next update.")
        elif stt["state"] == "no_data":
            unscored.append(f"{label}: no price data was found ({stt['note']}). Check the ticker with your instructor.")
    ids = [i for i in mine.index if i in snap.cum.columns]
    for msg in unscored:
        st.warning(msg)
    if not ids:
        return

    ew, vw = _book(snap, ids)
    if ew.empty:
        st.info("Your trades were entered at the latest close; returns start with the next trading day.")
        return
    gm = snap.bench.reindex(ew.index).dropna()
    all_ids = [i for i in snap.meta.index if i in snap.cum.columns]
    class_ew = perf.portfolio_returns(snap.inc[all_ids], "ew").reindex(ew.index).dropna()

    st.markdown("#### Your team vs the Global Market Portfolio")
    _chart({"Team, equal-weighted": _cum_from(ew), "Team, volatility-weighted": _cum_from(vw),
            "GMP benchmark": _cum_from(gm), "Class, equal-weighted": _cum_from(class_ew)},
           {"Team, equal-weighted": COLORS["EW"], "Team, volatility-weighted": COLORS["VW"],
            "GMP benchmark": COLORS["GMP"], "Class, equal-weighted": COLORS["CLASS"]})
    cols = {"Team (equal-weighted)": perf.metrics(ew, snap.bench),
            "Team (vol-weighted)": perf.metrics(vw, snap.bench),
            "GMP benchmark": perf.metrics(gm)}
    st.dataframe(perf.metrics_table(cols), hide_index=True, width="stretch", height=(len(perf.METRIC_LABELS) + 1) * 35 + 3)
    if len(ids) == 1:
        st.caption("With a single trade, the equal- and volatility-weighted books are the same.")

    st.markdown("#### Your trades")
    tt = perf.per_trade_table(snap.cum[ids], snap.inc[ids], snap.bench, snap.meta, snap.status)
    if tt.empty:
        st.caption("No trade has a full day of returns yet.")
    else:
        tt = tt.sort_values("trade_no")
        st.dataframe(pd.DataFrame({
            "Trade": "#" + tt["trade_no"].astype(str) + " " + tt["trade_title"],
            "Legs": tt["legs"],
            "Entry": tt["entry_date"],
            "Status": tt["exit_reason"].map(lambda x: EXIT_TEXT.get(x, "Open")),
            "Days": tt["days"],
            "Return": tt["total_return"].map(_pct),
            "GMP, same period": tt["gmp_return"].map(_pct),
            "vs GMP": tt["excess_return"].map(_pct),
            "Ann. vol": tt["ann_vol"].map(lambda v: _pct(v, False)),
            "Max drawdown": tt["max_drawdown"].map(lambda v: _pct(v, False)),
            "Best day": tt["best_day"].map(_pct), "Worst day": tt["worst_day"].map(_pct),
        }), hide_index=True, width="stretch")
        st.caption("Annualised volatility needs at least 10 trading days of history. "
                   "Max drawdown is measured on the trade's own cumulative return.")

        st.markdown("#### Trade detail")
        opts = list(tt["trade_id"])
        labels = {r.trade_id: f"#{r.trade_no} – {r.trade_title}" for r in tt.itertuples()}
        pick = st.selectbox("Choose a trade", opts, format_func=labels.get, key=f"detail_{team}")
        c = snap.cum[pick].dropna()
        series = {"Trade": c}
        lg = snap.legs[snap.legs["trade_id"] == pick].set_index("pnl_date")
        if lg["leg2_ret"].notna().any():
            series["Leg 1"] = lg["leg1_ret"]
            series["Leg 2"] = lg["leg2_ret"]
        g = snap.bench[(snap.bench.index > c.index[0]) & (snap.bench.index <= c.index[-1])]
        series["GMP benchmark"] = _cum_from(g)
        _chart(series, {"Trade": COLORS["EW"], "Leg 1": "#E07B00", "Leg 2": "#2E8B57",
                        "GMP benchmark": COLORS["GMP"]}, height=280)
        st.caption(f"{mine.loc[pick, 'legs']}. Leg lines show each leg's own return (direction-adjusted); "
                   "the trade line weights them by your exposure split.")

    with st.expander("How these numbers are calculated"):
        st.markdown(METHOD_NOTE)
        st.markdown(BENCH_NOTE)


# ---------------------------------------------------------------------------
# Instructor extras
# ---------------------------------------------------------------------------

def instructor_data_status() -> None:
    run = db.get_last_pnl_run()
    if run is None:
        st.info("No P&L update has been run yet. On the Bloomberg laptop run `python update_pnl.py`.")
        return
    st.write(
        f"**Last update:** {str(run['run_at'])[:16].replace('T', ' ')} UTC · prices through "
        f"**{run['asof_date']}** · {run['n_priced']} priced / {run['n_missing']} with no data / "
        f"{run['n_trades']} submitted"
    )
    if run["note"]:
        st.caption(f"Settings used: {run['note']}")
    if st.button("Refresh the app's cached P&L now"):
        st.session_state["pnl_nonce"] = st.session_state.get("pnl_nonce", 0) + 1
        load_snapshot.clear()
        st.rerun()

    trades = {t["id"]: t for t in db.all_trades() if t["status"] == "submitted"}
    stat = {r["trade_id"]: dict(r) for r in db.get_pnl_status()}
    rows = []
    for tid, t in trades.items():
        s = stat.get(tid)
        state = s["state"] if s else "not scored"
        note = (s or {}).get("note") or ""
        if state != "ok" or note:
            rows.append({"Section": t["section"], "Team": t["team"], "Trade": t["trade_no"],
                         "Title": t["trade_title"], "State": state, "Note": note})
    if rows:
        st.markdown("**Trades needing attention** (no data, not yet scored, or carrying a note)")
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
        st.caption("Fix a bad ticker under Instructor view > Correct a trade, then rerun update_pnl.py.")
    else:
        st.success("Every submitted trade is priced with no notes.")

    st.divider()
    show = db.get_setting("lb_show_names", "1") == "1"
    new = st.checkbox("Show team names and trade titles on the class leaderboards", value=show,
                      help="When off, students see anonymised ranks (each team still sees its own rows).")
    if new != show:
        db.set_setting("lb_show_names", "1" if new else "0")
        st.rerun()
