"""0.5.1 HTTP journey against an offline synthetic historical dataset."""

from __future__ import annotations

import csv
import http.client
import json
import threading
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from apps.trading_room.__main__ import create_server
from apps.trading_room.replay import ReplaySession, load_bars

MINUTE_ORIGIN = int(datetime(2024, 2, 28, 15, tzinfo=UTC).timestamp())
HOUR_SECONDS = 3600
DAY_SECONDS = 86_400
PERIODS = {"1m", "5m", "1h", "4h", "1w"}


def write_history(
    path: Path,
    start: int,
    interval: int,
    rows: int,
    volume: str,
    *,
    change_future: bool = False,
) -> Path:
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["timestamp", "open", "high", "low", "close", "volume"])
        for index in range(rows):
            price = 100 + index
            bar_volume = volume
            if change_future and index >= 144:
                price += 1000
                bar_volume = "9"
            writer.writerow(
                [start + index * interval, price, price + 2, price - 1, price + 1, bar_volume]
            )
    return path


def make_replay(
    tmp_path: Path,
    *,
    change_future: bool = False,
    warmup: int | None = 144,
    minute_count: int = 196,
) -> ReplaySession:
    tmp_path.mkdir()
    minutes = load_bars(
        write_history(
            tmp_path / "minutes.csv",
            MINUTE_ORIGIN,
            60,
            minute_count,
            "0.01",
            change_future=change_future,
        )
    )
    hours = load_bars(
        write_history(
            tmp_path / "hours.csv",
            MINUTE_ORIGIN - 95 * HOUR_SECONDS,
            HOUR_SECONDS,
            95,
            "0.10",
        ),
        period_seconds=HOUR_SECONDS,
    )
    days = load_bars(
        write_history(
            tmp_path / "days.csv",
            MINUTE_ORIGIN // DAY_SECONDS * DAY_SECONDS - 170 * DAY_SECONDS,
            DAY_SECONDS,
            170,
            "1",
        ),
        period_seconds=DAY_SECONDS,
    )
    return ReplaySession(minutes, warmup=warmup, round_minutes=52, hours=hours, days=days)


@contextmanager
def running_terminal(session: ReplaySession):
    with create_server(session, 0) as server:
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join(timeout=2)


def request(port: int, method: str, path: str, body: bytes | None = None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        headers = {"Content-Type": "application/json"} if body is not None else {}
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        content = response.read().decode("utf-8")
        if response.headers.get_content_type() == "application/json":
            return response.status, json.loads(content)
        return response.status, content
    finally:
        connection.close()


def view(port: int) -> dict:
    status, state = request(port, "GET", "/api/state")
    assert status == 200
    return state


def post_action(port: int, revision: int, name: str, percent: int | None = None):
    command = {"revision": revision, "action": name}
    if percent is not None:
        command["percent"] = percent
    return request(port, "POST", "/api/action", json.dumps(command).encode("utf-8"))


def perform_action(port: int, state: dict, name: str, percent: int | None = None) -> dict:
    status, new_state = post_action(port, state["revision"], name, percent)
    assert status == 200, new_state
    return new_state


def test_terminal_serves_five_synchronized_chart_windows_without_future_data(tmp_path: Path):
    with running_terminal(make_replay(tmp_path / "reference")) as port:
        status, page = request(port, "GET", "/")
        assert status == 200
        assert "交易系统研究室" in page
        assert '<script src="/candlestick-chart.js"></script>' in page
        status, chart_script = request(port, "GET", "/candlestick-chart.js")
        assert status == 200
        assert "window.CandlestickChart" in chart_script
        initial = view(port)
        assert initial["phase"] == "playing"
        assert initial["remaining"] == 52
        assert initial.get("symbol") is None
        charts = initial["charts"]
        assert set(charts) == PERIODS
        assert {period: len(series["closed"]) for period, series in charts.items()} == {
            "1m": 144,
            "5m": 28,
            "1h": 97,
            "4h": 24,
            "1w": 24,
        }
        assert charts["1m"]["closed"][0]["start_minute"] == -144
        assert charts["1m"]["closed"][-1]["start_minute"] == -1
        assert charts["1m"]["closed"][-1]["close"] == 24_400
        forming = charts["5m"]["forming"]
        assert (
            forming["start_minute"],
            forming["open"],
            forming["high"],
            forming["low"],
            forming["close"],
            forming["volume_units"],
        ) == (-4, 24_000, 24_500, 23_900, 24_400, 4_000_000)
        assert charts["1w"]["closed"][-1]["volume_units"] == 700_000_000
        assert charts["1w"]["forming"]["volume_units"] == 494_000_000

        updated = initial
        for _ in range(36):
            updated = perform_action(port, updated, "step")
        closed_hour = updated["charts"]["1h"]["closed"][-1]
        assert closed_hour["start_minute"] == -24
        assert closed_hour["close"] == 28_000
        assert closed_hour["volume_units"] == 60_000_000
        assert updated["charts"]["1h"]["forming"] is None

    with running_terminal(make_replay(tmp_path / "changed", change_future=True)) as port:
        changed_open = view(port)
    for period in PERIODS:
        assert changed_open["charts"][period] == initial["charts"][period]


def test_terminal_completes_a_trade_settles_and_restarts(tmp_path: Path):
    with running_terminal(make_replay(tmp_path / "round")) as port:
        initial = view(port)
        queued = perform_action(port, initial, "buy", 50)
        assert queued["pending"] is not None
        assert queued["fills"] == []
        advanced = perform_action(port, queued, "step")
        assert advanced["fills"][0]["price_ticks"] == 24_400
        assert advanced["fills"][0]["side"] == "buy"
        assert advanced["position_units"] > 0

        queued = perform_action(port, advanced, "sell", 50)
        partial = perform_action(port, queued, "step")
        assert 0 < partial["position_units"] < advanced["position_units"]
        assert partial["fills"][-1]["price_ticks"] == 24_500
        assert partial["fills"][-1]["side"] == "sell"

        finished = partial
        for _ in range(partial["remaining"]):
            finished = perform_action(port, finished, "step")
        assert finished["phase"] == "finished"
        assert finished["symbol"] == "BTC/USDT"
        assert finished["position_units"] == 0
        assert finished["fills"][-1]["reason"] == "settlement"
        assert finished["fills"][-1]["price_ticks"] == 29_600
        assert finished["net_pnl_units"] == finished["cash_units"] - initial["cash_units"] > 0
        assert finished["passed"] is True

        restarted = perform_action(port, finished, "restart")
        assert restarted["phase"] == "playing"
        assert restarted["revision"] > finished["revision"]
        assert restarted["charts"] == initial["charts"]
        assert restarted["remaining"] == initial["remaining"]
        assert restarted["cash_units"] == initial["cash_units"]
        assert restarted["fills"] == []


def test_terminal_rejects_bad_json_and_stale_revisions_without_changing_state(tmp_path: Path):
    with running_terminal(make_replay(tmp_path / "invalid")) as port:
        initial = view(port)
        status, error = request(port, "POST", "/api/action", b"{")
        assert status == 400
        assert error["error"]
        assert view(port) == initial

        queued = perform_action(port, initial, "buy", 50)
        status, error = post_action(port, initial["revision"], "step")
        assert status == 400
        assert error["error"]
        assert view(port) == queued


def test_random_openings_stay_inside_the_real_history_and_can_replay(tmp_path, monkeypatch):
    monkeypatch.setattr("apps.trading_room.replay.randrange", lambda first, last: first)
    session = make_replay(tmp_path / "early", warmup=None)
    with running_terminal(session) as port:
        opened = view(port)
        assert opened["remaining"] == 52
        assert opened["can_randomize"] is True
        assert len(opened["charts"]["1m"]["closed"]) == 72
        assert opened["charts"]["1m"]["closed"][-1]["close"] == 17_200
        state = opened
        for _ in range(52):
            state = perform_action(port, state, "step")
        assert state["charts"]["1m"]["closed"][-1]["close"] == 22_400
        assert state["historical_start"] == "2024-02-28T16:12:00+00:00"

        restarted = perform_action(port, state, "restart")
        assert restarted["charts"] == opened["charts"]
        for _ in range(52):
            restarted = perform_action(port, restarted, "step")
        next_round = perform_action(port, restarted, "randomize")
        assert len(next_round["charts"]["1m"]["closed"]) == 73
        assert next_round["remaining"] == 52
        assert next_round["historical_start"] is None

    monkeypatch.setattr("apps.trading_room.replay.randrange", lambda first, last: last - 1)
    late = make_replay(tmp_path / "late", warmup=None).view()
    assert len(late["charts"]["1m"]["closed"]) == 144
    assert late["remaining"] == 52


def test_expanded_replay_keeps_three_days_of_opening_context(tmp_path, monkeypatch):
    monkeypatch.setattr("apps.trading_room.replay.randrange", lambda first, last: first)
    state = make_replay(tmp_path / "dense", warmup=None, minute_count=4_373).view()
    minute_bars = state["charts"]["1m"]["closed"]
    assert len(minute_bars) == 4_320
    assert minute_bars[-1]["start_minute"] == -1
    assert state["remaining"] == 52
    assert state["can_randomize"] is True
