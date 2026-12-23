#!/usr/bin/env python3
"""Vibe side of the Agent Hub companion.

Talks to the local ah daemon over its UNIX socket with the same JSON protocol
the Claude/Codex companion (ahc.py) uses: session.register, wait,
message.pending, message.ack, session.activity, session.end.

Subcommands (hook payload JSON on stdin where noted):
  session-start   register this Vibe session with the daemon
  pre-agent       /ah:on | /ah:off handling; stop the listener; inject
                  pending DMs as additional_context; report activity working.
                  Inside a subagent (parent_session_id set) it instead
                  reports the child observation to the daemon.
  post-agent      ack handed mail, deliver a pending DM as a retry user
                  message (decision=deny + reason), else report idle. It never waits: Vibe keeps the turn open, and drops
                  the answer on an interrupt, until this hook returns.
  listen          notification turn_completed, which Vibe runs in the
                  background: wait up to AH_WAKE_WINDOW seconds for a DM and
                  type it into the idle session's herdr pane
  child-activity  post_agent inside a subagent: report the child turn
                  observation (activity) attributed to the main session
  child-spawn-pre  pre_tool on the subagent spawn tool: observe only
  child-spawn-post post_tool on the subagent spawn tool: report "started"
                  when the payload names the child, else observe only
  session-end     end the registration

Child reporting: hooks that run inside a subagent carry parent_session_id
(the main session) and session_id (the child's native id) — that pair is the
exact parentage proof, so child events are attributed to the main session's
registration. A subagent turn ending is reported as "activity", never
"ended": turn end does not prove the child stopped. Main-session spawn-tool
hooks (pre_tool/post_tool on agents.spawn) carry no child identity in Vibe
3.2.x (tool_output is only {"type": "success"}), so they observe and log;
they emit an event only if a future payload names the child explicitly.

State: ~/.local/state/ah-companion/vibe-session-<id>.json (0600).
Exit 0 with empty stdout always means "pass through"; failures fail open.
"""

import fcntl
import json
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone

HARNESS = "vibe"
DELIVERY_BUDGET = 8000
HANDED_LIMIT = 100
DEFAULT_WAKE_WINDOW = 3600
CHILD_SOURCE = "vibe_hook"
CHILD_SEEN_LIMIT = 256
WAIT_SECONDS = 300  # one daemon wait; the listener checks the session between waits
PANE_POLL_SECONDS = 2.0
CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def log(msg):
    print("vibe-ahc: %s" % msg, file=sys.stderr)


def config_dir():
    env = os.environ.get("AGENT_HUB_CONFIG_DIR")
    if env:
        return env
    if sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Application Support")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "agent-hub")


def socket_path():
    d = config_dir()
    try:
        with open(os.path.join(d, "config.json"), "r", encoding="utf-8") as f:
            return os.path.join(d, json.load(f).get("socket") or "daemon.sock")
    except Exception:
        return os.path.join(d, "daemon.sock")


def request(payload, timeout=35.0):
    """One JSON request to the daemon; returns the parsed response dict.
    Raises OSError on connect failure; callers treat that as fail-open."""
    path = socket_path()
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(path)
        sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))
        sock.shutdown(socket.SHUT_WR)
        chunks = []
        while True:
            try:
                data = sock.recv(65536)
            except socket.timeout:
                break
            if not data:
                break
            chunks.append(data)
        raw = b"".join(chunks).decode("utf-8", "replace").strip()
        if not raw:
            return {"error": "empty response"}
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            obj, _ = json.JSONDecoder().raw_decode(raw)
            return obj
    finally:
        sock.close()


def state_dir():
    base = os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"),
        "ah-companion",
    )
    os.makedirs(base, mode=0o700, exist_ok=True)
    os.chmod(base, 0o700)
    return base


def safe_id(session_id):
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in session_id)


def state_file(session_id):
    return os.path.join(state_dir(), "vibe-session-%s.json" % safe_id(session_id))


def off_file(session_id):
    return os.path.join(state_dir(), "vibe-session-%s.off" % safe_id(session_id))


def atomic_json(path, data):
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def load_state(session_id):
    try:
        with open(state_file(session_id), "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(session_id, data):
    atomic_json(state_file(session_id), data)


def is_off(session_id):
    return os.path.exists(off_file(session_id))


def set_off(session_id, off):
    path = off_file(session_id)
    if off:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.close(fd)
    else:
        try:
            os.remove(path)
        except OSError:
            pass


def disabled():
    return os.environ.get("AH_COMPANION_DISABLE") == "1"


def read_payload():
    try:
        data = json.load(sys.stdin)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def ps_command(pid):
    try:
        with os.popen("ps -o command= -p %d 2>/dev/null" % pid) as p:
            return p.read().strip()
    except Exception:
        return ""


def ps_ppid(pid):
    try:
        with os.popen("ps -o ppid= -p %d 2>/dev/null" % pid) as p:
            return int((p.read().strip() or "0"))
    except ValueError:
        return 0


def resolve_harness_pid():
    """Nearest ancestor whose command starts with the vibe binary; the session
    must live as long as the harness process, not this short-lived hook.
    Nearest, not topmost: a vibe run launched from inside another vibe
    session must register with its own process, and the hook's own command
    line (which names this script) must not match."""
    pid = os.getppid()
    for _ in range(12):
        if pid <= 1:
            break
        cmd = ps_command(pid)
        if not cmd:
            break
        first = cmd.split(" ")[0]
        if first == HARNESS or first.endswith("/" + HARNESS):
            return pid
        ppid = ps_ppid(pid)
        if ppid <= 1:
            break
        pid = ppid
    return os.getppid()


def harness_alive(pid):
    if not pid:
        return True
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return True


def slug_base(cwd):
    base = os.path.basename(cwd.rstrip("/")) or "session"
    out = []
    for ch in base.lower():
        out.append(ch if (ch.isalnum() or ch == "-") else "-")
    slug = "".join(out).strip("-")[:24] or "session"
    return "%s-%s" % (HARNESS, slug)


def register(session_id, cwd):
    """Register with the daemon; returns the state dict or None."""
    native_id = session_id
    try:
        uuid.UUID(session_id)
        reg_id = session_id
    except (ValueError, AttributeError, TypeError):
        reg_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "%s:%s" % (HARNESS, session_id)))
    saved = load_state(native_id)
    token = saved.get("token") or secrets.token_urlsafe(32)
    slug = saved.get("slug") or slug_base(cwd)
    harness_pid = resolve_harness_pid()
    registration = {
        "type": "session.register",
        "session_id": reg_id,
        "agent_slug": slug,
        "pid": harness_pid,
        "token": token,
        "harness": HARNESS,
        "driver": "stream",
        "cwd": cwd,
        "project": os.path.basename(cwd.rstrip("/")) or "",
        "activity": "idle",
        "owner_ref": "%s:%s" % (HARNESS, native_id),
    }
    try:
        resp = request(registration, timeout=5)
    except OSError as e:
        log("register: daemon unreachable: %s" % e)
        return None
    if resp.get("error_code") == "identity_unavailable":
        try:
            resp = request(dict(registration, auto_name=True), timeout=5)
        except OSError:
            return None
    if not resp.get("ok"):
        log("register refused: %s" % json.dumps(resp)[:300])
        return None
    state = {
        "token": token,
        "slug": resp.get("agent_slug") or slug,
        "session_id": reg_id,
        "native_session_id": native_id,
        "harness": HARNESS,
        "harness_pid": harness_pid,
        "cwd": cwd,
        "registered_at": time.time(),
    }
    save_state(native_id, state)
    return state


def report_activity(state, activity):
    token = state.get("token")
    if not token:
        return
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(0.5)
        try:
            sock.connect(socket_path())
            sock.sendall((json.dumps({
                "type": "session.activity",
                "token": token,
                "activity": activity,
            }) + "\n").encode("utf-8"))
        finally:
            sock.close()
    except OSError:
        pass


def utc_rfc3339():
    """UTC timestamp the daemon/hub accept (RFC3339 with numeric zone)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def children_seen_path(session_id):
    return state_file(session_id) + ".children"


def child_first_sight(parent_id, child_id):
    """Record child_id under the parent; True when this is the first sight.

    Bounded list under a file lock, same pattern as the handed-mail ids.
    """
    path = children_seen_path(parent_id)
    with open(path, "a+", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        try:
            ids = json.loads(f.read() or "[]")
        except ValueError:
            ids = []
        if child_id in ids:
            return False
        ids = (ids + [child_id])[-CHILD_SEEN_LIMIT:]
        f.seek(0)
        f.truncate()
        json.dump(ids, f)
        return True


def child_capability_path(session_id):
    return state_file(session_id) + ".childcap"


def send_child_event(state, attrs):
    """One session.child request to the daemon; True when accepted.

    The daemon takes the event attributes under the "child" key and
    authenticates the token against the live parent session named by
    attrs["parent_session_id"] (the ah session id, not the native id).
    """
    token = state.get("token")
    if not token or not attrs.get("parent_session_id"):
        return False
    try:
        resp = request({"type": "session.child", "token": token, "child": attrs},
                       timeout=4)
    except OSError:
        return False
    if not resp.get("ok"):
        log("child event refused: %s" % json.dumps(resp)[:200])
        return False
    return True


def mark_child_capability(state, parent_native):
    """Declare capture readiness once per parent session, after the first
    accepted lifecycle event (mirrors the capability events other
    companions send; drives ah status child_capture readiness)."""
    path = child_capability_path(parent_native)
    if os.path.exists(path):
        return
    attrs = {
        "event_id": uuid.uuid4().hex,
        "parent_session_id": state.get("session_id") or "",
        "source": CHILD_SOURCE,
        "kind": "capability",
        "observed_at": utc_rfc3339(),
        "capability": {
            "readiness": "ready",
            "lifecycle": True,
            "activity": True,
            "reason": "Vibe subagent lifecycle hooks observed",
        },
    }
    if send_child_event(state, attrs):
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            os.close(fd)
        except OSError:
            pass


def report_child(payload):
    """Report a subagent-context hook payload as a session.child event of
    the main session. parent_session_id is the main session, session_id the
    child's native id — the exact parentage proof. First sight of a child is
    "started", later observations are "activity"; a subagent turn ending is
    never reported as "ended" (turn end does not prove the child stopped).
    """
    parent_native = payload.get("parent_session_id") or ""
    child_native = payload.get("session_id") or ""
    if not parent_native or not child_native or parent_native == child_native:
        return 0
    if disabled():
        return 0
    state = load_state(parent_native)
    if not state.get("token") or state.get("ended_at"):
        return 0
    if not state.get("session_id"):
        return 0
    kind = "started" if child_first_sight(parent_native, child_native) else "activity"
    attrs = {
        "event_id": uuid.uuid4().hex,
        "parent_session_id": state["session_id"],
        "source": CHILD_SOURCE,
        "execution_key": child_native,
        "native_child_id": child_native,
        "kind": kind,
        "observed_at": utc_rfc3339(),
    }
    if send_child_event(state, attrs):
        log("child %s %s for %s" % (kind, child_native, parent_native))
        mark_child_capability(state, parent_native)
    return 0


def spawn_child_id(payload):
    """Child native id named explicitly by a spawn-tool payload, if any.

    Vibe 3.2.x post_tool on agents.spawn returns only {"type": "success"}
    with no child identity, so this usually finds nothing; it lights up
    automatically if a payload ever names the child under a known key.
    Never derived or guessed from names, prompts or timing.
    """
    out = payload.get("tool_output")
    if not isinstance(out, dict):
        return ""
    for key in ("child_session_id", "childSessionId"):
        value = out.get(key)
        if isinstance(value, str) and value:
            return value
    meta = out.get("_meta")
    if isinstance(meta, dict):
        sub = meta.get("mistral.vibe.subagent")
        if isinstance(sub, dict):
            value = sub.get("childSessionId") or sub.get("child_session_id")
            if isinstance(value, str) and value:
                return value
    return ""


def render_message(message, limit=DELIVERY_BUDGET):
    mid = message.get("id") or ""
    parts = ["From %s via Agent Hub" % (message.get("sender_id") or message.get("from") or "ah")]
    if message.get("room"):
        parts.append("room %s" % message["room"])
    root = message.get("thread_root_id")
    if root and root != mid:
        parts.append("thread %s" % root)
    if mid:
        parts += ["id %s" % mid, 'reply: ah reply --reply-to %s "<text>"' % mid]
    text = "[" + "; ".join(parts) + "]\n" + (message.get("body") or "")
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    note = "\n[message cut at %d bytes]" % limit
    return data[: limit - len(note.encode("utf-8"))].decode("utf-8", "ignore") + note


def handed_path(session_id):
    return state_file(session_id) + ".handed"


def handed(session_id, change):
    """Run change(ids) -> new ids under the handed-file lock."""
    path = handed_path(session_id)
    with open(path, "a+", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        try:
            ids = json.loads(f.read() or "[]")
        except ValueError:
            ids = []
        ids = change(ids)[-HANDED_LIMIT:]
        f.seek(0)
        f.truncate()
        json.dump(ids, f)
        return ids


def hand_over(session_id, message_id):
    before = []

    def add(ids):
        before.extend(ids)
        return ids if message_id in ids else ids + [message_id]

    handed(session_id, add)
    return message_id not in before


def ack_handed(session_id, state):
    """Ack messages earlier hooks handed over: this hook runs, so the harness
    consumed that output. Returns the still-unacked ids."""
    token = state.get("token", "")

    def run(ids):
        unacked = []
        for mid in ids:
            try:
                ok = request({"type": "message.ack", "token": token, "message_id": mid},
                             timeout=5).get("ok")
            except OSError:
                ok = False
            if not ok:
                unacked.append(mid)
        return unacked

    return handed(session_id, run)


def fetch_pending(state, exclude_ids):
    try:
        pending = request({"type": "message.pending", "token": state.get("token", "")}, timeout=10)
    except OSError:
        return []
    out = []
    for m in pending.get("messages") or []:
        if isinstance(m, dict) and m.get("id") and m.get("body") is not None and m["id"] not in exclude_ids:
            out.append(m)
    return out


def emit(obj):
    sys.stdout.write(json.dumps(obj))
    sys.stdout.flush()


def wake_window():
    try:
        value = float(os.environ.get("AH_WAKE_WINDOW") or DEFAULT_WAKE_WINDOW)
    except ValueError:
        value = DEFAULT_WAKE_WINDOW
    return max(0.0, min(value, 3600.0))  # the ah-listen timeout in hooks.toml must stay above this


def listener_path(session_id):
    return state_file(session_id) + ".waiter"


def stop_listener(session_id):
    """End this session's listener, if one runs. The lock proves that the
    recorded pid is the listener and not a process that reused its number."""
    try:
        f = open(listener_path(session_id), "r", encoding="utf-8")
    except OSError:
        return
    with f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            try:
                os.kill(int(f.read()), signal.SIGTERM)
            except (ValueError, OSError):
                pass


def herdr(*args):
    """Output of one herdr command, or None when it failed."""
    try:
        done = subprocess.run([os.environ["HERDR_BIN_PATH"], *args], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=10)
    except (KeyError, OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def input_is_free(screen):
    """True when Vibe's screen shows no running turn and an empty input box: a
    lone ">" between two rules. An open question or approval replaces the box."""
    lines = [line.strip() for line in screen.splitlines()]
    rules = [i for i, line in enumerate(lines) if line.startswith("\u2500\u2500\u2500\u2500")]
    if len(rules) < 2 or "to interrupt)" in screen:
        return False
    return [line for line in lines[rules[-2] + 1:rules[-1]] if line] == [">"]


def pane_is_free(pane, harness_pid):
    """True when text typed into the pane reaches this session's empty input
    box. A vibe that is not its terminal's foreground job (suspended, or run
    by another agent in that agent's pane) does not own the pane's input."""
    try:
        with os.popen("ps -o stat= -p %d 2>/dev/null" % int(harness_pid)) as p:
            if "+" not in p.read():
                return False
    except (TypeError, ValueError):
        return False
    screen = herdr("pane", "read", pane, "--source", "visible")
    return screen is not None and input_is_free(screen)


def type_message(pane, text):
    """Paste text into the pane as one block, without control characters that
    could end the paste early, and submit it."""
    paste = "\x1b[200~" + CONTROL_CHARS.sub("", text) + "\x1b[201~"
    if herdr("pane", "send-text", pane, paste) is None:
        return False
    time.sleep(0.3)
    return herdr("pane", "send-keys", pane, "enter") is not None


def cmd_session_start():
    if disabled():
        return 0
    payload = read_payload()
    session_id = payload.get("session_id") or ""
    cwd = payload.get("cwd") or os.getcwd()
    if not session_id:
        return 0
    if is_off(session_id):
        return 0
    if os.environ.get("AGENT_HUB_RUN_ID"):
        return 0  # ah run sessions register through ah run
    state = register(session_id, cwd)
    if state:
        log("registered as %s" % state.get("slug"))
    return 0


def cmd_pre_agent():
    payload = read_payload()
    session_id = payload.get("session_id") or ""
    if not session_id:
        return 0
    if payload.get("parent_session_id"):
        return report_child(payload)  # subagent turn start: report the child
    if disabled():
        return 0
    stop_listener(session_id)  # this turn's own hooks deliver from here on
    prompt = (payload.get("prompt") or "").strip()
    cwd = payload.get("cwd") or os.getcwd()

    if prompt == "/ah:off" or prompt.startswith("/ah:off "):
        set_off(session_id, True)
        emit({"decision": "deny", "reason": "Agent Hub companion off for this session; DMs wait in ah inbox."})
        return 0
    if prompt == "/ah:on" or prompt.startswith("/ah:on "):
        set_off(session_id, False)
        state = load_state(session_id)
        if not state.get("token"):
            state = register(session_id, cwd)
        slug = (state or {}).get("slug") or "?"
        emit({"decision": "deny", "reason": "Agent Hub companion on; registered as %s." % slug})
        return 0
    if is_off(session_id):
        return 0

    state = load_state(session_id)
    if not state.get("token"):
        state = register(session_id, cwd)
        if not state:
            return 0
    report_activity(state, "working")
    unacked = ack_handed(session_id, state)
    messages = fetch_pending(state, unacked)
    if not messages:
        return 0
    shown, new_ids, used = [], [], 0
    for m in messages:
        text = render_message(m, DELIVERY_BUDGET if not shown else sys.maxsize)
        size = len(text.encode("utf-8")) + 2
        if shown and used + size > DELIVERY_BUDGET:
            break
        shown.append(text)
        new_ids.append(m["id"])
        used += size
    if shown:
        handed(session_id, lambda ids: ids + new_ids)
        left = len(messages) - len(shown)
        if left:
            shown.append("[%d more Agent Hub message(s) pending]" % left)
        emit({"hook_specific_output": {"additional_context": "\n\n".join(shown)}})
    return 0


def cmd_post_agent():
    payload = read_payload()
    session_id = payload.get("session_id") or ""
    if not session_id or payload.get("parent_session_id"):
        return 0
    if disabled() or is_off(session_id):
        return 0
    state = load_state(session_id)
    if not state.get("token") or state.get("ended_at"):
        return 0
    unacked = ack_handed(session_id, state)
    messages = fetch_pending(state, unacked)
    if messages:
        m = messages[0]
        hand_over(session_id, m["id"])
        report_activity(state, "working")
        emit({"decision": "deny", "reason": render_message(m)})
        return 0
    report_activity(state, "idle")
    return 0


def cmd_listen():
    payload = read_payload()
    session_id = payload.get("session_id") or ""
    pane = os.environ.get("HERDR_PANE_ID")
    if not session_id or payload.get("parent_session_id") or not pane or disabled():
        return 0
    if os.environ.get("AGENT_HUB_RUN_ID"):
        return 0  # ah run delivers to its own sessions
    # Vibe shows a hook that dies from a signal as failed.
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
    state_dir()
    with open(listener_path(session_id), "a+", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return 0  # one listener per session
        lock.truncate(0)
        lock.write(str(os.getpid()))
        lock.flush()
        listen(session_id, pane)
    return 0


def listen(session_id, pane):
    """Wait for one DM and type it into the pane. The next turn's pre_agent
    acks it, and the end of that turn starts the next listener."""
    deadline = time.monotonic() + wake_window()
    backoff = 2.0
    message = None
    while True:
        remaining = deadline - time.monotonic()
        state = load_state(session_id)
        if (remaining <= 0 or not state.get("token") or state.get("ended_at")
                or is_off(session_id) or not harness_alive(state.get("harness_pid"))):
            return
        if message is not None:
            # Unhanded until the input box is free, so that a prompt the user
            # sends first carries the message instead (pre_agent).
            if not pane_is_free(pane, state.get("harness_pid")):
                time.sleep(min(PANE_POLL_SECONDS, remaining))
                continue
            if not hand_over(session_id, message["id"]):
                message = None  # delivered before, its ack is still open
                time.sleep(PANE_POLL_SECONDS)
                continue
            if not type_message(pane, render_message(message)):
                log("could not type message %s into pane %s" % (message["id"], pane))
                handed(session_id, lambda ids: [i for i in ids if i != message["id"]])
            return
        wait = min(remaining, WAIT_SECONDS)
        try:
            resp = request({"type": "wait", "token": state["token"], "timeout_ms": int(wait * 1000)},
                           timeout=wait + 20)
        except OSError:
            resp = {"error": "daemon unreachable"}
        if resp.get("status") == "message" and (resp.get("message") or {}).get("id"):
            message = resp["message"]
        elif resp.get("status") == "timeout":
            backoff = 2.0
        else:
            # Hub down or daemon restarting: retry instead of going deaf.
            time.sleep(min(backoff, remaining))
            backoff = min(backoff * 2, 30.0)


def cmd_child_activity():
    """post_agent hook without the main match: fires on every turn end.
    Main-agent turns exit at once (the match="main" hook owns them);
    subagent turns report the child observation as activity."""
    payload = read_payload()
    if not payload.get("parent_session_id"):
        return 0
    return report_child(payload)


def cmd_child_spawn_pre():
    """pre_tool on the subagent spawn tool, running in the MAIN session
    before the child exists. The payload carries no child identity, so there
    is nothing exact to report yet; observe and log only."""
    payload = read_payload()
    if disabled():
        return 0
    log("spawn pre: tool_call_id=%s name=%s" % (
        payload.get("tool_call_id") or "?",
        (payload.get("tool_input") or {}).get("name") or "?"))
    return 0


def cmd_child_spawn_post():
    """post_tool on the subagent spawn tool, running in the MAIN session.
    Vibe 3.2.x tool_output is only {"type": "success"} with no child id, so
    usually this only logs; if a payload names the child explicitly, report
    "started" attributed to this (main) session's registration."""
    payload = read_payload()
    if disabled():
        return 0
    session_id = payload.get("session_id") or ""
    child_native = spawn_child_id(payload)
    status = payload.get("tool_status") or "?"
    if not session_id or payload.get("parent_session_id"):
        return 0  # main-session spawn tool only
    if not child_native:
        log("spawn post: status=%s tool_call_id=%s (no child id in payload)"
            % (status, payload.get("tool_call_id") or "?"))
        return 0
    if status != "success":
        log("spawn post: status=%s, no child started" % status)
        return 0
    state = load_state(session_id)
    if not state.get("token") or state.get("ended_at") or not state.get("session_id"):
        return 0
    if not child_first_sight(session_id, child_native):
        return 0
    attrs = {
        "event_id": uuid.uuid4().hex,
        "parent_session_id": state["session_id"],
        "source": CHILD_SOURCE,
        "execution_key": child_native,
        "native_child_id": child_native,
        "kind": "started",
        "observed_at": utc_rfc3339(),
    }
    name = (payload.get("tool_input") or {}).get("name")
    if isinstance(name, str) and name:
        attrs["label"] = name[:200]
    if send_child_event(state, attrs):
        log("child started %s for %s" % (child_native, session_id))
        mark_child_capability(state, session_id)
    return 0


def cmd_session_end():
    payload = read_payload()
    session_id = payload.get("session_id") or ""
    if not session_id:
        return 0
    stop_listener(session_id)
    state = load_state(session_id)
    token = state.get("token")
    if not token:
        return 0
    state["ended_at"] = time.time()
    save_state(session_id, state)
    try:
        request({"type": "session.end", "session_id": state.get("session_id", session_id),
                 "token": token}, timeout=2)
    except OSError:
        pass
    return 0


def main():
    if len(sys.argv) < 2:
        return 0
    cmd = sys.argv[1]
    try:
        if cmd == "session-start":
            return cmd_session_start()
        if cmd == "pre-agent":
            return cmd_pre_agent()
        if cmd == "post-agent":
            return cmd_post_agent()
        if cmd == "listen":
            return cmd_listen()
        if cmd == "child-activity":
            return cmd_child_activity()
        if cmd == "child-spawn-pre":
            return cmd_child_spawn_pre()
        if cmd == "child-spawn-post":
            return cmd_child_spawn_post()
        if cmd == "session-end":
            return cmd_session_end()
    except Exception as e:  # fail open: never break the harness turn
        log("error in %s: %r" % (cmd, e))
    return 0


if __name__ == "__main__":
    sys.exit(main())
