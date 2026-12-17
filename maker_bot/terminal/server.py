"""The trading terminal's HTTP server: one page, one event stream, one control endpoint.

    GET  /                 the terminal page
    GET  /api/state        everything, once (also what a script would poll)
    GET  /api/stream       server-sent events: a frame twice a second
    GET  /api/history      performance report from the decision logs on disk
    POST /api/control      operator actions; needs the session token

Standard library only. It binds to 127.0.0.1 unless told otherwise. Reads are
open to whoever can reach the port; every action needs the token that is
handed out inside the page, the request must name this server in its Host
header (so another site cannot reach it through DNS rebinding), and a browser
request from another origin is refused.

The server never touches the engine. Controls go through `Bot`, which queues
them to the loop thread.
"""

from __future__ import annotations

import json
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from maker_bot.bot import ConfigRejected, config_view
from maker_bot.terminal.state import TerminalState

STATIC = Path(__file__).parent / "static"
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
         ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml"}
FRAME_SECONDS = 0.5
MAX_BODY = 64 * 1024
HISTORY_CACHE_SECONDS = 30
LOOPBACK = {"127.0.0.1", "localhost", "::1"}


class ControlError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


class TerminalServer:
    def __init__(self, bot: Any, state: TerminalState, *, host: str = "127.0.0.1", port: int = 8765,
                 token: str | None = None, polymarket: Any = None) -> None:
        self.bot = bot
        self.state = state
        # PolymarketAccount (portfolio, cash, P/L as polymarket.com shows them); LIVE only.
        self.polymarket = polymarket
        self.token = token or secrets.token_urlsafe(24)
        self.stopping = threading.Event()
        self._history: tuple[float, float, dict] | None = None
        self._history_lock = threading.Lock()
        server = self

        class Handler(_Handler):
            terminal = server

        self.httpd = ThreadingHTTPServer((host, port), Handler)
        self.httpd.daemon_threads = True
        self.host, self.port = self.httpd.server_address[:2]
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        return f"http://{'127.0.0.1' if self.host in {'0.0.0.0', ''} else self.host}:{self.port}/"

    def start(self) -> None:
        self._thread = threading.Thread(target=self.httpd.serve_forever, name="terminal-http", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self.stopping.set()
        self.httpd.shutdown()
        self.httpd.server_close()

    # --- views ---------------------------------------------------------------------

    def meta(self) -> dict:
        bot = self.bot
        out: dict = {}
        for name, read in (("status", bot.status_snapshot), ("account", bot.account_snapshot),
                           ("config", lambda: config_view(bot.config))):
            try:
                out[name] = read()
            except Exception as exc:  # a view must never take the stream down
                out[name] = {"error": f"{type(exc).__name__}: {exc}"[:200]}
        out["controls"] = bool(getattr(bot, "controllable", True))
        if self.polymarket is not None:
            try:
                out["polymarket"] = self.polymarket.snapshot()
            except Exception as exc:
                out["polymarket"] = {"error": f"{type(exc).__name__}: {exc}"[:200]}
        return out

    def full(self, cursors: dict | None = None) -> tuple[dict, dict]:
        frame, new = self.state.frame(cursors)
        frame.update(self.meta())
        return frame, new

    def history(self, hours: float) -> dict:
        from maker_bot.history import read_cycles, report

        with self._history_lock:
            cached = self._history
            if cached is not None and cached[1] == hours and time.time() - cached[0] < HISTORY_CACHE_SECONDS:
                return cached[2]
            since = int(time.time() - hours * 3600) if hours > 0 else None
            config = self.bot.config
            rep = report(read_cycles(config.decision_log_path, since=since), config.strategy.maker_rebate_bps)
            rep["hours"] = hours
            rep["source"] = config.decision_log_path
            self._history = (time.time(), hours, rep)
            return rep

    # --- controls --------------------------------------------------------------------

    def control(self, body: dict) -> dict:
        bot = self.bot
        action = str(body.get("action") or "")
        if not getattr(bot, "controllable", True) and action not in {"emergency_stop", "emergency_clear"}:
            raise ControlError("this terminal is following a bot in another process, so it is read-only; "
                               "the emergency stop still works", 409)
        try:
            if action == "pause":
                bot.pause()
            elif action == "resume":
                bot.resume()
            elif action == "cancel_all":
                bot.cancel_all()
            elif action == "emergency_stop":
                bot.emergency_stop(True)
            elif action == "emergency_clear":
                bot.emergency_stop(False)
            elif action == "config":
                changes = body.get("changes")
                if not isinstance(changes, dict):
                    raise ControlError("changes must be an object of {section: {key: value}}")
                return {"ok": True, "applied": bot.update_config(changes)}
            elif action == "arm_live":
                bot.arm_live(str(body.get("phrase") or ""))
            elif action == "disarm_live":
                bot.disarm_live()
            elif action == "clear_history":
                if str(body.get("phrase") or "").strip() != "CLEAR":
                    raise ControlError("type CLEAR exactly to clear the trading history", 422)
                bot.clear_history()
                with self._history_lock:
                    self._history = None
            else:
                raise ControlError(f"unknown action {action!r}")
        except ControlError:
            raise
        except ConfigRejected as exc:
            raise ControlError(str(exc), 422) from None
        except Exception as exc:
            raise ControlError(f"{type(exc).__name__}: {exc}"[:300], 409) from None
        return {"ok": True}


class _Handler(BaseHTTPRequestHandler):
    terminal: TerminalServer
    protocol_version = "HTTP/1.1"
    server_version = "maker-bot-terminal"

    def log_message(self, *args) -> None:  # the bot's own log is the log
        pass

    # --- guards --------------------------------------------------------------------

    def _host_ok(self) -> bool:
        """The request must be addressed to this server by a name we expect."""
        bound = self.terminal.host
        if bound not in LOOPBACK:
            return True  # deliberately exposed with --host; the token still guards actions
        host = (self.headers.get("Host") or "").strip().lower()
        name = host.rsplit(":", 1)[0] if not host.endswith("]") else host
        return name.strip("[]") in LOOPBACK

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        return urlparse(origin).netloc.lower() == (self.headers.get("Host") or "").strip().lower()

    # --- responses -----------------------------------------------------------------

    def _send(self, status: int, body: bytes, content_type: str, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, payload: Any, status: int = 200) -> None:
        self._send(status, json.dumps(payload, default=str).encode("utf-8"), "application/json")

    # --- routes ----------------------------------------------------------------------

    def do_GET(self) -> None:
        if not self._host_ok():
            self._json({"error": "unexpected Host header"}, 403)
            return
        url = urlparse(self.path)
        try:
            if url.path in {"/", "/index.html"}:
                page = (STATIC / "index.html").read_text(encoding="utf-8").replace("__TOKEN__", self.terminal.token)
                self._send(200, page.encode("utf-8"), TYPES[".html"], {
                    "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                               "img-src 'self' data:; frame-ancestors 'none'"})
            elif url.path.startswith("/static/"):
                name = url.path[len("/static/"):]
                file = STATIC / name
                if "/" in name or "\\" in name or ".." in name or file.suffix not in TYPES or not file.is_file():
                    self._json({"error": "not found"}, 404)
                else:
                    self._send(200, file.read_bytes(), TYPES[file.suffix])
            elif url.path == "/api/state":
                self._json(self.terminal.full()[0])
            elif url.path == "/api/history":
                query = parse_qs(url.query)
                try:
                    hours = max(0.0, min(float(query.get("hours", ["0"])[0]), 24.0 * 365))
                except ValueError:
                    hours = 0.0
                self._json(self.terminal.history(hours))
            elif url.path == "/api/stream":
                self._stream()
            else:
                self._json({"error": "not found"}, 404)
        except (BrokenPipeError, ConnectionError, TimeoutError):
            pass
        except Exception as exc:
            try:
                self._json({"error": f"{type(exc).__name__}: {exc}"[:300]}, 500)
            except Exception:
                pass

    def do_POST(self) -> None:
        if urlparse(self.path).path != "/api/control":
            self._json({"error": "not found"}, 404)
            return
        if not self._host_ok() or not self._origin_ok():
            self._json({"error": "cross-site request refused"}, 403)
            return
        if not secrets.compare_digest(self.headers.get("X-Terminal-Token") or "", self.terminal.token):
            self._json({"error": "missing or wrong session token; reload the terminal page"}, 401)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY:
            self._json({"error": "bad request body"}, 400)
            return
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise ValueError("body must be a JSON object")
        except ValueError as exc:
            self._json({"error": f"bad JSON: {exc}"}, 400)
            return
        try:
            self._json(self.terminal.control(body))
        except ControlError as exc:
            self._json({"error": str(exc)}, exc.status)

    def _stream(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True
        cursors: dict = {}
        last_config = None
        while not self.terminal.stopping.is_set():
            frame, cursors = self.terminal.full(cursors)
            # The config view is the one large part that rarely changes.
            config = json.dumps(frame.get("config"), sort_keys=True, default=str)
            if config == last_config:
                frame.pop("config", None)
            last_config = config
            data = json.dumps(frame, default=str, separators=(",", ":"))
            self.wfile.write(f"data: {data}\n\n".encode("utf-8"))
            self.wfile.flush()
            time.sleep(FRAME_SECONDS)
