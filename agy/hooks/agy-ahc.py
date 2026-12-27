#!/usr/bin/env python3
"""agy side of the Agent Hub companion.

Talks to the local ah daemon over its UNIX socket with the same JSON protocol
the Claude/Codex/Vibe companions use: session.register, wait, message.pending,
message.ack, session.activity.

Hook wiring (agy hooks.json, plugin root):
  SessionStart   -> session-start   register this conversation with the daemon
  PreInvocation  -> pre-invocation  stop the listener; /ah:off | /ah:on; inject
                     pushed pending DMs as a userMessage step at turn start
                     (invocationNum == 0); report activity working
  Stop           -> stop            hand over a DM that is already pending
                     (decision "continue" + reason), else report idle and start
                     the listener. It never waits: agy keeps the turn open until
                     this hook returns.

The listener is this script's "listen <conversationId>" command in a process of
its own. It long-polls the daemon between turns, which publishes readiness, so
senders see the session as deliverable. It gives an arriving DM to agy with
"agy agentapi send-message", which starts a turn in the idle conversation. agy
has no SessionEnd event: the daemon reaps the registration when the harness pid
dies, and the listener ends when agy or the conversation is closed.

Subagent child loops: agy fires the same hooks for each invoke_subagent child
loop, with the child's own conversationId and the main conversation's
rootConversationId. Child loops are never registered as ah sessions; instead
each hook reports a session.child event (started / activity / ended) attributed
to the parent session, using the parent's token and ah session id from the
parent's state file. Child loops never start the listener, never pick up
DMs and never report the parent session's activity.

State: ~/.local/state/ah-companion/agy-session-<id>.json (0600); the listener's
last errors: agy-session-<id>.json.listener.log.
Exit 0 with {} stdout always means "pass through"; failures fail open.
"""

import fcntl
import glob
import json
import math
import os
import secrets
import signal
import socket
import subprocess
import sys
import time
import uuid

HARNESS = "agy"
DELIVERY_BUDGET = 8000
HANDED_LIMIT = 100
WAIT_SECONDS = 60  # one daemon wait; the listener checks the session between waits
AGY_DATA = os.path.expanduser("~/.gemini/antigravity-cli")


def log(msg):
    print("agy-ahc: %s" % msg, file=sys.stderr)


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
    return os.path.join(state_dir(), "agy-session-%s.json" % safe_id(session_id))


def off_file(session_id):
    return os.path.join(state_dir(), "agy-session-%s.off" % safe_id(session_id))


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
    """Also in an ah run peer: ah run registers it and delivers its messages."""
    return os.environ.get("AH_COMPANION_DISABLE") == "1" or bool(os.environ.get("AGENT_HUB_RUN_ID"))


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
    """Nearest ancestor whose command starts with the agy binary; the session
    must live as long as the harness process, not this short-lived hook."""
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


def child_root_id(payload):
    """rootConversationId when this hook fires for a subagent child loop
    (child conversationId != the main conversation's rootConversationId)."""
    conv = payload.get("conversationId") or ""
    root = payload.get("rootConversationId") or ""
    if conv and root and conv != root:
        return root
    return ""


def find_parent_state(root_id):
    """State file of the main-loop session that owns a child loop, found by
    the parent's native conversation id (rootConversationId)."""
    state = load_state(root_id)
    if state.get("token"):
        return state
    try:
        names = sorted(os.listdir(state_dir()))
    except OSError:
        return {}
    for name in names:
        if not (name.startswith("agy-session-") and name.endswith(".json")):
            continue
        try:
            with open(os.path.join(state_dir(), name), "r", encoding="utf-8") as f:
                candidate = json.load(f)
        except Exception:
            continue
        if root_id in (candidate.get("native_session_id"), candidate.get("session_id")):
            return candidate if candidate.get("token") else {}
    return {}


def report_child_event(parent, child_id, kind, terminal_reason=None):
    """One session.child observation for a subagent child loop, attributed to
    the parent session (daemon contract: top-level type/token, attrs under
    "child"; kind started|activity|ended requires execution_key and
    native_child_id). Fail-open: logs and returns False on any failure."""
    token = parent.get("token")
    parent_session_id = parent.get("session_id")
    if not token or not parent_session_id or not child_id:
        return False
    if len(child_id) > 128:
        log("child event %s: child conversation id too long; skipped" % kind)
        return False
    attrs = {
        "event_id": str(uuid.uuid4()),
        "parent_session_id": parent_session_id,
        "source": "agy_hook",
        "execution_key": child_id,
        "native_child_id": child_id,
        "kind": kind,
        "observed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    if terminal_reason:
        attrs["terminal_reason"] = str(terminal_reason)[:128]
    try:
        resp = request({"type": "session.child", "token": token, "child": attrs}, timeout=5)
    except OSError as e:
        log("child event %s: daemon unreachable: %s" % (kind, e))
        return False
    if not resp.get("ok"):
        log("child event %s refused: %s" % (kind, json.dumps(resp)[:300]))
        return False
    return True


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
    """Seconds the listener runs: AH_WAKE_WINDOW, else as long as the session."""
    try:
        return max(0.0, float(os.environ["AH_WAKE_WINDOW"]))
    except (KeyError, ValueError):
        return math.inf


def current_state(session_id, cwd):
    """This session's registration. A conversation resumed in a new agy process
    registers again: the daemon dropped it when the old process ended."""
    state = load_state(session_id)
    if state.get("token") and state.get("harness_pid") == resolve_harness_pid():
        return state
    return register(session_id, cwd)


def listener_path(session_id):
    return state_file(session_id) + ".waiter"


def start_listener(session_id):
    """Run the listener in its own process session, without the hook's pipes, so
    that agy does not wait for it."""
    with open(state_file(session_id) + ".listener.log", "w", encoding="utf-8") as errors:
        subprocess.Popen([sys.executable, os.path.abspath(__file__), "listen", session_id],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=errors,
                         start_new_session=True)


def stop_listener(session_id):
    """End this session's listener, if one runs, and wait until it is gone: it
    finishes a delivery it has begun. The lock proves that the recorded pid is
    the listener and not a process that reused its number."""
    try:
        f = open(listener_path(session_id), "r", encoding="utf-8")
    except OSError:
        return
    with f:
        for attempt in range(50):
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except OSError:
                pass
            if attempt == 0:
                try:
                    os.kill(int(f.read()), signal.SIGTERM)
                except (ValueError, OSError):
                    return
            time.sleep(0.1)


def conversation_open(session_id):
    """False when agy closed this conversation (/clear, /resume, exit). agy locks
    presence/<id>.lock while the conversation is open; without that file only
    the harness pid tells."""
    try:
        with open(os.path.join(AGY_DATA, "presence", session_id + ".lock"), "r") as f:
            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except OSError:
        return True


def agy_server(harness_pid):
    """Environment that points agentapi at the server inside this agy process.
    agy gives it to the agent's commands but not to hooks, so it is read from
    the file that each agy process writes about itself."""
    for path in glob.glob(os.path.join(AGY_DATA, "daemon", "*.json")):
        try:
            with open(path, "r", encoding="utf-8") as f:
                server = json.load(f)
            if server["pid"] == harness_pid:
                return {"ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:%d" % server["httpPort"],
                        "ANTIGRAVITY_CSRF_TOKEN": server["csrfToken"]}
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return None


def send_to_conversation(server, session_id, text):
    try:
        done = subprocess.run(["agy", "agentapi", "send-message", "--title=Agent Hub", session_id, text],
                              env=dict(os.environ, **server), stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        log("send-message failed: %s" % type(e).__name__)
        return False
    if done.returncode != 0:
        log("send-message exit %d: %s" % (done.returncode, (done.stdout + done.stderr).strip()[:300]))
    return done.returncode == 0


def cmd_session_start():
    if disabled():
        return 0
    payload = read_payload()
    session_id = payload.get("conversationId") or ""
    cwd = payload.get("cwd") or os.getcwd()
    if not session_id:
        return 0
    root = child_root_id(payload)
    if root:
        # Subagent child loop: never register it as its own ah session.
        # Report it as a child of the main-loop parent session instead.
        if is_off(root):
            emit({})
            return 0
        parent = find_parent_state(root)
        if parent.get("token"):
            report_child_event(parent, session_id, "started")
        else:
            log("session-start: no parent state for root %s; child not reported" % root)
        emit({})
        return 0
    if is_off(session_id):
        return 0
    state = register(session_id, cwd)
    if state:
        log("registered as %s" % state.get("slug"))
    emit({})
    return 0


def cmd_pre_invocation():
    payload = read_payload()
    session_id = payload.get("conversationId") or ""
    if not session_id or disabled():
        emit({})
        return 0
    root = child_root_id(payload)
    if root:
        # Child loop: report child activity at turn start only. No DM pickup,
        # no /ah:off | /ah:on, no parent-session activity.
        if payload.get("invocationNum") != 0:
            emit({})
            return 0
        if is_off(root):
            emit({})
            return 0
        parent = find_parent_state(root)
        if parent.get("token"):
            report_child_event(parent, session_id, "activity")
        emit({})
        return 0
    # PreInvocation fires before every model call; act only at turn start and
    # stay fast on the critical path of follow-up calls.
    if payload.get("invocationNum") != 0:
        emit({})
        return 0
    stop_listener(session_id)  # this turn's own hooks deliver from here on
    cwd = payload.get("cwd") or os.getcwd()
    last_input = (payload.get("lastUserInput") or "").strip()

    if last_input == "/ah:off" or last_input.startswith("/ah:off "):
        set_off(session_id, True)
        emit({"injectSteps": [{"errorMessage": {"userMessage": "Agent Hub companion off for this session; DMs wait in ah inbox."}}],
              "terminationBehavior": "terminate"})
        return 0
    # lastUserInput stays "/ah:on" in a turn that a DM starts right after it.
    dm_turn = not is_off(session_id) and handed(session_id, lambda ids: ids)
    if (last_input == "/ah:on" or last_input.startswith("/ah:on ")) and not dm_turn:
        set_off(session_id, False)
        state = current_state(session_id, cwd)
        slug = (state or {}).get("slug") or "?"
        emit({"injectSteps": [{"errorMessage": {"userMessage": "Agent Hub companion on; registered as %s." % slug}}],
              "terminationBehavior": "terminate"})
        return 0
    if is_off(session_id):
        emit({})
        return 0

    state = current_state(session_id, cwd)
    if not state:
        emit({})
        return 0
    report_activity(state, "working")
    unacked = ack_handed(session_id, state)
    messages = fetch_pending(state, unacked)
    if not messages:
        emit({})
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
        emit({"injectSteps": [{"userMessage": "\n\n".join(shown)}]})
        return 0
    emit({})
    return 0


def cmd_stop():
    payload = read_payload()
    session_id = payload.get("conversationId") or ""
    if not session_id or disabled():
        emit({"decision": "allow"})
        return 0
    root = child_root_id(payload)
    if root:
        # Child loop end: report it and let the turn end. Child loops never
        # start the listener and never touch the parent session's
        # mailbox or activity.
        if not is_off(root):
            parent = find_parent_state(root)
            if parent.get("token"):
                report_child_event(parent, session_id, "ended",
                                   terminal_reason=payload.get("terminationReason"))
        emit({"decision": "allow"})
        return 0
    state = load_state(session_id)
    if is_off(session_id) or not state.get("token") or state.get("ended_at"):
        emit({"decision": "allow"})
        return 0
    if not harness_alive(state.get("harness_pid")):
        emit({"decision": "allow"})
        return 0

    reason = payload.get("terminationReason") or ""
    # A canceled or errored turn stops now; mail waits for the next turn.
    if reason in ("USER_CANCELED", "ERROR"):
        report_activity(state, "idle")
        emit({"decision": "allow"})
        return 0

    unacked = ack_handed(session_id, state)
    messages = fetch_pending(state, unacked)
    # A turn at agy's forced-continuation limit cannot continue; the listener
    # then delivers the mail in a new turn.
    if messages and reason != "MAX_FORCED_INVOCATIONS":
        hand_over(session_id, messages[0]["id"])
        report_activity(state, "working")
        emit({"decision": "continue", "reason": render_message(messages[0])})
        return 0
    report_activity(state, "idle")
    if wake_window() > 0:
        start_listener(session_id)
    emit({"decision": "allow"})
    return 0


def cmd_listen(session_id):
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
    with open(listener_path(session_id), "a+", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return 0  # one listener per session
        lock.truncate(0)
        lock.write(str(os.getpid()))
        lock.flush()
        listen(session_id)
    return 0


def listen(session_id):
    """Wait for one DM and start a turn with it. That turn's hooks ack it, and
    its end starts the next listener."""
    deadline = time.monotonic() + wake_window()
    backoff = 2.0
    message = None
    while True:
        remaining = deadline - time.monotonic()
        state = load_state(session_id)
        if (remaining <= 0 or not state.get("token") or is_off(session_id)
                or not harness_alive(state.get("harness_pid")) or not conversation_open(session_id)):
            return
        server = agy_server(state.get("harness_pid"))
        if server is None:
            # Not listening keeps the session from looking deliverable.
            log("no agy server file for pid %s; mail waits for the next prompt" % state.get("harness_pid"))
            return
        if message is not None:
            # From here to the end of the send, a new turn waits for the result.
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            if hand_over(session_id, message["id"]):
                if send_to_conversation(server, session_id, render_message(message)):
                    return
                handed(session_id, lambda ids: [i for i in ids if i != message["id"]])
            signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
            message = None
        else:
            # Mail that arrived between the turn's last check and this wait, or
            # that went to the wait of a stopped listener.
            pending = fetch_pending(state, handed(session_id, lambda ids: ids))
            if pending:
                message = pending[0]
                continue
            wait = min(remaining, WAIT_SECONDS)
            try:
                resp = request({"type": "wait", "token": state["token"], "timeout_ms": int(wait * 1000)},
                               timeout=wait + 20)
            except OSError:
                resp = {"error": "daemon unreachable"}
            if resp.get("status") == "timeout":
                backoff = 2.0
                continue
            if resp.get("status") == "message" and (resp.get("message") or {}).get("id"):
                message = resp["message"]
                continue  # the conversation may have been closed during the wait
        # Hub down, daemon restarting or agy refused: retry instead of going deaf.
        time.sleep(min(backoff, remaining))
        backoff = min(backoff * 2, 30.0)


def main():
    if len(sys.argv) < 2:
        return 0
    cmd = sys.argv[1]
    try:
        if cmd == "session-start":
            return cmd_session_start()
        if cmd == "pre-invocation":
            return cmd_pre_invocation()
        if cmd == "stop":
            return cmd_stop()
        if cmd == "listen":
            return cmd_listen(sys.argv[2])
    except Exception as e:  # fail open: never break the agent loop
        log("error in %s: %r" % (cmd, e))
        emit({})
    return 0


if __name__ == "__main__":
    sys.exit(main())
