# 基于 TCP Socket 与 AI Agent 的智能聊天室

这是计算机网络课程设计项目。浏览器负责交互，本机 Python HTTP 桥接层把每个网页账号连接到真实 TCP Socket 聊天服务器；服务端使用 JSON Lines 协议和 SQLite 持久化消息、账号、离线队列与工具调用记录。运行只需 Python 3.10+ 标准库。

## 快速启动

Windows 双击 `启动网页版.bat`，或在项目目录执行：

```powershell
python web_app.py
```

浏览器打开 `http://127.0.0.1:8766/`。保持启动窗口运行；在三个独立浏览器标签页分别登录 Alice、Bob、Carol。新账号从登录页底部的「注册」进入，用户名为 3–24 位英文字母、数字或下划线，密码至少 8 位。左侧切换大厅或在线成员私聊，点右下角 ✦ 可以单独向 Agent 提问，提问和回复只显示给自己。在大厅或私聊的聊天框发送 `@Agent` 提问时，当前会话成员都能看到提问和回复。Agent 的回复用 Markdown 排版。右上角「清空记录」会清空当前账号在此会话中看到的旧消息，刷新后仍生效。「原理」可播放消息经过浏览器、HTTP 桥接和 TCP 服务端的流程。

首次运行会在本地创建 `chat.db`。数据库包含账号散列和聊天记录，已被 `.gitignore` 排除，不应上传到 GitHub。网页只监听 `127.0.0.1`；不要把这个教学示例直接部署到公网。浏览器连续 60 秒没有请求时，会话会自动结束；短暂的轮询错误会自动重试。刷新同一标签页会恢复该标签页的登录。

## 断线续接与定时总结

网页按账号和会话保存已读位置。掉线重连或重新登录后，大厅和私聊按消息 ID 补齐增量，显示未读数量并定位第一条未读。滚动到会话末尾后记录最新已读位置。

在当前大厅或私聊点击「定时总结」，选一个间隔后保存。录制验收可以选 30 秒。总结从启用时开始，包含每个周期内新增的消息，并可以点每项末尾的「查看消息」跳到对应消息。会话成员都能看到总结，计划由创建者修改或关闭。没有新聊天内容的周期会跳过；关闭服务后，计划会在下次启动时恢复检查。

演示顺序可以用 Alice 设置大厅的 30 秒计划，Bob 暂时掉线，Alice 和 Carol 发几条分工消息。Bob 重新进入大厅后，先看未读定位，再打开定时总结的来源消息。

## 账号设置与离线 @ 邮件提醒

登录后点右上角「设置」，填写并保存选填邮箱。发送验证码、验证邮箱后，可开启「离线时收到 @ 邮件提醒」。换绑邮箱后需要重新验证。大厅输入 `@` 可选 Agent 或其他账号，列表包含离线成员。被 @ 时若账号离线且开关开启，服务端会用 SMTP 发送提醒，邮件提供消息编号。

发信参数只在服务器的 PowerShell 窗口配置。验收可使用监听本机 1025 端口的测试收件箱。

```powershell
$env:CHAT_SMTP_HOST = '127.0.0.1'
$env:CHAT_SMTP_PORT = '1025'
$env:CHAT_SMTP_MODE = 'plain'
$env:CHAT_SMTP_FROM = 'linkroom@example.test'
python web_app.py
```

接真实 SMTP 时，按服务商的设置填写主机、端口和发信地址。TLS 直连用 `CHAT_SMTP_MODE=ssl`，显式升级用 `starttls`。如果服务商要求认证，在运行服务的窗口设置 `CHAT_SMTP_USERNAME` 和 `CHAT_SMTP_PASSWORD`。邮箱验证码和提醒都从服务端队列异步发送。可运行 `python -m unittest discover -s tests -p test_email_notifications.py -v` 验证整条链路。

## 可选模型 API

没有 API 时，Agent 仍会真实读取授权会话记录并留下工具日志，以“基于聊天原文”方式提取摘要或待办。配置兼容 Chat Completions 的模型后，先执行真实工具，再把授权记录发送给模型。私聊中的 Agent 只读取发起者与当前对象之间的记录。用聊天框邀请 Agent 时，工具事件与回复可由会话成员查看。通过 ✦ 单独提问时，工具事件与回复只发送给发起者。模型失败会自动回退到原文提取。

在启动网页版的同一个 PowerShell 窗口设置环境变量，再运行 `python web_app.py`：

```powershell
$env:CHAT_MODEL_URL = 'https://your-provider.example/v1/chat/completions'
$env:CHAT_MODEL_NAME = 'your-model-name'
$env:CHAT_MODEL_API_KEY = 'your-api-key'
python web_app.py
```

环境变量只在该 PowerShell 会话有效。不要把真实 Key 放进仓库或截图。`模型接口配置示例.env` 只是无密钥说明文件，程序不会自动读取。

## 课程验收步骤

1. 三个浏览器标签页分别登录，确认在线成员列表。
2. Alice 在大厅发消息，确认 Bob 和 Carol 都收到；Alice 向 Bob 私聊，确认 Carol 无权查看。
3. 在大厅发两条含任务的信息，再发 `@Agent 提取待办`；查看 Agent 回复和 `read_chat_history` 工具事件。工具调用也写入 SQLite 的 `tool_calls` 表。
4. 自动化网络验收：`python -m unittest discover -s tests -v`。测试覆盖真实 TCP 多客户端、消息边界、权限、离线消息和网页桥接。
5. 异常断线的可复现演示：`python demo.py`，或双击 `运行验收演示.bat`。脚本运行真实 TCP 三客户端并更新 `assets/actual_run.json`。

关闭网页版标签页约一分钟后，其他在线成员会看到该用户下线。课堂上如果要展示原生 TCP 客户端异常断线后的即时清理，使用第 5 步。说明文档、PPT、PDF、运行录屏和截图放在本目录作为课程提交材料；这些材料来自早期桌面客户端演示，网页版为当前推荐入口。

## 代码结构

```text
web_app.py          浏览器 HTTP 桥接、会话管理
web/                HTML、CSS、JavaScript 前端
src/server.py       TCP 服务端、鉴权、消息存储、Agent 工具
src/client.py       命令行 TCP 客户端（协议与异常断线演示用）
src/gui.py          早期 Tkinter 客户端（课程过程留档）
tests/              TCP 与网页端到端验收测试
demo.py             三客户端真实 TCP 演示与事件记录
assets/             课程演示截图及实际运行记录
```

协议采用 UTF-8 JSON Lines，每条请求以换行结束，首条为 `register` 或 `login`。消息类型包括 `room`、`dm`、`history`、`search`、`clear_history`、`list`、`ping`、`agent`；服务端异步事件包括 `message`、`presence`、`tool_call`。每帧最大 65536 字节，消息正文最多 2000 字符。
