"""Integration tests for timber_select pipeline, HTTP API dispatcher, and CLI commands."""

from __future__ import annotations

import io
import json
import threading
import unittest
from contextlib import redirect_stdout
from urllib.request import urlopen

from timber_select.cli import main as cli_main
from timber_select.http_api import TimberApiApp, build_http_server
from timber_select.pipeline import TimberSelectionPipeline


class TestPipelineAndHttpApi(unittest.TestCase):
    def setUp(self) -> None:
        self.pipeline = TimberSelectionPipeline(db_path=":memory:")
        self.app = TimberApiApp(self.pipeline)

    def tearDown(self) -> None:
        self.pipeline.close()

    def test_healthz_and_routes_dispatch(self) -> None:
        code_h, body_h = self.app.dispatch("GET", "/healthz")
        self.assertEqual(code_h, 200)
        self.assertEqual(body_h["status"], "ok")

        code_r, body_r = self.app.dispatch("GET", "/routes")
        self.assertEqual(code_r, 200)
        paths = {item["path"] for item in body_r["routes"]}
        self.assertIn("/v1/timber/select", paths)
        self.assertIn("/v1/timber/retract", paths)
        self.assertIn("/v1/timber/parity-check", paths)

    def test_idempotent_select_and_optimistic_lock_conflict_http(self) -> None:
        req = json.dumps({"micro_size": 3, "commit_token": "api-tok-1", "expected_rev": 0}).encode("utf-8")
        c1, b1 = self.app.dispatch("POST", "/v1/timber/select", req)
        c2, b2 = self.app.dispatch("POST", "/v1/timber/select", req)
        self.assertEqual(c1, 200)
        self.assertEqual(c2, 200)
        self.assertFalse(b1["replayed"])
        self.assertTrue(b2["replayed"])
        self.assertEqual(b1["updated_weights"], b2["updated_weights"])

        stale_req = json.dumps({"micro_size": 3, "commit_token": "api-tok-2", "expected_rev": 0}).encode("utf-8")
        c_err, b_err = self.app.dispatch("POST", "/v1/timber/select", stale_req)
        self.assertEqual(c_err, 409)
        self.assertEqual(b_err["error"], "edition_conflict")

    def test_yard_retraction_and_edition_switch_endpoints(self) -> None:
        self.app.dispatch("POST", "/v1/timber/select", json.dumps({"commit_token": "pre-ret"}).encode("utf-8"))
        ret_body = json.dumps({"yard_code": "YD-SWAMP", "reason": "insect_damage"}).encode("utf-8")
        code, body = self.app.dispatch("POST", "/v1/timber/retract", ret_body)
        self.assertEqual(code, 200)
        self.assertEqual(body["retracted_yard"], "YD-SWAMP")
        recomp_yards = {c["yard_code"] for c in body["recomputed"]["ranked_candidates"]}
        self.assertNotIn("YD-SWAMP", recomp_yards)

        c_ed, b_ed = self.app.dispatch("POST", "/v1/timber/edition", json.dumps({"edition_tag": "timber-v2.0"}).encode("utf-8"))
        self.assertEqual(c_ed, 200)
        self.assertEqual(b_ed["active_edition"], "timber-v2.0")

    def test_parity_check_and_ledger_endpoints(self) -> None:
        code_p, body_p = self.app.dispatch("POST", "/v1/timber/parity-check", b'{"micro_size": 2}')
        self.assertEqual(code_p, 200)
        self.assertTrue(body_p["passed"])

        code_l, body_l = self.app.dispatch("GET", "/v1/timber/ledger")
        self.assertEqual(code_l, 200)
        self.assertEqual(body_l["edition_tag"], "timber-v1.0")

    def test_ephemeral_http_server_smoke(self) -> None:
        server = build_http_server(self.pipeline, host="127.0.0.1", port=0)
        port = server.server_address[1]
        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.02},
            daemon=True,
        )
        thread.start()
        try:
            with urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(resp.status, 200)
                self.assertEqual(data["service"], "timber_select")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_cli_demo_bench_and_fault_replay(self) -> None:
        for argv in (["--db", ":memory:", "demo"], ["--db", ":memory:", "bench", "--items", "60", "--batches", "4"], ["--db", ":memory:", "fault-replay"]):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(argv)
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["command"], argv[2])


if __name__ == "__main__":
    unittest.main()
