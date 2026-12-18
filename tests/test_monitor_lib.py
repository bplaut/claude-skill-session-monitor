"""Tests for monitor_lib: hook records, open items, board rows, the wake, start and stop commands, and the measurement.

Run with the same interpreter the hook uses:
    /usr/bin/python3 -m unittest discover -s tests
"""

import contextlib
import datetime
import io
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import monitor_lib  # noqa: E402


def box(ask=None, **extra):
    tool_input = {"recap": "Did the thing."}
    if ask is not None:
        tool_input["ask"] = ask
        tool_input["actions"] = [{"label": "Yes"}, {"label": "No", "action": "x"}]
    tool_input.update(extra)
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": "mcp__ccd_turn__wrap_up",
        "tool_use_id": "toolu_1",
        "tool_input": tool_input,
    }


def request(tool="Write", text="plan.md", agent=None):
    return {"kind": "request", "tool_name": tool, "text": text, "agent_id": agent}


def waiting(tool="Write", text="plan.md", agent=None):
    return {"kind": "waiting", "tool_name": tool, "text": text, "agent_id": agent}


def resolved(tool="Write", agent=None):
    return {"kind": "resolved", "tool_name": tool, "agent_id": agent}


class RecordFor(unittest.TestCase):
    def test_box_with_a_question(self):
        record = monitor_lib.record_for(box("Run it again?"), [])
        self.assertEqual(record["kind"], "box")
        self.assertEqual(record["ask"], "Run it again?")
        self.assertEqual(record["actions"], ["Yes", "No"])
        self.assertEqual(record["recap"], "Did the thing.")
        self.assertFalse(record["blocked"])

    def test_box_without_a_question_has_ask_none(self):
        record = monitor_lib.record_for(box(), [])
        self.assertEqual(record["kind"], "box")
        self.assertIsNone(record["ask"])
        self.assertEqual(record["actions"], [])

    def test_other_pretooluse_tools_write_nothing(self):
        event = {"hook_event_name": "PreToolUse", "tool_name": "mcp__ccd_turn__update_plan", "tool_input": {}}
        self.assertIsNone(monitor_lib.record_for(event, []))

    def test_permission_request_keeps_only_the_first_word_of_a_command(self):
        event = {
            "hook_event_name": "PermissionRequest",
            "tool_name": "Bash",
            "tool_input": {"command": "HF_TOKEN=abc123 uv run publish data/x"},
        }
        record = monitor_lib.record_for(event, [])
        self.assertEqual(record["kind"], "request")
        self.assertEqual(record["tool_name"], "Bash")
        self.assertEqual(record["text"], "uv")
        self.assertIsNone(record["agent_id"])
        self.assertNotIn("abc123", json.dumps(record))

    def test_permission_request_for_a_file_tool_names_the_file(self):
        event = {
            "hook_event_name": "PermissionRequest",
            "tool_name": "Write",
            "tool_input": {"file_path": "/Users/x/notes/plan.md", "content": "secret body"},
        }
        record = monitor_lib.record_for(event, [])
        self.assertEqual(record["text"], "plan.md")
        self.assertNotIn("secret body", json.dumps(record))

    def test_question_dialog_request_carries_its_first_question(self):
        event = {
            "hook_event_name": "PermissionRequest",
            "tool_name": "AskUserQuestion",
            "tool_input": {"questions": [{"question": "Which cue?", "options": []}, {"question": "Second?"}]},
        }
        self.assertEqual(monitor_lib.record_for(event, [])["text"], "Which cue?")

    def test_odd_tool_input_shapes_do_not_raise(self):
        for tool_input in (None, "text", [], {"questions": []}, {"questions": ["x"]}, {"command": None}):
            event = {"hook_event_name": "PermissionRequest", "tool_name": "AskUserQuestion", "tool_input": tool_input}
            self.assertEqual(monitor_lib.record_for(event, [])["text"], "", tool_input)

    def test_waiting_takes_its_text_from_the_latest_request(self):
        event = {"hook_event_name": "Notification", "notification_type": "permission_prompt"}
        recent = [request("Bash", "ls"), request("Write", "plan.md", agent="a1")]
        record = monitor_lib.record_for(event, recent)
        self.assertEqual((record["kind"], record["tool_name"], record["text"], record["agent_id"]), ("waiting", "Write", "plan.md", "a1"))

    def test_other_notifications_write_nothing(self):
        idle = {"hook_event_name": "Notification", "notification_type": "idle_prompt"}
        self.assertIsNone(monitor_lib.record_for(idle, [request()]))

    def test_a_tool_call_resolves_only_the_prompt_it_answers(self):
        open_prompt = [request("Write", agent="a1"), waiting("Write", agent="a1")]
        same = {"hook_event_name": "PostToolUse", "tool_name": "Write", "agent_id": "a1"}
        record = monitor_lib.record_for(same, open_prompt)
        self.assertEqual((record["kind"], record["tool_name"], record["agent_id"]), ("resolved", "Write", "a1"))
        other_agent = {"hook_event_name": "PostToolUse", "tool_name": "Write", "agent_id": "b2"}
        main_thread = {"hook_event_name": "PostToolUse", "tool_name": "Write"}
        other_tool = {"hook_event_name": "PostToolUse", "tool_name": "Read", "agent_id": "a1"}
        for event in (other_agent, main_thread, other_tool):
            self.assertIsNone(monitor_lib.record_for(event, open_prompt), event)

    def test_a_tool_call_with_no_open_prompt_writes_nothing(self):
        event = {"hook_event_name": "PostToolUse", "tool_name": "Write"}
        self.assertIsNone(monitor_lib.record_for(event, []))
        self.assertIsNone(monitor_lib.record_for(event, [request()]))
        self.assertIsNone(monitor_lib.record_for(event, [request(), waiting(), resolved()]))

    def test_stop_and_reply(self):
        self.assertEqual(monitor_lib.record_for({"hook_event_name": "Stop"}, [])["kind"], "stop")
        reply = {"hook_event_name": "UserPromptSubmit", "prompt": "yes, go ahead"}
        self.assertEqual(monitor_lib.record_for(reply, []), {"kind": "reply", "head": "yes, go ahead"})

    def test_a_reply_keeps_only_the_start_of_its_prompt_on_one_line(self):
        reply = {"hook_event_name": "UserPromptSubmit", "prompt": "first line\nsecond line " + "x" * 300}
        head = monitor_lib.record_for(reply, [])["head"]
        self.assertEqual(head, "first line second line " + "x" * 177)

    def test_an_automated_or_empty_prompt_starts_a_turn_but_is_not_a_reply(self):
        for prompt in (
            "<task-notification>\n<task-id>b0</task-id>",
            "[SYSTEM NOTIFICATION - NOT USER INPUT]\nThis is an automated",
            "  <task-notification>",
            '<agent-message from="a48f0075dce49089d"> [Subagent hand-back] The text below',
            '<cross-session-message from="local_3171f249">\nThe run finished',
            "<side-sessions-event>None of the sessions you started is working now",
            "<system-reminder>\nLinked sessions now: x (idle).\n</system-reminder>\n\n",
            "<system-reminder>\nLinked sessions now.\n</system-reminder>\n<task-notification>\n<task-id>b0</task-id>",
            "",
            None,
        ):
            event = {"hook_event_name": "UserPromptSubmit", "prompt": prompt}
            self.assertEqual(monitor_lib.record_for(event, []), {"kind": "auto"}, prompt)

    def test_a_reply_after_an_app_reminder_is_a_reply_without_the_reminder(self):
        # The app puts notes such as "Linked sessions now" in front of what the user typed.
        prompt = "<system-reminder>\nLinked sessions now: x (idle).\n</system-reminder>\n\n" * 2 + "1. Yes\n2. No"
        event = {"hook_event_name": "UserPromptSubmit", "prompt": prompt}
        self.assertEqual(monitor_lib.record_for(event, []), {"kind": "reply", "head": "1. Yes 2. No"})

    def test_a_stop_keeps_the_closing_message_on_one_line(self):
        event = {"hook_event_name": "Stop", "last_assistant_message": "Done.\n\nRun   this:\n`make`"}
        self.assertEqual(monitor_lib.record_for(event, []), {"kind": "stop", "text": "Done. Run this: `make`"})

    def test_a_long_closing_message_keeps_its_start_and_its_end(self):
        message = "a" * 500 + "b" * 2000 + "c" * 1000
        text = monitor_lib.record_for({"hook_event_name": "Stop", "last_assistant_message": message}, [])["text"]
        self.assertEqual(text, "a" * 500 + " … " + "c" * 1000)
        exact = "x" * monitor_lib.CLOSING_LIMIT
        self.assertEqual(monitor_lib.record_for({"hook_event_name": "Stop", "last_assistant_message": exact}, [])["text"], exact)

    def test_a_stop_with_no_closing_message_has_no_text(self):
        for message in (None, "", "  \n ", 42):
            event = {"hook_event_name": "Stop", "last_assistant_message": message}
            self.assertEqual(monitor_lib.record_for(event, []), {"kind": "stop"}, message)

    def test_a_subagent_writes_only_prompt_records(self):
        self.assertIsNone(monitor_lib.record_for(dict(box("Q?"), agent_id="a1"), []))
        self.assertIsNone(monitor_lib.record_for({"hook_event_name": "Stop", "agent_id": "a1"}, []))
        self.assertIsNone(monitor_lib.record_for({"hook_event_name": "UserPromptSubmit", "prompt": "x", "agent_id": "a1"}, []))
        event = {"hook_event_name": "PermissionRequest", "tool_name": "Bash", "tool_input": {"command": "ls"}, "agent_id": "a1"}
        self.assertEqual(monitor_lib.record_for(event, [])["agent_id"], "a1")

    def test_unknown_events_write_nothing(self):
        self.assertIsNone(monitor_lib.record_for({"hook_event_name": "SessionStart"}, []))
        self.assertIsNone(monitor_lib.record_for({}, []))


    def test_a_prompt_keeps_the_transcript_path_and_the_title(self):
        event = {"hook_event_name": "UserPromptSubmit", "prompt": "go", "transcript_path": "/p/abc.jsonl", "session_title": "Fix it"}
        self.assertEqual(
            monitor_lib.record_for(event, []),
            {"kind": "reply", "head": "go", "transcript_path": "/p/abc.jsonl", "title": "Fix it"},
        )
        automated = dict(event, prompt="<task-notification>done</task-notification>")
        self.assertEqual(monitor_lib.record_for(automated, []), {"kind": "auto", "transcript_path": "/p/abc.jsonl", "title": "Fix it"})

    def test_a_prompt_without_a_title_records_none(self):
        event = {"hook_event_name": "UserPromptSubmit", "prompt": "go", "transcript_path": "/p/abc.jsonl", "session_title": ""}
        self.assertEqual(monitor_lib.record_for(event, []), {"kind": "reply", "head": "go", "transcript_path": "/p/abc.jsonl"})


class EncodeRecord(unittest.TestCase):
    def test_a_long_recap_is_cut(self):
        line = monitor_lib.encode_record({"kind": "box", "ask": "Go?", "actions": ["Yes"], "recap": "x" * 20000})
        self.assertLessEqual(len(line), monitor_lib.RECORD_LIMIT)
        self.assertEqual(json.loads(line)["ask"], "Go?")

    def test_text_that_escapes_to_many_bytes_still_fits(self):
        record = {"kind": "box", "ask": "\U0001f600" * 300, "actions": ["\U0001f600" * 60] * 2, "recap": "\U0001f600" * 500}
        line = monitor_lib.encode_record(record)
        self.assertLessEqual(len(line), monitor_lib.RECORD_LIMIT)
        self.assertEqual(json.loads(line)["kind"], "box")

    def test_a_prompt_record_too_long_with_its_title_drops_the_title(self):
        event = {"hook_event_name": "UserPromptSubmit", "prompt": "\U0001f600" * 300, "transcript_path": "/p/abc.jsonl", "session_title": "\U0001f600" * 300}
        line = monitor_lib.encode_record(monitor_lib.record_for(event, []))
        self.assertLessEqual(len(line), monitor_lib.RECORD_LIMIT)
        record = json.loads(line)
        self.assertEqual((record["head"], record["transcript_path"]), ("\U0001f600" * 200, "/p/abc.jsonl"))
        self.assertNotIn("title", record)

    def test_a_long_closing_text_is_cut_from_its_start(self):
        text = "\U0001f600" * 1000 + "the end"
        line = monitor_lib.encode_record({"kind": "stop", "text": text})
        self.assertLessEqual(len(line), monitor_lib.RECORD_LIMIT)
        self.assertTrue(json.loads(line)["text"].endswith("the end"))


class OpenItems(unittest.TestCase):
    def items(self, *records):
        return monitor_lib.open_items([dict(r, ts="t%d" % i) for i, r in enumerate(records)])

    def test_a_question_is_open_until_a_reply(self):
        asked = {"kind": "box", "ask": "Go?", "actions": ["Yes"], "recap": "r", "blocked": False}
        self.assertEqual(self.items(asked, {"kind": "stop"})["question"]["ask"], "Go?")
        self.assertIsNone(self.items(asked, {"kind": "stop"}, {"kind": "reply"})["question"])

    def test_a_later_box_without_a_question_replaces_the_old_one(self):
        asked = {"kind": "box", "ask": "Go?", "actions": [], "recap": "r", "blocked": False}
        quiet = {"kind": "box", "ask": None, "actions": [], "recap": "r2", "blocked": False}
        self.assertIsNone(self.items(asked, {"kind": "stop"}, quiet, {"kind": "stop"})["question"])

    def test_a_blocked_box_counts_as_a_question(self):
        blocked = {"kind": "box", "ask": None, "actions": [], "recap": "Stuck until you decide.", "blocked": True}
        self.assertEqual(self.items(blocked)["question"]["recap"], "Stuck until you decide.")

    def test_a_prompt_stays_open_through_other_traffic(self):
        prompt = self.items(request(agent="a1"), waiting(agent="a1"), request("Bash", "ls", agent="b2"), box())["prompt"]
        self.assertEqual((prompt["tool_name"], prompt["text"], prompt["ts"]), ("Write", "plan.md", "t1"))

    def test_a_prompt_closes_on_its_own_resolution_a_turn_end_or_a_reply(self):
        opened = (request(agent="a1"), waiting(agent="a1"))
        self.assertIsNone(self.items(*opened, resolved(agent="a1"))["prompt"])
        self.assertIsNone(self.items(*opened, {"kind": "stop"})["prompt"])
        self.assertIsNone(self.items(*opened, {"kind": "reply"})["prompt"])
        self.assertIsNotNone(self.items(*opened, resolved(agent="b2"))["prompt"])
        self.assertIsNotNone(self.items(*opened, resolved("Read", agent="a1"))["prompt"])

    def test_a_request_alone_is_not_a_prompt(self):
        self.assertIsNone(self.items(request())["prompt"])

    def test_an_automated_turn_leaves_the_question_open(self):
        asked = {"kind": "box", "ask": "Go?", "actions": [], "recap": "r", "blocked": False}
        items = self.items({"kind": "reply"}, asked, {"kind": "stop"}, {"kind": "auto"}, {"kind": "stop"})
        self.assertEqual(items["question"]["ask"], "Go?")

    def test_the_turn_is_in_flight_from_a_prompt_until_the_stop(self):
        asked = {"kind": "box", "ask": "Go?", "actions": [], "recap": "r", "blocked": False}
        self.assertEqual(self.items({"kind": "reply", "head": "go"})["turn"], {"state": "in_flight", "since": "t0", "head": "go"})
        self.assertEqual(self.items({"kind": "reply"}, request(), waiting())["turn"], {"state": "in_flight", "since": "t0", "head": None})
        self.assertEqual(self.items({"kind": "reply"}, asked, {"kind": "stop"})["turn"], {"state": "ended", "since": "t2"})
        self.assertEqual(self.items({"kind": "reply", "head": "go"}, asked, {"kind": "stop"}, {"kind": "auto"})["turn"], {"state": "in_flight", "since": "t3", "head": None})

    def test_the_turn_is_unknown_without_a_prompt_or_stop(self):
        self.assertIsNone(self.items(request())["turn"])

    def test_the_latest_recap_is_kept_for_the_row_detail(self):
        quiet = {"kind": "box", "ask": None, "actions": [], "recap": "Tests pass; nothing pushed.", "blocked": False}
        items = self.items({"kind": "reply", "head": "fix the bug"}, quiet, {"kind": "stop"}, {"kind": "reply", "head": "now push it"})
        self.assertIsNone(items["question"])
        self.assertEqual(items["recap"], {"text": "Tests pass; nothing pushed.", "ts": "t1"})

    def test_no_records(self):
        self.assertEqual(
            monitor_lib.open_items([]),
            {"question": None, "prompt": None, "turn": None, "recap": None},
        )


NOW = datetime.datetime(2026, 11, 22, 12, 0, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=-5)))


def at(minutes_ago):
    """An ISO time `minutes_ago` before NOW, as the hook writes it."""
    return (NOW - datetime.timedelta(minutes=minutes_ago)).isoformat(timespec="seconds")


def rec(kind, minutes_ago, **fields):
    return dict({"ts": at(minutes_ago), "kind": kind}, **fields)


def box_rec(minutes_ago, recap, ask=None, actions=(), blocked=False):
    return rec("box", minutes_ago, ask=ask, actions=list(actions), blocked=blocked, recap=recap)


class DecideRow(unittest.TestCase):
    """Each rule of the row table, in the order they are tried."""

    def row(self, records, running=False, set_aside=None, activity="t1"):
        return monitor_lib.decide_row(records, running, set_aside, activity, NOW)

    def test_the_row_rules(self):
        markdown_closing = "**Done.** Pushed one commit; see [PR 12](https://github.com/x/12) and `main`."
        older_turn = [rec("reply", 30, head="go"), box_rec(29, "R1"), rec("stop", 28, text="C1")]
        cases = [
            ("open question", [rec("reply", 10, head="go"), box_rec(9, "R1", ask="Go?", actions=["Yes", "No"]), rec("stop", 8, text="C")],
             False, {"state": "you", "what": '"Go?"', "then": "Yes · No", "detail": "R1", "since": at(9), "blocked": False}),
            ("blocked box with no ask", [box_rec(9, "R1", blocked=True), rec("stop", 8)],
             False, {"state": "you", "what": "Waiting on you.", "blocked": True}),
            ("open prompt", older_turn + [rec("reply", 5, head="ls please"), rec("waiting", 4, tool_name="Bash", text="ls")],
             False, {"state": "you", "what": "approve Bash: ls", "detail": "R1", "since": at(4), "blocked": True}),
            ("open question dialog", [rec("reply", 5, head="hi"), rec("waiting", 4, tool_name="AskUserQuestion", text="Which one?")],
             False, {"state": "you", "what": "Which one?"}),
            ("mid-turn after the user's message", older_turn + [rec("reply", 1, head="do it")],
             False, {"state": "working", "what": "Mid-turn.", "detail": 'You said: "do it"', "since": "t1"}),
            ("mid-turn after an automated prompt", older_turn + [rec("auto", 1)],
             False, {"state": "working", "detail": "R1"}),
            ("turn left open past the cutoff, not running", older_turn + [rec("reply", 10, head="do it")],
             False, {"state": "idle", "what": "R1", "detail": 'You said: "do it"'}),
            ("turn left open past the cutoff, running", older_turn + [rec("reply", 10, head="do it")],
             True, {"state": "working"}),
            ("idle with a box in the latest turn", older_turn,
             False, {"state": "idle", "what": "R1", "detail": "", "since": "t1"}),
            ("an older box, then a turn an automated prompt starts with no box", older_turn + [rec("auto", 5), rec("stop", 4, text=markdown_closing)],
             False, {"state": "idle", "what": "Done. Pushed one commit; see PR 12 and main."}),
            ("nothing recorded", [],
             False, {"state": "idle", "what": "No recap or closing message recorded yet."}),
        ]
        for name, records, running, expected in cases:
            with self.subTest(name):
                row = self.row(records, running=running)
                self.assertEqual({key: row[key] for key in expected}, expected)

    def test_a_long_closing_ends_at_a_sentence_or_a_word(self):
        sentence = "A" * 120 + " end one."
        self.assertEqual(monitor_lib.short_closing(sentence + " " + "b " * 100), sentence)
        words = "word " * 60
        self.assertEqual(monitor_lib.short_closing(words), ("word " * 40).strip() + "…")

    def test_a_set_aside_holds_until_the_session_moves_or_asks_again(self):
        records = [box_rec(30, "R1", ask="Go?"), rec("stop", 29)]
        aside = {"at": at(20), "lastActivityAt": "t1"}
        row = self.row(records, set_aside=aside)
        local = datetime.datetime.fromisoformat(at(20)).astimezone().strftime("%H:%M")
        self.assertEqual((row["state"], row["what"], row["detail"]), ("idle", "Dismissed by you at %s." % local, "R1"))
        self.assertTrue(monitor_lib.set_aside_holds(aside, "t1", monitor_lib.open_items(records)))
        self.assertFalse(monitor_lib.set_aside_holds(aside, "t2", monitor_lib.open_items(records)))
        later_question = [box_rec(10, "R2", ask="Again?"), rec("stop", 9)]
        self.assertFalse(monitor_lib.set_aside_holds(aside, "t1", monitor_lib.open_items(later_question)))


class StateCase(unittest.TestCase):
    """A test with a state folder of its own, owned by ME."""

    ME = "local_me"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = self.tmp.name
        self.store()

    def store(self, **fields):
        self.write_json("monitor.json", dict({"owner": self.ME, "stopped": None, "watcherTaskId": "task1"}, **fields))

    def tearDown(self):
        self.tmp.cleanup()

    def path(self, *parts):
        return os.path.join(self.state, *parts)

    def write_json(self, name, value):
        os.makedirs(os.path.dirname(self.path(name)), exist_ok=True)
        with open(self.path(name), "w") as f:
            json.dump(value, f)

    def read_json(self, name):
        with open(self.path(name)) as f:
            return json.load(f)

    def hook(self, session, *records):
        os.makedirs(self.path("hooks"), exist_ok=True)
        with open(self.path("hooks", session + ".jsonl"), "a") as f:
            for record in records:
                f.write(json.dumps(record) + "\n")

    def snapshot(self):
        files = {}
        for root, _, names in os.walk(self.state):
            for name in names:
                with open(os.path.join(root, name), "rb") as f:
                    files[os.path.relpath(os.path.join(root, name), self.state)] = f.read()
        return files


class Wake(StateCase):
    def dismiss(self, session, when, activity):
        self.write_json(os.path.join("inbox", "dismissals", session + ".json"), {"at": when, "lastActivityAt": activity})

    def wake(self, text, show=False, me=StateCase.ME):
        return monitor_lib.wake(self.state, text, show=show, me=me, now=NOW)

    STDIN = "local_a=t1=0=Fix Gemini's retry = stall\nlocal_b=t2=0=Other\n"

    def test_a_wake_end_to_end(self):
        self.hook("local_a", box_rec(5, "Ran it.", ask="Push?", actions=["Yes"]), rec("stop", 4, text="Done."))
        self.hook("local_b", box_rec(5, "B's recap."), rec("stop", 4))
        self.dismiss("local_b", "2026-11-22T16:59:00+00:00", "t2")
        output = self.wake(self.STDIN)

        board_path = self.path("out", "board.json")
        self.assertIn("file_path: " + board_path, output)
        self.assertIn("title: 0 blocked · 1 on you · ", output)
        self.assertIn("chat:", output)
        board = self.read_json(os.path.join("out", "board.json"))
        rows = {row["sessionId"]: row for row in board["rows"]}
        self.assertEqual(rows["local_a"]["title"], "Fix Gemini's retry = stall")
        self.assertEqual((rows["local_a"]["state"], rows["local_a"]["what"]), ("you", '"Push?"'))
        self.assertEqual(rows["local_b"]["state"], "idle")
        self.assertEqual(board["seen"], [{"id": "local_b", "at": "2026-11-22T16:59:00+00:00"}])
        self.assertFalse(os.path.exists(self.path("inbox", "dismissals", "local_b.json")))
        stored = self.read_json("monitor.json")
        self.assertEqual(stored["setAside"], {"local_b": {"at": "2026-11-22T16:59:00+00:00", "lastActivityAt": "t2"}})
        self.assertEqual(sorted(stored["rows"]), ["local_a", "local_b"])
        self.assertEqual(self.read_json("watching.json"), ["local_a", "local_b"])
        self.assertEqual(self.read_json("offsets.json")["hooks"]["local_a"], os.path.getsize(self.path("hooks", "local_a.jsonl")))

        # Nothing changed: no chat table, unless asked for.
        self.assertNotIn("chat:", self.wake(self.STDIN))
        self.assertIn("chat:", self.wake(self.STDIN, show=True))

        # A dismissal still in the inbox that is older than the stored set-aside leaves it alone.
        self.dismiss("local_b", "2026-11-22T16:00:00+00:00", "t2")
        self.wake(self.STDIN)
        self.assertEqual(self.read_json("monitor.json")["setAside"]["local_b"]["at"], "2026-11-22T16:59:00+00:00")

        # A session that leaves is a change.
        self.assertIn("chat:", self.wake("local_a=t1=0=Fix Gemini's retry = stall\n"))

    def test_blocked_rows_are_counted_and_listed_first(self):
        self.hook("local_a", box_rec(5, "Ran it.", ask="Push?"), rec("stop", 4))
        self.hook("local_b", box_rec(9, "Stuck.", ask="Which cue?", blocked=True), rec("stop", 8))
        output = self.wake(self.STDIN, show=True)
        self.assertIn("title: 1 blocked · 2 on you · ", output)
        chat = output.split("chat:\n")[1]
        self.assertTrue(chat.startswith("**1 blocked · 2 on you**"), chat)
        # The blocked session comes first, though the other one asked later.
        self.assertLess(chat.index("Which cue?"), chat.index("Push?"))

    def test_a_question_that_becomes_blocked_reprints_the_chat_table(self):
        self.hook("local_a", box_rec(5, "Ran it.", ask="Push?"), rec("stop", 4))
        self.wake(self.STDIN)
        self.assertNotIn("chat:", self.wake(self.STDIN))
        self.hook("local_a", box_rec(3, "Ran it.", ask="Push?", blocked=True), rec("stop", 2))
        self.assertIn("**1 blocked · 1 on you**", self.wake(self.STDIN))

    def test_rows_stored_before_blocked_existed_still_make_a_board(self):
        self.hook("local_a", box_rec(5, "Ran it.", ask="Push?"), rec("stop", 4))
        self.wake(self.STDIN)
        path = os.path.join(self.state, "monitor.json")
        with open(path) as f:
            stored = json.load(f)
        for row in stored["rows"].values():
            del row["blocked"]
        with open(path, "w") as f:
            json.dump(stored, f)
        self.assertIn("title: 0 blocked · 1 on you · ", self.wake("", show=True))

    def test_empty_stdin_keeps_the_rows_and_writes_only_the_board(self):
        self.wake(self.STDIN)
        self.dismiss("local_b", "2026-11-22T16:59:00+00:00", "t2")
        before = self.snapshot()
        self.wake("")
        after = self.snapshot()
        board_name = os.path.join("out", "board.json")
        self.assertEqual({k: v for k, v in before.items() if k != board_name}, {k: v for k, v in after.items() if k != board_name})
        board = self.read_json(board_name)
        self.assertEqual((board["note"], board["seen"], len(board["rows"])), ("could not list the Active group", [], 2))
        self.assertIn("chat:", self.wake("", show=True))
        output = self.wake("done other\n")
        self.assertIn("done: ", output)
        self.assertNotIn("done: set aside", output)

    def test_a_malformed_line_after_a_valid_one_exits_2_and_changes_nothing(self):
        self.dismiss("local_b", "2026-11-22T16:59:00+00:00", "t2")
        before = self.snapshot()
        stdin, stderr = sys.stdin, sys.stderr
        sys.stdin, sys.stderr = io.StringIO("local_a=t1=0=A\nlocal_b=t2\n"), io.StringIO()
        try:
            self.assertEqual(monitor_lib.main(["monitor_lib.py", "wake", self.state]), 2)
        finally:
            sys.stdin, sys.stderr = stdin, stderr
        self.assertEqual(self.snapshot(), before)

    def test_a_wake_refuses_for_another_owner_or_a_stopped_monitor(self):
        before = self.snapshot()
        self.assertTrue(self.wake(self.STDIN, me="local_other").startswith("refused:"))
        self.assertEqual(self.snapshot(), before)
        self.store(stopped="12:00")
        before = self.snapshot()
        self.assertTrue(self.wake(self.STDIN).startswith("refused:"))
        self.assertEqual(self.snapshot(), before)

    def test_the_done_line(self):
        output = self.wake(self.STDIN + "done gemini\n")
        self.assertIn("done: set aside Fix Gemini's retry = stall", output)
        self.assertEqual(self.read_json("monitor.json")["setAside"]["local_a"]["lastActivityAt"], "t1")
        for words in ("nothing like it", "t"):
            with self.subTest(words):
                self.store()
                output = self.wake(self.STDIN + "done " + words + "\n")
                self.assertIn("done: ", output)
                self.assertNotIn("done: set aside", output)
                self.assertEqual(self.read_json("monitor.json")["setAside"], {})
        # No words, with or without the trailing space: nothing is set aside, even with one session listed.
        for line in ("done \n", "done\n"):
            with self.subTest(line=line):
                self.store()
                self.assertNotIn("done: set aside", self.wake("local_a=t1=0=Only one\n" + line))
                self.assertEqual(self.read_json("monitor.json")["setAside"], {})

    def test_the_inbox_skips_names_the_page_never_writes_and_names_a_broken_dismissal(self):
        os.makedirs(self.path("inbox", "dismissals"))
        with open(self.path("inbox", "dismissals", ".DS_Store"), "wb") as f:
            f.write(b"\x00\x00\x00\x01Bud1")
        self.assertIn("file_path:", self.wake(self.STDIN))
        broken = self.path("inbox", "dismissals", "local_b.json")
        with open(broken, "w") as f:
            f.write("{not json")
        with self.assertRaises(ValueError) as caught:
            self.wake(self.STDIN)
        self.assertIn(broken, str(caught.exception))


class StartAndStop(unittest.TestCase):
    ME = "local_me"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.monitor = os.path.join(self.tmp.name, "monitor.json")

    def tearDown(self):
        self.tmp.cleanup()

    def store(self, **fields):
        with open(self.monitor, "w") as f:
            json.dump(dict({"owner": self.ME, "stopped": None, "watcherTaskId": "task1"}, **fields), f)

    def stored(self):
        with open(self.monitor) as f:
            return json.load(f)

    def start(self, take=False, me=ME):
        return monitor_lib.start(self.tmp.name, "task2", take=take, me=me, now=NOW)

    def test_start_names_the_previous_watcher_and_says_when_a_wake_is_due(self):
        self.store(lastWake=at(50))
        output = self.start()
        self.assertIn("previous: task1", output)
        self.assertIn("due", output.split())
        self.assertEqual(self.stored()["watcherTaskId"], "task2")
        self.store(lastWake=at(10))
        self.assertNotIn("due", self.start().split())

    def test_a_wake_is_due_at_an_expiry_when_a_watched_hook_file_has_grown(self):
        self.store()
        monitor_lib.wake(self.tmp.name, "local_a=t1=0=A\n", me=self.ME, now=NOW)
        self.assertNotIn("due", monitor_lib.start(self.tmp.name, "task2", me=self.ME, now=NOW).split())
        os.makedirs(os.path.join(self.tmp.name, "hooks"))
        with open(os.path.join(self.tmp.name, "hooks", "local_a.jsonl"), "w") as f:
            f.write(json.dumps(rec("stop", 0)) + "\n")
        self.assertIn("due", monitor_lib.start(self.tmp.name, "task3", me=self.ME, now=NOW).split())

    def test_start_without_take_refuses_another_owner_or_a_stopped_monitor(self):
        for fields, me in (({}, "local_other"), ({"stopped": "11:00"}, self.ME)):
            with self.subTest(fields=fields, me=me):
                self.store(**fields)
                with open(self.monitor, "rb") as f:
                    before = f.read()
                self.assertTrue(self.start(me=me).startswith("refused:"))
                with open(self.monitor, "rb") as f:
                    self.assertEqual(f.read(), before)
        self.store(owner="local_other", stopped="11:00")
        self.assertIn("took over from local_other", self.start(take=True))
        self.assertEqual((self.stored()["owner"], self.stored()["stopped"]), (self.ME, None))
        # Each session that has run the monitor is kept, for the measurement to leave out.
        self.start(take=True)
        self.assertEqual(self.stored()["owners"], ["local_other", self.ME])

    def test_stop_keeps_the_last_board_and_marks_it_stopped(self):
        self.store()
        monitor_lib.wake(self.tmp.name, "local_a=t1=0=A\n", me=self.ME, now=NOW)
        output = monitor_lib.stop(self.tmp.name, now=NOW + datetime.timedelta(hours=2))
        self.assertIn("watcher: task1", output)
        with open(os.path.join(self.tmp.name, "out", "board.json")) as f:
            board = json.load(f)
        self.assertEqual((board["checkedAt"], board["stopped"], len(board["rows"])), ("12:00", "14:00", 1))
        self.assertEqual(self.stored()["stopped"], "14:00")


class PendingChanges(unittest.TestCase):
    def test_reports_growth_past_the_stored_offsets_without_moving_them(self):
        with tempfile.TemporaryDirectory() as state:
            with open(os.path.join(state, "monitor.json"), "w") as f:
                json.dump({"owner": "local_me"}, f)
            os.makedirs(os.path.join(state, "hooks"))
            with open(os.path.join(state, "hooks", "local_a.jsonl"), "w") as f:
                f.write('{"ts": "t1", "kind": "stop"}\n')
            self.assertEqual(monitor_lib.pending_changes(state), ["local_a"])
            self.assertEqual(monitor_lib.pending_changes(state), ["local_a"])
            monitor_lib.wake(state, "local_a=t1=0=A\n", me="local_me", now=NOW)
            self.assertEqual(monitor_lib.pending_changes(state), [])


class Measure(unittest.TestCase):
    def test_the_measurement_on_a_small_fixture(self):
        work = [
            box_rec(30 * 24 * 60, "Before the window.", ask="Old?"),
            rec("reply", 30 * 24 * 60 - 1, head="yes"),
            box_rec(100, "Stuck.", ask="Which cue?", blocked=True),
            rec("reply", 98, head="the first"),
            box_rec(95, "Ready.", ask="Push?"),
            rec("reply", 91, head="<bash-input>git push -u origin ben/x</bash-input>"),
            rec("waiting", 60, tool_name="Bash", text="make", agent_id=None),
            rec("resolved", 53, tool_name="Bash", agent_id=None),
            rec("waiting", 50, tool_name="Write", text="plan.md", agent_id=None),
            rec("resolved", 49, tool_name="Write", agent_id=None),
            box_rec(22, "Replaced before any reply.", ask="First try?"),
            box_rec(20, "Done.", ask="Merge?"),
            rec("reply", 14, head="yes"),
            box_rec(5, "Done again.", ask="And now?"),
        ]
        # The monitor took turns from 130 to 70 minutes ago, and asked something itself.
        monitor = [rec("auto", 130), box_rec(99, "Wake.", ask="Mine?"), rec("reply", 97, head="ok"), rec("auto", 70)]
        named = [box_rec(100, "An audit.", ask="Theirs?"), rec("reply", 90, head="ok")]
        with tempfile.TemporaryDirectory() as state:
            with open(os.path.join(state, "monitor.json"), "w") as f:
                json.dump({"owner": "local_me", "owners": ["local_me"]}, f)
            os.makedirs(os.path.join(state, "hooks"))
            for session, records in (("local_a", work), ("local_me", monitor), ("local_x", named)):
                with open(os.path.join(state, "hooks", session + ".jsonl"), "w") as f:
                    f.write("".join(json.dumps(record) + "\n" for record in records))
            result = monitor_lib.measure(state, days=14, excluded=["local_x"], now=NOW)
            text = monitor_lib.report(state, days=14, excluded=["local_x"], now=NOW)
        self.assertEqual(result["sessions"], 1)
        self.assertEqual(
            result["asks"],
            [
                {"wait": 2.0, "blocked": True, "live": True, "shell": None},
                {"wait": 4.0, "blocked": False, "live": True, "shell": "push or PR"},
                {"wait": 6.0, "blocked": False, "live": False, "shell": None},
                {"wait": None, "blocked": False, "live": False, "shell": None},
            ],
        )
        self.assertEqual(result["prompts"], [("Bash", 7.0), ("Write", 1.0)])
        self.assertIn("n=2 median=3.0 p75=3.5 p90=3.8", text)


class SessionTitle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.transcript = os.path.join(self.tmp.name, "abc.jsonl")

    def tearDown(self):
        self.tmp.cleanup()

    def title_file(self, text):
        os.makedirs(os.path.join(self.tmp.name, "abc"), exist_ok=True)
        with open(os.path.join(self.tmp.name, "abc", "custom-title.json"), "w") as f:
            f.write(text)

    def records(self):
        return [rec("reply", 9, head="go", transcript_path=self.transcript, title="Recorded"), rec("stop", 8)]

    def test_the_title_file_wins(self):
        self.title_file(json.dumps({"customTitle": "From the sidebar"}))
        self.assertEqual(monitor_lib.session_title(self.records(), "local_a"), "From the sidebar")

    def test_a_missing_or_malformed_title_file_falls_back_to_the_recorded_title(self):
        self.assertEqual(monitor_lib.session_title(self.records(), "local_a"), "Recorded")
        for text in ("not json", "[]", json.dumps({"customTitle": ""})):
            with self.subTest(text=text):
                self.title_file(text)
                self.assertEqual(monitor_lib.session_title(self.records(), "local_a"), "Recorded")

    def test_no_title_anywhere_gives_the_session_id(self):
        self.assertEqual(monitor_lib.session_title([rec("reply", 9, head="go"), rec("stop", 8)], "local_a"), "local_a")


class LiveSessions(unittest.TestCase):
    def test_the_running_sessions_by_id(self):
        with tempfile.TemporaryDirectory() as registry:
            entries = {
                "11.json": {"hostSessionId": "local_a", "name": "Old name", "status": "busy", "updatedAt": 1},
                "12.json": {"hostSessionId": "local_a", "name": "A's title", "status": "idle", "updatedAt": 2},
                "13.json": {"hostSessionId": "local_b", "name": "B's title", "status": "busy", "updatedAt": 1},
                "14.json": {"name": "No desktop session", "status": "idle"},
                # Not entries as this code knows them: neither may displace a good one or stop the read.
                "16.json": {"hostSessionId": "local_b", "updatedAt": 5},
                "17.json": {"hostSessionId": "local_b", "name": "Other clock", "status": "idle", "updatedAt": "2026-11-22"},
            }
            for name, entry in entries.items():
                with open(os.path.join(registry, name), "w") as f:
                    json.dump(entry, f)
            for name, text in (("15.json", '{"hostSessionId": "local_c", "na'), ("12.abc.key", "secret")):
                with open(os.path.join(registry, name), "w") as f:
                    f.write(text)
            self.assertEqual(
                monitor_lib.live_sessions(registry),
                {"local_a": {"title": "A's title", "busy": False}, "local_b": {"title": "B's title", "busy": True}},
            )
            self.assertEqual(monitor_lib.live_sessions(os.path.join(registry, "missing")), {})


class AppStore(StateCase):
    """The desktop app's own session records: a folder per account, an index of the archived and a file per session."""

    def test_the_archived_and_deleted_sessions_of_every_account(self):
        self.write_json("app/u1/o1/archived-sessions.idx", {"v": 1, "archived": ["local_a", "local_b"]})
        self.write_json("app/u2/o2/archived-sessions.idx", {"v": 1, "archived": ["local_c", 7]})
        self.write_json("app/u3/o3/archived-sessions.idx", ["local_d"])
        os.makedirs(self.path("app", "u4", "o4"))
        with open(self.path("app", "u4", "o4", "archived-sessions.idx"), "w") as f:
            f.write('{"v": 1, "archived": ["local_e"')
        for marker in ("u1/o1/deleted_f", "u2/o2/deleted_g"):
            with open(self.path("app", marker), "w"):
                pass
        self.assertEqual(monitor_lib.closed_sessions(self.path("app")), {"local_a", "local_b", "local_c", "local_f", "local_g"})
        self.assertEqual(monitor_lib.closed_sessions(self.path("missing")), set())

    def test_the_title_the_app_keeps_for_a_session(self):
        self.write_json("app/u1/o1/local_a.json", {"sessionId": "local_a", "title": "A's title"})
        self.write_json("app/u1/o1/local_b.json", {"sessionId": "local_b", "title": ""})
        self.write_json("app/u1/o1/local_c.json", ["not a record"])
        self.write_json("app/u2/o2/local_d.json", {"sessionId": "local_d", "title": "D's title"})
        self.assertEqual(monitor_lib.stored_title(self.path("app"), "local_a"), "A's title")
        self.assertEqual(monitor_lib.stored_title(self.path("app"), "local_d"), "D's title")
        for session in ("local_b", "local_c", "local_missing"):
            self.assertIsNone(monitor_lib.stored_title(self.path("app"), session))


class PageBoard(StateCase):
    def board(self):
        return monitor_lib.page_board(self.state, now=NOW, registry=self.path("registry"), app_store=self.path("app"))

    def test_an_archived_or_deleted_session_has_no_row_and_is_not_counted(self):
        hours = 60
        for session, age in (("local_kept", 5), ("local_archived", 5), ("local_archived_old", 73 * hours), ("local_archived_running", 5), ("local_deleted", 5), ("local_deleted_old", 73 * hours)):
            self.hook(session, box_rec(age, "Asked.", ask="Go?"), rec("stop", age - 1))
        self.live("local_archived_running", "Running")
        self.write_json("app/u1/o1/archived-sessions.idx", {"v": 1, "archived": ["local_archived", "local_archived_old", "local_archived_running"]})
        for marker in ("deleted_deleted", "deleted_deleted_old"):
            self.write_json("app/u1/o1/" + marker, {})
        board = self.board()
        self.assertEqual([row["sessionId"] for row in board["rows"]], ["local_kept"])
        self.assertEqual(board["older"], 0)

    def test_a_session_with_no_process_takes_the_apps_title(self):
        self.hook("local_a", rec("reply", 6, head="go", title="Recorded title"), box_rec(5, "Asked.", ask="Go?"), rec("stop", 4))
        self.write_json("app/u1/o1/local_a.json", {"sessionId": "local_a", "title": "The app's title"})
        self.assertEqual(self.board()["rows"][0]["title"], "The app's title")

    def live(self, session, title, status="idle"):
        """Record that a session has a running Claude Code process."""
        self.write_json(os.path.join("registry", session + ".json"), {"hostSessionId": session, "name": title, "status": status})

    def test_a_running_session_not_on_the_user_is_listed_below_with_its_title(self):
        self.hook("local_ask", box_rec(30, "Asked.", ask="Push?"), rec("stop", 29))
        self.hook("local_idle", box_rec(5, "All done."), rec("stop", 4))
        self.hook("local_busy", box_rec(50, "Earlier."), rec("stop", 49), rec("reply", 10, head="go on"))
        self.hook("local_closed", box_rec(5, "All done."), rec("stop", 4))
        self.live("local_ask", "Asker")
        self.live("local_idle", "Idle one")
        self.live("local_busy", "Busy one", status="busy")
        rows = self.board()["rows"]
        self.assertEqual(
            [(row["sessionId"], row["state"], row["title"]) for row in rows],
            [("local_ask", "you", "Asker"), ("local_busy", "working", "Busy one"), ("local_idle", "idle", "Idle one")],
        )
        self.assertEqual(rows[2]["what"], "All done.")

    def test_a_dismissed_row_of_a_running_session_is_listed_as_dismissed(self):
        self.hook("local_a", box_rec(5, "Asked.", ask="Go?"), rec("stop", 4))
        self.live("local_a", "A")
        monitor_lib.page_dismiss(self.state, "local_a", now=NOW)
        (row,) = self.board()["rows"]
        at = monitor_lib.local_hhmm(NOW.isoformat(timespec="seconds"))
        self.assertEqual((row["state"], row["what"]), ("idle", "Dismissed by you at %s." % at))

    def ids(self):
        return [row["sessionId"] for row in self.board()["rows"]]

    def test_only_rows_on_the_user_blocked_first(self):
        self.hook("local_ask", box_rec(30, "Asked.", ask="Push?", actions=["Yes"]), rec("stop", 29))
        self.hook("local_newer", box_rec(10, "Asked later.", ask="Merge?"), rec("stop", 9))
        self.hook("local_prompt", rec("request", 50, tool_name="Bash", text="ls"), rec("waiting", 50, tool_name="Bash", text="ls"))
        self.hook("local_idle", box_rec(5, "All done."), rec("stop", 4))
        self.hook("local_working", rec("reply", 1, head="go"))
        board = self.board()
        self.assertEqual([row["sessionId"] for row in board["rows"]], ["local_prompt", "local_newer", "local_ask"])
        self.assertEqual(board["renderedAt"], "12:00:00")
        self.assertEqual(board["older"], 0)
        self.assertEqual(board["rows"][0]["title"], "local_prompt")
        self.assertTrue(board["rows"][0]["blocked"])

    def test_a_session_that_owned_the_monitor_is_left_out(self):
        self.store(owners=["local_old", self.ME])
        for session in (self.ME, "local_old", "local_a"):
            self.hook(session, box_rec(5, "Asked.", ask="Go?"), rec("stop", 4))
        self.assertEqual(self.ids(), ["local_a"])

    def test_a_session_past_the_window_is_counted_not_shown(self):
        hours = 60
        self.hook("local_recent", box_rec(71 * hours, "Asked.", ask="Go?"), rec("stop", 71 * hours))
        self.hook("local_old", box_rec(73 * hours, "Asked.", ask="Go?"), rec("stop", 73 * hours))
        self.hook("local_old_idle", box_rec(73 * hours, "Done."), rec("stop", 73 * hours))
        board = self.board()
        self.assertEqual([row["sessionId"] for row in board["rows"]], ["local_recent"])
        self.assertEqual(board["older"], 1)

    def test_a_row_says_what_the_monitors_row_says(self):
        self.hook("local_a", box_rec(5, "Ran it.", ask="Push?", actions=["Yes", "No"]), rec("stop", 4, text="Done."))
        self.hook("local_b", box_rec(9, "B's recap."), rec("request", 3, tool_name="Bash", text="ls"), rec("waiting", 3, tool_name="Bash", text="ls"))
        page = {row["sessionId"]: row for row in self.board()["rows"]}
        monitor_lib.wake(self.state, "local_a=t1=0=A\nlocal_b=t2=1=B\n", me=self.ME, now=NOW)
        stored = self.read_json("monitor.json")["rows"]
        for session in ("local_a", "local_b"):
            for key in ("state", "what", "then", "detail", "since", "blocked"):
                self.assertEqual(page[session][key], stored[session][key], (session, key))

    def test_a_dismissal_holds_until_the_sessions_next_record(self):
        self.hook("local_a", box_rec(5, "Asked.", ask="Go?"), rec("stop", 4))
        monitor_lib.page_dismiss(self.state, "local_a", now=NOW)
        self.assertEqual(self.read_json(os.path.join("page", "dismissals", "local_a.json")), {"at": NOW.isoformat(timespec="seconds")})
        self.assertEqual(self.ids(), [])
        # A record in the dismissal's own second ends it: times have whole seconds.
        self.hook("local_a", box_rec(0, "More.", ask="And now?"))
        self.assertEqual(self.ids(), ["local_a"])

    def test_rendering_writes_nothing(self):
        self.hook("local_a", box_rec(5, "Asked.", ask="Go?"), rec("stop", 4))
        before = self.snapshot()
        self.board()
        self.assertEqual(self.snapshot(), before)


if __name__ == "__main__":
    unittest.main()
