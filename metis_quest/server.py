"""Zero-CDN local-first HTTP server for Metis Quest (pure Python stdlib)."""

from __future__ import annotations

import json
import re
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from metis_quest.cartridges import BUILTIN_CARTRIDGE_IDS
from metis_quest.engine import EngineError, MetisEngine
from metis_quest.json_guard import StrictJSONError, strict_loads
from metis_quest.ledger import LedgerError

WEB_DIR = Path(__file__).resolve().parent / "web"
MAX_BODY_BYTES = 32768

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_TILE_ROUTE_RE = re.compile(r"^/api/tile/([A-Z]{2,8}-[A-Z]{2,10}-[0-9]{3})$", re.ASCII)

_STATIC_FILES: dict[str, tuple[str, str]] = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
}

_CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "base-uri 'none'; "
    "frame-ancestors 'none'"
)


def _is_loopback_host(host_header: str) -> bool:
    if not host_header:
        return False
    raw = host_header.strip().lower()
    if raw.startswith("["):
        end = raw.find("]")
        if end == -1:
            return False
        host_only = raw[1:end]
        rest = raw[end + 1 :]
        if rest and (not rest.startswith(":") or not rest[1:].isdigit()):
            return False
        return host_only in _LOOPBACK_HOSTS
    if ":" in raw:
        host_only, port_s = raw.split(":", 1)
        if not port_s.isdigit():
            return False
    else:
        host_only = raw
    return host_only in _LOOPBACK_HOSTS


def _is_loopback_origin(origin_header: str | None) -> bool:
    if not origin_header:
        return True
    try:
        parsed = urlsplit(origin_header.strip())
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    return (parsed.hostname or "").lower() in _LOOPBACK_HOSTS


class MetisHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], engine: MetisEngine) -> None:
        self.engine = engine
        super().__init__(server_address, _MetisRequestHandler)


class _MetisRequestHandler(BaseHTTPRequestHandler):
    server: MetisHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        # Suppress default stderr logging unless explicitly overridden.
        return

    def _send_security_headers(self) -> None:
        self.send_header("Content-Security-Policy", _CSP_HEADER)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self._send_security_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(payload, sort_keys=True, ensure_ascii=True, allow_nan=False).encode("ascii")
        self._send_bytes(status, body, "application/json; charset=utf-8", extra_headers=extra_headers)

    def _send_error_json(self, status: int, code: str, message: str) -> None:
        self._send_json(
            status,
            {
                "ok": False,
                "error_code": code,
                "message": message,
                "certifies_zero_unknowns": False,
            },
        )

    def _read_strict_json_body(self) -> dict[str, Any] | None:
        host = self.headers.get("Host", "")
        if not _is_loopback_host(host):
            self._send_error_json(HTTPStatus.FORBIDDEN, "FORBIDDEN_HOST", "Loopback Host header required.")
            return None
        origin = self.headers.get("Origin")
        if not _is_loopback_origin(origin):
            self._send_error_json(HTTPStatus.FORBIDDEN, "FORBIDDEN_ORIGIN", "Loopback Origin header required.")
            return None

        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            self._send_error_json(
                HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                "UNSUPPORTED_MEDIA_TYPE",
                "Content-Type must be application/json.",
            )
            return None

        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            self._send_error_json(HTTPStatus.LENGTH_REQUIRED, "LENGTH_REQUIRED", "Content-Length required.")
            return None
        try:
            length = int(raw_len.strip(), 10)
        except ValueError:
            self._send_error_json(HTTPStatus.BAD_REQUEST, "INVALID_CONTENT_LENGTH", "Invalid Content-Length.")
            return None
        if length < 0:
            self._send_error_json(HTTPStatus.BAD_REQUEST, "INVALID_CONTENT_LENGTH", "Negative Content-Length.")
            return None
        if length > MAX_BODY_BYTES:
            self._send_error_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                "BODY_TOO_LARGE",
                f"Request body exceeds {MAX_BODY_BYTES} bytes.",
            )
            return None

        raw = self.rfile.read(length)
        if len(raw) > MAX_BODY_BYTES:
            self._send_error_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                "BODY_TOO_LARGE",
                f"Request body exceeds {MAX_BODY_BYTES} bytes.",
            )
            return None
        try:
            parsed = strict_loads(raw)
        except StrictJSONError as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, "INVALID_JSON", str(exc))
            return None
        if not isinstance(parsed, dict):
            self._send_error_json(HTTPStatus.BAD_REQUEST, "INVALID_JSON_OBJECT", "JSON root must be an object.")
            return None
        return parsed

    def _query_cartridge(self, qs: dict[str, list[str]]) -> str:
        raw = (qs.get("cartridge") or [BUILTIN_CARTRIDGE_IDS[0]])[0]
        return raw.strip()

    def _query_walker(self, qs: dict[str, list[str]]) -> str | None:
        vals = qs.get("walker")
        if not vals or not vals[0].strip():
            return None
        return vals[0].strip()

    def do_GET(self) -> None:
        host = self.headers.get("Host", "")
        if not _is_loopback_host(host):
            self._send_error_json(HTTPStatus.FORBIDDEN, "FORBIDDEN_HOST", "Loopback Host header required.")
            return
        parsed = urlsplit(self.path)
        path = unquote(parsed.path)
        qs = parse_qs(parsed.query, keep_blank_values=False)
        engine = self.server.engine

        if path in _STATIC_FILES:
            fname, mime = _STATIC_FILES[path]
            fpath = WEB_DIR / fname
            if not fpath.is_file():
                self._send_error_json(HTTPStatus.NOT_FOUND, "ASSET_NOT_FOUND", "Static asset missing.")
                return
            self._send_bytes(HTTPStatus.OK, fpath.read_bytes(), mime)
            return

        if path == "/health":
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "service": "metis-quest",
                    "raw_pii_stored": False,
                    "biometrics_required": False,
                    "certifies_zero_unknowns": False,
                },
            )
            return

        if path == "/api/cartridges":
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "cartridges": [
                        engine.cartridges[cid].public_metadata() for cid in BUILTIN_CARTRIDGE_IDS
                    ],
                    "certifies_zero_unknowns": False,
                },
            )
            return

        if path == "/api/state":
            cid = self._query_cartridge(qs)
            walker = self._query_walker(qs)
            try:
                state = engine.get_blind_board_state(cid, viewer_walker_id=walker)
            except (EngineError, LedgerError) as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, "INVALID_REQUEST", str(exc))
                return
            self._send_json(HTTPStatus.OK, state)
            return

        m_tile = _TILE_ROUTE_RE.fullmatch(path)
        if m_tile is not None:
            tile_id = m_tile.group(1)
            cid = self._query_cartridge(qs)
            walker = self._query_walker(qs)
            try:
                view = engine.get_blind_tile_view(cid, tile_id, viewer_walker_id=walker)
            except (EngineError, LedgerError) as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, "INVALID_REQUEST", str(exc))
                return
            self._send_json(HTTPStatus.OK, view)
            return

        if path == "/api/export.geojson":
            cid = self._query_cartridge(qs)
            try:
                exports = engine.build_exports(cid)
            except (EngineError, LedgerError) as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, "INVALID_REQUEST", str(exc))
                return
            self._send_json(
                HTTPStatus.OK,
                exports["geojson"],
                extra_headers={
                    "Content-Disposition": f'attachment; filename="{cid}_verified_seams.geojson"'
                },
            )
            return

        if path == "/api/export.csv":
            cid = self._query_cartridge(qs)
            try:
                exports = engine.build_exports(cid)
            except (EngineError, LedgerError) as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, "INVALID_REQUEST", str(exc))
                return
            self._send_bytes(
                HTTPStatus.OK,
                exports["csv"].encode("ascii"),
                "text/csv; charset=utf-8",
                extra_headers={
                    "Content-Disposition": f'attachment; filename="{cid}_verified_seams.csv"'
                },
            )
            return

        if path == "/api/digest":
            cid = self._query_cartridge(qs)
            try:
                exports = engine.build_exports(cid)
            except (EngineError, LedgerError) as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, "INVALID_REQUEST", str(exc))
                return
            self._send_json(HTTPStatus.OK, exports["digest"])
            return

        if path == "/api/ledger/recent":
            cid_vals = qs.get("cartridge")
            cid_filter = cid_vals[0].strip() if cid_vals and cid_vals[0].strip() else None
            if cid_filter is not None and cid_filter not in engine.cartridges:
                self._send_error_json(HTTPStatus.BAD_REQUEST, "UNKNOWN_CARTRIDGE", f"Unknown cartridge: {cid_filter!r}.")
                return
            limit_raw = (qs.get("limit") or ["25"])[0]
            try:
                limit = int(limit_raw, 10)
            except ValueError:
                self._send_error_json(HTTPStatus.BAD_REQUEST, "INVALID_LIMIT", "limit must be an integer.")
                return
            if limit < 1 or limit > 200:
                self._send_error_json(HTTPStatus.BAD_REQUEST, "INVALID_LIMIT", "limit must be in 1..200.")
                return
            entries = engine.get_recent_ledger_redacted(cid_filter, limit=limit)
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "entries": entries,
                    "blind_seal_note": "In-audit, contested, and quarantined tile labels are redacted until consensus.",
                    "certifies_zero_unknowns": False,
                },
            )
            return

        if path == "/api/ledger/verify":
            report = engine.get_public_ledger_verify()
            self._send_json(HTTPStatus.OK, report)
            return

        self._send_error_json(HTTPStatus.NOT_FOUND, "NOT_FOUND", f"Unknown route: {path}")

    def do_POST(self) -> None:
        host = self.headers.get("Host", "")
        if not _is_loopback_host(host):
            self._send_error_json(HTTPStatus.FORBIDDEN, "FORBIDDEN_HOST", "Loopback Host header required.")
            return
        origin = self.headers.get("Origin")
        if not _is_loopback_origin(origin):
            self._send_error_json(HTTPStatus.FORBIDDEN, "FORBIDDEN_ORIGIN", "Loopback Origin header required.")
            return
        parsed = urlsplit(self.path)
        path = unquote(parsed.path)
        engine = self.server.engine

        if path == "/api/observe":
            body = self._read_strict_json_body()
            if body is None:
                return
            allowed_keys = {"cartridge_id", "tile_id", "walker_id", "label"}
            extra = set(body.keys()) - allowed_keys
            if extra:
                self._send_error_json(
                    HTTPStatus.BAD_REQUEST, "UNKNOWN_FIELDS", f"Unexpected field(s): {sorted(extra)}."
                )
                return
            missing = [k for k in ("cartridge_id", "tile_id", "walker_id", "label") if k not in body]
            if missing:
                self._send_error_json(
                    HTTPStatus.BAD_REQUEST, "MISSING_FIELD", f"Missing required field(s): {missing}."
                )
                return
            if not all(isinstance(body[k], str) for k in ("cartridge_id", "tile_id", "walker_id", "label")):
                self._send_error_json(
                    HTTPStatus.BAD_REQUEST, "INVALID_FIELD_TYPE", "All observation fields must be strings."
                )
                return
            cid = body["cartridge_id"]
            tid = body["tile_id"]
            walker_id = body["walker_id"]
            label = body["label"]
            try:
                outcome = engine.submit_observation(
                    cartridge_id=cid,
                    tile_id=tid,
                    raw_walker_id=walker_id,
                    label=label,
                )
            except EngineError as exc:
                self._send_error_json(exc.status_code, exc.error_code, str(exc))
                return
            except LedgerError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, "LEDGER_ERROR", str(exc))
                return
            self._send_json(HTTPStatus.OK, outcome)
            return

        if path == "/api/epoch/advance":
            body = self._read_strict_json_body()
            if body is None:
                return
            extra = set(body.keys()) - {"cartridge_id", "steps"}
            if extra:
                self._send_error_json(
                    HTTPStatus.BAD_REQUEST, "UNKNOWN_FIELDS", f"Unexpected field(s): {sorted(extra)}."
                )
                return
            cid = body.get("cartridge_id", BUILTIN_CARTRIDGE_IDS[0])
            steps = body.get("steps", 1)
            if not isinstance(cid, str):
                self._send_error_json(HTTPStatus.BAD_REQUEST, "INVALID_FIELD_TYPE", "cartridge_id must be string.")
                return
            try:
                new_epoch = engine.advance_epoch(cid, steps=steps)
            except EngineError as exc:
                self._send_error_json(exc.status_code, exc.error_code, str(exc))
                return
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "cartridge_id": cid,
                    "current_epoch": new_epoch,
                    "certifies_zero_unknowns": False,
                },
            )
            return

        self._send_error_json(HTTPStatus.NOT_FOUND, "NOT_FOUND", f"Unknown POST route: {path}")


def create_server(
    engine: MetisEngine,
    *,
    host: str = "127.0.0.1",
    port: int = 8790,
) -> MetisHTTPServer:
    return MetisHTTPServer((host, port), engine)
