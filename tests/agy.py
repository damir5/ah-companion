"""agy companion tests. Run: python3 tests/agy.py"""
import contextlib
import fcntl
import importlib.util
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.dont_write_bytecode = True
SCRIPT = Path(__file__).parents[1] / "agy/hooks/agy-ahc.py"
spec = importlib.util.spec_from_file_location("agy_ahc", SCRIPT)
agy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agy)

SESSION = "26145572-7693-4ded-8f61-41d0877b4c34"
DM = {"id": "m-1", "sender_id": "peer", "body": "hello\nsecond line"}
ARRIVES = {"status": "message", "message": DM}


class AgyTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.data = self.home / ".gemini/antigravity-cli"
        for name in ("daemon", "presence"):
            (self.data / name).mkdir(parents=True)
        env = patch.dict(os.environ, {"HOME": directory.name, "XDG_STATE_HOME": directory.name + "/state",
                                      "AGENT_HUB_CONFIG_DIR": directory.name})
        env.start()
        self.addCleanup(env.stop)
        for name in ("AGENT_HUB_RUN_ID", "AH_COMPANION_DISABLE", "AH_WAKE_WINDOW"):
            os.environ.pop(name, None)
        data = patch.object(agy, "AGY_DATA", str(self.data))
        data.start()
        self.addCleanup(data.stop)
        for pid, port in ((1, 1111), (os.getpid(), 2222)):
            (self.data / "daemon" / ("cli_%d.json" % port)).write_text(
                json.dumps({"pid": pid, "httpPort": port, "csrfToken": "secret-%d" % port}))
        self.open_conversation = open(self.data / "presence" / (SESSION + ".lock"), "w")
        self.addCleanup(self.open_conversation.close)
        fcntl.flock(self.open_conversation, fcntl.LOCK_EX)
        agy.save_state(SESSION, {"token": "t", "session_id": SESSION, "harness_pid": os.getpid()})
        self.calls, self.sent, self.started = [], [], []

    def run_hook(self, command, pending=(), waits=(), send_fails=0, harness_pid=None, **payload):
        """Run one hook command against a fake daemon and a fake agy."""
        waits, fails = list(waits), [send_fails]

        def request(message, timeout=35.0):
            self.calls.append(message["type"])
            if message["type"] == "message.pending":
                return {"messages": list(pending)}
            if message["type"] == "wait":
                answer = waits.pop(0)
                return answer() if callable(answer) else answer
            return {"ok": True}

        def run(args, env, **_):
            self.sent.append((args, env["ANTIGRAVITY_LS_ADDRESS"], env["ANTIGRAVITY_CSRF_TOKEN"]))
            fails[0] -= 1
            return subprocess.CompletedProcess(args, 1 if fails[0] >= 0 else 0, "", "")

        out = io.StringIO()
        stdin = io.StringIO(json.dumps({"conversationId": SESSION, "cwd": "/work", **payload}))
        argv = ["agy-ahc.py", command] + ([SESSION] if command == "listen" else [])
        with patch.object(agy, "request", request), patch.object(agy.subprocess, "run", run), \
                patch.object(agy, "report_activity", lambda state, activity: self.calls.append(activity)), \
                patch.object(agy, "start_listener", self.started.append), \
                patch.object(agy, "resolve_harness_pid", lambda: harness_pid or os.getpid()), \
                patch.object(agy.signal, "signal"), patch.object(agy.time, "sleep"), \
                patch.object(sys, "stdin", stdin), patch.object(sys, "argv", argv), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(agy.main(), 0)
        return json.loads(out.getvalue() or "{}")

    def prompt(self, text="next", **kwargs):
        return self.run_hook("pre-invocation", invocationNum=0, lastUserInput=text, **kwargs)

    def turn_end(self, reason="NO_TOOL_CALL", **kwargs):
        return self.run_hook("stop", terminationReason=reason, **kwargs)

    # agy shows the turn as working until the Stop hook returns.
    def test_turn_end_reports_idle_and_leaves_the_waiting_to_the_listener(self):
        self.assertEqual(self.turn_end(), {"decision": "allow"})
        self.assertNotIn("wait", self.calls)
        self.assertEqual(self.calls[-1], "idle")
        self.assertEqual(self.started, [SESSION])

    # The hook runs with pipes for its output. A listener that kept them open
    # would hold the turn like the wait it replaced.
    def test_stop_hook_returns_while_its_listener_waits_and_the_next_prompt_ends_it(self):
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(server.close)
        server.bind(str(self.home / "daemon.sock"))
        server.listen()
        waiting, held = threading.Event(), []

        def serve():
            while True:
                try:
                    connection, _ = server.accept()
                except OSError:
                    return
                kind = json.loads(connection.makefile().readline())["type"]
                if kind == "wait":
                    held.append(connection)
                    waiting.set()
                    continue
                with contextlib.suppress(OSError):
                    connection.sendall(b'{"ok": true}\n')
                connection.close()

        threading.Thread(target=serve, daemon=True).start()
        self.addCleanup(lambda: [connection.close() for connection in held])
        self.addCleanup(agy.stop_listener, SESSION)

        def hook(command, **payload):
            done = subprocess.run([sys.executable, str(SCRIPT), command], input=json.dumps({"conversationId": SESSION, **payload}),
                                  capture_output=True, text=True, timeout=20)
            return json.loads(done.stdout)

        self.assertEqual(hook("stop", terminationReason="NO_TOOL_CALL"), {"decision": "allow"})
        self.assertTrue(waiting.wait(20))
        with open(agy.listener_path(SESSION)) as lock:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(hook("pre-invocation", invocationNum=0, lastUserInput="next"), {})
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_turn_end_hands_over_mail_that_already_arrived(self):
        answer = self.turn_end(pending=[DM])
        self.assertEqual(answer["decision"], "continue")
        self.assertIn("hello\nsecond line", answer["reason"])
        self.assertEqual(self.started, [])

    def test_mail_left_at_the_continuation_limit_goes_to_the_listener(self):
        self.assertEqual(self.turn_end("MAX_FORCED_INVOCATIONS", pending=[DM]), {"decision": "allow"})
        self.assertEqual(self.started, [SESSION])

    def test_interrupted_turn_stays_stopped(self):
        self.assertEqual(self.turn_end("USER_CANCELED", pending=[DM]), {"decision": "allow"})
        self.assertEqual((self.calls, self.started), (["idle"], []))

    def test_listener_sends_a_message_once_through_its_own_agy(self):
        self.run_hook("listen", waits=[{"status": "timeout"}, ARRIVES])
        (args, address, token), = self.sent
        self.assertEqual(args[:3] + [args[4]], ["agy", "agentapi", "send-message", SESSION])
        self.assertTrue(args[5].startswith("[From peer via Agent Hub") and args[5].endswith("hello\nsecond line"))
        self.assertEqual((address, token), ("127.0.0.1:2222", "secret-2222"))
        # The turn it starts acks it and does not show it again.
        self.assertEqual(self.prompt(), {})
        self.assertIn("message.ack", self.calls)

    # A stopped listener's wait stays open in the daemon and can take a message.
    def test_listener_delivers_mail_that_another_wait_took(self):
        self.run_hook("listen", pending=[DM])
        self.assertEqual((len(self.sent), self.calls), (1, ["message.pending"]))

    def test_refused_message_is_sent_again(self):
        self.run_hook("listen", pending=[DM], send_fails=1)
        self.assertEqual(len(self.sent), 2)

    # After /clear the user no longer sees the old conversation, so a message
    # must not start a turn in it.
    def test_closed_conversation_gets_no_message(self):
        def closed_during_the_wait():
            self.open_conversation.close()
            return ARRIVES

        self.run_hook("listen", waits=[closed_during_the_wait])
        self.assertEqual(self.sent, [])
        self.assertIn("hello", self.prompt(pending=[DM])["injectSteps"][0]["userMessage"])

    # An armed wait tells senders that the session is deliverable.
    def test_nothing_waits_when_agy_cannot_be_reached(self):
        (self.data / "daemon/cli_2222.json").unlink()
        self.run_hook("listen")
        self.assertEqual(self.calls, [])

    # agy repeats the last typed input in a turn that a message starts.
    def test_message_after_ah_on_reaches_the_model(self):
        self.assertEqual(self.prompt("/ah:on")["terminationBehavior"], "terminate")
        self.assertEqual(self.turn_end(pending=[DM])["decision"], "continue")
        self.assertEqual(self.prompt("/ah:on"), {})
        self.assertEqual(self.prompt("/ah:on")["terminationBehavior"], "terminate")

    # The daemon drops a session when its agy process ends.
    def test_conversation_resumed_in_a_new_agy_registers_again(self):
        self.prompt()
        self.assertNotIn("session.register", self.calls)
        self.prompt(harness_pid=1)
        self.assertIn("session.register", self.calls)
        self.assertEqual(agy.load_state(SESSION)["harness_pid"], 1)

    def test_ah_run_peer_is_left_to_ah_run(self):
        with patch.dict(os.environ, {"AGENT_HUB_RUN_ID": "r1"}):
            self.run_hook("session-start")
            self.prompt(pending=[DM])
            self.turn_end(pending=[DM])
        self.assertEqual((self.calls, self.started), ([], []))

    def test_zero_window_turns_the_listener_off(self):
        with patch.dict(os.environ, {"AH_WAKE_WINDOW": "0"}):
            self.turn_end()
        self.assertEqual(self.started, [])


if __name__ == "__main__":
    unittest.main()
