"""Controlled RAGFlow parsing: small batches with a host-load gate.

The 4911-document full parse queued at once drove the host to ~75 cores and it
rebooted. This tool parses in bounded batches, watches load average, and pauses
when the machine is busy, so V1/V2/Workbench keep running.

  python tools/ragflow_batch_parse.py --dataset CitrusScholar --batch 40 --max-batches 2
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))

from app.config import load_settings  # noqa: E402
from app.knowledge.ragflow import RagflowClient  # noqa: E402


def load1() -> float:
    return os.getloadavg()[0]


def pending_docs(client: RagflowClient, dataset: str) -> list[dict]:
    out = []
    page = 1
    while True:
        payload = client.request(
            "GET", f"/datasets/{dataset}/documents",
            params={"page": page, "page_size": 100, "orderby": "create_time", "desc": False},
        )
        docs = (payload.get("data") or {}).get("docs") or []
        if not docs:
            break
        for doc in docs:
            progress = float(doc.get("progress") or 0)
            run = (doc.get("run") or "").upper()
            if progress < 1.0 and run not in {"DONE", "RUNNING"}:
                out.append(doc)
        page += 1
        if len(docs) < 100:
            break
    return out


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset", default="")
    parser.add_argument("--batch", type=int, default=40)
    parser.add_argument("--max-batches", type=int, default=0)
    parser.add_argument("--load-limit", type=float, default=140.0)
    parser.add_argument("--timeout", type=int, default=900)
    args = parser.parse_args()

    settings = load_settings()
    client = RagflowClient(settings.ragflow_base, settings.ragflow_key)
    dataset = settings.ragflow_dataset or client.find_dataset(args.dataset or "CitrusScholar")["id"]
    todo = pending_docs(client, dataset)
    print(f"pending documents: {len(todo)} (load1={load1():.1f})", flush=True)
    batches = 0
    while todo and (not args.max_batches or batches < args.max_batches):
        if load1() > args.load_limit:
            print(f"load {load1():.1f} > {args.load_limit}, sleeping 60s", flush=True)
            time.sleep(60)
            continue
        chunk = [doc["id"] for doc in todo[: args.batch]]
        todo = todo[args.batch:]
        batches += 1
        try:
            client.parse(dataset, chunk)
        except Exception as exc:  # noqa: BLE001
            print(f"parse trigger rejected: {str(exc)[:120]}", flush=True)
        started = time.time()
        while time.time() - started < args.timeout:
            time.sleep(15)
            docs = {d["id"]: d for d in client.all_documents(dataset)}
            finished = sum(1 for doc_id in chunk if float((docs.get(doc_id) or {}).get("progress") or 0) >= 1.0)
            if finished == len(chunk):
                break
        counts = client.dataset(dataset)
        print(
            f"batch {batches}: {len(chunk)} docs, chunks={counts.get('chunk_count')} load1={load1():.1f}",
            flush=True,
        )
    print(json.dumps({"batches": batches, "remaining": len(todo), "load1": round(load1(), 1)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
