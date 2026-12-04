"""HTTP browser bridge integration test against the real TCP server."""
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from server import ChatServer
from web_app import App


class WebFlow(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.chat = ChatServer(port=0, database=str(Path(self.temp.name) / "test.db"))
        self.tcp = threading.Thread(target=self.chat.start, daemon=True)
        self.tcp.start()
        self.assertTrue(self.chat.ready.wait(5))
        self.web = App(("127.0.0.1", 0), self.chat)
        self.http = threading.Thread(target=self.web.serve_forever, daemon=True)
        self.http.start()
        self.url = f"http://127.0.0.1:{self.web.server_port}"

    def tearDown(self):
        self.web.shutdown()
        self.web.server_close()
        with self.web.guard:
            for session in self.web.sessions.values():
                session.close()
        self.chat.stop()
        self.tcp.join(timeout=2)
        self.chat.db.close()
        self.temp.cleanup()

    def post(self, path, data, token=""):
        request = urllib.request.Request(self.url+path, json.dumps(data).encode(),
            {"Content-Type":"application/json", "X-Session":token})
        return json.load(urllib.request.urlopen(request, timeout=5))

    def events(self, token):
        request = urllib.request.Request(self.url+"/api/events", headers={"X-Session":token})
        return json.load(urllib.request.urlopen(request, timeout=5))["events"]

    def test_three_browser_sessions_private_and_agent(self):
        tokens = {name:self.post("/api/auth", {"type":"register","name":name,"password":"strongpass123"})["token"]
                  for name in ("alice","bob","carol")}
        self.assertEqual(sorted(self.chat.online), ["alice", "bob", "carol"])
        self.post("/api/send",{"type":"room","text":"周五提交报告"},tokens["alice"])
        self.post("/api/send",{"type":"dm","to":"bob","text":"只有 Bob 可以看到"},tokens["alice"])
        self.post("/api/send",{"type":"agent","room":"dm","peer":"bob","text":"总结这段私聊"},tokens["alice"])
        deadline=time.monotonic()+8
        seen=[]
        while time.monotonic()<deadline and not any(e["type"]=="agent_reply" for e in seen):
            seen.extend(self.events(tokens["alice"]))
        self.assertTrue(any(e["type"]=="agent_reply" for e in seen))
        self.assertTrue(any(e["type"]=="tool_call" and e["args"]["room"]=="dm" for e in seen))
        self.post("/api/send",{"type":"history","room":"dm","peer":"bob"},tokens["carol"])
        carol=[]
        deadline=time.monotonic()+5
        while time.monotonic()<deadline and not any(e["type"]=="history" for e in carol):
            carol.extend(self.events(tokens["carol"]))
        self.assertEqual(next(e for e in carol if e["type"]=="history")["messages"],[])
        self.assertFalse(any(e["type"] in ("tool_call","agent_reply") for e in carol))

    def test_agent_visibility_follows_entry_point_in_lobby_and_dm(self):
        alice, bob, carol = (
            self.post("/api/auth", {"type": "register", "name": name, "password": "strongpass123"})["token"]
            for name in ("alice", "bob", "carol")
        )

        def send(token, **data):
            self.post("/api/send", data, token)

        def collect(token, matches):
            events = []
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                events.extend(self.events(token))
                if any(matches(event) for event in events):
                    return events
            self.fail("没有收到预期的 Agent 或历史事件")

        def agent_message(event):
            return event["type"] == "message" and event["message"]["is_agent"]

        def history(token, room, peer=None):
            send(token, type="history", room=room, peer=peer)
            events = collect(token, lambda event: event["type"] == "history")
            return next(event["messages"] for event in events if event["type"] == "history"), events

        for room, request, content in (
            ("lobby", {"type": "room"}, "大厅需要周五交报告"),
            ("dm", {"type": "dm", "to": "bob"}, "私聊需要检查实验结果"),
        ):
            with self.subTest(room=room):
                peer = "bob" if room == "dm" else None
                send(alice, text=content, **request)
                collect(alice, lambda event: event["type"] == "sent")

                send(alice, type="agent", room=room, peer=peer, text="私下总结一下")
                mine = collect(alice, lambda event: event["type"] == "agent_reply")
                private = next(event for event in mine if event["type"] == "agent_reply")
                self.assertIn(content, private["text"])
                self.assertTrue(any(event["type"] == "tool_call" and event["id"] == private["tool_call_id"]
                                    for event in mine))
                for member, their_peer in ((bob, "alice"), (carol, "alice")):
                    rows, received = history(member, room, their_peer if room == "dm" else None)
                    self.assertFalse(any(row["is_agent"] for row in rows))
                    self.assertFalse(any(event.get("tool_call_id") == private["tool_call_id"]
                                         or event["type"] == "tool_call" for event in received))

                send(alice, text="@Agent 提取待办", **request)
                alice_events = collect(alice, agent_message)
                reply = next(event for event in alice_events if agent_message(event))
                self.assertIn(content, reply["message"]["text"])
                recipients = (bob,) if room == "dm" else (bob, carol)
                for member in recipients:
                    received = collect(member, agent_message)
                    self.assertTrue(any(event["type"] == "tool_call" and event["id"] == reply["tool_call_id"]
                                        for event in received))
                    self.assertTrue(any(agent_message(event) and event["message"]["id"] == reply["message"]["id"]
                                        for event in received))
                if room == "dm":
                    bob_rows, _ = history(bob, room, "alice")
                    self.assertEqual(bob_rows[-1]["id"], reply["message"]["id"])
                    carol_rows, carol_events = history(carol, room, "alice")
                    self.assertEqual(carol_rows, [])
                    self.assertFalse(any(event["type"] == "tool_call" or agent_message(event)
                                         for event in carol_events))

    def test_clearing_history_is_scoped_to_account_and_conversation(self):
        def auth(name, kind="register"):
            return self.post("/api/auth", {"type": kind, "name": name, "password": "strongpass123"})["token"]

        def send(token, **payload):
            self.post("/api/send", payload, token)

        def wait_for(token, kind):
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                for event in self.events(token):
                    if event["type"] == kind:
                        return event
            self.fail(f"没有收到 {kind}")

        alice, bob = auth("alice"), auth("bob")
        send(alice, type="room", text="大厅记录")
        wait_for(alice, "sent")
        send(alice, type="dm", to="bob", text="私聊旧记录")
        old_id = wait_for(alice, "sent")["id"]
        send(alice, type="clear_history", room="dm", peer="bob")
        self.assertEqual(wait_for(alice, "history_cleared")["cleared_through"], old_id)
        self.post("/api/logout", {}, alice)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with self.chat.lock:
                if "alice" not in self.chat.online:
                    break
            time.sleep(0.02)
        alice = auth("alice", "login")

        send(alice, type="history", room="dm", peer="bob")
        self.assertEqual(wait_for(alice, "history")["messages"], [])
        send(alice, type="search", room="dm", peer="bob", query="旧记录")
        self.assertEqual(wait_for(alice, "search")["messages"], [])
        send(alice, type="agent", room="dm", peer="bob", text="总结")
        self.assertIn("没有可整理", wait_for(alice, "agent_reply")["text"])

        send(bob, type="history", room="dm", peer="alice")
        self.assertEqual([m["id"] for m in wait_for(bob, "history")["messages"]], [old_id])
        send(alice, type="history", room="lobby")
        self.assertEqual([m["text"] for m in wait_for(alice, "history")["messages"]], ["大厅记录"])

        send(bob, type="dm", to="alice", text="私聊新记录")
        wait_for(bob, "sent")
        send(alice, type="history", room="dm", peer="bob")
        self.assertEqual([m["text"] for m in wait_for(alice, "history")["messages"]], ["私聊新记录"])

    def collab_request(self, token, kind, reply=None, **fields):
        request = str(time.monotonic_ns())
        self.post("/api/send", {"type": kind, "request_id": request, **fields}, token)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            for event in self.events(token):
                if event.get("request_id") == request:
                    self.assertEqual(event["type"], reply or kind, event)
                    return event
        self.fail(f"没有收到 {kind} 的响应")

    def test_resume_pages_after_login_and_keeps_dm_unread_scoped(self):
        def auth(name, kind="register"):
            return self.post("/api/auth", {"type": kind, "name": name, "password": "strongpass123"})["token"]

        alice, bob, carol = (auth(name) for name in ("alice", "bob", "carol"))
        baseline = self.chat.save_message("alice", "lobby", None, "已经读过")["id"]
        read = self.collab_request(bob, "mark_read", "read_marked", room="lobby", through_id=baseline)
        self.assertEqual(read["through_id"], baseline)
        self.post("/api/logout", {}, bob)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            with self.chat.lock:
                if "bob" not in self.chat.online:
                    break
            time.sleep(0.02)

        missed = [self.chat.save_message("alice", "lobby", None, f"断线期间第 {n} 条")["id"] for n in range(55)]
        private = self.chat.save_message("alice", "dm", "bob", "私聊未读")["id"]
        bob = auth("bob", "login")
        first = self.collab_request(bob, "resume", room="lobby")
        self.assertTrue(first["more"])
        self.assertEqual(first["read_through"], baseline)
        self.assertEqual([m["id"] for m in first["context"]], [baseline])
        self.assertEqual([m["id"] for m in first["messages"]], missed[:50])
        late = self.chat.save_message("alice", "lobby", None, "分页后到达")["id"]
        second = self.collab_request(bob, "resume", room="lobby", after_id=first["next_id"],
                                     snapshot=first["snapshot"])
        self.assertFalse(second["more"])
        self.assertEqual([m["id"] for m in second["messages"]], missed[50:])
        third = self.collab_request(bob, "resume", room="lobby", after_id=second["snapshot"])
        self.assertEqual([m["id"] for m in third["messages"]], [late])

        dm = self.collab_request(bob, "resume", room="dm", peer="alice")
        self.assertEqual([m["id"] for m in dm["messages"]], [private])
        self.collab_request(carol, "message_detail", "error", room="dm", peer="alice", message_id=private)
        self.collab_request(bob, "mark_read", "read_marked", room="lobby", through_id=late)
        conversations = self.collab_request(bob, "conversations")["conversations"]
        self.assertEqual({row["room"]: row["unread"] for row in conversations}, {"lobby": 0, "dm": 1})
        self.assertEqual({row["room"]: row["preview"] for row in conversations},
                         {"lobby": "分页后到达", "dm": "私聊未读"})
        self.assertTrue(all(row["preview_time"] for row in conversations))
        carol_conversations = self.collab_request(carol, "conversations")["conversations"]
        self.assertEqual([row["room"] for row in carol_conversations], ["lobby"])

    def test_scheduled_summary_skips_old_messages_and_respects_conversation(self):
        def auth(name):
            return self.post("/api/auth", {"type": "register", "name": name, "password": "strongpass123"})["token"]

        def force_due():
            with self.chat.lock, self.chat.db:
                self.chat.db.execute("UPDATE summary_plans SET next_at=? WHERE room='dm'", (time.time() - 1,))

        alice, bob, carol = (auth(name) for name in ("alice", "bob", "carol"))
        self.chat.save_message("alice", "dm", "bob", "开启计划前的内容")
        plan = self.collab_request(alice, "set_summary_plan", "summary_plan", room="dm", peer="bob",
                                   interval_seconds=30)["plan"]
        self.assertEqual(plan["owner"], "alice")
        self.collab_request(bob, "set_summary_plan", "error", room="dm", peer="alice", interval_seconds=0)
        self.assertIsNone(self.collab_request(carol, "summary_plan", room="dm", peer="alice")["plan"])
        new = self.chat.save_message("alice", "dm", "bob", "Alice 负责周五提交报告")["id"]
        self.chat.save_message("alice", "lobby", None, "大厅内容不应混入")

        with patch.dict("os.environ", {"CHAT_MODEL_API_KEY": ""}):
            force_due()
            deadline = time.monotonic() + 6
            summary = None
            while summary is None and time.monotonic() < deadline:
                for event in self.events(bob):
                    if event["type"] == "message" and event["message"].get("summary_sources"):
                        summary = event["message"]
                        break
            self.assertIsNotNone(summary)
            self.assertEqual(json.loads(summary["summary_sources"]), [new])
            self.assertIn("Alice 负责周五提交报告", summary["text"])
            self.assertNotIn("开启计划前", summary["text"])
            self.assertNotIn("大厅内容", summary["text"])
            self.assertEqual(self.collab_request(bob, "message_detail", room="dm", peer="alice",
                                                 message_id=new)["message"]["id"], new)
            carol_history = self.collab_request(carol, "history", room="dm", peer="alice")
            self.assertEqual(carol_history["messages"], [])

            force_due()
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                plan = self.collab_request(alice, "summary_plan", room="dm", peer="bob")["plan"]
                if plan["next_at"] > time.time():
                    break
                time.sleep(0.1)
            else:
                self.fail("定时任务未检查下一周期")
            rows = self.collab_request(bob, "history", room="dm", peer="alice")["messages"]
            self.assertEqual([m["id"] for m in rows if m["summary_sources"]], [summary["id"]])

        stopped = self.collab_request(alice, "set_summary_plan", "summary_plan", room="dm", peer="bob",
                                      interval_seconds=0)
        self.assertIsNone(stopped["plan"])

    def test_session_expires_after_one_minute_without_browser_requests(self):
        token = self.post("/api/auth", {"type":"register","name":"alice","password":"strongpass123"})["token"]
        self.assertEqual(self.web.idle_seconds, 60)
        with self.web.guard:
            self.web.sessions[token].last_seen = time.monotonic() - 59
        self.web.expire_once()
        self.assertIn(token, self.web.sessions)
        self.events(token)
        with self.web.guard:
            self.web.sessions[token].last_seen -= 61
        self.web.expire_once()
        self.assertNotIn(token, self.web.sessions)
        with self.assertRaises(urllib.error.HTTPError) as expired:
            self.events(token)
        self.assertEqual(expired.exception.code, 401)


if __name__ == "__main__":
    unittest.main()
