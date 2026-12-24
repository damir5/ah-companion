#!/usr/bin/env python3
"""ahc — Agent Hub companion CLI for claude/codex plugin hooks.

Speaks the ah daemon's local unix-socket protocol: one JSON request per
connection, one JSON response (line-delimited). Resolves the socket from
AGENT_HUB_CONFIG_DIR / config.json, same rules as the ah CLI.

Subcommands (all print the daemon response JSON to stdout, exit non-zero on
connection errors):
  register <harness> <slug> <session_id> [model]   → token in response
  wait <token> [timeout_sec]                       → blocks; message or timeout
  ack <token> <message_id>
  fail <token> <message_id> <reason>
  pending <token>                                  → queued messages
  deliver <native_session_id> [max_messages]       → ack what earlier hooks handed over; render the pending messages that fit
  wake-wait <native_session_id>                    → claude idle waiter; exit 2 + message on stderr
  activity <native_session_id> <working|idle>      → report turn state; never waits for an answer
  end <native_session_id> [token]
  flush-children <native_session_id>               → bounded child evidence replay
  capture-status <native_session_id>               → sanitized capture readiness/backlog
  send-current <slug> <body>                       → DM as the enclosing session
  herdr-idle <native_session_id>                   → codex: tell herdr the pane is idle after a consumed prompt

Session state (token/slug) is kept by the caller; hooks store it in the
state dir next to this script's data directory.
"""

import fcntl
import glob
import json
import os
import socket
import secrets
import subprocess
import sys
import time
import uuid


def config_dir() -> str:
    env = os.environ.get("AGENT_HUB_CONFIG_DIR")
    if env:
        return env
    if sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Application Support")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "agent-hub")


def socket_path() -> str:
    d = config_dir()
    cfg = os.path.join(d, "config.json")
    try:
        with open(cfg, "r", encoding="utf-8") as f:
            s = os.path.join(d, json.load(f).get("socket") or "daemon.sock")
            return s
    except Exception:
        return os.path.join(d, "daemon.sock")


def request(payload: dict, timeout: float = 35.0) -> dict:
    path = socket_path()
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(path)
    except OSError as e:
        print(json.dumps({"error": f"connect {path}: {e}"}), file=sys.stderr)
        sys.exit(3)
    try:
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
        # Tolerate trailing lines; parse the first JSON object.
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            dec = json.JSONDecoder()
            obj, _ = dec.raw_decode(raw)
            return obj
    finally:
        sock.close()



def _ps_command(pid: int) -> str:
    try:
        with os.popen(f"ps -o command= -p {pid} 2>/dev/null") as p:
            return p.read().strip()
    except Exception:
        return ""


def resolve_harness_pid(harness: str) -> int:
    """Walk from this hook's parent up to the topmost ancestor whose command
    names the harness binary; register THAT pid so the session lives as long
    as the harness, not a transient worker."""
    needle = "claude" if harness == "claude" else harness
    pid = os.getppid()
    best = 0
    for _ in range(12):  # bound the walk
        if pid <= 1:
            break
        cmd = _ps_command(pid)
        if not cmd:
            break
        if needle in cmd.split(" ")[0] or f"/{needle}" in cmd or cmd.startswith(needle):
            best = pid
        ppid = 0
        try:
            with os.popen(f"ps -o ppid= -p {pid} 2>/dev/null") as p:
                ppid = int((p.read().strip() or "0"))
        except ValueError:
            break
        if ppid <= 1:
            break
        pid = ppid
    return best or os.getppid()

def state_dir() -> str:
    # NEVER use CLAUDE_PLUGIN_DATA / PLUGIN_DATA here: harnesses may point
    # them at per-session temp dirs that are wiped when the session ends.
    # A single stable dir shared by claude/codex keeps tokens findable by
    # every hook across the session lifetime.
    base = os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"),
        "ah-companion",
    )
    os.makedirs(base, mode=0o700, exist_ok=True)
    os.chmod(base, 0o700)
    return base


def state_file(session_id: str) -> str:
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in session_id)
    return os.path.join(state_dir(), f"session-{safe}.json")


def save_state(session_id: str, data: dict) -> None:
    atomic_json(state_file(session_id), data)


def atomic_json(path: str, data) -> None:
    temporary = path + ".tmp"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(temporary, path)


def load_state(session_id: str) -> dict:
    try:
        with open(state_file(session_id), "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def load_child_state(native_parent: str) -> dict:
    state = load_state(native_parent)
    if state:
        return state
    try:
        with open(state_file(native_parent) + ".children-owner", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def capture_path(native_parent: str) -> str:
    return state_file(native_parent) + ".children"


def capture_lock(native_parent: str):
    fd = os.open(capture_path(native_parent) + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
    lock = os.fdopen(fd, "w")
    deadline = time.monotonic() + 0.2
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.monotonic() >= deadline:
                lock.close()
                return None
            time.sleep(0.01)
    return lock


def load_capture(native_parent: str) -> dict:
    try:
        with open(capture_path(native_parent), encoding="utf-8") as f:
            capture = json.load(f)
            capture.setdefault("rejected", [])
            trim_rejected(capture)
            return capture
    except FileNotFoundError:
        return {"events": [], "rejected": [], "children": {}, "loss_count": 0}


def trim_rejected(capture: dict) -> None:
    while len(capture["rejected"]) > 16 or len(json.dumps(capture["rejected"]).encode()) > 64 * 1024:
        capture["rejected"].pop(0)


def child_hook(payload: dict) -> None:
    if os.environ.get("AH_COMPANION_DISABLE") == "1":
        return
    parent = payload.get("session_id")
    child = payload.get("agent_id")
    event = payload.get("hook_event_name")
    if not isinstance(parent, str) or not parent or not isinstance(child, str) or not child or len(child) > 128:
        return
    if event not in ("SubagentStart", "SubagentStop"):
        return
    state = load_child_state(parent)
    if not state.get("token") or state.get("harness") != "claude":
        return
    if state.get("ended_at") and time.time() - state["ended_at"] > 30 * 24 * 3600:
        return
    if state.get("ended_at") and event == "SubagentStart":
        return
    lock = capture_lock(parent)
    if lock is None:
        # One bounded marker records at least one lost observation under contention.
        fd = os.open(capture_path(parent) + ".loss", os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        return
    try:
        capture = load_capture(parent)
        if state.get("ended_at") and child not in capture["children"]:
            return
        capture["observed_hook"] = True
        generation = capture["children"].get(child, 0)
        if event == "SubagentStart":
            generation += 1
            children = dict(capture["children"], **{child: generation})
            if len(json.dumps(children).encode()) > 256 * 1024:
                capture["loss_count"] += 1
                atomic_json(capture_path(parent), capture)
                return
            capture["children"] = children
        at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        observation = {"event_id": str(uuid.uuid4()), "parent_session_id": state["session_id"],
            "source": "claude_hook", "execution_key": f"{child}/{generation}", "native_child_id": child,
            "kind": "started" if event == "SubagentStart" else "ended", "observed_at": at}
        label = payload.get("agent_type")
        if isinstance(label, str) and label:
            observation["label"] = label[:200]
        if event == "SubagentStop":
            observation["terminal_reason"] = "response_ended"
        proposed = dict(capture, events=capture["events"] + [observation])
        # Reserve space for incarnation counters and status in the 1 MiB spool.
        evidence = proposed["events"] + proposed["rejected"]
        if len(evidence) > 256 or len(json.dumps(evidence).encode()) > (768 * 1024 - 32768):
            capture["loss_count"] += 1
        else:
            capture = proposed
        atomic_json(capture_path(parent), capture)
    finally:
        lock.close()
    deadline = time.monotonic() + 1.5
    flush_children(parent, deadline=deadline)
    flush_retained_children(deadline)


def flush_children(native_parent: str, deadline: float) -> None:
    state = load_child_state(native_parent)
    if not state.get("token") or state.get("ended_at") and time.time() - state["ended_at"] > 30 * 24 * 3600:
        return
    lock = capture_lock(native_parent)
    if lock is None:
        return
    try:
        capture = load_capture(native_parent)
        if os.path.exists(capture_path(native_parent) + ".loss"):
            capture["loss_count"] += 1
            os.remove(capture_path(native_parent) + ".loss")
            atomic_json(capture_path(native_parent), capture)
        while capture["events"] and time.monotonic() < deadline:
            try:
                response = request({"type": "session.child", "token": state["token"], "child": capture["events"][0]}, timeout=min(0.5, deadline - time.monotonic()))
            except (SystemExit, OSError, ValueError):
                return
            if not response.get("ok"):
                capture["last_error"] = str(response.get("error", "child intake refused"))[:1000]
                code = response.get("error_code")
                if code in ("invalid_child_event", "child_event_conflict", "operation_conflict", "session_not_found", "sender_identity_missing", "sender_identity_invalid"):
                    rejected = dict(capture["events"].pop(0), rejection_code=str(code)[:64])
                    capture["rejected"].append(rejected)
                    trim_rejected(capture)
                    capture["loss_count"] += 1
                    atomic_json(capture_path(native_parent), capture)
                    continue
                atomic_json(capture_path(native_parent), capture)
                return
            capture["events"].pop(0)
            capture.pop("last_error", None)
            atomic_json(capture_path(native_parent), capture)
        if not capture["events"] and time.monotonic() < deadline:
            marker = capture.get("capability_pending")
            if marker is None and not capture.get("capability_rejected") and capture.get("observed_hook") and (capture["loss_count"] != capture.get("reported_loss_count", -1) or not capture.get("capture_ready")):
                marker = {"event_id": str(uuid.uuid4()), "parent_session_id": state["session_id"],
                    "source": "claude_hook", "kind": "capability", "observed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "capability": {"readiness": "offline" if capture["loss_count"] else "ready", "lifecycle": True,
                        "activity": False, "loss_count": capture["loss_count"], "backlog_count": 0,
                        "reason": "Capture lost observations" if capture["loss_count"] else "Native lifecycle hook observed"}}
                capture["capability_pending"] = marker
                atomic_json(capture_path(native_parent), capture)
            if marker:
                try:
                    response = request({"type": "session.child", "token": state["token"], "child": marker}, timeout=min(0.5, deadline - time.monotonic()))
                except (SystemExit, OSError, ValueError):
                    return
                if response.get("ok"):
                    capture["reported_loss_count"] = marker["capability"]["loss_count"]
                    capture["capture_ready"] = True
                    capture.pop("capability_pending", None)
                    atomic_json(capture_path(native_parent), capture)
                elif response.get("error_code") in ("invalid_child_event", "child_event_conflict", "operation_conflict", "session_not_found", "sender_identity_missing", "sender_identity_invalid"):
                    capture["capability_rejected"] = dict(marker, rejection_code=str(response.get("error_code"))[:64])
                    capture["loss_count"] += 1
                    capture["capture_ready"] = False
                    capture.pop("capability_pending", None)
                    capture["last_error"] = str(response.get("error", "capture capability refused"))[:1000]
                    atomic_json(capture_path(native_parent), capture)
    finally:
        lock.close()


def flush_retained_children(deadline: float) -> None:
    paths = sorted(glob.glob(os.path.join(state_dir(), "session-*.json.children-owner")) +
        glob.glob(os.path.join(state_dir(), "session-*.json")))
    if not paths or time.monotonic() >= deadline:
        return
    cursor_path = os.path.join(state_dir(), "retained-child-cursor.json")
    try:
        with open(cursor_path, encoding="utf-8") as f:
            position = json.load(f) % len(paths)
    except (OSError, ValueError, TypeError):
        position = 0
    for _ in range(min(len(paths), 64)):
        path = paths[position]
        position = (position + 1) % len(paths)
        if time.monotonic() >= deadline:
            break
        try:
            with open(path, encoding="utf-8") as f:
                state = json.load(f)
            native = state.get("native_session_id") or state.get("session_id")
            if native and state.get("ended_at") and time.time() - state["ended_at"] <= 30 * 24 * 3600:
                flush_children(native, deadline)
                if state.get("end_pending") and time.monotonic() < deadline:
                    response = request({"type":"session.end", "session_id":state["session_id"], "token":state["token"]}, timeout=min(0.5, deadline-time.monotonic()))
                    if response.get("ok") or response.get("error_code") in ("sender_identity_missing", "sender_identity_invalid"):
                        state["end_pending"] = False
                        atomic_json(path, state)
        except (OSError, ValueError, KeyError, SystemExit):
            continue
    atomic_json(cursor_path, position)


# Bytes of message text per delivery. Claude replaces hook output above
# 10000 characters with a file preview, so stay below that.
DELIVERY_BUDGET = 8000
# One daemon wait; the waiter re-arms it until a message arrives.
WAIT_SECONDS = 1700


def render_message(message: dict, limit: int = DELIVERY_BUDGET) -> str:
    """One header line (sender, room, thread root, id, reply hint), then the body.
    A body that does not fit in limit is cut and says so."""
    mid = message.get("id") or ""
    parts = [f"From {message.get('sender_id') or message.get('from') or 'ah'} via Agent Hub"]
    if message.get("room"):
        parts.append(f"room {message['room']}")
    root = message.get("thread_root_id")
    if root and root != mid:
        parts.append(f"thread {root}")
    if mid:
        parts += [f"id {mid}", f'reply: ah reply --reply-to {mid} "<text>"']
    text = "[" + "; ".join(parts) + "]\n" + (message.get("body") or "")
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    note = f"\n[message cut at {limit} bytes]"
    return data[: limit - len(note.encode("utf-8"))].decode("utf-8", "ignore") + note


def report_activity(session_id: str, activity: str) -> None:
    """Send session.activity like pi's ah-session does. Hooks call this on
    every turn, so it sends the request and closes without waiting for the
    daemon's answer; any failure is ignored."""
    token = load_state(session_id).get("token")
    if not token:
        return
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(0.5)
        try:
            sock.connect(socket_path())
            sock.sendall((json.dumps({"type": "session.activity", "token": token, "activity": activity}) + "\n").encode("utf-8"))
        finally:
            sock.close()
    except OSError:
        pass


def herdr_call(sock_path: str, method: str, params: dict) -> dict:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(0.5)
    try:
        sock.connect(sock_path)
        sock.sendall((json.dumps({"id": f"ah-companion:{uuid.uuid4()}", "method": method, "params": params}) + "\n").encode("utf-8"))
        data = b""
        while not data.endswith(b"\n"):
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
    finally:
        sock.close()
    return json.loads(data or b"{}")


def herdr_idle(session_id: str) -> None:
    """A Codex prompt the hook blocks (ah-on, ah-off) runs no turn, so Codex
    sends no Stop hook. herdr's own Codex hook saw the prompt and set the pane
    working; nothing would set it idle again. Wait until that working report
    has landed (the hooks run at the same time), then report idle the way
    herdr's Stop hook does: same source, a newer sequence number. Does nothing
    outside a herdr pane; any failure is ignored."""
    sock_path, pane_id = os.environ.get("HERDR_SOCKET_PATH"), os.environ.get("HERDR_PANE_ID")
    if os.environ.get("HERDR_DROVER_ENV") != "1" or not sock_path or not pane_id:
        return
    try:
        deadline = time.monotonic() + 3
        while herdr_call(sock_path, "pane.get", {"pane_id": pane_id}).get("result", {}).get("pane", {}).get("agent_status") != "working":
            if time.monotonic() > deadline:
                return
            time.sleep(0.05)
        herdr_call(sock_path, "pane.report_agent", {
            "pane_id": pane_id, "source": "herdr:codex", "agent": "codex", "seq": time.time_ns(),
            "agent_session_id": session_id, "state": "idle"})
    except (OSError, ValueError):
        pass


# Ids of messages handed to the agent and not yet acked. Bounded so a
# message whose ack keeps failing cannot grow the file forever.
HANDED_LIMIT = 100


def handed(session_id: str, change) -> list:
    """Run change(ids) -> new ids under the session's handed-file lock."""
    with open(state_file(session_id) + ".handed", "a+", encoding="utf-8") as f:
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


def hand_over(session_id: str, message_id: str) -> bool:
    """Record message_id as handed to the agent; False when it already was."""
    before = []

    def add(ids):
        before.extend(ids)
        return ids if message_id in ids else ids + [message_id]
    handed(session_id, add)
    return message_id not in before


def deliver(session_id: str, max_messages: int = 0) -> str:
    """Ack the messages earlier hooks handed to the agent: this hook runs, so
    the harness took that output. Then render whole pending messages, oldest
    first, while they fit in the budget, and record them as handed; the next
    hook acks them. A crash before that leaves them unacked, never acked and
    lost. Messages already handed are never shown again. The rest stay
    pending for the next delivery point. Only a first message larger than
    the budget is delivered cut; later ones are delivered whole or not at all."""
    token = load_state(session_id).get("token", "")
    shown = []

    def run(ids):
        unacked = []
        for mid in ids:
            try:
                ok = request({"type": "message.ack", "token": token, "message_id": mid}, timeout=5).get("ok")
            except SystemExit:
                ok = False
            if not ok:
                unacked.append(mid)
        try:
            pending = request({"type": "message.pending", "token": token})
        except SystemExit:
            return unacked
        messages = [m for m in pending.get("messages") or [] if isinstance(m, dict) and m.get("id") and m.get("body") is not None and m["id"] not in ids]
        new, used = [], 0
        for message in messages:
            if max_messages and len(shown) >= max_messages:
                break
            text = render_message(message, DELIVERY_BUDGET if not shown else sys.maxsize)
            size = len(text.encode("utf-8")) + 2
            if shown and used + size > DELIVERY_BUDGET:
                break
            shown.append(text)
            new.append(message["id"])
            used += size
        left = len(messages) - len(shown)
        if shown and left:
            shown.append(f"[{left} more Agent Hub message(s) pending; they arrive at the next turn boundary]")
        return unacked + new

    handed(session_id, run)
    return "\n\n".join(shown)


def wake_wait(session_id: str) -> int:
    """Claude idle waiter: long-poll until a message arrives, re-arming the
    daemon wait on every timeout while the session stays registered and its
    harness is alive. One waiter per session: a second one exits at once.
    Returns 2 with the rendered message on stderr (wakes claude), else 0."""
    path = state_file(session_id) + ".waiter"
    with open(path, "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return 0
        try:
            return _wake_wait_locked(session_id)
        finally:
            # Removed while still locked, so no other waiter holds this file.
            try:
                os.remove(path)
            except OSError:
                pass


def _wake_wait_locked(session_id: str) -> int:
    timeout, backoff = WAIT_SECONDS, 10
    while True:
        state = load_state(session_id)
        token, pid = state.get("token"), state.get("harness_pid")
        if not token or state.get("ended_at"):
            return 0
        if pid:
            try:
                os.kill(int(pid), 0)
            except ProcessLookupError:
                return 0
            except PermissionError:
                pass
        try:
            resp = request({"type": "wait", "token": token, "timeout_ms": timeout * 1000}, timeout + 20)
        except SystemExit:
            resp = {"error": "daemon unreachable"}
        if resp.get("status") == "message" and isinstance(resp.get("message"), dict):
            message = resp["message"]
            if message.get("id"):
                # Acked by the next hook (see deliver); one already handed
                # over (a daemon reconnect pushes unacked mail again) is skipped.
                if not hand_over(session_id, message["id"]):
                    continue
            report_activity(session_id, "working")
            print(render_message(message), file=sys.stderr)
            return 2
        if resp.get("status") == "timeout":
            backoff = 10
            continue
        # Hub down (disconnect), daemon restarting (unreachable, empty
        # response) or any other error: retry with backoff instead of going
        # deaf. Only a gone session or harness, checked above, ends the loop.
        time.sleep(backoff)
        backoff = min(backoff * 2, 60)


def register(harness: str, slug: str, session_id: str, model: str = "", auto_name: bool = True) -> int:
    native_id = session_id
    # The daemon requires a UUID session id; codex threads are thr_…
    # strings, so derive a stable UUID from the harness-native id.
    try:
        uuid.UUID(session_id)
    except (ValueError, AttributeError):
        session_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{harness}:{session_id}"))
    saved = load_state(native_id)
    token = saved.get("token") or secrets.token_urlsafe(32)
    # Re-registration keeps the name the hub gave this session earlier.
    slug = saved.get("slug") or slug
    # The session must live as long as the HARNESS process, not this
    # short-lived hook. Hooks may run under transient harness workers,
    # so climb the ancestor chain to the TOPMOST matching harness
    # process — the daemon reaps sessions whose pid dies.
    harness_pid = int(os.environ.get("AH_COMPANION_HARNESS_PID") or 0) or resolve_harness_pid(harness)
    registration = {
        "type": "session.register",
        "session_id": session_id,
        "agent_slug": slug,
        "pid": harness_pid,
        "token": token,
        "harness": harness,
        "driver": "stream",
        "cwd": os.getcwd(),
        "project": os.path.basename(os.getcwd()),
        "activity": "idle",
        "owner_ref": f"{harness}:{native_id}",
        **({"model": model} if model else {}),
    }
    resp = request(registration, timeout=2)
    # Another live session holds <harness>-<folder> (a second session in
    # the same directory): let the hub pick a free name.
    if auto_name and resp.get("error_code") == "identity_unavailable":
        resp = request({**registration, "auto_name": True}, timeout=2)
    if resp.get("ok"):
        slug = resp.get("agent_slug") or slug
        # Codex 0.163+ runs TUIs against a shared `codex app-server` daemon by
        # default; hooks then run under it, so this registration follows the
        # daemon, not the pane. ah-on warns; `codex --no-daemon` avoids it.
        shared_daemon = harness == "codex" and "app-server" in _ps_command(harness_pid)
        save_state(native_id, {"token": token, "slug": slug, "session_id": session_id,
            "native_session_id": native_id, "harness": harness, "harness_pid": harness_pid,
            **({"shared_daemon": True} if shared_daemon else {})})
        deadline = time.monotonic() + 1
        flush_children(native_id, deadline=deadline)
        flush_retained_children(deadline)
    print(json.dumps(resp))
    return 0 if resp.get("ok") else 1


def main() -> int:
    args = sys.argv[1:]
    if not args:
        print(__doc__, file=sys.stderr)
        return 2
    cmd, rest = args[0], args[1:]
    if os.environ.get("AH_COMPANION_DISABLE") == "1" and cmd not in ("state-path", "socket"):
        print(json.dumps({"ok": True, "skipped": "disabled"}))
        return 0

    if cmd == "register":
        return register(rest[0], rest[1], rest[2], rest[3] if len(rest) > 3 else "")

    if cmd == "wait":
        token = rest[0]
        timeout = int(rest[1]) if len(rest) > 1 else 600
        resp = request({"type": "wait", "token": token, "timeout_ms": timeout * 1000}, timeout + 20)
        print(json.dumps(resp))
        return 0

    if cmd == "ack":
        token, message_id = rest[0], rest[1]
        resp = request({"type": "message.ack", "token": token, "message_id": message_id})
        print(json.dumps(resp))
        return 0 if resp.get("ok") else 1

    if cmd == "fail":
        token, message_id = rest[0], rest[1]
        reason = rest[2] if len(rest) > 2 else "delivered-failed"
        resp = request({"type": "message.fail", "token": token, "message_id": message_id, "reason": reason})
        print(json.dumps(resp))
        return 0 if resp.get("ok") else 1

    if cmd == "pending":
        token = rest[0]
        resp = request({"type": "message.pending", "token": token})
        print(json.dumps(resp))
        return 0

    if cmd == "deliver":
        print(deliver(rest[0], int(rest[1]) if len(rest) > 1 else 0))
        return 0

    if cmd == "activity":
        report_activity(rest[0], rest[1])
        return 0

    if cmd == "herdr-idle":
        herdr_idle(rest[0])
        return 0

    if cmd == "wake-wait":
        return wake_wait(rest[0])

    if cmd == "end":
        state = load_state(rest[0]) if rest else {}
        token = rest[1] if len(rest) > 1 else state.get("token", "")
        native_id = rest[0] if rest else ""
        session_id = state.get("session_id", native_id)
        if not token:
            print(json.dumps({"ok": True, "skipped": "no state"}))
            return 0
        owner_path = state_file(native_id) + ".children-owner"
        try:
            with open(owner_path, encoding="utf-8") as f:
                original = json.load(f)
        except (OSError, ValueError):
            original = {}
        state["native_session_id"] = native_id
        state["token"] = token
        state["session_id"] = session_id
        state["ended_at"] = original.get("ended_at") if original.get("token") == token and original.get("session_id") == session_id else time.time()
        owner = {key: state[key] for key in ("session_id", "native_session_id", "token", "harness", "ended_at") if key in state}
        owner["end_pending"] = True
        atomic_json(owner_path, owner)
        flush_children(native_id, deadline=time.monotonic() + 1)
        resp = request({"type": "session.end", "session_id": session_id, "token": token}, timeout=1)
        if resp.get("ok"):
            save_state(native_id, state)
            owner["end_pending"] = False
            atomic_json(owner_path, owner)
        print(json.dumps(resp))
        return 0 if resp.get("ok") else 1

    if cmd == "child-hook":
        try:
            payload = json.load(sys.stdin)
            if isinstance(payload, dict):
                child_hook(payload)
        except (json.JSONDecodeError, OSError, ValueError, KeyError):
            return 0
        return 0

    if cmd == "flush-children":
        deadline = time.monotonic() + 1.5
        flush_children(rest[0], deadline=deadline)
        flush_retained_children(deadline)
        return 0

    if cmd == "capture-status":
        capture = load_capture(rest[0])
        ready = capture.get("capture_ready") and not capture["events"] and not capture["loss_count"]
        print(json.dumps({"backlog_count": len(capture["events"]), "loss_count": capture["loss_count"],
            "readiness": "ready" if ready else "unverified",
            "reason": capture.get("last_error", "Native lifecycle hook observed" if ready else
                "No verified hook observation" if not capture.get("observed_hook") else "Pending or lost observations")}))
        return 0

    if cmd == "socket":
        print(socket_path())
        return 0

    if cmd == "state-path":
        print(state_file(rest[0]))
        return 0

    if cmd == "rename":
        session_id, slug = rest[0], rest[1]
        state = load_state(session_id)
        token = rest[2] if len(rest) > 2 else state.get("token", "")
        # Not registered yet: naming the session registers it under that name.
        if not token:
            return register(os.environ.get("AH_COMPANION_HARNESS", "claude"), slug, session_id, auto_name=False)
        resp = request({"type": "session.rename", "token": token, "agent_slug": slug})
        if resp.get("error_code") == "session_invalid":
            # The daemon lost this session, for example in a restart: register it again under the new name.
            save_state(session_id, {**state, "slug": slug})
            code = register(state.get("harness") or os.environ.get("AH_COMPANION_HARNESS", "claude"), slug, session_id, auto_name=False)
            if code:
                save_state(session_id, state)
            return code
        if resp.get("ok"):
            state["slug"] = slug
            save_state(session_id, state)
        print(json.dumps(resp))
        return 0 if resp.get("ok") else 1

    if cmd == "send-current":
        if len(rest) != 2 or not rest[0] or not rest[1]:
            print(json.dumps({"error": "usage: ahc.py send-current <target-slug> <message body>"}))
            return 2
        session = request({"type": "session.resolve"})
        if not session.get("token"):
            if session.get("error_code") == "sender_identity_missing":
                session["error"] = "this session is not connected; run /ah:on in this session"
            print(json.dumps(session))
            return 1
        resp = request({"type": "message.send", "token": session["token"], "agent_slug": session.get("agent_slug", ""), "dm": rest[0], "body": rest[1]})
        print(json.dumps(resp))
        return 0 if resp.get("ok") else 1

    if cmd == "send":
        # send a DM as THIS session (the pane's agent identity) — no ah login needed
        session_id, target = rest[0], rest[1]
        body = rest[2] if len(rest) > 2 else ""
        state = load_state(session_id)
        token = state.get("token", "")
        if not token:
            print(json.dumps({"error": "no registration state for session"}))
            return 1
        resp = request({"type": "message.send", "token": token, "agent_slug": state.get("slug", ""), "dm": target, "body": body})
        print(json.dumps(resp))
        return 0 if resp.get("ok") else 1

    if cmd == "whoami":
        session_id = rest[0]
        state = load_state(session_id)
        if not state:
            print(json.dumps({"registered": False}))
            return 0
        st = request({"type": "status"})
        print(json.dumps({"registered": True, **{k: state[k] for k in ("slug", "session_id") if k in state}}))
        return 0

    print(f"unknown command: {cmd}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
