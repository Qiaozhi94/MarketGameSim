"""Launch the local historical replay terminal."""

from __future__ import annotations

import argparse
import json
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib.resources import files
from pathlib import Path

from apps.trading_room.replay import ROUND_MINUTES, ReplaySession, load_bars


def _inline_script(document: str, name: str) -> str:
    _, marker, tail = document.partition(f'<script id="{name}">')
    source, closing_tag, _ = tail.partition("</script>")
    if not marker or not closing_tag:
        raise ValueError(f"缺少图表脚本：{name}")
    return source


def create_server(session: ReplaySession, port: int) -> HTTPServer:
    terminal = Path(__file__).with_name("terminal.html").read_bytes()
    # The research servers deliver self-contained HTML, including the pinned offline library.
    owner_terminal = files("market_game_sim").joinpath("experiment", "h2", "owner_terminal.html")
    owner_html = owner_terminal.read_text(encoding="utf-8")
    chart_asset = "\n".join(
        _inline_script(owner_html, name)
        for name in ("lightweight-charts-vendor", "candlestick-chart")
    ).encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def _send(self, body: bytes, content_type: str, status: int = 200) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, value: dict, status: int = 200) -> None:
            self._send(json.dumps(value, ensure_ascii=False).encode(), "application/json", status)

        def _local_request(self) -> bool:
            # Browsers visiting a different site cannot act on this single-player session.
            local_host = f"127.0.0.1:{self.server.server_port}"
            if self.headers.get("Host") != local_host or self.headers.get("Origin") not in (
                None,
                f"http://{local_host}",
            ):
                self._json({"error": "仅接受本地试玩请求"}, 403)
                return False
            return True

        def do_GET(self) -> None:
            if not self._local_request():
                return
            if self.path == "/":
                self._send(terminal, "text/html; charset=utf-8")
            elif self.path == "/candlestick-chart.js":
                self._send(chart_asset, "text/javascript; charset=utf-8")
            elif self.path == "/api/state":
                self._json(session.view())
            else:
                self._json({"error": "页面不存在"}, 404)

        def do_POST(self) -> None:
            if not self._local_request():
                return
            if self.path != "/api/action":
                self._json({"error": "页面不存在"}, 404)
                return
            if self.headers.get_content_type() != "application/json":
                self._json({"error": "请求需要使用 JSON"}, 415)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 1 <= length <= 1024:
                    raise ValueError("请求大小无效")
                command = json.loads(self.rfile.read(length))
                if not isinstance(command, dict) or not {"action", "revision"} <= command.keys():
                    raise ValueError("缺少操作或会话版本")
                view = session.act(command["revision"], command["action"], command.get("percent"))
            except (ValueError, UnicodeError) as exc:
                self._json({"error": str(exc), "state": session.view()}, 400)
                return
            self._json(view)

        def log_message(self, format: str, *args: object) -> None:
            return

    return HTTPServer(("127.0.0.1", port), Handler)


def main() -> None:
    parser = argparse.ArgumentParser(description="启动交易系统研究室历史行情试玩")
    parser.add_argument("csv", type=Path, help="本地 OHLCV 分钟 CSV")
    parser.add_argument("--hours", type=Path, required=True, help="冻结的小时 OHLCV CSV")
    parser.add_argument("--days", type=Path, required=True, help="冻结的日 OHLCV CSV")
    parser.add_argument("--warmup", type=int, help="固定开局前已收盘的分钟数，用于复现")
    parser.add_argument("--port", type=int, default=8794)
    args = parser.parse_args()

    try:
        session = ReplaySession(
            load_bars(args.csv),
            warmup=args.warmup,
            round_minutes=ROUND_MINUTES,
            hours=load_bars(args.hours, period_seconds=3600),
            days=load_bars(args.days, period_seconds=86_400),
        )
        server = create_server(session, args.port)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    with server:
        print(f"交易系统研究室 http://127.0.0.1:{server.server_port}", flush=True)
        with suppress(KeyboardInterrupt):
            server.serve_forever()


if __name__ == "__main__":
    main()
