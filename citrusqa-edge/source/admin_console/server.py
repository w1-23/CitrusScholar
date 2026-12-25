"""Private management console, served on IPv4 loopback only."""

import argparse
from html import escape
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import time
import sqlite3
from urllib.parse import parse_qs, urlsplit

from admin_console.credentials import Operators, SESSION_SECONDS
from admin_console.invite_panel import InvitePanel
from admin_console.overview import body as overview_body
from admin_console.users_panel import UsersPanel

COOKIE = 'citrus_operator'


def page(title, content):
    return f'''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>{title}</title><link rel="stylesheet" href="/console.css"><main><h1>{title}</h1>{content}</main></html>'''


def login_page(failed=False):
    error = '<p role="alert">用户名或密码错误</p>' if failed else ''
    return page('CitrusScholar 管理控制台', f'''<form method="post" action="/login"><label>用户名<input autocomplete="username" name="name" maxlength="48" required></label><label>密码<input type="password" autocomplete="current-password" name="credential" maxlength="128" required></label>{error}<button>登录</button></form>''')


class Console(HTTPServer):
    def __init__(self, port, store, invites=None, users=None):
        super().__init__(('127.0.0.1', port), Handler)
        self.store = store
        self.invites = invites
        self.users = users
        self.failed_until = 0.0
        self.failures = 0

    def get_request(self):
        connection, remote = super().get_request()
        connection.settimeout(8)
        return connection, remote


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        return

    def valid_host(self):
        return self.headers.get('Host') == f'127.0.0.1:{self.server.server_port}'

    def send(self, code, body='', *, cookie=None, location=None, content_type='text/html; charset=utf-8'):
        data = body.encode()
        self.send_response(code)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', "default-src 'none'; style-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
        if cookie is not None:
            self.send_header('Set-Cookie', cookie)
        if location:
            self.send_header('Location', location)
        self.end_headers()
        self.wfile.write(data)

    def token(self):
        cookies = SimpleCookie(self.headers.get('Cookie', ''))
        return cookies[COOKIE].value if COOKIE in cookies else ''

    def do_GET(self):
        if not self.valid_host():
            return self.send(400)
        if self.path == '/console.css':
            css = Path(__file__).with_name('console.css').read_text(encoding='utf-8')
            return self.send(200, css, content_type='text/css; charset=utf-8')
        route = urlsplit(self.path)
        if route.path not in {'/', '/invites', '/users/web', '/users/desktop'} or route.netloc:
            return self.send(404)
        name = self.server.store.session(self.token())
        if not name:
            return self.send(200, login_page()) if route.path == '/' else self.send(303, location='/')
        if route.path.startswith('/users/'):
            if self.server.users is None:
                return self.send(404)
            try:
                query = parse_qs(route.query, max_num_fields=1).get('account', [''])[0].strip()
                if len(query) > 254:
                    return self.send(400)
                return self.send(200, page('用户', self.server.users.body(route.path.split('/')[2], query=query)))
            except ValueError:
                return self.send(400)
            except (OSError, sqlite3.Error):
                return self.send(503, page('用户', '<p role="alert">账号库暂不可用。</p>'))
        if route.path == '/invites':
            if self.server.invites is None:
                return self.send(404)
            return self.send(200, page('邀请码', self.server.invites.body()))
        return self.send(200, page('CitrusScholar 管理控制台', f'<p>{escape(name)}</p><nav><a href="/invites">邀请码</a> · <a href="/users/web">用户</a></nav>{overview_body(self.server.users)}<form method="post" action="/logout"><button>退出</button></form>'))

    def do_POST(self):
        if not self.valid_host() or self.headers.get('Origin') != f'http://{self.headers.get("Host")}':
            return self.send(403)
        if self.path == '/logout':
            self.server.store.logout(self.token())
            return self.send(303, location='/', cookie=f'{COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict')
        if self.path in {f'/users/{edition}/{action}' for edition in ('web', 'desktop') for action in ('reset', 'enable', 'disable')}:
            return self.user_action()
        if self.path in {'/invites/create', '/invites/revoke'}:
            return self.invite_action()
        if self.path != '/login':
            return self.send(404)
        if time.monotonic() < self.server.failed_until:
            return self.send(429, page('稍后再试', '<a href="/">返回登录</a>'))
        try:
            form = self.read_form()
        except ValueError:
            return self.send(400)
        return self.login(form)

    def read_form(self):
        length = self.headers.get('Content-Length', '')
        if not length.isascii() or not length.isdecimal() or len(length) > 4 or int(length) > 2048:
            raise ValueError('Invalid form length')
        if self.headers.get_content_type() != 'application/x-www-form-urlencoded':
            raise ValueError('Invalid form type')
        return parse_qs(self.rfile.read(int(length)).decode('utf-8'), max_num_fields=4)

    def user_action(self):
        operator = self.server.store.session(self.token())
        if not operator:
            return self.send(401)
        users = self.server.users
        if users is None:
            return self.send(404)
        try:
            form = self.read_form()
            account = form.get('account', [''])[0]
            if not account or len(account) > 128:
                return self.send(400)
            _, _, edition, action = self.path.split('/')
            if action != 'reset':
                if not users.set_enabled(edition, account, operator, action == 'enable'):
                    return self.send(409, page('用户', '<p role="alert">账号不可操作或状态已变化。</p>'))
                return self.send(303, location=f'/users/{edition}')
            if form.get("verified") != ["yes"]:
                return self.send(400, page('用户', '<p role="alert">请先通过原邀请渠道核验身份。</p>'))
            code = users.reset(edition, account, operator)
            if code is None:
                return self.send(404)
            return self.send(200, page('用户', users.body(edition, code)))
        except ValueError:
            return self.send(400)
        except (OSError, sqlite3.Error):
            return self.send(503, page('用户', '<p role="alert">无法完成操作，请检查账号库。</p>'))

    def invite_action(self):
        operator = self.server.store.session(self.token())
        if not operator:
            return self.send(401)
        invites = self.server.invites
        if invites is None:
            return self.send(404)
        try:
            form = self.read_form()
            if self.path == '/invites/create':
                code = invites.create(operator, int(form.get('days', [''])[0]))
                return self.send(200, page('邀请码', invites.body(code)))
            identifier = form.get('id', [''])[0]
            if not invites.revoke(identifier):
                return self.send(404)
        except ValueError:
            return self.send(400)
        return self.send(303, location='/invites')

    def login(self, form):
        name = form.get('name', [''])[0].strip()
        credential = form.get('credential', [''])[0]
        token = self.server.store.login(name, credential)
        if not token:
            self.server.failures += 1
            if self.server.failures >= 5:
                self.server.failed_until = time.monotonic() + 30
                self.server.failures = 0
            return self.send(401, login_page(failed=True))
        self.server.failures = 0
        if self.token():
            self.server.store.logout(self.token())
        return self.send(303, location='/', cookie=f'{COOKIE}={token}; Path=/; Max-Age={SESSION_SECONDS}; HttpOnly; SameSite=Strict')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=18761)
    parser.add_argument('--database', type=Path, required=True)
    parser.add_argument('--invitations', type=Path, required=True)
    parser.add_argument('--web-accounts', type=Path, required=True)
    parser.add_argument('--desktop-accounts', type=Path, required=True)
    args = parser.parse_args()
    databases = (args.database, args.invitations, args.web_accounts, args.desktop_accounts)
    if len({path.resolve() for path in databases}) != len(databases):
        parser.error('Use four separate database files')
    store = Operators(args.database)
    store.initialize()
    if not store.has_operator():
        parser.error('Create the first operator using python3 -m admin_console.credentials --add')
    invites = InvitePanel(args.invitations)
    invites.initialize()
    users = UsersPanel({'web': args.web_accounts, 'desktop': args.desktop_accounts}, invites)
    with Console(args.port, store, invites, users) as server:
        server.serve_forever()


if __name__ == '__main__':
    main()
