"""版本对照的写入、发布快照与回读服务。

``ABCompare`` 复用主应用的 ``Store``（WAL、每请求一连接、事务边界）。
所有发布都在单个写事务内完成“聚合 → 写不可变报告 → 写分层明细 → 切活指针”，
任一步失败整体回滚，``ab_live_report`` 仍指向上一份完整对照。
"""

from uuid import uuid4

from app.abtest import analysis
from app.abtest.schema import ensure_ab_schema
from app.abtest.segments import (DEFAULT_BANDS, normalize_bands, normalize_version,
                                  segment_for)
from app.errors import BusinessError, Conflict, Missing
from app.jsoncodec import digest, dump, integer, load, text

FEEDBACK_EVENTS = {"selected", "opened", "completed", "rejected", "dismissed"}
MAX_ID = 96
MAX_CAR_ID = 80


def optional_text(value, name, maximum=120):
    if value is None:
        return None
    return text(value, name, maximum)


def chunks(items, size):
    for start in range(0, len(items), size):
        yield items[start:start + size]


class ABCompare:
    def __init__(self, store):
        self.store = store
        with self.store.transaction(write=True) as db:
            ensure_ab_schema(db)

    # ------------------------------------------------------------------ reads
    def read_report(self, no=None):
        if no is not None:
            integer(no, "report_no", 1)
        with self.store.transaction() as db:
            if no is None:
                row = db.execute(
                    "SELECT r.report_json AS report_json FROM ab_live_report l "
                    "JOIN ab_reports r ON r.no = l.report_no WHERE l.singleton=1").fetchone()
                if row is None:
                    raise Missing("No published A/B comparison yet")
            else:
                row = db.execute("SELECT report_json FROM ab_reports WHERE no=?", (no,)).fetchone()
                if row is None:
                    raise Missing("Comparison report does not exist")
            return load(row["report_json"])

    def list_reports(self):
        with self.store.transaction() as db:
            rows = db.execute(
                "SELECT no, status, expected_no, actor, note, checksum, created "
                "FROM ab_reports ORDER BY no DESC LIMIT 100").fetchall()
            live = db.execute("SELECT report_no FROM ab_live_report WHERE singleton=1").fetchone()
            live_no = live["report_no"] if live else None
            return {"live_report_no": live_no,
                    "reports": [dict(row) for row in rows]}

    def compare_live(self, bands=None, min_sample=100):
        with self.store.transaction() as db:
            report, _car_rows = analysis.build_comparison(db, bands=bands, min_sample=min_sample)
            return report

    def integrity(self, no):
        """核对已发布快照的校验和与分层物化行是否与报告 JSON 一致。"""
        integer(no, "report_no", 1)
        with self.store.transaction() as db:
            row = db.execute("SELECT * FROM ab_reports WHERE no=?", (no,)).fetchone()
            if row is None:
                return None
            full = load(row["report_json"])
            material = {key: value for key, value in full.items()
                        if key not in ("report_no", "checksum", "published_by")}
            checksum_ok = digest(material) == row["checksum"]
            segment_ok = True
            mismatches = []
            for block in full["segments"]:
                for scope in ("all", "overlap"):
                    for version in ("old", "new"):
                        cell = block[scope][version]
                        stored = db.execute(
                            "SELECT exposed_items, selected, rate FROM ab_report_segments "
                            "WHERE report_no=? AND scope=? AND version=? AND segment=?",
                            (no, scope, version, block["segment"])).fetchone()
                        if (stored is None
                                or stored["exposed_items"] != cell["exposed_items"]
                                or stored["selected"] != cell["selected"]
                                or (stored["rate"] is not None and cell["selection_rate"] is not None
                                    and abs(stored["rate"] - cell["selection_rate"]) > 1e-6)):
                            segment_ok = False
                            mismatches.append({"scope": scope, "version": version,
                                               "segment": block["segment"]})
            pointer = db.execute("SELECT report_no FROM ab_live_report WHERE singleton=1").fetchone()
            return {"report_no": no, "checksum_ok": checksum_ok, "segment_rows_ok": segment_ok,
                    "mismatches": mismatches,
                    "is_live": bool(pointer and pointer["report_no"] == no)}

    # ------------------------------------------------------------- ingestion
    def register_exposures(self, db, payload):
        if not isinstance(payload, dict):
            raise BusinessError("payload must be an object")
        raw_rows = payload.get("exposures")
        if not isinstance(raw_rows, list) or not raw_rows:
            raise BusinessError("exposures must be a non-empty list")
        normalized = [self._validate_exposure(raw, index) for index, raw in enumerate(raw_rows)]
        ids = [item["id"] for item in normalized]
        if len(set(ids)) != len(ids):
            raise BusinessError("duplicate exposure id within one batch")

        existing = set()
        for id_chunk in chunks(ids, 500):
            placeholders = ",".join("?" for _ in id_chunk)
            existing.update(row[0] for row in db.execute(
                f"SELECT id FROM ab_exposures WHERE id IN ({placeholders})", id_chunk))
        new_ids = [item_id for item_id in ids if item_id not in existing]

        exposure_rows = [(item["id"], item["version"], item["actor"], item["channel"],
                          item["exposed_at"], item["seq"], item["batch"]) for item in normalized]
        for batch in chunks(exposure_rows, 1000):
            db.executemany(
                "INSERT INTO ab_exposures(id,version,actor,channel,exposed_at,seq,batch) "
                "VALUES (?,?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING", batch)

        item_rows = []
        for exposure in normalized:
            for car in exposure["cars"]:
                item_rows.append((exposure["id"], exposure["version"], car["car_id"],
                                  car["price"], car["segment"], car["position"]))
        for batch in chunks(item_rows, 10_000):
            db.executemany(
                "INSERT OR IGNORE INTO ab_exposure_items"
                "(exposure_id,version,car_id,price,segment,position) VALUES (?,?,?,?,?,?)",
                batch)
        return {"received": len(normalized), "exposures_inserted": len(new_ids),
                "exposures_duplicated": len(ids) - len(new_ids),
                "car_items": len(item_rows), "ids": ids}

    @staticmethod
    def _validate_exposure(raw, index):
        if not isinstance(raw, dict):
            raise BusinessError(f"exposures[{index}] must be an object")
        version = normalize_version(raw.get("version"))
        exposure_id = raw.get("id")
        if exposure_id is None:
            exposure_id = "ab-" + uuid4().hex
        exposure_id = text(exposure_id, f"exposures[{index}].id", MAX_ID)
        actor = optional_text(raw.get("actor"), f"exposures[{index}].actor", 80) or "ab-pipeline"
        channel = optional_text(raw.get("channel"), f"exposures[{index}].channel", 60)
        exposed_at = optional_text(raw.get("exposed_at"), f"exposures[{index}].exposed_at", 40)
        seq = raw.get("seq", 0)
        if type(seq) is not int or not 0 <= seq <= 10**9:
            raise BusinessError(f"exposures[{index}].seq must be a non-negative integer")
        batch = optional_text(raw.get("batch"), f"exposures[{index}].batch", 80)
        raw_cars = raw.get("cars", [])
        if not isinstance(raw_cars, list):
            raise BusinessError(f"exposures[{index}].cars must be a list")
        cars, seen_cars = [], set()
        for position, car in enumerate(raw_cars):
            if not isinstance(car, dict):
                raise BusinessError(f"exposures[{index}].cars[{position}] must be an object")
            car_id = text(car.get("car_id") or car.get("id"), f"exposures[{index}].car_id", MAX_CAR_ID)
            if car_id in seen_cars:
                raise BusinessError(f"duplicate car {car_id} in exposure {exposure_id}")
            seen_cars.add(car_id)
            price = car.get("price")
            if type(price) is not int or not 1 <= price <= 10**9:
                raise BusinessError(f"car {car_id} price must be an integer yuan from 1 to 1e9")
            segment = car.get("segment")
            if segment is None:
                segment = segment_for(price, DEFAULT_BANDS)
            elif not isinstance(segment, str) or len(segment) > 40:
                raise BusinessError(f"car {car_id} segment must be a short string")
            car_position = car.get("position", position)
            if type(car_position) is not int or not 0 <= car_position <= 10**6:
                raise BusinessError(f"car {car_id} position must be a non-negative integer")
            cars.append({"car_id": car_id, "price": price, "segment": segment,
                         "position": car_position})
        return {"id": exposure_id, "version": version, "actor": actor, "channel": channel,
                "exposed_at": exposed_at, "seq": seq, "batch": batch, "cars": cars}

    def record_feedback(self, db, payload):
        if not isinstance(payload, dict):
            raise BusinessError("payload must be an object")
        exposure_id = text(payload.get("exposure_id"), "exposure_id", MAX_ID)
        car_id = text(payload.get("car_id"), "car_id", MAX_CAR_ID)
        event = payload.get("event", "selected")
        event = text(event, "event", 30)
        if event not in FEEDBACK_EVENTS:
            raise BusinessError(f"unknown feedback event: {event}")
        record_id = optional_text(payload.get("record_id"), "record_id", MAX_ID)
        arrived_at = optional_text(payload.get("arrived_at"), "arrived_at", 40)
        batch = optional_text(payload.get("batch"), "batch", 80)

        exposure = db.execute("SELECT id, version FROM ab_exposures WHERE id=?",
                              (exposure_id,)).fetchone()
        if exposure is None:
            raise Missing("Exposure does not exist")
        item = db.execute(
            "SELECT 1 FROM ab_exposure_items WHERE exposure_id=? AND car_id=?",
            (exposure_id, car_id)).fetchone()
        if item is None:
            raise BusinessError("Car was absent from the recorded exposure")
        cursor = db.execute(
            "INSERT OR IGNORE INTO ab_selections"
            "(exposure_id,car_id,event,record_id,arrived_at,batch) VALUES (?,?,?,?,?,?)",
            (exposure_id, car_id, event, record_id, arrived_at, batch))
        recorded = cursor.rowcount == 1
        return {"exposure_id": exposure_id, "car_id": car_id, "event": event,
                "version": exposure["version"], "recorded": recorded}

    def backfill(self, db, payload):
        if not isinstance(payload, dict):
            raise BusinessError("payload must be an object")
        records = payload.get("records")
        if records is None:
            records = payload.get("feedback")
        if not isinstance(records, list) or not records:
            raise BusinessError("records must be a non-empty list")
        batch_id = optional_text(payload.get("batch_id"), "batch_id", MAX_ID) or "bf-" + uuid4().hex
        inserted = duplicated = 0
        for index, raw in enumerate(records):
            if not isinstance(raw, dict):
                raise BusinessError(f"records[{index}] must be an object")
            exposure_id = text(raw.get("exposure_id"), f"records[{index}].exposure_id", MAX_ID)
            car_id = text(raw.get("car_id"), f"records[{index}].car_id", MAX_CAR_ID)
            event = text(raw.get("event", "selected"), f"records[{index}].event", 30)
            if event not in FEEDBACK_EVENTS:
                raise BusinessError(f"records[{index}] has unknown event {event}")
            exposure = db.execute("SELECT 1 FROM ab_exposures WHERE id=?", (exposure_id,)).fetchone()
            if exposure is None:
                raise Missing(f"records[{index}] references unknown exposure {exposure_id}")
            item = db.execute(
                "SELECT 1 FROM ab_exposure_items WHERE exposure_id=? AND car_id=?",
                (exposure_id, car_id)).fetchone()
            if item is None:
                raise BusinessError(f"records[{index}] car {car_id} absent from exposure")
            record_id = optional_text(raw.get("record_id"), f"records[{index}].record_id", MAX_ID)
            arrived_at = optional_text(raw.get("arrived_at"), f"records[{index}].arrived_at", 40)
            cursor = db.execute(
                "INSERT OR IGNORE INTO ab_selections"
                "(exposure_id,car_id,event,record_id,arrived_at,batch) VALUES (?,?,?,?,?,?)",
                (exposure_id, car_id, event, record_id, arrived_at, batch_id))
            if cursor.rowcount == 1:
                inserted += 1
            else:
                duplicated += 1
        db.execute(
            "INSERT INTO ab_batches(id,kind,actor,records,inserted,duplicated) "
            "VALUES (?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET records=excluded.records,"
            "inserted=excluded.inserted,duplicated=excluded.duplicated",
            (batch_id, "backfill", payload.get("actor", "ab-pipeline"),
             len(records), inserted, duplicated))
        return {"batch_id": batch_id, "records": len(records),
                "inserted": inserted, "duplicated": duplicated}

    # ------------------------------------------------------------- publishing
    def publish(self, actor="test-operator", payload=None):
        """便于 CLI/测试直接调用的发布入口（自带事务）。"""
        with self.store.transaction(write=True) as db:
            return self.publish_report(db, actor, payload or {})

    def publish_report(self, db, actor, payload):
        if not isinstance(payload, dict):
            raise BusinessError("payload must be an object")
        bands = normalize_bands(payload.get("bands"))
        min_sample = payload.get("min_sample", 100)
        expected = payload.get("expected_report")
        if expected is not None:
            expected = integer(expected, "expected_report", 0)
        note = payload.get("note")
        if note is not None and (not isinstance(note, str) or len(note) > 200):
            raise BusinessError("note must be a string of at most 200 characters")

        live = db.execute("SELECT report_no FROM ab_live_report WHERE singleton=1").fetchone()
        current_no = live["report_no"] if live else None
        if expected is not None and expected != (current_no or 0):
            raise Conflict("Published comparison changed since preview",
                           details={"current_report": current_no or 0})

        report, car_rows = analysis.build_comparison(db, bands=bands, min_sample=min_sample)
        checksum = digest(report)
        cursor = db.execute(
            "INSERT INTO ab_reports(status,expected_no,bands,report_json,checksum,actor,note) "
            "VALUES ('published',?,?,?,?,?,?)",
            (expected, dump(bands), dump(report), checksum, actor, note))
        report_no = cursor.lastrowid

        segment_rows = []
        for block in report["segments"]:
            for scope in ("all", "overlap"):
                for version in ("old", "new"):
                    cell = block[scope][version]
                    segment_rows.append((report_no, scope, version, block["segment"],
                                          cell["exposed_items"], cell["selected"],
                                          cell["selection_rate"]))
        db.executemany(
            "INSERT INTO ab_report_segments"
            "(report_no,scope,version,segment,exposed_items,selected,rate) VALUES (?,?,?,?,?,?,?)",
            segment_rows)

        car_rows_payload = [(report_no, row["version"], row["segment"], row["car_id"],
                             row["n"], row["k"], analysis.rate(row["k"], row["n"]))
                            for row in car_rows]
        for batch in chunks(car_rows_payload, 5000):
            db.executemany(
                "INSERT INTO ab_report_cars"
                "(report_no,version,segment,car_id,exposed_items,selected,rate) VALUES (?,?,?,?,?,?,?)",
                batch)

        full = {**report, "report_no": report_no, "checksum": checksum, "published_by": actor}
        db.execute("UPDATE ab_reports SET report_json=? WHERE no=?", (dump(full), report_no))
        db.execute(
            "INSERT INTO ab_live_report(singleton,report_no) VALUES (1,?) "
            "ON CONFLICT(singleton) DO UPDATE SET report_no=excluded.report_no",
            (report_no,))
        return full
