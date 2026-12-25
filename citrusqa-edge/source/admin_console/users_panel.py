"""Manage regular accounts separately in the Web and Desktop databases."""

from contextlib import closing
from html import escape
import sqlite3
import time

from account_policy.reset_codes import issue_reset_code

AUDIT_SCHEMA = """
CREATE TABLE IF NOT EXISTS console_account_audit (
    id INTEGER PRIMARY KEY,
    operator TEXT NOT NULL,
    action TEXT NOT NULL,
    account_id TEXT NOT NULL,
    created_at INTEGER NOT NULL
)
"""

LABELS = {'web': 'Web', 'desktop': 'Desktop'}


class UsersPanel:
    def __init__(self, databases, invitations=None):
        self.databases = databases
        self.invitations = invitations

    def connect(self, edition, *, writable=False):
        path = self.databases[edition].resolve(strict=True)
        mode = 'rw' if writable else 'ro'
        return sqlite3.connect(f'{path.as_uri()}?mode={mode}', uri=True, timeout=5)

    def reset(self, edition, account_id, operator):
        with closing(self.connect(edition, writable=True)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            target = db.execute(
                "SELECT 1 FROM users WHERE id=? AND role='user' AND status='active'", (account_id,),
            ).fetchone()
            if target is None:
                return None
            now = int(time.time())
            code = issue_reset_code(db, account_id, operator, now)
            self.audit(db, operator, 'reset_issued', account_id, now)
            return code

    @staticmethod
    def audit(db, operator, action, account_id, now):
        db.execute(AUDIT_SCHEMA)
        db.execute('INSERT INTO console_account_audit(operator, action, account_id, created_at) VALUES (?, ?, ?, ?)',
                   (operator, action, account_id, now))

    def set_enabled(self, edition, account_id, operator, enabled):
        desired, previous = ('active', 'disabled') if enabled else ('disabled', 'active')
        with closing(self.connect(edition, writable=True)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            changed = db.execute("UPDATE users SET status=? WHERE id=? AND role='user' AND status=?",
                                 (desired, account_id, previous)).rowcount
            if not changed:
                return False
            if edition == 'web':
                db.execute("UPDATE users SET token_version=token_version+1, disabled_reason='' WHERE id=?", (account_id,))
            else:
                db.execute("INSERT INTO account_session_versions(account_id,version) VALUES (?,1) "
                           "ON CONFLICT(account_id) DO UPDATE SET version=version+1", (account_id,))
            now = int(time.time())
            db.execute('UPDATE administrator_reset_codes SET used_at=? WHERE account_id=? AND used_at IS NULL', (now, account_id))
            self.audit(db, operator, 'enabled' if enabled else 'disabled', account_id, now)
            return True

    def statistics(self, edition, day):
        try:
            with closing(self.connect(edition)) as db:
                total, enabled = db.execute(
                    "SELECT COUNT(*), COUNT(CASE WHEN status='active' THEN 1 END) "
                    "FROM users WHERE role='user'"
                ).fetchone()
                submissions = None
                ledger = db.execute(
                    "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='official_model_submissions'"
                ).fetchone()
                if ledger:
                    submissions, = db.execute(
                        "SELECT COUNT(*) FROM official_model_submissions s "
                        "JOIN users u ON u.id=s.account_id WHERE s.beijing_day=? AND u.role='user'", (day,),
                    ).fetchone()
        except (OSError, sqlite3.Error):
            return None
        return total, enabled, submissions

    def body(self, edition, code=None, *, query=''):
        name = "COALESCE(NULLIF(username, ''), CASE WHEN email NOT LIKE 'invite:%' THEN email END)" if edition == 'web' else 'username'
        conditions = ["role='user'"]
        params = ()
        if query:
            if edition == 'web':
                conditions.append("(lower(username)=lower(?) OR (email NOT LIKE 'invite:%' AND lower(email)=lower(?)))")
                params = (query, query)
            else:
                conditions.append('lower(username)=lower(?)')
                params = (query,)
        with closing(self.connect(edition)) as db:
            rows = db.execute(
                f"SELECT id, {name}, status FROM users WHERE {' AND '.join(conditions)} ORDER BY created_at DESC LIMIT 100",
                params,
            ).fetchall()
        sources = self.invitations.redemption_sources(edition, [row[0] for row in rows]) if self.invitations else {}
        entries = []
        for account_id, username, status in rows:
            source = sources.get(account_id)
            if source:
                identifier, operator = source
                invitation = f'{escape(identifier[:8])} · {escape(operator)}'
            else:
                invitation = '请查原发放记录'
            label = '启用' if status == 'active' else '停用'
            action = ''
            if status == 'active':
                action = f'<form method="post" action="/users/{edition}/reset"><input type="hidden" name="account" value="{escape(account_id)}"><label><input type="checkbox" name="verified" value="yes" required>已通过原邀请渠道核验身份</label><button>签发重置码</button></form>'
            status_action = 'disable' if status == 'active' else 'enable'
            status_label = '停用账号' if status == 'active' else '恢复账号'
            action += f'<form method="post" action="/users/{edition}/{status_action}"><input type="hidden" name="account" value="{escape(account_id)}"><button>{status_label}</button></form>'
            entries.append(f'<tr><td>{escape(username or "未设用户名")}</td><td>{label}</td><td>{invitation}</td><td>{action}</td></tr>')
        if not entries:
            entries.append('<tr><td colspan="4">未找到普通用户</td></tr>')
        result = f'<label>重置码 · 15 分钟有效<input readonly value="{escape(code)}" autofocus></label>' if code else ''
        label = '用户名或原登录邮箱' if edition == 'web' else '用户名'
        search = f'<form method="get" action="/users/{edition}"><label>{label}<input name="account" maxlength="254" value="{escape(query)}"></label><button>查找</button></form>'
        return f'''<nav><a href="/">返回概览</a> · <a href="/users/web">Web</a> · <a href="/users/desktop">Desktop</a></nav>{search}{result}
<div class="table-scroll"><table><caption>最近注册的 {LABELS[edition]} 用户</caption><thead><tr><th>用户名</th><th>状态</th><th>邀请编号及签发人</th><th>操作</th></tr></thead><tbody>{''.join(entries)}</tbody></table></div>'''
