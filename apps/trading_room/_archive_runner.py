"""Launch the private historical replay terminal."""

from __future__ import annotations

import argparse
import json
import os
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib.resources import files
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from apps.trading_room.history import HistoricalReplay, History
from apps.trading_room.replay import ROUND_MINUTES, ReplaySession, load_bars


def _inline_script(document: str, name: str) -> str:
    _, marker, tail = document.partition(f'<script id="{name}">')
    source, closing_tag, _ = tail.partition("</script>")
    if not marker or not closing_tag:
        raise ValueError(f"缺少图表脚本：{name}")
    return source


def create_server(
    session: ReplaySession | None,
    port: int,
    *,
    tailnet_origin: str | None = None,
    tailnet_login: str | None = None,
    history: History | None = None,
) -> HTTPServer:
    if bool(tailnet_origin) != bool(tailnet_login):
        raise ValueError("须同时设置尾网 HTTPS 来源和账号")
    if tailnet_origin:
        proxy_url = urlsplit(tailnet_origin)
        if (
            not proxy_url.hostname
            or proxy_url.username is not None
            or tailnet_origin != f"https://{proxy_url.netloc}"
        ):
            raise ValueError("尾网来源须为完整 HTTPS 来源，例如 https://game.example.ts.net")
    replay_id = 0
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

        def _authorized_request(self) -> bool:
            expected_host = f"127.0.0.1:{self.server.server_port}"
            expected_origin = f"http://{expected_host}"
            if tailnet_origin:
                # Serve removes caller-supplied identity headers. The backend binds loopback.
                expected_host = proxy_url.netloc
                expected_origin = tailnet_origin
                if self.headers.get_all("Tailscale-User-Login") != [tailnet_login]:
                    self._json({"error": "此试玩仅向指定尾网账号开放"}, 403)
                    return False
            if self.headers.get("Host") != expected_host or self.headers.get("Origin") not in (
                None,
                expected_origin,
            ):
                self._json({"error": "不接受该访问来源"}, 403)
                return False
            return True

        def do_GET(self) -> None:
            if not self._authorized_request():
                return
            target = urlsplit(self.path)
            if target.path == "/":
                self._send(terminal, "text/html; charset=utf-8")
            elif target.path == "/candlestick-chart.js":
                self._send(chart_asset, "text/javascript; charset=utf-8")
            elif target.path == "/api/history" and history:
                query = parse_qs(target.query)
                try:
                    period = query.get("period", ["1d"])[0]
                    before = int(query["before"][0]) if "before" in query else None
                    if before is not None and not 0 <= before <= history.end:
                        raise ValueError("行情时间范围无效")
                    self._json(history.page(period, before))
                except (ValueError, OverflowError) as exc:
                    self._json({"error": str(exc)}, 400)
            elif target.path == "/api/state" and session:
                self._json(self._state())
            else:
                self._json({"error": "页面不存在"}, 404)

        def _state(self) -> dict:
            view = session.view()
            if history:
                view["replay_id"] = replay_id
            return view

        def do_POST(self) -> None:
            nonlocal session, replay_id
            if not self._authorized_request():
                return
            if self.path != "/api/action" and (self.path != "/api/replay" or history is None):
                self._json({"error": "页面不存在"}, 404)
                return
            if self.headers.get_content_type() != "application/json":
                self._json({"error": "请求需要使用 JSON"}, 415)
                return
            command = {}
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 1 <= length <= 1024:
                    raise ValueError("请求大小无效")
                payload = json.loads(self.rfile.read(length))
                if not isinstance(payload, dict):
                    raise ValueError("请求必须为 JSON 对象")
                command = payload
                if self.path == "/api/replay":
                    period = command.get("period")
                    if not isinstance(period, str):
                        raise ValueError("请选择 K 线周期")
                    session = history.replay(period, command.get("start"))
                    replay_id += 1
                    self._json(self._state())
                    return
                if session is None or not {"action", "revision"} <= command.keys():
                    raise ValueError("缺少操作或会话版本")
                action, revision = command["action"], command["revision"]
                if isinstance(session, HistoricalReplay):
                    if command.get("replay_id") != replay_id:
                        raise ValueError("本局已切换，请重新选择 K 线")
                    if action == "step":
                        period = command.get("period")
                        if not isinstance(period, str):
                            raise ValueError("请选择 K 线周期")
                        view = session.advance(revision, period)
                    elif action == "finish":
                        view = session.finish(revision)
                    else:
                        view = session.act(revision, action, command.get("percent"))
                    view["replay_id"] = replay_id
                else:
                    view = session.act(revision, action, command.get("percent"))
            except (ValueError, UnicodeError, OverflowError) as exc:
                error = {"error": str(exc)}
                if (
                    session
                    and self.path == "/api/action"
                    and (not history or command.get("replay_id") == replay_id)
                ):
                    error["state"] = self._state()
                self._json(error, 400)
                return
            self._json(view)

        def log_message(self, format: str, *args: object) -> None:
            return

    return HTTPServer(("127.0.0.1", port), Handler)


def main() -> None:
    parser = argparse.ArgumentParser(description="启动 MarketGameSim 历史行情回放")
    parser.add_argument("csv", type=Path, nargs="?", help="本地 OHLCV 分钟 CSV")
    parser.add_argument("--hours", type=Path, help="冻结的小时 OHLCV CSV")
    parser.add_argument("--days", type=Path, help="冻结的日 OHLCV CSV")
    parser.add_argument("--history", type=Path, help="只读历史行情索引")
    parser.add_argument("--warmup", type=int, help="固定开局前已收盘的分钟数，用于复现")
    parser.add_argument("--port", type=int, default=8794)
    args = parser.parse_args()

    try:
        history = History(args.history) if args.history else None
        session = None
        if history is None:
            if not all((args.csv, args.hours, args.days)):
                parser.error("请提供行情索引，或同时提供分钟、小时和日线 CSV")
            session = ReplaySession(
                load_bars(args.csv),
                warmup=args.warmup,
                round_minutes=ROUND_MINUTES,
                hours=load_bars(args.hours, period_seconds=3600),
                days=load_bars(args.days, period_seconds=86_400),
            )
        server = create_server(
            session,
            args.port,
            tailnet_origin=os.environ.get("MGS_TAILNET_ORIGIN"),
            tailnet_login=os.environ.get("MGS_TAILNET_LOGIN"),
            history=history,
        )
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    with server:
        print(f"MarketGameSim http://127.0.0.1:{server.server_port}", flush=True)
        with suppress(KeyboardInterrupt):
            server.serve_forever()


if __name__ == "__main__":
    main()
