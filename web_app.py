"""Local browser UI backed by the real TCP chat server (standard library only)."""
import argparse
import json
import queue
import secrets
import socket
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "src"))
from server import ChatServer

ROOT = Path(__file__).parent / "web"
SESSION_IDLE_SECONDS = 60


class Session:
    def __init__(self, port, kind, name, password):
        self.sock = socket.create_connection(("127.0.0.1", port), 5)
        self.sock.settimeout(5)
        self.stream = self.sock.makefile("rb")
        self.lock = threading.Lock()
        self.events = queue.Queue()
        self.name = name
        self.last_seen = time.monotonic()
        self.send({"type": kind, "name": name, "password": password})
        answer = json.loads(self.stream.readline())
        if answer.get("type") != "auth_ok":
            self.close()
            raise ValueError(answer.get("error", "登录失败"))
        self.sock.settimeout(None)
        threading.Thread(target=self.read, daemon=True).start()

    def send(self, obj):
        with self.lock:
            self.sock.sendall((json.dumps(obj, ensure_ascii=False) + "\n").encode())

    def read(self):
        try:
            for line in self.stream:
                self.events.put(json.loads(line))
        except (OSError, ValueError):
            pass
        finally:
            self.stream.close()
        self.events.put({"type": "closed"})

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()


class App(ThreadingHTTPServer):
    def __init__(self, addr, chat, idle_seconds=SESSION_IDLE_SECONDS):
        super().__init__(addr, Handler)
        self.chat = chat
        self.sessions = {}
        self.guard = threading.Lock()
        self.idle_seconds = idle_seconds
        self.cleanup_stop = threading.Event()
        self.cleanup_thread = threading.Thread(target=self.expire_sessions, daemon=True)
        self.cleanup_thread.start()

    def expire_sessions(self):
        while not self.cleanup_stop.wait(min(1, self.idle_seconds)):
            self.expire_once()

    def expire_once(self):
        now = time.monotonic()
        with self.guard:
            expired = [key for key, value in self.sessions.items()
                       if now - value.last_seen >= self.idle_seconds]
            sessions = [self.sessions.pop(key) for key in expired]
        for session in sessions:
            session.close()

    def server_close(self):
        self.cleanup_stop.set()
        self.cleanup_thread.join(timeout=1)
        super().server_close()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def reply(self, status, payload):
        raw = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass  # Browser tab closed while a long-poll response was in flight.

    def session(self):
        token = self.headers.get("X-Session", "")
        with self.server.guard:
            value = self.server.sessions.get(token)
            if value:
                now = time.monotonic()
                if now - value.last_seen < self.server.idle_seconds:
                    value.last_seen = now
                    return value
                del self.server.sessions[token]
        if value:
            value.close()
        raise ValueError("会话已失效，请重新登录")

    def do_GET(self):
        if self.path == "/api/events":
            try:
                session = self.session()
                events = []
                try:
                    events.append(session.events.get(timeout=2))
                except queue.Empty:
                    pass
                while len(events) < 100:
                    try:
                        events.append(session.events.get_nowait())
                    except queue.Empty:
                        break
                self.reply(200, {"events": events})
            except ValueError as exc:
                self.reply(401, {"error": str(exc)})
            return
        assets = {"/": "index.html", "/login": "index.html", "/register": "index.html",
                  "/style.css": "style.css", "/app.js": "app.js", "/markdown.js": "markdown.js",
                  "/principle.js": "principle.js"}
        path = assets.get(self.path)
        if path is None:
            self.send_error(404)
            return
        content = (ROOT / path).read_bytes()
        mime = {".html": "text/html", ".css": "text/css",
                ".js": "application/javascript"}[Path(path).suffix]
        self.send_response(200)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(content)

    def do_POST(self):
        if self.path not in ("/api/auth", "/api/send", "/api/logout"):
            self.send_error(404)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 8192:
                raise ValueError("请求大小无效")
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError("请求格式无效")
            if self.path == "/api/auth":
                kind = data.get("type")
                if kind not in ("login", "register"):
                    raise ValueError("认证方式无效")
                session = Session(self.server.chat.port, kind, data.get("name", ""), data.get("password", ""))
                token = secrets.token_urlsafe(32)
                with self.server.guard:
                    self.server.sessions[token] = session
                self.reply(200, {"token": token, "name": session.name})
            elif self.path == "/api/logout":
                token = self.headers.get("X-Session", "")
                session = self.session()
                with self.server.guard:
                    self.server.sessions.pop(token, None)
                session.close()
                self.reply(200, {"ok": True})
            else:
                session = self.session()
                if data.get("type") not in (
                    "room", "dm", "history", "list", "agent", "search", "clear_history",
                    "conversations", "resume", "mark_read", "message_detail", "summary_plan", "set_summary_plan",
                ):
                    raise ValueError("消息类型无效")
                session.send(data)
                self.reply(200, {"ok": True})
        except (ValueError, OSError, json.JSONDecodeError, TypeError) as exc:
            self.reply(400, {"error": str(exc)})


def main():
    parser = argparse.ArgumentParser(description="Browser chat backed by TCP Socket")
    parser.add_argument("--port", type=int, default=8766, help="local web port")
    parser.add_argument("--db", default=str(Path(__file__).parent / "chat.db"), help="SQLite path; :memory: for an isolated preview")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    chat = ChatServer(port=0, database=args.db)
    worker = threading.Thread(target=chat.start, daemon=True)
    worker.start()
    if not chat.ready.wait(5):
        raise RuntimeError("TCP 服务端启动失败")
    web = App(("127.0.0.1", args.port), chat)
    url = f"http://127.0.0.1:{web.server_port}/"
    print("Browser chat: " + url, flush=True)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        web.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        with web.guard:
            for session in web.sessions.values():
                session.close()
        web.server_close()
        chat.stop()
        worker.join(timeout=2)
        chat.db.close()


if __name__ == "__main__":
    main()
