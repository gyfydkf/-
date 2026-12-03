"""Attachment upload, framing and access-control coverage over the real bridge."""
import base64
import json
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest.mock import patch

import test_web
from attachments import ATTACHMENT_CHUNK_BYTES, MAX_ATTACHMENT_BYTES
from test_system import Peer

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a9HsAAAAASUVORK5CYII="
)


class Attachments(unittest.TestCase):
    def setUp(self):
        self.flow = test_web.WebFlow()
        with patch.dict("os.environ", {"CHAT_MODEL_API_KEY": "", "CHAT_SMTP_HOST": ""}):
            self.flow.setUp()
        self.addCleanup(self.flow.tearDown)

    def auth(self, name, kind="register"):
        return self.flow.post("/api/auth", {"type": kind, "name": name, "password": "strongpass123"})["token"]

    def upload(self, token, room, name, content, peer=""):
        request = urllib.request.Request(
            self.flow.url + "/api/attachment", data=content,
            headers={"Content-Type": "application/octet-stream", "X-Session": token,
                     "X-Room": room, "X-Peer": peer, "X-File-Name": urllib.parse.quote(name)},
        )
        with urllib.request.urlopen(request, timeout=8) as response:
            return json.load(response)["id"]

    def download(self, token, id, room, peer=""):
        query = urllib.parse.urlencode({"id": id, "room": room, "peer": peer})
        return urllib.request.urlopen(
            urllib.request.Request(self.flow.url + "/api/attachment?" + query, headers={"X-Session": token}),
            timeout=8,
        )

    def denied(self, token, id, room, peer="", code=404):
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.download(token, id, room, peer)
        self.assertEqual(error.exception.code, code)
        error.exception.close()

    def test_chunked_private_file_and_lobby_image(self):
        alice, bob, carol = (self.auth(name) for name in ("alice", "bob", "carol"))
        self.flow.post("/api/logout", {}, bob)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            with self.flow.chat.lock:
                if "bob" not in self.flow.chat.online:
                    break
            time.sleep(0.02)
        else:
            self.fail("Bob did not disconnect")

        content = bytes(range(256)) * 400
        self.assertGreater(len(content), ATTACHMENT_CHUNK_BYTES * 2)
        id = self.upload(alice, "dm", "../实验材料.zip", content, "bob")
        self.denied(carol, id, "dm", "alice")
        self.denied(carol, id, "lobby")
        self.denied("", id, "dm", "alice", code=401)
        bob = self.auth("bob", "login")
        deadline = time.monotonic() + 5
        received = []
        while time.monotonic() < deadline and not received:
            received = [event for event in self.flow.events(bob)
                        if event["type"] == "message" and event["message"]["id"] == id]
        self.assertTrue(received and received[0]["offline"])
        meta = json.loads(received[0]["message"]["attachment"])
        self.assertEqual(meta, {"name": "实验材料.zip", "size": len(content),
                                "content_type": "application/octet-stream"})
        with self.download(bob, id, "dm", "alice") as response:
            self.assertEqual(response.read(), content)
            self.assertEqual(response.headers.get_content_type(), "application/octet-stream")
            self.assertIn("filename*=UTF-8''", response.headers["Content-Disposition"])

        self.flow.collab_request(bob, "clear_history", "history_cleared", room="dm", peer="alice")
        self.denied(bob, id, "dm", "alice")
        with self.download(alice, id, "dm", "bob") as response:
            self.assertEqual(response.read(), content)

        image_id = self.upload(alice, "lobby", "示意图.png", PNG)
        with self.download(carol, image_id, "lobby") as response:
            self.assertEqual(response.headers.get_content_type(), "image/png")
            self.assertEqual(response.read(), PNG)
        other = self.upload(alice, "lobby", "伪装图片.png", b"<svg xmlns='http://www.w3.org/2000/svg'></svg>")
        with self.download(carol, other, "lobby") as response:
            self.assertEqual(response.headers.get_content_type(), "application/octet-stream")

    def test_aborted_incomplete_upload_does_not_publish(self):
        tcp = Peer(self.flow.chat.port)
        self.addCleanup(tcp.close)
        tcp.send(type="register", name="alice", password="strongpass123")
        tcp.receive("auth_ok")
        tcp.send(type="file_begin", name="overflow.bin", size=MAX_ATTACHMENT_BYTES + 1, room="lobby")
        tcp.receive("error")
        tcp.send(type="file_begin", name="incomplete.bin", size=5, room="lobby")
        upload_id = tcp.receive("file_ready")["upload_id"]
        tcp.send(type="file_chunk", upload_id=upload_id, offset=3, content="QQ==")
        tcp.receive("error")
        tcp.send(type="file_chunk", upload_id=upload_id, offset=0, content="QQ==")
        self.assertEqual(tcp.receive("file_chunk_ack")["received"], 1)
        tcp.send(type="file_finish", upload_id=upload_id)
        self.assertIn("尚未传完", tcp.receive("error")["error"])
        tcp.send(type="file_abort", upload_id=upload_id)
        tcp.receive("file_aborted")
        tcp.send(type="history", room="lobby")
        self.assertEqual(tcp.receive("history")["messages"], [])
        tcp.send(type="file_begin", name="complete.bin", size=1, room="lobby")
        finished = tcp.receive("file_ready")["upload_id"]
        tcp.send(type="file_chunk", upload_id=finished, offset=0, content="Qg==")
        tcp.receive("file_chunk_ack")
        tcp.send(type="file_finish", upload_id=finished)
        self.assertIn("id", tcp.receive("sent"))


if __name__ == "__main__":
    unittest.main()
