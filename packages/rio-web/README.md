# rio-web

A [Rio](https://github.com/soasme/rio) extension that serves a local page of your Rio sessions: which are running, which need attention, each transcript, and a box to steer a running session. It fits a phone screen.

## Install

```bash
uv tool install rio --with rio-web
```

Enable it in `~/.config/rio/config.json` with `{"extensions": ["rio_web"]}`, then:

```bash
rio ext run web            # or: rio ext run web 9000
# Rio sessions: http://127.0.0.1:8765/?t=...
```

## The page

- Sessions, newest first, grouped: **quiet** (running, no event for 10 minutes), **failed** (nonzero exit), **running**, **done**. The title counts those that need attention (quiet or failed). The list and running transcripts refresh every 5 seconds.
- A session page shows the transcript (`rio session RUN`) and, while it runs, a box that sends a steering message (`rio steer --run RUN`).

## Access

- The server listens on `127.0.0.1` only. Each launch makes a new token; the printed link sets it as an `HttpOnly`, `SameSite=Strict` cookie and drops it from the URL.
- Every request needs the token, and the `Host` header must be the loopback address (no DNS rebinding). Each steering form also carries the token, so another site cannot post to it.
- Pages send `Content-Security-Policy: default-src 'none'`, `X-Frame-Options: DENY`, and `Cache-Control: no-store`. No script runs.
- To use it from a phone, reach the loopback port through something you already trust, such as `ssh -L 8765:127.0.0.1:8765 host` or a private network that forwards to `127.0.0.1`. The page never runs commands; it only reads sessions and sends steering messages.
