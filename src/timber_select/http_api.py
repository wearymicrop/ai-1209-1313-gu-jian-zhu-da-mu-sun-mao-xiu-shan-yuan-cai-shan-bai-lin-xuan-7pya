"""Stdlib ThreadingHTTPServer API for versioned timber selection and parity diagnostics."""

from __future__ import annotations

import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import urlparse

from timber_select.archive_db import CommitTokenConflictError, EditionConflictError
from timber_select.fit_accum import EditionMismatchError
from timber_select.pipeline import TimberSelectionPipeline
from timber_select.selection_audit import SelectionAuditor

RouteHandler = Callable[[dict[str, Any]], tuple[int, dict[str, Any]]]


class TimberApiApp:
    """In-process and HTTP request dispatcher backed by TimberSelectionPipeline."""

    def __init__(self, pipeline: TimberSelectionPipeline) -> None:
        self._pipeline = pipeline
        self._route_table: dict[tuple[str, str], RouteHandler] = {
            ("GET", "/healthz"): self._on_healthz,
            ("GET", "/routes"): self._on_routes,
            ("GET", "/v1/timber/ledger"): self._on_ledger,
            ("POST", "/v1/timber/select"): self._on_select,
            ("POST", "/v1/timber/retract"): self._on_retract,
            ("POST", "/v1/timber/parity-check"): self._on_parity,
            ("POST", "/v1/timber/edition"): self._on_switch_edition,
            ("POST", "/v1/timber/dispatch-plan"): self._on_dispatch_plan,
        }

    @property
    def pipeline(self) -> TimberSelectionPipeline:
        return self._pipeline

    def dispatch(
        self,
        method: str,
        raw_path: str,
        body_bytes: bytes = b"",
    ) -> tuple[int, dict[str, Any]]:
        """Execute a single API call synchronously without network sockets."""
        parsed = urlparse(raw_path)
        verb = method.upper().strip()
        handler = self._route_table.get((verb, parsed.path))
        if handler is None:
            return int(HTTPStatus.NOT_FOUND), {
                "error": "route_not_found",
                "method": verb,
                "path": parsed.path,
            }

        payload: dict[str, Any] = {}
        if body_bytes:
            try:
                decoded = json.loads(body_bytes.decode("utf-8"))
                if not isinstance(decoded, dict):
                    return int(HTTPStatus.BAD_REQUEST), {"error": "json_body_must_be_object"}
                payload = decoded
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                return int(HTTPStatus.BAD_REQUEST), {"error": f"invalid_json: {exc}"}

        try:
            return handler(payload)
        except EditionConflictError as exc:
            return int(HTTPStatus.CONFLICT), {"error": "edition_conflict", "detail": str(exc)}
        except CommitTokenConflictError as exc:
            # Reused token with swapped material/edition, or live checkpoint identity collision.
            return int(HTTPStatus.BAD_REQUEST), {"error": "commit_token_conflict", "detail": str(exc)}
        except (EditionMismatchError, KeyError, ValueError) as exc:
            return int(HTTPStatus.BAD_REQUEST), {"error": "validation_error", "detail": str(exc)}

    def _on_healthz(self, _payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return int(HTTPStatus.OK), {
            "status": "ok",
            "service": "timber_select",
            "edition_tag": self._pipeline.active_edition.edition_tag,
        }

    def _on_routes(self, _payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        entries = [
            {"method": method, "path": path}
            for method, path in sorted(self._route_table.keys(), key=lambda x: (x[1], x[0]))
        ]
        return int(HTTPStatus.OK), {"routes": entries}

    def _on_ledger(self, _payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return int(HTTPStatus.OK), self._pipeline.ledger_snapshot()

    def _on_select(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        records = payload.get("records")
        if records is None:
            records = self._pipeline.load_sample_records()
        if not isinstance(records, list):
            raise ValueError("records must be a list of timber entries")
        micro_size = int(payload.get("micro_size", 3))
        commit_token = payload.get("commit_token")
        expected_rev = payload.get("expected_rev")
        result = self._pipeline.run_selection(
            raw_records=records,
            micro_size=micro_size,
            commit_token=str(commit_token) if commit_token else None,
            expected_rev=int(expected_rev) if expected_rev is not None else None,
        )
        return int(HTTPStatus.OK), result

    def _on_retract(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        yard_code = str(payload.get("yard_code") or "").strip()
        if not yard_code:
            raise ValueError("yard_code is required for retraction")
        reason = str(payload.get("reason") or "late_decay_report")
        records = payload.get("records")
        if records is None:
            records = self._pipeline.load_sample_records()
        result = self._pipeline.retract_yard(yard_code, reason, records)
        return int(HTTPStatus.OK), result

    def _on_parity(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        records = payload.get("records")
        if records is None:
            records = self._pipeline.load_sample_records()
        micro_size = int(payload.get("micro_size", 3))
        auditor = SelectionAuditor(self._pipeline.active_edition)
        report = auditor.run_five_way_parity(records, micro_size=micro_size)
        return int(HTTPStatus.OK), {
            "edition_tag": report.edition_tag,
            "passed": report.passed,
            "ranking_identical": report.ranking_identical,
            "max_score_drift": report.max_score_drift,
            "max_weight_drift": report.max_weight_drift,
            "modes": [snap.mode_name for snap in report.snapshots],
        }

    def _on_switch_edition(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        edition_tag = str(payload.get("edition_tag") or "").strip()
        if not edition_tag:
            raise ValueError("edition_tag is required")
        return int(HTTPStatus.OK), self._pipeline.switch_edition(edition_tag)

    def _on_dispatch_plan(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        queue = payload.get("queue")
        if not isinstance(queue, list):
            raise ValueError("queue must be a list of batch work items")
        return int(HTTPStatus.OK), self._pipeline.plan_batch_dispatch(queue)


def build_http_server(
    pipeline: TimberSelectionPipeline,
    host: str = "127.0.0.1",
    port: int = 8000,
) -> ThreadingHTTPServer:
    """Create a configured ThreadingHTTPServer bound to the TimberApiApp."""
    app = TimberApiApp(pipeline)

    class _TimberRequestHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self._handle("GET")

        def do_POST(self) -> None:
            self._handle("POST")

        def _handle(self, method: str) -> None:
            content_len = int(self.headers.get("Content-Length", "0") or "0")
            body = self.rfile.read(content_len) if content_len > 0 else b""
            status_code, payload = app.dispatch(method, self.path, body)
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer((host, port), _TimberRequestHandler)
    server.app = app  # type: ignore[attr-defined]
    return server
