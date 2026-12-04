"""Local browser UI backed by the real TCP chat server (standard library only)."""
import argparse
import base64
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
from urllib.parse import parse_qs, quote, unquote

sys.path.insert(0, str(Path(__file__).parent / "src"))
from attachments import ATTACHMENT_CHUNK_BYTES, MAX_ATTACHMENT_BYTES
from model_profile import load_model_profile
from server import ChatServer

ROOT = Path(__file__).parent / "web"
SESSION_IDLE_SECONDS = 60


class Session:
    def __init__(self, port, kind, name, password):
        self.sock = socket.create_connection(("127.0.0.1", port), 5)
        self.sock.settimeout(5)
        self.stream = self.sock.makefile("rb")
        self.lock = threading.Lock()
        self.reply_guard = threading.Lock()
        self.pending = {}
        self.closed = False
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

    def exchange(self, payload, expected):
        request_id = "bridge-file-" + secrets.token_hex(12)
        inbox = queue.Queue(maxsize=1)
        with self.reply_guard:
            if self.closed:
                raise ConnectionError("聊天连接已关闭")
            self.pending[request_id] = inbox
        try:
            self.send({**payload, "request_id": request_id})
            try:
                result = inbox.get(timeout=8)
            except queue.Empty:
                raise TimeoutError("等待 TCP 附件确认超时") from None
        finally:
            with self.reply_guard:
                self.pending.pop(request_id, None)
        if result["type"] == "error":
            raise ValueError(result["error"])
        if result["type"] != expected:
            raise ConnectionError("聊天连接已关闭或附件响应无效")
        return result

    def abort_upload(self, upload_id):
        try:
            self.send({"type": "file_abort", "upload_id": upload_id,
                       "request_id": "bridge-file-" + secrets.token_hex(12)})
        except OSError:
            pass

    def read(self):
        try:
            for line in self.stream:
                event = json.loads(line)
                request_id = event.get("request_id")
                if isinstance(request_id, str) and request_id.startswith("bridge-file-"):
                    with self.reply_guard:
                        inbox = self.pending.pop(request_id, None)
                        if inbox:
                            inbox.put_nowait(event)
                else:
                    self.events.put(event)
        except (OSError, ValueError):
            pass
        finally:
            self.stream.close()
            with self.reply_guard:
                self.closed = True
                for inbox in self.pending.values():
                    inbox.put_nowait({"type": "closed"})
                self.pending.clear()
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

    def upload_attachment(self):
        upload_id = secrets.token_hex(12)
        try:
            session = self.session()
        except ValueError as exc:
            self.reply(401, {"error": str(exc)})
            return
        preparing = False
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 1 <= size <= MAX_ATTACHMENT_BYTES:
                raise ValueError("请选择一个不超过 8 MB 的非空文件")
            name = unquote(self.headers.get("X-File-Name", ""), errors="strict")
            self.connection.settimeout(15)
            preparing = True
            session.exchange({"type": "file_begin", "upload_id": upload_id, "size": size, "name": name,
                              "room": self.headers.get("X-Room"), "peer": self.headers.get("X-Peer")}, "file_ready")
            offset = 0
            while offset < size:
                chunk = self.rfile.read(min(ATTACHMENT_CHUNK_BYTES, size - offset))
                if not chunk:
                    raise ValueError("附件上传中断")
                answer = session.exchange({"type": "file_chunk", "upload_id": upload_id, "offset": offset,
                                           "content": base64.b64encode(chunk).decode("ascii")}, "file_chunk_ack")
                offset += len(chunk)
                if answer["received"] != offset:
                    raise ValueError("服务端收到的附件长度不符")
            answer = session.exchange({"type": "file_finish", "upload_id": upload_id}, "sent")
            preparing = False
            self.reply(200, {"ok": True, "id": answer["id"]})
        except (OSError, ValueError) as exc:
            self.reply(400, {"error": str(exc)})
        finally:
            if preparing:
                session.abort_upload(upload_id)

    def download_attachment(self):
        try:
            session = self.session()
        except ValueError as exc:
            self.reply(401, {"error": str(exc)})
            return
        try:
            query = parse_qs(self.path.partition("?")[2], max_num_fields=6)
            request = {"message_id": int(query.get("id", ["0"])[0]), "room": query.get("room", [""])[0],
                       "peer": query.get("peer", [None])[0]}
            attachment = session.exchange({"type": "attachment_info", **request}, "attachment_info")
        except (OSError, ValueError):
            self.reply(404, {"error": "附件不存在或当前账号无权查看"})
            return

        self.send_response(200)
        self.send_header("Content-Type", attachment["content_type"])
        self.send_header("Content-Length", str(attachment["size"]))
        self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(attachment["name"], safe=""))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        try:
            self.end_headers()
            offset = 0
            while offset < attachment["size"]:
                part = session.exchange({"type": "attachment_chunk", "offset": offset, **request}, "attachment_chunk")
                data = base64.b64decode(part["content"], validate=True)
                if part["offset"] != offset or len(data) != min(ATTACHMENT_CHUNK_BYTES, attachment["size"] - offset):
                    raise ValueError("附件分块长度无效")
                self.wfile.write(data)
                offset += len(data)
        except (OSError, ValueError):
            self.close_connection = True

    def do_GET(self):
        if self.path.partition("?")[0] == "/api/attachment":
            self.download_attachment()
            return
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
        assets = {"/": "index.html", "/login": "index.html", "/register": "index.html", "/settings": "index.html",
                  "/themes.css": "themes.css", "/themes.js": "themes.js", "/theme-art.webp": "theme-art.webp",
                  "/style.css": "style.css", "/app.js": "app.js", "/markdown.js": "markdown.js",
                  "/principle.js": "principle.js", "/account.js": "account.js",
                  "/attachments.js": "attachments.js", "/mentions.js": "mentions.js"}
        for theme in ("gallery", "blueprint", "downhill", "woodcut", "radio"):
            filename = f"login-{theme}.webp"
            assets["/" + filename] = filename
        path = assets.get(self.path)
        if path is None:
            self.send_error(404)
            return
        content = (ROOT / path).read_bytes()
        mime = {".html": "text/html", ".css": "text/css",
                ".js": "application/javascript", ".webp": "image/webp"}[Path(path).suffix]
        self.send_response(200)
        self.send_header("Content-Type", mime if mime == "image/webp" else mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(content)

    def do_POST(self):
        if self.path == "/api/attachment":
            self.upload_attachment()
            return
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
                    "mention_users", "account_settings", "set_account_email", "request_email_code",
                    "verify_email", "set_mention_alerts",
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
    load_model_profile()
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
