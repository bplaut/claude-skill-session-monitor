#!/usr/bin/python3
"""The session monitor's watcher: wakes the monitor when there is something to read.

The monitor session runs this in the background. Each line printed wakes it:

  CHANGED   what is on the user has changed since the monitor's last wake: a
            session on the board opened or closed a question or a permission
            prompt. Other growth of the hook files waits for the next wake.
  TICK      a heartbeat; its default period outlasts the Monitor tool's
            30-minute cap, so in use the watcher's expiry notice is the heartbeat

A line never names what changed: the monitor's wake command works that out,
and a named session invites the monitor to check that session alone.

It only reads inside the state directory and uses no network.

usage: watch.py <state-dir> [poll-seconds] [tick-seconds]
"""

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import monitor_lib  # noqa: E402


def main(argv):
    if len(argv) < 2:
        sys.stderr.write(__doc__)
        return 2
    state = argv[1]
    poll = float(argv[2]) if len(argv) > 2 else 15.0
    # Longer than the Monitor tool's 30-minute cap, so the watcher never ticks:
    # the periodic wake comes from its expiry notice, gated on 45 minutes in SKILL.md.
    tick = float(argv[3]) if len(argv) > 3 else 2700.0

    offsets_path = os.path.join(state, "offsets.json")
    announced = None
    next_tick = time.monotonic() + tick
    while True:
        # What is on the user can only have changed if a watched hook file
        # grew, so the files are parsed only then.
        if monitor_lib.pending_changes(state):
            on_you, at_last_wake = monitor_lib.watched_on_you(state)
            try:
                read_at = os.path.getmtime(offsets_path)
            except FileNotFoundError:
                read_at = None
            # Say each change once per read by the monitor. While it is mid-turn
            # it cannot read the change, and repeating the line would only queue
            # more wakes; once it has read, the same items coming back are news.
            if on_you != at_last_wake and (on_you, read_at) != announced:
                print("CHANGED", flush=True)
                announced = (on_you, read_at)
        if time.monotonic() >= next_tick:
            print("TICK", flush=True)
            next_tick = time.monotonic() + tick
        time.sleep(poll)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except KeyboardInterrupt:
        sys.exit(130)
