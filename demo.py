"""Run a real three-client TCP demo and export a timestamped terminal transcript."""
import json
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0,str(Path(__file__).parent/"src"))
from server import ChatServer

EVENTS=[]


def record(line):
    stamp=time.monotonic()-START
    EVENTS.append({"second":round(stamp,2),"text":line})
    print(line,flush=True)


class Client:
    def __init__(self,name,port):
        self.name=name
        self.socket=socket.create_connection(("127.0.0.1",port))
        self.socket.settimeout(3)
        self.stream=self.socket.makefile("rb")
        self.send({"type":"register","name":name,"password":"demo-password-2026"})
        self.until("auth_ok")

    def send(self,content):
        self.socket.sendall((json.dumps(content,ensure_ascii=False)+"\n").encode())
        clean={k:v for k,v in content.items() if k!="password"}
        record(f'{self.name}> {json.dumps(clean,ensure_ascii=False)}')

    def until(self,kind,predicate=None):
        for _ in range(30):
            message=json.loads(self.stream.readline())
            if message["type"]==kind and (predicate is None or predicate(message)):
                if kind=="message":
                    msg=message["message"]
                    record(f'{self.name}< [{msg["room"]}] {msg["sender"]}: {msg["text"]}')
                elif kind=="tool_call":
                    record(f'{self.name}< TOOL #{message["id"]} {message["tool"]} => {message["result"]}')
                elif kind in ("search","history"):
                    record(f'{self.name}< {kind}: {len(message["messages"])} matches; IDs {[m["id"] for m in message["messages"]]}')
                else:
                    record(f'{self.name}< {json.dumps(message,ensure_ascii=False)}')
                return message
        raise RuntimeError(f"Missing {kind}")

    def close(self):
        self.socket.shutdown(socket.SHUT_RDWR)
        self.socket.close()
        self.stream.close()


if __name__=="__main__":
    START=time.monotonic()
    folder=Path(__file__).parent/"assets"
    folder.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as temp:
        server=ChatServer(port=0,database=str(Path(temp)/"demo.db"))
        worker=threading.Thread(target=server.start,daemon=True)
        worker.start()
        while not server.listener:
            time.sleep(.01)
        record(f'SERVER listening 127.0.0.1:{server.port} [ephemeral demo port]')
        alice,bob,carol=[Client(n,server.port) for n in ("alice","bob","carol")]
        alice.send({"type":"list"})
        alice.until("users")
        alice.send({"type":"room","text":"周五提交计算机网络实验报告"})
        bob.until("message",lambda o:o["message"]["text"].startswith("周五"))
        bob.send({"type":"room","text":"Bob 负责现场演示，Carol 负责测试"})
        alice.until("message",lambda o:o["message"]["sender"]=="bob")
        alice.send({"type":"dm","to":"bob","text":"私聊：演示前检查服务器地址"})
        bob.until("message",lambda o:o["message"]["room"]=="dm")
        carol.close()
        record("carol! 强制断开 TCP 连接")
        time.sleep(.2)
        alice.send({"type":"list"})
        alice.until("users")
        alice.send({"type":"room","text":"@Agent 提取待办"})
        tool=bob.until("tool_call")
        bob.until("message",lambda o:o["message"]["sender"]=="Agent")
        alice.send({"type":"search","room":"lobby","query":"负责"})
        alice.until("search")
        record(f'DB audit: {dict(server.db.execute("SELECT id,tool,result FROM tool_calls WHERE id=?",(tool["id"],)).fetchone())}')
        for peer in (alice,bob):
            peer.close()
        server.stop()
        worker.join(timeout=2)
        server.db.close()
    (folder/"actual_run.json").write_text(json.dumps(EVENTS,ensure_ascii=False,indent=2),encoding="utf-8")
