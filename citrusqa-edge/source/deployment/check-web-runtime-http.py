#!/usr/bin/env python3
"""Exercise the packaged Web API against an isolated Pi Runtime."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
import secrets
import sys
from threading import Barrier
import time
from uuid import uuid4

from fastapi.testclient import TestClient

work = Path(sys.argv[1])
root = Path(__file__).resolve().parents[1]
sys.path.append(str(root))
from admin_console.invite_panel import InvitePanel

invites = InvitePanel(work / 'invites.sqlite3')
invites.initialize()
from app.main import app
from app.routers import chat
from app.services.daily_allowance import claim_submission


async def fixture_model(_request, _tier):
    return {"model_id": "standard", "capabilities": ["vision"]}


chat.resolve_official_model = fixture_model
with TestClient(app) as client:
    account = client.post('/api/auth/register', json={
        'username': 'runtime-qa', 'pass' + 'word': secrets.token_urlsafe(24),
        'invite': invites.create('runtime-test', 1),
    })
    assert account.status_code == 200
    headers = {'Authorization': 'Bearer ' + account.json()['token']}
    expected_remaining = 9
    if '--exhausted' in sys.argv:
        account_id = account.json()['user']['id']
        with app.state.services.db.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            for _ in range(9):
                assert claim_submission(db, account_id, str(uuid4()), datetime.now(timezone.utc)).state == 'reserved'
        expected_remaining = 0

    body = {'submission_id': str(uuid4()), 'text': 'one fixture question'}
    if '--image' in sys.argv:
        image_path = Path(sys.argv[sys.argv.index('--image') + 1])
        uploaded = client.post('/api/media', headers=headers,
                               files={'file': ('fixture.png', image_path.read_bytes(), 'image/png')})
        assert uploaded.status_code == 200, uploaded.text
        body['image_id'] = uploaded.json()['image_id']
        if '--image-only' in sys.argv:
            body.pop('text')
    reply = client.post('/api/chat/ask', headers=headers, json=body)
    assert reply.status_code == 200
    if '--manual' in sys.argv:
        assert 'event: error' in reply.text and 'fixture recovered answer' not in reply.text
        if '--restart' in sys.argv:
            print('restart-runtime', flush=True)
            deadline = time.monotonic() + 10
            while not (work / 'runtime-restarted').exists():
                assert time.monotonic() < deadline, 'Runtime process did not restart'
                time.sleep(0.05)

        resume = {'submission_id': body['submission_id'], 'resume': True}
        if '--exhausted' in sys.argv:
            extra = client.post('/api/chat/ask', headers=headers, json={'submission_id': str(uuid4()), 'text': 'over allowance'})
            assert extra.status_code == 429 and extra.json()['error']['code'] == 'quota_exceeded'

        assert client.post('/api/chat/ask', headers=headers, json={**resume, 'submission_id': str(uuid4())}).status_code == 404
        assert client.post('/api/chat/ask', headers=headers, json={**resume, 'text': 'different input'}).status_code == 400
        assert client.get('/api/auth/me', headers=headers).json()['quota']['remaining'] == expected_remaining
        other = client.post('/api/auth/register', json={
            'username': 'runtime-other', 'pass' + 'word': secrets.token_urlsafe(24),
            'invite': invites.create('runtime-test', 1),
        })
        assert other.status_code == 200
        other_headers = {'Authorization': 'Bearer ' + other.json()['token']}
        assert client.post('/api/chat/ask', headers=other_headers, json=resume).status_code == 404
        assert client.get('/api/auth/me', headers=other_headers).json()['quota']['remaining'] == 10
        start = Barrier(2, timeout=5)

        def resume_once(_):
            start.wait()
            return client.post('/api/chat/ask', headers=headers, json=resume)

        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(resume_once, range(2)))
        assert all(result.status_code == 200 for result in responses)
        succeeded = [result for result in responses if 'fixture recovered answer' in result.text]
        refused = [result for result in responses if '"code": "resume_unavailable"' in result.text]
        assert len(succeeded) == len(refused) == 1, [result.text for result in responses]
        reply = succeeded[0]
    assert 'fixture recovered answer' in reply.text and 'event: error' not in reply.text
    done = [json.loads(frame.split('\ndata: ', 1)[1]) for frame in reply.text.split('\n\n') if frame.startswith('event: done\n')]
    assert len(done) == 1 and not done[0]['failed'] and done[0]['quota']['remaining'] == expected_remaining
    conv = done[0]['conversation_id']
    messages = client.get('/api/chat/conversations/' + conv, headers=headers).json()['messages']
    assert [message['role'] for message in messages] == ['user', 'assistant']
    if '--image' in sys.argv:
        assert messages[0]['has_image']
    assert 'fixture recovered answer' in json.dumps(messages[-1])
    replay = client.post('/api/chat/ask', headers=headers, json=body)
    assert replay.status_code == 200 and '"recovered": true' in replay.text
    assert client.get('/api/auth/me', headers=headers).json()['quota']['remaining'] == expected_remaining
    print(conv)
