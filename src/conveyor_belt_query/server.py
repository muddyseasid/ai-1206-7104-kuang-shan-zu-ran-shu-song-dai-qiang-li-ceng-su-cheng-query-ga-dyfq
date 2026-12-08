"""Standard-library HTTP JSON API server and pure in-memory router dispatcher."""

from __future__ import annotations

import json
import os
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from conveyor_belt_query.antistatic_gate import PolicyWindowTimestampError, SafetyWindowPublishError
from conveyor_belt_query.belt_engine import ConveyorBeltEngine
from conveyor_belt_query.belt_rank_cal import CalibrationInputError
from conveyor_belt_query.cover_lexicon_hub import EditionNotFoundError, StaleEditionError
from conveyor_belt_query.ply_strength_norm import BeltSpecParseError


ROUTE_MANIFEST = [
    {"method": "GET", "path": "/healthz", "summary": "Liveness and active lexicon edition status"},
    {"method": "GET", "path": "/routes", "summary": "Registered HTTP API routes"},
    {"method": "POST", "path": "/api/belt/rewrite", "summary": "Full query rewrite, gating, and calibrated ranking"},
    {"method": "POST", "path": "/api/belt/normalize", "summary": "Lexical clean and ply/strength/cover normalization"},
    {"method": "POST", "path": "/api/belt/antistatic-check", "summary": "Underground antistatic and flame-grade check"},
    {"method": "GET", "path": "/api/lexicon/state", "summary": "Active cover lexicon snapshot and downstream caches"},
    {"method": "POST", "path": "/api/lexicon/publish", "summary": "Publish next cover lexicon edition with optimistic lock"},
    {"method": "POST", "path": "/api/lexicon/rollback", "summary": "Roll back active lexicon to an earlier version"},
    {"method": "POST", "path": "/api/belt/probe", "summary": "Offline MRR, NDCG@k, and Recall@k probe"},
    {"method": "GET", "path": "/api/receipts/chain", "summary": "SHA-256 hash-chain receipt log and integrity report"},
]


class RequestValidationError(ValueError):
    """Raised when an HTTP request body or query parameter fails validation."""


def _require_dict(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise RequestValidationError("JSON body must be an object")
    return payload


def _require_non_empty_str(body: dict[str, Any], field: str) -> str:
    val = body.get(field)
    if not isinstance(val, str) or not val.strip():
        raise RequestValidationError(f"Field '{field}' must be a non-empty string")
    return val


def _optional_positive_int(body: dict[str, Any], field: str, default: int) -> int:
    val = body.get(field, default)
    if isinstance(val, bool) or not isinstance(val, int) or val < 1:
        raise RequestValidationError(f"Field '{field}' must be an integer >= 1")
    return val


def _optional_non_negative_float(body: dict[str, Any], field: str) -> float | None:
    val = body.get(field)
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, (int, float)) or float(val) < 0.0:
        raise RequestValidationError(f"Field '{field}' must be a non-negative number")
    return float(val)


class BeltHttpApp:
    """Stateless HTTP route dispatcher backed by ConveyorBeltEngine."""

    def __init__(self, engine: ConveyorBeltEngine) -> None:
        self.engine = engine

    def dispatch(
        self,
        method: str,
        raw_path: str,
        payload: Any = None,
    ) -> tuple[int, dict[str, Any]]:
        """Dispatch HTTP method + path and return (status_code, json_payload)."""
        parsed = urlparse(raw_path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        upper_method = method.upper()

        try:
            if upper_method == "GET" and path == "/healthz":
                active = self.engine.lexicon_hub.get_active_edition()
                return HTTPStatus.OK, {
                    "status": "ok",
                    "service": "conveyor_belt_query",
                    "active_edition": active.version_num,
                    "config_hash": active.config_hash,
                }

            if upper_method == "GET" and path == "/routes":
                return HTTPStatus.OK, {"routes": ROUTE_MANIFEST}

            if upper_method == "GET" and path == "/api/lexicon/state":
                return HTTPStatus.OK, self.engine.get_lexicon_state()

            if upper_method == "GET" and path == "/api/receipts/chain":
                limit_raw = qs.get("limit", ["100"])[0]
                try:
                    limit = int(limit_raw)
                except ValueError as exc:
                    raise RequestValidationError("Query parameter 'limit' must be an integer") from exc
                if limit < 1 or limit > 10000:
                    raise RequestValidationError("Query parameter 'limit' must be between 1 and 10000")
                return HTTPStatus.OK, self.engine.get_receipt_chain(limit=limit)

            if upper_method == "POST" and path == "/api/belt/normalize":
                body = _require_dict(payload)
                query = _require_non_empty_str(body, "query")
                return HTTPStatus.OK, self.engine.normalize_query(query)

            if upper_method == "POST" and path == "/api/belt/antistatic-check":
                body = _require_dict(payload)
                query = _require_non_empty_str(body, "query")
                mine_zone = _require_non_empty_str(body, "mine_zone")
                resistance = _optional_non_negative_float(body, "surface_resistance_ohm")
                eval_utc = body.get("eval_utc")
                if eval_utc is not None and not isinstance(eval_utc, str):
                    raise RequestValidationError("Field 'eval_utc' must be an ISO-8601 string")
                return HTTPStatus.OK, self.engine.check_antistatic(
                    raw_query=query,
                    mine_zone=mine_zone,
                    surface_resistance_ohm=resistance,
                    eval_utc=eval_utc,
                )

            if upper_method == "POST" and path == "/api/belt/rewrite":
                body = _require_dict(payload)
                query = _require_non_empty_str(body, "query")
                mine_zone = body.get("mine_zone", "underground_gassy")
                if not isinstance(mine_zone, str) or not mine_zone.strip():
                    raise RequestValidationError("Field 'mine_zone' must be a non-empty string")
                beam_width = _optional_positive_int(body, "beam_width", default=4)
                resistance = _optional_non_negative_float(body, "surface_resistance_ohm")
                eval_utc = body.get("eval_utc")
                if eval_utc is not None and not isinstance(eval_utc, str):
                    raise RequestValidationError("Field 'eval_utc' must be an ISO-8601 string")
                temp = body.get("temperature")
                if temp is not None and (isinstance(temp, bool) or not isinstance(temp, (int, float)) or float(temp) <= 0):
                    raise RequestValidationError("Field 'temperature' must be a positive number")
                logits_override = body.get("logits_override")
                if logits_override is not None:
                    if not isinstance(logits_override, list) or not logits_override or not all(
                        not isinstance(x, bool) and isinstance(x, (int, float)) for x in logits_override
                    ):
                        raise RequestValidationError("Field 'logits_override' must be a non-empty list of numbers")
                return HTTPStatus.OK, self.engine.rewrite_query(
                    raw_query=query,
                    mine_zone=mine_zone,
                    beam_width=beam_width,
                    eval_utc=eval_utc,
                    surface_resistance_ohm=resistance,
                    temperature=float(temp) if temp is not None else None,
                    logits_override=logits_override,
                )

            if upper_method == "POST" and path == "/api/lexicon/publish":
                body = _require_dict(payload)
                expected_v = body.get("expected_version")
                if isinstance(expected_v, bool) or not isinstance(expected_v, int) or expected_v < 0:
                    raise RequestValidationError("Field 'expected_version' must be a non-negative integer")
                lex_payload = body.get("payload")
                if not isinstance(lex_payload, dict):
                    raise RequestValidationError("Field 'payload' must be a JSON object")
                author = _require_non_empty_str(body, "author")
                note = str(body.get("note", ""))
                tag = body.get("edition_tag")
                if tag is not None and not isinstance(tag, str):
                    raise RequestValidationError("Field 'edition_tag' must be a string")
                safety_windows = body.get("safety_windows")
                if safety_windows is not None and not isinstance(safety_windows, list):
                    raise RequestValidationError("Field 'safety_windows' must be a list")
                return HTTPStatus.OK, self.engine.publish_lexicon(
                    expected_version=expected_v,
                    payload=lex_payload,
                    author=author,
                    note=note,
                    edition_tag=tag,
                    safety_windows=safety_windows,
                )

            if upper_method == "POST" and path == "/api/lexicon/rollback":
                body = _require_dict(payload)
                expected_v = body.get("expected_version")
                target_v = body.get("target_version")
                if isinstance(expected_v, bool) or not isinstance(expected_v, int) or expected_v < 0:
                    raise RequestValidationError("Field 'expected_version' must be a non-negative integer")
                if isinstance(target_v, bool) or not isinstance(target_v, int) or target_v < 1:
                    raise RequestValidationError("Field 'target_version' must be a positive integer")
                author = _require_non_empty_str(body, "author")
                note = str(body.get("note", ""))
                assessment_utc = body.get("assessment_utc")
                if assessment_utc is not None and not isinstance(assessment_utc, str):
                    raise RequestValidationError("Field 'assessment_utc' must be an ISO-8601 string")
                return HTTPStatus.OK, self.engine.rollback_lexicon(
                    expected_version=expected_v,
                    target_version=target_v,
                    author=author,
                    note=note,
                    assessment_utc=assessment_utc,
                )

            if upper_method == "POST" and path == "/api/belt/probe":
                body = _require_dict(payload if payload is not None else {})
                k = _optional_positive_int(body, "k", default=5)
                cases = body.get("cases")
                if cases is not None and (not isinstance(cases, list) or not cases):
                    raise RequestValidationError("Field 'cases' must be a non-empty list")
                return HTTPStatus.OK, self.engine.run_probe(cases=cases, k=k)

            return HTTPStatus.NOT_FOUND, {"error": f"Route not found: {upper_method} {path}", "reason_code": "NOT_FOUND"}

        except StaleEditionError as exc:
            return HTTPStatus.CONFLICT, {
                "error": str(exc),
                "reason_code": "STALE_EDITION_VERSION",
                "expected_version": exc.expected_version,
                "actual_version": exc.actual_version,
            }
        except EditionNotFoundError as exc:
            return HTTPStatus.NOT_FOUND, {"error": str(exc), "reason_code": "EDITION_NOT_FOUND"}
        except SafetyWindowPublishError as exc:
            return HTTPStatus.BAD_REQUEST, {
                "error": str(exc),
                "reason_code": exc.reason_code,
                **exc.to_dict(),
            }
        except (
            RequestValidationError,
            BeltSpecParseError,
            PolicyWindowTimestampError,
            CalibrationInputError,
            ValueError,
            TypeError,
        ) as exc:
            return HTTPStatus.BAD_REQUEST, {
                "error": str(exc),
                "reason_code": "INVALID_REQUEST",
            }


def create_app(
    db_path: str | Path = ":memory:",
    config_dir: str | Path | None = None,
    sample_data_dir: str | Path | None = None,
) -> BeltHttpApp:
    """Create a BeltHttpApp instance with its own engine and store."""
    engine = ConveyorBeltEngine(db_path=db_path, config_dir=config_dir, sample_data_dir=sample_data_dir)
    return BeltHttpApp(engine)


def make_http_handler(app: BeltHttpApp) -> type[BaseHTTPRequestHandler]:
    """Build a BaseHTTPRequestHandler subclass bound to BeltHttpApp."""

    class _BeltRequestHandler(BaseHTTPRequestHandler):
        def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            status, data = app.dispatch("GET", self.path, None)
            self._send_json(status, data)

        def do_POST(self) -> None:
            length_hdr = self.headers.get("Content-Length", "0")
            try:
                length = int(length_hdr)
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid Content-Length", "reason_code": "INVALID_REQUEST"})
                return
            if length == 0:
                payload: Any = {}
            else:
                raw_bytes = self.rfile.read(length)
                try:
                    payload = json.loads(raw_bytes.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": f"Malformed JSON payload: {exc}", "reason_code": "INVALID_JSON"},
                    )
                    return
            status, data = app.dispatch("POST", self.path, payload)
            self._send_json(status, data)

        def log_message(self, format: str, *args: object) -> None:
            return

    return _BeltRequestHandler


def run_server(
    host: str | None = None,
    port: int | None = None,
    db_path: str | Path | None = None,
) -> None:
    """Start ThreadingHTTPServer serving the conveyor belt JSON API."""
    bind_host = host or os.environ.get("BELT_HTTP_HOST", "0.0.0.0")
    bind_port = int(port if port is not None else os.environ.get("BELT_HTTP_PORT", "8000"))
    db = db_path or os.environ.get("BELT_DB_PATH", "/app/data/conveyor_belt_query.sqlite")
    app = create_app(db_path=db)
    server = ThreadingHTTPServer((bind_host, bind_port), make_http_handler(app))
    try:
        server.serve_forever()
    finally:
        server.server_close()
        app.engine.close()


if __name__ == "__main__":
    run_server()
