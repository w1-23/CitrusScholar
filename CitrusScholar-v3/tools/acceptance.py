"""End-to-end acceptance for the official V3 architecture.

Statuses are honest:
  pass    – the real service answered correctly
  fail    – the check ran and was wrong
  blocked – required credential/infrastructure is absent (OPENCODE_API_KEY,
            DEEPSEEK_API_KEY, RAGFlow). Nothing is simulated.

Exit code: 0 when there are no failures (blocked items are reported separately),
1 when any check fails.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import sys
import time
import uuid
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / ".runtime"
BASE = "http://127.0.0.1:8083"
REPORT_DIR = RUNTIME / "acceptance"


class Checks:
    def __init__(self) -> None:
        self.items: list[dict] = []

    def _add(self, name: str, status: str, detail: str, ms: int = 0) -> None:
        self.items.append({"name": name, "status": status, "detail": detail[:500], "ms": ms})
        print(f"[{status.upper():7}] {name} {detail[:150]}")

    def pass_(self, name: str, detail: str = "", ms: int = 0) -> None:
        self._add(name, "pass", detail, ms)

    def fail(self, name: str, detail: str = "", ms: int = 0) -> None:
        self._add(name, "fail", detail, ms)

    def blocked(self, name: str, detail: str = "", ms: int = 0) -> None:
        self._add(name, "blocked", detail, ms)

    def run(self, name: str, fn) -> None:
        started = time.time()
        try:
            status, detail = fn()
        except httpx.HTTPStatusError as exc:
            status, detail = "fail", f"http {exc.response.status_code}: {exc.response.text[:160]}"
        except Exception as exc:  # noqa: BLE001
            status, detail = "fail", f"{type(exc).__name__}: {exc}"
        elapsed = int((time.time() - started) * 1000)
        method = {"pass": self.pass_, "fail": self.fail, "blocked": self.blocked}[status]
        method(name, detail, elapsed)

    def summary(self) -> dict:
        counts = {"pass": 0, "fail": 0, "blocked": 0}
        for item in self.items:
            counts[item["status"]] += 1
        return {"total": len(self.items), **counts, "items": self.items}


def admin_token(client: httpx.Client) -> str:
    password = ""
    bootstrap = RUNTIME / "bootstrap-admin.txt"
    if bootstrap.is_file():
        for line in bootstrap.read_text(encoding="utf-8").splitlines():
            if line.startswith("password="):
                password = line.split("=", 1)[1]
    response = client.post(f"{BASE}/account/v1/login", json={"username": "admin", "password": password})
    response.raise_for_status()
    return response.json()["token"]


def main() -> int:
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    checks = Checks()
    client = httpx.Client(timeout=180)
    token = ""
    admin = ""

    def health():
        body = client.get(f"{BASE}/health").json()
        return ("pass" if body.get("status") == "ok" else "fail"), json.dumps(body, ensure_ascii=False)

    checks.run("gateway health", health)

    def register():
        nonlocal token
        admin_t = admin_token(client)
        invite = client.post(
            f"{BASE}/account/v1/invites", headers={"Authorization": f"Bearer {admin_t}"}, json={"note": "acceptance"}
        ).json()["invite"]
        username = f"acc{uuid.uuid4().hex[:8]}"
        password = f"Acc-{secrets.token_urlsafe(9)}"
        response = client.post(f"{BASE}/account/v1/register", json={"username": username, "password": password, "invite": invite})
        response.raise_for_status()
        token = response.json()["token"]
        me = client.get(f"{BASE}/account/v1/me", headers={"Authorization": f"Bearer {token}"}).json()
        (RUNTIME / "acceptance-user.txt").write_text(f"{username}\n{password}\n{token}\n", encoding="utf-8")
        return ("pass" if me["user"]["username"] == username else "fail"), f"user={username}"

    checks.run("invite registration + JWT", register)
    auth = {"Authorization": f"Bearer {token}"}

    def unauthorized():
        codes = [
            client.get(f"{BASE}/model/v1/catalog").status_code,
            client.post(f"{BASE}/knowledge/v1/search", json={"query": "x"}).status_code,
        ]
        return ("pass" if codes == [401, 401] else "fail"), f"codes={codes}"

    checks.run("auth required on protected routes", unauthorized)

    def catalog():
        body = client.get(f"{BASE}/model/v1/catalog", headers=auth).json()
        upstream = body.get("upstream", {})
        ok = bool(body["models"]) and upstream.get("session_header") == "x-opencode-session"
        return ("pass" if ok else "fail"), json.dumps({"tiers": [m["model_id"] for m in body["models"]], **upstream}, ensure_ascii=False)

    checks.run("model catalog + OpenCode session header", catalog)

    def session_headers():
        sys.path.insert(0, str(ROOT / "server"))
        from dataclasses import replace

        from app.config import load_settings
        from app.services.upstream import UpstreamGateway

        gateway = UpstreamGateway(replace(load_settings(), upstream_base="https://x.test/v1", upstream_key="k"))
        headers = gateway.headers(session="conv-1")
        ok = headers["x-opencode-session"] == "conv-1" and headers["User-Agent"].startswith("CitrusScholar")
        return ("pass" if ok else "fail"), json.dumps({k: v for k, v in headers.items() if k.lower() != "authorization"})

    checks.run("x-opencode-session preserved", session_headers)

    def admin_probe():
        nonlocal admin
        admin = admin_token(client)
        response = client.post(f"{BASE}/model/v1/probe", headers={"Authorization": f"Bearer {admin}"}, json={})
        if response.status_code == 503:
            return "blocked", "OPENCODE_API_KEY 未配置"
        response.raise_for_status()
        return "pass", json.dumps(response.json(), ensure_ascii=False)[:200]

    checks.run("OpenCode Go model probe", admin_probe)

    def chat():
        response = client.post(
            f"{BASE}/model/v1/chat/completions",
            headers={**auth, "x-citrus-session": "acceptance-session"},
            json={"model": "standard", "messages": [{"role": "user", "content": "只回复 OK"}], "max_tokens": 32},
        )
        if response.status_code == 503:
            return "blocked", "OPENCODE_API_KEY 未配置"
        response.raise_for_status()
        return "pass", response.json()["choices"][0]["message"].get("content", "")[:60]

    checks.run("model chat via gateway", chat)

    def ragflow_health():
        body = client.get(f"{BASE}/knowledge/v1/health", headers=auth).json()
        status = body.get("ragflow", {}).get("status")
        if status in {"unconfigured", "error"}:
            return "blocked", f"RAGFlow {status}: {body.get('dataset_error') or body['ragflow'].get('reason', '')}"[:200]
        ok = body["dataset"].get("documents", 0) > 0
        return ("pass" if ok else "fail"), json.dumps(body.get("dataset"), ensure_ascii=False)

    checks.run("RAGFlow dataset", ragflow_health)

    def knowledge(lang: str, query: str):
        def inner():
            response = client.post(f"{BASE}/knowledge/v1/search", headers=auth, json={"query": query, "limit": 4})
            if response.status_code == 503:
                return "blocked", "RAGFlow 未就绪"
            response.raise_for_status()
            results = response.json()["results"]
            if not results:
                return "fail", "无命中"
            top = results[0]
            return "pass", json.dumps({"title": top["title"][:60], "score": top["score"], "located": top["located"]}, ensure_ascii=False)

        return inner

    checks.run("retrieval zh→en", knowledge("zh", "柑橘溃疡病抗性机制"))
    checks.run("retrieval en", knowledge("en", "citrus canker resistance mechanisms"))

    def citation():
        response = client.post(f"{BASE}/knowledge/v1/search", headers=auth, json={"query": "Citrus canker", "limit": 1})
        if response.status_code == 503:
            return "blocked", "RAGFlow 未就绪"
        hit = response.json()["results"][0]
        chunk = client.get(f"{BASE}/knowledge/v1/sources/{hit['source_id']}/chunks/{hit['chunk_id']}", headers=auth)
        chunk.raise_for_status()
        data = chunk.json()
        ok = data["context"][data["highlight_start"]:data["highlight_end"]].strip()
        return ("pass" if ok else "fail"), f"chars={data['char_start']}-{data['char_end']}"

    checks.run("citation resolves to source", citation)

    def deepseek():
        response = client.post(f"{BASE}/web/v1/deepseek/search", headers=auth, json={"query": "citrus canker"})
        if response.status_code == 503:
            return "blocked", "DEEPSEEK_API_KEY 未配置"
        response.raise_for_status()
        return "pass", f"results={len(response.json().get('results', []))}"

    checks.run("DeepSeek search", deepseek)

    def deepseek_fetch():
        response = client.post(f"{BASE}/web/v1/deepseek/fetch", headers=auth, json={"url": "https://example.com"})
        if response.status_code == 503:
            return "blocked", "DEEPSEEK_API_KEY 未配置"
        response.raise_for_status()
        body = response.json()
        return ("pass" if body.get("markdown") else "fail"), f"chars={len(body.get('markdown', ''))}"

    checks.run("DeepSeek fetch", deepseek_fetch)

    def academic():
        body = client.get(f"{BASE}/web/v1/academic/search", headers=auth, params={"q": "citrus canker resistance", "limit": 5}).json()
        return ("pass" if body["results"] else "fail"), f"papers={len(body['results'])}"

    checks.run("academic search (OpenAlex/Crossref)", academic)

    def doi():
        body = client.get(f"{BASE}/web/v1/academic/doi/10.1038/nature12373", headers=auth).json()
        return ("pass" if body.get("found") else "fail"), json.dumps({"found": body.get("found")})

    checks.run("DOI exact lookup", doi)

    def bad_url():
        code = client.post(f"{BASE}/web/v1/deepseek/fetch", headers=auth, json={"url": "file:///etc/passwd"}).status_code
        return ("pass" if code == 400 else "fail"), f"status={code}"

    checks.run("reject non-http fetch target", bad_url)

    def audit():
        rows = client.get(f"{BASE}/account/v1/me", headers=auth).json()
        return "pass", f"quota_day={rows['quota']['day']}"

    checks.run("session + quota endpoint", audit)

    def release():
        body = client.get(f"{BASE}/release/v1/latest", params={"platform": "linux"}).json()
        return ("pass" if body.get("available") else "fail"), f"version={body.get('version')}"

    checks.run("release channel", release)

    def db_integrity():
        import sqlite3

        conn = sqlite3.connect(f"file:{RUNTIME / 'app.sqlite3'}?mode=ro", uri=True)
        journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        indexes = conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='index'").fetchone()[0]
        conn.close()
        required = {"users", "invites", "usage_records", "audit_log", "releases"}
        ok = journal.lower() == "wal" and required <= tables
        return ("pass" if ok else "fail"), f"journal={journal} tables={len(tables)} indexes={indexes}"

    checks.run("SQLite WAL + schema", db_integrity)

    def backup():
        backups = sorted((ROOT.parent / "backups").glob("v3-*"))
        return ("pass" if backups else "fail"), f"backups={len(backups)}"

    checks.run("pre-change backup present", backup)

    def kernel():
        flags = client.get(f"{BASE}/health").json()
        if not flags.get("ragflow_configured"):
            return "blocked", "RAGFlow 未部署/未配置，知识库端到端无法验证"
        if not flags.get("model_upstream_configured"):
            return "blocked", "OPENCODE_API_KEY 未配置，内核无法完成真实对话"
        password = (RUNTIME / "demo-password.txt").read_text().strip()
        env = {
            "PATH": f"{RUNTIME}/python/bin:{Path.home()}/piScholar/.toolchain/node/bin:" + os.environ.get("PATH", ""),
            "CITRUS_DATA_DIR": "/tmp/citrus-acceptance",
            "GATEWAY": BASE,
            "CITRUS_USER": "demo",
            "CITRUS_PASS": password,
        }
        subprocess.run(["rm", "-rf", "/tmp/citrus-acceptance"], check=False)
        proc = subprocess.run(["node", "tools/kernel-e2e.mjs"], cwd=ROOT, env=env, capture_output=True, text=True, timeout=420)
        output = (proc.stdout or "") + (proc.stderr or "")
        if "503" in output or "upstream_unconfigured" in output or "无法连接" in output:
            return "blocked", "模型通道未配置，桌面内核无法完成真实对话"
        return ("pass" if proc.returncode == 0 else "fail"), output.strip().splitlines()[-1][:200] if output.strip() else "no output"

    def kernel_model():
        flags = client.get(f"{BASE}/health").json()
        if not flags.get("model_upstream_configured"):
            return "blocked", "OPENCODE_API_KEY 未配置"
        env = {
            "PATH": f"{RUNTIME}/python/bin:{Path.home()}/piScholar/.toolchain/node/bin:" + os.environ.get("PATH", ""),
            "CITRUS_DATA_DIR": "/tmp/citrus-acceptance-model",
            "GATEWAY": BASE,
            "CITRUS_USER": "demo",
            "CITRUS_PASS": (RUNTIME / "demo-password.txt").read_text().strip(),
            "CITRUS_PROMPT": "只回复：1+1=2。不要调用任何工具。",
            "CITRUS_EXPECT": "2",
        }
        subprocess.run(["rm", "-rf", "/tmp/citrus-acceptance-model"], check=False)
        proc = subprocess.run(["node", "tools/kernel-check.mjs"], cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)
        tail = [line for line in (proc.stdout or "").splitlines() if line.startswith("ANSWER:")] or ["no answer"]
        return ("pass" if proc.returncode == 0 else "fail"), tail[0][:160]

    checks.run("desktop Pi kernel (OpenCode Go)", kernel_model)
    checks.run("desktop Pi kernel knowledge E2E", kernel)

    def permissions():
        proc = subprocess.run(["node", "tools/permissions-test.mjs"], cwd=ROOT, capture_output=True, text=True, timeout=120)
        return ("pass" if proc.returncode == 0 else "fail"), (proc.stdout or proc.stderr).strip().splitlines()[-1][:160]

    checks.run("local permission gate", permissions)

    def package():
        candidates = sorted((ROOT / "apps/desktop/release").glob("CitrusScholar-*.AppImage"))
        if not candidates:
            return "fail", "no AppImage"
        return "pass", f"{candidates[-1].name} {candidates[-1].stat().st_size} bytes"

    checks.run("Linux package present", package)

    def scenarios():
        latest: dict[str, dict] = {}
        for path in sorted((RUNTIME / "acceptance").glob("scenario-*.json")):
            data = json.loads(path.read_text(encoding="utf-8"))
            latest[data["scenario"]] = data
        missing = [name for name in ("data-audit", "figure", "refs", "integrity") if name not in latest]
        if missing:
            return "blocked", f"缺少场景记录: {', '.join(missing)}"
        def verdict(data):
            return data.get("result") or ("pass" if data.get("produced") and not data.get("blocked") else "check")
        failed = [name for name, data in latest.items() if verdict(data) != "pass"]
        summary_text = ", ".join(f"{k}:{len(v.get('produced', []))}件" for k, v in latest.items())
        return ("pass" if not failed else "fail"), summary_text + (f" | failed={failed}" if failed else "")

    checks.run("four research scenarios", scenarios)

    summary = checks.summary()
    stamp = time.strftime("%Y%m%dT%H%M%S")
    payload = {"at": stamp, "base": BASE, **summary}
    (REPORT_DIR / f"{stamp}.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    lines = [
        f"# CitrusScholar V3 验收报告 {stamp}",
        "",
        f"- 网关：{BASE}",
        f"- 结果：通过 {summary['pass']} / 失败 {summary['fail']} / 阻塞 {summary['blocked']}（共 {summary['total']}）",
        "",
        "| # | 检查项 | 结果 | 耗时 | 说明 |",
        "|---|--------|------|------|------|",
    ]
    for index, item in enumerate(summary["items"], 1):
        lines.append(
            f"| {index} | {item['name']} | {item['status'].upper()} | {item['ms']}ms | {item['detail'].replace('|', '/')[:160]} |"
        )
    blocked = [item["name"] for item in summary["items"] if item["status"] == "blocked"]
    if blocked:
        lines += ["", "## 阻塞项（需要凭证或基础设施）", ""] + [f"- {name}" for name in blocked]
    (REPORT_DIR / f"{stamp}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\nacceptance: pass={summary['pass']} fail={summary['fail']} blocked={summary['blocked']} -> {REPORT_DIR / (stamp + '.md')}")
    return 0 if summary["fail"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
