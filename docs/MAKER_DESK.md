# Maker desk origin separation (review M15)

The maker desk (quote settings, accept/settle, dev funding) is where
the maker wallet is unlocked in a browser. Serving it from the same
origin as the public taker page means any XSS or vendored-bundle
compromise on that origin can reach the unlocked maker key and the
maker session. Separate the origins.

## Configuration

Set a dedicated admin origin; maker-only actions
(`POST /api/settings`, `accept`, `settle`, `POST /api/dev/fund`) are
then refused with `403` on every other origin, the Maker desk tab is
hidden there, and unlocking the maker key off the admin origin logs a
loud warning.

```sh
# deploy/web.env (mode 0600)
QSC_SWAP_ADMIN_ORIGIN=https://admin.swap.example.com
QSC_SWAP_REQUIRE_ADMIN_ORIGIN=1   # refuse to start without the above
```

or `qsc-swap-web --admin-origin https://admin.swap.example.com`.

Rules enforced at startup (fail closed):

- bare origin only (`scheme://host[:port]`, no path/query/userinfo);
- `https` required, except loopback (`http://127.0.0.1:8091`) for an
  SSH-tunnel/VPN-only desk;
- with `QSC_SWAP_REQUIRE_ADMIN_ORIGIN=1`, a missing admin origin
  refuses startup;
- without any admin origin the legacy single-origin desk still works
  (local dev), but startup and every maker login warn that the maker
  key is being unlocked on the public taker origin. Do not run
  production that way.

## Deployment shapes

1. **Separate subdomain (recommended).** Point
   `admin.swap.example.com` at the same app (same gunicorn upstream)
   with its own TLS vhost — see the commented admin server block in
   `deploy/nginx-qsc-swap.conf`. Add an extra gate at the proxy if
   you can (IP allowlist, mTLS, or basic auth in front of the admin
   vhost); the app-level origin check is defence in depth, not a
   substitute. Cookies are host-scoped, so the public origin never
   sees the admin session cookie, and browser storage (unlocked key,
   session token) is per-origin.
2. **Loopback port.** `QSC_SWAP_ADMIN_ORIGIN=http://127.0.0.1:8091`
   with a second proxy/listener bound to loopback only, reached via
   SSH tunnel or VPN. The public vhost must not forward the admin
   `Host` header; the app compares the request `Host` (and
   `X-Forwarded-Proto` for https) against the configured origin, so
   make sure your proxy sets `Host $host` and
   `X-Forwarded-Proto $scheme` (the shipped nginx template does) and
   does not let clients spoof them.

## Operator habits

- Unlock the maker wallet **only** on the admin origin, in a browser
  profile you do not use for taker swaps. The unlocked key and
  session token live in that origin's `sessionStorage` and are
  cleared on logout/tab close.
- Keep the maker inventory capped (see README "Maker caps"); origin
  separation reduces key-exposure risk, it does not bound loss.
- The password admin login stays read-only on every origin; it is
  not a maker-desk substitute.
