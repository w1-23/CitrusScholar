#!/usr/bin/env bash
set -euo pipefail

origin=https://citrusqa.hzau.edu.cn
for page in / /download/ /guide/; do
  curl --noproxy '*' -fsS --connect-timeout 5 --max-time 15 -o /dev/null "$origin$page"
  printf '%s OK\n' "$page"
done
curl --noproxy '*' -fsS --connect-timeout 5 --max-time 15 "$origin/api/health" | python3 -c 'import json,sys; v=json.load(sys.stdin); assert v.get("status")=="ok"; assert not any(k in v for k in ("ragflow_configured","evolved_corpus_configured","model_upstream_configured")); print("API JSON health verified")'
for route in /api/openapi.json /api/admin/v1/overview /api/knowledge/v1/internal /api/corpus/v1/releases/active /api/docs; do
  code=$(curl --noproxy '*' -sS --connect-timeout 5 --max-time 15 -o /dev/null -w '%{http_code}' "$origin$route")
  case $code in 403|404) printf '%s blocked (%s)\n' "$route" "$code";; *) printf '%s unexpectedly returned %s\n' "$route" "$code" >&2; exit 1;; esac
done
code=$(curl --noproxy '*' -sS --connect-timeout 5 --max-time 15 -o /dev/null -w '%{http_code}' -H 'Content-Type: application/json' --data '{"query":"citrus","limit":1}' "$origin/api/knowledge/v1/search")
case $code in 401|403) printf 'Anonymous knowledge request rejected (%s)\n' "$code";; *) printf 'Anonymous knowledge HTTP %s\n' "$code" >&2; exit 1;; esac
