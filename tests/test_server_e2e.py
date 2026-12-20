"""Live ephemeral TCP HTTP E2E tests for server, blind API, and guards."""

from __future__ import annotations

import http.client
import json
import threading
import unittest

from metis_quest.engine import MetisEngine
from metis_quest.ledger import VerifiedLedger
from metis_quest.server import MAX_BODY_BYTES, create_server


class TestServerE2E(unittest.TestCase):
    """Verify live loopback HTTP API, blind redaction, and CSRF guards."""

    def setUp(self) -> None:
        """Start an ephemeral loopback server backed by an in-memory DB."""
        self.ledger = VerifiedLedger(":memory:", salt="http-e2e-salt")
        self.engine = MetisEngine(self.ledger)
        self.server = create_server(self.engine, host="127.0.0.1", port=0)
        self.port = int(self.server.server_address[1])
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True
        )
        self.thread.start()

    def tearDown(self) -> None:
        """Shut down the ephemeral server and close the in-memory ledger."""
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5.0)
        self.ledger.close()

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        """Issue one raw HTTP request to the test server."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5.0)
        try:
            hdrs = dict(headers or {})
            if body is not None and "Content-Length" not in hdrs:
                hdrs["Content-Length"] = str(len(body))
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, data
        finally:
            conn.close()

    def _post_json(
        self, path: str, payload: dict[str, object]
    ) -> tuple[int, dict[str, object]]:
        """POST an ASCII JSON payload with loopback Origin header."""
        raw = json.dumps(payload).encode("ascii")
        status, _, data = self._request(
            "POST",
            path,
            body=raw,
            headers={
                "Content-Type": "application/json",
                "Origin": f"http://127.0.0.1:{self.port}",
            },
        )
        return status, json.loads(data.decode("utf-8"))

    def test_live_tcp_double_blind_workflow_non_leak_and_exports(
        self,
    ) -> None:
        """Full blind workflow hides Walker A label and exports verified."""
        for route, expected_mime in (
            ("/", "text/html"),
            ("/style.css", "text/css"),
            ("/app.js", "application/javascript"),
            ("/health", "application/json"),
            ("/api/cartridges", "application/json"),
        ):
            st, hdrs, raw = self._request("GET", route)
            self.assertEqual(st, 200, f"GET {route} failed")
            self.assertIn(expected_mime, hdrs.get("content-type", ""))
            self.assertIn(
                "default-src 'self'", hdrs.get("content-security-policy", "")
            )
            self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
            self.assertGreater(len(raw), 10)

        # Walker A submits blind observation
        st_a, res_a = self._post_json(
            "/api/observe",
            {
                "cartridge_id": "ada_sidewalk_curb_v1",
                "tile_id": "ADA-CORNER-001",
                "walker_id": "walker_alpha",
                "label": "missing_curb_ramp",
            },
        )
        self.assertEqual(st_a, 200)
        self.assertEqual(res_a["resulting_state"], "IN_AUDIT")
        self.assertTrue(res_a["blind_sealed"])
        self.assertEqual(res_a["receipt_hash"], "[BLIND_SEALED]")
        self.assertIsNone(res_a["receipt_bytes_len"])
        self.assertTrue(res_a["receipt_under_400b"])

        # Strict double-blind non-leak check across every GET endpoint
        check_paths = (
            "/api/tile/ADA-CORNER-001"
            "?cartridge=ada_sidewalk_curb_v1&walker=walker_beta",
            "/api/state?cartridge=ada_sidewalk_curb_v1&walker=walker_beta",
            "/api/ledger/recent?cartridge=ada_sidewalk_curb_v1",
            "/api/ledger/verify",
            "/api/digest?cartridge=ada_sidewalk_curb_v1",
            "/api/export.geojson?cartridge=ada_sidewalk_curb_v1",
            "/api/export.csv?cartridge=ada_sidewalk_curb_v1",
        )
        for check_path in check_paths:
            st, _, raw = self._request("GET", check_path)
            self.assertEqual(st, 200)
            text = raw.decode("utf-8")
            if check_path.startswith("/api/state"):
                parsed = json.loads(text)
                tile_obj = next(
                    t
                    for t in parsed["tiles"]
                    if t["tile_id"] == "ADA-CORNER-001"
                )
                self.assertNotIn("missing_curb_ramp", json.dumps(tile_obj))
                self.assertNotIn("ground_truth_label", text)
            else:
                self.assertNotIn(
                    "missing_curb_ramp",
                    text,
                    f"Blind label leaked on {check_path}",
                )
                self.assertNotIn(
                    "ground_truth_label",
                    text,
                    f"Ground truth leaked on {check_path}",
                )

        # Self-verification blocked with HTTP 409
        st_self, res_self = self._post_json(
            "/api/observe",
            {
                "cartridge_id": "ada_sidewalk_curb_v1",
                "tile_id": "ADA-CORNER-001",
                "walker_id": "walker_alpha",
                "label": "missing_curb_ramp",
            },
        )
        self.assertEqual(st_self, 409)
        self.assertEqual(res_self["error_code"], "SELF_VERIFICATION_FORBIDDEN")

        # Walker B matching blind label promotes VERIFIED_SEAM
        st_b, res_b = self._post_json(
            "/api/observe",
            {
                "cartridge_id": "ada_sidewalk_curb_v1",
                "tile_id": "ADA-CORNER-001",
                "walker_id": "walker_beta",
                "label": "missing_curb_ramp",
            },
        )
        self.assertEqual(st_b, 200)
        self.assertEqual(res_b["resulting_state"], "VERIFIED_SEAM")
        self.assertTrue(res_b["promoted_to_work_order"])

        # Verify exports and cryptographic ledger verification endpoint
        st_g, _, raw_g = self._request(
            "GET", "/api/export.geojson?cartridge=ada_sidewalk_curb_v1"
        )
        self.assertEqual(st_g, 200)
        geo = json.loads(raw_g.decode("utf-8"))
        self.assertEqual(len(geo["features"]), 1)
        self.assertEqual(geo["features"][0]["id"], "ADA-CORNER-001")

        st_c, _, raw_c = self._request(
            "GET", "/api/export.csv?cartridge=ada_sidewalk_curb_v1"
        )
        self.assertEqual(st_c, 200)
        self.assertIn("ADA-CORNER-001", raw_c.decode("utf-8"))

        st_d, _, raw_d = self._request(
            "GET", "/api/digest?cartridge=ada_sidewalk_curb_v1"
        )
        self.assertEqual(st_d, 200)
        dig = json.loads(raw_d.decode("utf-8"))
        self.assertLess(dig["word_count"], 400)
        self.assertIn("ADA-CORNER-001", dig["markdown"])
        self.assertIn("certifies_zero_unknowns: false", dig["markdown"])

        st_v, _, raw_v = self._request("GET", "/api/ledger/verify")
        self.assertEqual(st_v, 200)
        ver = json.loads(raw_v.decode("utf-8"))
        self.assertTrue(ver["ok"])
        self.assertEqual(ver["total_entries"], 2)
        self.assertEqual(ver["r_to_w_violations"], 0)
        self.assertLess(ver["max_receipt_bytes"], 400)

    def test_live_tcp_security_guards_origin_host_oversize_and_json(
        self,
    ) -> None:
        """Host/Origin CSRF, MIME, body-cap, and strict JSON guards work."""
        valid_body = json.dumps(
            {
                "cartridge_id": "ada_sidewalk_curb_v1",
                "tile_id": "ADA-CORNER-001",
                "walker_id": "walker_a",
                "label": "pass_compliant",
            }
        ).encode("ascii")

        # Evil Origin -> 403
        st, _, _ = self._request(
            "POST",
            "/api/observe",
            body=valid_body,
            headers={
                "Content-Type": "application/json",
                "Origin": "https://evil.invalid",
            },
        )
        self.assertEqual(st, 403)

        # Non-loopback Host on POST -> 403 FORBIDDEN_HOST before dispatch
        for post_route in ("/api/observe", "/api/unknown"):
            st, _, raw = self._request(
                "POST",
                post_route,
                body=valid_body,
                headers={
                    "Content-Type": "application/json",
                    "Host": "evil.invalid:8790",
                },
            )
            self.assertEqual(
                st,
                403,
                f"Expected 403 on POST {post_route} with non-loopback Host",
            )
            self.assertEqual(
                json.loads(raw.decode("utf-8"))["error_code"],
                "FORBIDDEN_HOST",
            )

        # Evil Origin on unknown POST route -> 403 FORBIDDEN_ORIGIN before 404
        st, _, raw = self._request(
            "POST",
            "/api/unknown",
            body=valid_body,
            headers={
                "Content-Type": "application/json",
                "Origin": "https://evil.invalid",
            },
        )
        self.assertEqual(st, 403)
        self.assertEqual(
            json.loads(raw.decode("utf-8"))["error_code"], "FORBIDDEN_ORIGIN"
        )

        # MOD-4: Non-loopback Host on GET -> 403
        get_routes = (
            "/",
            "/health",
            "/api/state",
            "/api/ledger/recent",
            "/api/ledger/verify",
        )
        for get_route in get_routes:
            st, _, _ = self._request(
                "GET", get_route, headers={"Host": "evil.invalid:8790"}
            )
            self.assertEqual(
                st,
                403,
                f"Expected 403 on GET {get_route} with non-loopback Host",
            )

        # Wrong Content-Type -> 415
        st, _, _ = self._request(
            "POST",
            "/api/observe",
            body=valid_body,
            headers={"Content-Type": "text/plain"},
        )
        self.assertEqual(st, 415)

        # Oversize > 32 KiB -> 413
        huge = b"{" + b" " * (MAX_BODY_BYTES + 16) + b"}"
        st, _, _ = self._request(
            "POST",
            "/api/observe",
            body=huge,
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(st, 413)

        # Strict JSON failures -> 400
        bad_payloads = (
            b'{"a":' + b"[" * 65 + b"1" + b"]" * 65 + b"}",
            b'{"cartridge_id":"a","cartridge_id":"b"}',
            b'{"cartridge_id":NaN}',
            (
                b'{"cartridge_id":"ada_sidewalk_curb_v1",'
                b'"tile_id":"ADA-CORNER-001","walker_id":"w",'
                b'"label":"pass_compliant","extra":1}'
            ),
            (
                b'{"cartridge_id":"ada_sidewalk_curb_v1",'
                b'"tile_id":"ADA-CORNER-001","walker_id":123,'
                b'"label":"pass_compliant"}'
            ),
        )
        for bad_raw in bad_payloads:
            st, _, _ = self._request(
                "POST",
                "/api/observe",
                body=bad_raw,
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(st, 400, f"Expected 400 for {bad_raw!r}")

        # Invalid limit / unknown cartridge on ledger recent -> 400
        for bad_q in (
            "/api/ledger/recent?limit=0",
            "/api/ledger/recent?limit=999",
            "/api/ledger/recent?cartridge=nonexistent",
        ):
            st, _, _ = self._request("GET", bad_q)
            self.assertEqual(st, 400, f"Expected 400 for {bad_q}")

    def test_hostile_blind_oracle_and_length_side_channel_zero_leak(
        self,
    ) -> None:
        """CRIT-2 proof: Walker B sees byte-identical API output for labels."""

        def _run_world(walker_a_label: str) -> dict[str, bytes]:
            """Submit one Walker A label and snapshot all Walker B routes."""
            led = VerifiedLedger(":memory:", salt="same-salt")
            eng = MetisEngine(led)
            srv = create_server(eng, host="127.0.0.1", port=0)
            port = int(srv.server_address[1])
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    post_body = json.dumps(
                        {
                            "cartridge_id": "ada_sidewalk_curb_v1",
                            "tile_id": "ADA-CORNER-001",
                            "walker_id": "walker_alpha",
                            "label": walker_a_label,
                        }
                    ).encode("ascii")
                    conn.request(
                        "POST",
                        "/api/observe",
                        body=post_body,
                        headers={
                            "Content-Type": "application/json",
                            "Content-Length": str(len(post_body)),
                            "Origin": f"http://127.0.0.1:{port}",
                        },
                    )
                    r = conn.getresponse()
                    self.assertEqual(r.status, 200)
                    r.read()

                    snapshots: dict[str, bytes] = {}
                    routes = (
                        "/api/state"
                        "?cartridge=ada_sidewalk_curb_v1&walker=walker_beta",
                        "/api/tile/ADA-CORNER-001"
                        "?cartridge=ada_sidewalk_curb_v1&walker=walker_beta",
                        "/api/ledger/recent"
                        "?cartridge=ada_sidewalk_curb_v1&limit=25",
                        "/api/ledger/verify",
                        "/api/digest?cartridge=ada_sidewalk_curb_v1",
                        "/api/export.geojson?cartridge=ada_sidewalk_curb_v1",
                        "/api/export.csv?cartridge=ada_sidewalk_curb_v1",
                    )
                    for route in routes:
                        conn.request("GET", route)
                        gr = conn.getresponse()
                        self.assertEqual(gr.status, 200)
                        snapshots[route] = gr.read()
                    return snapshots
                finally:
                    conn.close()
            finally:
                srv.shutdown()
                srv.server_close()
                th.join(timeout=5.0)
                led.close()

        # 14-char vs 25-char label (11-byte difference in receipt length).
        world_short = _run_world("pass_compliant")
        world_long = _run_world("obstruction_width_lt_36in")

        for route in world_short:
            self.assertEqual(
                world_short[route],
                world_long[route],
                f"Blind-seal side-channel leak detected on {route}",
            )
        verify_obj = json.loads(
            world_short["/api/ledger/verify"].decode("utf-8")
        )
        self.assertTrue(verify_obj["ok"])
        self.assertTrue(verify_obj["blind_seal_active"])
        self.assertIsNone(verify_obj["max_receipt_bytes"])
        self.assertEqual(verify_obj["head_hash"], "[BLIND_SEALED]")
        self.assertTrue(verify_obj["all_receipts_under_400b"])


if __name__ == "__main__":
    unittest.main()
