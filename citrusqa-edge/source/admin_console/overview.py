"""Private dashboard with bounded, read-only service probes and account totals."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.client import HTTPConnection, HTTPException
import json
from zoneinfo import ZoneInfo

from admin_console.users_panel import LABELS

SERVICE_PORTS = {'Web 问答': 8100, '桌面网关': 8083}


def service_available(port):
    client = HTTPConnection('127.0.0.1', port, timeout=1.5)
    try:
        client.request('GET', '/health')
        response = client.getresponse()
        if response.status != 200:
            return False
        payload = json.loads(response.read(4096))
        return isinstance(payload, dict) and payload.get('status') == 'ok'
    except (OSError, HTTPException, ValueError):
        return False
    finally:
        client.close()


def body(users, probe=service_available):
    today = datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()
    with ThreadPoolExecutor(max_workers=len(SERVICE_PORTS)) as executor:
        availability = list(executor.map(probe, SERVICE_PORTS.values()))
    service_rows = ''.join(
        f'<li><span>{name}</span><strong>{"正常" if available else "不可用"}</strong></li>'
        for name, available in zip(SERVICE_PORTS, availability)
    )
    editions = []
    for key, label in LABELS.items():
        snapshot = users.statistics(key, today) if users is not None else None
        if snapshot is None:
            detail = '<p>账号库暂不可用</p>'
        else:
            total, enabled, submissions = snapshot
            usage = '待接入' if submissions is None else str(submissions)
            detail = f'<dl><div><dt>注册人数</dt><dd>{total}</dd></div><div><dt>启用账号</dt><dd>{enabled}</dd></div><div><dt>今日官方输入</dt><dd>{usage}</dd></div></dl>'
        editions.append(f'<section><h2><a href="/users/{key}">{label}</a></h2>{detail}</section>')
    return f'<div class="overview"><div class="overview-grid">{"".join(editions)}</div><section><h2>服务状态</h2><ul class="service-list">{service_rows}</ul></section></div>'
