from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from invitations import SCHEMA, issue, redeem, revoke


class InvitationTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.database = Path(temp.name) / "invitations.sqlite3"
        with self.connect() as db:
            db.executescript(SCHEMA)
            self.invite = issue(db, "admin", now=100, expires_at=200)

    def connect(self):
        db = sqlite3.connect(self.database, timeout=10)
        db.execute("PRAGMA foreign_keys = ON")
        return db

    def claim(self, edition, account_id, now=101):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            return redeem(db, self.invite.code, edition, account_id, now)

    def test_parallel_claim_is_once_per_edition(self):
        with ThreadPoolExecutor(max_workers=12) as pool:
            web_claims = list(pool.map(lambda i: self.claim("web", str(i)), range(16)))
        self.assertEqual(sum(web_claims), 1)
        self.assertTrue(self.claim("desktop", "different-user"))
        self.assertFalse(self.claim("desktop", "second-user"))

    def test_rollback_leaves_slot_available(self):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.assertTrue(redeem(db, self.invite.code, "desktop", "first", 102))
            db.rollback()
        self.assertTrue(self.claim("desktop", "second"))

    def test_expiry_and_revocation(self):
        self.assertFalse(self.claim("web", "user", now=200))
        self.assertTrue(self.claim("web", "user", now=199))
        with self.connect() as db:
            self.assertTrue(revoke(db, self.invite.id, now=199))
            self.assertFalse(revoke(db, self.invite.id, now=199))
        self.assertFalse(self.claim("desktop", "user", now=199))

    def test_stores_digest_and_refuses_unmanaged_redemption(self):
        with self.connect() as db:
            digest, = db.execute("SELECT code_digest FROM shared_invitations").fetchone()
            self.assertNotEqual(digest, self.invite.code)
            with self.assertRaises(RuntimeError):
                redeem(db, self.invite.code, "web", "user", 101)


if __name__ == "__main__":
    unittest.main()
