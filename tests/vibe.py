"""Vibe companion tests. Run: python3 tests/vibe.py"""
import contextlib
import fcntl
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.dont_write_bytecode = True
SCRIPT = Path(__file__).parents[1] / "vibe/hooks/vibe-ahc.py"
spec = importlib.util.spec_from_file_location("vibe_ahc", SCRIPT)
vibe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vibe)

RULE = "\u2500" * 60
SESSION = "29db99ea-cac0-0398-83cf-1a43e9cc69dd"
DM = {"id": "m-1", "sender_id": "peer", "body": "hello\nsecond line"}


def screen(*box, above=""):
    return "\n".join([above, RULE + " Mistral 5 \u00b7 ask \u2500", *box, RULE, "/work   ctx 13k/400k"])


FREE, DRAFT = screen(">"), screen("> half typed")


class VibeTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = patch.dict(os.environ, {"XDG_STATE_HOME": directory.name, "HERDR_PANE_ID": "w1:p1", "HERDR_BIN_PATH": "herdr"})
        env.start()
        self.addCleanup(env.stop)
        for name in ("AGENT_HUB_RUN_ID", "AH_COMPANION_DISABLE", "AH_WAKE_WINDOW"):
            os.environ.pop(name, None)
        vibe.save_state(SESSION, {"token": "t", "session_id": SESSION, "harness_pid": os.getpid()})
        self.calls, self.herdr_calls = [], []

    def run_hook(self, command, pending=(), waits=(), screens=(FREE,), herdr_fails=(), **payload):
        """Run one hook command against a fake daemon and a fake herdr."""
        waits, screens = list(waits), list(screens)

        def request(message, timeout=35.0):
            self.calls.append(message["type"])
            if message["type"] == "message.pending":
                return {"messages": list(pending)}
            if message["type"] == "wait":
                return waits.pop(0)
            return {"ok": True}

        def herdr(*args):
            self.herdr_calls.append(args)
            if args[1] == "read":
                return screens.pop(0) if len(screens) > 1 else screens[0]
            return None if args[1] in herdr_fails else ""

        out = io.StringIO()
        stdin = io.StringIO(json.dumps({"session_id": SESSION, **payload}))
        with patch.object(vibe, "request", request), patch.object(vibe, "herdr", herdr), \
                patch.object(vibe, "report_activity", lambda state, activity: self.calls.append(activity)), \
                patch.object(vibe.signal, "signal"), patch.object(vibe.time, "sleep"), \
                patch.object(vibe.os, "popen", lambda _: io.StringIO("S+")), \
                patch.object(sys, "stdin", stdin), patch.object(sys, "argv", ["vibe-ahc.py", command]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(vibe.main(), 0)
        return out.getvalue()

    def typed(self):
        return [args[1:] for args in self.herdr_calls if args[1] != "read"]

    # Vibe holds the turn open while post_agent runs, and an interrupt then
    # drops the answer from the model's context.
    def test_turn_end_reports_idle_without_waiting(self):
        self.assertEqual(self.run_hook("post-agent"), "")
        self.assertNotIn("wait", self.calls)
        self.assertEqual(self.calls[-1], "idle")

    def test_turn_end_hands_over_mail_that_already_arrived(self):
        answer = json.loads(self.run_hook("post-agent", pending=[DM]))
        self.assertEqual(answer["decision"], "deny")
        self.assertIn("hello\nsecond line", answer["reason"])

    def test_listener_types_a_message_once_as_one_paste(self):
        self.run_hook("listen", waits=[{"status": "timeout"}, {"status": "message", "message": DM}])
        text, enter = self.typed()
        self.assertEqual(text[:2], ("send-text", "w1:p1"))
        self.assertTrue(text[2].startswith("\x1b[200~[From peer via Agent Hub") and text[2].endswith("hello\nsecond line\x1b[201~"))
        self.assertEqual(enter, ("send-keys", "w1:p1", "enter"))
        # The turn it starts acks it and does not show it again.
        self.assertEqual(self.run_hook("pre-agent", pending=[], prompt=text[2]), "")
        self.assertIn("message.ack", self.calls)

    def test_listener_waits_for_a_draft_and_a_running_turn(self):
        busy = screen(">", above="Generating\u2026 (11s Esc/Ctrl+C to interrupt)")
        question = "May I finish?\n" + RULE + "\n1. Finish\n2. Wait\n" + RULE
        self.run_hook("listen", waits=[{"status": "message", "message": DM}], screens=[DRAFT, busy, question, "", FREE])
        self.assertEqual([args[1] for args in self.herdr_calls], ["read"] * 5 + ["send-text", "send-keys"])

    # While the input box is taken the message stays unhanded, so the prompt the
    # user sends first carries it.
    def test_prompt_sent_first_carries_the_waiting_message(self):
        with patch.dict(os.environ, {"AH_WAKE_WINDOW": "0.05"}):
            self.run_hook("listen", waits=[{"status": "message", "message": DM}], screens=[DRAFT])
        self.assertEqual(self.typed(), [])
        answer = json.loads(self.run_hook("pre-agent", pending=[DM], prompt="half typed prompt"))
        self.assertIn("hello", answer["hook_specific_output"]["additional_context"])

    def test_message_that_could_not_be_typed_is_delivered_by_the_next_prompt(self):
        self.run_hook("listen", waits=[{"status": "message", "message": DM}], herdr_fails=("send-text",))
        self.assertIn("hello", self.run_hook("pre-agent", pending=[DM], prompt="next"))

    # A body must not be able to end the paste and press keys of its own.
    def test_typed_message_drops_control_characters(self):
        body = "a\x1b[201~\r!rm -rf x\x03\x9b201~\tb"
        self.run_hook("listen", waits=[{"status": "message", "message": {**DM, "body": body}}])
        inner = self.typed()[0][2][len("\x1b[200~"):-len("\x1b[201~")]
        self.assertTrue(inner.endswith("a[201~!rm -rf x201~\tb"), inner)

    def test_nothing_listens_where_it_could_type_into_another_program(self):
        for env, payload in (({"HERDR_PANE_ID": ""}, {}), ({"AGENT_HUB_RUN_ID": "r1"}, {}), ({}, {"parent_session_id": "root"})):
            with patch.dict(os.environ, env):
                self.run_hook("listen", **payload)
        self.assertEqual(self.calls, [])
        with patch.object(vibe.os, "popen", lambda _: io.StringIO("S")), patch.object(vibe, "herdr", lambda *_: FREE):
            self.assertFalse(vibe.pane_is_free("w1:p1", os.getpid()))

    # Vibe reports a hook that a signal killed as failed, so the listener must
    # leave with status 0 and free the lock for the next one.
    def test_next_prompt_stops_the_running_listener(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as config:
            import socket
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.addCleanup(server.close)
            server.bind(config + "/daemon.sock")
            server.listen()
            server.settimeout(20)
            listener = subprocess.Popen([sys.executable, str(SCRIPT), "listen"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        env={**os.environ, "AGENT_HUB_CONFIG_DIR": config})
            self.addCleanup(listener.kill)
            listener.stdin.write(json.dumps({"session_id": SESSION}).encode())
            listener.stdin.close()
            connection, _ = server.accept()  # the listener now waits on the daemon
            self.addCleanup(connection.close)
            self.run_hook("listen", waits=[])  # a second one leaves at once
            self.assertEqual(self.calls, [])
            self.run_hook("pre-agent", prompt="next")
            self.assertEqual(listener.wait(timeout=20), 0)
            self.assertEqual(listener.stdout.read(), b"")
            listener.stdout.close()
            with open(vibe.listener_path(SESSION)) as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


if __name__ == "__main__":
    unittest.main()
