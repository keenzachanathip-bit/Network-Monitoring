"""Ping one or more targets periodically and record the results in SQLite.

Configuration comes from environment variables (see load_config) so the same
code runs on Windows, on Linux and inside a container.
"""

import logging
import math
import os
import platform
import re
import sqlite3
import subprocess
import time
from collections import deque
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

log = logging.getLogger("monitor")

DEFAULT_DB_PATH = Path(__file__).parent / "network_monitor.db"

TTL_RE = re.compile(r"\bttl\s*=\s*\d+", re.IGNORECASE)
TIME_RE = re.compile(r"\btime\s*([=<])\s*(\d+(?:\.\d+)?)\s*ms", re.IGNORECASE)

SCHEMA = """
CREATE TABLE IF NOT EXISTS probes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT,
    target_ip TEXT,
    reachable INTEGER,
    latency_ms REAL,
    latency_text TEXT,
    packet_loss_pct REAL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT,
    target_ip TEXT,
    event_type TEXT
);
CREATE TABLE IF NOT EXISTS incidents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_ip TEXT,
    started_at TEXT,
    confirmed_at TEXT,
    recovered_at TEXT,
    failed_probes INTEGER,
    downtime_seconds REAL
);
CREATE INDEX IF NOT EXISTS idx_probes_target ON probes (target_ip, id);
"""


# ---------------------------------------------------------------- config


@dataclass(frozen=True)
class Config:
    targets: tuple[str, ...]
    interval: float
    timeout_ms: int
    fail_threshold: int
    window: int
    db_path: Path


def load_config(env: Mapping[str, str] = os.environ) -> Config:
    """Read settings from environment variables, falling back to lab defaults."""
    targets = tuple(t.strip() for t in env.get("TARGETS", "192.168.56.10").split(",") if t.strip())
    if not targets:
        raise ValueError("TARGETS must contain at least one host")

    return Config(
        targets=targets,
        interval=float(env.get("INTERVAL", "5")),
        timeout_ms=int(env.get("TIMEOUT_MS", "1000")),
        fail_threshold=int(env.get("FAIL_THRESHOLD", "3")),
        window=int(env.get("WINDOW", "60")),
        db_path=Path(env.get("DB_PATH", str(DEFAULT_DB_PATH))),
    )


# ------------------------------------------------------------------ ping


@dataclass(frozen=True)
class PingResult:
    reachable: bool
    latency_ms: float | None
    latency_text: str


DOWN_RESULT = PingResult(False, None, "N/A")


def build_ping_command(target: str, timeout_ms: int, system: str | None = None) -> list[str]:
    """Return the ping command for this OS: one IPv4 echo request with a timeout."""
    system = system or platform.system()
    if system == "Windows":
        # -n count, -w timeout in milliseconds
        return ["ping", "-4", "-n", "1", "-w", str(timeout_ms), target]
    # Linux (iputils): -c count, -W timeout in whole seconds
    timeout_s = max(1, math.ceil(timeout_ms / 1000))
    return ["ping", "-4", "-c", "1", "-W", str(timeout_s), target]


def parse_ping_output(output: str, returncode: int) -> PingResult:
    """Turn raw ping output into a PingResult. Pure function: no I/O, easy to test.

    A probe counts as reachable only if ping exited 0 AND printed a TTL, because
    Windows exits 0 on "Destination host unreachable" replies from a router.
    """
    if returncode != 0 or not TTL_RE.search(output):
        return DOWN_RESULT

    match = TIME_RE.search(output)
    if not match:
        return PingResult(True, None, "N/A")

    operator, value = match.group(1), float(match.group(2))
    if operator == "<":
        # Windows prints "time<1ms" for very fast replies. Store half the
        # bound as an estimate so the value can still be charted.
        return PingResult(True, value / 2, f"<{value:g} ms")
    return PingResult(True, value, f"{value:g} ms")


def ping(target: str, timeout_ms: int) -> PingResult:
    """Send one ping to target and parse the result."""
    command = build_ping_command(target, timeout_ms)
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout_ms / 1000 + 2,
        )
    except subprocess.TimeoutExpired:
        return DOWN_RESULT
    return parse_ping_output(result.stdout + result.stderr, result.returncode)


# --------------------------------------------------------------- helpers


def utc_now() -> str:
    """Current time as UTC ISO-8601, e.g. 2026-12-17T08:30:05+00:00."""
    return datetime.now(UTC).isoformat(timespec="seconds")


def format_duration(seconds: float) -> str:
    minutes, sec = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}:{sec:02d}"


def packet_loss_pct(history: deque) -> float:
    """Percentage of failed probes in the rolling window (1 = success, 0 = fail)."""
    if not history:
        return 0.0
    return (len(history) - sum(history)) / len(history) * 100


# -------------------------------------------------------------- database


def open_db(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path, timeout=5)
    # WAL lets the dashboard read while the monitor is writing.
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    db.commit()
    return db


def record_event(db: sqlite3.Connection, timestamp: str, target: str, name: str) -> None:
    db.execute(
        "INSERT INTO events (timestamp, target_ip, event_type) VALUES (?, ?, ?)",
        (timestamp, target, name),
    )


def last_success(db: sqlite3.Connection, target: str) -> str:
    row = db.execute(
        "SELECT timestamp FROM probes WHERE target_ip = ? AND reachable = 1 "
        "ORDER BY id DESC LIMIT 1",
        (target,),
    ).fetchone()
    return row[0] if row else "Never"


# --------------------------------------------------------- state machine


@dataclass
class TargetState:
    """Everything the monitor remembers about one target between probes."""

    target: str
    window: int
    history: deque = field(init=False)
    state: str = "UNKNOWN"  # UNKNOWN -> UP <-> DOWN
    failures: int = 0
    first_failure_mono: float | None = None
    first_failure_at: str | None = None
    incident_id: int | None = None
    last_seen: str = "Never"
    checks: int = 0

    def __post_init__(self) -> None:
        self.history = deque(maxlen=self.window)


def handle_result(
    db: sqlite3.Connection,
    ts: TargetState,
    result: PingResult,
    timestamp: str,
    now_mono: float,
    fail_threshold: int,
) -> None:
    """Update one target's state from a probe result and write it to the DB."""
    ts.checks += 1
    ts.history.append(1 if result.reachable else 0)
    loss = packet_loss_pct(ts.history)
    name = ts.target

    if result.reachable:
        if ts.state == "DOWN":
            duration = now_mono - ts.first_failure_mono
            db.execute(
                "UPDATE incidents SET recovered_at = ?, failed_probes = ?, "
                "downtime_seconds = ? WHERE id = ?",
                (timestamp, ts.failures, round(duration, 2), ts.incident_id),
            )
            record_event(db, timestamp, name, "RECOVERY")
            log.info(
                "%s RECOVERED | Outage: %s | Missed: %d probes",
                name, format_duration(duration), ts.failures,
            )
        elif ts.failures > 0:
            log.info("%s RESTORED | Transient failures: %d | No DOWN incident", name, ts.failures)
        elif ts.state == "UNKNOWN":
            record_event(db, timestamp, name, "ONLINE")
            log.info("%s ONLINE | RTT: %s", name, result.latency_text)
        elif ts.checks % 6 == 0:
            log.info(
                "%s REACHABLE | RTT: %s | Loss(last %d): %.1f%%",
                name, result.latency_text, len(ts.history), loss,
            )

        ts.state = "UP"
        ts.failures = 0
        ts.last_seen = timestamp
        ts.first_failure_mono = None
        ts.first_failure_at = None
        ts.incident_id = None

    else:
        ts.failures += 1
        if ts.failures == 1:
            ts.first_failure_mono = now_mono
            ts.first_failure_at = timestamp

        if ts.failures < fail_threshold:
            log.warning(
                "%s SUSPECT | Missed %d/%d | Last seen: %s",
                name, ts.failures, fail_threshold, ts.last_seen,
            )
        elif ts.failures == fail_threshold:
            ts.state = "DOWN"
            cursor = db.execute(
                "INSERT INTO incidents (target_ip, started_at, confirmed_at, failed_probes) "
                "VALUES (?, ?, ?, ?)",
                (name, ts.first_failure_at, timestamp, ts.failures),
            )
            ts.incident_id = cursor.lastrowid
            record_event(db, timestamp, name, "DOWN")
            log.error(
                "%s ALERT: UNREACHABLE | %d consecutive failures | Last seen: %s",
                name, ts.failures, ts.last_seen,
            )
        else:
            log.error(
                "%s STILL UNREACHABLE | Missed: %d | Elapsed: %s",
                name, ts.failures, format_duration(now_mono - ts.first_failure_mono),
            )

    db.execute(
        "INSERT INTO probes (timestamp, target_ip, reachable, latency_ms, latency_text, "
        "packet_loss_pct) VALUES (?, ?, ?, ?, ?, ?)",
        (
            timestamp, name, int(result.reachable),
            result.latency_ms, result.latency_text, round(loss, 2),
        ),
    )


# ------------------------------------------------------------------ main


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
    )
    cfg = load_config()
    db = open_db(cfg.db_path)

    states = {t: TargetState(t, cfg.window) for t in cfg.targets}
    for ts in states.values():
        ts.last_seen = last_success(db, ts.target)

    log.info("=" * 50)
    log.info("KEEN's NETWORK MONITORING SYSTEM")
    log.info("Targets      : %s", ", ".join(cfg.targets))
    log.info("Check every  : %g seconds", cfg.interval)
    log.info("Down after   : %d failed probes", cfg.fail_threshold)
    log.info("Database     : %s", cfg.db_path)
    log.info("Ctrl+C to stop")
    log.info("=" * 50)

    # Ping all targets at the same time, so one dead host cannot delay the others.
    pool = ThreadPoolExecutor(max_workers=len(cfg.targets))
    try:
        while True:
            cycle_start = time.monotonic()
            timestamp = utc_now()

            results = pool.map(lambda t: ping(t, cfg.timeout_ms), cfg.targets)
            for target, result in zip(cfg.targets, results, strict=True):
                handle_result(db, states[target], result, timestamp, cycle_start,
                              cfg.fail_threshold)
            db.commit()

            elapsed = time.monotonic() - cycle_start
            time.sleep(max(0, cfg.interval - elapsed))

    except KeyboardInterrupt:
        log.info("Monitoring stopped.")
    finally:
        pool.shutdown(wait=False)
        db.close()


if __name__ == "__main__":
    main()
