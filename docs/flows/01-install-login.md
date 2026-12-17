# 01. Install, log in

How a developer gets the CLI from a server, logs in to a server, and keeps the CLI in step with the server.

## Actors

- **Developer**: runs the CLI on a laptop.
- **CLI**: `evalkit` (`src/evalkit/cli/main.py`, `src/evalkit/cli/update.py`, `src/evalkit/client/connection.py`).
- **Browser user**: uses the web UI.
- **evalkit server**: one deployment, e.g. `https://evalkit.example.com`.

The CLI holds one server login (url, token, username) in `~/.evalkit/config.toml` (file mode `0600`). Shared workspaces such as `@dev` and `@prod` live on that one server; they are not separate logins.

In a client repo, `evalkit.yaml` holds the `credentials:` map. The CLI reads keys from the environment.

## Sequence

### Install and update

```mermaid
sequenceDiagram
  actor Dev as Developer
  participant CLI as evalkit CLI
  participant S as evalkit server
  Dev->>S: GET /api/cli (no login needed)
  S-->>Dev: version, filename, sha256
  Dev->>S: GET /api/cli/wheel
  S-->>Dev: wheel file
  Dev->>Dev: uv tool install #lt;wheel#gt;
  Note over Dev,CLI: later, after a server deploy
  Dev->>CLI: evalkit update [--vendor DIR]
  CLI->>S: GET /api/cli
  alt CLI and ./vendor wheel already match
    CLI-->>Dev: "evalkit X is already current"
  else stale
    CLI->>S: GET /api/cli/wheel
    CLI->>CLI: check sha256, reinstall (uv tool / pipx), replace ./vendor wheel + pyproject line, uv sync
    CLI-->>Dev: "installed evalkit X", then refreshes the installed skills
  end
```

### Log in, check

```mermaid
sequenceDiagram
  actor Dev as Developer
  participant CLI as evalkit CLI
  participant S as evalkit server
  Dev->>CLI: evalkit login [--url URL] [--username --password]
  CLI->>S: POST /api/auth/login {username, password}
  S-->>CLI: token, username, is_admin
  CLI-->>Dev: "logged in as U on URL; saved to ~/.evalkit/config.toml"
  Dev->>CLI: evalkit whoami
  CLI->>S: GET /api/auth/me
  S-->>CLI: username, is_admin, personal_workspace, roles, token_expires_at
  CLI-->>Dev: "U on URL" + "token expires YYYY-MM-DD HH:MM UTC"
```

### Web UI login

```mermaid
sequenceDiagram
  actor U as Browser user
  participant UI as Web UI
  participant S as evalkit server
  U->>UI: open any page
  alt browser holds a sign-in (password token or stored SSO user)
    UI->>S: GET /api/auth/me
    S-->>UI: the user, or 401
    Note over UI: on 401, every stored sign-in is removed
  else nothing stored
    Note over UI: signed out, no request
  end
  UI-->>U: when signed out, the landing page, docs and public pages, or a redirect to /login
  U->>UI: username + password
  UI->>S: POST /api/auth/login
  S-->>UI: token (kept in browser storage)
  UI-->>U: back to the page, Users nav item shown only to admins
  U->>UI: log out
  UI->>S: POST /api/auth/logout (token deleted on server)
```

## Expected outcomes

- `GET /api/cli` and `/api/cli/wheel` work without a token.
- A browser holding no sign-in calls nothing under `/api/auth/` before it draws a page: `/`, the docs and public pages show at once, and any other page goes to `/login`. When the server refuses a stored sign-in, the web UI removes every stored SSO user, so the next visit skips the check.
- `login` saves the login, replacing any earlier one (to the same server or another).
- `whoami` prints the user, server and token expiry (or "token does not expire").
- `/api/auth/me` returns `is_admin` (a stored user flag), the user's personal workspace, and `roles`: every shared workspace where the user is a `writer` or `reviewer`, with the roles held there.
- `EVALKIT_SERVER_URL` + `EVALKIT_TOKEN` override the stored login (`whoami` adds "(from EVALKIT_SERVER_URL)"). This is how CI logs in.
- Tokens from `login` expire after `auth.token_ttl_hours` (default 720 hours).
- Within one day of expiry, most commands print a yellow warning: "the token for URL expires in N.Nh; run `evalkit login --url URL` before a long run" (with a login from `EVALKIT_TOKEN`: "…; set a fresh EVALKIT_TOKEN before a long run").
- Every server response carries `X-Evalkit-Version`. The CLI compares it to its own version:
  - same: silent
  - different but compatible: yellow warning "evalkit A differs from server B; run `evalkit update --server URL`"
  - incompatible (major version differs, or on `0.x` the minor version differs): the command stops with "evalkit A cannot talk to server B: run `evalkit update --server URL`"
- `update` verifies the wheel checksum before installing. It reinstalls the CLI only when versions differ and replaces a vendored wheel only when checksums differ.
- The UI shows the Users page link only when `is_admin` is true.
- A page that doesn't exist (a bad link) shows a 404 with a link one level up.

## Error cases

- Wrong username or password: 401 "invalid username or password".
- No stored login and no `EVALKIT_SERVER_URL`: "no server configured — run `evalkit login` for hosted evalkit, `evalkit login --url <url>` for another server, or set EVALKIT_SERVER_URL".
- Archived user: login gives 401 "user is archived". Archiving also revokes their login tokens.
- Expired token: 401 "token expired". Unknown token: 401 "invalid token".
- A tracing token (see flow 12) used on any API other than the collector: 401. An older agent token there: 403 "agent tokens may only export traces".
- `update` checksum mismatch: "checksum mismatch: server says …, downloaded …".
- `update` cannot tell how the CLI was installed: it saves the wheel and prints the `uv tool` and `pipx` commands to run.
