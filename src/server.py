"""TCP JSON-lines chat server. Python standard library only."""
from __future__ import annotations

import argparse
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

MAX_LINE = 65536
MAX_TEXT = 2000
NAME = re.compile(r"^[A-Za-z0-9_]{3,24}$")
TASK = re.compile(r"(?:待办|TODO|需要|记得|请|截止|负责|完成|提交|明天)", re.I)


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
        with self.lock, self.db:
            self.db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS users (name TEXT PRIMARY KEY, salt TEXT NOT NULL, hash TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY, time TEXT NOT NULL, sender TEXT NOT NULL,
                    room TEXT NOT NULL, target TEXT, text TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS msg_room ON messages(room,id);
                CREATE INDEX IF NOT EXISTS msg_dm ON messages(sender,target,id);
                CREATE TABLE IF NOT EXISTS offline (
                    recipient TEXT NOT NULL, message_id INTEGER NOT NULL,
                    PRIMARY KEY(recipient,message_id));
                CREATE TABLE IF NOT EXISTS tool_calls (
                    id INTEGER PRIMARY KEY, time TEXT NOT NULL, actor TEXT NOT NULL,
                    tool TEXT NOT NULL, args TEXT NOT NULL, result TEXT NOT NULL);
            """)

    def start(self):
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind((self.host, self.port))
        self.listener.listen(32)
        self.listener.settimeout(0.5)
        self.port = self.listener.getsockname()[1]
        self.ready.set()
        print(f"SERVER listening {self.host}:{self.port}", flush=True)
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

    def save_message(self, sender, room, target, text):
        with self.lock, self.db:
            cur = self.db.execute("INSERT INTO messages(time,sender,room,target,text) VALUES (?,?,?,?,?)",
                                  (now(),sender,room,target,text))
            row = self.db.execute("SELECT * FROM messages WHERE id=?", (cur.lastrowid,)).fetchone()
            return dict(row)

    def allowed_rows(self, actor, room, peer=None, limit=30, query=None):
        """The shared access-control path for UI history, search and Agent tools."""
        limit = max(1, min(int(limit), 100))
        if room not in ("lobby", "dm"):
            raise ValueError("未知会话")
        if room == "dm":
            if not peer or not NAME.fullmatch(peer):
                raise ValueError("私聊须指定对方用户名")
            sql = "SELECT * FROM messages WHERE room='dm' AND ((sender=? AND target=?) OR (sender=? AND target=?))"
            args = [actor,peer,peer,actor]
        else:
            sql, args = "SELECT * FROM messages WHERE room='lobby'", []
        if query:
            sql += " AND instr(text,?)>0"
            args.append(str(query)[:80])
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        with self.lock:
            rows = [dict(r) for r in self.db.execute(sql,args).fetchall()]
        rows.reverse()
        return rows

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
        lines = [f'{r["sender"]}: {r["text"]}' for r in rows if r["sender"] != "Agent" and "@Agent" not in r["text"]]
        if not lines:
            return "当前授权会话中没有可整理的用户消息。", "extractive"
        api_key = os.getenv("CHAT_MODEL_API_KEY")
        url = os.getenv("CHAT_MODEL_URL")
        model = os.getenv("CHAT_MODEL_NAME")
        if api_key and url and model:
            if mode == "todos":
                prompt = "从以下群聊记录提取待办事项，注明负责人和期限；没有则说明无明确待办。"
            elif mode == "qa":
                prompt = "根据以下群聊记录回答用户问题。仅依据记录；记录没有依据时请明确说明。用户问题：" + question[:300]
            else:
                prompt = "用简短中文概括以下群聊的事实和决定。"
            body = {"model":model,"temperature":0.1,"messages":[
                {"role":"system","content":prompt+"仅依据记录，勿编造。"},
                {"role":"user","content":"\n".join(lines[-30:])}]}
            req = urllib.request.Request(url, data=json.dumps(body).encode(),
                headers={"Content-Type":"application/json","Authorization":"Bearer "+api_key})
            try:
                with urllib.request.urlopen(req,timeout=12) as response:
                    answer=json.load(response)["choices"][0]["message"]["content"].strip()
                if answer:
                    return answer[:3000],"model"
            except (OSError,KeyError,IndexError,TypeError,ValueError) as exc:
                print(f"MODEL unavailable: {type(exc).__name__}; using extractive mode",flush=True)
        selected = [x for x in lines if TASK.search(x)] if mode=="todos" else lines
        if not selected:
            return "未发现明确的待办事项。", "extractive"
        if mode == "qa":
            return ("问答请求（未配置模型，以下是 Agent 实际读取的授权会话原文，"
                    "请据此判断）：\n" + "\n".join(
                        f"{i}. {line[:180]}" for i, line in enumerate(selected[-6:], 1))), "extractive"
        label = "待办提取" if mode=="todos" else "群聊摘要"
        return label+"（基于聊天原文）：\n"+"\n".join(f"{i}. {line[:180]}" for i,line in enumerate(selected[-6:],1)), "extractive"

    def run_agent(self, actor, mode, question="", room="lobby", peer=None):
        args = {"room":room,"limit":30}
        if room == "dm":
            args["peer"] = peer
        call_id, rows, result = self.tool(actor,"read_chat_history",args)
        event = {"type":"tool_call","id":call_id,"actor":actor,"tool":"read_chat_history", "args":args,"result":result}
        if room == "lobby":
            self.broadcast(event)
        else:
            self.to_user(actor,event)
        answer, method = self.model_answer(mode, rows, question)
        if room == "lobby":
            msg = self.save_message("Agent","lobby",None,answer)
            self.broadcast({"type":"message","message":msg,"method":method,"tool_call_id":call_id})
        else:
            self.to_user(actor,{"type":"agent_reply","room":room,"peer":peer,"text":answer,"method":method,"tool_call_id":call_id})

    def agent_mode(self, question):
        if re.search(r"待办|todo",question,re.I):
            return "todos"
        if re.search(r"总结|摘要|概括",question,re.I):
            return "summary"
        return "qa"

    def dispatch(self, actor, data):
        kind = data.get("type")
        if kind == "list":
            with self.lock:
                names=sorted(self.online)
            return {"type":"users","users":names}
        if kind == "ping":
            return {"type":"pong","sent":data.get("sent"),"server_time":now()}
        if kind == "agent":
            room, peer, question = data.get("room","lobby"), data.get("peer"), data.get("text","")
            if not isinstance(question,str) or not question.strip() or len(question)>MAX_TEXT:
                raise ValueError("请输入 Agent 问题")
            self.allowed_rows(actor,room,peer,limit=1)
            threading.Thread(target=self.safe_agent,args=(actor,self.agent_mode(question),question,room,peer),daemon=True).start()
            return {"type":"sent"}
        if kind in ("history","search"):
            room=data.get("room","lobby")
            rows=self.allowed_rows(actor,room,data.get("peer"),data.get("limit",30),
                                   data.get("query") if kind=="search" else None)
            return {"type":kind,"messages":rows,"room":room,"peer":data.get("peer")}
        if kind in ("room","dm"):
            text=data.get("text","")
            if not isinstance(text,str) or not text.strip() or len(text)>MAX_TEXT:
                raise ValueError("消息不能为空且最多2000字符")
            if kind=="dm":
                peer=data.get("to","")
                if not isinstance(peer,str) or not NAME.fullmatch(peer) or peer==actor:
                    raise ValueError("无效的私聊对象")
                with self.lock:
                    exists=self.db.execute("SELECT 1 FROM users WHERE name=?",(peer,)).fetchone()
                if not exists:
                    raise ValueError("用户不存在")
                msg=self.save_message(actor,"dm",peer,text)
                self.to_user(actor,{"type":"message","message":msg})
                if not self.to_user(peer,{"type":"message","message":msg}):
                    with self.lock,self.db:
                        self.db.execute("INSERT OR IGNORE INTO offline VALUES (?,?)",(peer,msg["id"]))
                command = re.search(r"@Agent\b\s*(.*)",text,re.I)
                if command:
                    question=command.group(1).strip()
                    threading.Thread(target=self.safe_agent,args=(actor,self.agent_mode(question),question,"dm",peer),daemon=True).start()
                return {"type":"sent","id":msg["id"]}
            msg=self.save_message(actor,"lobby",None,text)
            self.broadcast({"type":"message","message":msg})
            command = re.search(r"@Agent\b\s*(.*)", text, re.I)
            if command:
                question = command.group(1).strip()
                mode = self.agent_mode(question)
                threading.Thread(target=self.safe_agent,args=(actor,mode,question),daemon=True).start()
            return {"type":"sent","id":msg["id"]}
        raise ValueError("未知消息类型")

    def safe_agent(self,actor,mode,question="",room="lobby",peer=None):
        try:
            self.run_agent(actor,mode,question,room,peer)
        except Exception as exc:
            self.to_user(actor,{"type":"error","error":"Agent处理失败："+str(exc)})

    def handle(self,conn,addr):
        actor=None
        guard=threading.Lock()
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
                            with self.lock:
                                if name in self.online:
                                    raise ValueError("用户已经在线")
                                actor=name
                                self.online[name]=(conn,guard)
                            answer={"type":"auth_ok","name":name}
                            self.send(conn,guard,{**answer,"request_id":request_id})
                            # The 60-second timeout protects only the unauthenticated
                            # connection phase.  Logged-in chat clients may be idle for
                            # much longer and must stay online until they disconnect.
                            conn.settimeout(None)
                            self.broadcast({"type":"presence","name":name,"online":True})
                            with self.lock,self.db:
                                missed=[dict(r) for r in self.db.execute("""
                                    SELECT m.* FROM offline o JOIN messages m ON m.id=o.message_id
                                    WHERE o.recipient=? ORDER BY m.id""",(name,))]
                                self.db.execute("DELETE FROM offline WHERE recipient=?",(name,))
                            for msg in missed:
                                self.send(conn,guard,{"type":"message","message":msg,"offline":True})
                            continue
                        answer=self.dispatch(actor,data)
                        self.send(conn,guard,{**answer,"request_id":request_id})
                    except (ValueError,TypeError,sqlite3.Error,json.JSONDecodeError) as exc:
                        self.send(conn,guard,{"type":"error","error":str(exc),
                                              "request_id":data.get("request_id") if isinstance(data,dict) else None})
        except (OSError,ValueError) as exc:
            print(f"DISCONNECT {actor or addr} {type(exc).__name__}: {exc}",flush=True)
        finally:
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
    server=ChatServer(args.host,args.port,args.db)
    try:
        server.start()
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()


if __name__=="__main__":
    main()
