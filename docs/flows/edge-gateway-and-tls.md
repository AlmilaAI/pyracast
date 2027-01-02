# Edge, gateway and TLS

How requests traverse Cloudflare and the single Traefik TLS gateway to Django and Next.js.

## Where

- `deploy/routes.yml` — Traefik routing, error-page translation and header ownership.
- `deploy/compose.yaml` — gateway buffer/memory limits, `tmpfs` and Cloudflare IP ranges.
- `src/pyracast/proxy.py` — trusted-proxy parsing (`PYRACAST_TRUSTED_PROXY_CIDRS`) and client
  IP handling (`X-Pyracast-Client-IP`).
- `infra/terraform/main.tf` — host firewall rules for port 443 (Cloudflare IPs) and port 80.
- `infra/cloudflare/mail-policy/` — Cloudflare Worker on `mta-sts.pyracast.app`: which servers
  take our mail ([MTA-STS](https://www.rfc-editor.org/rfc/rfc8461)) and where senders report
  failed encryption ([TLS-RPT](https://www.rfc-editor.org/rfc/rfc8460)).

## How it works

1. Traffic passes Cloudflare to Traefik, which terminates TLS and routes `/api`, `/admin`,
   `/static/` and `/health/` to Django and everything else to Next.js.
2. The applications never return 502 or 413. Traefik fetches the maintenance or oversized
   body response with GET. A write may have committed before a 502.
3. Full upgrades atomically install `deploy/notice.yml` in the watched directory before
   stopping the API. It routes app pages (including proof), admin, API and health to
   `maintenance`, which also serves collected files with WhiteNoise. Only a write received
   directly there carries `X-Pyracast-Write: refused`, so open forms can show maintenance
   without claiming a lost answer was refused. The installer checks the switch via
   `/app/` and its removal via `/health/ready/`.
4. Request buffering, `tmpfs` and `GOMEMLIMIT` are sized in `deploy/compose.yaml` so the
   gateway memory limit holds buffers, Go heap and the binary pages after reboot (checked by
   the smoke test).

## Must hold

- **Router parity:** every new top-level Django prefix requires a gateway router in
  `deploy/routes.yml` (enforced by tests).
- **Trusted proxy & client IP:** Django accepts scheme and client IP solely from
  `PYRACAST_TRUSTED_PROXY_CIDRS` (excluded from the Compose address pool), stripping forwarding
  headers from other peers and refusing unverifiable ones. The client IP is the hop directly
  before Cloudflare (keying gateway IPv6 `/64` and app rate limits); Traefik blanks incoming
  `X-Pyracast-Client-IP` so only Django propagates it.
- **Single header owner:** Traefik sets HSTS, `nosniff`, `Permissions-Policy` and COOP;
  Next.js sets page CSP (why CSP pages render dynamically: [STACK.md](../STACK.md)), cache and
  robots headers; Django sets its own CSP. A test pins this split. No `X-XSS-Protection`:
  browsers dropped it and the CSP does its work.
- **Mail policy** (`infra/cloudflare/mail-policy/public/.well-known/mta-sts.txt`): under
  `enforce` a sender refuses every server that is not listed. Before the MX records change,
  publish old and new servers together, renew the id in `_mta-sts` and wait `max_age`. To
  withdraw, serve `mode: none` the same way. Deploy in the Worker's folder with
  `npm i --no-save --no-package-lock cf@1.4.0 @cloudflare/vite-plugin@2.2.3 && npx cf deploy`.
  Report summaries stay 90 days in its KV store; they are unsigned.
- **Cloudflare allowlist:** port 443 admits only [Cloudflare's IP ranges](https://www.cloudflare.com/ips/)
  maintained in both `deploy/compose.yaml` and `infra/terraform/main.tf` (update both together;
  tests compare IPv4). Port 80 remains open for Let's Encrypt HTTP-01 challenges.
