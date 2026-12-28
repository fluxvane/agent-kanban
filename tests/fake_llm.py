"""In-process fake of an OpenAI-style chat service on loopback, for the smart create tests. It answers `answer`, or
`status` with an error body that must never reach a user. Standalone for a manual check:  python -m tests.fake_llm PORT
"""

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeLLM:
    def __init__(self, port=0):
        self.key = "sk-" + "fake" * 8  # assembled here: secret scanners stay quiet
        self.answer = "TITLE: Fix the upload\nTYPE: bug\n---\n## What happens\nIt hangs."
        self.finish = "stop"
        self.status = 200
        self.location = None
        self.raw = None  # an exact body instead of a well-formed answer
        self.garbled = False  # answer with something that is not HTTP
        self.hold = None  # an Event: the answer waits for it
        self.requests = []  # (path, headers, body)
        self.arrived = threading.Semaphore(0)
        self._srv = ThreadingHTTPServer(("127.0.0.1", port), self._handler())
        self._srv.daemon_threads = True
        self.port = self._srv.server_address[1]
        threading.Thread(target=self._srv.serve_forever, daemon=True).start()

    def env(self):
        return {
            "KANBAN_LLM_BASE_URL": f"http://127.0.0.1:{self.port}/v1",
            "KANBAN_LLM_API_KEY": self.key,
            "KANBAN_LLM_MODEL": "test-model",
        }

    def stop(self):
        if self.hold:
            self.hold.set()
        self._srv.shutdown()
        self._srv.server_close()

    def _handler(self):
        llm = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                llm.requests.append((self.path, dict(self.headers), None))
                self.send_response(200)
                self.end_headers()

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                llm.requests.append((self.path, dict(self.headers), body))
                llm.arrived.release()
                if llm.hold:
                    llm.hold.wait(10)
                if llm.garbled:
                    self.close_connection = True
                    self.wfile.write(b"not http\r\n\r\n")
                    return
                message = {"role": "assistant", "content": llm.answer}
                out = json.dumps({"choices": [{"message": message, "finish_reason": llm.finish}]}).encode()
                if llm.status != 200:
                    out = b'{"error":{"message":"internal detail of the service"}}'
                if llm.raw is not None:
                    out = llm.raw
                self.send_response(llm.status)
                if llm.location:
                    self.send_header("Location", llm.location)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                try:
                    self.wfile.write(out)
                except OSError:
                    pass  # the caller gave up waiting

        return Handler


if __name__ == "__main__":
    fake = FakeLLM(int(sys.argv[1]))
    print(json.dumps(fake.env()), flush=True)
    threading.Event().wait()
