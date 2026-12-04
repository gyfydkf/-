"""TCP JSON-lines chat server. Python standard library only."""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import signal
import socket
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

if __package__:
    from .model_profile import load_model_profile
    from .attachments import ATTACHMENT_CHUNK_BYTES, UPLOAD_TYPES, FileUpload
    from .email_notifications import EmailNotifications
else:
    from model_profile import load_model_profile
    from attachments import ATTACHMENT_CHUNK_BYTES, UPLOAD_TYPES, FileUpload
    from email_notifications import EmailNotifications

MAX_LINE = 65536
MAX_TEXT = 2000
MAX_MESSAGE_ID = (1 << 63) - 1
NAME = re.compile(r"^[A-Za-z0-9_]{3,24}$")
TASK = re.compile(r"(?:待办|TODO|需要|记得|请|截止|负责|完成|提交|明天)", re.I)
FENCED_CODE = re.compile(r"(?ms)^[ \t]*(\x60{3,}|~{3,})[^\n]*\n.*?(?:^[ \t]*\1[ \t]*(?:\n|$)|\Z)")


SUMMARY_INTERVALS = (30, 300, 1800, 3600)


def agent_records(rows):
    records = []
    for row in rows:
        legacy_reply = row["room"] == "lobby" and row["sender"] == "Agent"
        if row["is_agent"] or legacy_reply or re.search(r"@Agent\b", row["text"], re.I):
            continue
        text = FENCED_CODE.sub("", row["text"]).strip()
        if text:
            records.append((row["id"], row["sender"], text))
    return records


def model_config():
    names = ("CHAT_MODEL_URL", "CHAT_MODEL_NAME", "CHAT_MODEL_API_KEY")
    values = [os.getenv(name, "").strip() for name in names]
    missing = [name for name, value in zip(names, values) if not value]
    if missing:
        return None, "missing " + ", ".join(missing)
    url, model, api_key = values
    try:
        endpoint = urlsplit(url)
        if endpoint.scheme not in ("https", "http") or not endpoint.hostname:
            raise ValueError
    except ValueError:
        return None, "invalid CHAT_MODEL_URL (expected http:// or https://)"
    return (url, model, api_key, endpoint.hostname), None


def stream_final_answer(response):
    """Accumulate final-answer deltas only; an incomplete stream triggers fallback."""
    parts = []
    for line in response:
        if not line.startswith(b"data:"):
            continue
        payload = line[5:].strip()
        if payload == b"[DONE]":
            return "".join(parts)
        if not payload:
            continue
        chunk = json.loads(payload)
        if chunk.get("error"):
            raise ValueError("model stream failed")
        for choice in chunk.get("choices") or []:
            text = (choice.get("delta") or {}).get("content")
            if isinstance(text, str):
                parts.append(text)
    raise ValueError("incomplete model stream")


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def digest(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 220000).hex()


class ChatServer:
    def __init__(self, host="127.0.0.1", port=8765, database="chat.db"):
        self.host, self.port = host, port
        self.db = sqlite3.connect(database, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.online = {}  # username -> (connection, send lock)
        self.listener = None
        self.ready = threading.Event()
        self.stopped = threading.Event()
        self.summary_worker = None
        with self.lock, self.db:
            self.db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS users (name TEXT PRIMARY KEY, salt TEXT NOT NULL, hash TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY, time TEXT NOT NULL, sender TEXT NOT NULL,
                    room TEXT NOT NULL, target TEXT, text TEXT NOT NULL,
                    is_agent INTEGER NOT NULL DEFAULT 0, summary_sources TEXT, attachment TEXT);
                CREATE TABLE IF NOT EXISTS attachments (message_id INTEGER PRIMARY KEY, content BLOB NOT NULL);
                CREATE INDEX IF NOT EXISTS msg_room ON messages(room,id);
                CREATE INDEX IF NOT EXISTS msg_dm ON messages(sender,target,id);
                CREATE TABLE IF NOT EXISTS offline (
                    recipient TEXT NOT NULL, message_id INTEGER NOT NULL,
                    PRIMARY KEY(recipient,message_id));
                CREATE TABLE IF NOT EXISTS cleared_history (
                    actor TEXT NOT NULL, room TEXT NOT NULL, peer TEXT NOT NULL, through_id INTEGER NOT NULL,
                    PRIMARY KEY(actor,room,peer));
                CREATE TABLE IF NOT EXISTS read_positions (
                    actor TEXT NOT NULL, room TEXT NOT NULL, peer TEXT NOT NULL, through_id INTEGER NOT NULL,
                    PRIMARY KEY(actor,room,peer));
                CREATE TABLE IF NOT EXISTS summary_plans (
                    room TEXT NOT NULL, member_a TEXT NOT NULL, member_b TEXT NOT NULL, owner TEXT NOT NULL,
                    interval_seconds INTEGER NOT NULL, next_at REAL NOT NULL, through_id INTEGER NOT NULL,
                    lease_until REAL NOT NULL DEFAULT 0, PRIMARY KEY(room,member_a,member_b));
                CREATE INDEX IF NOT EXISTS summary_due ON summary_plans(next_at);
                CREATE TABLE IF NOT EXISTS tool_calls (
                    id INTEGER PRIMARY KEY, time TEXT NOT NULL, actor TEXT NOT NULL,
                    tool TEXT NOT NULL, args TEXT NOT NULL, result TEXT NOT NULL);
            """)
            self.db.execute("BEGIN IMMEDIATE")
            columns = {column["name"] for column in self.db.execute("PRAGMA table_info(messages)")}
            if "is_agent" not in columns:
                self.db.execute("ALTER TABLE messages ADD COLUMN is_agent INTEGER NOT NULL DEFAULT 0")
            if "summary_sources" not in columns:
                self.db.execute("ALTER TABLE messages ADD COLUMN summary_sources TEXT")
            if "attachment" not in columns:
                self.db.execute("ALTER TABLE messages ADD COLUMN attachment TEXT")
        self.mail = EmailNotifications(self.db, self.lock, self.stopped)

    def start(self):
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind((self.host, self.port))
        self.listener.listen(32)
        self.listener.settimeout(0.5)
        self.port = self.listener.getsockname()[1]
        self.summary_worker = threading.Thread(target=self.summary_loop, daemon=True)
        self.summary_worker.start()
        self.mail.start()
        self.ready.set()
        print(f"SERVER listening {self.host}:{self.port}", flush=True)
        config, problem = model_config()
        if config:
            _, model, _, host = config
            print(f"MODEL configured: {host} / {model}", flush=True)
        else:
            print(f"MODEL using extractive mode: {problem}", flush=True)
        while not self.stopped.is_set():
            try:
                conn, addr = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self.handle, args=(conn, addr), daemon=True).start()

    def stop(self):
        self.stopped.set()
        if self.listener:
            self.listener.close()
        with self.lock:
            for conn, _ in list(self.online.values()):
                try:
                    conn.shutdown(socket.SHUT_RDWR)
                    conn.close()
                except OSError:
                    pass
            self.online.clear()
        if self.summary_worker:
            self.summary_worker.join(timeout=1)
        self.mail.join()

    def send(self, conn, guard, payload):
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        with guard:
            conn.sendall(data)

    def to_user(self, name, payload):
        with self.lock:
            entry = self.online.get(name)
        if entry:
            try:
                self.send(*entry, payload)
                return True
            except OSError:
                return False
        return False

    def broadcast(self, payload):
        with self.lock:
            names = list(self.online)
        for name in names:
            self.to_user(name, payload)

    def deliver_dm(self, message, **details):
        sender, target = message["sender"], message["target"]
        payload = {"type": "message", "message": message, **details}
        self.to_user(sender, payload)
        if not self.to_user(target, payload):
            with self.lock, self.db:
                if message["id"] > self.cleared_through(target, "dm", sender):
                    self.db.execute("INSERT OR IGNORE INTO offline VALUES (?,?)", (target, message["id"]))

    def auth(self, kind, name, password):
        if not NAME.fullmatch(name) or len(password) < 8 or len(password) > 128:
            raise ValueError("用户名须为3至24位字母/数字/下划线，密码至少8位")
        with self.lock, self.db:
            row = self.db.execute("SELECT salt,hash FROM users WHERE name=?", (name,)).fetchone()
            if kind == "register":
                if row:
                    raise ValueError("用户名已注册")
                salt = secrets.token_hex(16)
                self.db.execute("INSERT INTO users VALUES (?,?,?)", (name, salt, digest(password,salt)))
            elif not row or not hmac.compare_digest(row["hash"], digest(password,row["salt"])):
                raise ValueError("用户名或密码错误")

    def save_message(self, sender, room, target, text, *, is_agent=False):
        with self.lock, self.db:
            return self.insert_message(sender, room, target, text, is_agent=is_agent)

    def insert_message(self, sender, room, target, text, *, is_agent=False, summary_sources=None, attachment=None):
        cur = self.db.execute("""
            INSERT INTO messages(time,sender,room,target,text,is_agent,summary_sources,attachment) VALUES (?,?,?,?,?,?,?,?)
        """, (now(), sender, room, target, text, is_agent,
              json.dumps(summary_sources) if summary_sources is not None else None,
              json.dumps(attachment, ensure_ascii=False) if attachment is not None else None))
        return dict(self.db.execute("SELECT * FROM messages WHERE id=?", (cur.lastrowid,)).fetchone())

    def history_peer(self, room, peer):
        if room == "lobby":
            return ""
        if room != "dm":
            raise ValueError("未知会话")
        if not isinstance(peer, str) or not NAME.fullmatch(peer):
            raise ValueError("私聊须指定对方用户名")
        return peer

    def cleared_through(self, actor, room, peer):
        peer = self.history_peer(room, peer)
        with self.lock:
            row = self.db.execute(
                "SELECT through_id FROM cleared_history WHERE actor=? AND room=? AND peer=?",
                (actor, room, peer),
            ).fetchone()
        return row["through_id"] if row else 0

    def clear_history(self, actor, room, peer):
        peer = self.history_peer(room, peer)
        with self.lock, self.db:
            through = self.db.execute("SELECT COALESCE(MAX(id),0) FROM messages").fetchone()[0]
            self.db.execute("""
                INSERT INTO cleared_history(actor, room, peer, through_id) VALUES (?,?,?,?)
                ON CONFLICT(actor,room,peer) DO UPDATE SET through_id=excluded.through_id
            """, (actor, room, peer, through))
            if room == "dm":
                self.db.execute("""
                    DELETE FROM offline WHERE recipient=? AND message_id IN
                    (SELECT id FROM messages WHERE room='dm' AND sender=? AND target=? AND id<=?)
                """, (actor, peer, actor, through))
        return {"type": "history_cleared", "room": room, "peer": peer or None, "cleared_through": through}

    def history_query(self, actor, room, peer):
        peer = self.history_peer(room, peer)
        if room == "dm":
            where = "room='dm' AND ((sender=? AND target=?) OR (sender=? AND target=?))"
            args = [actor, peer, peer, actor]
        else:
            where, args = "room='lobby'", []
        where += " AND id>COALESCE((SELECT through_id FROM cleared_history WHERE actor=? AND room=? AND peer=?),0)"
        return where, args + [actor, room, peer]

    def allowed_rows(self, actor, room, peer=None, limit=30, query=None,
                     *, after_id=0, through_id=None, ascending=False):
        """The shared access-control path for history, search and Agent tools."""
        limit = max(1, min(int(limit), 100))
        where, args = self.history_query(actor, room, peer)
        if after_id:
            where += " AND id>?"
            args.append(after_id)
        if through_id is not None:
            where += " AND id<=?"
            args.append(through_id)
        if query:
            where += " AND instr(text,?)>0"
            args.append(str(query)[:80])
        order = "ASC" if ascending else "DESC"
        with self.lock:
            rows = [dict(row) for row in self.db.execute(
                f"SELECT * FROM messages WHERE {where} ORDER BY id {order} LIMIT ?", (*args, limit))]
        return rows if ascending else rows[::-1]

    def read_through(self, actor, room, peer):
        with self.lock:
            row = self.db.execute(
                "SELECT through_id FROM read_positions WHERE actor=? AND room=? AND peer=?",
                (actor, room, peer),
            ).fetchone()
        return row["through_id"] if row else 0

    def conversation_list(self, actor):
        with self.lock:
            rows = self.db.execute("""
                WITH visible AS (
                    SELECT id, room, sender, is_agent,
                           CASE WHEN room='lobby' THEN '' WHEN sender=? THEN target ELSE sender END AS peer
                    FROM messages
                    WHERE room='lobby' OR (room='dm' AND (sender=? OR target=?))
                ), grouped AS (
                SELECT v.room, v.peer, MAX(v.id) AS latest,
                       SUM(CASE WHEN v.id>COALESCE(r.through_id,0) AND (v.sender<>? OR v.is_agent)
                                THEN 1 ELSE 0 END) AS unread
                FROM visible v
                LEFT JOIN cleared_history c ON c.actor=? AND c.room=v.room AND c.peer=v.peer
                LEFT JOIN read_positions r ON r.actor=? AND r.room=v.room AND r.peer=v.peer
                WHERE v.id>COALESCE(c.through_id,0)
                GROUP BY v.room, v.peer
                )
                SELECT g.*, substr(m.text, 1, 60) AS preview, m.time AS preview_time
                FROM grouped g JOIN messages m ON m.id=g.latest
                ORDER BY g.latest DESC
            """, (actor, actor, actor, actor, actor, actor)).fetchall()
        return {"type": "conversations", "conversations": [dict(row) for row in rows]}

    def mark_read(self, actor, room, peer, through_id):
        peer = self.history_peer(room, peer)
        if type(through_id) is not int or through_id < 0:
            raise ValueError("无效的已读位置")
        with self.lock, self.db:
            latest = self.allowed_rows(actor, room, peer, limit=1)
            if latest:
                self.db.execute("""
                    INSERT INTO read_positions(actor, room, peer, through_id) VALUES (?,?,?,?)
                    ON CONFLICT(actor,room,peer) DO UPDATE
                    SET through_id=MAX(read_positions.through_id, excluded.through_id)
                """, (actor, room, peer, min(through_id, latest[0]["id"])))
            recorded = self.read_through(actor, room, peer)
        return {"type": "read_marked", "room": room, "peer": peer or None, "through_id": recorded}

    def resume_history(self, actor, room, peer, data):
        peer = self.history_peer(room, peer)
        after_id = data.get("after_id")
        snapshot = data.get("snapshot")
        initial = after_id is None and snapshot is None
        if not initial and (type(after_id) is not int or not 0 <= after_id <= MAX_MESSAGE_ID
                            or snapshot is not None
                            and (type(snapshot) is not int or not after_id <= snapshot <= MAX_MESSAGE_ID)):
            raise ValueError("无效的续接位置")
        with self.lock:
            cleared = self.cleared_through(actor, room, peer)
            through = max(self.read_through(actor, room, peer), cleared)
            context = []
            if initial:
                after_id = through
                context = self.allowed_rows(actor, room, peer, limit=100, through_id=through)
            if snapshot is None:
                latest = self.allowed_rows(actor, room, peer, limit=1)
                snapshot = max(after_id, latest[0]["id"]) if latest else after_id
            rows = self.allowed_rows(actor, room, peer, limit=50, after_id=max(after_id, cleared),
                                     through_id=snapshot, ascending=True)
        next_id = rows[-1]["id"] if rows else max(after_id, cleared)
        return {"type": "resume", "room": room, "peer": peer or None, "context": context, "messages": rows,
                "read_through": through, "cleared_through": cleared, "snapshot": snapshot,
                "next_id": next_id, "more": next_id < snapshot and bool(rows)}

    def message_detail(self, actor, room, peer, message_id):
        if type(message_id) is not int or not 1 <= message_id <= MAX_MESSAGE_ID:
            raise ValueError("无效的消息编号")
        rows = self.allowed_rows(actor, room, peer, limit=1, after_id=message_id - 1, through_id=message_id)
        if not rows:
            raise ValueError("这条来源消息在当前会话中不可查看")
        return {"type": "message_detail", "message": rows[0]}

    def summary_scope(self, actor, room, peer):
        peer = self.history_peer(room, peer)
        if room == "lobby":
            return ("", "")
        with self.lock:
            if peer == actor or not self.db.execute("SELECT 1 FROM users WHERE name=?", (peer,)).fetchone():
                raise ValueError("无效的私聊对象")
        return tuple(sorted((actor, peer)))

    def summary_plan(self, actor, room, peer):
        members = self.summary_scope(actor, room, peer)
        with self.lock:
            row = self.db.execute("""
                SELECT owner, interval_seconds, next_at FROM summary_plans
                WHERE room=? AND member_a=? AND member_b=?
            """, (room, *members)).fetchone()
        return {"type": "summary_plan", "room": room, "peer": peer,
                "plan": dict(row) if row else None}

    def set_summary_plan(self, actor, room, peer, interval):
        if type(interval) is not int or interval not in (0, *SUMMARY_INTERVALS):
            raise ValueError("请选择可用的总结间隔")
        members = self.summary_scope(actor, room, peer)
        scope = (room, *members)
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            existing = self.db.execute("""
                SELECT owner, through_id FROM summary_plans WHERE room=? AND member_a=? AND member_b=?
            """, scope).fetchone()
            if existing and existing["owner"] != actor:
                raise ValueError("只有计划创建者可以修改或关闭定时总结")
            if interval:
                if existing:
                    through = existing["through_id"]
                else:
                    latest = self.allowed_rows(actor, room, peer, limit=1)
                    through = latest[0]["id"] if latest else self.cleared_through(actor, room, peer)
                self.db.execute("""
                    INSERT INTO summary_plans(room,member_a,member_b,owner,interval_seconds,next_at,through_id)
                    VALUES (?,?,?,?,?,?,?)
                    ON CONFLICT(room,member_a,member_b) DO UPDATE SET
                    interval_seconds=excluded.interval_seconds, next_at=excluded.next_at, lease_until=0
                """, (*scope, actor, interval, time.time() + interval, through))
            else:
                self.db.execute("DELETE FROM summary_plans WHERE room=? AND member_a=? AND member_b=?", scope)
        return self.summary_plan(actor, room, peer)

    def claim_summary(self):
        current = time.time()
        with self.lock, self.db:
            row = self.db.execute("""
                SELECT * FROM summary_plans WHERE next_at<=? AND lease_until<=? ORDER BY next_at LIMIT 1
            """, (current, current)).fetchone()
            if row is None:
                return None
            lease = current + 60
            claimed = self.db.execute("""
                UPDATE summary_plans SET lease_until=? WHERE room=? AND member_a=? AND member_b=?
                AND next_at=? AND lease_until<=?
            """, (lease, row["room"], row["member_a"], row["member_b"], row["next_at"], current))
            if claimed.rowcount:
                return {**dict(row), "lease_until": lease}
        return None

    def finish_summary(self, plan, through, text=None, source_ids=None, cleared=None):
        room, actor = plan["room"], plan["owner"]
        peer = None if room == "lobby" else (
            plan["member_b"] if actor == plan["member_a"] else plan["member_a"]
        )
        with self.lock, self.db:
            if self.stopped.is_set():
                return
            if cleared is not None and cleared != self.cleared_through(actor, room, peer):
                through, text = plan["through_id"], None
            updated = self.db.execute("""
                UPDATE summary_plans SET through_id=?, next_at=?, lease_until=0
                WHERE room=? AND member_a=? AND member_b=? AND lease_until=?
            """, (through, time.time() + plan["interval_seconds"], room,
                  plan["member_a"], plan["member_b"], plan["lease_until"]))
            if not updated.rowcount or text is None:
                return
            message = self.insert_message("Agent" if room == "lobby" else actor, room, peer, text,
                                          is_agent=True, summary_sources=source_ids)
        if room == "lobby":
            self.broadcast({"type": "message", "message": message})
        else:
            self.deliver_dm(message)

    def run_scheduled_summary(self, plan):
        actor, room = plan["owner"], plan["room"]
        peer = None if room == "lobby" else (
            plan["member_b"] if actor == plan["member_a"] else plan["member_a"]
        )
        with self.lock:
            cleared = self.cleared_through(actor, room, peer)
            rows = self.allowed_rows(actor, room, peer, limit=30,
                                     after_id=plan["through_id"], ascending=True)
        through = rows[-1]["id"] if rows else max(cleared, plan["through_id"])
        records = agent_records(rows)
        if not records:
            self.finish_summary(plan, through)
            return
        answer, _ = self.model_answer("scheduled", rows)
        if self.stopped.is_set():
            return
        ids = [message_id for message_id, _, _ in records]
        cited = set(re.findall(r"#(\d+)", answer))
        sources = [message_id for message_id in ids if str(message_id) in cited] or ids[-6:]
        self.finish_summary(plan, through, answer, sources, cleared)

    def summary_loop(self):
        while not self.stopped.wait(0.8):
            plan = None
            try:
                plan = self.claim_summary()
                if plan:
                    self.run_scheduled_summary(plan)
            except Exception as error:
                print(f"SCHEDULED SUMMARY unavailable: {type(error).__name__}", flush=True)
                if plan:
                    try:
                        self.finish_summary(plan, plan["through_id"])
                    except sqlite3.Error:
                        # A later worker can retry when the lease expires.
                        pass

    def tool(self, actor, name, args):
        """Execute real server functions and persist an audit record."""
        if name == "read_chat_history":
            rows = self.allowed_rows(actor, args.get("room"), peer=args.get("peer"), limit=args.get("limit",30))
            result = {"count":len(rows), "ids":[r["id"] for r in rows]}
        elif name == "search_chat_history":
            if args.get("room") != "lobby":
                raise ValueError("Agent仅获授权搜索当前群聊")
            rows = self.allowed_rows(actor,"lobby",limit=30,query=args.get("query",""))
            result = {"count":len(rows), "ids":[r["id"] for r in rows]}
        else:
            raise ValueError("未知工具")
        with self.lock, self.db:
            cur = self.db.execute("INSERT INTO tool_calls(time,actor,tool,args,result) VALUES (?,?,?,?,?)",
                                  (now(),actor,name,json.dumps(args,ensure_ascii=False),json.dumps(result,ensure_ascii=False)))
            call_id = cur.lastrowid
        print(f"TOOL #{call_id} actor={actor} {name} args={args} result={result}",flush=True)
        return call_id, rows, result

    def model_answer(self, mode, rows, question=""):
        records = agent_records(rows)
        if not records:
            return "当前授权会话中没有可整理的用户消息。", "extractive"
        config, _ = model_config()
        if config:
            url, model, api_key, host = config
            if mode == "scheduled":
                prompt = ("生成本时段的小组总结，列出已确认的决定和待办。写明记录明确给出的负责人和期限。"
                          "在每项结尾用 #数字 标记对应的消息编号。")
            elif mode == "todos":
                prompt = "从以下群聊记录提取待办事项，注明负责人和期限；没有则说明无明确待办。"
            elif mode == "qa":
                prompt = "根据以下群聊记录回答用户问题。仅依据记录；记录没有依据时请明确说明。用户问题：" + question[:300]
            else:
                prompt = "用简短中文概括以下群聊的事实和决定。"
            lines = [f"#{message_id} {sender}: {text}" for message_id, sender, text in records[-30:]]
            body = {"model":model,"temperature":0.1,"messages":[
                {"role":"system","content":prompt+"仅依据记录，勿编造。请用简洁 Markdown 标题、列表或加粗文字组织答案，避免代码、代码块及 HTML。"},
                {"role":"user","content":"\n".join(lines)}]}
            if host == "api.deepseek.com":
                body["thinking"] = {"type": "disabled"}
            bailian = host.endswith(".maas.aliyuncs.com") and model == "qwen4-max"
            if bailian:
                body.update(stream=True, enable_thinking=True)
            try:
                req = urllib.request.Request(url, data=json.dumps(body).encode(),
                    headers={"Content-Type": "application/json", "Authorization": "Bearer " + api_key})
                with urllib.request.urlopen(req, timeout=60 if bailian else 12) as response:
                    if bailian:
                        content = stream_final_answer(response)
                    else:
                        content = json.load(response)["choices"][0]["message"]["content"]
                    answer = FENCED_CODE.sub("", content).strip() if isinstance(content, str) else ""
                if answer:
                    print(f"MODEL OK: {host} / {model}", flush=True)
                    return answer[:3000], "model"
                print("MODEL unavailable: empty answer; using extractive mode", flush=True)
            except urllib.error.HTTPError as exc:
                print(f"MODEL unavailable: HTTP {exc.code}; using extractive mode", flush=True)
            except (OSError, KeyError, IndexError, TypeError, ValueError) as exc:
                print(f"MODEL unavailable: {type(exc).__name__}; using extractive mode", flush=True)
        if mode == "scheduled":
            excerpts = [f"- **{sender}**：{' '.join(text.split())[:150]}（#{message_id}）"
                        for message_id, sender, text in records[-6:]]
            tasks = [excerpt for excerpt in excerpts if TASK.search(excerpt)]
            discussion = [excerpt for excerpt in excerpts if excerpt not in tasks]
            return "\n".join(["### 本时段讨论", *(discussion or ["本时段的重点见待办。"]), "",
                              "### 待办", *(tasks or ["本时段暂无明确待办。"])]), "extractive"
        selected = [(sender, text) for _, sender, text in records if mode != "todos" or TASK.search(text)]
        if not selected:
            return "未发现明确的待办事项。", "extractive"
        label = {"todos": "待办提取", "summary": "聊天摘要", "qa": "相关聊天原文"}[mode]
        intro = "以下是授权会话中的相关消息，可据此判断。" if mode == "qa" else "基于聊天原文整理。"
        items = [f"- **{sender}**：{' '.join(text.split())[:180]}" for sender, text in selected[-6:]]
        return "\n".join([f"### {label}", "", intro, "", *items]), "extractive"

    def run_agent(self, actor, mode, question, room, peer, *, shared=False):
        args = {"room": room, "limit": 30}
        if room == "dm":
            args["peer"] = peer
        with self.lock:
            cutoff = self.cleared_through(actor, room, peer)
            call_id, rows, result = self.tool(actor, "read_chat_history", args)
        event = {"type": "tool_call", "id": call_id, "actor": actor, "tool": "read_chat_history",
                 "args": args, "result": result, "cleared_through": cutoff}
        if shared and room == "lobby":
            self.broadcast(event)
        else:
            self.to_user(actor, event)
            if shared:
                self.to_user(peer, event)

        answer, method = self.model_answer(mode, rows, question)
        with self.lock:
            if self.cleared_through(actor, room, peer) != cutoff:
                return
            if shared:
                sender = actor if room == "dm" else "Agent"
                message = self.save_message(sender, room, peer, answer, is_agent=True)
        details = {"method": method, "tool_call_id": call_id}
        if not shared:
            self.to_user(actor, {"type": "agent_reply", "room": room, "peer": peer, "text": answer,
                                 "cleared_through": cutoff, **details})
        elif room == "dm":
            self.deliver_dm(message, **details)
        else:
            self.broadcast({"type": "message", "message": message, **details})

    def agent_mode(self, question):
        if re.search(r"待办|todo",question,re.I):
            return "todos"
        if re.search(r"总结|摘要|概括",question,re.I):
            return "summary"
        return "qa"

    def attachment_reply(self, actor, data):
        message_id = data.get("message_id")
        room, peer = data.get("room"), data.get("peer")
        with self.lock:
            message = self.message_detail(actor, room, peer, message_id)["message"]
            if not message["attachment"]:
                raise ValueError("这条消息没有附件")
            attachment = json.loads(message["attachment"])
            if data["type"] == "attachment_info":
                return {"type": "attachment_info", **attachment}
            offset = data.get("offset")
            if type(offset) is not int or not 0 <= offset < attachment["size"]:
                raise ValueError("附件分块位置无效")
            row = self.db.execute("SELECT substr(content,?,?) AS chunk FROM attachments WHERE message_id=?",
                                  (offset + 1, ATTACHMENT_CHUNK_BYTES, message_id)).fetchone()
        if not row or not row["chunk"]:
            raise ValueError("附件内容不可用")
        return {"type": "attachment_chunk", "offset": offset,
                "content": base64.b64encode(row["chunk"]).decode("ascii")}

    def upload_action(self, actor, data, upload):
        kind = data["type"]
        if kind == "file_begin":
            if upload:
                raise ValueError("已有一个附件正在上传")
            room = data.get("room")
            peer = self.history_peer(room, data.get("peer")) or None
            if room == "dm":
                self.require_dm_recipient(actor, peer)
            upload = FileUpload(room, peer, data.get("name"), data.get("size"), data.get("upload_id"))
            return {"type": "file_ready", "upload_id": upload.id}, upload

        if not upload or data.get("upload_id") != upload.id:
            raise ValueError("附件上传已失效")
        if kind == "file_chunk":
            received = upload.accept(data.get("offset"), data.get("content"))
            return {"type": "file_chunk_ack", "received": received}, upload
        if kind == "file_abort":
            upload.close()
            return {"type": "file_aborted"}, None

        content, metadata = upload.finish()
        label = "图片" if metadata["content_type"].startswith("image/") else "文件"
        with self.lock, self.db:
            message = self.insert_message(actor, upload.room, upload.peer, f'[{label}] {metadata["name"]}',
                                          attachment=metadata)
            self.db.execute("INSERT INTO attachments(message_id,content) VALUES (?,?)", (message["id"], content))
        upload.close()
        if upload.room == "dm":
            self.deliver_dm(message)
        else:
            self.broadcast({"type": "message", "message": message})
        return {"type": "sent", "id": message["id"]}, None

    def require_dm_recipient(self, actor, peer):
        if not isinstance(peer, str) or not NAME.fullmatch(peer) or peer == actor:
            raise ValueError("无效的私聊对象")
        with self.lock:
            if not self.db.execute("SELECT 1 FROM users WHERE name=?", (peer,)).fetchone():
                raise ValueError("用户不存在")

    def dispatch(self, actor, data):
        kind = data.get("type")
        if kind == "list":
            with self.lock:
                names=sorted(self.online)
            return {"type":"users","users":names}
        if kind == "ping":
            return {"type":"pong","sent":data.get("sent"),"server_time":now()}
        if kind in ("attachment_info", "attachment_chunk"):
            return self.attachment_reply(actor, data)
        if kind == "agent":
            room, peer, question = data.get("room","lobby"), data.get("peer"), data.get("text","")
            if not isinstance(question,str) or not question.strip() or len(question)>MAX_TEXT:
                raise ValueError("请输入 Agent 问题")
            self.allowed_rows(actor,room,peer,limit=1)
            threading.Thread(target=self.safe_agent,args=(actor,self.agent_mode(question),question,room,peer),daemon=True).start()
            return {"type":"sent"}
        if kind == "conversations":
            return self.conversation_list(actor)
        if kind == "mention_users":
            with self.lock:
                names = [row["name"] for row in self.db.execute(
                    "SELECT name FROM users WHERE name<>? AND LOWER(name)<>'agent' ORDER BY name COLLATE NOCASE",
                    (actor,),
                )]
            return {"type": "mention_users", "users": names}
        if kind == "account_settings":
            return self.mail.status(actor)
        if kind == "set_account_email":
            return self.mail.update_address(actor, data.get("email"))
        if kind == "request_email_code":
            return self.mail.request_code(actor)
        if kind == "verify_email":
            return self.mail.verify_code(actor, data.get("code"))
        if kind == "set_mention_alerts":
            return self.mail.set_alerts(actor, data.get("enabled"))
        if kind in ("resume", "mark_read", "message_detail", "summary_plan", "set_summary_plan"):
            room, peer = data.get("room", "lobby"), data.get("peer")
            if kind == "resume":
                return self.resume_history(actor, room, peer, data)
            if kind == "mark_read":
                return self.mark_read(actor, room, peer, data.get("through_id"))
            if kind == "message_detail":
                return self.message_detail(actor, room, peer, data.get("message_id"))
            if kind == "set_summary_plan":
                return self.set_summary_plan(actor, room, peer, data.get("interval_seconds"))
            return self.summary_plan(actor, room, peer)
        if kind == "clear_history":
            return self.clear_history(actor, data.get("room", "lobby"), data.get("peer"))
        if kind in ("history", "search"):
            room, peer = data.get("room", "lobby"), data.get("peer")
            with self.lock:
                cleared_through = self.cleared_through(actor, room, peer)
                rows = self.allowed_rows(actor, room, peer, data.get("limit", 30),
                                         data.get("query") if kind == "search" else None)
            return {"type": kind, "messages": rows, "room": room, "peer": peer,
                    "cleared_through": cleared_through}
        if kind in ("room", "dm"):
            text = data.get("text", "")
            if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT:
                raise ValueError("消息不能为空且最多2000字符")
            room, peer = "lobby", None
            if kind == "dm":
                room, peer = "dm", data.get("to", "")
                self.require_dm_recipient(actor, peer)
            with self.lock, self.db:
                message = self.insert_message(actor, room, peer, text)
                if room == "lobby":
                    self.mail.queue_mentions(message, self.online)
            if room == "dm":
                self.deliver_dm(message)
            else:
                self.broadcast({"type": "message", "message": message})
            command = re.search(r"(?<![A-Za-z0-9_.%+@-])@Agent\b\s*(.*)", text, re.I)
            if command:
                question = command.group(1).strip()
                threading.Thread(target=self.safe_agent,
                                 args=(actor, self.agent_mode(question), question, room, peer),
                                 kwargs={"shared": True}, daemon=True).start()
            return {"type": "sent", "id": message["id"]}
        raise ValueError("未知消息类型")

    def safe_agent(self, actor, mode, question, room, peer, *, shared=False):
        try:
            self.run_agent(actor, mode, question, room, peer, shared=shared)
        except Exception as exc:
            self.to_user(actor,{"type":"error","error":"Agent处理失败："+str(exc)})

    def handle(self,conn,addr):
        actor=None
        upload = None
        guard = threading.RLock()
        conn.settimeout(60)
        try:
            with conn.makefile("rb") as stream:
                while not self.stopped.is_set():
                    line=stream.readline(MAX_LINE+1)
                    if not line:
                        break
                    if len(line)>MAX_LINE or not line.endswith(b"\n"):
                        raise ValueError("请求过长或缺少换行帧边界")
                    data=None
                    try:
                        data=json.loads(line)
                        if not isinstance(data,dict):
                            raise ValueError("JSON请求须为对象")
                        request_id=data.get("request_id")
                        if actor is None:
                            kind=data.get("type")
                            if kind not in ("register","login"):
                                raise ValueError("请先注册或登录")
                            name=data.get("name","")
                            password=data.get("password","")
                            if not isinstance(name,str) or not isinstance(password,str):
                                raise ValueError("无效的凭据")
                            self.auth(kind,name,password)
                            # Broadcasts may find the new connection, but auth_ok must be its first frame.
                            with guard:
                                with self.lock:
                                    if name in self.online:
                                        raise ValueError("用户已经在线")
                                    actor = name
                                    self.online[name] = (conn, guard)
                                self.send(conn, guard, {"type": "auth_ok", "name": name, "request_id": request_id})
                            # The 60-second timeout protects only the unauthenticated
                            # connection phase.  Logged-in chat clients may be idle for
                            # much longer and must stay online until they disconnect.
                            conn.settimeout(None)
                            self.broadcast({"type":"presence","name":name,"online":True})
                            with self.lock:
                                missed = [dict(row) for row in self.db.execute("""
                                    SELECT m.* FROM offline o JOIN messages m ON m.id=o.message_id
                                    WHERE o.recipient=? ORDER BY m.id
                                """, (name,))]
                            for msg in missed:
                                self.send(conn, guard, {"type": "message", "message": msg, "offline": True})
                                with self.lock, self.db:
                                    self.db.execute("DELETE FROM offline WHERE recipient=? AND message_id=?",
                                                    (name, msg["id"]))
                            continue
                        if data.get("type") in UPLOAD_TYPES:
                            answer, upload = self.upload_action(actor, data, upload)
                        else:
                            answer = self.dispatch(actor, data)
                        self.send(conn, guard, {**answer, "request_id": request_id})
                    except (ValueError,TypeError,sqlite3.Error,json.JSONDecodeError) as exc:
                        self.send(conn,guard,{"type":"error","error":str(exc),
                                              "request_id":data.get("request_id") if isinstance(data,dict) else None})
        except (OSError,ValueError) as exc:
            print(f"DISCONNECT {actor or addr} {type(exc).__name__}: {exc}",flush=True)
        finally:
            if upload:
                upload.close()
            with self.lock:
                if actor and self.online.get(actor,(None,))[0] is conn:
                    del self.online[actor]
                    self.broadcast({"type":"presence","name":actor,"online":False})
            conn.close()


def main():
    parser=argparse.ArgumentParser(description="Smart Chat TCP server")
    parser.add_argument("--host",default="127.0.0.1")
    parser.add_argument("--port",type=int,default=8765)
    parser.add_argument("--db",default="chat.db")
    args=parser.parse_args()
    load_model_profile()
    server=ChatServer(args.host,args.port,args.db)
    try:
        server.start()
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()


if __name__=="__main__":
    main()
