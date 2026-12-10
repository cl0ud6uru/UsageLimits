# UsageLimits

A self-hosted, **read-only** [Model Context Protocol](https://modelcontextprotocol.io/) server for questions like “How many Codex resets do I have banked?” and “When does my allowance renew?” It distinguishes subscription allowances, ChatGPT token activity, and OpenAI API spend. It cannot redeem a reset, buy credits, or change an account.

## What you can ask

| Tool | What it reports |
| --- | --- |
| `codex_banked_resets` | Number of available earned resets, plus grant and expiration times for the entries Codex returns. No arguments. |
| `codex_allowance_windows` | Primary and secondary Codex allowance windows: percentage used and remaining, window length, and next reset. |
| `chatgpt_token_activity` | Account activity summary and available daily token totals. **Not** a remaining allowance. |
| `chatgpt_remaining_quota` | Explicitly `unavailable`: the supported interface does not expose a ChatGPT-wide quota. |
| `openai_completion_usage` | Completion input/output tokens and request counts for the configured organization/project scope. |
| `openai_spend` | API costs for that scope, totaled separately by currency. Not subscription spend. |

**How to read banked resets:** `available_count` is the provider's count, not the length of the detail list. `details_status` is `complete` when all available entries are present, `partial` when the provider returns fewer, and `not_provided` when it supplies only the count (`resets: null`). A reported count of `0` is different from `status: "unavailable"`. Rows are sorted soonest expiry first; `granted_at` and `expires_at` are UTC Unix seconds, and a null expiration means no date was supplied. A window's next reset is **not** a banked reset's expiration. Reset IDs, account IDs, and provider-written text are not returned.

## Quick start: a local server with no provider credentials

Requires Linux, a **non-root** shell with Docker Engine and the Compose plugin, and Python 3.10+ for the examples/tests. Use the same shell for these commands. No OpenAI key or Codex login is needed for this smoke test.

```sh
git clone https://github.com/cl0ud6uru/UsageLimits.git
cd UsageLimits
export USAGELIMITS_UID="$(id -u)" USAGELIMITS_GID="$(id -g)"
export USAGELIMITS_AGENTS_SOURCE="$(mktemp -d "$HOME/.usagelimits-XXXXXXXX")/agents"
python3 - <<'PY'
import hashlib, os, secrets
from pathlib import Path
def write_private(path, text):
    # Explicit 0600 also works in directories with an inherited default ACL.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w', encoding='ascii') as stream:
        stream.write(text)

agents = Path(os.environ['USAGELIMITS_AGENTS_SOURCE'])
bearer = secrets.token_urlsafe(32)
write_private(agents, 'local-reader ' + hashlib.sha256(bearer.encode('ascii')).hexdigest() + '\n')
write_private(agents.with_name('client.headers'), 'Authorization: Bearer ' + bearer + '\n')
PY
docker compose config --quiet && docker compose up -d --build --wait
```

The new private directory is **outside the checkout**. The container gets only the `agents` file of SHA-256 verifiers; the bearer stays in `client.headers` for your local test. The base configuration publishes only `127.0.0.1:8765` and enables no data sources. Run `curl -q --noproxy '*' -fsS http://127.0.0.1:8765/healthz` for liveness. The `-q` and `--noproxy` flags keep local curl settings and HTTP proxies out of the bearer request. To test a real MCP call:

```sh
curl -q --noproxy '*' --fail-with-body -sS http://127.0.0.1:8765/mcp \
  -H "@$(dirname "$USAGELIMITS_AGENTS_SOURCE")/client.headers" \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -H 'MCP-Protocol-Version: 2025-06-18' \
  --data '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"codex_banked_resets","arguments":{}}}'
```

With no provider attached, expect `structuredContent` to be `{"status":"unavailable","reason":"not_configured"}`. Removing the authorization header must return HTTP `401`. A full MCP client negotiates via `initialize` and uses `tools/list` for discovery. `docker compose stop` stops this instance.

## Enable a data source

- **Personal Codex:** Under the non-root OS account that already has the intended native Codex sign-in, run `python3 -m usagelimits.host_helper --socket /absolute/private-dir/account.sock --codex /absolute/path/to/codex`. The socket directory must be owned by that user with mode `0700`; give it no other files. In a private Compose override, mount just that directory read-only, set `USAGELIMITS_CODEX_SOCKET` to the in-container socket path, and run the container as the same UID. Do **not** mount an auth file, a home directory, or the Codex app-server transport into the MCP container. The helper uses only the documented [`account/rateLimits/read` and `account/usage/read`](https://developers.openai.com/codex/app-server) methods. Older providers may omit the reset summary or dates. There is no private-endpoint fallback.
- **Organization API reports:** Mount a runtime-readable mode-`0600` reporting key and set `USAGELIMITS_OPENAI_ADMIN_KEY_FILE` to its **container path**, `USAGELIMITS_OPENAI_ORG_ID` to the approved organization, and `USAGELIMITS_OPENAI_PROJECT_IDS` to the permitted comma-separated projects. For intentional org-wide reporting, omit projects and set `USAGELIMITS_OPENAI_ALLOW_ORG_WIDE=1`. Use an authorized reporting credential; an ordinary project key may not work. Both API tools accept `start_date` and `end_date` (`YYYY-MM-DD`, UTC, start inclusive, end exclusive, 1–31 days). Callers cannot supply credentials or override the organization/project scope.

## Access and verification

Use a separate high-entropy bearer per approved client and a private authenticated route for remote access. Authorization is **per client, not per conversation**: do not attach this server to a shared agent profile with unapproved conversations. All authorized clients of an instance can read its configured reports; use separate instances for different trust scopes. Never publish the service itself to the internet. Store `0600` allowlists and keys outside Git; restart the MCP service after changing an allowlist. The Docker build allowlists runtime source files and excludes the host helper, tests, and secrets. Transport diagnostics can include a validated request ID, but not bearer values, account IDs, or reset details.

Run `python3 -m unittest discover -s tests -q` for the synthetic suite. For a deployed instance, also test a real authorized read, missing and incorrect bearers (`401`), and the loopback-only port binding. A healthy container alone does not prove that a provider is connected.
