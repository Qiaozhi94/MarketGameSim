"""Offline spot-trading session over frozen candles."""

from __future__ import annotations

import csv
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from itertools import groupby
from pathlib import Path
from random import randrange

from market_game_sim.config.types import round_fee

MINUTE = 60
HOUR = 60 * MINUTE
DAY = 24 * HOUR
WEEK = 7 * DAY
MONDAY = 4 * DAY
UTC_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
MAX_UTC_TIMESTAMP = (datetime.max.replace(tzinfo=UTC) - UTC_EPOCH) // timedelta(seconds=1)
ROUND_MINUTES = 52
PREFERRED_HISTORY = 3 * DAY // MINUTE
PRICE_TICKS_PER_USDT = 100
QUANTITY_UNITS_PER_BTC = 1000
CASH_UNITS_PER_USDT = PRICE_TICKS_PER_USDT * QUANTITY_UNITS_PER_BTC
VOLUME_UNITS_PER_BTC = 10**8
INITIAL_CASH = 10_000 * CASH_UNITS_PER_USDT
FEE_BPS = 10
COLUMNS = ["timestamp", "open", "high", "low", "close", "volume"]


@dataclass(frozen=True)
class Bar:
    start: int
    end: int
    open: int
    high: int
    low: int
    close: int
    volume_units: int

    def view(self, opening: int) -> dict:
        return {
            "start_minute": (self.start - opening) // MINUTE,
            "open": self.open,
            "high": self.high,
            "low": self.low,
            "close": self.close,
            "volume_units": self.volume_units,
        }


def _units(text: str, scale: int) -> int:
    amount = Decimal(text)
    if not amount.is_finite() or not 0 <= amount <= 10**9:
        raise ValueError("数值超出有效范围")
    aligned = amount.quantize(Decimal(1) / scale)
    if amount != aligned:
        raise ValueError("数值超过行情允许的最小刻度")
    return int(aligned * scale)


def load_bars(path: Path, *, period_seconds: int = MINUTE) -> tuple[Bar, ...]:
    """Read a contiguous laterally aligned series, with Unix seconds as open times."""
    if period_seconds not in (MINUTE, HOUR, DAY):
        raise ValueError("只接受分钟、小时或日线数据")
    bars = []
    with path.open(encoding="utf-8", newline="") as source:
        reader = csv.DictReader(source, strict=True)
        try:
            if reader.fieldnames != COLUMNS:
                raise ValueError(f"列必须是 {','.join(COLUMNS)}")
            for row in reader:
                if None in row or any(value is None for value in row.values()):
                    raise ValueError("列数不正确")
                start = int(row["timestamp"])
                if not 0 <= start <= MAX_UTC_TIMESTAMP - period_seconds:
                    raise ValueError("时间超出 UTC 日期范围")
                if start % period_seconds or (bars and bars[-1].end != start):
                    raise ValueError("时间没有按周期对齐，或存在重复或缺档")
                opening, high, low, closing = [
                    _units(row[name], PRICE_TICKS_PER_USDT) for name in COLUMNS[1:5]
                ]
                if not 0 < low <= min(opening, closing) <= max(opening, closing) <= high:
                    raise ValueError("开、高、低、收价格不一致")
                volume = _units(row["volume"], VOLUME_UNITS_PER_BTC)
                bars.append(Bar(start, start + period_seconds, opening, high, low, closing, volume))
        except (ValueError, csv.Error, InvalidOperation) as exc:
            raise ValueError(f"{path.name} 第 {max(reader.line_num, 1)} 行：{exc}") from exc
    if not bars:
        raise ValueError(f"{path.name} 没有行情数据")
    return tuple(bars)


def _aggregate(bars: Sequence[Bar], period: int, anchor: int = 0) -> list[Bar]:
    """Aggregate from the first known interval boundary, retaining the true right edge."""
    result = []
    for start, group in groupby(
        bars, key=lambda bar: (bar.start - anchor) // period * period + anchor
    ):
        parts = tuple(group)
        if parts[0].start != start:
            continue
        result.append(
            Bar(
                start,
                parts[-1].end,
                parts[0].open,
                max(bar.high for bar in parts),
                min(bar.low for bar in parts),
                parts[-1].close,
                sum(bar.volume_units for bar in parts),
            )
        )
    return result


class ReplaySession:
    """Authoritative trading state; the host serializes commands to it."""

    def __init__(
        self,
        minutes: Sequence[Bar],
        *,
        warmup: int | None,
        round_minutes: int | None = None,
        hours: Sequence[Bar] = (),
        days: Sequence[Bar] = (),
        symbol: str = "BTC/USDT",
        snapshot_minutes: bool = True,
    ) -> None:
        if warmup is not None and type(warmup) is not int:
            raise ValueError("开局位置必须为已收盘的整分钟数")
        if not minutes:
            raise ValueError("分钟行情为空")
        self._minutes = tuple(minutes) if snapshot_minutes else minutes
        self._hours = tuple(hours)
        self._days = tuple(days)
        self._symbol = symbol
        self._revision = 0
        first_minute = self._minutes[0].start // MINUTE
        self._first_start = 1
        if self._hours or self._days:
            # Start only once one full five-minute bar can be assembled from the CSV.
            self._first_start = (-first_minute % 5) + 5
        if round_minutes is None:
            round_minutes = ROUND_MINUTES if warmup is None else len(minutes) - warmup
        if type(round_minutes) is not int or round_minutes < 1:
            raise ValueError("回放窗口至少包含一根分钟 K 线")
        self._round_minutes = round_minutes
        self._last_start = len(minutes) - round_minutes
        if self._last_start < self._first_start:
            raise ValueError("分钟数据不足以提供开局历史和完整回放窗口")
        # Keep three days of context when the sample still offers multiple starts.
        preferred = (
            PREFERRED_HISTORY if self._last_start > PREFERRED_HISTORY else self._last_start // 2
        )
        self._random_after = max(self._first_start, preferred)
        if warmup is None:
            warmup = randrange(self._random_after, self._last_start + 1)
        if not self._first_start <= warmup <= self._last_start:
            raise ValueError("开局位置必须有已知历史和完整回放窗口")
        self._start(warmup)
        if self._hours or self._days:
            self._validate_history()

    def _can_randomize(self) -> bool:
        return self._random_after < self._last_start or self._warmup != self._last_start

    def _start(self, warmup: int) -> None:
        self._warmup = warmup
        self._end = warmup + self._round_minutes
        self._opening = self._minutes[warmup].start
        self._reset()

    def _validate_history(self) -> None:
        first_minute = self._minutes[0].start
        midnight = first_minute // DAY * DAY
        if (
            not self._hours
            or not self._days
            or self._hours[-1].end != first_minute
            or self._days[-1].end != midnight
            or self._hours[0].start > midnight
        ):
            raise ValueError("日线、小时与分钟输入的交界不连续")
        for name, window in self._charts().items():
            # A short warmup can still supply a genuine forming 15-minute candle.
            if not window["closed"] and (name != "15m" or window["forming"] is None):
                raise ValueError(f"{name} 缺少已收盘的开场 K 线")

    def _reset(self) -> None:
        self._cursor = self._warmup
        self._cash = INITIAL_CASH
        self._position = 0
        self._fills: list[dict] = []
        self._pending: tuple[str, int] | None = None
        self._notice: str | None = None

    def _charts(self) -> dict:
        visible = self._minutes[: self._cursor]
        clock = visible[-1].end
        midnight = self._minutes[0].start // DAY * DAY
        hours = [*self._hours, *_aggregate(visible, HOUR)]
        days = [*self._days, *_aggregate([bar for bar in hours if bar.start >= midnight], DAY)]
        periods = {
            "1m": (MINUTE, visible),
            "5m": (5 * MINUTE, _aggregate(visible, 5 * MINUTE)),
            "15m": (15 * MINUTE, _aggregate(visible, 15 * MINUTE)),
            "1h": (HOUR, hours),
            "4h": (4 * HOUR, _aggregate(hours, 4 * HOUR)),
            "1d": (DAY, days),
            "1w": (WEEK, _aggregate(days, WEEK, MONDAY)),
        }
        charts = {}
        for name, (duration, bars) in periods.items():
            forming = bars[-1] if bars and bars[-1].start + duration > clock else None
            closed = bars[:-1] if forming else bars
            charts[name] = {
                "closed": [bar.view(self._opening) for bar in closed],
                "forming": forming.view(self._opening) if forming else None,
            }
        return charts

    def view(self) -> dict:
        charts = self._charts()
        bar = self._minutes[self._cursor - 1]
        remaining = self._end - self._cursor
        net = self._cash - INITIAL_CASH if remaining == 0 else None
        return {
            "revision": self._revision,
            "phase": "playing" if remaining else "finished",
            "remaining": remaining,
            "can_randomize": self._can_randomize(),
            "market_minute": (bar.end - self._opening) // MINUTE,
            "last_price_ticks": bar.close,
            "charts": charts,
            "bars": charts["1m"]["closed"],
            "cash_units": self._cash,
            "position_units": self._position,
            "equity_units": self._cash + self._position * bar.close,
            "pending": dict(zip(("side", "percent"), self._pending, strict=True))
            if self._pending
            else None,
            "fills": [fill.copy() for fill in self._fills],
            "notice": self._notice,
            "net_pnl_units": net,
            "passed": net > 0 if net is not None else None,
            "symbol": self._symbol,
            "historical_start": (UTC_EPOCH + timedelta(seconds=self._opening)).isoformat(),
        }

    def act(self, revision: int, action: str, percent: int | None = None) -> dict:
        if type(revision) is not int or revision != self._revision:
            raise ValueError("页面状态已更新，请重新操作")
        if action in ("buy", "sell"):
            self._queue(action, percent)
        elif self._cursor == self._end and action in ("restart", "randomize"):
            if action == "restart":
                self._reset()
            else:
                if not self._can_randomize():
                    raise ValueError("数据中没有其他可用开局位置")
                excludes_current = self._warmup >= self._random_after
                warmup = randrange(self._random_after, self._last_start + 1 - excludes_current)
                self._start(warmup + (excludes_current and warmup >= self._warmup))
        elif self._cursor < self._end:
            if action == "step":
                self._step()
            elif action == "cancel" and self._pending:
                self._pending = None
                self._notice = "已撤销待成交委托"
            else:
                raise ValueError("当前不能执行这个操作")
        else:
            raise ValueError("本局已结束，可以重开")
        self._revision += 1
        return self.view()

    def _queue(self, side: str, percent: int | None) -> None:
        if self._cursor == self._end:
            raise ValueError("本局已结束，可以重开")
        if self._pending:
            raise ValueError("每步只能提交一笔委托，请先撤单或推进时间")
        if type(percent) is not int or not 1 <= percent <= 100:
            raise ValueError("下单比例必须是 1 到 100 的整数")
        if side == "sell" and self._position == 0:
            raise ValueError("当前没有可卖出的持仓")
        self._pending = (side, percent)
        self._notice = None

    def _step(self) -> None:
        bar = self._minutes[self._cursor]
        self._notice = None
        if self._pending:
            side, percent = self._pending
            if side == "buy":
                budget = self._cash * percent // 100
                quantity = budget * 10_000 // (bar.open * (10_000 + FEE_BPS))
            else:
                quantity = self._position * percent // 100
            self._pending = None
            if quantity:
                self._fill(side, quantity, bar.open, bar.start, "market")
            else:
                self._notice = "可成交数量不足 0.001 BTC，委托已取消"
        self._cursor += 1
        if self._cursor == self._end:
            self._settle(bar)

    def _settle(self, bar: Bar) -> None:
        self._pending = None
        if self._position:
            self._fill("sell", self._position, bar.close, bar.end, "settlement")

    def _fill(self, side: str, quantity: int, price: int, timestamp: int, reason: str) -> None:
        notional = price * quantity
        fee = round_fee(notional, FEE_BPS)
        if side == "buy":
            self._cash -= notional + fee
            self._position += quantity
        else:
            self._cash += notional - fee
            self._position -= quantity
        self._fills.append(
            {
                "side": side,
                "price_ticks": price,
                "quantity_units": quantity,
                "fee_units": fee,
                "reason": reason,
                "market_minute": (timestamp - self._opening) // MINUTE,
            }
        )
