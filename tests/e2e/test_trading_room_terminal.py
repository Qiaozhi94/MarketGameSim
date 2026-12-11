"""0.5.1 HTTP journey against an offline synthetic historical dataset."""

from __future__ import annotations

import csv
import http.client
import json
import threading
from contextlib import contextmanager
from datetime import UTC, datetime
from importlib.util import find_spec
from pathlib import Path

from apps.trading_room._archive_runner import create_server
from apps.trading_room.replay import ReplaySession, load_bars

MINUTE_ORIGIN = int(datetime(2024, 2, 28, 15, tzinfo=UTC).timestamp())
HOUR_SECONDS = 3600
DAY_SECONDS = 86_400
PERIODS = {"1m", "5m", "15m", "1h", "4h", "1d", "1w"}


def test_frozen_prototype_has_no_public_module_entrypoint() -> None:
    assert find_spec("apps.trading_room.__main__") is None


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
def running_terminal(
    session: ReplaySession,
    *,
    tailnet_origin: str | None = None,
    tailnet_login: str | None = None,
):
    with create_server(
        session, 0, tailnet_origin=tailnet_origin, tailnet_login=tailnet_login
    ) as server:
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join(timeout=2)


def request(port: int, method: str, path: str, body: bytes | None = None, *, headers=None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        request_headers = dict(headers or {})
        if body is not None:
            request_headers["Content-Type"] = "application/json"
        connection.request(method, path, body=body, headers=request_headers)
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


def test_terminal_serves_synchronized_chart_windows_without_future_data(tmp_path: Path):
    with running_terminal(make_replay(tmp_path / "reference")) as port:
        status, page = request(port, "GET", "/")
        assert status == 200
        assert "<title>MarketGameSim</title>" in page
        assert "<h1>MarketGameSim</h1>" in page
        assert '<script src="/candlestick-chart.js"></script>' in page
        status, chart_script = request(port, "GET", "/candlestick-chart.js")
        assert status == 200
        assert "window.CandlestickChart" in chart_script
        initial = view(port)
        assert initial["phase"] == "playing"
        assert initial["remaining"] == 52
        assert initial["symbol"] == "BTC/USDT"
        assert initial["historical_start"] == "2024-02-28T17:24:00+00:00"
        charts = initial["charts"]
        assert set(charts) == PERIODS
        assert {period: len(series["closed"]) for period, series in charts.items()} == {
            "1m": 144,
            "5m": 28,
            "15m": 9,
            "1h": 97,
            "4h": 24,
            "1d": 170,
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
        assert charts["15m"]["forming"] == {
            "start_minute": -9,
            "open": 23_500,
            "high": 24_500,
            "low": 23_400,
            "close": 24_400,
            "volume_units": 9_000_000,
        }
        assert charts["1d"]["forming"] == {
            "start_minute": -1044,
            "open": 18_000,
            "high": 24_500,
            "low": 9_900,
            "close": 24_400,
            "volume_units": 294_000_000,
        }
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
        daily = updated["charts"]["1d"]
        assert daily["closed"] == charts["1d"]["closed"]
        assert daily["forming"]["close"] == 28_000
        assert daily["forming"]["volume_units"] == 330_000_000

    with running_terminal(make_replay(tmp_path / "changed", change_future=True)) as port:
        changed_open = view(port)
    for period in PERIODS:
        assert changed_open["charts"][period] == initial["charts"][period]


def test_fifteen_minute_window_with_less_than_one_closed_candle(tmp_path: Path):
    session = make_replay(tmp_path / "short", warmup=5, minute_count=57)
    state = session.view()
    fifteen = state["charts"]["15m"]
    assert fifteen["closed"] == []
    assert fifteen["forming"]["volume_units"] == 5_000_000

    for _ in range(10):
        state = session.act(state["revision"], "step")
    fifteen = state["charts"]["15m"]
    assert fifteen["forming"] is None
    assert len(fifteen["closed"]) == 1
    assert fifteen["closed"][0]["volume_units"] == 15_000_000
    assert fifteen["closed"][0]["close"] == state["last_price_ticks"]


def test_daily_candle_closes_at_utc_midnight(tmp_path: Path):
    session = make_replay(tmp_path / "midnight", warmup=539, minute_count=591)
    opened = session.view()
    at_midnight = session.act(opened["revision"], "step")
    candles = at_midnight["charts"]["1d"]
    assert candles["forming"] is None
    assert len(candles["closed"]) == len(opened["charts"]["1d"]["closed"]) + 1
    assert candles["closed"][-1]["close"] == at_midnight["last_price_ticks"]

    after_midnight = session.act(at_midnight["revision"], "step")
    next_candles = after_midnight["charts"]["1d"]
    assert next_candles["closed"] == candles["closed"]
    assert next_candles["forming"] == after_midnight["charts"]["1m"]["closed"][-1]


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


def test_tailnet_terminal_requires_the_configured_user_host_and_origin(tmp_path: Path):
    host = "game.example.ts.net"
    origin = f"https://{host}"
    owner = "owner@example.test"
    session = make_replay(tmp_path / "tailnet")
    with running_terminal(session, tailnet_origin=origin, tailnet_login=owner) as port:
        allowed = {"Host": host, "Tailscale-User-Login": owner}
        status, initial = request(port, "GET", "/api/state", headers=allowed)
        assert status == 200
        body = json.dumps({"revision": initial["revision"], "action": "step"}).encode()
        for headers in (
            {},
            {"Host": host},
            {**allowed, "Tailscale-User-Login": "guest@example.test"},
            {**allowed, "Host": f"127.0.0.1:{port}"},
            {**allowed, "Origin": "https://other.example.ts.net"},
        ):
            assert request(port, "POST", "/api/action", body, headers=headers)[0] == 403
        assert request(port, "GET", "/api/state", headers=allowed) == (200, initial)

        status, advanced = request(
            port, "POST", "/api/action", body, headers={**allowed, "Origin": origin}
        )
        assert status == 200
        assert advanced["revision"] == initial["revision"] + 1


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
        assert next_round["historical_start"] == "2024-02-28T16:13:00+00:00"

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
