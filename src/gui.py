"""Tkinter graphical chat client; uses only Python's standard library."""
import json
import queue
import socket
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk


class ChatUI:
    def __init__(self):
        self.root=tk.Tk()
        self.root.title("智能聊天室")
        self.root.geometry("850x620")
        self.sock=None
        self.send_lock=threading.Lock()
        self.events=queue.Queue()
        self.name=""
        self.peer=""
        self.build_login()
        self.root.after(100,self.drain)

    def build_login(self):
        self.frame=ttk.Frame(self.root,padding=24)
        self.frame.pack(expand=True)
        ttk.Label(self.frame,text="TCP 智能聊天室",font=("Sans",18,"bold")).grid(row=0,column=0,columnspan=2,pady=20)
        self.fields={}
        for i,(label,default) in enumerate((("服务器地址","127.0.0.1"),("端口","8765"),("用户名",""),("密码","")),1):
            ttk.Label(self.frame,text=label).grid(row=i,column=0,padx=8,pady=8)
            item=ttk.Entry(self.frame,width=30,show="*" if label=="密码" else "")
            item.insert(0,default)
            item.grid(row=i,column=1,padx=8,pady=8)
            self.fields[label]=item
        ttk.Button(self.frame,text="登录",command=lambda:self.connect("login")).grid(row=5,column=0,pady=15)
        ttk.Button(self.frame,text="注册并登录",command=lambda:self.connect("register")).grid(row=5,column=1,pady=15)

    def connect(self,kind):
        try:
            sock=socket.create_connection((self.fields["服务器地址"].get(),int(self.fields["端口"].get())),timeout=5)
            name=self.fields["用户名"].get()
            self.sock=sock
            self.stream=sock.makefile("rb")
            self.send({"type":kind,"name":name,"password":self.fields["密码"].get()})
            first=json.loads(self.stream.readline())
            if first["type"]!="auth_ok":
                raise ValueError(first.get("error","认证失败"))
            self.name=name
            self.frame.destroy()
            self.build_chat()
            sock.settimeout(None)
            threading.Thread(target=self.receive,daemon=True).start()
            self.send({"type":"list"})
            self.send({"type":"history","room":"lobby","limit":20})
        except (OSError,ValueError,KeyError) as exc:
            messagebox.showerror("连接失败",str(exc))
            if self.sock:
                self.sock.close()
            self.sock=None

    def build_chat(self):
        outer=ttk.Frame(self.root,padding=10)
        outer.pack(fill="both",expand=True)
        outer.columnconfigure(0,weight=1)
        outer.rowconfigure(1,weight=1)
        bar=ttk.Frame(outer)
        bar.grid(row=0,column=0,sticky="ew",pady=(0,8))
        ttk.Label(bar,text=f"当前用户：{self.name}    会话：大厅",font=("Sans",12,"bold")).pack(side="left")
        ttk.Button(bar,text="在线用户",command=lambda:self.send({"type":"list"})).pack(side="right")
        ttk.Button(bar,text="历史检索",command=self.search).pack(side="right",padx=5)
        ttk.Button(bar,text="测延迟",command=lambda:self.send({"type":"ping","sent":time.time()})).pack(side="right")
        area=ttk.Frame(outer)
        area.grid(row=1,column=0,sticky="nsew")
        area.columnconfigure(0,weight=1)
        area.rowconfigure(0,weight=1)
        self.log=tk.Text(area,state="disabled",wrap="word",font=("Sans",11),background="#fafafa")
        self.log.grid(row=0,column=0,sticky="nsew")
        scroll=ttk.Scrollbar(area,command=self.log.yview)
        scroll.grid(row=0,column=1,sticky="ns")
        self.log.configure(yscrollcommand=scroll.set)
        self.log.tag_configure("agent",foreground="#154e86")
        self.log.tag_configure("tool",foreground="#77531d")
        self.log.tag_configure("system",foreground="#666666")
        bottom=ttk.Frame(outer)
        bottom.grid(row=2,column=0,sticky="ew",pady=(9,0))
        ttk.Label(bottom,text="发送到").pack(side="left")
        self.target=ttk.Combobox(bottom,width=19,values=["大厅（群聊）"],state="readonly")
        self.target.set("大厅（群聊）")
        self.target.pack(side="left",padx=5)
        self.entry=ttk.Entry(bottom)
        self.entry.pack(side="left",expand=True,fill="x",padx=5)
        self.entry.bind("<Return>",lambda e:self.post())
        ttk.Button(bottom,text="发送",command=self.post).pack(side="left")
        ttk.Button(bottom,text="群聊摘要",command=lambda:self.send({"type":"room","text":"@Agent 请总结群聊"})).pack(side="left",padx=5)
        ttk.Button(bottom,text="提取待办",command=lambda:self.send({"type":"room","text":"@Agent 提取待办"})).pack(side="left")
        self.add("可在大厅 @Agent；私聊只向选中的用户发送。\n","system")

    def send(self,payload):
        if not self.sock:
            return
        try:
            with self.send_lock:
                self.sock.sendall((json.dumps(payload,ensure_ascii=False)+"\n").encode())
        except OSError as exc:
            self.events.put({"type":"error","error":str(exc)})

    def receive(self):
        try:
            for line in self.stream:
                self.events.put(json.loads(line))
        except (OSError,ValueError):
            pass
        self.events.put({"type":"error","error":"服务器连接已断开"})

    def post(self):
        text=self.entry.get().strip()
        if not text:
            return
        target=self.target.get()
        if target=="大厅（群聊）":
            self.send({"type":"room","text":text})
        else:
            self.send({"type":"dm","to":target,"text":text})
        self.entry.delete(0,"end")

    def add(self,text,tag=None):
        self.log.configure(state="normal")
        self.log.insert("end",text,tag)
        self.log.see("end")
        self.log.configure(state="disabled")

    def search(self):
        popup=tk.Toplevel(self.root)
        popup.title("搜索大厅聊天记录")
        field=ttk.Entry(popup,width=40)
        field.pack(padx=15,pady=12)
        ttk.Button(popup,text="搜索",command=lambda:(self.send({"type":"search","room":"lobby","query":field.get()}),popup.destroy())).pack(pady=10)

    def drain(self):
        try:
            while True:
                obj=self.events.get_nowait()
                kind=obj.get("type")
                if kind=="message":
                    msg=obj["message"]
                    author = "Agent" if msg.get("is_agent") else msg["sender"]
                    tag = "agent" if author == "Agent" else None
                    scope="大厅" if msg["room"]=="lobby" else f'{msg["sender"]}→{msg["target"]}'
                    self.add(f'[{scope}] {author}: {msg["text"]}\n',tag)
                elif kind=="users":
                    users=obj["users"]
                    self.target.configure(values=["大厅（群聊）"]+[n for n in users if n!=self.name])
                    self.add("在线："+", ".join(users)+"\n","system")
                elif kind=="presence":
                    self.add(obj["name"]+(" 上线\n" if obj["online"] else " 离线\n"),"system")
                    self.send({"type":"list"})
                elif kind in ("history","search"):
                    self.add(f'[{kind}] {len(obj["messages"])} 条\n',"system")
                    for msg in obj["messages"]:
                        author = "Agent" if msg.get("is_agent") else msg["sender"]
                        self.add(f'  {author}: {msg["text"]}\n')
                elif kind=="tool_call":
                    self.add(f'[真实工具调用 #{obj["id"]}] {obj["tool"]} → {obj["result"]}\n',"tool")
                elif kind=="pong":
                    self.add("往返延迟 %.1f ms\n"%((time.time()-obj["sent"])*1000),"system")
                elif kind=="error":
                    self.add("错误："+obj["error"]+"\n","system")
        except queue.Empty:
            pass
        self.root.after(100,self.drain)


if __name__=="__main__":
    ChatUI().root.mainloop()
