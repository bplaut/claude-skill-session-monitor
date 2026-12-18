# Session monitor

A Claude Code skill for the Claude desktop app. One dedicated session, the
monitor, watches your other sessions and keeps a board page that shows which
are waiting on you and what each needs, and which are working or idle.

## The flow

1. **`hook.py`** runs in every session at six hook events. It appends what the
   session is waiting on (its next-step-box question, a permission prompt),
   when its turns start and end, and what each turn's closing message said, to
   `<state>/hooks/<session id>.jsonl`.
2. **`watch.py`** runs in the background of the monitor session. It prints a
   line, which wakes the monitor, when what is on you changes: a session on
   the board opens or closes a question or a permission prompt. The Monitor
   tool stops it every 30 minutes; the monitor restarts it, and also runs a
   wake if a watched hook file has grown since its last one, or that one was
   over 45 minutes ago.
3. **`SKILL.md`** is the `/monitor` procedure the monitor session follows. On
   each wake it lists the Active sessions, saves the board page's dismissals
   into `<state>/inbox`, and passes the session list to `monitor_lib.py wake`.
   That command decides every row from the hook records, writes all of the
   monitor's state, and prints the board document to publish, the monitor's
   title, and the chat table when a row changed. `start` and `stop` record the
   watcher and the monitor's owner.
4. **`board.html`** is the board page. The monitor writes the whole board as
   one document, `board/current`, and the open page redraws itself. A
   Dismiss click writes a document to `dismissals`, which the next wake
   applies; the page deletes it once the board lists it as seen.

`monitor_lib.py` holds the code the hook, the watcher and the commands share.

**`serve.py`** is a second way to see what is on you, with no monitor session:
a small server on your own machine that shows the same page from the hook
records alone ("A board with no monitor session", below).

## Setup

The files in this repo are set up for one machine. Three values are written
into `SKILL.md` and `settings-hooks.json` and have to become yours: the home
folder, the state folder and the board's link. Steps 2 and 3 change them.

You need:

- macOS and the Claude desktop app's Code tab.
- `/usr/bin/python3`, version 3.9 or later (`xcode-select --install` provides it).
- A sidebar group named `Active` in the app. The monitor shows the sessions in
  that group.

### 1. Clone, and pick a state folder

```bash
git clone git@github.com:bplaut/claude-skill-session-monitor.git ~/claude-skill-session-monitor
```

The state folder holds the hook records and the monitor's own records. It must be inside
the folder the monitor session will run in, because a session's sandbox can
only write there. If that folder is a git checkout, pick a path the checkout
ignores. The steps below call the session's folder `<project>` and use
`<project>/.session-monitor` as the state folder.

### 2. Point the files at your machine

From the clone, with `<project>` replaced by your folder:

```bash
STATE="$HOME/<project>/.session-monitor"
```

```bash
sed -i '' -e "s#/Users/bplaut/eval-awareness/playground/session-monitor/state#$STATE#g" -e "s#/Users/bplaut#$HOME#g" SKILL.md settings-hooks.json
```

Nothing should be left pointing at the original machine:

```bash
grep -n "bplaut" SKILL.md settings-hooks.json
```

### 3. Publish your own board

The board is a private page on claude.ai with a small database. Open a Claude
Code session in the clone and ask it:

> Publish board.html as a private Artifact with the db and user capabilities,
> and give me its link.

Replace the link on the `Board:` line of `SKILL.md` with yours.

Commit steps 2 and 3 in your clone, so a later `git pull` merges around them.

### 4. Install the skill

The hook runs outside the sandbox, so it runs from a copy that
sandboxed sessions cannot edit. Copy, never symlink:

```bash
mkdir -p ~/.claude/skills/monitor && cp SKILL.md board.html hook.py monitor_lib.py serve.py watch.py ~/.claude/skills/monitor/
```

### 5. Add the hooks

```bash
/usr/bin/python3 merge_hooks.py ~/.claude/settings.json
```

It appends the six entries in `settings-hooks.json` after the hooks you already
have, keeps the previous file as `settings.json.before-monitor`, and changes
nothing if the file does not parse or the entries are already there. Sessions
that are already running pick the hooks up without a restart.

### 6. Start the monitor

Create a new session in `<project>`, after step 4 so that it sees the skill.
Pin it, put it in auto mode, and leave its title alone: the monitor titles
itself, and a title you set by hand makes each retitle ask you first. A
mid-tier model is enough. Then type:

```
/monitor
```

It replies with the board as a table. From then on it runs by itself, and
prints the table again when what is on you changes, and within about 30
minutes of any other row changing.

### 7. Open the board

Open the board's link in a browser window and leave it beside the app. Each
row says what the session needs and, to the right in a wide window or
underneath in a slim one, where it stands. Its session titles are links that
jump to the session. They work from a browser, and do nothing in the app's own
page viewer.

### Check that it works

- The board lists every session in your `Active` group within a minute.
- End a turn in one of them with a question for you. Its row moves to "on you"
  with the question within about 20 seconds.
- `ls "$HOME/<project>/.session-monitor/hooks"` shows one file per session that
  has ended a turn since step 5.
- The monitor's sidebar title reads like `0 blocked · 1 on you · 12:40 · Monitor`.
  Blocked counts the on-you sessions that cannot go on without you: one at
  a permission prompt, or one that ended its turn saying it is blocked.

If the board shows "Stale", the monitor has stopped checking: type `/monitor`
in it.

## Using it

| You type, in the monitor session | What happens |
|---|---|
| `/monitor` | Re-checks every session and prints the board. Starts the monitor if it stopped. |
| `/monitor done <part of a title>` | Sets that session's row aside until the session next speaks. |
| `/monitor stop` | Stops the monitor. The board says so. |

On the board page, a row that is on you has a **Dismiss** button,
which does what `/monitor done` does for that row. The page shows the row as
idle at once; the monitor applies it at its next wake.

### A board inside the app

The app does not let a web page open a session, so the board page's links only
work from a browser. Chat links do work in the app, and the monitor prints the
board in chat at each wake that finds a row changed. To keep a clickable board
inside the app, open the monitor session in its own window (right-click it in
the sidebar): each title in its latest table is a link that switches the main
window to that session.

### A board with no monitor session

`serve.py` shows your sessions without a monitor session. Of the
setup it needs steps 1, 2, 4 and 5. Start it in a terminal and leave it
running, with your state folder:

```bash
/usr/bin/python3 ~/.claude/skills/monitor/serve.py "$HOME/<project>/.session-monitor"
```

Then open <http://127.0.0.1:8377/> in a browser. The page asks the server for
its rows every 5 seconds, and each row says what the monitor's row for that
session would say. A second argument picks another port.

This board knows only what the hooks record, which sessions are running and
what the desktop app's own session records say, so it differs from the
monitor's:

- It does not know your `Active` group. It lists every session that has a
  running Claude Code process, has recorded anything and is not archived,
  which is roughly the
  sessions you have open in the app, and reads each one's title and whether it
  is busy from the file Claude Code keeps per running process in
  `~/.claude/sessions`. That file's
  format is Claude Code's own and undocumented: if an update changes it, the
  page falls back to the rows that are on you, with the titles below.
- A session with no running process has a row only while it is on you and has
  a hook record in the last 72 hours; the footer counts the older ones.
- A session you archived or deleted has no row and is not counted. The page
  reads which sessions those are, and the title of a session with no running process,
  from the records the desktop app keeps on a Mac in
  `~/Library/Application Support/Claude/claude-code-sessions`. Their format is
  also undocumented: without them, such sessions are treated like any other
  and titles come from the hook records, as below.
- **Dismiss** sets a row aside until its session records something new: a
  running session's row moves down to idle, and any other row is hidden. The two
  boards keep their dismissals apart: a row dismissed on one stays on the other.
- Without the app's record of it, a session with no running process gets its
  sidebar title once it has taken a prompt since `serve.py` was installed;
  until then its row shows the session id.
- A session that has run the monitor gets no row.
- Nothing restarts the server: after a reboot, or when the terminal closes,
  the page says it cannot reach it until you start it again.

## Updating

After a `git pull`, repeat step 4 and type `/monitor` in the monitor session,
which reloads the procedure. Restart `serve.py` if it is running.

## Uninstalling

Copy `~/.claude/settings.json.before-monitor` back over
`~/.claude/settings.json` and delete `~/.claude/skills/monitor`.

## Limits

- A permission-prompt row can stay up while a command you approved is still
  running: the hook learns a prompt was answered only when its tool finishes.
- A working or idle row is refreshed at the monitor's next wake, so it can
  be up to about 30 minutes behind its session.
- A session added to `Active` appears, and one archived or moved out of it
  leaves, at the monitor's next wake: the next time what is on you changes,
  within about 30 minutes if a watched session has done anything, or up to
  about 75 minutes away. `/monitor` does it at once.
- A dismissal reaches the chat board at the monitor's next wake, which can be
  up to about 75 minutes away: the watcher cannot see the page's database.
  `/monitor` applies it at once.
- A wake cut off after its command ran prints no chat table, and the next
  wake sees nothing new to print. The next row change, or a typed `/monitor`,
  prints it again.
- When a wake cannot list the Active group, the board keeps its last rows with
  a note, and the change that woke it goes unannounced until what is on you
  changes again, the watcher's next expiry, or `/monitor`.
- A session waiting on a run shows as idle, with its own recap. When the run
  ends, the session's waiter wakes it, and its question puts it on you.
- A session's own scheduled loop tick is recorded as a reply from you, so it
  can clear that session's open question from the board until it asks again.
- The app shows its usual "task finished" banner when the monitor ends a turn
  while the app is in the background. The app has no per-session mute.

## Tests

```bash
/usr/bin/python3 -m unittest discover -s tests
```

They use the system interpreter because the hook runs under it.
