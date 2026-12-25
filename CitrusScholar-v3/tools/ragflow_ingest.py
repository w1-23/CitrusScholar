"""Ingest the Markdown corpus into RAGFlow (official API) and build the citation map.

Usage:
  export PYTHONPATH=server
  python tools/ragflow_ingest.py --dataset CitrusScholar --workers 4 [--limit 20] [--reparse]

Resumable: documents whose sha256 already matches the map are skipped. Parsing is
triggered through `POST /api/v1/datasets/{id}/chunks` and polled until RAGFlow
reports DONE/FAIL. Every result is written to .runtime/ragflow-ingest.jsonl.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))

from app.config import load_settings  # noqa: E402
from app.knowledge.mapping import CorpusMap  # noqa: E402
from app.knowledge.ragflow import RagflowClient  # noqa: E402
from app.knowledge.textmeta import extract_metadata, title_of  # noqa: E402

BATCH = 20


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def log(line: str) -> None:
    print(line, flush=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset", default="CitrusScholar")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--reparse", action="store_true", help="re-upload even when sha256 matches")
    args = parser.parse_args()

    settings = load_settings()
    if not settings.ragflow_key:
        log("缺少 RAGFLOW_API_KEY：请先部署 RAGFlow 并把 Key 写入 .runtime/env")
        return 2
    client = RagflowClient(settings.ragflow_base, settings.ragflow_key)
    corpus = Path(settings.corpus_dir)
    if not corpus.is_dir():
        log(f"语料目录不存在: {corpus}")
        return 2

    dataset = client.find_dataset(args.dataset)
    if dataset is None:
        dataset = client.create_dataset(args.dataset, description="CitrusScholar V3 科研语料（Markdown）")
        log(f"已创建数据集 {args.dataset}: {dataset.get('id')}")
    dataset_id = str(dataset["id"])
    corpus_map = CorpusMap(settings.ragflow_map_db)
    corpus_map.set_meta("dataset_id", dataset_id)

    files = sorted(p for p in corpus.rglob("*.md") if p.is_file())
    if args.limit:
        files = files[: args.limit]
    known = corpus_map.existing()
    queue: list[tuple[Path, str, str]] = []
    resume_parse: list[str] = []
    for path in files:
        relative = str(path.relative_to(corpus))
        digest = sha256(path)
        prior = known.get(relative)
        if prior and prior["sha256"] == digest and not args.reparse:
            if prior.get("parsed_at"):
                continue
            # Uploaded before a crash/reboot: reuse the document, only re-trigger parsing.
            resume_parse.append(prior["doc_id"])
            continue
        queue.append((path, relative, digest))
    log(f"语料 {len(files)} 篇，待上传 {len(queue)} 篇（其余已入库且未变更）")

    journal = open(settings.runtime_dir / "ragflow-ingest.jsonl", "a", encoding="utf-8")
    started = time.time()
    uploaded: list[tuple[str, Path, str, str]] = []  # doc_id, path, relative, sha

    def upload_one(item: tuple[Path, str, str]):
        path, relative, digest = item
        doc = client.upload(dataset_id, path, display_name=relative)
        return doc.get("id"), path, relative, digest, doc

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = {pool.submit(upload_one, item): item for item in queue}
        done = 0
        for future in as_completed(futures):
            path, relative, digest = futures[future]
            done += 1
            try:
                doc_id, _, _, _, doc = future.result()
                text = path.read_text(encoding="utf-8", errors="replace")
                meta = extract_metadata(text)
                corpus_map.upsert(
                    doc_id=str(doc_id),
                    relative_path=relative,
                    sha256=digest,
                    title=title_of(text, path.stem)[:300],
                    year=meta["year"],
                    doi=meta["doi"],
                )
                uploaded.append((str(doc_id), path, relative, digest))
                journal.write(json.dumps({"event": "upload", "doc_id": doc_id, "path": relative, "ok": True}) + "\n")
            except Exception as exc:  # noqa: BLE001 - keep ingesting the rest
                journal.write(json.dumps({"event": "upload", "path": relative, "ok": False, "error": str(exc)[:300]}) + "\n")
                log(f"上传失败 {relative}: {exc}")
            if done % 50 == 0:
                log(f"uploaded {done}/{len(queue)} ({time.time() - started:.0f}s)")

    if resume_parse:
        log(f"续跑：对 {len(resume_parse)} 篇已上传文档补触发解析")
        for offset in range(0, len(resume_parse), BATCH):
            try:
                client.parse(dataset_id, resume_parse[offset: offset + BATCH])
            except Exception as exc:  # already running / parse conflict
                log(f"续跑解析跳过一批: {str(exc)[:120]}")
    log(f"上传完成 {len(uploaded)} 篇，开始触发解析…")
    for offset in range(0, len(uploaded), BATCH):
        batch = uploaded[offset: offset + BATCH]
        try:
            client.parse(dataset_id, [doc_id for doc_id, _, _, _ in batch])
        except Exception as exc:
            log(f"解析触发跳过一批: {str(exc)[:120]}")
        log(f"已触发解析 {offset + len(batch)}/{len(uploaded)}")
    if uploaded:
        result = client.wait_parsed(dataset_id, {doc_id for doc_id, _, _, _ in uploaded}, log=log)
        failures = {k: v for k, v in result.items() if (v.get("run") or "").upper() not in {"DONE"}}
        for doc_id, doc in result.items():
            journal.write(json.dumps({"event": "parse", "doc_id": doc_id, "status": doc.get("run"),
                                      "progress": doc.get("progress")}) + "\n")
        log(f"解析结束：成功 {len(result) - len(failures)}，失败/超时 {len(failures)}")
        for doc_id in result:
            try:
                corpus_map.set_chunks(doc_id, len(client.chunks(dataset_id, doc_id)))
            except Exception:  # noqa: BLE001
                pass

    counts = corpus_map.counts()
    corpus_map.set_meta("corpus_version", f"ragflow-{time.strftime('%Y%m%dT%H%M%S')}")
    journal.close()
    log(f"映射表：{counts['documents']} 篇（已解析 {counts['parsed']}），耗时 {time.time() - started:.0f}s")
    return 0 if not uploaded else 0


if __name__ == "__main__":
    raise SystemExit(main())
