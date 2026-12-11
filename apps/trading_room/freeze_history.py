"""Prepare the extended BTC/USDT spot demo from Binance's verified archives."""

from __future__ import annotations

import argparse
import csv
import io
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import urlopen
from zipfile import ZipFile

from apps.trading_room.replay import COLUMNS, DAY, HOUR, MINUTE, load_bars

ARCHIVE = "https://data.binance.vision/data/spot"
FIRST_MINUTE_DAY = "2024-02-25"
LAST_MINUTE_DAY = "2024-02-28"


def read_archive(url: str) -> bytes:
    for attempt in range(3):
        try:
            with urlopen(url, timeout=20) as source:
                return source.read()
        except OSError:
            if attempt == 2:
                raise


def archive_rows(kind: str, interval: str, label: str) -> list[list[str]]:
    name = f"BTCUSDT-{interval}-{label}"
    url = f"{ARCHIVE}/{kind}/klines/BTCUSDT/{interval}/{name}.zip"
    expected = read_archive(f"{url}.CHECKSUM").decode("ascii").split()[0]
    contents = read_archive(url)
    if sha256(contents).hexdigest() != expected:
        raise ValueError(f"{name} 校验值与 Binance 不一致")
    with ZipFile(io.BytesIO(contents)) as archive, archive.open(f"{name}.csv") as source:
        return list(csv.reader(io.TextIOWrapper(source, encoding="utf-8")))


def epoch(day: str) -> int:
    return int(datetime.fromisoformat(day).replace(tzinfo=UTC).timestamp())


def write_history(path: Path, rows: list[list[str]], first: int, end: int, period: int) -> None:
    with path.open("x", encoding="utf-8", newline="") as target:
        writer = csv.writer(target)
        writer.writerow(COLUMNS)
        for row in rows:
            timestamp = (
                int(row[0]) // 1000
            )  # These spot archives predate the switch to microseconds.
            if first <= timestamp < end:
                writer.writerow([timestamp, *row[1:6]])
    bars = load_bars(path, period_seconds=period)
    if bars[0].start != first or bars[-1].end != end:
        raise ValueError(f"{path.name} 未覆盖完整的约定区间")
    print(f"{path.name}\t{len(bars)} 根\t{sha256(path.read_bytes()).hexdigest()}")


def main() -> None:
    parser = argparse.ArgumentParser(description="下载并校验扩展版 BTC/USDT 历史回放样本")
    parser.add_argument("directory", type=Path, help="输出目录，须不存在或为空")
    destination = parser.parse_args().directory
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists() and (not destination.is_dir() or any(destination.iterdir())):
        parser.error("输出目录必须为空")

    months = [
        f"{year}-{month:02d}"
        for year in (2022, 2023, 2024)
        for month in range(1, 13)
        if "2022-09" <= f"{year}-{month:02d}" <= "2024-02"
    ]
    first = datetime.fromisoformat(FIRST_MINUTE_DAY).date()
    last = datetime.fromisoformat(LAST_MINUTE_DAY).date()
    minute_days = [first + timedelta(days=index) for index in range((last - first).days + 1)]
    with TemporaryDirectory(dir=destination.parent) as temporary:
        staged = Path(temporary) / "history"
        staged.mkdir()
        with ThreadPoolExecutor(max_workers=6) as pool:
            minutes = [
                pool.submit(archive_rows, "daily", "1m", day.isoformat()) for day in minute_days
            ]
            hours = pool.submit(archive_rows, "monthly", "1h", "2024-02")
            days = [pool.submit(archive_rows, "monthly", "1d", month) for month in months]
            start = epoch(FIRST_MINUTE_DAY)
            minute_rows = [row for future in minutes for row in future.result()]
            write_history(
                staged / "btcusdt-1m-opening.csv",
                minute_rows,
                start,
                epoch(LAST_MINUTE_DAY) + DAY,
                MINUTE,
            )
            write_history(
                staged / "btcusdt-1h-opening.csv", hours.result(), epoch("2024-02-01"), start, HOUR
            )
            daily = [row for future in days for row in future.result()]
            write_history(staged / "btcusdt-1d-opening.csv", daily, epoch("2022-09-01"), start, DAY)
        if destination.exists():
            destination.rmdir()
        staged.rename(destination)


if __name__ == "__main__":
    main()
