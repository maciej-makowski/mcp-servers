#!/usr/bin/env python3
"""Tests for garmin-drive-listing.py (run: python3 this file).

The regression this pins: the checker and the prune both read the item list
from the TOP level of the proton_drive envelope, while the tool nests it
under ``data``. Live 2026-11-28 against a folder holding the day's upload the
checker still reported an empty listing ("newest Drive item not under 48 h
()"), and the nightly prune never found a ref. Every failure mode below must
be distinguishable from an empty folder.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
HELPER = os.path.join(HERE, "garmin-drive-listing.py")

# Captured live 2026-11-28 from mcp__proton__proton_drive list of
# /garmin-backups (shape verbatim, link_id shortened).
LIVE_ENVELOPE = {
    "success": True,
    "exit_code": 0,
    "meaning": "ok",
    "auth_required": False,
    "data": {
        "count": 1,
        "items": [{
            "link_id": "JrB4zXDkbOP6VpSG1sOxqM5I4pBs2nUqWsUekqBQruRfPMqDkdJWBbxZjGTsZ3cyLSImJFI6YRJzjLOVccoGPg==",
            "name": "garmin-archive-2026-11-28.age",
            "type": "file",
            "size": 362476900,
            "create_time": 1795858064,
            "modify_time": 1795858107,
        }],
        "total": 1,
    },
    "raw": None,
    "error": None,
}


def run(mode, payload, extra=()):
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
        handle.write(payload if isinstance(payload, str) else json.dumps(payload))
        path = handle.name
    try:
        proc = subprocess.run([sys.executable, HELPER, mode, path, *extra],
                              capture_output=True, text=True, timeout=60)
    finally:
        os.unlink(path)
    fields = {}
    for line in proc.stdout.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            fields[key] = value
    return proc, fields


class NewestTests(unittest.TestCase):
    def test_live_envelope_parses(self):
        proc, fields = run("newest", LIVE_ENVELOPE)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(fields["NEWEST_ITEM"], "garmin-archive-2026-11-28.age")
        self.assertEqual(fields["NEWEST_DATE"], "2026-11-28")
        self.assertEqual(fields["OLDEST_DATE"], "2026-11-28")
        self.assertEqual(fields["LIST_COUNT"], "1")

    def test_bare_list(self):
        payload = [{"name": "garmin-archive-2026-11-02.age"},
                   {"name": "garmin-archive-2026-11-27.age"}]
        proc, fields = run("newest", payload)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(fields["NEWEST_DATE"], "2026-11-27")
        self.assertEqual(fields["OLDEST_DATE"], "2026-11-02")

    def test_top_level_items_still_accepted(self):
        proc, fields = run("newest", {"items": [{"name": "garmin-archive-2026-11-05.age"}]})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(fields["NEWEST_DATE"], "2026-11-05")

    def test_empty_folder_is_not_an_error(self):
        proc, fields = run("newest", {"success": True, "data": {"count": 0, "items": []}})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(fields["NEWEST_DATE"], "")
        self.assertEqual(fields["LIST_COUNT"], "0")

    def test_non_stamp_names_ignored(self):
        proc, fields = run("newest", {"data": {"items": [
            {"name": "README.md"}, {"name": "garmin-archive-2026-11-28.age.part"},
            {"name": "garmin-archive-2026-11-09.age"}]}})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(fields["NEWEST_DATE"], "2026-11-09")
        self.assertEqual(fields["LIST_COUNT"], "3")


class FailureTests(unittest.TestCase):
    def assertFailed(self, payload, needle):
        proc, _ = run("newest", payload)
        self.assertEqual(proc.returncode, 3, proc.stdout)
        self.assertIn(needle, proc.stderr)

    def test_success_false(self):
        self.assertFailed({"success": False, "exit_code": 1,
                           "meaning": "not found", "data": None}, "failure")

    def test_auth_required(self):
        self.assertFailed({"success": True, "auth_required": True,
                           "data": {"items": []}}, "auth_required")

    def test_error_payload(self):
        self.assertFailed({"success": True, "error": "session expired",
                           "data": {"items": []}}, "session expired")

    def test_nonzero_exit_code(self):
        self.assertFailed({"success": True, "exit_code": 2, "meaning": "boom",
                           "data": {"items": []}}, "exit 2")

    def test_failure_nested_inside_data(self):
        self.assertFailed({"success": True,
                           "data": {"items": [], "error": "listing truncated"}},
                          "truncated")

    def test_gated_preview_refused(self):
        self.assertFailed({"applied": False, "dry_run": True,
                           "preview": {"action": "list"}}, "preview")

    def test_unparseable_output(self):
        self.assertFailed("<html>502 bad gateway</html>", "unparseable")

    def test_truncated_page_refused(self):
        self.assertFailed({"success": True,
                           "data": {"count": 50, "total": 900,
                                    "items": [{"name": "garmin-archive-2026-11-28.age"}]}},
                          "truncated")

    def test_missing_listing_data(self):
        self.assertFailed({"success": True, "data": None}, "data is null")


class NullAndOddShapeTests(unittest.TestCase):
    def test_null_items_is_an_empty_folder(self):
        proc, fields = run("newest", {"success": True, "data": {"items": None}})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(fields["LIST_COUNT"], "0")
        self.assertEqual(fields["NEWEST_DATE"], "")

    def test_path_only_item_matches(self):
        proc, fields = run("newest", {"data": {"items": [
            {"path": "garmin-archive-2026-11-07.age", "link_id": "p"}]}})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(fields["NEWEST_DATE"], "2026-11-07")

    def test_list_count_prefers_envelope_total(self):
        proc, fields = run("newest", {"data": {"total": 4, "count": 4, "items": [
            {"name": "garmin-archive-2026-11-28.age"}]}})
        self.assertEqual(proc.returncode, 3, proc.stderr)  # truncated, refuses


class UsageTests(unittest.TestCase):
    def runArgs(self, *argv):
        return subprocess.run([sys.executable, HELPER, *argv],
                              capture_output=True, text=True, timeout=60)

    def test_no_mode(self):
        self.assertEqual(self.runArgs().returncode, 2)

    def test_keep_days_zero_refused(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
            handle.write("[]")
            path = handle.name
        try:
            proc = self.runArgs("prune-refs", path, "--keep-days", "0")
        finally:
            os.unlink(path)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("at least 1", proc.stderr)

    def test_keep_days_rejected_elsewhere(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
            handle.write("[]")
            path = handle.name
        try:
            proc = self.runArgs("newest", path, "--keep-days", "14")
        finally:
            os.unlink(path)
        self.assertEqual(proc.returncode, 2)

    def test_missing_file(self):
        proc = self.runArgs("newest", "/nonexistent/nope.json")
        self.assertEqual(proc.returncode, 3)


class CheckModeTests(unittest.TestCase):
    def test_successful_envelope(self):
        proc, _ = run("check", {"success": True, "exit_code": 0,
                                "data": {"items": []}})
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_failed_trash_envelope(self):
        proc, _ = run("check", {"success": False, "exit_code": 1,
                                "meaning": "not found"})
        self.assertEqual(proc.returncode, 3)
        self.assertIn("not found", proc.stderr)


class PruneTests(unittest.TestCase):
    def test_only_old_stamps_returned(self):
        payload = {"success": True, "data": {"items": [
            {"name": "garmin-archive-2000-01-01.age", "link_id": "old"},
            {"name": "garmin-archive-2999-12-31.age", "link_id": "new"},
            {"name": "notes.txt", "link_id": "other"}]}}
        proc, _ = run("prune-refs", payload)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout), ["old"])

    def test_malformed_stamp_names_never_pruned(self):
        payload = {"data": {"items": [
            {"name": "garmin-archive-.age", "link_id": "empty-day"},
            {"name": "garmin-archive-2.age", "link_id": "short-day"},
            {"name": "garmin-archive-2000-01-01.age.bak", "link_id": "suffix"},
            {"name": "garmin-archive-2000-01-01.age", "link_id": "real"}]}}
        proc, _ = run("prune-refs", payload)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout), ["real"])

    def test_keep_days_override(self):
        payload = {"data": {"items": [
            {"name": "garmin-archive-2000-01-01.age", "link_id": "a"},
            {"name": "garmin-archive-2000-01-02.age", "link_id": "b"}]}}
        # a retention window wider than the stamps' age keeps everything
        proc, _ = run("prune-refs", payload, ("--keep-days", "100000"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout), [])

    def test_failed_listing_is_not_an_empty_prune(self):
        proc, _ = run("prune-refs", {"success": False, "meaning": "not found"})
        self.assertEqual(proc.returncode, 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
