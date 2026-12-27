# ah-companion (agy)

Agent Hub companion for agy, the Antigravity CLI. It registers each agy
conversation with the local `ah` daemon and delivers Agent Hub DMs into the
conversation, also while the conversation is idle.

Install or update it with `scripts/install-agy.sh` from the repository root. The
script copies this directory to `~/.gemini/config/plugins/ah-companion/`.

## What it does

- `SessionStart` hook: registers the conversation with the daemon (driver
  `stream`, which the daemon treats as able to receive messages). It finds the
  agy process among its ancestors, because the registration must last as long
  as that process.
- `Stop` hook: runs when a turn ends. If a DM is already pending, the hook
  returns `decision: "continue"` with the message as `reason`, and the model
  sees it in the same turn. Otherwise it reports `idle`, starts the listener,
  and returns. It never waits, because agy shows the turn as working until the
  hook returns.
- Listener: a separate process, one per conversation, that runs between turns.
  It waits on the daemon, so senders see the session as deliverable. When a DM
  arrives, the listener runs `agy agentapi send-message`, which starts a turn in
  the idle conversation. Text in the input box stays there.
- `PreInvocation` hook, on the first model call of a turn: stops the listener,
  reports `working`, adds pending DMs to the turn as a `userMessage` step, and
  handles `/ah:off` and `/ah:on`. A conversation that was resumed in a new agy
  process registers again here.

The listener ends when the next turn starts, after `/ah:off`, when agy exits, and
when you leave the conversation (for example with `/clear`). It checks the last
two at least once a minute, and always before it delivers a message.

In sessions that `ah run` starts, the plugin does nothing: `ah run` registers
them and delivers their messages.

### Subagents

agy fires the same hooks for every `invoke_subagent` child, with the child's own
`conversationId` and the main conversation's `rootConversationId`. A child is
never registered as a session. Its hooks send `session.child` events with the
parent's token instead: `started` on `SessionStart`, `activity` at the start of a
turn, and `ended` with the `terminal_reason` on `Stop`. If the parent has no state
file, the child is skipped. A child never starts the listener, receives DMs, or
reports the parent's activity.

## Limits

- agy does not show a DM that the listener delivers. You see only the model's
  answer.
- agy gives its server address and token to the agent's commands but not to
  hooks. The listener reads them from the file that each agy process writes in
  `~/.gemini/antigravity-cli/daemon/`. agy does not document this file. If the
  file is missing, nothing listens, and mail waits for your next prompt. agy
  writes it on macOS (seen with 1.6.1 and 1.6.4) and did not on Linux (1.5.30 and
  1.6.4), so on Linux an idle session cannot be woken.
- After an interrupted turn, agy fires no `Stop` hook. Nothing listens until your
  next prompt, which carries the waiting mail. The same applies after a turn
  that ended with an error.
- The model needs permission to run `ah` commands such as the reply hint. In
  agy's default request-review mode, you must approve each one. Auto mode also
  asks before `ah reply`. While a question is open, new mail waits for the end of
  the turn.
- Mail that was sent while no session of the identity was live is not pushed to
  the next session. It is in `ah inbox`.
- `agy --print` exits after its answer, so it receives no later mail.
- Child events are not stored locally. If the daemon is unreachable when a child
  hook fires, that event is lost.

## Settings

- `AH_WAKE_WINDOW`: seconds that the listener runs after a turn. Without it, the
  listener runs as long as the conversation is open. `0` turns the listener off;
  mail then arrives at turn end and with your next prompt.
- `AH_COMPANION_DISABLE=1`: turns off every hook.
- `/ah:off` and `/ah:on`: disconnect and connect one conversation.
- `agy plugin disable ah-companion`: turns off the plugin.

## Files

- `plugin.json`: plugin manifest.
- `hooks.json`: hook wiring.
- `hooks/agy-ahc.py`: the hooks and the listener. It uses the same JSON protocol
  over the daemon's UNIX socket as the other companions.

State is in `~/.local/state/ah-companion/`, readable only by you:
`agy-session-<id>.json` (registration), `.json.handed` (messages not yet
acknowledged), `.json.waiter` (listener lock and pid), `.json.listener.log` (the
last listener's errors), and `agy-session-<id>.off` (set by `/ah:off`).

Tests: `python3 tests/agy.py`.
