# Spec: folder management on `proton_mail` and `proton_drive`

**Status:** implemented; full proton suite green locally. Branch
`feat/proton-folder-management`, PR against `main`.
**Source:** implements `proton-folder-management-design-final.md` (Rev 11) from
the agent's design tree (maciej-makowski/hermes-designs), against proton-cli
at `v5.1.0` (the deployed binary). Self-contained: repo readers need neither
the design doc nor its evidence dir; every mechanic below maps to a named test
in `proton/tests/`.

## 1. What ships

Nine actions, one per CLI argv shape, all riding the standing confirm gate
except the one read.

| Action | Tool | Gate |
|---|---|---|
| `mailboxes_list` | `proton_mail` | read |
| `mailbox_create` | `proton_mail` | gated |
| `mailbox_update` | `proton_mail` | gated |
| `mailbox_delete` | `proton_mail` | gated |
| `mailbox_reorder` | `proton_mail` | gated |
| `create` | `proton_drive` | gated |
| `move` | `proton_drive` | gated |
| `copy` | `proton_drive` | gated |
| `rename` | `proton_drive` | gated |

Mail takes one `kind` parameter (`folder` or `label`) instead of ten action
names: the CLI builds both trees from one function, so one action per verb
covers both. Folder-only parameters (`parent`, `notify`) are refused for
`kind: label`.

Plus: `proton_mcp/runner.py` (`extra_flags`), `proton_mcp/base.py`
(`applied` override in `dispatch`, `already_exists` pass-through and next_step
in `_dry_run_envelope`, `extra_flags` forwarding in `_run`),
`proton_mcp/server.py` (the `mailboxes_list` read, the new parameter
descriptions, both tool description strings), `proton/README.md` (action rows
and a folder-management section).

Registered tool count stays 4.

## 2. Argv table

The runner prepends `[proton, --output, json, --no-input]`, then `--dry-run`
on a preview call, then any `extra_flags`, then the verb argv below. Flags
come first, then a literal `--`, then positionals, so an id or path that
starts with `-` still arrives as data; `mailboxes_list` and the mail `create`
take no positionals and emit no `--`. `mailbox_reorder` always emits `--`; on
the `--alphabetical` form it is trailing and carries nothing (design §3.1
prints it in the row).

**`proton_mail`** — `<tree>` is `folders` for `kind: folder` and `labels` for
`kind: label`.

| Action | Verb argv (after the prepended region) |
|---|---|
| `mailboxes_list` | `mail settings <tree> list` |
| `mailbox_create` | `mail settings <tree> create --name NAME [--color C] [--parent F] [--notify=<true\|false>]` |
| `mailbox_update` | `mail settings <tree> update [--name N] [--color C] [--parent F\|none] [--notify=<true\|false>] -- ID` |
| `mailbox_delete` | `mail settings <tree> delete -- ID...` (+ `--yes` in the leading region on the real run only) |
| `mailbox_reorder` | `mail settings <tree> reorder [--alphabetical] -- ID...` |

Notes:

- `--notify` travels as `--notify=<true|false>` whenever the caller passes it
  (create and update alike). On update the CLI acts only on a flag it saw
  changed (`c.Changed("notify")`), so omitting the flag would turn `notify:
  true` into a silent no-op; on create the CLI's own default is true.
- `--parent none` is a value, not a missing flag: an update returns the folder
  to the top level, a create omits the flag (equivalently, no parent).
- The update positional is the **resolved id**, never the caller's name: the
  CLI looks the positional up as a label id verbatim.
- `--color` is a pass-through (accent name or `#RRGGBB`). Absent, the CLI
  applies `#8080FF` on create and keeps the current colour on update.
- `--yes` is a root-persistent flag. It rides the leading region because that
  keeps the verb argv one shape across actions and the dry-run prefix
  assertion one exact prefix; the CLI would also parse it in the verb argv.

**`proton_drive`**

| Action | Verb argv |
|---|---|
| `create` | `drive items create -- PATH` |
| `move` | `drive items move --into DEST [FILTER] -- PATH...` |
| `copy` | `drive items copy --into DEST [FILTER] -- PATH...` |
| `rename` | `drive items update --name NAME -- PATH` |

`[FILTER]` is, in this order: `--keyword K`, `--pattern P`, `--larger-than
SZ`, `--smaller-than SZ`, `--older-than D`, `--newer-than D`, `--scope DIR`,
`--recursive`, `--all`, `--limit N`. Booleans are bare switches: a `false`
value omits the flag. A call with no filter emits none of them.

The Drive `filter` object's keys map one for one to those flags:
`keyword`, `pattern`, `larger_than`, `smaller_than`, `older_than`,
`newer_than`, `scope`, `recursive` (boolean), `all` (boolean), `limit`
(integer). No other key is accepted.

## 3. Validation order

Every refusal is the existing structured validation error (`success: false`,
`validation: true`, `error` naming the cause, `exit_code: null`), and the CLI
never runs. For a gated action the refusal rides the dry-run envelope when
`confirm` is absent/false and the result envelope when it is true.

**`mailbox_*`, in order:**

1. `kind` present and one of `folder`, `label`.
2. `kind: label` with `parent` or `notify` present → refused, naming the
   parameter (labels do not nest and are not a landing place for mail).
3. Per action:
   - `mailbox_create` requires a non-empty `name` (non-empty after stripping
     spaces); `color` must be a non-empty string; `parent` a non-empty string;
     `notify` a boolean.
   - `mailbox_update` requires `ref` plus at least one of `name`, `color`,
     `parent`, `notify`; a present-but-empty `name` is refused rather than
     silently dropped; the same type checks as create.
   - `mailbox_delete` requires `refs` (a list) or `ref`, each reference a
     non-empty string, at most 100.
   - `mailbox_reorder` requires exactly one of `refs`/`ref` and
     `alphabetical: true`; a `refs` list is capped at 100 like delete.
4. Reference resolution (update, delete, reorder only): one list read of the
   chosen tree. Every reference must match exactly one row — by full id
   first, then case-insensitive name. No match is a `not_found` validation
   refusal (`reason: "not_found"`); two matches is `ambiguous` with the
   candidate ids in `candidates`. The resolved rows (id, name, path, colour)
   travel in the preview; only ids reach argv.

If the list read itself fails (auth, network, exit 5), its result is returned
**untagged**, as the CLI's own error: a read that ran is never labelled a
validation failure. A successful read the wrapper cannot parse is handed back
the same way rather than guessed at.

**`drive_*`, in order:**

1. `create`/`rename` require `path` starting with `/`; `move`/`copy` require
   `into` starting with `/` plus at least one of `paths` (each starting with
   `/`, at most 50) and `filter`.
2. `filter` accepts only the keys above, each of its declared type. When
   `paths` is absent the filter must **name a selection**: `keyword`,
   `pattern`, `larger_than`, `smaller_than`, `older_than`, `newer_than` or
   `scope` set to a non-empty string, or `all: true` — besides `limit`.
   `recursive` is a modifier, not a selection, so `{recursive: true}` with no
   `paths` is refused like an empty filter, while `paths` + `{recursive:
   true}` is accepted because the paths are the selection. `{all: false}`
   selects nothing and is refused with no paths.
3. `limit` must be a positive integer; `0` is the CLI's own no-cap value and
   is refused (a `scope: /` filter with `limit: 0` would sweep the whole
   drive with no cap and no `--all`).
4. `rename` requires a non-empty `name` with no `/` in it.

## 4. Caps and rails

| Bound | Value | Why |
|---|---|---|
| `mailbox_delete` / `mailbox_reorder` refs | 100 per call | the mail settings verbs carry no cap; 100 is the wrapper's own, bounding one call's blast radius and keeping the preview readable |
| `drive move` / `copy` paths | 50 per call | the drive bulk verbs default to 150; 50 sits under the CLI's own rail |
| filtered drive move/copy | `--limit 150` when the caller gives no cap | the CLI's own default (`defaultLimit`) |
| `all: true` on drive move/copy | preview allowed, real run needs `confirm=true` | the whole-drive case is the largest reachable action |

A filtered drive move/copy with `all: true` and no narrowing key carries the
wrapper's `note` in the preview: the CLI's own warning goes to stderr, which a
parsed JSON run drops.

## 5. Gating, previews and envelopes

Every mutating action runs twice in the normal flow: `confirm=false` is one
CLI call with `--dry-run`, `confirm=true` is the real call. Both contain the
CLI's JSON object in `data`.

Preview envelope (the existing `_dry_run_envelope` shape):

```json
{"success": true, "applied": false, "dry_run": true, "action": "<action>",
 "preview": { ...runner result..., "<wrapper keys>": ... },
 "next_step": "Nothing changed. Ask user to approve, then call again with confirm=true."}
```

Wrapper preview additions (absent keys omitted):

| Action | Additions |
|---|---|
| `mailbox_create` | `requested` = `{name, color, parent, notify}` as passed (labels: name/colour only) |
| `mailbox_update` | `resolved_row` = `{id, name, path, color}` before the change; `requested` = the fields passed |
| `mailbox_delete` | `resolved_rows` = `[{id, name, path, color}, ...]` from the resolving read |
| `mailbox_reorder` | `resolved_rows` in the order the CLI computed (read from the answer's `ids`); absent on the `--alphabetical` form, which names no rows |
| `create` (drive) | on the already-exists short-circuit: `already_exists: true` and `ids: [<link_id>]`; otherwise nothing (`paths` already names each folder) |
| `move` / `copy` | `into` = the destination the caller passed; `filter` = the narrowing keys as emitted (including the limit actually used); `note` when `all` is set with no narrowing key |
| `rename` | `requested_name` = the new name |

Real-run shapes (the wrapper's top level; `data` is the CLI object):

- `mailbox_create` → `{"success": true, "applied": true, "data": {"action": "created", "count": 1, "dry_run": false, "kind": "folder", "name": "Receipts", "ids": ["<id>"]}}`
- `mailbox_update` → `action: updated` with `ids`, and `name` only when the update renames
- `mailbox_delete` → `action: deleted`, `count: N`, `ids`, `name` when N is 1
- `mailbox_reorder` → `action: reordered`, `ids` in the final order
- `create` (drive) → `action: created`, `count` = folders made, `paths` = the planned paths, `name` = the leaf; **no ids** (one `get` afterwards names it)
- `move` / `copy` → `action: moved` / `copied`, `count`, `ids`
- `rename` → `action: updated`, `count: 1`, `name` = the old basename; no `kind`, no `ids`

`mailboxes_list` passes the runner result through unchanged (like
`drafts_list`): `data` is `{"folders": [...], "count": N}` or `{"labels":
[...], "count": N}`, with rows carrying `id`, `name`, `color`, `type`,
`path` (folders), `parent` (folders), `notify` (folders).

### The `applied` override

`dispatch`'s real branch derives `applied` from an explicit `applied` key
when the tool supplies one (`res.get("applied", res.get("success", False))`),
so the drive create short-circuit can answer `applied: false` on a successful
call. The preview envelope lifts `already_exists` and, when it is true, uses
`next_step: "Nothing changed: the folder already exists."` instead of the
approval wording — a confirm call would change nothing.

Drive `create` is idempotent by pre-check: one `drive items get PATH` first.

- A present **folder** short-circuits into `{"success": true, "applied":
  false, "already_exists": true, "ids": ["<link_id>"], "data": {"action":
  "created", "count": 0, "dry_run": <the run's own flag>, "kind": "folder",
  "name": "<path>"}}`; the create never runs.
- A **file** at that path is refused as a conflict (`conflict: true`, the
  error naming the file). The refusal is untagged: a read ran.
- A not-found answer proceeds to the create plan. Any other failure (auth,
  network, unexpected exit) is returned as the CLI's own error, untagged.

### The `--yes` seam

`runner.run` gained `extra_flags: list[str] | None = None`, appended to the
leading region after `--dry-run` when previewing. The prefix
`[bin, --output, json, --no-input, --dry-run]` that `_run` asserts is
therefore untouched, and with the argument absent the argv layout is
byte-identical to before. `MailTool` passes `["--yes"]` only on the real run
of `mailbox_delete`; the preview passes nothing, because the CLI consults
consent only on the real path.

## 6. Test map

`proton/tests/test_runner.py`

| Test | Covers |
|---|---|
| `test_extra_flags_join_the_prepended_region` | `--yes` placement after `--dry-run`, prefix intact |
| `test_extra_flags_without_dry_run` | placement with no preview flag |
| `test_absent_extra_flags_leave_argv_unchanged` | absent → unchanged argv |
| `test_empty_extra_flags_leave_argv_unchanged` | empty list → unchanged argv |

`proton/tests/test_tools.py`

| Test | Covers |
|---|---|
| `test_mailboxes_list_argv_per_kind` | `mail settings <tree> list` for both kinds, no `--dry-run` |
| `test_mailboxes_list_requires_a_known_kind` | missing/unknown `kind` refused, zero CLI calls |
| `test_mailbox_create_folder_argv_and_requested` | full create argv, no `--`, `requested` echo |
| `test_mailbox_create_label_minimal_argv` | label tree, name only |
| `test_mailbox_create_notify_false_is_emitted` | `--notify=false` present |
| `test_mailbox_create_validation` | empty/missing name, colour/parent/notify types, label refusals |
| `test_mailbox_update_argv_uses_resolved_id` | positional is the resolved id; full flag set incl. `--parent none` |
| `test_mailbox_update_label_omits_folder_only_flags` | label update argv |
| `test_mailbox_update_notify_true_is_spelled_out` | `--notify=true` emitted (the update no-op fix) |
| `test_mailbox_update_validation` | missing ref/fields, empty name, label refusal |
| `test_mailbox_update_resolution_refusals` | not_found / ambiguous with candidates |
| `test_mailbox_update_list_failure_is_untagged` | auth failure returned as the CLI's own |
| `test_mailbox_delete_preview_and_real_argv` | resolved ids, `--yes` real only, resolved rows |
| `test_mailbox_delete_ref_alias_and_cap_boundary` | `ref` alias, 100 accepted, 101 refused |
| `test_mailbox_delete_shape_refusals` | string refs, empty refs, non-string items |
| `test_mailbox_reorder_refs_argv_and_row_order` | refs argv, rows in the CLI's resulting order |
| `test_mailbox_reorder_alphabetical_argv` | `--alphabetical` form |
| `test_mailbox_reorder_rails` | neither/both, non-boolean, 101 refs |
| `test_mailbox_reorder_accepts_100_refs` | cap boundary |
| `test_mailbox_reorder_uses_caller_order` | the wrapper never reorders refs |
| `test_folder_actions_are_gated` | gating sets |
| `test_drive_create_pre_check_then_create` | get then create, dry-run placement |
| `test_drive_create_already_exists_short_circuits` | one get, no create, `applied: false`, ids |
| `test_drive_create_already_exists_preview_envelope` | `already_exists` next_step |
| `test_drive_create_file_conflict` | file-at-path refused, no create |
| `test_drive_create_get_failure_passes_through` | untagged CLI error |
| `test_drive_create_requires_absolute_path` | non-absolute/missing path |
| `test_drive_rename_argv` | `update --name NAME -- PATH`, `requested_name` |
| `test_drive_rename_validation` | path, empty name, slash in name |
| `test_drive_move_paths_argv` | path-only argv, no filter, no limit |
| `test_drive_relocate_filter_argv_and_echo` | flag order, `recursive`, echo |
| `test_drive_move_filter_defaults_limit_150` | default rail |
| `test_drive_move_all_rail_preview_then_real` | `--all` preview then real, note |
| `test_drive_move_all_needs_confirm_on_the_real_path` | the tool-layer rail |
| `test_drive_move_all_with_narrowing_has_no_note` | note only when unbounded |
| `test_drive_relocate_validation` | into/paths/key types, selection rule, `limit` 0, unknown key |
| `test_drive_relocate_path_cap_boundary` | 50 accepted, 51 refused |
| `test_drive_relocate_paths_plus_recursive_filter_accepted` | paths + `{recursive}` |
| `test_drive_move_preview_envelope` | preview shape |

`proton/tests/test_mcp_tools.py`

| Test | Covers |
|---|---|
| `test_action_enums_mirror_tool_layer` | the served enums carry all nine actions |
| `test_proton_mail_schema_carries_mailbox_actions_and_params` | enum, reads/gated split, param types, description |
| `test_proton_drive_schema_carries_folder_actions_and_params` | enum, gated split, the drive filter object, description |
| `test_drive_create_already_exists_through_dispatch` | preview and real envelopes at the MCP boundary |
| `test_mailbox_delete_through_dispatch` | list read, `--dry-run` preview, `--yes` real |

## 7. Notes and deliberate choices

- `mailbox_reorder`'s `--alphabetical` form does no resolving read and adds no
  `resolved_rows`: it names no rows to resolve, and the CLI's preview already
  carries the ids in the resulting order. The refs form attaches the rows in
  the order the CLI computed.
- The drive create duplicate-file refusal is untagged even though the whole
  call ends as a validation-shaped refusal: a `get` ran, and the tag's
  invariant is "the CLI never ran" (the download over-budget precedent).
- `mailbox_update` resolves before it builds the flag block, so an unknown
  reference never reaches argv; the one read per gated call is the price of a
  preview that names what will change (design D6).
- Moving a folder into itself or a descendant is not guarded here: the server
  refuses it and the CLI's error is returned unchanged (design K5).
