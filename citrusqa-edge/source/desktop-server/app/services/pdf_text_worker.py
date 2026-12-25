"""Read text only from bounded PDF bytes on stdin. Invoked as an isolated process."""
from __future__ import annotations

import io
import json
import resource
import sys

MAX_BYTES = 2 * 1024 * 1024
MAX_PAGES = 20


def main() -> None:
    resource.setrlimit(resource.RLIMIT_AS, (384 * 1024 * 1024,) * 2)
    resource.setrlimit(resource.RLIMIT_CPU, (3, 4))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    from pypdf import PdfReader

    limit = min(60000, max(1, int(sys.argv[1])))
    data = sys.stdin.buffer.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES or not data.startswith(b"%PDF-"):
        sys.exit(2)
    reader = PdfReader(io.BytesIO(data), strict=True)
    if reader.is_encrypted:
        sys.exit(2)
    pages = reader.pages
    title = str((reader.metadata or {}).get("/Title") or "")[:300]
    parts: list[str] = []
    size = 0
    truncated = len(pages) > MAX_PAGES
    for page in pages[:MAX_PAGES]:
        text = (page.extract_text() or "").replace("\x00", "").strip()
        if not text:
            continue
        segment = ("\n\n" if parts else "") + text
        available = limit - size
        if len(segment) > available:
            parts.append(segment[:available])
            truncated = True
            break
        parts.append(segment)
        size += len(segment)
    sys.stdout.buffer.write(json.dumps({"title": title, "markdown": "".join(parts), "truncated": truncated}, ensure_ascii=False).encode("utf-8"))


if __name__ == "__main__":
    main()
