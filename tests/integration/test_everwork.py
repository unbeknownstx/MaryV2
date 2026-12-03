import csv
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import threading
from types import SimpleNamespace

import pytest

from mary.ecosystem.manager import MaryEcosystem
from mary.integrations.everwork import EverWorkClient, EverWorkError
from mary.mobile.server import MaryRemoteMobileRuntime
from mary.productivity.command_center import CommandCenter
from mary.protocol.models import WorkspaceActionRequest
from scripts.run_everwork import check_ports


@pytest.fixture
def business(tmp_path, monkeypatch):
    leads = {}
    records = [{"id": "node/1", "name": "Clinic"}, {"id": "node/2", "name": "Bakery"}]
    receipt = "EW-SAMPLE"
    export = io.StringIO(newline="")
    writer = csv.writer(export)
    writer.writerow(["Reference", "Received at (UTC)", "Name", "Email", "Company", "City", "Notes", "Services", "Estimate (USD)"])
    writer.writerow([receipt, "2026-09-01", "Private contact", "private@example.test", "Store, Inc.", "Lancaster",
                     "Private notes", '[]', "330.00"])

    class Operator(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, status, body):
            self.send_response(status)
            self.end_headers()
            self.wfile.write((body if isinstance(body, str) else json.dumps(body)).encode())

        def do_GET(self):
            if not self.headers.get("Authorization", "").startswith("Basic "):
                return self.reply(401, {"error": "Sign in"})
            if self.path == "/api/admin/requests.csv":
                return self.reply(200, export.getvalue())
            if self.path == "/api/admin/leads":
                return self.reply(200, {"leads": list(leads.values())})
            if self.path == "/api/admin/awards?city=Kern+County":
                return self.reply(200, {"awards": [{"vendor": "County example"}]})
            self.reply(404, {"error": "Unknown request"})

        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/api/admin/leads/search":
                if data["location"] == "busy":
                    return self.reply(503, {"error": "Directory is busy."})
                return self.reply(200, {"leads": records})
            if self.path == "/api/admin/leads":
                if not data.get("id"):
                    return self.reply(400, {"error": "Missing ID"})
                if data.get("fail"):
                    return self.reply(503, {"error": "Save interrupted."})
                existing = data["id"] in leads
                leads.setdefault(data["id"], data)
                return self.reply(200 if existing else 201, {"lead": leads[data["id"]]})
            self.reply(404, {"error": "Unknown request"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Operator)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    monkeypatch.setenv("MARY_EVERWORK_PORT", str(server.server_port))
    monkeypatch.setenv("EVERWORK_ADMIN_PASSWORD", "test-only")
    try:
        yield EverWorkClient.configured(), records, CommandCenter(tmp_path / "command")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_partial_collection_retries_and_preserves_status(business):
    client, records, _ = business
    records[1]["fail"] = True
    with pytest.raises(EverWorkError, match="after 1 new saves"):
        client.collect("Lancaster, CA", 5, "retail")
    assert len(client.saved()["leads"]) == 1
    records[1].pop("fail")
    records.append({"name": "Invalid record"})
    assert client.collect("Lancaster, CA", 5, "retail") == {"found": 3, "added": 1, "existing": 1, "skipped": 1}
    assert len(client.saved()["leads"]) == 2


def test_followup_remains_unique_after_completion_and_restart(business):
    client, _, command = business
    quotes = client.perform("everwork.quotes", {}, command)["quotes"]
    assert quotes[0]["company"] == "Store, Inc."
    assert "Private" not in str(quotes) and "private@example.test" not in str(quotes)
    values = {"reference": quotes[0]["reference"]}
    added = client.perform("everwork.followup", values, command)
    assert added["created"] and "$330.00" in command.get(added["task_id"])["title"]
    command.complete_task(added["task_id"])
    reopened = CommandCenter(command.root)
    assert client.perform("everwork.followup", values, reopened) == {"created": False, "task_id": added["task_id"]}
    assert len(reopened.items) == 1
    with pytest.raises(EverWorkError, match="saved EverWork quote"):
        client.perform("everwork.followup", {"reference": "unknown"}, reopened)


def test_failed_task_save_leaves_retry_available(business, monkeypatch):
    client, _, command = business
    with monkeypatch.context() as patch:
        patch.setattr(command, "save", lambda: False)
        with pytest.raises(RuntimeError, match="storage"):
            client.perform("everwork.followup", {"reference": "EW-SAMPLE"}, command)
    assert not command.items
    assert client.perform("everwork.followup", {"reference": "EW-SAMPLE"}, command)["created"]


def test_web_action_reaches_the_workspace_and_returns_provider_failure(business):
    _, _, command = business
    ecosystem = SimpleNamespace(command=command)
    def workspace(action, values):
        model = WorkspaceActionRequest.from_dict({"action": action, "args": values})
        return MaryEcosystem.apply_workspace_action(ecosystem, model.action, model.args)
    surface = SimpleNamespace(client=SimpleNamespace(workspace_action=workspace))
    result = MaryRemoteMobileRuntime.bridge_call(surface, "everwork.awards", [{"city": "Kern County"}])
    assert result == {"ok": True, "awards": [{"vendor": "County example"}]}
    error = MaryRemoteMobileRuntime.bridge_call(surface, "everwork.collect", [{"location": "busy"}])
    assert error == {"ok": False, "error": "Directory is busy.", "status": 503}


def test_missing_service_is_actionable_and_other_workspace_actions_still_validate(monkeypatch):
    monkeypatch.delenv("MARY_EVERWORK_PORT", raising=False)
    ecosystem = SimpleNamespace(command=None)
    result = MaryEcosystem.apply_workspace_action(ecosystem, "everwork.saved")
    assert not result["ok"] and "launcher" in result["error"]
    assert WorkspaceActionRequest.from_dict({"action": "project.create"}).action == "project.create"


def test_launcher_rejects_colliding_ports():
    with pytest.raises(ValueError, match="different ports"):
        check_ports((8080, 8787, 8080))
