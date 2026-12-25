"""Exercise relay ping consent and weekly requests against a loopback server."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import patch
from uuid import UUID

from relay import __version__, ping
from support import command, relay_space


class Receiver(BaseHTTPRequestHandler):
    """Record only local test requests and respond with the configured status."""

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.received.append((self.path, json.loads(body)))
        self.send_response(self.server.response_code)
        self.end_headers()

    def log_message(self, *_):
        # The test checks that no diagnostics reach the user.
        pass


class PingTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = relay_space(self, Path(temp.name).resolve())
        self.server = HTTPServer(("127.0.0.1", 0), Receiver)
        self.server.received = []
        self.server.response_code = 204
        worker = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05})
        worker.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(worker.join)
        self.addCleanup(self.server.shutdown)
        env = patch.dict(os.environ, RELAY_PING_URL=f"http://127.0.0.1:{self.server.server_port}/ping",
                         RELAY_NO_PING="0", DO_NOT_TRACK="0", NO_PROXY="127.0.0.1")
        env.start()
        self.addCleanup(env.stop)

    def activity(self):
        # Join the actual HTTP thread to observe the request before making assertions.
        workers = []

        def launch(*args, **kwargs):
            worker = Thread(*args, **kwargs)
            workers.append(worker)
            return worker

        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(ping, "Thread", side_effect=launch), redirect_stdout(stdout), redirect_stderr(stderr):
            ping.activity(self.root)
            for worker in workers:
                worker.join(timeout=3)
                self.assertFalse(worker.is_alive())
        return stdout.getvalue(), stderr.getvalue()

    def test_unanswered_consent_prompts_and_no_stays_silent(self):
        self.assertIn("unasked", command(self.root, "ping", "status")[1])
        self.assertEqual(self.activity(), (ping.PROMPT + "\n", ""))
        self.assertIn("no", command(self.root, "ping", "off")[1])
        self.assertEqual(self.activity(), ("", ""))
        self.assertEqual(self.server.received, [])

    def test_yes_sends_once_each_week_and_keeps_the_same_id(self):
        self.assertIn("yes", command(self.root, "ping", "on")[1])
        identifier = ping.read_state(self.root)["id"]
        self.assertEqual(UUID(identifier).version, 4)
        dates = [datetime(2021, 1, 1, tzinfo=timezone.utc), datetime(2021, 1, 4, tzinfo=timezone.utc)]
        with patch("relay.ping.datetime") as clock:
            clock.now.return_value = dates[0]
            self.assertEqual(self.activity(), ("", ""))
            self.assertEqual(ping.read_state(self.root)["lastWeek"], "2020-W53")
            command(self.root, "ping", "off")
            command(self.root, "ping", "on")
            self.assertEqual(self.activity(), ("", ""))
            self.assertEqual(len(self.server.received), 1)
            clock.now.return_value = dates[1]
            self.assertEqual(self.activity(), ("", ""))
        expected = ("/ping", {"id": identifier, "machine": "relay-machine", "version": __version__})
        self.assertEqual(self.server.received, [expected, expected])

    def test_env_optouts_suppress_prompt_and_send_without_changing_answer(self):
        for key in ("DO_NOT_TRACK", "RELAY_NO_PING"):
            with self.subTest(key=key), patch.dict(os.environ, {key: "1"}):
                self.assertEqual(self.activity(), ("", ""))
                self.assertIn("no", command(self.root, "ping", "on")[1])
                self.assertEqual(self.activity(), ("", ""))
                self.assertEqual(ping.read_state(self.root)["consent"], "yes")
        self.assertEqual(self.server.received, [])

    def test_http_failure_is_silent_and_consumes_the_week(self):
        self.server.response_code = 503
        command(self.root, "ping", "on")
        self.assertEqual(self.activity(), ("", ""))
        self.assertEqual(self.activity(), ("", ""))
        self.assertEqual(len(self.server.received), 1)
