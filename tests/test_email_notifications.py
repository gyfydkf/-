"""Real HTTP, TCP and local SMTP coverage for account email notifications."""
import queue
import re
import socketserver
import threading
import time
import unittest
from email import policy
from email.parser import BytesParser
from unittest.mock import patch

import test_web


class SMTPReceiver(socketserver.StreamRequestHandler):
    def reply(self, text):
        self.wfile.write(text.encode("ascii") + b"\r\n")

    def handle(self):
        self.reply("220 test inbox")
        for line in self.rfile:
            command = line.split(maxsplit=1)[0].upper()
            if command == b"DATA":
                self.reply("354 End with dot")
                payload = []
                for part in self.rfile:
                    if part == b".\r\n":
                        break
                    payload.append(part[1:] if part.startswith(b"..") else part)
                self.server.received.put(BytesParser(policy=policy.default).parsebytes(b"".join(payload)))
                self.reply("250 Message accepted")
            elif command == b"QUIT":
                self.reply("221 Closing connection")
                return
            else:
                self.reply("250 OK")


class EmailFlow(unittest.TestCase):
    def setUp(self):
        self.inbox = socketserver.ThreadingTCPServer(("127.0.0.1", 0), SMTPReceiver)
        self.inbox.daemon_threads = True
        self.inbox.received = queue.Queue()
        self.inbox_worker = threading.Thread(target=self.inbox.serve_forever, daemon=True)
        self.inbox_worker.start()
        self.addCleanup(self.inbox.server_close)
        self.addCleanup(self.inbox.shutdown)
        self.flow = test_web.WebFlow()
        with patch.dict("os.environ", {
            "CHAT_SMTP_HOST": "127.0.0.1",
            "CHAT_SMTP_PORT": str(self.inbox.server_address[1]),
            "CHAT_SMTP_MODE": "plain",
            "CHAT_SMTP_FROM": "linkroom@example.test",
            "CHAT_SMTP_USERNAME": "",
            "CHAT_SMTP_PASSWORD": "",
        }):
            self.flow.setUp()
        self.addCleanup(self.flow.tearDown)

    def auth(self, name, kind="register"):
        return self.flow.post("/api/auth", {"type": kind, "name": name, "password": "strongpass123"})["token"]

    def request(self, token, kind, reply="account_settings", **fields):
        return self.flow.collab_request(token, kind, reply, **fields)

    def logout(self, token, name):
        self.flow.post("/api/logout", {}, token)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            with self.flow.chat.lock:
                if name not in self.flow.chat.online:
                    return
            time.sleep(0.02)
        self.fail(f"{name} did not go offline")

    def test_verified_account_can_opt_in_to_one_mail_per_offline_mention(self):
        alice, bob = [self.auth(name) for name in ("alice", "bob")]
        self.request(bob, "set_mention_alerts", "error", enabled=True)
        self.request(bob, "set_account_email", "error", email="bob@example.test\nBcc: other@example.test")
        saved = self.request(bob, "set_account_email", email="bob@example.test")
        self.assertFalse(saved["mention_alerts"])
        self.assertFalse(saved["email_verified"])
        self.assertEqual(self.request(alice, "account_settings")["email"], "")

        requested = self.request(bob, "request_email_code")
        self.assertTrue(requested["verification_pending"])
        verification = self.inbox.received.get(timeout=4)
        self.assertEqual(verification["To"].addresses[0].addr_spec, "bob@example.test")
        code = re.search(r"[0-9]{6}", verification.get_content())[0]
        self.request(bob, "request_email_code", "error")
        error = self.request(bob, "verify_email", "error", code="000000" if code != "000000" else "111111")
        self.assertIn("剩余 4 次", error["error"])
        self.assertTrue(self.request(bob, "verify_email", code=code)["email_verified"])
        self.assertTrue(self.request(bob, "set_mention_alerts", enabled=True)["mention_alerts"])

        online = self.request(alice, "room", "sent", text="@bob 在线时照常发消息")["id"]
        self.logout(bob, "bob")
        names = self.request(alice, "mention_users", "mention_users")["users"]
        self.assertEqual(names, ["bob"])
        false_mention = self.request(alice, "room", "sent", text="邮箱样例 test@bob.example")["id"]
        dm = self.request(alice, "dm", "sent", to="bob", text="@bob 私聊不触发大厅提醒")["id"]
        offline = self.request(alice, "room", "sent", text="@bob @bob 大厅正文测试")["id"]
        notice = self.inbox.received.get(timeout=4)
        self.assertEqual(notice["To"].addresses[0].addr_spec, "bob@example.test")
        self.assertIn(f"#{offline}", notice.get_content())
        self.assertNotIn("大厅正文测试", notice.get_content())
        with self.flow.chat.lock:
            queued = self.flow.chat.db.execute(
                "SELECT message_id FROM email_outbox WHERE kind='mention' ORDER BY id"
            ).fetchall()
        self.assertEqual([row["message_id"] for row in queued], [offline])
        self.assertNotIn(offline, (online, false_mention, dm))
        self.assertTrue(self.inbox.received.empty())

        bob = self.auth("bob", "login")
        self.assertTrue(self.request(bob, "account_settings")["mention_alerts"])
        self.assertFalse(self.request(bob, "set_mention_alerts", enabled=False)["mention_alerts"])
        self.logout(bob, "bob")
        self.request(alice, "room", "sent", text="@bob 已关闭提醒")
        with self.flow.chat.lock:
            self.assertEqual(self.flow.chat.db.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE kind='mention'"
            ).fetchone()[0], 1)

        bob = self.auth("bob", "login")
        changed = self.request(bob, "set_account_email", email="new@example.test")
        self.assertFalse(changed["email_verified"])
        self.assertFalse(changed["mention_alerts"])


if __name__ == "__main__":
    unittest.main()
