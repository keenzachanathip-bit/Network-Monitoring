"""Streamlit dashboard that reads what monitor.py writes to SQLite."""

import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pandas as pd
import streamlit as st

DB = Path(os.environ.get("DB_PATH", Path(__file__).parent / "network_monitor.db"))
# Timestamps are stored in UTC; show them in this timezone.
DISPLAY_TZ = os.environ.get("DISPLAY_TZ", "Asia/Bangkok")
# No probe for this many seconds means monitor.py is not running.
STALE_AFTER = float(os.environ.get("STALE_AFTER", "20"))

st.set_page_config(page_title="Network Monitor", page_icon="📡", layout="wide")
st.title("📡 Network Monitoring Dashboard")


def query(sql: str, params: tuple = ()) -> pd.DataFrame:
    with closing(sqlite3.connect(DB, timeout=5)) as conn:
        return pd.read_sql_query(sql, conn, params=params)


def to_local(series: pd.Series) -> pd.Series:
    """Parse UTC ISO-8601 strings and convert them to the display timezone."""
    return pd.to_datetime(series, utc=True, format="ISO8601").dt.tz_convert(DISPLAY_TZ)


def device_status(latest: pd.Series, age: float, last_event: str | None) -> str:
    if age > STALE_AFTER:
        return "MONITORING STALE"
    if int(latest["reachable"]) == 1:
        return "REACHABLE"
    # The monitor decides when a target is DOWN; the dashboard only reads it.
    if last_event == "DOWN":
        return "UNREACHABLE"
    return "SUSPECT"


@st.fragment(run_every="5s")
def live_dashboard(target: str) -> None:
    try:
        probes = query(
            "SELECT timestamp, reachable, latency_ms, latency_text, packet_loss_pct "
            "FROM probes WHERE target_ip = ? ORDER BY id DESC LIMIT 120",
            (target,),
        )
        incidents = query(
            "SELECT started_at, confirmed_at, recovered_at, failed_probes, downtime_seconds "
            "FROM incidents WHERE target_ip = ? ORDER BY id DESC LIMIT 20",
            (target,),
        )
        events = query(
            "SELECT event_type FROM events WHERE target_ip = ? ORDER BY id DESC LIMIT 1",
            (target,),
        )
    except sqlite3.Error as e:
        st.error(f"Database error: {e}")
        return

    if probes.empty:
        st.info("Waiting for monitoring data...")
        return

    probes["timestamp"] = to_local(probes["timestamp"])
    latest = probes.iloc[0]
    age = max(0.0, (pd.Timestamp.now(tz=DISPLAY_TZ) - latest["timestamp"]).total_seconds())
    last_event = events["event_type"].iloc[0] if not events.empty else None
    status = device_status(latest, age, last_event)

    st.subheader("Device Overview")
    a, b, c, d = st.columns(4)
    a.metric("Device Status", status)
    b.metric("Recent Packet Loss", f"{latest['packet_loss_pct']:.1f}%")
    c.metric("Last RTT", latest["latency_text"] or "N/A")
    d.metric("Last Check", f"{age:.0f}s ago")

    if status == "MONITORING STALE":
        st.warning("No recent monitoring samples. Check whether monitor.py is running.")
    elif status == "UNREACHABLE":
        st.error("Device is not responding to ICMP probes.")
    elif status == "SUSPECT":
        st.warning("ICMP probe failures detected.")
    else:
        st.success("Device is responding to ICMP.")

    reachable = probes[probes["reachable"] == 1]
    if not reachable.empty:
        last_ok = reachable["timestamp"].iloc[0]
        st.caption(f"Last successful reply: {last_ok:%Y-%m-%d %H:%M:%S} ({DISPLAY_TZ})")

    st.divider()
    st.subheader("Network Performance")

    chart = probes.iloc[::-1].set_index("timestamp")
    left, right = st.columns(2)
    with left:
        st.markdown("**Latency (ms)**")
        if chart["latency_ms"].notna().any():
            st.line_chart(chart[["latency_ms"]], y_label="RTT (ms)")
        else:
            st.info("No successful replies in this window.")
        st.caption('Replies shown as "<1 ms" are plotted as 0.5 ms. Gaps are failed probes.')
    with right:
        st.markdown("**Packet loss (%)**")
        st.line_chart(chart[["packet_loss_pct"]], y_label="Packet loss (%)")
        st.caption("Rolling packet loss calculated by the monitor.")

    st.divider()
    st.subheader("Incident History")

    if incidents.empty:
        st.info("No confirmed incidents recorded.")
    else:
        for col in ("started_at", "confirmed_at", "recovered_at"):
            incidents[col] = to_local(incidents[col]).dt.strftime("%Y-%m-%d %H:%M:%S")
        st.dataframe(incidents, width="stretch", hide_index=True)


def main() -> None:
    if not DB.exists():
        st.warning("Database not found. Run monitor.py first.")
        return

    try:
        targets = query("SELECT DISTINCT target_ip FROM probes ORDER BY target_ip")["target_ip"]
    except sqlite3.Error as e:
        st.error(f"Database error: {e}")
        return

    if targets.empty:
        st.info("Waiting for monitoring data...")
        return

    target = st.selectbox("Target", targets.tolist())
    st.caption(f"Monitoring {target} | times shown in {DISPLAY_TZ}")
    live_dashboard(target)


main()
