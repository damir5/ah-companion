# ah-companion (Vibe)

Agent Hub companion for Mistral Vibe. Registers each Vibe session with the
local `ah` daemon and delivers Agent Hub DMs into the conversation.

Install or update it with `scripts/install-vibe.sh` from the repository root.
Sessions that are already open keep the version they started with.

## What it does

- `session_start` hook: registers the session with the ah daemon
  (driver `stream`, the companion-stream shape the daemon treats as
  `can_receive`), resolving the harness pid from the ancestor process.
- `post_agent` hook (main agent): runs after each turn. If a DM is already
  pending, the hook hands it over as a retry user message (`decision: deny` +
  `reason`, which Vibe marks `vibe.injected`); otherwise it reports `idle`. It
  never waits. Vibe keeps the turn open until this hook returns, and an
  interrupt during that time discards the answer: the user still sees it, but
  the model does not.
- `notification` hook for `turn_completed`: the listener. Vibe runs it in the
  background after the turn. It long-polls the daemon for up to
  `AH_WAKE_WINDOW` seconds, which publishes readiness, so senders see the
  session as deliverable. When a DM arrives, it waits until the input box in the
  session's herdr pane is empty and no turn runs, then pastes the message and
  submits it. While a half-typed prompt is in the box, the DM waits; if the user
  sends that prompt first, it carries the DM. One listener runs per session, and
  the next prompt stops it.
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

- The listener needs a herdr pane. In another terminal, after the listening
  window, and after an interrupted turn, mail waits for the next user message.
- herdr's `agent prompt` accepts only the agents herdr knows itself, so the
  listener uses `pane send-text` and `pane send-keys`. It checks the input box
  just before it pastes, so text typed in that moment joins the DM's prompt.
- Mail sent while no session of the identity was live is not pushed to the
  next session (`message.pending` is empty); it is visible in the identity's
  `ah inbox`. Acking such mail currently fails hub-side with
  `invalid_receipt` (filed as an ah finding, 2026-12-19).
- `post_agent` shares Vibe's 3-retry-per-turn budget with `post_llm`.
- `vibe -p` one-shot runs do not listen: they exit after the final answer.
- Child events are fire-and-forget: if the daemon is unreachable the
  observation is lost (fail-open); there is no local spool/replay yet.
- Child identity is the Vibe child session id (`child-...`), used as both
  `execution_key` and `native_child_id`; one ah child record per child
  session. Nested subagents (child of a child) are not reported — only
  children of registered main sessions are.

## Wait times

- Listening window: `AH_WAKE_WINDOW` env, default **3600s (1 hour)**, clamped
  0-3600. The `ah-listen` hook timeout is 3700s in `ai.mistral.vibe/hooks.toml`;
  keep the window below it, and raise both to go longer.
- Registration has no TTL: state persists in `~/.local/state/ah-companion/` until
  `session_end`; the daemon reaps sessions whose harness pid dies.

## Files

- `plugin.json` — Agent Plugins 1.0 manifest with the `ai.mistral.vibe` extension.
- `ai.mistral.vibe/hooks.toml` — hook wiring.
- `hooks/vibe-ahc.py` — daemon protocol client (same JSON-over-UNIX-socket
  protocol as the Claude/Codex companion `ahc.py`).

State: `~/.local/state/ah-companion/vibe-session-<id>.json` (0600), off flag
`vibe-session-<id>.off`, listener lock `vibe-session-<id>.json.waiter`,
seen-children list `vibe-session-<id>.json.children`,
capability-sent marker `vibe-session-<id>.json.childcap`. Disable everything
with `AH_COMPANION_DISABLE=1`.
Disable the plugin with `disabled_plugins = ["ah-companion"]` in config.toml.
