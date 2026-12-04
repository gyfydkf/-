"""Email verification and background delivery for offline lobby mentions."""
import hashlib
import os
import re
import secrets
import smtplib
import ssl
import threading
import time
from dataclasses import dataclass
from email.message import EmailMessage

EMAIL = re.compile(
    r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}"
)
MENTION = re.compile(r"(?<![A-Za-z0-9_.%+@-])@([A-Za-z0-9_]{3,24})(?![A-Za-z0-9_])")
CODE_LIFETIME = 10 * 60
CODE_COOLDOWN = 60
CODE_ATTEMPTS = 5

SCHEMA = """
CREATE TABLE IF NOT EXISTS account_email (
    actor TEXT PRIMARY KEY, email TEXT NOT NULL DEFAULT '',
    verified INTEGER NOT NULL DEFAULT 0, mention_alerts INTEGER NOT NULL DEFAULT 0,
    code_hash TEXT, code_expires REAL NOT NULL DEFAULT 0,
    code_sent_at REAL NOT NULL DEFAULT 0, code_attempts INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS email_outbox (
    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, actor TEXT NOT NULL, address TEXT NOT NULL,
    message_id INTEGER, payload TEXT NOT NULL, code_hash TEXT,
    state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
    next_at REAL NOT NULL, lease_until REAL NOT NULL DEFAULT 0,
    UNIQUE(kind, actor, message_id)
);
CREATE INDEX IF NOT EXISTS email_outbox_due ON email_outbox(state,next_at);
"""


def normalize_email(value):
    if not isinstance(value, str):
        raise ValueError("邮箱格式无效")
    address = value.strip()
    if not address:
        return ""
    if len(address) > 254 or not EMAIL.fullmatch(address):
        raise ValueError("请输入有效的邮箱地址")
    local, domain = address.rsplit("@", 1)
    if len(local) > 64 or local.startswith(".") or local.endswith(".") or ".." in local:
        raise ValueError("请输入有效的邮箱地址")
    return local + "@" + domain.lower()


def code_digest(code):
    return hashlib.sha256(code.encode("ascii")).hexdigest()


@dataclass(frozen=True)
class SMTPSettings:
    host: str
    port: int
    mode: str
    sender: str
    username: str
    password: str

    @classmethod
    def from_environment(cls):
        host = os.getenv("CHAT_SMTP_HOST", "").strip()
        sender = os.getenv("CHAT_SMTP_FROM", "").strip()
        if not host or not sender:
            return None
        mode = os.getenv("CHAT_SMTP_MODE", "starttls").strip().lower()
        default_ports = {"ssl": 465, "starttls": 587, "plain": 25}
        if mode not in default_ports:
            raise ValueError("CHAT_SMTP_MODE must be ssl, starttls or plain")
        port = int(os.getenv("CHAT_SMTP_PORT", str(default_ports[mode])))
        if not 1 <= port <= 65535:
            raise ValueError("invalid CHAT_SMTP_PORT")
        username = os.getenv("CHAT_SMTP_USERNAME", "").strip()
        password = os.getenv("CHAT_SMTP_PASSWORD", "")
        if bool(username) != bool(password):
            raise ValueError("configure both SMTP credentials")
        return cls(host, port, mode, normalize_email(sender), username, password)

    def send(self, job):
        message = EmailMessage()
        message["From"] = self.sender
        message["To"] = job["address"]
        message["Subject"] = "LinkRoom 邮箱验证码" if job["kind"] == "verify" else "LinkRoom 有一条 @ 提醒"
        message["Message-ID"] = f'<linkroom-{job["id"]}@{self.sender.rsplit("@", 1)[1]}>'
        if job["kind"] == "verify":
            message.set_content(f'你的 LinkRoom 邮箱验证码是 {job["payload"]}。验证码 10 分钟内有效。')
        else:
            message.set_content(
                f'{job["payload"]} 在 LinkRoom 聊天大厅提到了 @{job["actor"]}。'
                f'\n登录聊天室后可查看消息 #{job["message_id"]}。'
            )
        options = {"timeout": 10}
        if self.host in ("127.0.0.1", "::1", "localhost"):
            options["local_hostname"] = "localhost"
        if self.mode == "ssl":
            client = smtplib.SMTP_SSL(self.host, self.port, context=ssl.create_default_context(), **options)
        else:
            client = smtplib.SMTP(self.host, self.port, **options)
        try:
            if self.mode == "starttls":
                client.starttls(context=ssl.create_default_context())
            if self.username:
                client.login(self.username, self.password)
            client.send_message(message)
        finally:
            try:
                client.quit()
            except (OSError, smtplib.SMTPException):
                client.close()


class EmailNotifications:
    def __init__(self, db, lock, stopped):
        self.db, self.lock, self.stopped = db, lock, stopped
        self.worker = None
        try:
            self.settings = SMTPSettings.from_environment()
        except ValueError:
            self.settings = None
            print("SMTP unavailable: invalid configuration", flush=True)
        with self.lock, self.db:
            self.db.executescript(SCHEMA)

    def start(self):
        if self.settings:
            self.worker = threading.Thread(target=self.run, daemon=True)
            self.worker.start()

    def join(self):
        if self.worker:
            self.worker.join(timeout=1)

    def profile(self, actor):
        with self.lock:
            return self.db.execute("SELECT * FROM account_email WHERE actor=?", (actor,)).fetchone()

    def status(self, actor):
        row = self.profile(actor)
        return {
            "type": "account_settings", "email": row["email"] if row else "",
            "email_verified": bool(row and row["verified"]),
            "mention_alerts": bool(row and row["mention_alerts"]),
            "verification_pending": bool(row and row["code_hash"] and row["code_expires"] > time.time()),
            "smtp_configured": self.settings is not None,
        }

    def update_address(self, actor, value):
        address = normalize_email(value)
        with self.lock, self.db:
            row = self.profile(actor)
            if not row or address != row["email"]:
                self.db.execute("""
                    INSERT INTO account_email(actor,email) VALUES (?,?)
                    ON CONFLICT(actor) DO UPDATE SET email=excluded.email, verified=0,
                        mention_alerts=0, code_hash=NULL, code_expires=0, code_attempts=0
                """, (actor, address))
        return self.status(actor)

    def request_code(self, actor):
        if not self.settings:
            raise ValueError("服务端尚未配置 SMTP")
        now = time.time()
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.profile(actor)
            if not row or not row["email"]:
                raise ValueError("请先保存邮箱")
            if row["verified"]:
                raise ValueError("这个邮箱已验证")
            if now - row["code_sent_at"] < CODE_COOLDOWN:
                raise ValueError("请等待 60 秒后再发送验证码")
            code = f"{secrets.randbelow(1000000):06d}"
            digest = code_digest(code)
            self.db.execute("""
                UPDATE account_email SET code_hash=?, code_expires=?, code_sent_at=?, code_attempts=?
                WHERE actor=?
            """, (digest, now + CODE_LIFETIME, now, CODE_ATTEMPTS, actor))
            self.db.execute("""
                INSERT INTO email_outbox(kind,actor,address,payload,code_hash,next_at)
                VALUES ('verify',?,?,?,?,?)
            """, (actor, row["email"], code, digest, now))
        return {**self.status(actor), "notice": "验证码已加入发送队列，请查收邮箱。"}

    def verify_code(self, actor, code):
        if not isinstance(code, str) or re.fullmatch(r"[0-9]{6}", code) is None:
            raise ValueError("请输入 6 位验证码")
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.profile(actor)
            if not row or not row["code_hash"] or row["code_expires"] <= time.time() or not row["code_attempts"]:
                raise ValueError("验证码已失效，请重新发送")
            matched = secrets.compare_digest(row["code_hash"], code_digest(code))
            if matched:
                self.db.execute("""
                    UPDATE account_email SET verified=1,code_hash=NULL,code_expires=0,code_attempts=0 WHERE actor=?
                """, (actor,))
            else:
                self.db.execute("UPDATE account_email SET code_attempts=code_attempts-1 WHERE actor=?", (actor,))
        if not matched:
            raise ValueError("验证码不正确，剩余 " + str(row["code_attempts"] - 1) + " 次")
        return {**self.status(actor), "notice": "邮箱已验证。"}

    def set_alerts(self, actor, enabled):
        if type(enabled) is not bool:
            raise ValueError("邮件提醒设置无效")
        with self.lock, self.db:
            if enabled:
                row = self.profile(actor)
                if not row or not row["verified"] or not self.settings:
                    raise ValueError("请先验证邮箱并确认 SMTP 已启用")
            self.db.execute("UPDATE account_email SET mention_alerts=? WHERE actor=?", (enabled, actor))
        return {**self.status(actor), "notice": "提醒设置已保存。"}

    def queue_mentions(self, message, online):
        """Enqueue in the same transaction as the lobby message."""
        if not self.settings:
            return
        names = sorted({match.group(1) for match in MENTION.finditer(message["text"])
                        if match.group(1) != message["sender"] and match.group(1).lower() != "agent"
                        and match.group(1) not in online})
        if not names:
            return
        placeholders = ",".join("?" for _ in names)
        self.db.execute(f"""
            INSERT OR IGNORE INTO email_outbox(kind,actor,address,message_id,payload,next_at)
            SELECT 'mention',actor,email,?,?,? FROM account_email
            WHERE verified=1 AND mention_alerts=1 AND actor IN ({placeholders})
        """, (message["id"], message["sender"], time.time(), *names))

    def claim(self):
        now = time.time()
        with self.lock, self.db:
            row = self.db.execute("""
                SELECT * FROM email_outbox WHERE state='pending' AND next_at<=? AND lease_until<=?
                ORDER BY next_at,id LIMIT 1
            """, (now, now)).fetchone()
            if row:
                lease = now + 60
                count = self.db.execute("""
                    UPDATE email_outbox SET lease_until=? WHERE id=? AND state='pending' AND lease_until<=?
                """, (lease, row["id"], now)).rowcount
                if count:
                    return {**dict(row), "lease_until": lease}
        return None

    def eligible(self, job):
        with self.lock:
            row = self.profile(job["actor"])
            if not row or row["email"] != job["address"]:
                return False
            if job["kind"] == "verify":
                return row["code_hash"] == job["code_hash"] and row["code_expires"] > time.time()
            seen = self.db.execute("""
                SELECT through_id FROM read_positions WHERE actor=? AND room='lobby' AND peer=''
            """, (job["actor"],)).fetchone()
            return row["verified"] and row["mention_alerts"] and (not seen or seen["through_id"] < job["message_id"])

    def finish(self, job, state):
        attempts = job["attempts"] + 1
        if state == "pending" and attempts >= 3:
            state = "failed"
        delay = 30 * 2 ** (attempts - 1)
        with self.lock:
            if self.stopped.is_set():
                return
            with self.db:
                self.db.execute("""
                    UPDATE email_outbox SET state=?,attempts=?,next_at=?,lease_until=0,
                        payload=CASE WHEN ?='pending' THEN payload ELSE '' END,
                        code_hash=CASE WHEN ?='pending' THEN code_hash ELSE NULL END
                    WHERE id=? AND lease_until=?
                """, (state, attempts, time.time() + delay, state, state, job["id"], job["lease_until"]))

    def run(self):
        while not self.stopped.wait(0.5):
            try:
                job = self.claim()
                if not job:
                    continue
                state = "skipped"
                if self.eligible(job):
                    try:
                        self.settings.send(job)
                        state = "sent"
                    except (OSError, smtplib.SMTPException) as error:
                        print(f"SMTP unavailable: {type(error).__name__}", flush=True)
                        state = "pending"
                self.finish(job, state)
            except Exception as error:
                print(f"SMTP outbox unavailable: {type(error).__name__}", flush=True)
