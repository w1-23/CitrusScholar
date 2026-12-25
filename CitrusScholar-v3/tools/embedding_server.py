"""OpenAI-compatible embedding endpoint backed by the local E5 ONNX model on GPU.

RAGFlow's CPU image cannot run CUDA embeddings, so this service exposes the same
multilingual E5 snapshot RAGFlow would otherwise run, on GPU 1. RAGFlow is then
configured with the "OpenAI-API-Compatible" provider pointing here.

  python tools/embedding_server.py --port 9300 --device cuda
  curl -s localhost:9300/v1/embeddings -H 'Content-Type: application/json' \
       -d '{"model":"e5-large","input":["citrus canker resistance"]}'
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))
sys.path.insert(0, str(ROOT / ".runtime" / "archive" / "local-retrieval"))

from fastapi import FastAPI, Request  # noqa: E402
from pydantic import BaseModel  # noqa: E402

from app.config import load_settings  # noqa: E402


class EmbeddingRequest(BaseModel):
    model: str = "e5-large"
    input: str | list[str]
    encoding_format: str | None = None


class BgeM3Onnx:
    """BGE-M3 dense embeddings via ONNX Runtime (CLS pooling + L2 norm)."""

    def __init__(self, model_dir: Path, deps_dir: str, device: str = "cuda", batch_size: int = 8, max_length: int = 1024):
        if deps_dir and Path(deps_dir).is_dir():
            sys.path.insert(0, deps_dir)
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer

        self.np = np
        self.device = device
        self.batch_size = batch_size
        provider = "CUDAExecutionProvider" if device == "cuda" else "CPUExecutionProvider"
        if provider not in ort.get_available_providers():
            raise SystemExit(f"onnxruntime has no {provider}")
        if device == "cuda" and hasattr(ort, "preload_dlls"):
            try:
                ort.preload_dlls(directory="")
            except Exception:
                pass
        options = ort.SessionOptions()
        options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        self.session = ort.InferenceSession(str(Path(model_dir) / "model.onnx"), sess_options=options, providers=[provider])
        self.inputs = {item.name for item in self.session.get_inputs()}
        self.output_names = [item.name for item in self.session.get_outputs()]
        self.tokenizer = Tokenizer.from_file(str(Path(model_dir) / "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=max_length)
        self.tokenizer.enable_padding(pad_id=1, pad_token="<pad>")
        self.dimension = 1024

    def embed(self, texts: list[str], query: bool = False) -> list[list[float]]:
        np = self.np
        vectors: list[list[float]] = []
        for offset in range(0, len(texts), self.batch_size):
            batch = texts[offset: offset + self.batch_size]
            encoded = self.tokenizer.encode_batch(batch)
            attention = np.asarray([row.attention_mask for row in encoded], dtype=np.int64)
            feed = {
                "input_ids": np.asarray([row.ids for row in encoded], dtype=np.int64),
                "attention_mask": attention,
            }
            if "token_type_ids" in self.inputs:
                feed["token_type_ids"] = np.asarray([row.type_ids for row in encoded], dtype=np.int64)
            hidden = self.session.run(self.output_names[:1], feed)[0]
            pooled = hidden[:, 0, :]  # BGE-M3 dense = CLS
            norms = np.linalg.norm(pooled, axis=1, keepdims=True)
            norms[norms == 0] = 1.0
            vectors.extend((pooled / norms).astype("float32").tolist())
        return vectors


def build(device: str):
    from embeddings import LocalE5  # archived module, reused as-is

    load_settings()
    backend = os.environ.get("CITRUS_EMBED_BACKEND", "e5")
    if backend == "bge-m3":
        directory = os.environ.get("CITRUS_BGE_M3_DIR", str(ROOT / ".runtime" / "models" / "bge-m3-onnx"))
        deps = os.environ.get("CITRUS_V3_EMBED_DEPS", "")
        bge = BgeM3Onnx(Path(directory), deps, device=device, batch_size=int(os.environ.get("CITRUS_EMBED_BATCH", "8")))
        app = FastAPI(title="CitrusScholar BGE-M3 Embeddings", version="1.0")

        @app.get("/health")
        def health_bge() -> dict:
            return {"status": "ok", "device": bge.device, "dimension": bge.dimension, "backend": "bge-m3-onnx"}

        @app.get("/v1/models")
        def models_bge() -> dict:
            return {"object": "list", "data": [{"id": "bge-m3", "object": "model", "owned_by": "citrus"}]}

        @app.post("/v1/embeddings")
        def embeddings_bge(body: EmbeddingRequest) -> dict:
            texts = [body.input] if isinstance(body.input, str) else body.input
            vectors = bge.embed(texts)
            tokens = sum(len(text.split()) for text in texts)
            return {
                "object": "list",
                "model": body.model,
                "data": [{"object": "embedding", "index": i, "embedding": v} for i, v in enumerate(vectors)],
                "usage": {"prompt_tokens": tokens, "total_tokens": tokens},
            }

        return app

    model_dir = os.environ.get("CITRUS_V3_EMBED_MODEL", "")
    deps_dir = os.environ.get("CITRUS_V3_EMBED_DEPS", "")
    if not model_dir or not Path(model_dir).is_dir():
        raise SystemExit("set CITRUS_V3_EMBED_MODEL to the E5 ONNX snapshot directory")
    model = LocalE5(model_dir, deps_dir, device=device, batch_size=16)
    app = FastAPI(title="CitrusScholar E5 Embeddings", version="1.0")

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok", "device": model.device, "dimension": model.dimension}

    @app.get("/v1/models")
    def models() -> dict:
        return {"object": "list", "data": [{"id": "e5-large", "object": "model", "owned_by": "citrus"}]}

    @app.post("/v1/embeddings")
    def embeddings(body: EmbeddingRequest) -> dict:
        texts = [body.input] if isinstance(body.input, str) else body.input
        vectors = model.embed(texts, query=False)
        tokens = sum(len(text.split()) for text in texts)
        return {
            "object": "list",
            "model": body.model,
            "data": [{"object": "embedding", "index": i, "embedding": v} for i, v in enumerate(vectors)],
            "usage": {"prompt_tokens": tokens, "total_tokens": tokens},
        }

    return app


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=9300)
    parser.add_argument("--host", default=os.environ.get("CITRUS_EMBED_HOST", "127.0.0.1"))
    parser.add_argument("--device", default=os.environ.get("CITRUS_EMBED_DEVICE", "cuda"))
    args = parser.parse_args()
    import uvicorn

    uvicorn.run(build(args.device), host=args.host, port=args.port, log_level="info")
    return 0


app = None

if __name__ == "__main__":
    raise SystemExit(main())
