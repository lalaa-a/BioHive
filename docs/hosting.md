# Hosting the dashboard

The dashboard and its API run as one process with one simulation in it. Everyone who opens the site sees the
same floor. Locally there is no sign-in. To let other machines in, give the server tokens and put HTTPS in front.

## Two modes

| Mode | When | Who gets in |
| --- | --- | --- |
| Local | `BIOHIVE_TOKEN` is not set | Only this machine: a loopback address and a `localhost`, `127.0.0.1` or `[::1]` Host header. Everything else gets 403, even on `--host 0.0.0.0` |
| Hosted | `BIOHIVE_TOKEN` is set | Anyone with a token. `/api/health` and the sign-in screen are open; everything else needs a session |

The Host check stops DNS rebinding: a web page whose own name was pointed at 127.0.0.1 still sends that name.
A reverse proxy in front always needs a token. The server refuses to start in local mode when
`FORWARDED_ALLOW_IPS` trusts any address other than loopback.

## Tokens and roles

| Variable | Role | May |
| --- | --- | --- |
| `BIOHIVE_TOKEN` | Operator | Watch, and act: orders, pause, speed, reset, faults, safety stops |
| `BIOHIVE_VIEW_TOKEN` (optional) | Viewer | Watch only. The dashboard hides its controls, and the API refuses every action with 403 |

- Each token must be at least 16 characters, and the two must differ; otherwise the server refuses to start.
  Make one with `python -c "import secrets; print(secrets.token_urlsafe(32))"`.
- Share a token as you would a password. Anyone who has the operator token can stop the floor.
- The browser signs in once and gets a session cookie. The cookie is `HttpOnly`, `SameSite=Strict`, `Secure`
  over HTTPS, and expires after 12 hours.
- A session is signed with its role's token. Change a token and restart to sign out everyone with that role.
- Scripts can send `Authorization: Bearer <token>` instead of signing in.
- After 10 wrong tokens from one address in 5 minutes, that address is refused until the window passes: 429
  at sign-in, 401 for bearer tokens. Wrong sign-ins and wrong bearer tokens count together.
- A live feed opened with a session closes when the session expires. Signing out in one tab does not close a
  feed already open in another tab; that feed runs until the session expires.

## Other protections

- Actions from another site's pages are refused (Origin check). The live WebSocket feed needs the same
  session as the page.
- Every response carries a strict Content-Security-Policy, `X-Frame-Options: DENY`, `nosniff` and
  `Referrer-Policy: no-referrer`. HTTPS responses also carry HSTS.
- In hosted mode the interactive API docs (`/docs`, `/openapi.json`) are switched off.
- Orders, random-order batches and safety-stop reasons have size limits. At most 64 live feeds can be open at once.
- Invalid requests get a 422 that names the field, without echoing what was sent.
- `/api/health` answers 503 while the simulation is stopped by an error, so the container's healthcheck fails.

## Run it with Docker and HTTPS

You need a server with Docker and a domain name pointing at it. Ports 80 and 443 must be open.
On Azure for Students, [hosting-azure.md](hosting-azure.md) walks through it step by step, with a free VM and a free
Azure DNS name.

```bash
cp deploy/hosting/.env.example deploy/hosting/.env     # set BIOHIVE_DOMAIN and the tokens
docker compose -f deploy/hosting/compose.yml --env-file deploy/hosting/.env up -d --build
```

- [Caddy](https://caddyserver.com) gets and renews the certificate for `BIOHIVE_DOMAIN`, then forwards
  everything to the app, the WebSocket included.
- The app's port is not published, so only Caddy can reach it. That is why the app trusts Caddy's
  `X-Forwarded-For` and `X-Forwarded-Proto` (`FORWARDED_ALLOW_IPS="*"`).
- The app container runs as a non-root user on a read-only file system, with no Linux capabilities. Caddy
  keeps only the capability to bind ports 80 and 443.
- Never commit `deploy/hosting/.env`; it is ignored by git.

The image alone: `docker build -t biohive .`, then
`docker run -p 8000:8000 -e BIOHIVE_TOKEN=... -e FORWARDED_ALLOW_IPS=<your proxy's address> biohive`.
Only do this behind your own HTTPS proxy, because tokens and cookies must not travel over plain HTTP.
Without `FORWARDED_ALLOW_IPS`, two things go wrong:

- The app does not know the request came over HTTPS, so the cookie is not marked `Secure` and HSTS is not sent.
- Every user appears to come from the proxy's address, so 10 wrong tokens from anyone lock everyone out of
  sign-in for 5 minutes.

If you use another proxy (nginx, a cloud load balancer):

- It must forward WebSocket upgrades for `/api/stream`.
- It must keep the `Host` header, because the Origin check compares the two.
- Set `FORWARDED_ALLOW_IPS` to the proxy's address.

## Limits

- **One process, one replica.** The simulation lives in the server's memory. Extra uvicorn workers or
  container replicas would each run a separate floor, and a user would jump between them.
- **Nothing is kept.** A restart starts a fresh run; the database is in memory.
- **Shared tokens, not user accounts.** Nobody's actions are recorded by name. If you need that, put a
  single sign-on proxy in front (for example oauth2-proxy) and keep the tokens as a second lock.
- **Viewers see everything an operator sees,** including the bus and the decisions.
- **Use long random tokens.** A session cookie is signed with its token, so someone who captures a cookie
  could test guesses offline. The 16-character minimum only rules out trivial tokens; use
  `secrets.token_urlsafe(32)`.
