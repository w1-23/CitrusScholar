#!/usr/bin/env python3
"""Exercise the packaged HTTP applications on fresh SQLite databases."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from admin_console.invite_panel import InvitePanel
from admin_console.users_panel import UsersPanel

CHECK = r'''
import json, sys
from fastapi.testclient import TestClient
from app.main import app

edition = sys.argv[1]
fixture = json.load(sys.stdin)
auth = '/api/auth' if edition == 'web' else '/account/v1'
credential = 'pass' + 'word'

def expect(reply, allowed):
    if reply.status_code not in allowed:
        raise AssertionError(f'{edition}: {reply.request.method} {reply.request.url.path} returned {reply.status_code}; expected {allowed}')
    return reply

def exercise_balance(client, auth, headers):
    from unittest.mock import patch
    from uuid import uuid4

    def balance():
        summary = expect(client.get(auth + '/me', headers=headers), {200}).json()['quota']
        return (summary if edition == 'web' else summary['official_inputs'])['remaining']

    if edition == 'web':
        from app.routers import chat
        RuntimeClient = type(app.state.services.runtime)

        async def mock_official(*args, **kwargs):
            if kwargs.get('text') == 'question 0':
                yield 'error', {'code': 'fixture_upstream_failure', 'message': 'fixture upstream failure'}
            elif kwargs.get('text') != 'question 1':
                if kwargs.get('text') in {'question 2', 'question 3'}:
                    yield 'delta', {'text': 'incomplete attempt'}
                    yield 'error', {'code': 'model_error', 'message': 'internal fixture detail'}
                if kwargs.get('text') != 'question 3':
                    yield 'delta', {'text': 'fixture official reply'}
            yield 'done', {'aborted': kwargs.get('text') == 'question 1'}

        import httpx
        from app.services.provider_chat import stream_text

        provider_requests = []

        def provider_transport(request):
            provider_requests.append(str(request.url))
            assert str(request.url) == 'https://api.deepseek.com/v1/chat/completions'
            assert request.headers['Authorization'] == 'Bearer mock-provider-key'
            body = json.loads(request.content)
            assert body['model'] == 'fixture-model' and body['stream'] is True
            if body['messages'][-1]['content'] == 'redirect fixture':
                return httpx.Response(307, headers={'Location': 'https://unexpected.invalid/v1/chat/completions'})
            return httpx.Response(200, headers={'Content-Type': 'text/event-stream'}, content=(
                b'data: {"choices":[{"delta":{"content":"fixture custom reply"}}]}\n\ndata: [DONE]\n\n'
            ))

        def simulated_provider(url, model, key, messages):
            return stream_text(url, model, key, messages, transport=httpx.MockTransport(provider_transport))

        async def mock_model(_request, tier):
            return {'model_id': tier or 'standard', 'capabilities': ['vision'], 'thinking_levels': ['off', 'high']}

        with (patch.object(RuntimeClient, 'ask', mock_official),
              patch.object(chat, 'stream_text', simulated_provider),
              patch.object(chat, 'resolve_official_model', mock_model, create=True)):
            for i in range(10):
                body = {'text': f'question {i}', 'submission_id': str(uuid4())}
                result = expect(client.post('/api/chat/ask', headers=headers, json=body), {200})
                assert result.text.splitlines().count('event: done') == 1
                if i in (0, 1):
                    error = 'fixture_upstream_failure' if i == 0 else 'answer_interrupted'
                    assert error in result.text
                    done = next(line for line in result.text.splitlines() if line.startswith('data: ') and '"failed": true' in line)
                    assert json.loads(done[6:])['quota']['remaining'] == 9 - i
                    replay = expect(client.post('/api/chat/ask', headers=headers, json=body), {200})
                    assert '"recovered": true' in replay.text
                    assert error not in replay.text
                elif i == 3:
                    assert '模型调用失败' in result.text and 'internal fixture detail' not in result.text
                else:
                    assert 'fixture official reply' in result.text
                    if i == 2:
                        assert 'event: reset' in result.text and 'event: error' not in result.text
                        completed = next(json.loads(line[6:]) for line in result.text.splitlines() if '"failed": false' in line)
                        saved = expect(client.get('/api/chat/conversations/' + completed['conversation_id'], headers=headers), {200}).json()['messages']
                        assert len(saved) == 2 and 'fixture official reply' in json.dumps(saved[-1])
                        assert 'incomplete attempt' not in json.dumps(saved)
                assert balance() == 9 - i
            replay = expect(client.post('/api/chat/ask', headers=headers, json=body), {200})
            assert '"recovered": true' in replay.text
            rejected = expect(client.post('/api/chat/ask', headers=headers, json={'text': 'extra', 'submission_id': str(uuid4())}), {429})
            assert rejected.json()['error']['code'] == 'quota_exceeded'
            custom = expect(client.post('/api/chat/ask', headers={**headers, 'X-Provider-Key': 'mock-provider-key'},
                                        json={'text': 'custom', 'provider': 'deepseek', 'provider_model': 'fixture-model'}), {200})
            assert 'fixture custom reply' in custom.text and balance() == 0
            redirected = expect(client.post('/api/chat/ask', headers={**headers, 'X-Provider-Key': 'mock-provider-key'},
                                            json={'text': 'redirect fixture', 'provider': 'deepseek', 'provider_model': 'fixture-model'}), {200})
            assert '"code": "provider_unavailable"' in redirected.text and '"failed": true' in redirected.text
            assert 'mock-provider-key' not in custom.text + redirected.text and balance() == 0
            assert provider_requests == ['https://api.deepseek.com/v1/chat/completions'] * 2

    else:
        upstream_class = type(app.state.services.upstream)

        async def mock_complete(self, tier, body, session):
            if body.get('stream'):
                yield b'data: {"choices":[{"delta":{"content":"fixture reply"}}]}\n\ndata: [DONE]\n\n'
            else:
                yield b'{"choices":[{"message":{"content":"fixture reply"}}]}'

        def ask(submission, text='fixture question', tool=False):
            messages = [{'role': 'user', 'content': text}]
            if tool:
                messages.append({'role': 'tool', 'content': 'fixture tool output'})
            return client.post('/model/v1/chat/completions', headers={**headers, 'X-Citrus-Submission': submission},
                               json={'messages': messages, 'stream': tool})

        with patch.object(upstream_class, 'complete', mock_complete):
            old = expect(client.post('/model/v1/chat/completions', headers=headers,
                                     json={'messages': [{'role': 'user', 'content': 'fixture'}]}), {426})
            assert old.json()['error']['code'] == 'client_update_required' and balance() == 10
            first = str(uuid4())
            expect(ask(first), {200})
            assert 'fixture reply' in expect(ask(first, tool=True), {200}).text
            expect(ask(first, text='changed question'), {422})
            assert balance() == 9
            for i in range(9):
                expect(ask(str(uuid4())), {200})
            expect(ask(str(uuid4())), {429})
            expect(ask(first), {200})
            assert balance() == 0


with TestClient(app) as client:
    if fixture['phase'] == 'register':
        if edition == 'web':
            home = expect(client.get('/'), {200})
            assert 'id="root"' in home.text and '/assets/' in home.text
            expect(client.post('/api/providers/openai/models'), {401})
            expect(client.post('/api/chat/ask', json={'text': 'fixture'}), {401})
            assert all(not route.path.startswith('/api/admin/') for route in app.routes if hasattr(route, 'path'))
            expect(client.get('/api/admin/overview'), {404})
            assert expect(client.get('/api/site/config'), {200}).json()['legacy_admin_enabled'] is False
        else:
            assert client.get('/health').json()['status'] == 'ok'
            expect(client.get('/model/v1/catalog'), {401})
            expect(client.get('/admin/v1/overview'), {404})
            expect(client.post('/model/v1/probe', json={}), {404})
            expect(client.get('/account/v1/admin/users'), {404})
            expect(client.post('/account/v1/invites', json={}), {404})
        invalid = expect(client.post(auth + '/recovery/use', json={'code': fixture['invite'], 'username': fixture['username']}), {422})
        assert invalid.json()['error']['code'] == 'invalid_request'
        assert fixture['invite'] not in invalid.text and fixture['username'] not in invalid.text
        assert invalid.headers['Cache-Control'] == 'no-store'
        malformed = expect(client.post(auth + '/recovery/use', content='{"code":"' + fixture['invite'],
                                       headers={'Content-Type': 'application/json'}), {422})
        assert fixture['invite'] not in malformed.text
        body = {'username': fixture['username'], credential: fixture['initial'], 'invite': fixture['invite']}
        if edition == 'web':
            from app.services.invites import InviteService
            state = app.state.services
            legacy = InviteService(state.db, state.settings).create('fixture-admin').code
        else:
            legacy = app.state.services.users.create_invite('fixture-admin')
        for invite in (legacy, ''):
            denied = expect(client.post(auth + '/register', json={**body, 'invite': invite}), {403})
            assert denied.json()['error']['code'] == 'invite_invalid'

        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        gate = Barrier(2, timeout=5)

        def register(username):
            gate.wait()
            return expect(client.post(auth + '/register', json={**body, 'username': username}), {200, 403})

        with ThreadPoolExecutor(max_workers=2) as pool:
            requests = [pool.submit(register, name) for name in (fixture['username'], fixture['username'] + '-other')]
            responses = [request.result() for request in requests]
        assert sorted(reply.status_code for reply in responses) == [200, 403]
        account = next(reply.json() for reply in responses if reply.status_code == 200)
        print(json.dumps({'id': account['user'].get('id') or account['user']['user_id'], 'token': account['token'], 'username': account['user']['username']}))
    else:
        old_token = {'Authorization': 'Bearer ' + fixture['token']}
        old_account = expect(client.get(auth + '/me', headers=old_token), {200}).json()['user']
        if edition == 'desktop':
            import hashlib
            legacy_code = 'CS3-' + 'A1B2-' * 3 + 'C3D4'
            with app.state.services.db.write() as db:
                db.execute('INSERT INTO recovery_codes(user_id,code_hash,created_at) VALUES(?,?,?)',
                           (old_account.get('id') or old_account['user_id'], hashlib.sha256(legacy_code.encode()).hexdigest(), 1))
            denied = expect(client.post(auth + '/recovery/generate', headers=old_token,
                                        json={credential: fixture['initial']}), {403})
            assert denied.json()['error']['code'] == 'administrator_reset_required'
            status = expect(client.get(auth + '/recovery/status', headers=old_token), {200})
            assert status.json() == {'total': 0, 'unused': 0}
            expect(client.post(auth + '/recovery/use', json={'username': fixture['username'], 'code': legacy_code,
                                                            credential: fixture['replacement']}), {401})
        body = {'username': fixture['username'], 'code': fixture['reset'],
                ('replacement' if edition == 'web' else credential): fixture['replacement']}
        expect(client.post(auth + '/recovery/use', json={**body, 'code': fixture['superseded']}), {401})
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        gate = Barrier(2, timeout=5)

        def redeem():
            gate.wait()
            return expect(client.post(auth + '/recovery/use', json=body), {200, 401}).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = sorted(result.result() for result in [pool.submit(redeem), pool.submit(redeem)])
        assert attempts == [200, 401], attempts
        expect(client.post(auth + '/recovery/use', json=body), {400, 401})
        expect(client.get(auth + '/me', headers=old_token), {401})
        sign_in = {'username' if edition == 'desktop' else 'identifier': fixture['username'], credential: fixture['replacement']}
        token = expect(client.post(auth + '/login', json=sign_in), {200}).json()['token']
        summary = expect(client.get(auth + '/me', headers={'Authorization': f'Bearer {token}'}), {200}).json()['quota']
        balance = summary if edition == 'web' else summary['official_inputs']
        assert balance['limit'] == 10 and balance['remaining'] == 10
        exercise_balance(client, auth, {'Authorization': f'Bearer {token}'})
        print(f'{edition}: registration, reset, fresh login and official quota semantics verified')
'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('release', type=Path)
    parser.add_argument('--web-python', type=Path, required=True)
    parser.add_argument('--desktop-python', type=Path, required=True)
    opts = parser.parse_args()
    release = opts.release.resolve(strict=True)
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix='citrus-package-smoke-') as tmp:
        work = Path(tmp)
        ledger = work / 'invitations.sqlite'
        invites = InvitePanel(ledger)
        invites.initialize()
        invite = invites.create('smoke-test', 1)
        accounts = {edition: work / f'{edition}.sqlite' for edition in ('web', 'desktop')}
        users = UsersPanel(accounts)
        jobs = []
        for edition, app, exe, prefix in (
                ('web', 'web-api', opts.web_python, 'CITRUSWEB'),
                ('desktop', 'desktop-server', opts.desktop_python, 'CITRUS_V3')):
            env = {'PATH': os.environ['PATH'], 'HOME': tmp, 'LANG': 'C.UTF-8', 'CITRUS_SHARED_INVITATIONS': str(ledger),
                   prefix + '_RUNTIME': str(work / edition), prefix + '_DB': str(accounts[edition]),
                   prefix + '_JWT_SECRET': secrets.token_urlsafe(32), 'CITRUSWEB_FRONTEND': str(release / 'web-dist'),
                   'CITRUSWEB_REGISTRATION_MODE': 'invite', 'CITRUS_V3_INVITE_REQUIRED': '1', 'CITRUS_V3_ENFORCE_OFFICIAL_INPUTS': '1'}
            fixture = {'username': 'release-smoke', 'invite': invite, 'initial': secrets.token_urlsafe(24),
                       'replacement': secrets.token_urlsafe(24), 'phase': 'register'}
            command = [str(exe.absolute()), '-B', '-c', CHECK, edition]
            jobs.append((edition, command, release / app, env, fixture))

        def register(job):
            _, command, cwd, env, fixture = job
            result = subprocess.run(command, cwd=cwd, env=env, input=json.dumps(fixture),
                                    text=True, stdout=subprocess.PIPE, check=True)
            return json.loads(result.stdout)

        with ThreadPoolExecutor(max_workers=2) as pool:
            registered = list(pool.map(register, jobs))
        expected = sorted((job[0], account['id']) for job, account in zip(jobs, registered, strict=True))
        assert expected[0][1] != expected[1][1]
        with closing(sqlite3.connect(ledger)) as db:
            assert db.execute('SELECT edition, account_id FROM invitation_redemptions ORDER BY edition').fetchall() == expected
        print('Shared invitation: concurrent registration admitted one independent account per edition', flush=True)

        for (edition, command, cwd, env, fixture), account in zip(jobs, registered, strict=True):
            superseded = users.reset(edition, account['id'], 'smoke-test')
            fixture.update(token=account['token'], username=account['username'], phase='reset', superseded=superseded,
                           reset=users.reset(edition, account['id'], 'smoke-test'))
            subprocess.run(command, cwd=cwd, env=env, input=json.dumps(fixture), text=True, check=True)


if __name__ == '__main__':
    main()
