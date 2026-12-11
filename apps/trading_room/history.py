"""Indexed BTC replay history, built offline from validated minute candles."""

from __future__ import annotations

import argparse
import csv
import gzip
import sqlite3
from collections.abc import Iterable, Sequence
from pathlib import Path

from apps.trading_room.replay import DAY, HOUR, MINUTE, MONDAY, WEEK, Bar, ReplaySession

PERIODS = {
    "1m": MINUTE,
    "5m": 5 * MINUTE,
    "15m": 15 * MINUTE,
    "1h": HOUR,
    "4h": 4 * HOUR,
    "1d": DAY,
    "1w": WEEK,
}
FIELDS = "start, end, open, high, low, close, volume"
PAGE_SIZE = 1800
REPLAY_CONTEXT = 420


def _bucket_start(timestamp: int, period: str) -> int:
    duration = PERIODS[period]
    anchor = MONDAY if period == "1w" else 0
    return (timestamp - anchor) // duration * duration + anchor


def _build_index(source: Iterable[Sequence[str]], database: sqlite3.Connection) -> None:
    database.executescript("""
        CREATE TABLE bars (
            period TEXT NOT NULL, start INTEGER NOT NULL, end INTEGER NOT NULL,
            open INTEGER NOT NULL, high INTEGER NOT NULL, low INTEGER NOT NULL,
            close INTEGER NOT NULL, volume INTEGER NOT NULL,
            PRIMARY KEY (period, start)
        ) WITHOUT ROWID;
    """)
    pending = {}
    rows = []
    previous_end = None
    aggregates = tuple(PERIODS)[1:]
    for fields in source:
        start, opening, high, low, closing, volume = map(int, fields)
        if (
            start < 0
            or start % MINUTE
            or (previous_end is not None and start != previous_end)
            or not 0 < low <= min(opening, closing) <= max(opening, closing) <= high
            or volume < 0
        ):
            raise ValueError(f"无效或不连续的分钟行情：{start}")
        end = start + MINUTE
        previous_end = end
        rows.append(("1m", start, end, opening, high, low, closing, volume))
        for period in aggregates:
            bucket = _bucket_start(start, period)
            item = pending.get(period)
            if item is None or item[0] != bucket:
                if item is not None:
                    rows.append((period, *item))
                pending[period] = [bucket, end, opening, high, low, closing, volume]
            else:
                item[1] = end
                item[3] = max(item[3], high)
                item[4] = min(item[4], low)
                item[5] = closing
                item[6] += volume
        if len(rows) >= 8192:
            database.executemany("INSERT INTO bars VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
            rows.clear()
    if previous_end is None:
        raise ValueError("没有分钟行情")
    rows.extend((period, *item) for period, item in pending.items())
    database.executemany("INSERT INTO bars VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)


class _Minutes(Sequence[Bar]):
    def __init__(self, history: History):
        self.history = history

    def __len__(self) -> int:
        return (self.history.end - self.history.start) // MINUTE

    def __getitem__(self, index: int) -> Bar:
        if index < 0:
            index += len(self)
        if not 0 <= index < len(self):
            raise IndexError(index)
        start = self.history.start + index * MINUTE
        return self.history.bar("1m", start)


class History:
    def __init__(self, path: Path):
        self.database = sqlite3.connect(
            f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True, check_same_thread=False
        )
        self.start = self.database.execute(
            "SELECT start FROM bars WHERE period='1m' ORDER BY start LIMIT 1"
        ).fetchone()[0]
        self.end = self.database.execute(
            "SELECT end FROM bars WHERE period='1m' ORDER BY start DESC LIMIT 1"
        ).fetchone()[0]

    def bar(self, period: str, start: int) -> Bar:
        row = self.database.execute(
            f"SELECT {FIELDS} FROM bars WHERE period=? AND start=?", (period, start)
        ).fetchone()
        if row is None:
            raise ValueError("所选时间没有行情")
        return Bar(*row)

    def page(self, period: str, before: int | None = None) -> dict:
        if period not in PERIODS:
            raise ValueError("不支持该 K 线周期")
        end = self.end if before is None else before
        rows = self.database.execute(
            f"SELECT {FIELDS} FROM bars WHERE period=? AND start<? ORDER BY start DESC LIMIT ?",
            (period, end, PAGE_SIZE + 1),
        ).fetchall()
        return {
            "symbol": "BTC/USDT",
            "first": self.start,
            "end": self.end,
            "more": len(rows) > PAGE_SIZE,
            "bars": list(reversed(rows[:PAGE_SIZE])),
        }

    def window(self, period: str, clock: int) -> tuple[list[Bar], Bar | None]:
        bucket = _bucket_start(clock, period)
        closed = [
            Bar(*row)
            for row in reversed(
                self.database.execute(
                    f"SELECT {FIELDS} FROM bars WHERE period=? AND start<? "
                    "ORDER BY start DESC LIMIT ?",
                    (period, bucket, REPLAY_CONTEXT),
                ).fetchall()
            )
        ]
        forming = None
        if bucket < clock:
            # Completed minutes alone determine the still-forming candle's prices and volume.
            span = (max(bucket, self.start), clock)
            stats = self.database.execute(
                """SELECT MAX(high), MIN(low), SUM(volume) FROM bars
                   WHERE period='1m' AND start>=? AND start<?""",
                span,
            ).fetchone()
            if stats[0] is not None:
                first = self.bar("1m", span[0])
                last = self.bar("1m", clock - MINUTE)
                forming = Bar(bucket, clock, first.open, stats[0], stats[1], last.close, stats[2])
        return closed, forming

    def replay(self, period: str, start: int) -> HistoricalReplay:
        if period not in PERIODS or type(start) is not int:
            raise ValueError("请选择一根实际存在的 K 线")
        candle = self.bar(period, start)
        clock = candle.end
        if clock >= self.end:
            raise ValueError("末根 K 线后没有行情，请选择更早的 K 线")
        return HistoricalReplay(self, clock)


class HistoricalReplay(ReplaySession):
    def __init__(self, history: History, clock: int):
        self.history = history
        super().__init__(
            _Minutes(history),
            warmup=(clock - history.start) // MINUTE,
            snapshot_minutes=False,
        )
        self.opening_price = history.bar("1m", clock - MINUTE).close

    def _charts(self) -> dict:
        clock = self._opening + (self._cursor - self._warmup) * MINUTE
        charts = {}
        for period in PERIODS:
            closed, forming = self.history.window(period, clock)
            charts[period] = {
                "closed": [bar.view(self._opening) for bar in closed],
                "forming": forming.view(self._opening) if forming else None,
            }
        return charts

    def view(self) -> dict:
        return {**super().view(), "opening_price_ticks": self.opening_price}

    def advance(self, revision: int, period: str) -> dict:
        if period not in PERIODS:
            raise ValueError("不支持该 K 线周期")
        if type(revision) is not int or revision != self._revision:
            raise ValueError("页面状态已更新，请重新操作")
        if self._cursor == self._end:
            raise ValueError("本局已结束")
        clock = self._minutes[self._cursor].start
        target = _bucket_start(clock, period) + PERIODS[period]
        step_count = (min(target, self.history.end) - clock) // MINUTE
        self._step()
        if step_count > 1:
            # A queued market order executes on the first minute of this step.
            self._cursor += step_count - 2
            self._step()
        self._revision += 1
        return self.view()

    def finish(self, revision: int) -> dict:
        if type(revision) is not int or revision != self._revision:
            raise ValueError("页面状态已更新，请重新操作")
        if self._cursor == self._end:
            return self.view()
        self._end = self._cursor
        self._settle(self._minutes[self._cursor - 1])
        self._revision += 1
        return self.view()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="gzip CSV containing verified integer candles")
    parser.add_argument("database", type=Path, help="SQLite index output")
    args = parser.parse_args()
    # Build under a temporary name. Only publish an index after every row is validated.
    temporary = args.database.with_suffix(".tmp")
    with temporary.open("xb"):
        pass
    try:
        with sqlite3.connect(temporary) as database, gzip.open(args.source, "rt") as source:
            _build_index(csv.reader(source), database)
        temporary.replace(args.database)
    finally:
        temporary.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
