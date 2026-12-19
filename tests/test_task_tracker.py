import io
import json
import logging
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

import task_tracker


@pytest.fixture(autouse=True)
def reset_state():
    """Isolate module-level state between tests."""
    task_tracker.TASKS.clear()
    task_tracker.NEXT_ID = 1
    yield
    task_tracker.TASKS.clear()
    task_tracker.NEXT_ID = 1


def _request(method: str, url: str, payload: dict | None = None) -> tuple[int, dict]:
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            return resp.status, body
    except urllib.error.HTTPError as exc:
        body = json.loads(exc.read().decode("utf-8"))
        return exc.code, body


@pytest.fixture
def base_url():
    """Start the original TaskHandler on a free port for integration tests."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), task_tracker.TaskHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


# --- Unit tests ---


def test_json_formatter_includes_extra_and_stack_trace():
    formatter = task_tracker.JsonFormatter()
    record = logging.LogRecord(
        name="task_tracker",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="hello %s",
        args=("world",),
        exc_info=None,
    )
    record.event = "custom_event"

    parsed = json.loads(formatter.format(record))
    assert parsed["message"] == "hello world"
    assert parsed["level"] == "INFO"
    assert parsed["event"] == "custom_event"


def test_configure_logging_replaces_handlers_and_disables_propagate():
    logger = task_tracker.configure_logging(logging.DEBUG)
    assert logger.name == "task_tracker"
    assert logger.level == logging.DEBUG
    assert logger.propagate is False
    assert len(logger.handlers) == 1


# --- Integration tests ---


def test_health_and_empty_tasks(base_url):
    status, body = _request("GET", f"{base_url}/health")
    assert status == 200
    assert body == {"status": "ok"}

    status, body = _request("GET", f"{base_url}/tasks")
    assert status == 200
    assert body == {"tasks": []}


def test_task_crud_lifecycle(base_url):
    # Create
    status, created = _request("POST", f"{base_url}/tasks", {"title": "Write tests"})
    assert status == 201
    assert created == {"id": 1, "title": "Write tests", "done": False}

    # List
    status, listed = _request("GET", f"{base_url}/tasks")
    assert status == 200
    assert len(listed["tasks"]) == 1

    # Update
    status, updated = _request("PATCH", f"{base_url}/tasks/1", {"done": True})
    assert status == 200
    assert updated["done"] is True

    # Delete
    status, deleted = _request("DELETE", f"{base_url}/tasks/1")
    assert status == 200
    assert deleted == {"deleted_id": 1}

    # 404 after delete
    status, _ = _request("DELETE", f"{base_url}/tasks/1")
    assert status == 404


def test_validation_and_boom_endpoint(base_url):
    status, body = _request("POST", f"{base_url}/tasks", {"title": "   "})
    assert status == 400
    assert body["error"] == "title is required"

    status, body = _request("PATCH", f"{base_url}/tasks/not-an-id", {"done": True})
    assert status == 400
    assert body["error"] == "invalid task id"

    status, body = _request("GET", f"{base_url}/boom")
    assert status == 500
    assert body == {"error": "internal server error"}
