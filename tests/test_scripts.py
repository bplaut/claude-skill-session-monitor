"""Tests for the watcher, the monitor's long-running script."""

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import monitor_lib  # noqa: E402


class Watcher:
    """The watcher as a child process, with the lines it has printed so far."""

    def __init__(self, state, poll="0.1", tick="3600"):
        self.lines = []
        self.process = subprocess.Popen(
            [sys.executable, os.path.join(ROOT, "watch.py"), state, poll, tick], stdout=subprocess.PIPE, text=True
        )
        self.reader = threading.Thread(target=lambda: self.lines.extend(line.strip() for line in self.process.stdout))
        self.reader.start()

    def wait_for(self, count, seconds=5.0):
        deadline = time.monotonic() + seconds
        while len(self.lines) < count and time.monotonic() < deadline:
            time.sleep(0.05)
        return list(self.lines)

    def stop(self):
        self.process.terminate()
        self.process.wait(timeout=5)
        self.reader.join(timeout=5)
        self.process.stdout.close()
        return list(self.lines)


def append(state, session, kind, **fields):
    os.makedirs(os.path.join(state, "hooks"), exist_ok=True)
    with open(os.path.join(state, "hooks", session + ".jsonl"), "a") as f:
        f.write(json.dumps(dict({"ts": monitor_lib.now_iso(), "kind": kind}, **fields)) + "\n")


def ask(state, session):
    """A turn that ends with a question for the user."""
    append(state, session, "box", ask="Push?", actions=["Yes"], blocked=False, recap="Ran it.")
    append(state, session, "stop")


def wake(state):
    """A wake by the monitor, with local_a the one session on its board."""
    with open(os.path.join(state, "monitor.json"), "w") as f:
        json.dump({"owner": "local_me"}, f)
    monitor_lib.wake(state, "local_a=t=0=A\n", me="local_me")


class Watch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = self.tmp.name
        self.watchers = []

    def tearDown(self):
        for watcher in self.watchers:
            if watcher.process.poll() is None:
                watcher.stop()
        self.tmp.cleanup()

    def watch(self, **options):
        watcher = Watcher(self.state, **options)
        self.watchers.append(watcher)
        return watcher

    def test_a_new_ask_is_announced_once(self):
        wake(self.state)
        ask(self.state, "local_a")
        watcher = self.watch()
        watcher.wait_for(1)
        time.sleep(0.5)
        self.assertEqual(watcher.stop(), ["CHANGED"])

    def test_an_ask_cleared_after_a_read_is_announced_again(self):
        wake(self.state)
        ask(self.state, "local_a")
        watcher = self.watch()
        self.assertEqual(watcher.wait_for(1), ["CHANGED"])
        wake(self.state)
        append(self.state, "local_a", "reply", head="yes")
        self.assertEqual(watcher.wait_for(2), ["CHANGED", "CHANGED"])

    def test_growth_that_leaves_what_is_on_the_user_unchanged_prints_nothing(self):
        wake(self.state)
        append(self.state, "local_a", "reply", head="carry on")
        append(self.state, "local_a", "stop", text="Done.")
        watcher = self.watch()
        time.sleep(0.5)
        self.assertEqual(list(watcher.lines), [])
        # The same file growing again with a question is announced, though its earlier growth was not.
        ask(self.state, "local_a")
        self.assertEqual(watcher.wait_for(1), ["CHANGED"])

    def test_a_dismissed_row_stays_quiet_while_its_file_grows(self):
        wake(self.state)
        ask(self.state, "local_a")
        wake(self.state)
        dismissals = os.path.join(self.state, "inbox", "dismissals")
        os.makedirs(dismissals, exist_ok=True)
        with open(os.path.join(dismissals, "local_a.json"), "w") as f:
            json.dump({"at": monitor_lib.now_iso(), "lastActivityAt": "t"}, f)
        wake(self.state)
        watcher = self.watch()
        append(self.state, "local_a", "stop")
        time.sleep(0.5)
        self.assertEqual(watcher.stop(), [])

    def test_nothing_pending_prints_nothing(self):
        watcher = self.watch()
        time.sleep(0.5)
        self.assertEqual(watcher.stop(), [])

    def test_ticks_on_its_timer(self):
        watcher = self.watch(tick="0.3")
        self.assertIn("TICK", watcher.wait_for(1))


if __name__ == "__main__":
    unittest.main()
