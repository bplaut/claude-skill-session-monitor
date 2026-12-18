#!/usr/bin/python3
"""The board page's local server: shows your sessions and which are waiting on you, with no model in between.

    /usr/bin/python3 serve.py <state> [port]

It serves board.html, which asks it every few seconds for its rows, decided
from the hook records by the same code the monitor uses, and tells it when
you dismiss one. It listens on this machine only.
"""

import http.server
import json
import os
import sys

import monitor_lib

PORT = 8377
HERE = os.path.dirname(os.path.abspath(__file__))


def respond(state, port, method, path, host):
    """The status, content type and body for one request.

    A browser sends the host it was asked for, so a page on another site that
    reaches this port by a name of its own is refused.
    """
    if host not in ("127.0.0.1:%d" % port, "localhost:%d" % port):
        return 403, "text/plain", b"refused\n"
    if method == "GET" and path == "/":
        with open(os.path.join(HERE, "board.html"), "rb") as f:
            return 200, "text/html; charset=utf-8", f.read()
    if method == "GET" and path == "/board.json":
        return 200, "application/json", json.dumps(monitor_lib.page_board(state)).encode()
    if method == "POST" and path.startswith("/dismiss/"):
        session = path[len("/dismiss/") :]
        if monitor_lib.SESSION_ID.match(session):
            monitor_lib.page_dismiss(state, session)
            return 204, "text/plain", b""
    return 404, "text/plain", b"not found\n"


def handler(state, port):
    class Handler(http.server.BaseHTTPRequestHandler):
        def answer(self):
            status, content_type, body = respond(state, port, self.command, self.path, self.headers.get("Host"))
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = answer

        def log_message(self, *args):
            # The page asks every few seconds; a line per request would bury the terminal.
            pass

    return Handler


def main(argv):
    if len(argv) not in (2, 3):
        print(__doc__, file=sys.stderr)
        return 2
    state = argv[1]
    # A wrong path would otherwise draw an empty board that looks like nothing is waiting.
    if not os.path.isdir(os.path.join(state, "hooks")):
        print("No hook records under %s. Check the path; on a new install, send a prompt in any session first." % state, file=sys.stderr)
        return 2
    # Port 0 takes any free port, so the handler is made once the port is known.
    server = http.server.ThreadingHTTPServer(("127.0.0.1", int(argv[2]) if len(argv) == 3 else PORT), None)
    port = server.server_address[1]
    server.RequestHandlerClass = handler(state, port)
    print("Board: http://127.0.0.1:%d/" % port, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
