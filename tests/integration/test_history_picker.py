"""Regression coverage for selecting a candle from indexed historical data."""

import sqlite3
from pathlib import Path

import pytest

from apps.trading_room.history import PAGE_SIZE, History, _build_index
from apps.trading_room.replay import DAY, MINUTE

START = 1725926400  # 2024-09-10 UTC
MINUTES = 3 * DAY // MINUTE
PRICE = 5_000_000


@pytest.fixture
def history(tmp_path: Path):
    path = tmp_path / "btc.sqlite"
    with sqlite3.connect(path) as database:
        _build_index(
            (
                [
                    str(value)
                    for value in (
                        START + index * MINUTE,
                        PRICE + index,
                        PRICE + index + 2,
                        PRICE + index - 1,
                        PRICE + index + 1,
                        1000,
                    )
                ]
                for index in range(MINUTES)
            ),
            database,
        )
    index = History(path)
    yield index
    index.database.close()


def test_history_pages_back_without_repeating_a_candle(history: History) -> None:
    latest = history.page("1m")
    earlier = history.page("1m", latest["bars"][0][0])
    assert latest["more"] and len(latest["bars"]) == PAGE_SIZE
    assert earlier["bars"][-1][1] == latest["bars"][0][0]
    assert len(history.page("1d")["bars"]) == 3
    with pytest.raises(ValueError, match="末根"):
        history.replay("1d", START + 2 * DAY)


def test_select_day_then_advance_on_the_minute_clock(history: History) -> None:
    replay = history.replay("1d", START)
    opened = replay.view()
    opening = START + DAY
    assert opened["historical_start"] == "2024-09-11T00:00:00+00:00"
    assert opened["market_minute"] == 0
    assert opened["charts"]["1d"]["forming"] is None
    assert all(
        bar["start_minute"] < 0 for window in opened["charts"].values() for bar in window["closed"]
    )
    assert opened["opening_price_ticks"] == PRICE + DAY // MINUTE

    queued = replay.act(opened["revision"], "buy", 50)
    advanced = replay.advance(queued["revision"], "1h")
    assert advanced["market_minute"] == 60
    assert advanced["fills"][0]["price_ticks"] == history.bar("1m", opening).open
    assert advanced["charts"]["1d"]["forming"]["close"] == advanced["last_price_ticks"]
    with pytest.raises(ValueError, match="页面状态"):
        replay.advance(queued["revision"], "1d")
    end = replay.finish(advanced["revision"])
    assert end["phase"] == "finished" and end["position_units"] == 0
    assert end["fills"][-1]["reason"] == "settlement"
