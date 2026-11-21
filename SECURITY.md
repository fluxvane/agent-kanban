# Security Policy

## Supported versions

Security fixes go into the latest release and the `main` branch. Please update to the newest release before
reporting, and say which version you tested.

## Reporting a vulnerability

**Please do not open a public issue for a security problem.** Report it privately through GitHub:
*Security* tab > *Report a vulnerability* ("private vulnerability reporting") on
<https://github.com/fluxvane/agent-kanban>.

Include what you found, how to reproduce it (a minimal request or command), the version or commit, and the impact
you see. You can expect an acknowledgement within a few days. We will keep you informed while we fix it, ask for
your review of the fix, and credit you in the release notes unless you prefer not to be named. Please give us a
reasonable time to release a fix before you disclose publicly.

Never include real credentials, tokens or production data in a report.

## Deployment model and what is in scope

agent-kanban has two modes. Knowing which one you run decides what protects you.

**Local mode (`KANBAN_AUTH=off`, the default).** `agent-kanban serve` binds `127.0.0.1` and has no sign-in: every
caller is the board owner. The only guard is a `Host` / `Origin` allowlist that stops DNS rebinding and
cross-origin writes from a browser. It is **not access control**: anyone who can reach the bound address and send an
allowed `Host` header can read and write everything. Do not bind it to a shared or public network. The server
refuses to start with a non-loopback `KANBAN_PUBLIC_URL` unless authentication is on.

**Hosted mode (`KANBAN_AUTH=required`).** Users sign in through OpenID Connect; agents use browser sign-in (OAuth 2.1)
or API tokens. Board access is checked on every call, and a board or task you cannot see answers like a missing one.
Run it behind TLS, set `KANBAN_PUBLIC_URL`, list your reverse proxy in `KANBAN_TRUSTED_PROXIES`, and rate-limit
`/auth/` and `/hooks/` at the proxy. See `docs/OPERATIONS.md`.

Things we treat as vulnerabilities: authentication or authorization bypass, reading or writing another user's or
board's data, injection (SQL, HTML/script in task text, header or log injection), SSRF, secret leakage in responses
or logs, bypassing the Host/Origin or CSRF protections, and unsafe handling of stored secrets (API tokens are stored
hashed; Jira tokens are stored only as AES-GCM ciphertext).

Out of scope: attacks that need a signed-in owner or database access, findings that only apply to a deployment that
exposes local mode to a network, denial of service by sheer volume, and missing hardening that has no demonstrated
impact.

## Built-in protections worth knowing

- **Secrets in task text are redacted** before they are stored (common API key formats, JWTs, credentials in URLs,
  `password=` / `token=`).
- **Task text is rendered without `innerHTML`.** `static/md.js` builds an allowlisted node tree; raw HTML stays text,
  links are limited to `http(s):` / `mailto:`, and images load only from the same origin. The page CSP is
  `default-src 'self'` with no inline scripts or styles.
- **Screenshot proxy (`/api/s3/...`).** The S3 credentials come from the environment only and never reach the
  browser, the database or logs. Keys are validated (no `..`, no absolute or empty segments), listing is limited to
  `<card-id>/`, only png / jpeg / gif / webp are served inline, and everything else is sent as
  `application/octet-stream` with `Content-Disposition: attachment` and a sandboxing CSP. Use a dedicated bucket user
  with the least privilege (read, list, and put under the card prefix) and keep secrets out of the bucket.
- **Abuse limits:** request body cap, connection and stream caps, login rate limits per IP, and a damper for repeated
  bad bearer tokens.

## Hardening checklist for operators

- Hosted mode on TLS only; `KANBAN_AUTH=required`; a real `KANBAN_PUBLIC_URL`.
- The database user has only the privileges it needs, and the database is not reachable from the internet.
- `KANBAN_ENCRYPTION_KEYS` set if Jira sync is on, and the keys kept in your secret manager.
- Tokens issued to agents are scoped to people who may use them and revoked when no longer needed (web UI >
  API tokens > Connected apps).
