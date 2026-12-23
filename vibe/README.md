# ah-companion (Vibe)

Agent Hub companion for Mistral Vibe. Registers each Vibe session with the
local `ah` daemon and delivers Agent Hub DMs into the conversation.

## What it does

- `session_start` hook: registers the session with the ah daemon
  (driver `stream`, the companion-stream shape the daemon treats as
  `can_receive`), resolving the harness pid from the ancestor process.
- `post_agent` hook (main agent): hold-open waiter. After each turn it
  long-polls the daemon for up to `AH_WAKE_WINDOW` seconds (default 3600 = 1 hour;
  must stay below the hook timeout of 3700s in `ai.mistral.vibe/hooks.toml`).
  An armed inbound waiter publishes readiness, so senders see the session as
  deliverable while it waits. Activity reports `idle` while listening and
  `working` only when a DM arrives. A DM that arrives is injected as a retry
  user message (`decision: deny` + `reason`), which Vibe marks `vibe.injected`.
- `pre_agent` hook: injects pushed pending DMs as `additional_context` on the
  next user message, reports activity, and handles `/ah:off` and `/ah:on`
  (blocks the message, toggles the per-session off file, confirms in the UI).
- `session_end` hook: ends the registration.
- Subagent lifecycle reporting (`session.child` events to the daemon,
  attributed to the main session's registration):
  - `pre_agent` inside a subagent (payload `parent_session_id` set) reports
    the child: `started` on first sight of the child's native session id,
    `activity` on later turns. The payload pair (`parent_session_id` = main
    session, `session_id` = child native id) is the exact parentage proof.
  - A second `post_agent` hook (no `main` match) reports subagent turn ends
    as `activity`. Turn end is not a proven child stop, so `ended` is never
    sent (Vibe fires no session_end for subagents).
  - `pre_tool`/`post_tool` on `agents.spawn` (main session) observe and log
    the spawn. Vibe 3.2.x spawn payloads carry no child identity
    (`tool_output` is only `{"type": "success"}`), so they emit nothing
    unless a payload explicitly names the child; identity comes from the
    subagent-context hooks above.
  - After the first accepted lifecycle event, one `capability` event
    (`readiness: ready`, lifecycle/activity flags) is sent per parent
    session, which drives `ah status` `child_capture` readiness.

## Limits (v1)

- Vibe has no async-rewake hook equivalent (unlike Claude Code's
  `asyncRewake`), so the waiter only holds the turn open for the configured
  window after each turn. Mail arriving while the session sits idle waits for
  the next user message.
- Mail sent while no session of the identity was live is not pushed to the
  next session (`message.pending` is empty); it is visible in the identity's
  `ah inbox`. Acking such mail currently fails hub-side with
  `invalid_receipt` (filed as an ah finding, 2026-12-19).
- `post_agent` shares Vibe's 3-retry-per-turn budget with `post_llm`.
- `vibe -p` one-shot runs exit after the final answer without waiting for
  `post_agent` hooks, so the hold-open window only applies to interactive
  sessions.
- Child events are fire-and-forget: if the daemon is unreachable the
  observation is lost (fail-open); there is no local spool/replay yet.
- Child identity is the Vibe child session id (`child-...`), used as both
  `execution_key` and `native_child_id`; one ah child record per child
  session. Nested subagents (child of a child) are not reported — only
  children of registered main sessions are.

## Wait times

- Hold-open window: `AH_WAKE_WINDOW` env, default **3600s (1 hour)**, clamped 0-3600.
  The post_agent hook timeout is 3700s in `ai.mistral.vibe/hooks.toml` — keep the
  window below it; raise both to go longer. While the waiter is armed, readiness
  is re-published to the hub at least every ~30s.
- Registration has no TTL: state persists in `~/.local/state/ah-companion/` until
  `session_end`; the daemon reaps sessions whose harness pid dies.

## Files

- `plugin.json` — Agent Plugins 1.0 manifest with the `ai.mistral.vibe` extension.
- `ai.mistral.vibe/hooks.toml` — hook wiring.
- `hooks/vibe-ahc.py` — daemon protocol client (same JSON-over-UNIX-socket
  protocol as the Claude/Codex companion `ahc.py`).

State: `~/.local/state/ah-companion/vibe-session-<id>.json` (0600), off flag
`vibe-session-<id>.off`, seen-children list `vibe-session-<id>.json.children`,
capability-sent marker `vibe-session-<id>.json.childcap`. Disable everything
with `AH_COMPANION_DISABLE=1`.
Disable the plugin with `disabled_plugins = ["ah-companion"]` in config.toml.
