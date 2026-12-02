#!/usr/bin/env python3
"""Servidor local ligero para la simulación educativa ClickFix de PepeCoffee."""

import json
import os
import queue
import sys
import threading
import time
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

_state_lock = threading.Lock()
_triggered_sessions: dict[str, float] = {}
_subscribers: dict[str, list[queue.Queue]] = {}


def record_trigger(sid: str) -> dict:
    """Registra una sesión disparada y notifica a las conexiones SSE suscritas."""
    now = time.time()
    payload = {"sid": sid, "triggered": True, "triggeredAt": now}

    with _state_lock:
        _triggered_sessions[sid] = now
        queues = list(_subscribers.get(sid, []))

    for q in queues:
        try:
            q.put_nowait(payload)
        except queue.Full:
            pass

    return payload


def get_session_status(sid: str) -> dict:
    """Devuelve el estado actual de una sesión."""
    with _state_lock:
        triggered_at = _triggered_sessions.get(sid)
    return {
        "sid": sid,
        "triggered": triggered_at is not None,
        "triggeredAt": triggered_at,
    }


def subscribe_session(sid: str) -> tuple[queue.Queue, float | None]:
    """Suscribe una cola SSE para `sid` o devuelve su timestamp si ya se disparó."""
    q: queue.Queue = queue.Queue(maxsize=4)
    with _state_lock:
        triggered_at = _triggered_sessions.get(sid)
        if triggered_at is None:
            _subscribers.setdefault(sid, []).append(q)
    return q, triggered_at


def unsubscribe_session(sid: str, q: queue.Queue) -> None:
    """Elimina una cola SSE al cerrarse la conexión del cliente."""
    with _state_lock:
        queues = _subscribers.get(sid)
        if not queues:
            return
        try:
            queues.remove(q)
        except ValueError:
            pass
        if not queues:
            _subscribers.pop(sid, None)


class TrainingRequestHandler(SimpleHTTPRequestHandler):
    """Manejador HTTP para archivos estáticos y endpoints de capacitación."""

    protocol_version = "HTTP/1.1"

    def send_header(self, keyword: str, value: str) -> None:
        if keyword.lower() == "cache-control":
            self._has_cache_control = True
        super().send_header(keyword, value)

    def end_headers(self) -> None:
        if not getattr(self, "_has_cache_control", False):
            self.send_header("Cache-Control", "no-cache")
        self._has_cache_control = False
        self.send_header("X-Content-Type-Options", "nosniff")
        super().end_headers()

    def _send_json(self, status: int, data: dict) -> None:
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_text(self, status: int, text: str, cors: bool = False) -> None:
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if cors:
            self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _extract_sid(self, query_string: str) -> str:
        params = parse_qs(query_string)
        sid = (params.get("sid") or [""])[0].strip()
        return sid[:128]

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/api/health":
            self._send_json(200, {"ok": True, "mode": "server"})
            return

        if path == "/api/trigger":
            sid = self._extract_sid(parsed.query)
            if not sid:
                self._send_text(400, "Parametro 'sid' requerido.\n", cors=True)
                return
            record_trigger(sid)
            self._send_text(
                200,
                "[CAPACITACION PEPECOFFEE] Simulacion detectada. Regresa al navegador para ver los resultados.\n",
                cors=True,
            )
            return

        if path == "/api/status":
            sid = self._extract_sid(parsed.query)
            if not sid:
                self._send_json(400, {"error": "sid requerido"})
                return
            self._send_json(200, get_session_status(sid))
            return

        if path == "/api/events":
            sid = self._extract_sid(parsed.query)
            if not sid:
                self._send_text(400, "Parametro 'sid' requerido.\n")
                return
            self._handle_sse(sid)
            return

        super().do_GET()

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/api/trigger":
            sid = self._extract_sid(parsed.query)
            if not sid:
                self._send_text(400, "Parametro 'sid' requerido.\n", cors=True)
                return
            record_trigger(sid)
            self._send_text(
                200,
                "[CAPACITACION PEPECOFFEE] Simulacion detectada. Regresa al navegador para ver los resultados.\n",
                cors=True,
            )
            return
        self.send_error(405, "Method Not Allowed")

    def _handle_sse(self, sid: str) -> None:
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        q, triggered_at = subscribe_session(sid)
        try:
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()

            if triggered_at is not None:
                payload = {"sid": sid, "triggered": True, "triggeredAt": triggered_at}
                event_bytes = (
                    f"event: training-failed\ndata: {json.dumps(payload)}\n\n"
                ).encode("utf-8")
                self.wfile.write(event_bytes)
                self.wfile.flush()
                return

            while True:
                try:
                    payload = q.get(timeout=15)
                    event_bytes = (
                        f"event: training-failed\ndata: {json.dumps(payload)}\n\n"
                    ).encode("utf-8")
                    self.wfile.write(event_bytes)
                    self.wfile.flush()
                    return
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            unsubscribe_session(sid, q)

    def log_message(self, format: str, *args) -> None:
        sys.stderr.write(f"[PepeCoffee] {self.address_string()} - {format % args}\n")


def main() -> None:
    host = os.environ.get("HOST", "127.0.0.1")
    port_raw = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("PORT", "8000")
    port = int(port_raw)

    handler = partial(TrainingRequestHandler, directory=BASE_DIR)
    ThreadingHTTPServer.allow_reuse_address = True
    server = ThreadingHTTPServer((host, port), handler)
    print(f"PepeCoffee Capacitación disponible en http://{host}:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nServidor detenido.", flush=True)
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
