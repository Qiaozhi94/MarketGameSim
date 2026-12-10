from pathlib import Path

import pytest

from apps.trading_room.replay import ReplaySession, load_bars

HEADER = "timestamp,open,high,low,close,volume\n"
HISTORY = [
    "1700000040,100.00,106.00,99.00,105.00,2.5",
    "1700000100,110.00,115.00,109.00,112.00,3.0",
    "1700000160,120.00,125.00,118.00,123.00,4.5",
    "1700000220,130.00,140.00,129.00,135.00,5.0",
    "1700000280,140.00,160.00,138.00,150.00,6.5",
]
INITIAL_CASH = 1_000_000_000


def write_history(path: Path, rows: list[str]) -> Path:
    path.write_text(HEADER + "\n".join(rows) + "\n", encoding="utf-8")
    return path


@pytest.fixture
def replay(tmp_path: Path) -> ReplaySession:
    return ReplaySession(load_bars(write_history(tmp_path / "history.csv", HISTORY)), warmup=2)


def act(replay: ReplaySession, action: str, percent: int | None = None) -> dict:
    return replay.act(replay.view()["revision"], action, percent)


def test_replay_exposes_completed_history_and_queues_orders(replay: ReplaySession) -> None:
    initial = replay.view()
    assert initial["phase"] == "playing"
    assert initial["revision"] == 0
    assert initial["remaining"] == 3
    assert len(initial["bars"]) == 2
    assert initial["cash_units"] == INITIAL_CASH
    assert initial["position_units"] == 0
    assert initial["net_pnl_units"] is None
    assert initial["pending"] is None
    assert initial["fills"] == []

    queued = act(replay, "buy", 50)
    assert queued["pending"] is not None
    assert queued["bars"] == initial["bars"]
    assert queued["cash_units"] == INITIAL_CASH
    assert queued["position_units"] == 0
    assert queued["fills"] == []

    advanced = act(replay, "step")
    assert advanced["remaining"] == 2
    assert len(advanced["bars"]) == 3
    assert advanced["pending"] is None
    assert advanced["position_units"] == 41_625
    assert advanced["cash_units"] == 500_000_500


def test_replay_prices_orders_at_the_next_open_and_settles_at_final_close(
    replay: ReplaySession,
) -> None:
    act(replay, "buy", 50)
    act(replay, "step")
    act(replay, "sell", 50)
    partial = act(replay, "step")
    assert partial["position_units"] == 20_813

    finished = act(replay, "step")
    assert finished["phase"] == "finished"
    assert finished["symbol"] == "BTC/USDT"
    assert finished["remaining"] == 0
    assert finished["position_units"] == 0
    assert finished["cash_units"] == 1_082_168_749
    assert finished["net_pnl_units"] == 82_168_749
    assert finished["passed"] is True
    assert [
        (
            fill["side"],
            fill["price_ticks"],
            fill["quantity_units"],
            fill["fee_units"],
            fill["reason"],
        )
        for fill in finished["fills"]
    ] == [
        ("buy", 12_000, 41_625, 499_500, "market"),
        ("sell", 13_000, 20_812, 270_556, "market"),
        ("sell", 15_000, 20_813, 312_195, "settlement"),
    ]

    with pytest.raises(ValueError):
        act(replay, "step")
    assert replay.view() == finished


def test_replay_restarts_with_the_same_state_and_deterministic_fills(
    replay: ReplaySession,
) -> None:
    def finish_trade() -> dict:
        act(replay, "buy", 100)
        act(replay, "step")
        act(replay, "step")
        return act(replay, "step")

    initial = replay.view()
    first_run = finish_trade()
    restarted = act(replay, "restart")
    assert restarted["revision"] > first_run["revision"]
    assert {key: value for key, value in restarted.items() if key != "revision"} == {
        key: value for key, value in initial.items() if key != "revision"
    }

    second_run = finish_trade()
    assert second_run["fills"] == first_run["fills"]
    assert second_run["net_pnl_units"] == first_run["net_pnl_units"]


def test_zero_profit_without_orders_does_not_pass(replay: ReplaySession) -> None:
    act(replay, "step")
    act(replay, "step")
    finished = act(replay, "step")
    assert finished["phase"] == "finished"
    assert finished["net_pnl_units"] == 0
    assert finished["passed"] is False
    assert finished["cash_units"] == INITIAL_CASH
    assert finished["fills"] == []


def test_invalid_and_stale_orders_are_rejected_without_side_effects(
    replay: ReplaySession,
) -> None:
    initial = replay.view()
    for invalid_percent in (0, 101, 12.5, True):
        with pytest.raises(ValueError):
            replay.act(initial["revision"], "buy", invalid_percent)
        assert replay.view() == initial

    queued = act(replay, "buy", 50)
    with pytest.raises(ValueError):
        replay.act(initial["revision"], "step")
    assert replay.view() == queued


@pytest.mark.parametrize(
    "invalid_row",
    [
        "1700000220,120.00,125.00,118.00,123.00,4.5",
        "1700000160,120.00,119.00,118.00,123.00,4.5",
        "1700000160,120.001,125.00,118.00,123.00,4.5",
        "1700000160,120.00,125.00,118.00,123.00,-4.5",
    ],
)
def test_load_bars_rejects_invalid_history(tmp_path: Path, invalid_row: str) -> None:
    path = write_history(tmp_path / "invalid.csv", [*HISTORY[:2], invalid_row])
    with pytest.raises(ValueError):
        load_bars(path)


def test_only_one_order_can_wait_and_empty_positions_cannot_sell(replay: ReplaySession) -> None:
    initial = replay.view()
    with pytest.raises(ValueError, match="没有可卖出"):
        act(replay, "sell", 50)
    assert replay.view() == initial

    queued = act(replay, "buy", 25)
    with pytest.raises(ValueError, match="只能提交一笔"):
        act(replay, "buy", 75)
    assert replay.view() == queued

    assert act(replay, "cancel")["pending"] is None
    assert act(replay, "buy", 75)["pending"]["percent"] == 75


def test_gap_rechecks_minimum_tradable_quantity_at_the_next_open(tmp_path: Path) -> None:
    history = [*HISTORY[:2], "1700000160,150000,151000,149000,150100,4.5", *HISTORY[3:]]
    replay = ReplaySession(load_bars(write_history(tmp_path / "gap.csv", history)), warmup=2)
    assert act(replay, "buy", 1)["pending"] is not None

    advanced = act(replay, "step")
    assert advanced["pending"] is None
    assert advanced["position_units"] == 0
    assert advanced["cash_units"] == INITIAL_CASH
    assert advanced["fills"] == []
    assert "不足 0.001 BTC" in advanced["notice"]


def test_load_bars_reports_an_unclosed_csv_header_as_an_input_error(tmp_path: Path) -> None:
    path = tmp_path / "malformed-header.csv"
    path.write_text('"' + HEADER, encoding="utf-8")
    with pytest.raises(ValueError, match=r"malformed-header\.csv 第 1 行"):
        load_bars(path)


def test_load_bars_rejects_dates_after_the_supported_utc_range(tmp_path: Path) -> None:
    path = write_history(tmp_path / "unrepresentable.csv", ["253402300800,120,125,118,123,4.5"])
    with pytest.raises(ValueError, match="时间超出 UTC 日期范围"):
        load_bars(path)


def test_load_bars_rejects_subtick_precision_beyond_the_decimal_context(tmp_path: Path) -> None:
    path = write_history(
        tmp_path / "subtick.csv",
        ["1700000040,100.00000000000000000000000000001,100,100,100,2.5"],
    )
    with pytest.raises(ValueError, match="最小刻度"):
        load_bars(path)
