"""Chunked attachments for the TCP JSON Lines protocol."""
import base64
import binascii
import re
import secrets
import tempfile
import unicodedata

MAX_ATTACHMENT_BYTES = 8 * 1024 * 1024
ATTACHMENT_CHUNK_BYTES = 32 * 1024
UPLOAD_TYPES = ("file_begin", "file_chunk", "file_finish", "file_abort")


def attachment_name(value):
    if not isinstance(value, str):
        raise ValueError("无效的文件名")
    name = value.replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(char for char in name if not unicodedata.category(char).startswith("C")).strip(" .")
    if not name:
        raise ValueError("无效的文件名")
    return name[:180]


def image_type(content):
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if content.startswith(b"RIFF") and content[8:12] == b"WEBP":
        return "image/webp"
    return "application/octet-stream"


class FileUpload:
    def __init__(self, room, peer, name, size, upload_id=None):
        self.name = attachment_name(name)
        if type(size) is not int or not 1 <= size <= MAX_ATTACHMENT_BYTES:
            raise ValueError("请选择一个不超过 8 MB 的非空文件")
        if upload_id is not None and (not isinstance(upload_id, str) or not re.fullmatch(r"[a-f0-9]{24}", upload_id)):
            raise ValueError("附件上传编号无效")
        self.id = upload_id or secrets.token_hex(12)
        self.room = room
        self.peer = peer
        self.size = size
        self.received = 0
        self.stream = tempfile.SpooledTemporaryFile(max_size=512 * 1024, mode="w+b")

    def accept(self, offset, encoded):
        if type(offset) is not int or offset != self.received or not isinstance(encoded, str):
            raise ValueError("附件分块位置无效")
        try:
            chunk = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            raise ValueError("附件分块内容无效") from None
        if not 0 < len(chunk) <= ATTACHMENT_CHUNK_BYTES or self.received + len(chunk) > self.size:
            raise ValueError("附件分块大小无效")
        self.stream.write(chunk)
        self.received += len(chunk)
        return self.received

    def finish(self):
        if self.received != self.size:
            raise ValueError("附件尚未传完")
        self.stream.seek(0)
        data = self.stream.read()
        return data, {"name": self.name, "size": self.size, "content_type": image_type(data)}

    def close(self):
        self.stream.close()
