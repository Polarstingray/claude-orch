import logging
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from claude_orch.config import NotificationConfig
from claude_orch.events import ApprovalRequested, EventBus
from claude_orch.observability import (
    ApprovalNotice,
    NotificationBackend,
    NotificationService,
    WebhookBackend,
    backends_from_config,
)


class Recorder(NotificationBackend):
    name = "rec"

    def __init__(self):
        self.sent = []

    def send(self, notice):
        self.sent.append(notice)


class Broken(NotificationBackend):
    name = "broken"

    def send(self, notice):
        raise ConnectionError("https://secret.example/topic-token unreachable")


def test_fanout_survives_broken_backend(caplog):
    bus = EventBus()
    rec = Recorder()
    NotificationService([Broken(), rec], bus, background=False)
    with caplog.at_level(logging.WARNING):
        bus.publish(ApprovalRequested("r1", approval_id="ap-1", kind="retry_ceiling", title="node a failed",
                                      payload={"node_id": "a", "attempts": [1, 2, 3]}))
    assert len(rec.sent) == 1
    assert "claude-orch approve ap-1" in rec.sent[0].body and "attempts" not in rec.sent[0].body
    assert "secret" not in caplog.text and "ConnectionError" in caplog.text


def test_webhook_posts(tmp_path):
    got = {}

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            got["title"] = self.headers["Title"]
            got["auth"] = self.headers["Authorization"]
            got["body"] = self.rfile.read(int(self.headers["Content-Length"])).decode()
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=srv.handle_request)
    t.start()
    wb = WebhookBackend(f"http://127.0.0.1:{srv.server_port}/topic", {"Authorization": "Bearer x"})
    wb.send(ApprovalNotice("r1", "approve plan", "body text"))
    t.join(5)
    srv.server_close()
    assert got == {"title": "claude-orch: approve plan", "auth": "Bearer x", "body": "body text"}
    assert "127.0.0.1" not in repr(wb)


def test_backends_from_config():
    assert [b.name for b in backends_from_config(NotificationConfig(desktop=True, webhook_url="http://x"))] == \
        ["desktop", "webhook"]
    assert backends_from_config(NotificationConfig(desktop=False)) == []
