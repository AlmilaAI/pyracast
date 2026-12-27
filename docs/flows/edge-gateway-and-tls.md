# Edge, gateway and TLS

Requests pass Cloudflare, then one Traefik gateway that terminates TLS and routes `/api`, `/admin`, `/static/`
and `/health/` to Django, the rest to Next.js (`deploy/routes.yml`, `src/pyracast/proxy.py`).

- A new top-level Django prefix needs a gateway router; a test fails until it has one.
- The applications never answer 502 or 413, so the gateway turns them into the maintenance notice and the
  coded too-large answer.
- Request bodies above 64 KiB are buffered on `/tmp` (a 32 MiB `tmpfs`) rather than in memory, and the Go
  runtime targets `GOMEMLIMIT=64MiB`. The gateway's memory limit holds both and the whole program file, whose
  pages count against it after a reboot; the smoke test compares them.
- Django takes scheme and client address only from the gateway address in `PYRACAST_TRUSTED_PROXY_CIDRS`,
  strips forwarding headers from any other peer and refuses unverifiable ones; the Compose address pool leaves
  that address out.
- The client is the address just before the Cloudflare edge; gateway limits (IPv6 by /64) and application
  limits key on it. Django passes it only in `X-Pyracast-Client-IP`, which the gateway blanks on the way in.
- Each header has one owner: the gateway sets HSTS, nosniff, Permissions-Policy and COOP; Next.js the page
  CSP, cache and robots headers; Django its own CSP. Change a header only in its owner; a test pins the split.
- Why pages carrying the CSP render dynamically: [STACK.md](../STACK.md).

## Limits from outside

- Port 443 admits only [Cloudflare's ranges](https://www.cloudflare.com/ips/), kept by hand in
  `deploy/compose.yaml` and `infra/terraform/main.tf`; update both when Cloudflare changes them (a test
  compares only IPv4). Port 80 stays open to all for Let's Encrypt's HTTP-01 challenge.
