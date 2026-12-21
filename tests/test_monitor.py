from pathlib import Path

import pytest

from monitor import (
    PingResult,
    TargetState,
    build_ping_command,
    handle_result,
    load_config,
    open_db,
    parse_ping_output,
)

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


# --------------------------------------------------------- parse_ping_output


@pytest.mark.parametrize(
    ("filename", "returncode", "expected"),
    [
        ("windows_success.txt", 0, PingResult(True, 21.0, "21 ms")),
        ("windows_success_lt1ms.txt", 0, PingResult(True, 0.5, "<1 ms")),
        ("windows_timeout.txt", 1, PingResult(False, None, "N/A")),
        ("linux_success.txt", 0, PingResult(True, 0.028, "0.028 ms")),
        ("linux_timeout.txt", 1, PingResult(False, None, "N/A")),
    ],
)
def test_parse_ping_output(filename, returncode, expected):
    assert parse_ping_output(fixture(filename), returncode) == expected


def test_destination_unreachable_is_down_even_with_exit_code_0():
    # Windows exits 0 when a router answers "Destination host unreachable",
    # so the exit code alone is not enough: there must be a TTL in the reply.
    assert parse_ping_output(fixture("windows_unreachable.txt"), 0).reachable is False


# ---------------------------------------------------------------- commands


def test_build_ping_command_per_os():
    assert build_ping_command("10.0.0.1", 1000, "Windows") == [
        "ping", "-4", "-n", "1", "-w", "1000", "10.0.0.1",
    ]
    # Linux -W takes whole seconds, so 1500 ms rounds up to 2 s.
    assert build_ping_command("10.0.0.1", 1500, "Linux") == [
        "ping", "-4", "-c", "1", "-W", "2", "10.0.0.1",
    ]


# ------------------------------------------------------------------ config


def test_load_config_reads_multiple_targets():
    cfg = load_config({"TARGETS": "192.168.56.1, 8.8.8.8 ,", "INTERVAL": "10"})
    assert cfg.targets == ("192.168.56.1", "8.8.8.8")
    assert cfg.interval == 10.0
    assert cfg.fail_threshold == 3  # default


# ----------------------------------------------------------- state machine


def test_down_after_threshold_then_recovery(tmp_path):
    db = open_db(tmp_path / "test.db")
    ts = TargetState("10.0.0.1", window=60)
    down = PingResult(False, None, "N/A")
    up = PingResult(True, 1.0, "1 ms")

    for i in range(3):
        handle_result(db, ts, down, f"t{i}", now_mono=i * 5.0, fail_threshold=3)
    assert ts.state == "DOWN"

    handle_result(db, ts, up, "t3", now_mono=15.0, fail_threshold=3)
    assert ts.state == "UP"

    row = db.execute(
        "SELECT started_at, recovered_at, failed_probes, downtime_seconds FROM incidents"
    ).fetchone()
    assert row == ("t0", "t3", 3, 15.0)

    events = [e for (e,) in db.execute("SELECT event_type FROM events ORDER BY id")]
    assert events == ["DOWN", "RECOVERY"]
    db.close()
