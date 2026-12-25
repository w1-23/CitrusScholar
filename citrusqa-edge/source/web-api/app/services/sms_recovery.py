"""SQLite-backed SMS limits, phone signup verification and password recovery."""
from dataclasses import dataclass
from hmac import digest
from ipaddress import ip_address
import logging
import re
import secrets
import time

from ..errors import ApiError
from .sms_provider import AliyunSms, EXPIRES_IN, RETRY_AFTER, unavailable

_LOG = logging.getLogger(__name__)
SCHEMA = """
CREATE TABLE IF NOT EXISTS sms_recovery_limits(bucket TEXT NOT NULL, at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS sms_recovery_limits_bucket ON sms_recovery_limits(bucket,at);
CREATE INDEX IF NOT EXISTS sms_recovery_limits_time ON sms_recovery_limits(at);
CREATE TABLE IF NOT EXISTS sms_recovery_challenges(
    phone_key TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    out_id TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL CHECK(status IN ('pending','active','used','failed'))
);
CREATE TABLE IF NOT EXISTS sms_signup_challenges(
    phone_key TEXT PRIMARY KEY,
    out_id TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL CHECK(status IN ('pending','active','used','failed'))
);
CREATE TABLE IF NOT EXISTS sms_recovery_provider_state(
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), unavailable_until INTEGER NOT NULL
);
"""


def client_identity(value):
    try:
        address = ip_address(value)
        return str(getattr(address, "ipv4_mapped", None) or address)
    except ValueError:
        return "unknown"


def invalid_code():
    return ApiError("invalid_sms_code", "短信验证码无效或已过期", 400)


class _SmsCodeService:
    def __init__(self, realm, connection, secret):
        self.realm = realm
        self.connection = connection
        self.secret = secret.encode()

    def key(self, namespace, value):
        return digest(self.secret, f"sms-recovery:{namespace}:{value}".encode(), "sha256").hex()

    def guard(self, action, phone, ip):
        now = int(time.time())
        client = client_identity(ip)
        limits = (("ip", client, 3600, 20), ("phone", phone, 3600, 5), ("phone", phone, RETRY_AFTER, 1)) if action == "send" else (
            ("ip", client, 3600, 40), ("phone", phone, 3600, 15),
        )
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM sms_recovery_limits WHERE at<=?", (now-3600,))
            conn.execute("DELETE FROM sms_recovery_challenges WHERE expires_at<=?", (now,))
            conn.execute("DELETE FROM sms_signup_challenges WHERE expires_at<=?", (now,))
            charges = []
            for dimension, value, period, maximum in limits:
                key = self.key(f"{action}:{dimension}:{period}", value)
                count = conn.execute("SELECT count(*) FROM sms_recovery_limits WHERE bucket=? AND at>?",
                                     (key, now-period)).fetchone()[0]
                if count >= maximum:
                    raise ApiError("rate_limited", "请求过于频繁，请稍后再试", 429)
                charges.append((key, now))
            conn.executemany("INSERT INTO sms_recovery_limits VALUES(?,?)", charges)

    def provider(self):
        with self.connection() as conn:
            row = conn.execute("SELECT unavailable_until FROM sms_recovery_provider_state WHERE singleton=1").fetchone()
        if row is not None and row[0] > int(time.time()):
            raise unavailable()
        return AliyunSms(self.realm)

    def _provider_failed(self, conn):
        _LOG.warning("PNVS verification unavailable in account realm %s", self.realm)
        conn.execute("INSERT INTO sms_recovery_provider_state VALUES(1,?) ON CONFLICT(singleton) "
                     "DO UPDATE SET unavailable_until=excluded.unavailable_until", (int(time.time())+30,))

    def _verify_provider(self, provider, phone, out_id, code):
        try:
            verified = provider.verify(phone, out_id, code)
        except ApiError:
            with self.connection() as conn:
                self._provider_failed(conn)
            raise
        if not verified:
            raise invalid_code()

    def _deliver(self, table, provider, phone, key, out_id):
        try:
            provider.send(phone, out_id)
        except ApiError:
            with self.connection() as conn:
                conn.execute(f"UPDATE {table} SET status='failed' WHERE phone_key=? AND out_id=?", (key, out_id))
                self._provider_failed(conn)
            return
        with self.connection() as conn:
            conn.execute(f"UPDATE {table} SET status='active' WHERE phone_key=? AND out_id=? "
                         "AND status='pending' AND expires_at>?", (key, out_id, int(time.time())))


class SmsRecovery(_SmsCodeService):
    def __init__(self, realm, connection, secret, locate, update, hash_password):
        super().__init__(realm, connection, secret)
        self.locate = locate
        self.update = update
        self.hash_password = hash_password

    def prepare_send(self, phone, provider):
        key = self.key("challenge", phone)
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            user_id = self.locate(conn, phone)
            if user_id is None:
                return None
            out_id = secrets.token_hex(16)
            conn.execute("INSERT INTO sms_recovery_challenges VALUES(?,?,?,?,0,'pending') "
                         "ON CONFLICT(phone_key) DO UPDATE SET user_id=excluded.user_id, "
                         "out_id=excluded.out_id,expires_at=excluded.expires_at,attempts=0,status='pending'",
                         (key, user_id, out_id, int(time.time())+EXPIRES_IN))
        return lambda: self._deliver("sms_recovery_challenges", provider, phone, key, out_id)

    def reset(self, phone, code, replacement, provider):
        if not re.fullmatch(r"[0-9]{6}", code):
            raise invalid_code()
        key = self.key("challenge", phone)
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            challenge = conn.execute("SELECT user_id,out_id FROM sms_recovery_challenges WHERE phone_key=? "
                                     "AND status='active' AND expires_at>? AND attempts<5",
                                     (key, int(time.time()))).fetchone()
            if challenge is None or self.locate(conn, phone) != challenge["user_id"]:
                raise invalid_code()
            conn.execute("UPDATE sms_recovery_challenges SET attempts=attempts+1 WHERE phone_key=?", (key,))
        user_id, out_id = challenge
        replacement_hash = self.hash_password(replacement)
        self._verify_provider(provider, phone, out_id, code)
        updated_at = int(time.time())
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            claimed = conn.execute("UPDATE sms_recovery_challenges SET status='used' WHERE phone_key=? AND out_id=? "
                                   "AND status='active' AND expires_at>?", (key, out_id, updated_at)).rowcount
            if claimed != 1 or self.locate(conn, phone) != user_id or not self.update(conn, user_id, replacement_hash):
                raise invalid_code()
            conn.execute("UPDATE administrator_reset_codes SET used_at=? WHERE account_id=? AND used_at IS NULL", (updated_at, user_id))
        return user_id


@dataclass(frozen=True, slots=True)
class SignupProof:
    phone_key: str
    out_id: str

    def consume(self, conn):
        """Claim the proof in the same transaction that inserts the account."""
        claimed = conn.execute("UPDATE sms_signup_challenges SET status='used' WHERE phone_key=? AND out_id=? "
                               "AND status='active' AND expires_at>?",
                               (self.phone_key, self.out_id, int(time.time()))).rowcount
        if claimed != 1:
            raise invalid_code()


class SmsSignup(_SmsCodeService):
    def _signup_key(self, phone):
        return self.key(f"signup:{self.realm}:challenge", phone)

    def prepare_send(self, phone, provider, phone_registered):
        key = self._signup_key(phone)
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if phone_registered(conn, phone):
                return None
            out_id = secrets.token_hex(16)
            conn.execute("INSERT INTO sms_signup_challenges VALUES(?,?,?,0,'pending') "
                         "ON CONFLICT(phone_key) DO UPDATE SET out_id=excluded.out_id, "
                         "expires_at=excluded.expires_at,attempts=0,status='pending'",
                         (key, out_id, int(time.time())+EXPIRES_IN))
        return lambda: self._deliver("sms_signup_challenges", provider, phone, key, out_id)

    def verify(self, phone, code, peer):
        if not re.fullmatch(r"[0-9]{6}", code):
            raise invalid_code()
        self.guard("signup_verify", phone, peer)
        key = self._signup_key(phone)
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            challenge = conn.execute("SELECT out_id FROM sms_signup_challenges WHERE phone_key=? "
                                     "AND status='active' AND expires_at>? AND attempts<5",
                                     (key, int(time.time()))).fetchone()
            if challenge is None:
                raise invalid_code()
            conn.execute("UPDATE sms_signup_challenges SET attempts=attempts+1 WHERE phone_key=?", (key,))
        out_id = challenge["out_id"]
        self._verify_provider(self.provider(), phone, out_id, code)
        return SignupProof(key, out_id)
