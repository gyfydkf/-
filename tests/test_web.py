"""HTTP browser bridge integration test against the real TCP server."""
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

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

    def test_session_expires_after_thirty_minutes_without_browser_requests(self):
        token = self.post("/api/auth", {"type":"register","name":"alice","password":"strongpass123"})["token"]
        self.assertEqual(self.web.idle_seconds, 1800)
        with self.web.guard:
            self.web.sessions[token].last_seen -= 1801
        self.web.expire_once()
        self.assertNotIn(token, self.web.sessions)


if __name__ == "__main__":
    unittest.main()
