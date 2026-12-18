#!/usr/bin/python3
"""Deterministic helpers for the session monitor.

Used by hook.py (which Claude Code runs in every session), by watch.py, and
by the monitor session through the commands at the bottom: `wake` decides
every board row from the hook records and writes all of the monitor's state,
so the monitor session only carries data between the app's tools and it.
`report` is run by hand: it measures how long sessions waited on the user.
Standard library only, and Python 3.9 syntax, because the hook runs under the
system interpreter.
"""

import bisect
import collections
import datetime
import glob
import json
import os
import re
import sys

# The id the desktop app gives a session; it is also the id in session links.
# Hook file names are built from it, so anything else is refused.
SESSION_ID = re.compile(r"^local_[A-Za-z0-9-]+$")

BOX_TOOL = "mcp__ccd_turn__wrap_up"

# A background task finishing reaches the session as a prompt too. These are
# the openings of such prompts; a prompt that starts with one is not the user.
AUTOMATED_PROMPT_PREFIXES = (
    "<task-notification",
    "[SYSTEM NOTIFICATION",
    "<agent-message",
    "<cross-session-message",
    "<side-sessions-event",
)

# The app puts notes in front of prompts, the user's included, so the text
# after these blocks is what decides who wrote a prompt.
LEADING_REMINDERS = re.compile(r"^(?:\s*<system-reminder>.*?</system-reminder>)+\s*", re.DOTALL)

# One record is written with a single write call; this keeps it small enough
# that appends from several processes cannot interleave.
RECORD_LIMIT = 4096

# How many characters of the user's message a reply record keeps: enough to
# show what was asked, and far under the record limit.
REPLY_HEAD = 200

# How much of a session's closing message a stop record keeps. Closing messages
# end with the commands and decisions left to the user, so a longer one keeps
# its first CLOSING_HEAD characters and its last CLOSING_LIMIT - CLOSING_HEAD.
CLOSING_LIMIT = 1500
CLOSING_HEAD = 500

# How much of a closing message an idle row shows when its turn left no recap.
# Sessions put their main point first, so the row keeps the start.
IDLE_CLOSING = 200

# A markdown link, whose text is kept and its target dropped.
MARKDOWN_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")

# The board treats a check as overdue once this long has passed without one.
# An idle monitor wakes on the first watcher expiry more than 45 minutes after
# its last wake, and the watcher expires every 30 minutes, so up to 75 minutes.
NEXT_CHECK = datetime.timedelta(minutes=80)

# The records that start a turn: the user's message, or an automated prompt.
TURN_STARTS = ("reply", "auto")

ENV_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def now_iso():
    """Local time with its UTC offset, which the board page needs to compare times."""
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def first_word(command):
    """The program a shell command runs, without its arguments.

    Leading VAR=value assignments are skipped, since that is where a command
    line carries credentials.
    """
    if not isinstance(command, str):
        return ""
    for token in command.split():
        if not ENV_ASSIGNMENT.match(token):
            return os.path.basename(token)[:40]
    return ""


def request_text(tool_name, tool_input):
    """What a permission request is about, in a form safe to show on a page."""
    if not isinstance(tool_input, dict):
        return ""
    if tool_name == "AskUserQuestion":
        questions = tool_input.get("questions")
        if isinstance(questions, list) and questions and isinstance(questions[0], dict):
            return str(questions[0].get("question", ""))[:200]
        return ""
    if "command" in tool_input:
        return first_word(tool_input["command"])
    if "file_path" in tool_input:
        return os.path.basename(str(tool_input["file_path"]))[:80]
    return ""


def prompt_text(prompt):
    """A prompt without the app's leading reminder blocks, and without leading space."""
    return LEADING_REMINDERS.sub("", str(prompt or "")).lstrip()


def is_automated_prompt(prompt):
    """True for a prompt the user did not type; one with nothing but reminders counts as automated."""
    text = prompt_text(prompt)
    return not text or text.startswith(AUTOMATED_PROMPT_PREFIXES)


def open_prompt(records):
    """The latest `waiting` record that nothing has closed yet, or None.

    A prompt is closed by the tool call it was asking about (a `resolved`
    record for the same agent and tool), by the session's turn ending, or by
    the user replying. Other traffic, such as another agent's requests, leaves
    it open.
    """
    for index in range(len(records) - 1, -1, -1):
        record = records[index]
        if record.get("kind") != "waiting":
            continue
        if any(closes_prompt(later, record) for later in records[index + 1 :]):
            return None
        return record
    return None


def closes_prompt(later, prompt):
    """Whether the record `later` closes the `waiting` record `prompt`, by open_prompt's rule."""
    kind = later.get("kind")
    if kind in ("stop", "reply"):
        return True
    return kind == "resolved" and (later.get("agent_id"), later.get("tool_name")) == (
        prompt.get("agent_id"),
        prompt.get("tool_name"),
    )


def record_for(event, recent):
    """The record a hook event should append to its session's file, or None.

    `recent` is the last few records already in the file; only the permission
    events read it. A subagent reports only permission traffic: its prompts
    stop the parent session, but its turn ends and tool calls are not the
    session's.
    """
    name = event.get("hook_event_name")
    agent = event.get("agent_id") or None
    if name == "PermissionRequest":
        tool_name = event.get("tool_name")
        return {
            "kind": "request",
            "tool_name": tool_name,
            "text": request_text(tool_name, event.get("tool_input")),
            "agent_id": agent,
        }
    if name == "Notification":
        if event.get("notification_type") != "permission_prompt":
            return None
        # The notification does not say which request it is about; it follows
        # the request that is still unanswered, which is the latest one.
        requests = [r for r in recent if r.get("kind") == "request"]
        request = requests[-1] if requests else {}
        return {
            "kind": "waiting",
            "tool_name": request.get("tool_name"),
            "text": request.get("text", ""),
            "agent_id": request.get("agent_id"),
        }
    if name == "PostToolUse":
        prompt = open_prompt(recent)
        if prompt and (prompt.get("agent_id"), prompt.get("tool_name")) == (agent, event.get("tool_name")):
            return {"kind": "resolved", "tool_name": event.get("tool_name"), "agent_id": agent}
        return None
    if agent:
        return None
    if name == "PreToolUse":
        if event.get("tool_name") != BOX_TOOL:
            return None
        tool_input = event.get("tool_input")
        if not isinstance(tool_input, dict):
            tool_input = {}
        actions = tool_input.get("actions")
        labels = [str(a.get("label", ""))[:60] for a in actions if isinstance(a, dict)] if isinstance(actions, list) else []
        ask = tool_input.get("ask")
        return {
            "kind": "box",
            "ask": str(ask)[:300] if ask else None,
            "actions": labels,
            "blocked": bool(tool_input.get("blocked")),
            "recap": str(tool_input.get("recap") or ""),
        }
    if name == "Stop":
        text = closing_text(event.get("last_assistant_message"))
        return {"kind": "stop", "text": text} if text else {"kind": "stop"}
    if name == "UserPromptSubmit":
        # Either kind starts a turn; only a reply is the user answering. A reply
        # keeps the start of its text: the board shows it as what the session
        # was last asked, and an automated prompt mistaken for a reply can be
        # recognized in the file and its opening added to the list above.
        prompt = event.get("prompt")
        if is_automated_prompt(prompt):
            record = {"kind": "auto"}
        else:
            record = {"kind": "reply", "head": " ".join(prompt_text(prompt).split())[:REPLY_HEAD]}
        # The board page has no session list to take a title from: it reads
        # the title file beside the transcript, or failing that this title.
        if isinstance(event.get("transcript_path"), str):
            record["transcript_path"] = event["transcript_path"]
        title = event.get("session_title")
        if isinstance(title, str) and title:
            record["title"] = title
        return record
    return None


def closing_text(message):
    """A closing message on one line, cut to its start and end if long; None if it has no text."""
    if not isinstance(message, str):
        return None
    text = " ".join(message.split())
    if not text:
        return None
    if len(text) <= CLOSING_LIMIT:
        return text
    return text[:CLOSING_HEAD] + " … " + text[-(CLOSING_LIMIT - CLOSING_HEAD) :]


def encode_record(record):
    """One JSON line of at most RECORD_LIMIT bytes.

    Text is cut to fit, least important first: the recap, then the button
    labels, then the question. A closing message loses its start, since its
    end says what is left to the user. A prompt record loses its title, which
    the board page reads from the app's title file first. JSON escapes some
    characters to many bytes, so each cut is checked against the encoded
    length rather than computed.
    """
    record = dict(record)

    def encoded():
        return (json.dumps(record) + "\n").encode()

    line = encoded()
    while len(line) > RECORD_LIMIT and record.get("recap"):
        record["recap"] = record["recap"][: len(record["recap"]) // 2]
        line = encoded()
    if len(line) > RECORD_LIMIT and record.get("actions"):
        record["actions"] = []
        line = encoded()
    while len(line) > RECORD_LIMIT and record.get("ask"):
        record["ask"] = record["ask"][: len(record["ask"]) // 2]
        line = encoded()
    while len(line) > RECORD_LIMIT and record.get("text"):
        record["text"] = record["text"][len(record["text"]) // 2 :]
        line = encoded()
    if len(line) > RECORD_LIMIT and record.get("title"):
        del record["title"]
        line = encoded()
    return line


def read_records(data):
    """The records in the complete lines of a hook file's bytes, and their length."""
    end = data.rfind(b"\n") + 1
    records = []
    for line in data[:end].splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records, end


def recent_records(path):
    """The last few complete records of a hook file; an empty list if it is missing."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 8 * RECORD_LIMIT))
            records, _ = read_records(f.read())
    except OSError:
        return []
    return records


def turn_state(records):
    """Whether a turn is in flight, from the session's own turn markers, or None.

    A prompt (the user's or an automated one) starts a turn and a stop ends
    it. The hook writes these as they happen, so this is ahead of the app's
    session list, which can still report a turn as running just after its
    stop. An in-flight turn the user started carries the start of their
    message as `head`.
    """
    for record in reversed(records):
        kind = record.get("kind")
        if kind == "stop":
            return {"state": "ended", "since": record.get("ts")}
        if kind in TURN_STARTS:
            return {"state": "in_flight", "since": record.get("ts"), "head": record.get("head") if kind == "reply" else None}
    return None


def open_items(records):
    """What a session is waiting on the user for, from its hook records.

    The question is the latest box record, while it asks something and no
    reply follows it. The prompt is the latest permission prompt still open.
    The turn is whether the session is mid-turn.

    The recap is the session's latest summary of its own work, whether or
    not it is waiting.
    """
    question = None
    recap = None
    boxes = [i for i, r in enumerate(records) if r.get("kind") == "box"]
    if boxes:
        box = records[boxes[-1]]
        if box.get("recap"):
            recap = {"text": box["recap"], "ts": box.get("ts")}
        replied = any(r.get("kind") == "reply" for r in records[boxes[-1] + 1 :])
        if (box.get("ask") or box.get("blocked")) and not replied:
            question = {key: box.get(key) for key in ("ask", "actions", "recap", "blocked", "ts")}

    prompt = open_prompt(records)
    if prompt is not None:
        prompt = {key: prompt.get(key) for key in ("tool_name", "text", "ts")}
    return {"question": question, "prompt": prompt, "turn": turn_state(records), "recap": recap}


# How long a turn can stay open with the session list saying it is not
# running before it counts as interrupted: an interrupt leaves no end marker.
INTERRUPTED_AFTER = 120


def is_mid_turn(turn, running):
    """Whether a session is mid-turn: its own turn markers first, `isRunning` only without them.

    The session list lags a turn's end, so an ended turn is ended whatever it
    says; a turn still open is mid-turn unless the list says not running and
    the turn has been open past INTERRUPTED_AFTER.
    """
    if turn is None:
        return running
    if turn["state"] == "ended":
        return False
    age = turn.get("age_seconds")
    return running or age is None or age <= INTERRUPTED_AFTER


def is_later(ts, than):
    """Whether ISO time `ts` is after `than`; an unreadable time counts as later."""
    try:
        return datetime.datetime.fromisoformat(ts) > datetime.datetime.fromisoformat(than)
    except (TypeError, ValueError):
        return True


def set_aside_holds(set_aside, activity, items):
    """Whether the user's set-aside still holds: the session has not moved or asked anything since."""
    if set_aside.get("lastActivityAt") != activity:
        return False
    opened = [items[key] for key in ("question", "prompt") if items[key]]
    return not any(is_later(item.get("ts"), set_aside.get("at")) for item in opened)


def held_set_aside(set_aside, activity, records):
    """The set-aside if there is one and it still holds for a session with these hook records, else None."""
    if set_aside and set_aside_holds(set_aside, activity, open_items(records)):
        return set_aside
    return None


def seconds_since(ts, now):
    """Whole seconds from an ISO time to `now`, or None if `ts` is not one."""
    try:
        then = datetime.datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return None
    if then.tzinfo is None:
        then = then.astimezone()
    return int((now - then).total_seconds())


def write_json(path, value):
    """Replace a JSON file in one step, so a reader never sees half of it."""
    scratch = "%s.%d.tmp" % (path, os.getpid())
    with open(scratch, "w") as f:
        json.dump(value, f, indent=1)
    os.replace(scratch, path)


def read_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def session_files(directory, extension):
    """Session id and path of each `<session id><extension>` file in a folder, skipping any other name."""
    try:
        names = sorted(os.listdir(directory))
    except FileNotFoundError:
        return []
    found = []
    for name in names:
        session, ext = os.path.splitext(name)
        if ext == extension and SESSION_ID.match(session):
            found.append((session, os.path.join(directory, name)))
    return found


def hook_files(state):
    """Session id and path of each hook file."""
    return session_files(os.path.join(state, "hooks"), ".jsonl")


def read_offsets(state):
    """How far the last wake read each hook file, in bytes."""
    offsets = read_json(os.path.join(state, "offsets.json"), {})
    return {"hooks": offsets.get("hooks", {})}


def times(now=None):
    """The board's stamp values for a check made at `now`."""
    now = now or datetime.datetime.now().astimezone()
    return {
        "checked_at": now.strftime("%H:%M"),
        "next_by": (now + NEXT_CHECK).isoformat(timespec="seconds"),
    }


def latest_turn(records):
    """The recap and closing message of the latest turn: the one the latest stop record ends.

    The recap counts only if its box lies inside that turn, with no turn start
    (a `reply` or `auto` record) between the box and the stop; a turn that
    ended without a box has none, and an older turn's recap would be stale.
    """
    for index in range(len(records) - 1, -1, -1):
        if records[index].get("kind") != "stop":
            continue
        recap = None
        for earlier in reversed(records[:index]):
            kind = earlier.get("kind")
            if kind in TURN_STARTS:
                break
            if kind == "box":
                recap = earlier.get("recap") or None
                break
        return recap, records[index].get("text")
    return None, None


def local_hhmm(ts):
    """HH:MM of an ISO time with an offset, in this machine's time zone."""
    return datetime.datetime.fromisoformat(ts).astimezone().strftime("%H:%M")


def short_closing(text):
    """A closing message as plain text for an idle row: markdown removed, at most IDLE_CLOSING characters.

    A longer one ends at its last full sentence within the limit when that
    keeps at least half of it, and otherwise at a word, marked with "…".
    """
    text = " ".join(re.sub(r"\*\*|__|`", "", MARKDOWN_LINK.sub(r"\1", text)).split())
    if len(text) <= IDLE_CLOSING:
        return text
    head = text[:IDLE_CLOSING]
    ends = [match.end() for match in re.finditer(r"[.!?](?=\s)", head)]
    if ends and ends[-1] >= IDLE_CLOSING // 2:
        return head[: ends[-1]]
    space = head.rfind(" ")
    return (head[:space] if space > 0 else head).rstrip(" ,;:") + "…"


def decide_row(records, running, set_aside, activity, now):
    """A session's board row, by the rules in order: set aside, question, prompt, mid-turn, idle.

    `records` are the session's hook records, `running` its `isRunning`,
    `set_aside` a set-aside that still holds or None, `activity` its
    `lastActivityAt` and `now` the time the turn's age is measured from. Returns `state`, `what`,
    `then`, `detail`, `since` and `blocked`: whether the session cannot go on
    without the user, at a permission prompt or a box it recorded as blocked.
    """
    items = open_items(records)
    if items["turn"]:
        items["turn"]["age_seconds"] = seconds_since(items["turn"]["since"], now)
    latest_recap = items["recap"]["text"] if items["recap"] else ""

    def row(state, what, then="", detail="", since=activity, blocked=False):
        return {"state": state, "what": what, "then": then, "detail": detail, "since": since, "blocked": blocked}

    if set_aside:
        return row("idle", "Dismissed by you at %s." % local_hhmm(set_aside["at"]), detail=latest_recap)
    question = items["question"]
    if question:
        what = '"%s"' % question["ask"] if question.get("ask") else "Waiting on you."
        then = " · ".join(question.get("actions") or [])
        return row("you", what, then, question.get("recap") or "", question.get("ts"), blocked=bool(question.get("blocked")))
    prompt = items["prompt"]
    if prompt:
        if prompt.get("tool_name") == "AskUserQuestion":
            what = prompt.get("text") or ""
        else:
            what = "approve %s: %s" % (prompt.get("tool_name"), prompt.get("text") or "")
        return row("you", what, detail=latest_recap, since=prompt.get("ts"), blocked=True)
    # A turn the user started that has not ended, still running or interrupted:
    # the row shows what they asked, so an older recap is not read as the latest word.
    head = items["turn"] and items["turn"].get("head")
    said = 'You said: "%s"' % head if head else ""
    if is_mid_turn(items["turn"], running):
        return row("working", "Mid-turn.", detail=said or latest_recap)
    recap, closing = latest_turn(records)
    if recap:
        return row("idle", recap, detail=said)
    if closing:
        return row("idle", short_closing(closing), detail=said)
    return row("idle", "No recap or closing message recorded yet.", detail=said)


def parse_sessions(text):
    """The session lines on `wake`'s stdin, and the words of a `done` line or None.

    Each session line is `<id>=<lastActivityAt>=<0|1>=<title>`, split on its
    first three `=` so a title may hold `=` or be empty. Anything else raises
    ValueError, so a slip in the list fails the wake before it writes anything.
    """
    sessions, done = [], None
    for line in text.splitlines():
        if not line.strip():
            continue
        if line.strip() == "done" or line.strip().startswith("done "):
            done = line.strip()[len("done") :].strip()
            continue
        parts = line.split("=", 3)
        if not (len(parts) == 4 and SESSION_ID.match(parts[0]) and parts[1] and parts[2] in ("0", "1")):
            raise ValueError("%r is not <session id>=<lastActivityAt>=<0|1>=<title>" % line)
        sessions.append({"id": parts[0], "lastActivityAt": parts[1], "running": parts[2] == "1", "title": parts[3]})
    return sessions, done


def read_inbox(state):
    """The dismissals the board page wrote, as {session id: {at, lastActivityAt}}, with their paths.

    Only the page writes them, so one that is not in its shape raises
    ValueError naming the file: a page bug to fix, not a row to guess. Names
    the page cannot have written, such as Finder's .DS_Store, are skipped.
    """
    dismissals, paths = {}, []
    for session, path in session_files(os.path.join(state, "inbox", "dismissals"), ".json"):
        try:
            value = read_json(path, None)
            ok = isinstance(value["lastActivityAt"], str) and datetime.datetime.fromisoformat(value["at"]).tzinfo is not None
        except (TypeError, ValueError, KeyError):
            ok = False
        if not ok:
            raise ValueError("%s is not a dismissal the board page writes" % path)
        dismissals[session] = {"at": value["at"], "lastActivityAt": value["lastActivityAt"]}
        paths.append(path)
    return dismissals, paths


def refusal(stored, me):
    """Why this session may not run the monitor now, or None."""
    if stored.get("owner") != me:
        return "refused: another session (%s) owns the monitor; type /monitor to take it over" % stored.get("owner")
    if stored.get("stopped"):
        return "refused: the monitor was stopped at %s; type /monitor to start it" % stored["stopped"]
    return None


def board_document(rows, stamps, note=None, stopped=None, seen=()):
    """The `board/current` document the page reads."""
    return {
        "checkedAt": stamps["checked_at"],
        "nextBy": stamps["next_by"],
        "note": note,
        "stopped": stopped,
        "rows": [dict(row, sessionId=session) for session, row in rows.items()],
        "seen": list(seen),
    }


def is_blocked(row):
    """Whether a row is blocked. A row stored before rows recorded it reads as not blocked until the next wake rewrites it."""
    return row.get("blocked", False)


def on_you_counts(rows):
    """How many rows are blocked, and how many are on the user; a blocked row is one of those on the user."""
    on_you = [row for row in rows.values() if row["state"] == "you"]
    return sum(1 for row in on_you if is_blocked(row)), len(on_you)


def monitor_title(rows, stamps):
    blocked, on_you = on_you_counts(rows)
    return "%d blocked · %d on you · %s · Monitor" % (blocked, on_you, local_hhmm(stamps["next_by"]))


def row_order(row):
    """A sort key for a board's rows: on the user first and blocked before the rest, then working, then idle, the newest first in each."""
    return {"you": 0, "working": 1, "idle": 2}[row["state"]], not is_blocked(row), -since_time(row)


def since_time(row):
    """When a row's `since` was, as a Unix time; 0 if it is not a time."""
    try:
        return datetime.datetime.fromisoformat(row["since"].replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return 0


def cell(text):
    """Text that stays inside one markdown table cell."""
    return " ".join(str(text or "").split()).replace("|", "\\|")


def chat_table(rows, stamps):
    """The board as a chat message: a count line, then one row per session, blocked rows first, then the other on-you rows."""
    blocked, on_you = on_you_counts(rows)
    head = ("**%d blocked · %d on you**" % (blocked, on_you)) if on_you else "Nothing on you"
    lines = [head + " · checked " + stamps["checked_at"], "", "| | Session | What it needs | Where it stands |", "|---|---|---|---|"]
    ordered = sorted(rows.items(), key=lambda item: row_order(item[1]))
    for session, row in ordered:
        link = "[%s](#%s)" % (cell(row["title"]) or session, session)
        if row["state"] == "you":
            needs = [row["what"], row["then"]]
            try:
                needs.append("waiting since " + local_hhmm(row["since"]))
            except (TypeError, ValueError):
                pass
            label, link = "🔴 **on you**", "**%s**" % link
        else:
            needs, label = [row["what"]], row["state"]
        lines.append("| %s | %s | %s | %s |" % (label, link, cell(" · ".join(part for part in needs if part)), cell(row["detail"])))
    return "\n".join(lines)


def wake(state, text, show=False, me=None, now=None):
    """One wake: decide every row from the hook records and write all state. Returns what to print.

    `text` is the session list on stdin (see parse_sessions). `show` prints the
    chat table even when nothing changed. `me` is this session's id, by default
    from CLAUDE_CODE_HOST_SESSION_ID. Raises ValueError, writing nothing, on a
    malformed line or dismissal.
    """
    me = me if me is not None else os.environ.get("CLAUDE_CODE_HOST_SESSION_ID")
    now = now or datetime.datetime.now().astimezone()
    sessions, done = parse_sessions(text)
    monitor_path = os.path.join(state, "monitor.json")
    stored = read_json(monitor_path, {})
    refused = refusal(stored, me)
    if refused:
        return refused
    stamps = times(now)
    board_path = os.path.join(state, "out", "board.json")
    os.makedirs(os.path.dirname(board_path), exist_ok=True)
    stored_rows = stored.get("rows", {})

    if not sessions and stored_rows:
        # A failed session list, not an empty Active group: keep the last rows.
        write_json(board_path, board_document(stored_rows, stamps, note="could not list the Active group"))
        lines = ["file_path: %s" % board_path, "title: %s" % monitor_title(stored_rows, stamps)]
        if done is not None:
            lines.append("done: could not list the Active group, so nothing was set aside")
        if show:
            lines += ["chat:", chat_table(stored_rows, stamps)]
        return "\n".join(lines)

    dismissals, inbox = read_inbox(state)
    set_asides = dict(stored.get("setAside", {}))
    for session, dismissal in dismissals.items():
        kept = set_asides.get(session)
        if not (kept and is_later(kept["at"], dismissal["at"])):
            set_asides[session] = dismissal
    lines = []
    if done is not None:
        matches = [s for s in sessions if done and done.lower() in s["title"].lower()]
        if len(matches) == 1:
            set_asides[matches[0]["id"]] = {"at": now.isoformat(timespec="seconds"), "lastActivityAt": matches[0]["lastActivityAt"]}
            lines.append("done: set aside %s" % matches[0]["title"])
        else:
            names = "; ".join(s["title"] for s in matches) or "none"
            lines.append("done: %d sessions contain %r, so none was set aside: %s" % (len(matches), done, names))

    offsets = read_offsets(state)
    records = {}
    for session, path in hook_files(state):
        with open(path, "rb") as f:
            records[session], offsets["hooks"][session] = read_records(f.read())
    rows, kept_asides = {}, {}
    for s in sessions:
        session_records = records.get(s["id"], [])
        aside = held_set_aside(set_asides.get(s["id"]), s["lastActivityAt"], session_records)
        if aside:
            kept_asides[s["id"]] = aside
        row = decide_row(session_records, s["running"], aside, s["lastActivityAt"], now)
        rows[s["id"]] = dict(row, title=s["title"], lastActivityAt=s["lastActivityAt"])

    seen = [{"id": session, "at": dismissal["at"]} for session, dismissal in dismissals.items()]
    write_json(board_path, board_document(rows, stamps, seen=seen))
    write_json(os.path.join(state, "watching.json"), sorted(rows))
    write_json(os.path.join(state, "offsets.json"), offsets)
    write_json(monitor_path, dict(stored, rows=rows, setAside=kept_asides, lastWake=now.isoformat(timespec="seconds")))
    for path in inbox:
        os.remove(path)

    visible = ("state", "what", "then", "detail", "blocked")
    changed = set(rows) != set(stored_rows) or any(
        tuple(row[key] for key in visible) != tuple(stored_rows[session].get(key) for key in visible)
        for session, row in rows.items()
    )
    lines = ["file_path: %s" % board_path, "title: %s" % monitor_title(rows, stamps)] + lines
    if changed or show:
        lines += ["chat:", chat_table(rows, stamps)]
    return "\n".join(lines)


# The board page shows a row on the user only if the session's latest record
# is this recent. It has no list of the app's Active group to go by.
PAGE_WINDOW = datetime.timedelta(hours=72)

# Claude Code keeps one JSON file here per running session process. The format
# is its own and undocumented, so every reader of it must do without it.
REGISTRY = os.path.join(os.path.expanduser("~"), ".claude", "sessions")


def read_foreign_json(path):
    """A JSON file Claude Code or the desktop app keeps, as a dict, or an empty one.

    Their formats are not this repo's and a file may be caught mid-write, so
    one that is missing, unreadable, unparseable or not an object reads as
    empty rather than raising.
    """
    try:
        value = read_json(path, None)
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def live_sessions(registry):
    """The desktop sessions with a running Claude Code process, by `local_…` id: each one's title and whether the process is busy.

    The board page reads these in place of the app's session list. The
    format is not this repo's, so an entry without a session id and a status
    is skipped, like a file that cannot be read. Of two entries for one session the later-updated
    wins. A folder that cannot be listed gives no sessions.
    """
    try:
        names = sorted(os.listdir(registry))
    except OSError:
        return {}
    newest = {}
    for name in names:
        if not name.endswith(".json"):
            continue
        entry = read_foreign_json(os.path.join(registry, name))
        if not isinstance(entry.get("hostSessionId"), str) or not isinstance(entry.get("status"), str):
            continue
        session, updated = entry["hostSessionId"], entry.get("updatedAt")
        if not isinstance(updated, (int, float)):
            updated = 0
        if session not in newest or updated >= newest[session][0]:
            newest[session] = (updated, {"title": entry.get("name"), "busy": entry["status"] == "busy"})
    return {session: live for session, (_, live) in newest.items()}


# Where the desktop app keeps its own record of every session: a folder per
# account, holding a file per session, an index of the archived ones and an
# empty `deleted_<id>` file for each one deleted.
APP_STORE = os.path.join(os.path.expanduser("~"), "Library", "Application Support", "Claude", "claude-code-sessions")


def app_files(app_store, pattern):
    """The files matching `pattern` in the account folders of the app's session records."""
    return sorted(glob.glob(os.path.join(glob.escape(app_store), "*", "*", pattern)))


def closed_sessions(app_store):
    """The ids of the sessions archived or deleted in the desktop app, which the board page leaves out."""
    closed = set()
    for path in app_files(app_store, "archived-sessions.idx"):
        listed = read_foreign_json(path).get("archived")
        if isinstance(listed, list):
            closed.update(session for session in listed if isinstance(session, str))
    for path in app_files(app_store, "deleted_*"):
        closed.add("local_" + os.path.basename(path)[len("deleted_"):])
    return closed


def stored_title(app_store, session):
    """The sidebar title in the desktop app's record of a session, or None without a readable one."""
    for path in app_files(app_store, glob.escape(session + ".json")):
        title = read_foreign_json(path).get("title")
        if isinstance(title, str) and title:
            return title
    return None


def session_title(records, session):
    """The title of a session from what the hooks recorded, for the board page.

    The app also keeps the sidebar title in `custom-title.json`, in the
    folder named after the transcript. Without a readable one, the title is
    the latest a prompt record kept, and without that the session id.
    """
    transcript = next((r["transcript_path"] for r in reversed(records) if isinstance(r.get("transcript_path"), str)), None)
    if transcript:
        title = read_foreign_json(os.path.join(os.path.splitext(transcript)[0], "custom-title.json")).get("customTitle")
        if isinstance(title, str) and title:
            return title
    return next((r["title"] for r in reversed(records) if isinstance(r.get("title"), str) and r["title"]), session)


def page_dismissal_holds(at, records):
    """Whether a dismissal the page made at `at` still holds: the session has recorded nothing since.

    Times are whole seconds, so a record in the dismissal's own second ends
    it: showing a dismissed row again is better than hiding a new question.
    """
    for record in records:
        try:
            if datetime.datetime.fromisoformat(record.get("ts")) >= datetime.datetime.fromisoformat(at):
                return False
        except (TypeError, ValueError):
            return False
    return True


def page_dismiss(state, session, now=None):
    """Record that the user dismissed a session's row on the board page."""
    now = now or datetime.datetime.now().astimezone()
    directory = os.path.join(state, "page", "dismissals")
    os.makedirs(directory, exist_ok=True)
    write_json(os.path.join(directory, session + ".json"), {"at": now.isoformat(timespec="seconds")})


def page_board(state, now=None, registry=None, app_store=None):
    """The document the board page shows when no model runs it, from the hook records, the running sessions and the app's session records.

    Each row is `decide_row`'s, so it says what the monitor's row says. A
    session with hook records and a running process (`live_sessions`) has a
    row whatever its state, with the process's title; the process's busy flag stands in
    for the app's `isRunning`, so a turn left open reads as working only
    while the process is busy. A session without a process has a row only
    while it is on the user and its latest record is inside PAGE_WINDOW;
    `older` counts those past it. Such a row's title is the one in the
    app's record of the session (`stored_title`), else `session_title`'s. A
    row dismissed on the page reads as dismissed, or is left out when the
    session has no process. A session archived or deleted in the app, or one
    that has run the monitor, has no row and is not counted. Rows on the user come
    first, blocked ones before the rest, then working, then idle, the newest
    first in each. It writes nothing.
    """
    now = now or datetime.datetime.now().astimezone()
    stored = read_json(os.path.join(state, "monitor.json"), {})
    monitors = set(stored.get("owners", [])) | {stored.get("owner")}
    dismissals = dict(session_files(os.path.join(state, "page", "dismissals"), ".json"))
    live = live_sessions(registry or REGISTRY)
    app_store = app_store or APP_STORE
    closed = closed_sessions(app_store)
    rows, older = [], 0
    for session, path in hook_files(state):
        if session in monitors or session in closed:
            continue
        with open(path, "rb") as f:
            records, _ = read_records(f.read())
        if not records:
            continue
        process = live.get(session)
        dismissal = read_json(dismissals[session], {}) if session in dismissals else None
        if dismissal and not page_dismissal_holds(dismissal.get("at"), records):
            dismissal = None
        latest = records[-1].get("ts")
        row = decide_row(records, bool(process and process["busy"]), dismissal, latest, now)
        if not process:
            if row["state"] != "you":
                continue
            age = seconds_since(latest, now)
            if age is not None and age > PAGE_WINDOW.total_seconds():
                older += 1
                continue
        title = (process and process["title"]) or stored_title(app_store, session) or session_title(records, session)
        rows.append(dict(row, sessionId=session, title=title))
    rows.sort(key=row_order)
    return {"renderedAt": now.strftime("%H:%M:%S"), "rows": rows, "older": older}


# With no watched hook file grown, the monitor wakes at a watcher expiry only
# when its last wake is older than this, so an idle monitor wakes about hourly.
DUE_AFTER = datetime.timedelta(minutes=45)


def start(state, task_id, take=False, me=None, now=None):
    """Record the watcher the monitor session just started. Returns what to print.

    With `take` (a typed /monitor) this session becomes the owner and a stop is
    cleared. Without it (a watcher expiry) another owner or a stop refuses, and
    nothing is written, so an old session's expiring watcher cannot take the
    monitor back. `owners` keeps every session that has been the owner, which
    is how `measure` knows the monitor's own hook files.

    `previous:` names the watcher recorded before this one, to stop: at an
    expiry it has usually ended already, and stopping it again is harmless,
    while a watcher left running would wake the monitor twice. `due` says a wake should
    follow: the last one is older than DUE_AFTER, or a watched hook file has
    grown since it, which the watcher does not announce while what is on the
    user stays the same.
    """
    me = me if me is not None else os.environ.get("CLAUDE_CODE_HOST_SESSION_ID")
    now = now or datetime.datetime.now().astimezone()
    path = os.path.join(state, "monitor.json")
    stored = read_json(path, {})
    lines = []
    if take:
        if stored.get("owner") and stored["owner"] != me:
            lines.append("took over from %s" % stored["owner"])
        owners = list(stored.get("owners", []))
        for session in (stored.get("owner"), me):
            if session and session not in owners:
                owners.append(session)
        stored = dict(stored, owner=me, stopped=None, owners=owners)
    else:
        refused = refusal(stored, me)
        if refused:
            return refused
    previous = stored.get("watcherTaskId")
    if previous and previous != task_id:
        lines.append("previous: %s" % previous)
    last = stored.get("lastWake")
    if not last or seconds_since(last, now) > DUE_AFTER.total_seconds() or pending_changes(state):
        lines.append("due")
    os.makedirs(state, exist_ok=True)
    write_json(path, dict(stored, watcherTaskId=task_id))
    return "\n".join(lines)


def stop(state, now=None):
    """Mark the monitor stopped and write the last published board with that said. Returns what to print."""
    now = now or datetime.datetime.now().astimezone()
    path = os.path.join(state, "monitor.json")
    stored = read_json(path, {})
    stopped = now.strftime("%H:%M")
    write_json(path, dict(stored, stopped=stopped))
    board_path = os.path.join(state, "out", "board.json")
    os.makedirs(os.path.dirname(board_path), exist_ok=True)
    board = read_json(board_path, None) or board_document(stored.get("rows", {}), times(now))
    write_json(board_path, dict(board, stopped=stopped))
    return "file_path: %s\nwatcher: %s" % (board_path, stored.get("watcherTaskId"))


def pending_changes(state):
    """Session ids whose hook files grew past the offsets the last wake stored.

    Read-only, so the watcher can call it as often as it likes. Once a wake has
    stored a watch list, sessions outside it are not reported.
    """
    offsets = read_offsets(state)
    watching = read_json(os.path.join(state, "watching.json"), None)
    return [
        s
        for s, path in hook_files(state)
        if (watching is None or s in watching) and os.path.getsize(path) > offsets["hooks"].get(s, 0)
    ]


def on_you_keys(rows):
    """What a board's rows put on the user: (session id, what, since) for each row in state "you"."""
    return {(session, row["what"], row["since"]) for session, row in rows.items() if row["state"] == "you"}


def watched_on_you(state):
    """What is on the user now, and what was at the last wake, each as on_you_keys.

    Read-only, for the watcher. The two differ when a session on the board has
    opened or closed a question or a permission prompt since the last wake.
    "Now" is decided from each board session's hook file as it stands, with the
    `lastActivityAt` and set-aside the last wake stored for it. A session that
    is not on the board yet is on neither side.
    """
    stored = read_json(os.path.join(state, "monitor.json"), {})
    rows, set_asides = stored.get("rows", {}), stored.get("setAside", {})
    paths = dict(hook_files(state))
    now = datetime.datetime.now().astimezone()
    current = {}
    for session, row in rows.items():
        records = []
        if session in paths:
            with open(paths[session], "rb") as f:
                records, _ = read_records(f.read())
        aside = held_set_aside(set_asides.get(session), row["lastActivityAt"], records)
        # `running` and `now` only tell a working row from an idle one, so they do not change the keys.
        current[session] = decide_row(records, False, aside, row["lastActivityAt"], now)
    return on_you_keys(current), on_you_keys(rows)


# The measurement's fixed values; `measure` says how each is used.
ASK_WAIT_CAP = 240  # minutes
LIVE_WITHIN = 40 * 60  # seconds
SLOW_PROMPT = 5  # minutes
SHELL_RUN = "<bash-input>"
COMMAND_CLASSES = (
    ("push or PR", re.compile(r"git push|gh pr create")),
    ("uv, make or a script", re.compile(r"uv run|make |python|\.sh")),
    ("other git", re.compile(r"git (merge|fetch|switch|pull|branch|worktree)")),
    ("kubectl or fl", re.compile(r"kubectl|\bfl ")),
    ("file command", re.compile(r"\b(cp|mv|rm|mkdir)\b")),
)


def record_time(record):
    """A hook record's time, in seconds since the epoch."""
    return datetime.datetime.fromisoformat(record["ts"]).timestamp()


def session_asks(records):
    """Each ask in a session's records, as (its box record, the reply record that answered it or None)."""
    asks, pending = [], None
    for record in records:
        kind = record.get("kind")
        if kind == "box":
            pending = record if record.get("ask") else None
        elif kind == "reply" and pending is not None:
            asks.append((pending, record))
            pending = None
    if pending is not None:
        asks.append((pending, None))
    return asks


def closed_prompts(records):
    """Each permission prompt in a session's records that a later record closed, as (waiting record, closing record)."""
    closed = []
    for index, record in enumerate(records):
        if record.get("kind") == "waiting":
            closing = next((later for later in records[index + 1 :] if closes_prompt(later, record)), None)
            if closing is not None:
                closed.append((record, closing))
    return closed


def command_class(head):
    """The first of COMMAND_CLASSES whose pattern a shell run's text contains, else "other"."""
    for name, pattern in COMMAND_CLASSES:
        if pattern.search(head):
            return name
    return "other"


def monitor_live(at, monitor_times):
    """Whether the sorted `monitor_times` have one within LIVE_WITHIN before `at` and one within it after."""
    index = bisect.bisect_left(monitor_times, at)
    before = index > 0 and at - monitor_times[index - 1] <= LIVE_WITHIN
    after = index < len(monitor_times) and monitor_times[index] - at <= LIVE_WITHIN
    return before and after


def measure(state, days=14, excluded=(), now=None):
    """How long sessions waited on the user, from the hook records alone. Read-only.

    The definitions are fixed here so that one run can be compared with another:

    - The window is the `days` days before `now`. Only records timed inside it
      are read, so an ask whose reply falls outside it is unanswered.
    - Sessions left out: every session that has run the monitor (`owners` in
      monitor.json, which `start --take` keeps), and those in `excluded`, for
      sessions that audit other sessions rather than do work.
      A monitor session that stopped before `owners` was kept is unknown:
      its asks are counted, and asks made while it ran read as not live. So
      the window should start after the first /monitor on this code.
    - An ask is a box record with ask text. The next reply record in its
      session answers it, and its wait is the minutes from the box to that
      reply. A box that follows it before any reply replaces it, so only the
      later one counts. It is blocked when its box was recorded as blocked.
    - The monitor was live for an ask when a monitor session's hook file has a
      record within LIVE_WITHIN before the ask's time and another within
      LIVE_WITHIN after it. A running monitor takes a turn at least at each
      30-minute watcher expiry.
    - An ask was answered by a shell run when its reply starts with SHELL_RUN,
      and the run's class is command_class of the reply's recorded start.
    - A permission prompt is a waiting record, and it waited until the first
      later record that closes it by open_prompt's rule. An approved tool
      closes its prompt when it finishes, so its running time counts as wait.
      A prompt nothing closed is not counted.

    Returns `sessions`, the number of sessions counted that have a record in
    the window; `asks`, one {wait, blocked, live, shell} per ask, with `wait`
    None when unanswered and `shell` None or the run's class; and `prompts`,
    one (tool name, minutes waited) per closed prompt. Raises ValueError when
    monitor.json names no session that has run the monitor.
    """
    now = now or datetime.datetime.now().astimezone()
    owners = read_json(os.path.join(state, "monitor.json"), {}).get("owners")
    if not owners:
        raise ValueError("monitor.json names no session that has run the monitor; type /monitor in it first")
    end = now.timestamp()
    begin = end - days * 24 * 60 * 60
    monitor_times, work = [], {}
    for session, path in hook_files(state):
        with open(path, "rb") as f:
            records, _ = read_records(f.read())
        if session in owners:
            monitor_times += [record_time(record) for record in records]
        elif session not in excluded:
            work[session] = [record for record in records if begin <= record_time(record) < end]
    monitor_times.sort()

    asks, prompts = [], []
    for records in work.values():
        for box, reply in session_asks(records):
            head = (reply.get("head") or "") if reply else ""
            asks.append(
                {
                    "wait": (record_time(reply) - record_time(box)) / 60 if reply else None,
                    "blocked": bool(box.get("blocked")),
                    "live": monitor_live(record_time(box), monitor_times),
                    "shell": command_class(head) if head.startswith(SHELL_RUN) else None,
                }
            )
        for waiting, closing in closed_prompts(records):
            prompts.append((waiting.get("tool_name"), (record_time(closing) - record_time(waiting)) / 60))
    return {"sessions": sum(1 for records in work.values() if records), "asks": asks, "prompts": prompts}


def quantile(values, fraction):
    """The value `fraction` of the way through the sorted values, interpolating between neighbors."""
    ordered = sorted(values)
    position = (len(ordered) - 1) * fraction
    below = int(position)
    above = min(below + 1, len(ordered) - 1)
    return ordered[below] + (ordered[above] - ordered[below]) * (position - below)


def report(state, days=14, excluded=(), now=None):
    """`measure` as text: its counts, and the median, 75th and 90th percentile of the waits.

    The waits are of asks answered within ASK_WAIT_CAP minutes, so that a few
    asks left overnight do not set the percentiles. A permission prompt is
    slow when it waited over SLOW_PROMPT minutes.
    """
    result = measure(state, days, excluded, now)
    answered = [ask for ask in result["asks"] if ask["wait"] is not None]
    lines = [
        "%d days, %d sessions with records" % (days, result["sessions"]),
        "asks: %d, answered: %d" % (len(result["asks"]), len(answered)),
        "minutes from a session's latest ask to the reply, for asks answered within %d minutes:" % ASK_WAIT_CAP,
    ]
    for live in (True, False):
        for blocked_only in (False, True):
            waits = [
                ask["wait"]
                for ask in answered
                if ask["wait"] < ASK_WAIT_CAP and ask["live"] == live and (ask["blocked"] or not blocked_only)
            ]
            name = ("monitor live" if live else "monitor not live") + (", blocked asks" if blocked_only else "")
            spread = " median=%.1f p75=%.1f p90=%.1f" % tuple(quantile(waits, f) for f in (0.5, 0.75, 0.9)) if waits else ""
            lines.append("  %s: n=%d%s" % (name, len(waits), spread))
    slow = collections.Counter(tool for tool, minutes in result["prompts"] if minutes > SLOW_PROMPT)
    lines.append("permission prompts that waited over %d minutes: %d of %d" % (SLOW_PROMPT, sum(slow.values()), len(result["prompts"])))
    lines += ["  %s: %d" % item for item in slow.most_common()]
    shell = collections.Counter(ask["shell"] for ask in answered if ask["shell"])
    lines.append("asks answered by a shell run: %d of %d" % (sum(shell.values()), len(answered)))
    lines += ["  %s: %d" % item for item in shell.most_common()]
    return "\n".join(lines)


def report_options(arguments):
    """`--days N` and any number of `--exclude <session id>`, as (days, excluded); anything else raises ValueError."""
    days, excluded = 14, []
    arguments = list(arguments)
    while arguments:
        flag = arguments.pop(0)
        if flag == "--days" and arguments:
            days = int(arguments.pop(0))
        elif flag == "--exclude" and arguments and SESSION_ID.match(arguments[0]):
            excluded.append(arguments.pop(0))
        else:
            raise ValueError("%r is not --days N or --exclude <session id>" % flag)
    return days, excluded


USAGE = """usage:
  monitor_lib.py wake <state-dir> [--print]     one wake; the Active sessions on stdin, one per line:
                                                <id>=<lastActivityAt>=<0|1>=<title>, and optionally done <words>
  monitor_lib.py start <state-dir> <task id> [--take]
                                                record the watcher; --take makes this session the monitor
  monitor_lib.py stop <state-dir>               stop the monitor and write the stopped board
  monitor_lib.py report <state-dir> [--days N] [--exclude <session id>]...
                                                measure the waits of the last N days (14), leaving out
                                                the monitor's own sessions and any excluded ones
"""


def main(argv):
    command = argv[1] if len(argv) > 1 else None
    try:
        if command == "wake" and len(argv) in (3, 4) and argv[3:] in ([], ["--print"]):
            print(wake(argv[2], sys.stdin.read(), show=argv[3:] == ["--print"]))
        elif command == "start" and len(argv) in (4, 5) and argv[4:] in ([], ["--take"]):
            print(start(argv[2], argv[3], take=argv[4:] == ["--take"]))
        elif command == "stop" and len(argv) == 3:
            print(stop(argv[2]))
        elif command == "report" and len(argv) >= 3:
            days, excluded = report_options(argv[3:])
            print(report(argv[2], days, excluded))
        else:
            sys.stderr.write(USAGE)
            return 2
    except ValueError as error:
        sys.stderr.write("%s: %s\n%s" % (command, error, USAGE))
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
