from __future__ import annotations

import asyncio
import ipaddress
import mimetypes
import socket
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from app.core.models import Asset, Modality
from app.unpackers.base import BaseUnpacker, UnpackContext

# 可注入自定义下载函数（便于单测离线验证）: fn(url, dest_dir) -> (local_file_path, content_type)
RemoteFetchFn = Callable[[str, Path], tuple[Path, str]]

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
AUDIO_EXTS = {".wav", ".mp3", ".m4a", ".flac", ".ogg", ".aac"}
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".flv"}
DOC_EXTS = {".csv", ".tsv", ".pdf"}
MEDIA_EXTS = IMAGE_EXTS | AUDIO_EXTS | VIDEO_EXTS | DOC_EXTS

# RFC 2606 保留文档/测试域名（非真实 OSS/CDN，避免无意义外网请求与单测阻塞）
_RESERVED_DUMMY_HOSTS = {"example.com", "example.org", "example.net"}
_RESERVED_DUMMY_SUFFIXES = (".example.com", ".example.org", ".example.net", ".test", ".invalid")


def _is_non_public_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_remote_url(
    url: str, *, allow_private: bool = False
) -> tuple[bool, str]:
    """
    SSRF 安全校验：
    1. 仅允许 http / https 协议（阻止 file:// / gopher:// / ftp://）
    2. 禁止空主机、localhost、内网网段、环回地址、云厂商元数据 IP (169.254.169.254)
    3. 通过 DNS 解析检查所有目标 IP，防域名解析到内网 IP 绕过
    """
    parsed = urlparse(url)
    if parsed.scheme.lower() not in {"http", "https"}:
        return False, "ssrf_disallowed_scheme"

    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False, "ssrf_empty_host"

    if not allow_private:
        if host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
            return False, "ssrf_private_host"
        try:
            ipaddress.ip_address(host)
        except ValueError:
            # 普通域名，走下方 DNS 解析后再校验全部 IP
            pass
        else:
            if _is_non_public_ip(host):
                return False, "ssrf_private_ip"
            return True, "ok"

        # DNS 解析校验（捕获内网域名或 DNS 指向 127.0.0.1 / 169.254.169.254）
        try:
            infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
        except OSError:
            return False, "dns_resolve_failed"

        resolved_ips = {info[4][0] for info in infos if info[4]}
        if not resolved_ips or any(_is_non_public_ip(ip) for ip in resolved_ips):
            return False, "ssrf_private_ip"

    return True, "ok"


def _guess_modality(url: str, content_type: str, guessed_hint: str | None = None) -> Modality | None:
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    if ct.startswith("image/"):
        return Modality.IMAGE
    if ct.startswith("video/"):
        return Modality.VIDEO
    if ct.startswith("audio/"):
        return Modality.AUDIO
    if ct in {"application/pdf", "text/csv", "text/tab-separated-values"}:
        return Modality.DOCUMENT

    suffix = Path(urlparse(url).path).suffix.lower()
    if suffix in IMAGE_EXTS:
        return Modality.IMAGE
    if suffix in VIDEO_EXTS:
        return Modality.VIDEO
    if suffix in AUDIO_EXTS:
        return Modality.AUDIO
    if suffix in DOC_EXTS:
        return Modality.DOCUMENT

    hint_map = {
        "image": Modality.IMAGE,
        "video": Modality.VIDEO,
        "audio": Modality.AUDIO,
        "document": Modality.DOCUMENT,
    }
    return hint_map.get((guessed_hint or "").lower())


def _pick_suffix(url: str, content_type: str) -> str:
    url_suffix = Path(urlparse(url).path).suffix.lower()
    if url_suffix in MEDIA_EXTS:
        return url_suffix
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    if ct == "text/csv":
        return ".csv"
    if ct == "text/tab-separated-values":
        return ".tsv"
    ext = mimetypes.guess_extension(ct) or ".bin"
    return ".jpg" if ext == ".jpe" else ext


class UrlMediaUnpacker(BaseUnpacker):
    """
    OSS / S3 / CDN 远程媒体 URL 安全流式拉取拆包插件：
    - 业务方无需通过 HTTP 表单上传几百 MB 大视频，直接传对象存储 URL 即可自动拉取并递归拆包审核！
    - 安全防线 1（防 SSRF）：校验协议与 DNS 解析后的全部 IP，拒绝 127.0.0.1 / 内网 / 169.254.169.254 及重定向跳转绕过；
    - 安全防线 2（防 OOM / 磁盘打爆）：纯流式分块落盘，严格限制 max_bytes（默认 50MB）与超时时间；
    - 产出标准 IMAGE / VIDEO / AUDIO / DOCUMENT 子节点，后续自动接力 FFmpeg 抽帧去重、RapidOCR、dHash、L0/L1/L2！
    """

    name = "url_media"

    def __init__(
        self,
        max_bytes: int = 50 * 1024 * 1024,
        timeout_sec: float = 15.0,
        allow_private_urls: bool = False,
        max_redirects: int = 3,
        fetch_fn: RemoteFetchFn | None = None,
    ) -> None:
        self.max_bytes = max(1024, max_bytes)
        self.timeout_sec = timeout_sec
        self.allow_private_urls = allow_private_urls
        self.max_redirects = max_redirects
        self._custom_fetch_fn = fetch_fn

    def can_handle(self, asset: Asset) -> bool:
        if asset.modality != Modality.URL or not asset.url:
            return False
        parsed = urlparse(asset.url)
        if parsed.scheme.lower() not in {"http", "https"}:
            return False
        suffix = Path(parsed.path).suffix.lower()
        hint = str(asset.metadata.get("guessed_modality", "")).lower()
        return suffix in MEDIA_EXTS or hint in {"image", "video", "audio", "document"}

    async def unpack(self, asset: Asset, ctx: UnpackContext) -> list[Asset]:
        assert asset.url is not None
        url = asset.url.strip()

        # 跳过 RFC 2606 文档占位域名（除非单测显式注入 fetch_fn）
        host = (urlparse(url).hostname or "").lower()
        if self._custom_fetch_fn is None and (
            host in _RESERVED_DUMMY_HOSTS or host.endswith(_RESERVED_DUMMY_SUFFIXES)
        ):
            asset.metadata["remote_fetch_skipped"] = "reserved_dummy_domain"
            return []

        dest_dir = ctx.ensure_work_dir() / "remote_media"
        dest_dir.mkdir(parents=True, exist_ok=True)

        if self._custom_fetch_fn is not None:
            ok, reason = validate_remote_url(url, allow_private=self.allow_private_urls)
            if not ok:
                asset.metadata["remote_fetch_blocked"] = reason
                return []
            saved_path, content_type = await asyncio.to_thread(
                self._custom_fetch_fn, url, dest_dir
            )
            return self._emit_child(asset, saved_path, content_type, ctx)

        saved_path, content_type, err = await self._download_stream(url, dest_dir)
        if err or saved_path is None:
            asset.metadata["remote_fetch_error"] = err or "download_failed"
            return []

        return self._emit_child(asset, saved_path, content_type, ctx)

    def _emit_child(
        self, asset: Asset, saved_path: Path, content_type: str, ctx: UnpackContext
    ) -> list[Asset]:
        if not saved_path.is_file():
            return []
        ctx.extracted_files.append(saved_path)
        modality = _guess_modality(
            asset.url or "", content_type, asset.metadata.get("guessed_modality")
        )
        if modality is None:
            return []

        asset.metadata["remote_fetched"] = True
        asset.metadata["remote_content_type"] = content_type
        asset.metadata["remote_bytes"] = saved_path.stat().st_size
        return [
            Asset(
                modality=modality,
                source_path=f"{asset.source_path}#remote_media",
                file_path=str(saved_path),
                metadata={
                    "source_url": asset.url,
                    "content_type": content_type,
                },
            )
        ]

    async def _download_stream(
        self, start_url: str, dest_dir: Path
    ) -> tuple[Path | None, str, str | None]:
        current_url = start_url
        async with httpx.AsyncClient(
            timeout=self.timeout_sec,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            for _ in range(self.max_redirects + 1):
                ok, reason = await asyncio.to_thread(
                    validate_remote_url, current_url, allow_private=self.allow_private_urls
                )
                if not ok:
                    return None, "", reason

                try:
                    async with client.stream("GET", current_url) as resp:
                        if resp.status_code in {301, 302, 303, 307, 308}:
                            loc = resp.headers.get("location")
                            if not loc:
                                return None, "", "redirect_without_location"
                            current_url = urljoin(current_url, loc)
                            continue

                        if resp.status_code >= 400:
                            return None, "", f"http_{resp.status_code}"

                        cl_header = resp.headers.get("content-length")
                        if cl_header and cl_header.isdigit() and int(cl_header) > self.max_bytes:
                            return None, "", "exceeds_max_bytes"

                        content_type = resp.headers.get("content-type", "")
                        suffix = _pick_suffix(current_url, content_type)
                        out_path = dest_dir / f"remote_{uuid.uuid4().hex[:10]}{suffix}"

                        written = 0
                        with open(out_path, "wb") as f:
                            async for chunk in resp.aiter_bytes(chunk_size=65536):
                                written += len(chunk)
                                if written > self.max_bytes:
                                    f.close()
                                    out_path.unlink(missing_ok=True)
                                    return None, "", "exceeds_max_bytes"
                                f.write(chunk)

                        return out_path, content_type, None
                except httpx.HTTPError as exc:
                    return None, "", f"http_error:{type(exc).__name__}"

        return None, "", "too_many_redirects"
