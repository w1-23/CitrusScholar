"""Verify the RAGFlow knowledge base and the cross-language retrieval contract.

  export PYTHONPATH=server
  python tools/ragflow_verify.py [--dataset CitrusScholar]

Checks:
  1. RAGFlow API reachable and the dataset exists;
  2. document/chunk counts are reported by RAGFlow itself;
  3. an English query and a Chinese query both return evidence;
  4. each returned citation resolves to the original Markdown with char offsets.

Exit code 0 only when every check passes. This is the real record — no mocks.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))

from app.config import load_settings  # noqa: E402
from app.knowledge.engine import RagflowEngine  # noqa: E402

import httpx  # noqa: E402


def to_english(question: str, settings) -> str:
    """Production path: the Pi agent turns a Chinese question into an English query."""
    payload = {
        "model": "deepseek-v4.1-flash",
        "messages": [
            {"role": "system", "content": "Translate the Chinese research question into one concise English literature search query. Output only the query."},
            {"role": "user", "content": question},
        ],
        "max_tokens": 256,
    }
    headers = {
        "Authorization": f"Bearer {settings.upstream_key}",
        "Content-Type": "application/json",
        "x-opencode-session": "citrus-verify",
    }
    with httpx.Client(timeout=60) as client:
        response = client.post(f"{settings.upstream_base}/chat/completions", json=payload, headers=headers)
    response.raise_for_status()
    return response.json()["choices"][0]["message"]["content"].strip().strip('"')

QUERIES = [
    ("en", "molecular mechanisms of citrus canker resistance"),
    ("en", "Citrus Huanglongbing detection PCR primers"),
    ("zh", "柑橘溃疡病抗性机制"),
    ("zh", "黄龙病检测方法"),
]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset", default="")
    parser.add_argument("--limit", type=int, default=3)
    args = parser.parse_args()
    settings = load_settings()
    if args.dataset:
        from dataclasses import replace

        settings = replace(settings, ragflow_dataset=args.dataset)
    engine = RagflowEngine(settings)
    report: dict = {"at": time.strftime("%Y%m%dT%H%M%S"), "base": settings.ragflow_base, "checks": []}

    def check(name: str, ok: bool, detail) -> None:
        report["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
        print(("PASS " if ok else "FAIL ") + name + " :: " + json.dumps(detail, ensure_ascii=False)[:300])

    health = engine.health()
    check("ragflow reachable", health["ragflow"].get("status") == "ok", health["ragflow"])
    check("dataset present", bool(health["dataset"].get("dataset")), health["dataset"])
    check("dataset has documents", int(health["dataset"].get("documents") or 0) > 0, health["dataset"])
    check("mapping covers corpus", health["mapping"]["documents"] > 0, health["mapping"])

    for lang, query in QUERIES:
        effective = query
        if lang == "zh" and settings.upstream_key:
            try:
                effective = to_english(query, settings)
                print(f"zh→en query: {effective}")
            except Exception as exc:  # noqa: BLE001
                print(f"zh→en failed: {exc}")
        try:
            hits = engine.search(effective, limit=args.limit)
        except Exception as exc:  # noqa: BLE001 - report real failure
            check(f"search[{lang}] {query}", False, str(exc)[:200])
            continue
        sample = [
            {"title": hit.title[:70], "score": round(hit.score, 4), "located": hit.located,
             "chars": [hit.char_start, hit.char_end]}
            for hit in hits
        ]
        check(f"search[{lang}] {query} → {effective[:60]}", bool(hits), sample)
        if hits:
            hit = hits[0]
            try:
                ctx = engine.chunk_context(hit.source_id, hit.chunk_id)
                ok = ctx["located"] and ctx["context"][ctx["highlight_start"]:ctx["highlight_end"]].strip()
                check(f"citation resolves[{lang}]", bool(ok),
                      {"source": hit.source_id, "chars": [ctx["char_start"], ctx["char_end"]]})
            except Exception as exc:  # noqa: BLE001
                check(f"citation resolves[{lang}]", False, str(exc)[:200])

    out = ROOT / ".runtime" / "acceptance"
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"ragflow-verify-{report['at']}.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    passed = sum(1 for item in report["checks"] if item["ok"])
    print(f"\n{passed}/{len(report['checks'])} checks passed -> {path}")
    return 0 if passed == len(report["checks"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
