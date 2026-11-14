# Sessions REST API key (Smith overlay)

`GET /api/sessions/active` accepts `Authorization: Bearer <key>` independently
of browser login. The key is restricted to this GET endpoint and one profile.
It cannot start chats, read settings, administer Hermes, or select another profile.
Interactive browser authentication remains unchanged. This is a Smith-local overlay,
not a claim that upstream Hermes ships this feature.

## Pending prompts

Every session row includes `waiting_for_user` (boolean), `pending_prompt_count`
(integer), and `pending_prompt_types` (array containing `approval`, `clarification`,
both, or neither). Counts reflect unresolved prompts in the serving WebUI's queues,
not queued user messages. No question text, command, or response contents are exposed.
A waiting session is included in the default active view even without a live worker;
`is_responding` remains independent. Answering, denying, cancelling, or timeout cleanup
removes a prompt when the normal UI queue lifecycle clears it. Counts are a request-time
snapshot; the two queue locks are not held simultaneously. `has_pending_user_message`
continues to mean a submitted user message awaiting completion, not an agent question.

## Initial setup

Run locally on Smith (the commands never print the key):

```sh
cd /srv/hermes/app/webui
.venv/bin/python -m api.observability_auth \
  --state-dir /srv/hermes/home/webui generate \
  --output /srv/hermes/home/webui/.sessions-api-client.key --profile default
```

`generate` creates a random 256-bit key in a new owner-only (0600) client file.
It refuses to overwrite an existing file. The server stores only a SHA-256 verifier
in `/srv/hermes/home/webui/sessions-api-key.json` (0600). Transfer the client key
privately to your client or secret manager; do not commit, paste into chat, log it,
or send it as a URL query parameter.

## Use from a client

Example Python client (no secret in process arguments):

```python
import json
from pathlib import Path
from urllib.request import Request, urlopen

key = Path('/secure/path/hermes-sessions.key').read_text().strip()
request = Request('https://YOUR-HERMES-HOST/api/sessions/active',
                  headers={'Authorization': 'Bearer ' + key})
with urlopen(request, timeout=15) as response:
    print(json.load(response))
```

Use your existing verified HTTPS/proxy address for remote clients. Never disable
TLS validation. Local requests may use `http://127.0.0.1:8787` on Smith.
No new listener, TLS endpoint, or firewall opening is introduced.

The default view returns only active sessions. `?include=recent` and `?include=all`
are also available, but only for the configured profile. `all_profiles` and
`profile` query parameters are rejected for bearer clients, even with browser cookies.
Context usage is a persisted last-model-call value, not live token streaming.
Activity must be requested over HTTP from the serving WebUI process, not inferred
by importing modules into a separate interpreter.

## Status, rotation and revocation

```sh
cd /srv/hermes/app/webui
.venv/bin/python -m api.observability_auth --state-dir /srv/hermes/home/webui status
# Rotate: choose a NEW output path; the old key is immediately invalidated.
.venv/bin/python -m api.observability_auth --state-dir /srv/hermes/home/webui \
  generate --output /secure/new-client.key --profile default
# Or install an operator-supplied key from a protected file (32-256 URL-safe characters):
.venv/bin/python -m api.observability_auth --state-dir /srv/hermes/home/webui \
  set --key-file /secure/new-client.key --profile default
# Revoke immediately:
.venv/bin/python -m api.observability_auth --state-dir /srv/hermes/home/webui revoke
```

One key is installed at a time. Generation, replacement, and revocation are local
operator actions, not API routes. Rotation/revocation require no service restart.
Revocation leaves a disabled verifier record. Missing, corrupt, or revoked records
never make this endpoint public, even if interactive login is disabled.
Explicit invalid bearer credentials never fall back to cookies.

Expected statuses: 200 valid key; 401 missing/incorrect/revoked key; 403 a valid key
used outside its endpoint, HTTP-method, or profile scope. A missing key may still
use existing browser authentication. If browser login is disabled, a configured
(or revoked) key record nevertheless protects this endpoint.

## Deployment and rollback

The initial code activation requires a WebUI restart; key changes afterward do not.
Never restart the unit while it is serving the current chat. Use an independent
idle-gated activation job and verify the real authenticated HTTP response afterward.
Source rollback must preserve unrelated overlays. Pre-key-change source copies are
in `/root/workspace/hermes-api-key-backup/`; do not restore them over later work.
Tests: `tests/test_smith_sessions_api_key.py` and
`tests/test_smith_sessions_active_api.py`, plus the existing auth/sidebar suites.
