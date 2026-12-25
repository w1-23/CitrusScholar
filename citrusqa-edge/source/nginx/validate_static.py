#!/usr/bin/env python3
"""Check the public route and static content contract without running Nginx."""

import json
import re
from html.parser import HTMLParser
from pathlib import Path


NGINX = Path(__file__).resolve().parent
SITE = NGINX.parent / "site"


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def locations(name):
    config = (NGINX / "includes" / name).read_text(encoding="utf-8")
    return re.findall(r"^location (.+?) \{\n(.*?)^\}", config, re.MULTILINE | re.DOTALL)


def match_location(entries, uri):
    for matcher, body in entries:
        if matcher == f"= {uri}":
            return body
    for matcher, body in entries:
        if matcher.startswith("~ ") and re.search(matcher[2:], uri):
            return body
    return ""


class Page(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.links = set()
        self.headings = 0
        self.main_ids = set()
        self.feed(source)
        self.close()

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag in ("a", "link") and "href" in attributes:
            self.links.add(attributes["href"])
        if tag == "h1":
            self.headings += 1
        if tag == "main" and "id" in attributes:
            self.main_ids.add(attributes["id"])
        require(tag not in ("iframe", "script", "form"), f"unexpected active element: {tag}")


def check_site():
    site_routes = {
        "/": "index.html",
        "/download": "download.html",
        "/guide": "guide.html",
        "/assets/site.css": "assets/site.css",
    }
    entries = locations("site.conf")
    require({path for path, _ in entries} == {f"= {route}" for route in site_routes}, "unexpected static route")
    for route, filename in site_routes.items():
        source = (SITE / filename).read_text(encoding="utf-8")
        body = match_location(entries, route)
        require("^(GET|HEAD)$" in body, f"missing read-only method guard on {route}")
        require(f"try_files /{filename} =404;" in body or "try_files $uri =404;" in body, f"wrong file for {route}")
        if filename.endswith(".html"):
            page = Page(source)
            require(page.headings == 1 and page.main_ids == {"main"}, f"wrong page landmarks: {filename}")
            require(page.links == (set(site_routes) | {"#main"}), f"missing navigation or unapproved links: {filename}")
    download = (SITE / "download.html").read_text(encoding="utf-8")
    require("尚未开放下载" in download, "download page must say release is unavailable")
    require(not any(path.is_symlink() for path in SITE.rglob("*")), "unexpected symlink in site")
    require({path.relative_to(SITE).as_posix() for path in SITE.rglob("*") if path.is_file()} == set(site_routes.values()),
            "unexpected publication asset")


def check_api():
    entries = locations("api.conf")
    gateway = "citrus_gateway"
    knowledge = "citrus_knowledge"
    routes = {
        "/account/v1/login": ("POST", gateway),
        "/account/v1/register": ("POST", gateway),
        "/account/v1/password": ("POST", gateway),
        "/account/v1/recovery/generate": ("POST", gateway),
        "/account/v1/recovery/use": ("POST", gateway),
        "/account/v1/recovery/status": ("GET", gateway),
        "/account/v1/me": ("GET", gateway),
        "/account/v1/usage": ("GET", gateway),
        "/model/v1/catalog": ("GET", gateway),
        "/model/v1/usage": ("GET", gateway),
        "/model/v1/chat/completions": ("POST", gateway),
        "/web/v1/search": ("POST", gateway),
        "/web/v1/browse": ("POST", gateway),
        "/web/v1/academic/search": ("GET", gateway),
        "/web/v1/capabilities": ("GET", gateway),
        "/knowledge/v1/search": ("POST", knowledge),
        "/knowledge/v1/health": ("GET", knowledge),
        "/knowledge/v1/sources/evo_123": ("GET", knowledge),
        "/knowledge/v1/sources/src_123/chunks/chunk_1": ("GET", knowledge),
    }
    for route, (method, upstream) in routes.items():
        body = match_location(entries, "/api" + route)
        require(f"$request_method != {method})" in body, f"missing method guard on {route}")
        require("include includes/proxy.conf;" in body, f"missing proxy headers on {route}")
        direct = f"proxy_pass http://{upstream}{route};" in body
        rewrite = "rewrite ^/api(/.*)$ $1 break;" in body and f"proxy_pass http://{upstream};" in body
        require(direct or rewrite, f"wrong upstream path for {route}")

    blocked = (
        "/api/admin/v1/overview", "/api/account/v1/admin/users", "/api/account/v1/invites",
        "/api/model/v1/probe", "/api/openapi.json", "/api/v1/login", "/api/ragflow/",
        "/api/knowledge/v1/sources/src_123/chunks/chunk_1/extra", "/account/v1/login",
        "/model/v1/chat/completions", "/knowledge/v1/search", "/api/web/v1/search/extra",
    )
    for route in blocked:
        require(not match_location(entries, route), f"unpublished route matched: {route}")
    require("internal;" in match_location(entries, "/_citrus_gateway_health"), "raw gateway health must be internal")
    require("auth_request /_citrus_gateway_health;" in match_location(entries, "/api/health"), "health must check the gateway")
    release = match_location(entries, "/api/release/v1/latest")
    require("try_files /release-unavailable.json =503;" in release and "proxy_pass" not in release,
            "release endpoint must point to the unavailable response")
    expected = {
        "health.json": {"status": "ok"},
        "release-unavailable.json": {"available": False, "reason": "no_release"},
    }
    for name, payload in expected.items():
        actual = json.loads((NGINX / "responses" / name).read_text(encoding="utf-8"))
        require(actual == payload, f"unexpected response in {name}")


def check_edge():
    https = (NGINX / "https.conf").read_text(encoding="utf-8")
    require(re.findall(r"^ *server (.+);", https, re.MULTILINE) == ["127.0.0.1:8083", "unix:/run/citrusqa-edge/knowledge.sock"],
            "unexpected upstream endpoint")
    require("if ($citrus_https_host_valid = 0) { return 421; }" in https and
            "if ($citrus_sni_valid = 0) { return 421; }" in https, "missing HTTPS host guard")
    require("location / { return 404; }" in https, "missing default deny for public HTTPS")
    headers = (NGINX / "includes" / "proxy.conf").read_text(encoding="utf-8")
    require("proxy_set_header Authorization $http_authorization;" in headers, "Authorization must be preserved")
    http = (NGINX / "includes" / "http.conf").read_text(encoding="utf-8")
    log = re.search(r"^log_format citrus_edge .*?;", http, re.MULTILINE | re.DOTALL)
    allowed = {"time_iso8601", "request_id", "status", "request_time"}
    require(log and set(re.findall(r"\$(\w+)", log.group())) == allowed, "unexpected access log field")
    main = (NGINX / "includes" / "main.conf").read_text(encoding="utf-8")
    require("error_log /dev/null;" in main, "request errors could write sensitive fields")
    chat = match_location(locations("api.conf"), "/api/model/v1/chat/completions")
    require(all(setting in chat for setting in ("proxy_buffering off;", "proxy_request_buffering off;", "proxy_read_timeout 360s;", "limit_conn citrus_streams 12;")),
            "missing stream settings")


if __name__ == "__main__":
    check_site()
    check_api()
    check_edge()
    print("Static edge checks passed (site, API methods, upstreams, host guards, logs, stream settings).")
