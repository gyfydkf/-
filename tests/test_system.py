"""End-to-end network acceptance test, not a mocked server."""
import json
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"src"))
from server import ChatServer


class Peer:
    def __init__(self,port):
        self.sock=socket.create_connection(("127.0.0.1",port))
        self.sock.settimeout(5)
        self.file=self.sock.makefile("rb")

    def send(self,**payload):
        self.sock.sendall((json.dumps(payload,ensure_ascii=False)+"\n").encode())

    def receive(self,kind=None,predicate=None):
        deadline=time.monotonic()+5
        while time.monotonic()<deadline:
            line=self.file.readline()
            if not line:
                raise AssertionError("Connection ended")
            obj=json.loads(line)
            if (kind is None or obj["type"]==kind) and (predicate is None or predicate(obj)):
                return obj
        raise AssertionError(f"No response: {kind}")

    def close(self):
        self.sock.shutdown(socket.SHUT_RDWR)
        self.sock.close()
        self.file.close()


class Acceptance(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.server=ChatServer(port=0,database=str(Path(self.temp.name)/"test.db"))
        self.thread=threading.Thread(target=self.server.start,daemon=True)
        self.thread.start()
        while not self.server.listener:
            time.sleep(.01)
        self.peers=[]

    def tearDown(self):
        for peer in self.peers:
            try:peer.close()
            except OSError:pass
        self.server.stop()
        self.thread.join(timeout=2)
        self.server.db.close()
        self.temp.cleanup()

    def peer(self,name):
        p=Peer(self.server.port)
        self.peers.append(p)
        p.send(type="register",name=name,password="strongpass123")
        self.assertEqual(p.receive("auth_ok")["name"],name)
        return p

    def test_three_clients_agent_acl_offline_and_framing(self):
        a,b,c=[self.peer(n) for n in ("alice","bob","carol")]
        a.send(type="list")
        self.assertEqual(a.receive("users")["users"],["alice","bob","carol"])
        # Coalesced messages in one send exercise JSON-line framing.
        a.sock.sendall((json.dumps({"type":"room","text":"周五提交网络实验"},ensure_ascii=False)+"\n"+
                       json.dumps({"type":"room","text":"Bob 负责演示"},ensure_ascii=False)+"\n").encode())
        self.assertEqual(b.receive("message")["message"]["text"],"周五提交网络实验")
        self.assertEqual(c.receive("message")["message"]["text"],"周五提交网络实验")
        self.assertEqual(b.receive("message")["message"]["text"],"Bob 负责演示")
        a.send(type="dm",to="bob",text="只给 Bob 的私聊")
        self.assertEqual(b.receive("message",lambda o:o["message"]["room"]=="dm")["message"]["text"],"只给 Bob 的私聊")
        c.send(type="search",room="dm",peer="bob",query="只给 Bob")
        self.assertEqual(c.receive("search")["messages"],[])
        c.close()
        time.sleep(.15)
        a.send(type="list")
        self.assertEqual(a.receive("users")["users"],["alice","bob"])
        a.send(type="dm",to="carol",text="离线提醒")
        self.assertEqual(a.receive("sent")["type"], "sent")
        d=Peer(self.server.port)
        self.peers.append(d)
        d.send(type="login",name="carol",password="strongpass123")
        self.assertEqual(d.receive("auth_ok")["name"],"carol")
        self.assertTrue(d.receive("message",lambda o:o["message"]["text"]=="离线提醒")["offline"])
        a.send(type="room",text="@Agent 提取待办")
        tool=b.receive("tool_call")
        self.assertEqual(tool["tool"],"read_chat_history")
        self.assertGreaterEqual(tool["result"]["count"],3)
        answer=b.receive("message",lambda o:o["message"]["sender"]=="Agent")
        self.assertIn("周五提交网络实验",answer["message"]["text"])
        self.assertEqual(answer["tool_call_id"],tool["id"])
        row=self.server.db.execute("SELECT tool,result FROM tool_calls WHERE id=?",(tool["id"],)).fetchone()
        self.assertEqual(row["tool"],"read_chat_history")
        self.assertGreaterEqual(json.loads(row["result"])["count"],3)


if __name__=="__main__":
    unittest.main()
