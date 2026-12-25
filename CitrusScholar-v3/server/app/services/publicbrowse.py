"""Bounded, credential-free reading of public HTML and plain text."""
from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from html.parser import HTMLParser

import httpx

from ..errors import ApiError
from . import pdf_text

MAX_BYTES = 1024 * 1024
MAX_REDIRECTS = 3
TOTAL_SECONDS = 14
_ALLOWED_TYPES = {"text/html", "application/xhtml+xml", "text/plain", "text/markdown"}
_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.IGNORECASE | re.ASCII)
_V6_TRANSITION = tuple(ipaddress.ip_network(n) for n in ("64:ff9b::/96", "64:ff9b:1::/48", "2001::/32", "2002::/16"))


def _bad_url() -> ApiError:
    return ApiError("bad_url", "只支持标准端口的公开 HTTP/HTTPS 链接", 400)


def public_url(value: str) -> httpx.URL:
    if not value or len(value) > 8192 or "\\" in value or any(ord(c) <= 32 or ord(c) == 127 for c in value):
        raise _bad_url()
    try:
        url = httpx.URL(value)
        host = url.raw_host.decode("ascii")
        authority = value.partition("://")[2].split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
        if (not authority or "@" in authority or url.scheme not in {"http", "https"} or not host
                or url.port not in {None, 443 if url.scheme == "https" else 80}):
            raise _bad_url()
        if "%" in host or host.endswith(".") or len(host) > 253:
            raise _bad_url()
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            labels = host.lower().split(".")
            if (len(labels) < 2 or labels[-1].isdigit() or not all(_HOST_LABEL.fullmatch(x) for x in labels)
                    or labels[-1] in {"localhost", "local", "internal", "onion", "home", "lan", "arpa"}):
                raise _bad_url() from None
        else:
            if not _public_ip(ip):
                raise _bad_url()
        return url.copy_with(fragment=None)
    except (httpx.InvalidURL, ValueError):
        raise _bad_url() from None


def _public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if not ip.is_global or ip.is_multicast or ip.is_reserved:
        return False
    return not isinstance(ip, ipaddress.IPv6Address) or (
        ip.ipv4_mapped is None and not ip.is_site_local and not any(ip in net for net in _V6_TRANSITION)
    )


async def validated_addresses(url: httpx.URL) -> tuple[str, ...]:
    host = url.raw_host.decode("ascii")
    try:
        direct = ipaddress.ip_address(host)
    except ValueError:
        try:
            rows = await asyncio.get_running_loop().getaddrinfo(
                host + ".", url.port or (443 if url.scheme == "https" else 80),
                type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP,
            )
            addresses = tuple(dict.fromkeys(ipaddress.ip_address(row[4][0]) for row in rows))
        except (OSError, ValueError):
            raise ApiError("browse_unavailable", "网页地址无法解析", 502) from None
    else:
        addresses = (direct,)
    if not addresses or not all(_public_ip(ip) for ip in addresses):
        raise _bad_url()
    return tuple(str(ip) for ip in addresses)


class _VisibleText(HTMLParser):
    _HIDDEN = {"script", "style", "template", "noscript", "svg", "iframe", "form", "object"}
    _BLOCK = {"article", "aside", "blockquote", "br", "div", "h1", "h2", "h3", "h4", "h5", "h6",
              "hr", "li", "main", "p", "pre", "section", "table", "td", "th", "tr"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title: list[str] = []
        self.parts: list[str] = []
        self.hrefs: list[str] = []
        self._skip: list[str] = []
        self._head = False
        self._title = False

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in self._HIDDEN:
            self._skip.append(tag)
        elif not self._skip:
            if tag == "head":
                self._head = True
            elif tag == "title":
                self._title = True
            elif tag == "a" and not self._head and len(self.hrefs) < 120:
                href = next((value for name, value in attrs if name == "href"), None)
                if isinstance(href, str) and len(href) <= 2000:
                    self.hrefs.append(href)
            elif tag in self._BLOCK:
                self.parts.append("\n")

    def handle_startendtag(self, tag: str, attrs: list) -> None:
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if self._skip:
            if tag == self._skip[-1]:
                self._skip.pop()
        elif tag == "title":
            self._title = False
        elif tag == "head":
            self._head = False
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            if self._title:
                self.title.append(data)
            elif not self._head:
                self.parts.append(data)

    def links(self, base: httpx.URL) -> list[str]:
        links: dict[str, None] = {}
        for href in self.hrefs:
            if not href or href.startswith("#") or "\\" in href or any(ord(c) <= 32 or ord(c) == 127 for c in href):
                continue
            try:
                link = public_url(str(base.join(href)))
            except (ApiError, httpx.InvalidURL, ValueError):
                continue
            links.setdefault(str(link), None)
            if len(links) == 20:
                break
        # These are navigation candidates, not validated destinations. Every
        # actual browse request resolves and validates the chosen host afresh.
        return list(links)

    def text(self) -> tuple[str, str]:
        lines = (" ".join(line.split()) for line in "".join(self.parts).splitlines())
        return " ".join("".join(self.title).split())[:300], "\n".join(line for line in lines if line)


def _decode(response: httpx.Response, data: bytearray) -> str:
    encoding = response.encoding or "utf-8"
    try:
        return data.decode(encoding, errors="replace")
    except (LookupError, UnicodeError):
        return data.decode("utf-8", errors="replace")


class PublicBrowser:
    def __init__(self, user_agent: str, *, transport: httpx.AsyncBaseTransport | None = None):
        # Read PDF text only when the bounded parser is installed.
        accept = ", ".join(sorted(_ALLOWED_TYPES | {"application/pdf"}))
        self._headers = {"User-Agent": user_agent, "Accept": accept, "Accept-Encoding": "identity"}
        self._transport = transport
        self._slots = asyncio.Semaphore(8)

    async def fetch(self, value: str, *, max_chars: int) -> dict:
        try:
            async with asyncio.timeout(TOTAL_SECONDS), self._slots:
                return await self._fetch(public_url(value.strip()), max_chars)
        except (TimeoutError, httpx.TimeoutException):
            raise ApiError("browse_timeout", "网页读取超时", 504) from None
        except httpx.HTTPError:
            raise ApiError("browse_unavailable", "网页暂时无法读取", 502) from None

    async def _fetch(self, url: httpx.URL, max_chars: int) -> dict:
        for hop in range(MAX_REDIRECTS + 1):
            addresses = await validated_addresses(url)
            # Pin the numeric connection destination. HTTP Host and TLS certificate/SNI
            # still use the public origin. A fresh client prevents cookie carryover and
            # connection reuse across origins, including origins sharing the same IP.
            host = url.raw_host.decode("ascii")
            headers = {**self._headers, "Host": url.netloc.decode("ascii")}
            redirect = None
            for index, ip in enumerate(addresses[:3]):
                try:
                    async with httpx.AsyncClient(timeout=httpx.Timeout(5, connect=2), trust_env=False,
                                                 follow_redirects=False, transport=self._transport) as client:
                        async with client.stream("GET", url.copy_with(host=ip), headers=headers,
                                                 extensions={"sni_hostname": host}) as response:
                            if response.status_code in {301, 302, 303, 307, 308} and "location" in response.headers:
                                if hop == MAX_REDIRECTS:
                                    raise ApiError("browse_redirects", "网页重定向次数过多", 400)
                                try:
                                    location = response.headers["location"]
                                    if (not location or "\\" in location or
                                            any(ord(c) <= 32 or ord(c) == 127 for c in location)):
                                        raise _bad_url()
                                    if location.startswith("//"):
                                        redirect = public_url(f"{url.scheme}:{location}")
                                    elif httpx.URL(location).is_absolute_url:
                                        redirect = public_url(location)
                                    else:
                                        redirect = public_url(str(url.join(location)))
                                except (httpx.InvalidURL, ValueError):
                                    raise _bad_url() from None
                                if url.scheme == "https" and redirect.scheme != "https":
                                    raise _bad_url()
                                break
                            return await self._read(url, response, max_chars)
                except (httpx.ConnectError, httpx.ConnectTimeout):
                    if index + 1 == min(3, len(addresses)):
                        raise
            if redirect is not None:
                url = redirect
        raise ApiError("browse_unavailable", "网页暂时无法读取", 502)

    @staticmethod
    async def _read(url: httpx.URL, response: httpx.Response, max_chars: int) -> dict:
        if response.status_code != 200:
            raise ApiError("browse_http_error", "网页未返回可读取的内容", 502)
        content_type = response.headers.get("content-type", "").partition(";")[0].strip().lower()
        pdf = content_type == "application/pdf"
        if pdf and not pdf_text.available():
            raise pdf_text.unavailable()
        transfer_encoding = response.headers.get("content-encoding", "identity").strip().lower()
        if (not pdf and content_type not in _ALLOWED_TYPES) or transfer_encoding != "identity":
            raise ApiError("browse_unsupported_type", "只支持公开 HTML 和纯文本网页", 415)
        disposition = response.headers.get("content-disposition", "").strip().lower()
        if disposition and disposition.partition(";")[0] != "inline":
            raise ApiError("browse_unsupported_type", "不支持下载附件", 415)
        limit = pdf_text.MAX_BYTES if pdf else MAX_BYTES
        data = bytearray()
        cut_bytes = False
        async for chunk in response.aiter_raw(chunk_size=65536):
            remaining = limit - len(data)
            data.extend(chunk[:remaining])
            if len(chunk) > remaining:
                cut_bytes = True
                break
        if pdf:
            if cut_bytes:
                raise ApiError("browse_pdf_unreadable", "PDF 超出在线读取上限，请打开原始链接", 422,
                               detail={"manual_open": True})
            return {"url": str(url), "links": [], "content_type": content_type, **await pdf_text.extract(bytes(data), max_chars)}
        text = _decode(response, data).replace("\x00", "")
        title = ""
        links: list[str] = []
        if content_type in {"text/html", "application/xhtml+xml"}:
            parser = _VisibleText()
            try:
                parser.feed(text)
                parser.close()
            except (AssertionError, ValueError):
                raise ApiError("browse_unreadable", "网页 HTML 无法解析", 422) from None
            title, text = parser.text()
            links = parser.links(url)
        return {"url": str(url), "title": title, "markdown": text[:max_chars], "links": links,
                "truncated": cut_bytes or len(text) > max_chars, "content_type": content_type}
