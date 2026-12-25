"""Public site endpoints: configuration, Desktop installer manifests, health."""

from __future__ import annotations

import json
import re
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse

from ..deps import state_of
from ..errors import ApiError, not_found
from .internal import load_official_catalog

router = APIRouter(tags=["site"])

_PLATFORMS = ("windows", "linux")


@router.get("/api/site/config")
async def site_config(request: Request) -> dict:
    state = state_of(request)
    config = state.settings.public_site_config()
    try:
        official = await load_official_catalog(request)
    except ApiError:
        official = {"default_tier": None, "models": []}
    default_model = next((model for model in official["models"] if model["model_id"] == official["default_tier"]), {})
    thinking_levels = default_model.get("thinking_levels", [])
    config.update(
        official_models=official["models"],
        official_default_model_tier=official["default_tier"],
        official_thinking_levels=thinking_levels,
        official_default_thinking_level="low" if "low" in thinking_levels else None,
    )
    config["legacy_admin_enabled"] = not bool(state.db.invitation_ledger)
    config["suggestions"] = [
        "柑橘黄龙病有哪些检测方法？各方法的灵敏度如何？",
        "CRISPR/Cas9 在柑橘抗病育种中的最新进展",
        "柑橘溃疡病抗性机制的关键证据有哪些？",
        "请总结柑橘砧木抗旱性的研究现状",
    ]
    config["knowledge_ready"] = state.retrieval.configured
    config["desktop_name"] = "CitrusScholar Desktop"
    config["product_name"] = "CitrusScholar"
    config["product"] = "CitrusScholar Web"
    return config


@router.get("/api/site/downloads")
def downloads(request: Request) -> dict:
    state = state_of(request)
    root = state.settings.desktop_release_dir
    rows: list[dict] = []
    for platform in _PLATFORMS:
        manifest = _manifest(root, platform)
        if manifest:
            rows.append(
                {
                    "platform": platform,
                    "version": manifest.get("version", ""),
                    "file": manifest.get("file", ""),
                    "bytes": manifest.get("bytes", 0),
                    "sha256": manifest.get("sha256", ""),
                    "published_at": manifest.get("published_at", 0),
                    "notes": manifest.get("notes", ""),
                    "url": f"/api/downloads/{platform}/{manifest.get('file', '')}",
                }
            )
    return {"downloads": rows, "desktop_version": state.settings.desktop_version}


_UPDATE_MANIFESTS = {"latest.yml"}
_UPDATE_ARTIFACT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*-\d+\.\d+\.\d+[A-Za-z0-9_.-]*\.(?:exe|zip)(?:\.blockmap)?")


@router.api_route("/api/downloads/update/{filename}", methods=["GET", "HEAD"], include_in_schema=False)
def update_download(filename: str, request: Request) -> FileResponse:
    is_manifest = filename in _UPDATE_MANIFESTS
    if not is_manifest and not _UPDATE_ARTIFACT.fullmatch(filename):
        raise not_found("更新文件不存在")
    file = _installer(state_of(request).settings.desktop_release_dir, "update", filename)
    if file is None or (is_manifest and file.stat().st_size > 64 * 1024):
        raise not_found("更新文件尚未发布")
    if is_manifest:
        return FileResponse(file, media_type="application/yaml", headers={"Cache-Control": "no-store"})
    return FileResponse(file, media_type="application/octet-stream", headers={"Cache-Control": "public, max-age=31536000, immutable"})


@router.get("/api/downloads/{platform}/{filename}")
def download(platform: str, filename: str, request: Request) -> FileResponse:
    state = state_of(request)
    if platform not in _PLATFORMS:
        raise not_found("未知平台")
    manifest = _manifest(state.settings.desktop_release_dir, platform)
    if not manifest or manifest.get("file") != filename:
        raise not_found("安装包不存在")
    path = _installer(state.settings.desktop_release_dir, platform, filename)
    if path is None:
        raise not_found("安装包尚未发布")
    return FileResponse(
        path,
        media_type="application/octet-stream",
        filename=filename,
        headers={"X-Checksum-SHA256": str(manifest.get("sha256", ""))},
    )


def _installer(root: Path, platform: str, filename: str) -> Path | None:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,199}", filename):
        return None
    try:
        directory = root.resolve(strict=True) / "stable" / platform
        path = (directory / filename).resolve(strict=True)
        if path.parent != directory or not path.is_file():
            return None
        return path
    except (OSError, RuntimeError):
        return None


def _manifest(root: Path, platform: str) -> dict | None:
    path = root / f"{platform}-stable.json"
    try:
        if path.stat().st_size > 64 * 1024:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("file"), str):
            return None
        checksum = data.get("sha256")
        if not isinstance(checksum, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", checksum):
            return None
        installer = _installer(root, platform, data["file"])
        if installer is None or data.get("bytes") != installer.stat().st_size:
            return None
        return data
    except (OSError, ValueError, RecursionError):
        return None
