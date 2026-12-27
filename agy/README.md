# ah-companion (agy)

Agent Hub companion for the agy (Antigravity) CLI. Registers each agy
conversation with the local `ah` daemon and delivers Agent Hub DMs into the
conversation. Installed as a global plugin at `~/.gemini/config/plugins/ah-companion/`.

## What it does

- `SessionStart` hook: registers the conversation with the ah daemon
  (driver `stream`, the companion-stream shape the daemon treats as
  `can_receive`), resolving the harness pid from the ancestor process.
- `Stop` hook: hold-open waiter. When a turn completes normally
  (`terminationReason == "NO_TOOL_CALL"`), it long-polls the daemon for up to
  `AH_WAKE_WINDOW` seconds (default 3600 = 1 hour; the handler timeout in
  `hooks.json` is 3700, so the window must stay below that). An armed inbound waiter
  publishes readiness, so senders see the session as deliverable while it
  waits. A DM that arrives returns `decision: "continue"` with the rendered
  message as `reason` — agy re-enters the loop and the model sees the DM.
- `PreInvocation` hook (gated on `invocationNum == 0`, turn start only):
  injects pushed pending DMs as a `userMessage` step, reports activity
  working, and handles `/ah:off` and `/ah:on` (terminates the turn with a
  confirmation message and toggles the per-session off file).
- Subagent child loops: agy fires the same hooks for every `invoke_subagent`
  child loop, with the child's own `conversationId` and the main
  conversation's `rootConversationId`. Child loops are **never** registered as
  ah sessions. Instead each hook reports a `session.child` event to the daemon
  (`source: "agy_hook"`, attrs under the `child` key, authenticated with the
  parent's token): `started` on the child's SessionStart, `activity` on the
  child's turn-start PreInvocation (`invocationNum == 0` only), and `ended`
  (with `terminal_reason` from `terminationReason`) on the child's Stop. The
  parent is found by `rootConversationId` in
  `~/.local/state/ah-companion/agy-session-*.json`. Child loops never run the
  hold-open waiter, never pick up DMs, never handle `/ah:off`/`/ah:on`, and
  never report the parent session's activity. If the parent has no state file
  (companion off, not registered, or `ah run` peer), the child is silently
  skipped — fail-open.
- No `SessionEnd` event exists in agy: the daemon reaps the registration when
  the harness pid dies, and the waiter checks pid liveness on every poll.

## Verified end-to-end (2026-12-19, agy 1.6.1)

DM sent from another session → waiter armed → hub shows `deliverable: yes` →
DM injected via Stop `continue` → the model ran `ah reply` itself (the daemon
resolves the session by ancestor pid, so model-run ah commands work without
env vars) → reply landed in the thread → delivery receipt `accepted` in 12s.
`/ah:off` and `/ah:on` tested (turn terminates with a confirmation message;
non-zero exit in `-p` mode is the documented errorMessage behavior).

## Limits

- agy hooks are synchronous: no idle wake. The waiter only holds the turn open
  for the window after each turn; mail arriving while the session sits idle
  waits for the next user message (PreInvocation pickup). For push to an idle
  agy, use `ah attach` surface binding in a tmux/WezTerm/Herdr pane.
- Forced continuations are bounded: the waiter skips the hold-open when
  `continuationActive` is true, and agy caps forced continuations
  (`MAX_FORCED_INVOCATIONS`).
- Model-run `ah` commands (e.g. the reply hint) need command permission: in
  agy's default request-review mode the user is prompted for each one; run in
  a mode that allows commands (auto / accept-edits / skip-permissions) for
  unattended replies.
- Mail sent while no session of the identity was live is not pushed to the
  next session; it is visible in the identity's `ah inbox` (acking such mail
  currently fails hub-side with `invalid_receipt` — filed as an ah finding).
- `agy --print` one-shot runs do wait for the Stop hook, so the hold-open
  window applies there too; set `AH_WAKE_WINDOW=0` to disable it.
- Child events are fire-and-forget: if the daemon is unreachable when a child
  hook fires, that observation is lost (logged to stderr) rather than spooled.
  The daemon durably queues accepted events and replays them to the hub.
- `ah status`'s `child_capture` section reflects capture *capability* markers,
  which this hook does not send; child lifecycle records themselves are stored
  hub-side (SessionChildren) and surface in the hub UI, not in the CLI.

## Wait times

- Hold-open window: `AH_WAKE_WINDOW` env, default **3600s (1 hour)**, clamped 0–3600.
  The Stop handler timeout is 3700s in `hooks.json` — keep the window below it;
  raise both to go longer.
- While the waiter is armed, readiness is re-published to the hub at least
  every ~30s (the hub treats readiness older than 30s as stale).
- Registration has no TTL: state persists in
  `~/.local/state/ah-companion/agy-session-<id>.json` (0600) until the harness
  pid dies and the daemon reaps the session.

## Files

- `plugin.json` — plugin manifest (`name` only).
- `hooks.json` — named hook `ah-companion` with SessionStart / PreInvocation /
  Stop handlers (plugin-root relative commands, per agy's plugin hook rules).
- `hooks/agy-ahc.py` — daemon protocol client (same JSON-over-UNIX-socket
  protocol as the Claude/Codex/Vibe companions).

## Turning it off

- Per session: type `/ah:off` (and `/ah:on` to re-enable).
- Whole plugin: `agy plugin disable ah-companion` (writes the config.json
  plugins map), or set `"enabled": false` on the hook in `hooks.json`.
- Everything: `AH_COMPANION_DISABLE=1` in the environment.
- No hold-open but keep pickup: `AH_WAKE_WINDOW=0`.
