"""按版本只读访问 AlphaMill 已发布的加密货币历史行情。"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

DATASETS = ("ohlcv_1m", "derivatives_funding_rates", "derivatives_open_interest")


def _utc_timestamp(value: str) -> datetime:
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("请输入带时区的 ISO 8601 时间") from exc
    if timestamp.tzinfo is None:
        raise argparse.ArgumentTypeError("时间必须带时区，例如 2026-12-09T00:00:00Z")
    return timestamp.astimezone(UTC)


def catalog(lake_root: Path, version: str, *, verify_files: bool = False) -> dict:
    """列出各数据集的版本摘要，以及交易对和采样周期的可用覆盖。"""
    from alphamill.data_bridge import manifest, registry

    datasets = {}
    for name in DATASETS:
        spec = registry.require_dataset(name)
        snapshot = manifest.load_manifest(lake_root, name, version)
        if snapshot["status"] != "valid" or snapshot["quality"]["unresolved_total"]:
            raise ValueError(f"{name}/{version} 未通过数据质量校验")
        digest = manifest.verify_value_digest(spec, snapshot)
        if verify_files:
            manifest.validate_manifest_integrity(lake_root, snapshot)

        series = {}
        for partition in snapshot["partitions"]:
            key = partition["logical_partition_key"]
            timeframe = "1m" if name == "ohlcv_1m" else key.get("timeframe")
            identifier = (key["exchange"], key["pair"], timeframe)
            start, end = partition["time_min"], partition["time_max"]
            coverage = series.setdefault(
                identifier,
                {
                    "exchange": key["exchange"],
                    "pair": key["pair"],
                    "timeframe": timeframe,
                    "first_time": start,
                    "last_time": end,
                    "rows": 0,
                },
            )
            coverage["first_time"] = min(coverage["first_time"], start)
            coverage["last_time"] = max(coverage["last_time"], end)
            coverage["rows"] += partition["rows"]

        datasets[name] = {
            "market_type": spec.market_type,
            "value_digest": digest,
            "rows": snapshot["rows"],
            "series": [series[key] for key in sorted(series)],
        }
    return {"data_version": version, "datasets": datasets}


def read_history(
    lake_root: Path,
    version: str,
    dataset: str,
    start: datetime,
    end: datetime,
    *,
    pairs: list[str] | None = None,
):
    """读取指定半开时间区间，保留源行情的小数精度。"""
    from alphamill.data_bridge import registry
    from alphamill.data_bridge.reader import read

    if dataset not in DATASETS:
        raise ValueError(f"未接入的数据集：{dataset}")
    if start.utcoffset() is None or end.utcoffset() is None or start >= end:
        raise ValueError("起止时间须带时区，且结束时间须晚于开始时间")

    result = read(dataset, version, start, end, pairs=pairs, lake_root=lake_root)
    frame = result.frame
    for column in registry.require_dataset(dataset).projection:
        if column.logical_type == registry.TIMESTAMPTZ:
            frame[column.name] = frame[column.name].dt.tz_convert("UTC")
    return frame


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lake-root", type=Path, required=True)
    parser.add_argument("--version", required=True, help="AlphaMill 快照版本，例如 v2026.12.10")
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("catalog", help="输出交易对、覆盖范围和版本摘要")
    listing.add_argument("--verify-files", action="store_true", help="核对所有分区文件的 SHA-256")
    query = commands.add_parser("read", help="输出指定时间窗口的 CSV")
    query.add_argument("dataset", choices=DATASETS)
    query.add_argument("--pair", action="append", help="交易对，例如 BTC-USDT，可重复指定")
    query.add_argument("--start", type=_utc_timestamp, required=True)
    query.add_argument("--end", type=_utc_timestamp, required=True)
    args = parser.parse_args()

    try:
        from alphamill.data_bridge.errors import DataBridgeError
    except ImportError:
        parser.exit(2, "请使用已安装 AlphaMill data_bridge 的 Python 3.14 环境。\n")

    try:
        if args.command == "catalog":
            info = catalog(args.lake_root, args.version, verify_files=args.verify_files)
            print(json.dumps(info, ensure_ascii=False, indent=2))
        else:
            frame = read_history(
                args.lake_root, args.version, args.dataset, args.start, args.end, pairs=args.pair
            )
            frame.to_csv(sys.stdout, index=False)
    except (DataBridgeError, ImportError, OSError, ValueError) as exc:
        parser.exit(2, f"行情读取失败：{exc}\n")


if __name__ == "__main__":
    main()
