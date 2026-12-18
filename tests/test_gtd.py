#!/usr/bin/env python3
"""Tests for the GTD backend in org-mcp: gtd_read parser, the 'gtd' profile,
global flock write serialization, and ORG_MCP_HTTP_TOKEN_FILE.

No Emacs required — the elisp boundary is stubbed.
Run: python3 -m unittest tests/test_gtd.py
"""
import datetime as dt
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["GTD_AGENDA_IGNORE"] = "future far 14"  # never ask a live Emacs
import gtd_read  # noqa: E402

spec = importlib.util.spec_from_file_location("orgmcp", ROOT / "org-mcp.py")
orgmcp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(orgmcp)

TODAY = dt.date(2026, 12, 18)


def rpc(method, params=None, rid=1):
    msg = {"jsonrpc": "2.0", "method": method, "id": rid}
    if params is not None:
        msg["params"] = params
    return msg


class StubEmacs:
    def __init__(self):
        self.calls = []

    def __enter__(self):
        self._orig = orgmcp.dispatch
        orgmcp.dispatch = lambda tool, args: (self.calls.append((tool, args)) or {"ok": True, "tool": tool})
        return self

    def __exit__(self, *exc):
        orgmcp.dispatch = self._orig


class Profile:
    def __init__(self, name):
        self.name = name

    def __enter__(self):
        self._orig = orgmcp.PROFILE
        orgmcp.PROFILE = self.name

    def __exit__(self, *exc):
        orgmcp.PROFILE = self._orig


class DeferredTests(unittest.TestCase):
    """`all` (the acp-mobile board) hides what C-c a t hides."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.notes = Path(self.tmp.name) / "Notes"
        self.notes.mkdir()
        (self.notes / "agenda.org").write_text(
            "* TODO Plain\n"
            "* TODO Sched next year\nSCHEDULED: <2027-11-06 Sat>\n"
            "* NEXT Sched tomorrow\nSCHEDULED: <2026-12-19 Sat>\n"
            "* NEXT Sched today\nSCHEDULED: <2026-12-18 Fri>\n"
            "* NEXT Today with far deadline\nSCHEDULED: <2026-12-18 Fri> DEADLINE: <2027-02-15 Mon>\n"
            "* NEXT Far deadline only\nDEADLINE: <2027-02-15 Mon +1m>\n"
            "* TODO Deadline in 10 days\nDEADLINE: <2026-12-28 Mon>\n"
            "* TODO Deadline in 3 days\nDEADLINE: <2026-12-21 Mon>\n"
            "* WAITING Follow-up Monday\nSCHEDULED: <2026-12-21 Mon>\n"
            "* SOMEDAY Someday later\nSCHEDULED: <2027-06-01 Tue>\n",
            encoding="utf-8",
        )
        self._env = os.environ.get("GTD_AGENDA_IGNORE")

    def tearDown(self):
        os.environ["GTD_AGENDA_IGNORE"] = self._env
        self.tmp.cleanup()

    def titles(self, mode):
        q = gtd_read.queue_payload(self.notes, mode=mode, today=TODAY, cards_dir=Path(self.tmp.name))
        return {i["title"] for i in q["items"]}

    def test_all_hides_deferred_todo_next(self):
        got = self.titles("all")
        for t in ("Sched next year", "Sched tomorrow", "Far deadline only"):
            self.assertNotIn(t, got)
        for t in ("Plain", "Sched today", "Today with far deadline",
                  "Deadline in 10 days", "Deadline in 3 days"):
            self.assertIn(t, got)

    def test_all_keeps_waiting_and_someday(self):
        got = self.titles("all")
        self.assertIn("Follow-up Monday", got)
        self.assertIn("Someday later", got)

    def test_future_mode(self):
        self.assertEqual(self.titles("future"), {
            "Sched next year", "Sched tomorrow", "Far deadline only",
            "Follow-up Monday", "Someday later"})

    def test_far_deadline_bucket(self):
        q = gtd_read.queue_payload(self.notes, mode="future", today=TODAY, cards_dir=Path(self.tmp.name))
        by = {i["title"]: i for i in q["items"]}
        self.assertEqual(by["Far deadline only"]["bucket"], "future")
        self.assertTrue(by["Far deadline only"]["deferred"])

    def test_warning_days_follow_emacs(self):
        os.environ["GTD_AGENDA_IGNORE"] = "future far 7"
        self.assertNotIn("Deadline in 10 days", self.titles("all"))

    def test_emacs_without_settings_keeps_scheduled_floor(self):
        os.environ["GTD_AGENDA_IGNORE"] = "nil nil 14"
        got = self.titles("all")
        self.assertNotIn("Sched next year", got)
        self.assertIn("Far deadline only", got)


class GtdReadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.notes = Path(self.tmp.name) / "Notes"
        (self.notes / "projects").mkdir(parents=True)
        (self.notes / "daily").mkdir(parents=True)
        self.cards = Path(self.tmp.name) / "cards"
        self.cards.mkdir()

        (self.notes / "inbox.org").write_text(
            "* TODO Clarify API gateway spec\n"
            ":PROPERTIES:\n:ID: 11111111-1111-4111-8111-000000000001\n:CREATED: [2026-12-10]\n:END:\n"
            "See https://github.com/acme/repo/pull/42\n\n"
            "* TODO Choose retention window :@decide:\n"
            ":PROPERTIES:\n:ID: 11111111-1111-4111-8111-000000000002\n:END:\n"
            "Option A vs B.\n\n"
            "* DONE Already finished\n",
            encoding="utf-8",
        )
        (self.notes / "agenda.org").write_text(
            "* TODO Overdue renewal\n"
            "DEADLINE: <2026-12-17 Thu>\n"
            ":PROPERTIES:\n:ID: 11111111-1111-4111-8111-000000000003\n:END:\n\n"
            "* TODO Stale scheduled check\n"
            "SCHEDULED: <2026-12-12 Sat>\n\n"
            "* WAITING Alex: MSA signature\n"
            ":PROPERTIES:\n:ID: 11111111-1111-4111-8111-000000000004\n:END:\n"
            ":LOGBOOK:\n- State \"WAITING\" from \"TODO\" [2026-12-05 Sat 09:00]\n:END:\n"
            "Sent draft on Dec 5.\n",
            encoding="utf-8",
        )
        (self.notes / "someday.org").write_text(
            "* SOMEDAY Build desk display\n"
            ":PROPERTIES:\n:ID: 11111111-1111-4111-8111-000000000005\n:END:\n",
            encoding="utf-8",
        )
        (self.notes / "projects" / "homelab.org").write_text(
            "#+filetags: :homelab:\n"
            "* Home Lab :project:\n"
            "** TODO Replace NAS UPS battery\n"
            ":PROPERTIES:\n:ID: 11111111-1111-4111-8111-000000000006\n:END:\n"
            "** TODO Verify Borg restore\n",
            encoding="utf-8",
        )
        (self.notes / "projects" / "paused.org").write_text(
            "#+filetags: :hold:\n"
            "* Paused thing :project:\n"
            "** TODO Parked task\n",
            encoding="utf-8",
        )
        (self.notes / "projects" / "active.org").write_text(
            "* Active Project :project:\n"
            "** NEXT Ship release\n"
            ":PROPERTIES:\n:ID: 11111111-1111-4111-8111-000000000007\n:END:\n",
            encoding="utf-8",
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_queue_buckets_waiting_days_and_stuck_projects(self):
        q = gtd_read.queue_payload(self.notes, mode="all", today=TODAY, cards_dir=self.cards)
        by_title = {i["title"]: i for i in q["items"]}

        self.assertEqual(by_title["Overdue renewal"]["bucket"], "deadline")
        self.assertEqual(by_title["Stale scheduled check"]["bucket"], "stale")
        self.assertEqual(by_title["Alex: MSA signature"]["bucket"], "waiting")
        self.assertEqual(by_title["Alex: MSA signature"]["waiting_days"], 13)
        self.assertEqual(by_title["Choose retention window"]["bucket"], "decide")
        self.assertEqual(by_title["Clarify API gateway spec"]["bucket"], "inbox")
        self.assertEqual(by_title["Clarify API gateway spec"]["prs"], ["acme/repo#42"])
        self.assertEqual(by_title["Ship release"]["bucket"], "next")
        self.assertEqual(by_title["Build desk display"]["bucket"], "someday")
        self.assertNotIn("Already finished", by_title)

        # Stuck projects: homelab has TODOs and no NEXT; paused has :hold:; active has NEXT
        self.assertEqual([p["name"] for p in q["stuck_projects"]], ["homelab"])
        self.assertEqual(len(q["stuck_projects"][0]["items"]), 2)
        self.assertEqual(q["missing_id"], 3)  # Stale scheduled, Verify Borg restore, Parked task

    def test_optional_v2_ai_card_attached_when_present(self):
        card = {
            "generated_at": "2026-12-18T00:00:00Z",
            "summary": "PR #42 merged.",
            "options": [{"key": "A", "label": "Mark done", "recommended": True}],
        }
        (self.cards / "11111111-1111-4111-8111-000000000001.json").write_text(
            json.dumps(card), encoding="utf-8",
        )
        q = gtd_read.queue_payload(self.notes, mode="inbox", today=TODAY, cards_dir=self.cards)
        by_id = {i["id"]: i for i in q["items"]}
        self.assertEqual(by_id["11111111-1111-4111-8111-000000000001"]["ai_card"], card)
        self.assertNotIn("ai_card", by_id["11111111-1111-4111-8111-000000000002"])

    def test_stats_payload(self):
        st = gtd_read.stats_payload(self.notes, today=TODAY)
        self.assertEqual(st["stuck_count"], 1)
        self.assertGreaterEqual(st["triage_queue"], 6)
        self.assertEqual(st["done_count"], 1)

    def test_done_items_unarchived_only_and_sorted_newest_first(self):
        (self.notes / "agenda.org").write_text(
            (self.notes / "agenda.org").read_text(encoding="utf-8")
            + "\n* DONE Older finished task\n"
            "CLOSED: [2026-12-16 Wed 10:00]\n"
            ":PROPERTIES:\n:ID: 11111111-1111-4111-8111-000000000010\n:END:\n"
            "\n* DONE Newer finished task\n"
            "CLOSED: [2026-12-18 Fri 09:30]\n"
            ":PROPERTIES:\n:ID: 11111111-1111-4111-8111-000000000011\n:END:\n"
            "\n* DONE Archived tag task :ARCHIVE:\n"
            "CLOSED: [2026-12-18 Fri 09:45]\n"
            "\n* Archive\n"
            "** DONE Under archive heading\n"
            "CLOSED: [2026-12-18 Fri 09:50]\n",
            encoding="utf-8",
        )
        q = gtd_read.queue_payload(self.notes, mode="all", today=TODAY, cards_dir=self.cards)
        done_titles = [i["title"] for i in q["done_items"]]
        self.assertEqual(
            done_titles,
            ["Newer finished task", "Older finished task", "Already finished"],
        )
        self.assertEqual(q["done_count"], 3)
        self.assertEqual(q["done_items"][0]["closed"], "2026-12-18")
        self.assertEqual(q["done_items"][0]["closed_at"], "2026-12-18 09:30")
        self.assertEqual(q["done_items"][0]["bucket"], "done")
        # Open items remain untouched
        open_titles = {i["title"] for i in q["items"]}
        self.assertNotIn("Newer finished task", open_titles)
        self.assertNotIn("Archived tag task", open_titles)


class GtdProfileTests(unittest.TestCase):
    def test_gtd_profile_visible_tools_and_no_refile_in_schema(self):
        with Profile("gtd"):
            tools = orgmcp.handle(rpc("tools/list"))["result"]["tools"]
        names = {t["name"] for t in tools}
        self.assertEqual(names, orgmcp.GTD_TOOLS)
        upd = next(t for t in tools if t["name"] == "org_update_todo")
        self.assertNotIn("refile", upd["inputSchema"]["properties"])

    def test_gtd_profile_refuses_refile_before_emacs(self):
        with Profile("gtd"), StubEmacs() as emacs:
            r = orgmcp.handle(rpc("tools/call", {
                "name": "org_update_todo",
                "arguments": {"id": "abc", "refile": "projects/dugnad.org"},
            }))
        self.assertTrue(r["result"]["isError"])
        self.assertIn("refile", r["result"]["content"][0]["text"].lower())
        self.assertEqual(emacs.calls, [])

    def test_gtd_profile_requires_note_for_waiting_and_cancelled(self):
        for st in ("WAITING", "CANCELLED"):
            with Profile("gtd"), StubEmacs() as emacs:
                r = orgmcp.handle(rpc("tools/call", {
                    "name": "org_update_todo",
                    "arguments": {"id": "abc", "state": st},
                }))
            self.assertTrue(r["result"]["isError"], st)
            self.assertEqual(emacs.calls, [])

        with Profile("gtd"), StubEmacs() as emacs:
            r = orgmcp.handle(rpc("tools/call", {
                "name": "org_update_todo",
                "arguments": {"id": "abc", "state": "WAITING", "note": "Alex: MSA"},
            }))
        self.assertFalse(r["result"]["isError"])
        self.assertEqual(emacs.calls[0][0], "org_update_todo")

    def test_gtd_profile_confines_capture_targets(self):
        with Profile("gtd"), StubEmacs() as emacs:
            ok1 = orgmcp.handle(rpc("tools/call", {
                "name": "org_capture_todo", "arguments": {"text": "Buy milk"},
            }))
            ok2 = orgmcp.handle(rpc("tools/call", {
                "name": "org_capture_todo",
                "arguments": {"text": "Replace UPS", "target": "projects/homelab.org"},
            }))
            bad = orgmcp.handle(rpc("tools/call", {
                "name": "org_capture_todo",
                "arguments": {"text": "Escape", "target": "../etc/passwd"},
            }))
        self.assertFalse(ok1["result"]["isError"])
        self.assertFalse(ok2["result"]["isError"])
        self.assertTrue(bad["result"]["isError"])
        self.assertEqual(len(emacs.calls), 2)

    def test_gtd_profile_blocks_unlisted_tools(self):
        with Profile("gtd"), StubEmacs() as emacs:
            r = orgmcp.handle(rpc("tools/call", {
                "name": "org_create_node", "arguments": {"title": "Nope"},
            }))
        self.assertEqual(r["error"]["code"], -32602)
        self.assertEqual(emacs.calls, [])


class WriteLockTests(unittest.TestCase):
    def test_flock_serializes_concurrent_processes(self):
        with tempfile.TemporaryDirectory() as td:
            lock_file = os.path.join(td, "write.lock")
            log_file = os.path.join(td, "events.log")
            worker = (
                "import importlib.util, os, sys, time\n"
                f"os.environ['ORG_MCP_WRITE_LOCK'] = {lock_file!r}\n"
                f"spec = importlib.util.spec_from_file_location('orgmcp', {str(ROOT / 'org-mcp.py')!r})\n"
                "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
                "who = sys.argv[1]\n"
                "with m.write_lock():\n"
                f"    with open({log_file!r}, 'a') as f: f.write(who + ':enter\\n')\n"
                "    time.sleep(0.25)\n"
                f"    with open({log_file!r}, 'a') as f: f.write(who + ':exit\\n')\n"
            )
            p1 = subprocess.Popen([sys.executable, "-c", worker, "A"])
            time.sleep(0.05)
            p2 = subprocess.Popen([sys.executable, "-c", worker, "B"])
            self.assertEqual(p1.wait(timeout=5), 0)
            self.assertEqual(p2.wait(timeout=5), 0)
            lines = Path(log_file).read_text(encoding="utf-8").splitlines()
            # Strictly non-overlapping: either A enters+exits then B, or B enters+exits then A
            self.assertIn(lines, (["A:enter", "A:exit", "B:enter", "B:exit"],
                                  ["B:enter", "B:exit", "A:enter", "A:exit"]))

    def test_http_token_file_loaded(self):
        with tempfile.TemporaryDirectory() as td:
            tok_file = os.path.join(td, "tok")
            Path(tok_file).write_text("secret-token-value\n", encoding="utf-8")
            env = {k: v for k, v in os.environ.items() if k != "ORG_MCP_HTTP_TOKEN"}
            env["ORG_MCP_HTTP_TOKEN_FILE"] = tok_file
            out = subprocess.check_output(
                [sys.executable, "-c",
                 f"import importlib.util; s=importlib.util.spec_from_file_location('m', {str(ROOT / 'org-mcp.py')!r}); "
                 "m=importlib.util.module_from_spec(s); s.loader.exec_module(m); print(m.HTTP_TOKEN)"],
                env=env, text=True,
            ).strip()
            self.assertEqual(out, "secret-token-value")


if __name__ == "__main__":
    unittest.main()
