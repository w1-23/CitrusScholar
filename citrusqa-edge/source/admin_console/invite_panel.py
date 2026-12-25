"""Invitation operations and markup for the private console."""

from contextlib import closing
from datetime import datetime
from html import escape
import os
import sqlite3
import time
from zoneinfo import ZoneInfo

from account_policy.invitations import SCHEMA, issue, revoke


class InvitePanel:
    def __init__(self, path):
        self.path = path

    def initialize(self):
        self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        try:
            if os.fstat(fd).st_mode & 0o077:
                raise PermissionError("Invitation database must be private")
        finally:
            os.close(fd)
        with closing(self.connect()) as db, db:
            db.executescript(SCHEMA)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def create(self, operator, days):
        if days not in {1, 7, 30}:
            raise ValueError("Invalid invitation lifetime")
        now = int(time.time())
        with closing(self.connect()) as db, db:
            return issue(db, operator, now, now + days * 86400).code

    def revoke(self, identifier):
        with closing(self.connect()) as db, db:
            return revoke(db, identifier, int(time.time()))

    def redemption_sources(self, edition, account_ids):
        if not account_ids:
            return {}
        placeholders = ','.join('?' for _ in account_ids)
        with closing(self.connect()) as db:
            rows = db.execute(
                'SELECT r.account_id, i.id, i.issued_by FROM invitation_redemptions r '
                'JOIN shared_invitations i ON i.id=r.invitation_id '
                f'WHERE r.edition=? AND r.account_id IN ({placeholders})', (edition, *account_ids),
            ).fetchall()
        return {account: (identifier, operator) for account, identifier, operator in rows}

    def body(self, code=None):
        with closing(self.connect()) as db:
            rows = db.execute(
                "SELECT i.id, i.expires_at, i.revoked_at, "
                "MAX(CASE WHEN r.edition='web' THEN 1 ELSE 0 END), "
                "MAX(CASE WHEN r.edition='desktop' THEN 1 ELSE 0 END) "
                "FROM shared_invitations i LEFT JOIN invitation_redemptions r ON i.id=r.invitation_id "
                "GROUP BY i.id ORDER BY i.issued_at DESC, i.id LIMIT 100"
            ).fetchall()
        entries = []
        now = int(time.time())
        zone = ZoneInfo("Asia/Shanghai")
        for identifier, expires, revoked, web, desktop in rows:
            active = not revoked and expires > now
            state = "已撤销" if revoked else "已过期" if not active else "有效"
            when = datetime.fromtimestamp(expires, zone).strftime("%m-%d %H:%M")
            action = (f'<form method="post" action="/invites/revoke"><input type="hidden" name="id" value="{escape(identifier)}"><button>撤销</button></form>'
                      if active and not (web and desktop) else '')
            entries.append(f'<tr><td>{escape(identifier[:8])}</td><td>{when}</td><td>{"已使用" if web else "未使用"}</td><td>{"已使用" if desktop else "未使用"}</td><td>{state}</td><td>{action}</td></tr>')
        result = f'<label>新邀请码<input readonly value="{escape(code)}" autofocus></label>' if code else ''
        if not entries:
            entries.append('<tr><td colspan="6">暂无邀请码</td></tr>')
        return f'''<div class="toolbar"><a href="/">返回概览</a><form method="post" action="/invites/create"><label>有效期<select name="days"><option value="1">1 天</option><option value="7" selected>7 天</option><option value="30">30 天</option></select></label><button>生成邀请码</button></form></div>{result}
<div class="table-scroll"><table><caption>最近 100 个邀请码（北京时间）</caption><thead><tr><th>编号</th><th>到期</th><th>Web</th><th>Desktop</th><th>状态</th><th>操作</th></tr></thead><tbody>{''.join(entries)}</tbody></table></div>'''
