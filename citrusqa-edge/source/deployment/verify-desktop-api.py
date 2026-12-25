#!/usr/bin/env python3
"""Run public API acceptance once the HTTPS endpoint is live, using an invited test account."""
import argparse
import getpass
import json
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

ORIGIN = "https://citrusqa.hzau.edu.cn/api"
MAX_JSON = 16 * 1024 * 1024


class Failed(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Checker:
    def __init__(self):
        self.opener = build_opener(ProxyHandler({}), NoRedirect())
        self.token = None

    def request(self, label, path, body=None):
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        try:
            return self.opener.open(Request(ORIGIN + path, data=data, headers=headers), timeout=90)
        except HTTPError as error:
            code = error.code
            error.close()
            raise Failed(f"{label}: HTTP {code}") from None
        except (URLError, TimeoutError, OSError):
            raise Failed(f"{label}: TLS or network connection failed") from None

    def json(self, label, path, body=None):
        with self.request(label, path, body) as response:
            if response.headers.get_content_type() != "application/json":
                raise Failed(f"{label}: expected JSON")
            return load_json(label, response.read(MAX_JSON + 1))

    def stream(self, model):
        label = "Streaming model"
        params = {"model": model, "messages": [{"role": "user", "content": "Reply OK only."}],
                  "stream": True, "max_tokens": 64}
        with self.request(label, "/model/v1/chat/completions", params) as response:
            if response.headers.get_content_type() != "text/event-stream":
                raise Failed(f"{label}: expected SSE")
            content = done = False
            for _ in range(1024):
                line = response.readline(1024 * 1024 + 1)
                if not line:
                    break
                if len(line) > 1024 * 1024:
                    raise Failed(f"{label}: oversized SSE line")
                if not line.startswith(b"data:"):
                    continue
                event = line[5:].strip()
                if event == b"[DONE]":
                    done = True
                    break
                chunk = load_json(label, event)
                if chunk.get("error"):
                    raise Failed(f"{label}: upstream returned an error")
                content |= any(bool(item.get("delta", {}).get("content")) for item in chunk.get("choices", []))
            if not content or not done:
                raise Failed(f"{label}: missing streamed content or completion")

    def citation(self, query, evolved):
        label = "Evolved" if evolved else "Core"
        result = self.json(label, "/knowledge/v1/search", {"query": query, "limit": 20})
        def matches(hit):
            source, part = hit.get("source_id"), hit.get("chunk_id")
            return isinstance(source, str) and bool(source) and isinstance(part, str) and bool(part) and source.startswith("evo_") == evolved
        hit = next((item for item in result.get("results", []) if isinstance(item, dict) and matches(item)), None)
        if not hit:
            raise Failed(f"{label}: expected citation not found")
        path = "/knowledge/v1/sources/" + quote(hit["source_id"], safe="")
        source = self.json(label + " source", path)
        part = self.json(label + " chunk", path + "/chunks/" + quote(hit["chunk_id"], safe=""))
        if not source or not part:
            raise Failed(f"{label}: empty citation")


def load_json(label, data):
    if len(data) > MAX_JSON:
        raise Failed(f"{label}: oversized response")
    try:
        payload = json.loads(data)
    except (ValueError, RecursionError):
        raise Failed(f"{label}: malformed JSON") from None
    if not isinstance(payload, dict):
        raise Failed(f"{label}: unexpected response")
    return payload


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--register", action="store_true", help="create a test account using one disposable invite")
    parser.add_argument("--core-query", required=True, help="known searchable public Core title or terms")
    parser.add_argument("--evolved-query", required=True, help="known published Evolved title or terms")
    args = parser.parse_args()
    check = Checker()
    if check.json("Health", "/health").get("status") != "ok":
        raise Failed("Health endpoint did not report OK")
    print("HTTPS and API health OK")
    if not sys.stdin.isatty():
        raise Failed("Start from a terminal to enter credentials without echo")
    username = input("Test username: ").strip()
    password = getpass.getpass("Test password: ")
    login = {"username": username, "password": password}
    if args.register:
        invite = getpass.getpass("One-use invite: ")
        if not invite:
            raise Failed("Registration requires a disposable invite")
        check.json("Registration", "/account/v1/register", {**login, "invite": invite})
        print("Invitation registration OK")
    account = check.json("Login", "/account/v1/login", login)
    token = account.get("token")
    if not isinstance(token, str) or not token or not token.isascii() or any(c.isspace() for c in token):
        raise Failed("Login did not return a usable token")
    check.token = token
    user = check.json("Account", "/account/v1/me").get("user", {})
    if user.get("status") != "active" or user.get("role") != "user":
        raise Failed("Acceptance requires an active ordinary user")
    print("Ordinary account login OK")
    model = check.json("Model catalog", "/model/v1/catalog").get("default_tier")
    if not model:
        raise Failed("Model catalog has no default tier")
    check.stream(model)
    print("Streaming model OK")
    for query, evolved in ((args.core_query, False), (args.evolved_query, True)):
        check.citation(query, evolved)
        print(f"{'Evolved' if evolved else 'Core'} search and citation OK")


if __name__ == "__main__":
    try:
        main()
    except (Failed, EOFError) as error:
        sys.exit(str(error) or "Interactive input unavailable")
    except (AttributeError, TypeError, ValueError, OSError):
        sys.exit("Unexpected API response or network failure")
