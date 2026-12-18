"""Tests for serve.py, the local server behind the board page."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import serve  # noqa: E402

PORT = serve.PORT
HOST = "127.0.0.1:%d" % PORT


def write_hook(state, session, *records):
    os.makedirs(os.path.join(state, "hooks"), exist_ok=True)
    with open(os.path.join(state, "hooks", session + ".jsonl"), "a") as f:
        for record in records:
            f.write(json.dumps(record) + "\n")


def asking(ask):
    """A question a session asked a minute ago."""
    asked = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() - 60))
    return {"ts": asked, "kind": "box", "ask": ask, "actions": ["Yes"], "blocked": False, "recap": "Did it."}


class Respond(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = self.tmp.name
        write_hook(self.state, "local_a", asking("Push?"))
        # No test reads this machine's running sessions or the app's records of them.
        for name in ("REGISTRY", "APP_STORE"):
            elsewhere = unittest.mock.patch.object(serve.monitor_lib, name, os.path.join(self.state, name))
            elsewhere.start()
            self.addCleanup(elsewhere.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def respond(self, method, path, host=HOST):
        return serve.respond(self.state, PORT, method, path, host)

    def test_the_page(self):
        status, content_type, body = self.respond("GET", "/")
        self.assertEqual((status, content_type), (200, "text/html; charset=utf-8"))
        with open(os.path.join(ROOT, "board.html"), "rb") as f:
            self.assertEqual(body, f.read())

    def test_the_board(self):
        status, content_type, body = self.respond("GET", "/board.json")
        self.assertEqual((status, content_type), (200, "application/json"))
        board = json.loads(body)
        self.assertEqual([(row["sessionId"], row["what"]) for row in board["rows"]], [("local_a", '"Push?"')])

    def test_a_dismissal(self):
        self.assertEqual(self.respond("POST", "/dismiss/local_a")[0], 204)
        self.assertEqual(json.loads(self.respond("GET", "/board.json")[2])["rows"], [])

    def test_what_is_refused(self):
        cases = [
            ("GET", "/board.json", "evil.example:%d" % PORT, 403),
            ("GET", "/board.json", "127.0.0.1:1", 403),
            ("GET", "/board.json", None, 403),
            ("GET", "/board.json", "localhost:%d" % PORT, 200),
            ("GET", "/other", HOST, 404),
            ("GET", "/dismiss/local_a", HOST, 404),
            ("POST", "/board.json", HOST, 404),
            ("POST", "/dismiss/..%2Fmonitor", HOST, 404),
            ("POST", "/dismiss/not-a-session", HOST, 404),
        ]
        for method, path, host, expected in cases:
            with self.subTest(method=method, path=path, host=host):
                self.assertEqual(self.respond(method, path, host)[0], expected)
        self.assertFalse(os.path.exists(os.path.join(self.state, "page")))


class RealServer(unittest.TestCase):
    def test_a_folder_with_no_hook_records_is_refused(self):
        with tempfile.TemporaryDirectory() as not_a_state_folder, contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(serve.main(["serve.py", not_a_state_folder, "0"]), 2)
        self.assertIn(not_a_state_folder, stderr.getvalue())

    def test_the_server_answers_on_its_port(self):
        with tempfile.TemporaryDirectory() as state:
            write_hook(state, "local_a", asking("Push?"))
            server = subprocess.Popen(
                [sys.executable, os.path.join(ROOT, "serve.py"), state, "0"],
                stdout=subprocess.PIPE,
                text=True,
                env=dict(os.environ, HOME=state),  # so it reads no running sessions of this machine
            )
            try:
                url = server.stdout.readline().split()[-1]
                self.assertTrue(url.startswith("http://127.0.0.1:"), url)
                with urllib.request.urlopen(url + "board.json", timeout=5) as response:
                    self.assertEqual([row["sessionId"] for row in json.load(response)["rows"]], ["local_a"])
                request = urllib.request.Request(url + "dismiss/local_a", method="POST")
                with urllib.request.urlopen(request, timeout=5) as response:
                    self.assertEqual(response.status, 204)
                with urllib.request.urlopen(url + "board.json", timeout=5) as response:
                    self.assertEqual(json.load(response)["rows"], [])
                with self.assertRaises(urllib.error.HTTPError) as refused:
                    urllib.request.urlopen(urllib.request.Request(url + "board.json", headers={"Host": "evil.example"}), timeout=5)
                self.assertEqual(refused.exception.code, 403)
            finally:
                server.terminate()
                server.wait(timeout=5)
                server.stdout.close()


if __name__ == "__main__":
    unittest.main()
