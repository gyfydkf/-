"""Interactive terminal client for the JSON-lines chat protocol."""
import argparse
import json
import socket
import threading
import time


def display(obj):
    kind=obj.get("type")
    if kind=="message":
        m=obj["message"]
        context="群聊" if m["room"]=="lobby" else f'私聊 {m["sender"]} → {m["target"]}'
        tag=" [离线消息]" if obj.get("offline") else ""
        author = "Agent" if m.get("is_agent") else m["sender"]
        print(f'[{m["time"]}] [{context}] {author}: {m["text"]}{tag}',flush=True)
    elif kind=="tool_call":
        print(f'[工具调用 #{obj["id"]}] {obj["tool"]} {obj["args"]} → {obj["result"]}',flush=True)
    elif kind in ("history","search"):
        print(f'[{kind}] {len(obj["messages"])} 条记录',flush=True)
        for row in obj["messages"]:
            author = "Agent" if row.get("is_agent") else row["sender"]
            print(f'  #{row["id"]} {author}: {row["text"]}',flush=True)
    elif kind=="users":
        print("在线用户："+", ".join(obj["users"]),flush=True)
    elif kind=="presence":
        print(f'{obj["name"]} 已'+("上线" if obj["online"] else "离线"),flush=True)
    elif kind=="error":
        print("错误："+obj["error"],flush=True)
    elif kind=="pong":
        print("网络往返延迟：%.1f ms"%((time.time()-obj["sent"])*1000),flush=True)


def main():
    p=argparse.ArgumentParser(description="Smart Chat terminal client")
    p.add_argument("--host",default="127.0.0.1")
    p.add_argument("--port",type=int,default=8765)
    p.add_argument("--name",required=True)
    p.add_argument("--password",required=True)
    p.add_argument("--register",action="store_true")
    a=p.parse_args()
    s=socket.create_connection((a.host,a.port),timeout=10)
    s.settimeout(None)
    lock=threading.Lock()
    stream=s.makefile("rb")

    def send(obj):
        with lock:
            s.sendall((json.dumps(obj,ensure_ascii=False)+"\n").encode())

    send({"type":"register" if a.register else "login","name":a.name,"password":a.password})
    first=json.loads(stream.readline())
    if first["type"]!="auth_ok":
        raise SystemExit(first.get("error","认证失败"))
    print("已登录："+a.name,flush=True)

    def reader():
        try:
            for line in stream:
                display(json.loads(line))
        except (OSError,ValueError):
            pass
        print("连接结束",flush=True)

    threading.Thread(target=reader,daemon=True).start()
    print("输入消息发送群聊；/dm 用户 消息、/users、/history、/search 关键词、/ping、/quit",flush=True)
    try:
        while True:
            line=input()
            if line=="/quit":
                break
            if line=="/users":
                send({"type":"list"})
            elif line=="/history":
                send({"type":"history","room":"lobby"})
            elif line=="/ping":
                send({"type":"ping","sent":time.time()})
            elif line.startswith("/search "):
                send({"type":"search","room":"lobby","query":line[8:]})
            elif line.startswith("/dm "):
                pieces=line.split(" ",2)
                if len(pieces)==3:
                    send({"type":"dm","to":pieces[1],"text":pieces[2]})
                else:
                    print("用法：/dm 用户 消息")
            elif line.strip():
                send({"type":"room","text":line})
    except (KeyboardInterrupt,EOFError,BrokenPipeError):
        pass
    finally:
        s.close()


if __name__=="__main__":
    main()
