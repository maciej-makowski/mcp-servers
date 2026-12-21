"""Subprocess runner for the proton-cli binary.

Every invocation: run `proton --output json --no-input [<--dry-run>] [<extra
global flags>] <args...>` — the persistent global flags are PREPENDED before
the verb argv, never appended after it. They are registered on the CLI root's
PersistentFlags() (root.TraverseChildren parses pre-subcommand placement), so
prepending is valid; and it keeps the CLI's leading-dash-id protection intact:
with flags appended last, a leading-dash positional would trigger the CLI's
`--` insertion and demote those trailing flags to positional arguments; the
resulting refusal then depended on the verb's arity (argument-count on
fixed-arity verbs, a kit.Select hard-refusal on variadic gated verbs) for ~1
in 64 Base64URL ids that start with `-`; only if every demoted token also
resolved as a real ref name could a dropped --dry-run have let a real run
proceed. Pipe stdin text
over stdin (never argv), parse stdout as JSON (fallback: raw text) and map the
CLI's exit codes to a structured result dict.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

PROTON_BIN = Path.home() / ".hermes" / "bin" / "proton"

# Full argv of the last subprocess invocation (for the dry-run argv check).
LAST_ARGV: list[str] | None = None

# Subprocess timeout, resolved in run() in this order: the explicit
# `timeout` argument, then the PROTON_CLI_TIMEOUT env var (integer seconds,
# read at call time so tests and deploy config can repoint it), then this
# default. Unset, malformed or non-positive env values all land on the
# default (the download-budget helper's parsing rule): the wrapper never
# crashes on a bad env value. The 60 s default killed the matrix offsite
# nightly's ~930 MB drive upload mid-transfer; the upload action now pins
# its own 1800 s budget (tools.py), matching the relay helpers' MCP-side
# contract.
DEFAULT_TIMEOUT = 60


def _timeout_from_env() -> int:
    raw = os.environ.get("PROTON_CLI_TIMEOUT")
    if raw is None or not raw.strip():
        return DEFAULT_TIMEOUT
    try:
        value = int(raw.strip())
    except ValueError:
        return DEFAULT_TIMEOUT
    return value if value > 0 else DEFAULT_TIMEOUT


EXIT_MEANINGS = {
    0: "ok",
    1: "bad-argument",
    2: "auth-failed",
    3: "not-found",
    4: "ambiguous",
    5: "network-or-server-error",
    6: "policy-denied",
    7: "bug",
    130: "cancelled",
}


def _result(
    success: bool,
    exit_code: int | None,
    meaning: str | None = None,
    data=None,
    raw: str | None = None,
    error: str | None = None,
) -> dict:
    return {
        "success": success,
        "exit_code": exit_code,
        "meaning": meaning,
        "auth_required": exit_code == 2,
        "policy_denied": exit_code == 6,
        "data": data,
        "raw": raw,
        "error": error,
    }


def run(
    args: list[str],
    stdin_text: str | None = None,
    timeout: int | None = None,
    dry_run: bool = False,
    extra_flags: list[str] | None = None,
) -> dict:
    """Run proton-cli with args, return a structured result dict.

    The subprocess timeout resolves at call time: an explicit `timeout`
    argument wins, then the PROTON_CLI_TIMEOUT env var (integer seconds),
    then the 60 s default — byte-identical behavior when neither is set.

    `extra_flags` joins the prepended global region, after `--dry-run` when
    previewing (design §3.4): the flags are root-persistent and the CLI
    parses each level's flags while walking to the command, so either
    placement parses; keeping them in the leading region leaves the verb
    argv one shape and the dry-run prefix assertion one exact prefix.
    """
    if not PROTON_BIN.exists():
        return _result(
            False,
            None,
            error=f"proton binary not found at {PROTON_BIN}; install proton-cli there.",
        )

    if timeout is None:
        timeout = _timeout_from_env()

    # Global flags first, then (gated calls only) --dry-run, then the verb
    # argv — see the module docstring for why the flags lead.
    argv = [str(PROTON_BIN), "--output", "json", "--no-input"]
    if dry_run:
        argv.append("--dry-run")
    if extra_flags:
        argv += [str(f) for f in extra_flags]
    argv += list(args)

    global LAST_ARGV
    LAST_ARGV = list(argv)

    try:
        proc = subprocess.run(
            argv,
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        return _result(
            False,
            None,
            error=(
                f"proton-cli timed out after {exc.timeout}s "
                f"(args: {' '.join(args)}); try a smaller --limit or higher timeout."
            ),
        )
    except FileNotFoundError as exc:
        return _result(False, None, error=f"proton binary not found at {PROTON_BIN}: {exc}")

    meaning = EXIT_MEANINGS.get(proc.returncode)

    def _s(v) -> str:
        if isinstance(v, bytes):
            return v.decode("utf-8", errors="replace")
        return v or ""

    stdout = _s(proc.stdout)

    if meaning is None:
        return _result(
            False,
            proc.returncode,
            data=None,
            raw=stdout + _s(proc.stderr),
            error=f"Unexpected exit code {proc.returncode} from proton-cli.",
        )

    if meaning != "ok":
        # Non-zero exit: return raw combined output for diagnostics.
        raw = stdout + _s(proc.stderr)
        data = None
        try:
            data = json.loads(stdout) if stdout.strip() else None
        except json.JSONDecodeError:
            pass
        return _result(False, proc.returncode, meaning=meaning, data=data, raw=raw)

    # Success path: parse JSON, fall back to raw text.
    try:
        data = json.loads(stdout) if stdout.strip() else None
        raw = None if data is not None else stdout
    except json.JSONDecodeError:
        data, raw = None, stdout
    return _result(True, 0, meaning=meaning, data=data, raw=raw)
