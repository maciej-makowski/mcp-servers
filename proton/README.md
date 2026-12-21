# proton-mcp

A local, self-written **stdio MCP server** that wraps [`proton-cli`](https://github.com/roman-16/proton-cli) and exposes **Proton Mail, Calendar, Drive and Photos** to an MCP client (e.g. [Hermes Agent](https://hermes-agent.nousresearch.com/docs)) as four tools: `proton_mail`, `proton_calendar`, `proton_drive`, `proton_photos`.

No third-party plugin: the wrapper is small, owned, and testable. Every mutating action outside the ungated drafts write class (`drafts_create`, `reply_draft`, `drafts_update`) is structurally gated behind an explicit `confirm` boolean that defaults to a CLI `--dry-run`; the gated actions cannot change anything without explicit approval. The server never sees or stores credentials; authentication lives entirely inside proton-cli's own interactive login.

## What it does

- Shells out to the `proton` binary with `--output json --no-input` on every call, parses JSON, and maps exit codes to structured errors.
- Email bodies are piped **over stdin** (never in argv).
- Gated (mutating) actions are double-keyed: `confirm=false` (default) → the CLI runs with `--dry-run` and returns a preview envelope; `confirm=true` → runs for real.
- Bulk actions (via a mail filter object) are limited by construction: `--limit 150` by default; `all=true` must be explicit *and* also requires `confirm=true`.
- Mail reads page: `proton_mail` `list` and `search` take `page` (zero-based) and `limit` (rows per page, 1 to 200). Absent parameters emit no flags, so existing callers see the CLI's own defaults. `limit: 0` is refused on those actions because the CLI reads it as the whole collection; `filter.limit` and `filter.all` are refused there too, since a read would accept and then drop them. Every other action refuses the pair rather than ignoring it.
- Blocking subprocess calls run off the event loop (`asyncio.to_thread`), so the stdio server stays responsive.

## Install

Prereqs: `python3` (>=3.10), `git`, and the `proton` binary already installed (see below).

```sh
git clone <this-repo> proton-mcp && cd proton-mcp
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"          # runtime + pytest
.venv/bin/python -m pytest -q              # sanity: suite must pass
```

### The proton binary

Install proton-cli from a **verified release** — download the platform tarball plus the release's `checksums.txt` from the same release and verify the SHA-256 matches before running anything:

```sh
sha256sum -c <(grep 'proton-cli_.*_linux_arm64.tar.gz' checksums.txt)
```

> **Note:** per upstream documentation, neither the release binaries nor `checksums.txt` are cryptographically signed — the SHA-256 match against the same-release checksums file is the only available verification. See [SECURITY.md](SECURITY.md) for the trust model.

Set `PROTON_NO_UPDATE_CHECK=1` in the environment that runs the server; treat `proton update` as a deliberate manual action (re-download + re-verify checksums), never an automatic one.

### Register with Hermes

In Hermes config (`~/.hermes/config.yaml` or via `hermes` MCP settings):

```yaml
mcp_servers:
  proton:
    command: /home/<user>/proton-mcp/.venv/bin/python
    args: ["-m", "proton_mcp.server"]
    env:
      PROTON_NO_UPDATE_CHECK: "1"
    timeout: 120
```

Log in once, user-only (never automate this — password + 2FA):

```sh
~/.hermes/bin/proton account login
```

## Tools & actions

| Tool | Reads (run directly) | Gated (`confirm=true`) |
|---|---|---|
| `proton_mail` | `status`, `list`, `search`, `get`, `mailboxes_list`, `attachments_list`, `attachments_download`, `conversation_attachments_list`, `conversation_attachments_download`, `drafts_list`, `drafts_get`, `drafts_create`, `reply_draft`, `drafts_update` | `send`, `move`, `label`, `unlabel`, `mark`, `trash`, `drafts_send`, `drafts_delete`, `mailbox_create`, `mailbox_update`, `mailbox_delete`, `mailbox_reorder` |
| `proton_calendar` | `calendars`, `events_list`, `events_get` | `events_create`, `events_delete` |
| `proton_drive` | `list`, `get`, `download` | `upload`, `trash`, `create`, `move`, `copy`, `rename` |
| `proton_photos` | `list`, `albums`, `download` | `trash`, `delete`, `favorite`, `unfavorite` |

Every call takes `{"action": ..., "params": {...}}`. `download` is a read but writes locally — only into a caller-named `dest_dir`. Mail `send`, `drafts_create`, `reply_draft` and `drafts_update` accept an optional `attach` list of paths staged under `/srv/mcp_files/send` at 0644, each named as the attachment should read: every path must resolve under the send dir and exist as a regular file, the total attachment bytes across one call are capped at 200 MiB, and anything outside the send dir is refused before the CLI runs. On `drafts_update`, `attach` adds to the attachments already on the draft and `detach` removes them by name or id; renaming is one update carrying `detach` (old name) and `attach` (a spool file whose basename is the new name), since Proton has no mail-attachment rename verb.

Body format: `send`, `drafts_create`, `reply_draft` and `drafts_update` accept an optional `format` of `text` or `html`. `text` sends a plain-text body; `html` sends the body as HTML and passes the CLI's `--html`, so the caller renders the markup (the wrapper never converts or sanitises it). Absent keeps the action's present behaviour: plain text for send and drafts create, the original message's shape for a reply, and the stored body type on `drafts_update` (where the flag is tri-state: `format: text` passes `--html=false` and `format: html` passes `--html`, and a `format` requires a body in the same call). Any other value, or a `format` on a different action, is refused before the CLI runs.

Draft workflow: `drafts_create` or `reply_draft` writes a draft (the body rides inline as `body`, or spool-staged as a `body_path` under `/srv/mcp_files/send`, which goes through the same containment gate and 200 MiB cap as the attach list, read by the wrapper and piped over stdin), `drafts_list` and `drafts_get` review the draft as stored, `drafts_update` revises it in place (subject, `to`/`cc`/`bcc`, body, `format`, `attach` and `detach` — read the draft with `drafts_get` before rewriting text you did not author; an empty recipient array clears that list, and a subject-only update leaves the stored body untouched), and the gated `drafts_send` delivers it after the confirm gate. `drafts_create` and `reply_draft` also accept `attach` (spool paths under the same gate and 200 MiB per-call cap, one `--attach=<resolved path>` per file after the format flags), and so does `drafts_update` (which adds files without touching the attachments already on the draft); a non-empty attach list gets the 300 s upload budget on all four composing actions. `drafts_delete` is the gated cleanup path: by default it moves the named draft ids to Trash (`permanent: false`, restorable from the Proton client) and the preview names each draft; `permanent: true` permanently deletes them and cannot be undone. Both draft actions take ids only and check each id against the Drafts listing before running. `drafts_send`'s dry-run preview already names the draft's own id, so the preview is a concrete address confirmation before approval.

### Photos (`proton_photos`)

- Reads: `list` (flags `album`, `tag`, `limit`, `page`, `sort`, `desc`), `albums` (maps to `drive photos albums list`; sorts by `name` or `photos`), and `download` (a `ref` link_id + a required `dest_dir`, optional `force`).
- Gated: `trash`, `delete`, `favorite`, `unfavorite` — each takes `ref` (single) or `refs` (list) of photo link_ids.
- **No filenames:** the CLI's photo objects have no filename field. Address photos by `link_id` (from `list` results) or by `capture_time` via a list query. Because of this, `download` takes a caller-named `dest_dir` (like the Drive tool), and there is no `get` action: `download --dest -` streams raw binary to stdout (verified), which the JSON runner cannot convey, and the CLI exposes no per-photo metadata verb.
- **`delete` is PERMANENT** — photos are removed outright, not moved to trash. Every dry-run preview response for `delete` carries a `warning` to that effect.
- Album management (`albums create/add/remove/update/delete/share`) and photo upload/links/share are deliberately not exposed yet; only `albums list` is wired.
- The drive library (`drive items list`) is separate from the photo library and cannot be mounted/browsed as photos — the CLI keeps them in disjoint namespaces.

### Folder management (`proton_mail` and `proton_drive`)

`proton_mail` manages the two trees Proton keeps apart — folders (a message lives in one) and labels (a message carries any number) — through one `kind` parameter (`folder` or `label`) rather than ten action names, because the CLI builds both trees from one command. `mailboxes_list` lists one tree; `mailbox_create`, `mailbox_update`, `mailbox_delete` and `mailbox_reorder` are gated. Folders only nest, so `parent` and `notify` are refused for `kind: label`. `mailbox_update`, `mailbox_delete` and `mailbox_reorder` take ids (preferred) or names: the wrapper reads the tree once first, resolves each reference (unknown → refusal, a name matching two rows → refused with the candidate ids) and sends only the resolved ids to the CLI. The preview shows those rows (`resolved_row`/`resolved_rows`) before anything is deleted or reordered. `mailbox_delete` is the CLI's Forever class; the wrapper adds `--yes` itself on the real run, so consent cannot be skipped. A delete removes the folder or label, not the mail it held (the CLI's own guide; the messages stay in `all`).

`proton_drive` gains `create`, `move`, `copy` and `rename`. `create` is idempotent: it reads the path first, and when the folder is already there it returns `applied: false, already_exists: true` with the folder's id instead of running the create (a file at that path is refused as a conflict). `move`/`copy` take `paths` (at most 50) and/or a `filter` selection (`keyword`, `pattern`, `larger_than`, `smaller_than`, `older_than`, `newer_than`, `scope`, `recursive`, `all`, `limit`) plus a required `into`; a path-less filter must name a selection (`recursive` and `limit` only modify one), `limit` must be positive (0 is the CLI's no-cap value and is refused), a filtered call carries the CLI's 150-item cap by default, and `all: true` is previewed but only applies on a `confirm=true` call. Renaming is `drive items update --name` — a bare name, no path.

`confirm: true` is required for every mutation above; the previews carry `resolved_row(s)`, `requested`, `into`, `filter` and `requested_name` where they apply. See [docs/folder-management-spec.md](docs/folder-management-spec.md) for the argv table, validation order and test map.

**Caveat:** the `status` action is remapped to `proton mail messages count`, whose CLI verb supports **only `--folder`** — no other filter key maps to it. Filter keys other than `folder` are silently dropped for `status`; use `list`/`search` for full filter support.

**More live-verified CLI contract notes** (hidden inbox-category label IDs, ref-ID flag-parsing quirks, ref-batch length caps, export/backup usage): see [docs/live-notes.md](docs/live-notes.md).

### Bulk filter rails (`proton_mail` gated actions)

Bulk gated actions (`move`, `label`, `unlabel`, `mark`, `trash`) accept either explicit `refs` (message ids) **or** a filter object — never both:

```json
{"action": "trash", "params": {"filter": {"folder": "Inbox", "older_than": "180d"}}}
```

Rails enforced by the wrapper on every bulk action:

- `limit` defaults to **150** (matching the CLI) unless an explicit integer `limit` is given.
- `all: true` (unbounded) must be explicit **and additionally requires `confirm=true`** to apply.
- Every bulk response includes `affected_count` and the filter actually applied, so the agent can report scope before a real run.
- A dry-run failure returns `next_step` telling you to fix the cause before retrying; the CLI was never applied (`applied: false` either way).

### Confirm-gating flow

1. Call the gated action with default `confirm=false`:

   ```json
   {"action": "send", "params": {"to": "x@example.com", "subject": "Hi", "body": "hello", "attach": ["/srv/mcp_files/send/report.pdf"]}}
   ```

   → the CLI runs with `--dry-run`; response: `{"applied": false, "dry_run": true, "preview": {...}, "next_step": "Nothing changed. Ask user to approve, then call again with confirm=true."}`

2. Show the preview to the user. On explicit approval, call again with `confirm: true` (top level of the tool arguments, or `confirm: true` inside `params` — if both are given, `params.confirm` wins) → runs for real: `{"applied": true, "dry_run": false, ...}`.

There is no batch confirm and no persistent approval: every real run needs its own `confirm=true` call.

## Exit codes

| Exit | Meaning | Result |
|---|---|---|
| 0 | ok | success, parsed JSON in `data` |
| 1 | bad-argument | failure, raw output in `raw` |
| 2 | auth-failed | failure, `auth_required: true` — run `proton account login` |
| 3 | not-found | failure |
| 4 | ambiguous | failure |
| 5 | network-or-server-error | failure |
| 6 | policy-denied | failure, `policy_denied: true` — refused by the CLI's confirmation policy |
| 7 | bug | failure — the CLI classified the error as a bug (e.g. an undecryptable draft body) |
| 130 | cancelled | failure |
| other | unknown | failure, `error` set |

A subprocess timeout or a missing binary also returns a structured failure; the server itself never crashes on CLI errors.

## Authentication model

- All credentials stay inside proton-cli: one interactive `proton account login` (SRP login against Proton's API), owned and driven by the user only.
- The MCP server and wrapper never see, store, or transport any secret. There is no credential surface in any tool schema.
- proton-cli stores the session locally with restrictive file permissions (`0600`); the account key is sealed under the user's login password.
- Sessions show up in Proton's account UI as a client named "Other"; revoke from there (or delete proton-cli's session file) to cut access. Revocation takes effect on the next API call.
- Logging out or revoking is safe for the server: calls simply start returning `auth_required` (exit 2).
- Scope guard: no Proton Pass / vault exposure — deliberately omitted.

## HTTP transport (containerised mode)

Besides the default stdio transport, the server can serve streamable HTTP at `/mcp` with bearer-token auth. This is the mode used by the containerised quadlet deployment.

| Env var | Meaning |
|---|---|
| `MCP_HOST` | Bind address (default `0.0.0.0`) |
| `MCP_PORT` | Listen port (default `8010`) |
| `MCP_BEARER` | Bearer token — **required whenever HTTP mode is enabled**; stdio remains the default when none of these are set |

HTTP mode is selected whenever `MCP_BEARER` or `MCP_PORT` is set; an unauthenticated HTTP listener cannot be started by accident.

```sh
curl -s http://127.0.0.1:8010/mcp \
  -H "Authorization: Bearer $MCP_BEARER" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"curl","version":"0"}}}'
```

## Development

```sh
.venv/bin/python -m pytest -q     # full suite (incl. a boot test of the real stdio server)
```

See [SECURITY.md](SECURITY.md) for the trust model and what leaves the machine.
