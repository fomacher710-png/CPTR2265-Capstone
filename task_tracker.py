import json
import logging
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse


class JsonFormatter(logging.Formatter):
    """Formats log records as single-line JSON objects."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": self.formatTime(record, self.datefmt),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }

        for key, value in record.__dict__.items():
            if key not in {
                "name",
                "msg",
                "args",
                "levelname",
                "levelno",
                "pathname",
                "filename",
                "module",
                "exc_info",
                "exc_text",
                "stack_info",
                "lineno",
                "funcName",
                "created",
                "msecs",
                "relativeCreated",
                "thread",
                "threadName",
                "processName",
                "process",
                "message",
            }:
                payload[key] = value

        if record.exc_info:
            payload["stack_trace"] = self.formatException(record.exc_info)

        return json.dumps(payload, default=str)


def configure_logging(level: int = logging.INFO) -> logging.Logger:
    logger = logging.getLogger("task_tracker")
    logger.setLevel(level)
    logger.handlers.clear()
    logger.propagate = False

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    logger.addHandler(handler)
    return logger


logger = configure_logging()
TASKS: list[dict] = []
NEXT_ID = 1
TASKS_LOCK = threading.Lock()


class TaskHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args) -> None:
        # Suppress default BaseHTTPRequestHandler stderr logs in favor of structured JSON
        return

    def _send_json(self, status_code: int, body: dict | list) -> int:
        raw = json.dumps(body).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)
        return status_code

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def _dispatch(self) -> int:
        global NEXT_ID
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/health" and self.command == "GET":
            return self._send_json(200, {"status": "ok"})

        if path == "/tasks" and self.command == "GET":
            with TASKS_LOCK:
                snapshot = [dict(t) for t in TASKS]
            return self._send_json(200, {"tasks": snapshot})

        if path == "/tasks" and self.command == "POST":
            data = self._read_json_body()
            title = str(data.get("title", "")).strip()
            if not title:
                return self._send_json(400, {"error": "title is required"})
            with TASKS_LOCK:
                task = {"id": NEXT_ID, "title": title, "done": False}
                NEXT_ID += 1
                TASKS.append(task)
                task_copy = dict(task)
            logger.info("Task created", extra={"event": "task_created", "task_id": task_copy["id"]})
            return self._send_json(201, task_copy)

        if path.startswith("/tasks/") and self.command in {"PATCH", "DELETE"}:
            parts = path.strip("/").split("/")
            if len(parts) != 2 or not parts[1].isdigit():
                return self._send_json(400, {"error": "invalid task id"})
            task_id = int(parts[1])

            if self.command == "PATCH":
                data = self._read_json_body()
                with TASKS_LOCK:
                    task = next((t for t in TASKS if t["id"] == task_id), None)
                    if not task:
                        return self._send_json(404, {"error": "task not found"})
                    if "done" in data:
                        task["done"] = bool(data["done"])
                    if "title" in data and str(data["title"]).strip():
                        task["title"] = str(data["title"]).strip()
                    task_copy = dict(task)
                return self._send_json(200, task_copy)

            if self.command == "DELETE":
                with TASKS_LOCK:
                    task = next((t for t in TASKS if t["id"] == task_id), None)
                    if not task:
                        return self._send_json(404, {"error": "task not found"})
                    TASKS.remove(task)
                return self._send_json(200, {"deleted_id": task_id})

        if path == "/boom" and self.command == "GET":
            raise RuntimeError("Simulated failure for stack trace logging")

        return self._send_json(404, {"error": "not found"})

    def handle_one_request(self) -> None:
        start = time.perf_counter()
        status_code = 500
        path = urlparse(self.path).path if getattr(self, "path", None) else ""
        method = getattr(self, "command", "UNKNOWN")

        try:
            self.raw_requestline = self.rfile.readline(65537)
            if not self.raw_requestline:
                self.close_connection = True
                return
            if not self.parse_request():
                status_code = 400
                return
            path = urlparse(self.path).path
            method = self.command
            status_code = self._dispatch()
        except Exception as exc:
            status_code = 500
            logger.error(
                "Unhandled exception while processing request",
                exc_info=True,
                extra={
                    "event": "unhandled_error",
                    "method": method,
                    "path": path,
                    "error_type": type(exc).__name__,
                },
            )
            try:
                self._send_json(500, {"error": "internal server error"})
            except Exception:
                pass
        finally:
            latency_ms = round((time.perf_counter() - start) * 1000, 2)
            log_fn = logger.warning if status_code >= 400 else logger.info
            log_fn(
                "HTTP request completed",
                extra={
                    "event": "http_request",
                    "method": method,
                    "path": path,
                    "status_code": status_code,
                    "latency_ms": latency_ms,
                },
            )


def run_server(host: str | None = None, port: int | None = None) -> None:
    bind_host = host or os.getenv("HOST", "0.0.0.0")
    bind_port = port or int(os.getenv("PORT", "8000"))
    server = ThreadingHTTPServer((bind_host, bind_port), TaskHandler)
    logger.info(
        "Task tracker service starting",
        extra={"event": "app_startup", "host": bind_host, "port": bind_port},
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Task tracker service stopping", extra={"event": "app_shutdown"})
    finally:
        server.server_close()


if __name__ == "__main__":
    run_server()
