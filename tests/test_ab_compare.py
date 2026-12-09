"""筛选版本对照（A/B）子系统的业务规则、归因、发布原子性与并发测试。"""

import http.client
import json
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from app.access import Actor
from app.errors import Conflict, Missing
from app.http_api import create_server
from app.jsoncodec import dump
from tests.support import CatalogCase, EDITOR, PUBLISHER, VIEWER

VIEW_TOKEN = "ab-fixture-viewer-token-000000000001"
EDIT_TOKEN = "ab-fixture-editor-token-000000000002"
PUBLISH_TOKEN = "ab-fixture-publisher-token-000000000003"


class ABComparisonTests(CatalogCase):
    def test_narrative_reproduces_simpson_and_blocks_expansion(self):
        out = self.catalog.ab_demo()
        self.assertEqual(out["seed"]["exposures"], 1801)
        self.assertEqual(out["seed"]["items"], 5400)
        report = out["report"]
        decision = report["decision"]

        # 业务结论：不能继续放量。
        self.assertEqual(decision["action"], "hold_no_expansion")
        self.assertFalse(decision["continue_rollout"])
        self.assertEqual(decision["filter_quality"], "worse")
        self.assertTrue(decision["simpson_composition_pattern"])

        # 整体放量后的原始选中：新版反而更高（构成变化造成的表象）。
        raw = report["decomposition"]
        self.assertGreater(raw["raw_new_rate"], raw["raw_old_rate"])
        self.assertGreater(raw["raw_delta"], 0.04)
        self.assertAlmostEqual(raw["raw_old_rate"], 0.151154, places=5)
        self.assertAlmostEqual(raw["raw_new_rate"], 0.193929, places=5)

        # 统一价位构成、只看两版共有车：新版标准化选中率低 6 个百分点。
        std = report["standardized_overlap"]
        self.assertAlmostEqual(std["old_rate"], 0.166875, places=5)
        self.assertAlmostEqual(std["new_rate"], 0.106875, places=5)
        self.assertAlmostEqual(std["delta_new_minus_old"], -0.06, places=5)

        # 每个价位段、在共有车口径下，新版都更低且统计显著。
        for block in report["segments"]:
            overlap = block["overlap"]
            self.assertTrue(overlap["evaluable"], block["segment"])
            self.assertTrue(overlap["new_lower"], block["segment"])
            self.assertLess(overlap["delta_new_minus_old"], 0)
            self.assertTrue(overlap["significant_0_05"], block["segment"])

        # 对称分解恒等：原始差值 = 构成效应 + 段内筛选效应。
        self.assertAlmostEqual(
            raw["composition_effect"] + raw["within_segment_effect"],
            raw["raw_delta"], places=5)
        self.assertGreater(raw["composition_effect"], 0.06)
        self.assertLess(raw["within_segment_effect"], -0.01)

        # 新版独有的低价车批次选中率偏高，被单独拆出，不计入版本提升。
        batch = report["new_only_batch"]
        self.assertEqual((batch["cohort"], batch["version"]), ("new_only", "new"))
        self.assertEqual(batch["segments"]["low"]["exposed_items"], 1200)
        self.assertAlmostEqual(batch["selection_rate"], 0.30, places=4)
        self.assertEqual(report["scale"]["car_membership"]["overlap"], 72)

        # 回读的是已发布不可变快照，校验和与分层物化行一致。
        read_back = self.catalog.ab_report(VIEWER)
        self.assertEqual(read_back["report_no"], report["report_no"])
        integrity = self.catalog.ab.integrity(report["report_no"])
        self.assertTrue(integrity["checksum_ok"])
        self.assertTrue(integrity["segment_rows_ok"])
        self.assertTrue(integrity["is_live"])

    def _pick_item_without_selected(self, version, segment=None, overlap_only=False):
        sql = (
            "SELECT i.exposure_id AS exposure_id, i.car_id AS car_id "
            "FROM ab_exposure_items i JOIN ab_exposures e ON e.id=i.exposure_id "
            "WHERE e.version=? AND NOT EXISTS ("
            "  SELECT 1 FROM ab_selections s WHERE s.exposure_id=i.exposure_id "
            "  AND s.car_id=i.car_id AND s.event='selected')")
        params = [version]
        if segment is not None:
            sql += " AND i.segment=?"
            params.append(segment)
        if overlap_only:
            sql += (
                " AND EXISTS (SELECT 1 FROM ab_exposure_items x "
                "  JOIN ab_exposures xe ON xe.id=x.exposure_id "
                "  WHERE x.car_id=i.car_id AND xe.version='old')"
                " AND EXISTS (SELECT 1 FROM ab_exposure_items x "
                "  JOIN ab_exposures xe ON xe.id=x.exposure_id "
                "  WHERE x.car_id=i.car_id AND xe.version='new')")
        sql += " LIMIT 1"
        with self.catalog.store.transaction() as db:
            return db.execute(sql, params).fetchone()

    def test_late_selection_counts_to_exposure_time_version(self):
        self.catalog.ab_demo()
        first = self.catalog.ab_report(VIEWER)
        no1 = first["report_no"]
        old_low = self._pick_item_without_selected("old", "low", overlap_only=True)
        new_low = self._pick_item_without_selected("new", "low", overlap_only=True)
        self.assertIsNotNone(old_low)
        self.assertIsNotNone(new_low)

        # 首份对照发布之后才到达的晚到选中记录。
        late_old = self.catalog.ab_feedback(VIEWER, {
            "exposure_id": old_low["exposure_id"], "car_id": old_low["car_id"],
            "event": "selected", "arrived_at": "2026-12-09T20:00:00"})
        late_new = self.catalog.ab_feedback(VIEWER, {
            "exposure_id": new_low["exposure_id"], "car_id": new_low["car_id"],
            "event": "selected", "arrived_at": "2026-12-09T21:00:00"})
        # 回显的版本永远是曝光时版本，与当前发布指针无关。
        self.assertEqual(late_old["version"], "old")
        self.assertEqual(late_new["version"], "new")
        self.assertTrue(late_old["recorded"] and late_new["recorded"])

        # 旧快照保持完整、不被晚到记录改写。
        old_snapshot = self.catalog.ab_report(VIEWER, no1)
        old_low_block = next(b for b in old_snapshot["segments"] if b["segment"] == "low")
        self.assertEqual(old_low_block["overlap"]["old"]["selected"], 60)
        self.assertEqual(old_low_block["overlap"]["new"]["selected"], 84)

        # 重新发布后，晚到记录分别计入各自曝光时版本。
        second = self.catalog.ab_publish(PUBLISHER, {"note": "after-late"}, "pub-after-late")
        self.assertEqual(second["report_no"], no1 + 1)
        new_low_block = next(b for b in second["segments"] if b["segment"] == "low")
        self.assertEqual(new_low_block["overlap"]["old"]["selected"], 61)
        self.assertEqual(new_low_block["overlap"]["new"]["selected"], 85)
        # 旧报告仍可按编号完整回读。
        self.assertEqual(self.catalog.ab_report(VIEWER, no1)["report_no"], no1)
        self.assertTrue(self.catalog.ab.integrity(no1)["checksum_ok"])

    def test_feedback_validation_and_duplicate_count_once(self):
        self.catalog.ab_demo()
        item = self._pick_item_without_selected("old")
        self.assertIsNotNone(item)
        payload = {"exposure_id": item["exposure_id"], "car_id": item["car_id"], "event": "selected"}
        self.assertTrue(self.catalog.ab_feedback(VIEWER, payload)["recorded"])
        self.assertFalse(self.catalog.ab_feedback(VIEWER, payload)["recorded"])
        with self.assertRaises(Missing):
            self.catalog.ab_feedback(VIEWER, {"exposure_id": "no-such-exposure",
                                              "car_id": "x", "event": "selected"})
        with self.assertRaisesRegex(Exception, "absent"):
            self.catalog.ab_feedback(VIEWER, {"exposure_id": item["exposure_id"],
                                              "car_id": "never-shown-car", "event": "selected"})
        with self.assertRaises(Exception):
            self.catalog.ab_feedback(VIEWER, {"exposure_id": item["exposure_id"],
                                              "car_id": item["car_id"], "event": "bogus"})

    def test_backfill_dedup_and_idempotency_key(self):
        self.catalog.ab_demo()
        first_item = self._pick_item_without_selected("old")
        second_item = self._pick_item_without_selected("new")
        payload = {"batch_id": "bf-unit-1", "records": [
            {"exposure_id": first_item["exposure_id"], "car_id": first_item["car_id"],
             "record_id": "rec-1"},
            {"exposure_id": second_item["exposure_id"], "car_id": second_item["car_id"],
             "record_id": "rec-2"},
            {"exposure_id": first_item["exposure_id"], "car_id": first_item["car_id"],
             "record_id": "rec-1"},
        ]}
        result = self.catalog.ab_backfill(EDITOR, payload, "bf-key-unit-1")
        self.assertEqual(result["inserted"], 2)
        self.assertEqual(result["duplicated"], 1)
        # 同一幂等键重放返回同一回执。
        replay = self.catalog.ab_backfill(EDITOR, payload, "bf-key-unit-1")
        self.assertEqual(replay, result)
        # 同键不同内容冲突。
        with self.assertRaises(Conflict):
            self.catalog.ab_backfill(
                EDITOR, {"records": [{"exposure_id": first_item["exposure_id"],
                                      "car_id": first_item["car_id"]}]}, "bf-key-unit-1")
        # viewer 不能补录。
        with self.assertRaises(Exception):
            self.catalog.ab_backfill(VIEWER, payload, "bf-key-viewer")

    def test_publish_cas_and_invalid_input_keep_old_report(self):
        self.catalog.ab_demo()
        before = self.catalog.ab.list_reports()
        self.assertEqual(before["live_report_no"], 1)
        with self.assertRaises(Conflict):
            self.catalog.ab_publish(PUBLISHER, {"expected_report": 999}, "pub-cas-bad")
        with self.assertRaises(Exception):
            self.catalog.ab_publish(PUBLISHER, {"bands": [
                {"code": "a", "low": 0, "high": 50000},
                {"code": "b", "low": 80000, "high": None}]}, "pub-bad-bands")
        after = self.catalog.ab.list_reports()
        self.assertEqual([r["no"] for r in after["reports"]], [1])
        self.assertEqual(after["live_report_no"], 1)
        live = self.catalog.ab_report(VIEWER)
        self.assertEqual(live["report_no"], 1)
        integrity = self.catalog.ab.integrity(1)
        self.assertTrue(integrity["checksum_ok"])
        self.assertTrue(integrity["segment_rows_ok"])

    def test_concurrent_backfill_and_publish_each_report_is_complete(self):
        self.catalog.ab_demo()
        pool = []
        with self.catalog.store.transaction() as db:
            rows = db.execute(
                "SELECT i.exposure_id AS e, i.car_id AS c, e.version AS v "
                "FROM ab_exposure_items i JOIN ab_exposures e ON e.id=i.exposure_id "
                "WHERE NOT EXISTS (SELECT 1 FROM ab_selections s "
                "  WHERE s.exposure_id=i.exposure_id AND s.car_id=i.car_id AND s.event='selected') "
                "ORDER BY i.exposure_id, i.car_id LIMIT 240").fetchall()
            pool = [dict(row) for row in rows]
        self.assertGreaterEqual(len(pool), 240)
        workers = 8
        gate = Barrier(workers)
        errors = []

        def backfill_worker(i):
            gate.wait(timeout=10)
            try:
                slice_rows = pool[i * 30:(i + 1) * 30]
                payload = {"batch_id": f"bf-race-{i}", "records": [
                    {"exposure_id": row["e"], "car_id": row["c"],
                     "record_id": f"race-{i}-{j}"} for j, row in enumerate(slice_rows)]}
                self.catalog.ab_backfill(EDITOR, payload, f"race-bf-key-{i}")
            except BaseException as error:  # noqa: BLE001 - collected for assertion
                errors.append(("backfill", i, repr(error)))

        def publish_worker(i):
            gate.wait(timeout=10)
            try:
                self.catalog.ab_publish(PUBLISHER, {"note": f"race-{i}"}, f"race-pub-key-{i}")
            except BaseException as error:  # noqa: BLE001
                errors.append(("publish", i, repr(error)))

        with ThreadPoolExecutor(max_workers=workers) as pool_exec:
            futures = [pool_exec.submit(backfill_worker, i) for i in range(4)]
            futures += [pool_exec.submit(publish_worker, i) for i in range(4)]
            for future in futures:
                future.result(timeout=60)
        self.assertEqual(errors, [], msg=str(errors))

        listing = self.catalog.ab.list_reports()
        nos = [row["no"] for row in listing["reports"]]
        # 演示报告 1 份 + 4 个发布线程各成功 1 份。
        self.assertEqual(sorted(nos), [1, 2, 3, 4, 5])
        for no in nos:
            integrity = self.catalog.ab.integrity(no)
            self.assertTrue(integrity["checksum_ok"], msg=f"report {no} checksum")
            self.assertTrue(integrity["segment_rows_ok"], msg=f"report {no} segments")
            report = self.catalog.ab.read_report(no)
            # 每份快照都同时含 old/new 两列且计数自洽，绝不混用。
            for block in report["segments"]:
                for scope in ("all", "overlap"):
                    self.assertIn("old", block[scope])
                    self.assertIn("new", block[scope])
        live_integrity = self.catalog.ab.integrity(listing["live_report_no"])
        self.assertTrue(live_integrity["is_live"])


class ABHttpTests(CatalogCase):
    def setUp(self):
        super().setUp()
        tokens = {VIEW_TOKEN: VIEWER, EDIT_TOKEN: Actor("http-ab-editor", "editor"),
                  PUBLISH_TOKEN: Actor("http-ab-publisher", "publisher")}
        self.server = create_server(("127.0.0.1", 0), self.catalog, tokens)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)
        self.demo = self.catalog.ab_demo()

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def request(self, verb, path, token=None, body=None, key=None):
        headers = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if body is not None:
            headers["Content-Type"] = "application/json"
        if key:
            headers["Idempotency-Key"] = key
        client = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            client.request(verb, path, json.dumps(body) if body is not None else None, headers)
            response = client.getresponse()
            return response.status, json.loads(response.read())
        finally:
            client.close()

    def test_report_is_protected_and_serves_decision(self):
        status, body = self.request("GET", "/v1/ab/report")
        self.assertEqual(status, 401)
        status, body = self.request("GET", "/v1/ab/report", VIEW_TOKEN)
        self.assertEqual(status, 200)
        self.assertEqual(body["decision"]["action"], "hold_no_expansion")
        status, listing = self.request("GET", "/v1/ab/reports", VIEW_TOKEN)
        self.assertEqual(status, 200)
        self.assertEqual(listing["live_report_no"], body["report_no"])
        status, compare = self.request("GET", "/v1/ab/compare?min_sample=100", VIEW_TOKEN)
        self.assertEqual(status, 200)
        self.assertLess(compare["standardized_overlap"]["delta_new_minus_old"], 0)

    def test_role_gates_and_idempotent_publish_over_http(self):
        publish_body = {"note": "http-publish"}
        status, _ = self.request("POST", "/v1/ab/publish", VIEW_TOKEN, publish_body, "http-pub-1")
        self.assertEqual(status, 403)
        status, _ = self.request("POST", "/v1/ab/publish", EDIT_TOKEN, publish_body, "http-pub-1")
        self.assertEqual(status, 403)
        status, first = self.request("POST", "/v1/ab/publish", PUBLISH_TOKEN, publish_body, "http-pub-1")
        self.assertEqual(status, 200)
        self.assertEqual(first["report_no"], 2)
        # 同键同体重放返回原快照。
        status, replay = self.request("POST", "/v1/ab/publish", PUBLISH_TOKEN, publish_body, "http-pub-1")
        self.assertEqual(status, 200)
        self.assertEqual(replay["report_no"], first["report_no"])
        # 同键不同体 → 409。
        status, conflict = self.request("POST", "/v1/ab/publish", PUBLISH_TOKEN,
                                        {"note": "different"}, "http-pub-1")
        self.assertEqual(status, 409)
        self.assertIn("error", conflict)

    def test_exposure_and_feedback_http_flow_and_validation(self):
        exposure_body = {"exposures": [{
            "id": "http-exp-1", "version": "new", "actor": "http-pipeline",
            "cars": [{"car_id": "HTTP-CAR-1", "price": 59900},
                     {"car_id": "HTTP-CAR-2", "price": 99800}]}]}
        status, _ = self.request("POST", "/v1/ab/exposures", VIEW_TOKEN, exposure_body, "http-exp-key")
        self.assertEqual(status, 403)
        status, result = self.request("POST", "/v1/ab/exposures", EDIT_TOKEN, exposure_body, "http-exp-key")
        self.assertEqual(status, 200, result)
        self.assertEqual(result["exposures_inserted"], 1)
        status, fb = self.request("POST", "/v1/ab/feedback", VIEW_TOKEN, {
            "exposure_id": "http-exp-1", "car_id": "HTTP-CAR-1", "event": "selected"})
        self.assertEqual(status, 200, fb)
        self.assertEqual(fb["version"], "new")
        # 非法版本 → 400。
        bad = {"exposures": [{"version": "maybe", "cars": []}]}
        status, body = self.request("POST", "/v1/ab/exposures", EDIT_TOKEN, bad, "http-bad-key")
        self.assertEqual(status, 400)
        self.assertIn("error", body)
        # 重复 URL 参数仍由通用协议层拒绝。
        client = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            client.request("GET", "/v1/ab/report?no=1&no=2", headers={"Authorization": f"Bearer {VIEW_TOKEN}"})
            response = client.getresponse()
            self.assertEqual(response.status, 400)
            response.read()
        finally:
            client.close()


class ABCliTests(CatalogCase):
    def run_cli(self, *args, input_json=None):
        return subprocess.run([sys.executable, "-m", "app", "--db", str(self.database), *args],
                               input=json.dumps(input_json) if input_json is not None else None,
                               capture_output=True, text=True, timeout=120, cwd="/workspace")

    def test_cli_ab_demo_report_and_compare(self):
        result = self.run_cli("ab-demo")
        self.assertEqual(result.returncode, 0, result.stderr)
        demo = json.loads(result.stdout)
        self.assertEqual(demo["report"]["decision"]["action"], "hold_no_expansion")
        shown = self.run_cli("ab-report")
        self.assertEqual(shown.returncode, 0, shown.stderr)
        report = json.loads(shown.stdout)
        self.assertEqual(report["report_no"], demo["report"]["report_no"])
        compared = self.run_cli("ab-compare", "--min-sample", "100")
        self.assertEqual(compared.returncode, 0, compared.stderr)
        self.assertLess(json.loads(compared.stdout)["standardized_overlap"]["delta_new_minus_old"], 0)
        listed = self.run_cli("ab-reports")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual(json.loads(listed.stdout)["live_report_no"], report["report_no"])

    def test_cli_bulk_exposures_backfill_and_publish(self):
        root = self.database.parent
        exposures_jsonl = root / "ab-exposures.jsonl"
        exposures_jsonl.write_text(
            json.dumps({"id": "cli-old-1", "version": "旧版",
                        "cars": [{"car_id": "CLI-OV-1", "price": 59000},
                                 {"car_id": "CLI-HIGH-1", "price": 158000}]}) + "\n"
            + json.dumps({"id": "cli-new-1", "version": "新版",
                          "cars": [{"car_id": "CLI-OV-1", "price": 59000},
                                   {"car_id": "CLI-NEW-LOW", "price": 59900}]}) + "\n",
            encoding="utf-8")
        ingested = self.run_cli("ab-exposures", str(exposures_jsonl), "--key", "cli-exp-key")
        self.assertEqual(ingested.returncode, 0, ingested.stderr)
        ingested_body = json.loads(ingested.stdout)
        self.assertEqual(ingested_body["exposures_inserted"], 2)
        self.assertEqual(ingested_body["car_items"], 4)

        backfill_file = root / "ab-backfill.json"
        backfill_file.write_text(json.dumps({"batch_id": "cli-bf", "records": [
            {"exposure_id": "cli-old-1", "car_id": "CLI-OV-1", "record_id": "cli-r1"},
            {"exposure_id": "cli-new-1", "car_id": "CLI-OV-1", "record_id": "cli-r2"},
            {"exposure_id": "cli-new-1", "car_id": "CLI-NEW-LOW", "record_id": "cli-r3"},
        ]}), encoding="utf-8")
        backfilled = self.run_cli("ab-backfill", str(backfill_file), "--key", "cli-bf-key")
        self.assertEqual(backfilled.returncode, 0, backfilled.stderr)
        self.assertEqual(json.loads(backfilled.stdout)["inserted"], 3)

        published = self.run_cli("ab-publish", "--key", "cli-pub-key", "--min-sample", "1",
                                  "--note", "cli-flow")
        self.assertEqual(published.returncode, 0, published.stderr)
        report = json.loads(published.stdout)
        self.assertEqual(report["report_no"], 1)
        self.assertIn(report["decision"]["action"],
                      {"hold_no_expansion", "do_not_expand", "continue_rollout", "inconclusive"})
        # 中文版本别名已归一化，共有车 CLI-OV-1 进入 overlap 口径。
        low_block = next(b for b in report["segments"] if b["segment"] == "low")
        self.assertEqual(low_block["overlap"]["old"]["exposed_items"], 1)
        self.assertEqual(low_block["overlap"]["new"]["exposed_items"], 1)
        read = self.run_cli("ab-report", "--no", "1")
        self.assertEqual(read.returncode, 0, read.stderr)
        self.assertEqual(json.loads(read.stdout)["report_no"], 1)
