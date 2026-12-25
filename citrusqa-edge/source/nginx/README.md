# CitrusQA edge templates

These standalone configurations target `citrusqa.hzau.edu.cn`. Use one entrypoint at a time.

| Entrypoint | Behavior |
| --- | --- |
| `http01.conf` | Port 80 serves ACME HTTP-01 tokens for the approved host. Other paths return 404. |
| `https.conf` | Port 80 still serves ACME tokens and redirects website requests to HTTPS. The HTTP API returns 404. Port 443 serves the website and explicit API routes. |

Install the contents of this directory under `/etc/citrusqa-edge/nginx` with root ownership. Stage `../site` under `/var/www/citrusqa-edge` with files and directories readable and directories traversable by `www-data`. Use the `root` directive in `includes/site.conf` to select a different staging path. Provide these runtime paths before validation or activation.

| Path | Purpose |
| --- | --- |
| `/var/lib/citrusqa-acme/.well-known/acme-challenge/` | ACME webroot tokens readable by `www-data` |
| `/etc/letsencrypt/live/citrusqa.hzau.edu.cn/` | `fullchain.pem` and `privkey.pem` for the HTTPS entrypoint |
| `/run/citrusqa-nginx/` | Nginx PID and temporary directories |
| `/var/log/citrusqa-edge/` | Structured access log |
| `/run/citrusqa-edge/knowledge.sock` | Bridge socket connectable by `www-data` |

The `/api` prefix is stripped only for listed API routes. The account, model and web routes connect to the existing loopback gateway. Knowledge search, health, source and chunk reads connect to the bridge with the original Authorization header. `/api/health` checks the gateway and returns a generic result. `/api/release/v1/latest` reports the release unavailable. The product website exposes `/`, `/download`, `/guide` and its stylesheet. The configuration uses the source IP seen by this edge for rate limits. It records request timestamps, edge request IDs, status codes and elapsed time. Request-specific Nginx error logging is disabled because errors can include the original request line.

Run `python3 nginx/validate_static.py` from the source staging root to check the website, method allowlist, upstream targets and configuration safeguards without an Nginx dependency. The installed configuration can be parsed with the following commands. The HTTPS check requires the cert files. These checks use `-t` and do not start listeners.

```sh
nginx -t -p /etc/citrusqa-edge/nginx/ -c http01.conf
nginx -t -p /etc/citrusqa-edge/nginx/ -c https.conf
```

Nginx requires HTTP SSL, HTTP/2 and `auth_request` support. The reject path returns 421 for an unapproved HTTP Host or HTTPS SNI and Host combination. Clients with an unapproved TLS SNI can receive the edge certificate during the handshake before the HTTP request is rejected.
