from app import deltas, feedback, inventory, journal, observability, policies, release_checks, releases
from app.abtest.store import ABCompare
from app.access import Actor
from app.db import Store
from app.domain.contracts import COMMANDS, DEMOS, OTHER_POLICY, POLICY, PROFILE, RECORDS
from app.errors import BusinessError
from app.jsoncodec import integer, object_value
import platform
from app.mutations import operate
from app.search import live_search


class CatalogService:
    def __init__(self, database):
        self.store = Store(database)
        self.store.initialize()
        self.ab = ABCompare(self.store)

    def seed(self):
        with self.store.transaction(write=True) as db:
            current = releases.active(db)
            if current is not None:
                return {"created": False, **current}
            inventory.ingest(db, [{"id": row["id"], "sequence": 1, "record": row} for row in RECORDS])
            revision = policies.stage(db, POLICY, "seed")["revision"]
            alternate = policies.stage(db, OTHER_POLICY, "seed")["revision"]
            release = releases.publish(db, revision, 0, "seed", "seed")
            journal.append(db, "seed", "seed", release["generation"], {"alternate_revision": alternate})
            return {"created": True, **release}

    def profile(self):
        return {**PROFILE, "operations": COMMANDS, "sample_queries": [item[0] for item in DEMOS]}

    def status(self):
        mode = self.store.check()
        with self.store.transaction() as db:
            release = releases.active(db)
        return {"status": "ok", "python": platform.python_version(), "journal_mode": mode, "generation": release["generation"] if release else 0}

    def info(self, actor):
        actor.require("preview")
        with self.store.transaction() as db:
            return {"current": releases.active(db), "policies": policies.inventory(db),
                    "releases": releases.all_releases(db), "input_high_water": inventory.change_number(db)}

    def search(self, actor, query, observe=False):
        actor.require("search")
        if type(observe) is not bool:
            raise BusinessError("observe must be boolean")
        with self.store.transaction(write=observe) as db:
            result = live_search(db, query, actor)
            if observe:
                result["impression_id"] = feedback.expose(db, actor.name, result["generation"], result)
            return result

    def preview(self, actor, payload):
        actor.require("preview")
        with self.store.transaction() as db:
            return release_checks.preview(db, actor, payload)

    def deltas(self, actor, after=0, ceiling=None, limit=25):
        actor.require("preview")
        with self.store.transaction() as db:
            return deltas.changes_page(db, after, ceiling, limit)

    def events(self, actor, after=0):
        actor.require("audit")
        with self.store.transaction() as db:
            return journal.recent(db, after)

    def measurements(self, actor, generation):
        actor.require("audit")
        with self.store.transaction() as db:
            return observability.measurements(db, generation)

    def add_feedback(self, actor, payload):
        actor.require("feedback")
        with self.store.transaction(write=True) as db:
            return feedback.record(db, actor.name, payload)

    def edit(self, actor, action, body, key):
        actor.require("publish" if action in {"publish", "rollback"} else
                      "workflow" if action == "operate" else "edit")
        body = object_value(body)
        with self.store.transaction(write=True) as db:
            def apply():
                if action == "ingest":
                    output = inventory.ingest(db, body.get("events"))
                elif action == "stage":
                    output = policies.stage(db, body.get("policy"), actor.name)
                elif action == "publish":
                    output = release_checks.publish(db, actor, body)
                elif action == "rollback":
                    current = releases.require_generation(db, body.get("expected_generation"))
                    if current is None:
                        raise BusinessError("No publication to roll back")
                    output = releases.publish(db, current["revision"], current["generation"], actor.name,
                                              "rollback", integer(body.get("target_generation"), "target_generation", 1))
                elif action == "operate":
                    output = operate(db, actor, body.get("command"), body.get("payload", {}),
                                     body.get("expected_generation"))
                else:
                    raise BusinessError("Unknown change operation")
                current = releases.active(db)
                journal.append(db, actor.name, action, current["generation"] if current else None,
                               {"result": {name: item for name, item in output.items() if name != "response"}})
                return output
            return journal.once(db, actor.name, key, action, body, apply)

    def demo(self):
        self.seed()
        actor = Actor("demo-viewer", "viewer")
        examples = []
        for query, expected in DEMOS:
            result = self.search(actor, query)
            actual = result["items"][0]["id"] if result["items"] else None
            examples.append({"query": query, "expected": expected, "actual": actual,
                             "pass": actual == expected, "generation": result["generation"]})
        return {"project": PROFILE["title"], "examples": examples,
                "passed": sum(example["pass"] for example in examples)}

    # ------------------------------------------------- 筛选版本对照（A/B）
    def ab_report(self, actor, no=None):
        actor.require("search")
        return self.ab.read_report(no)

    def ab_reports(self, actor):
        actor.require("search")
        return self.ab.list_reports()

    def ab_compare(self, actor, query):
        actor.require("search")
        bands = None
        raw_bands = query.get("bands") if isinstance(query, dict) else None
        if raw_bands:
            from app.jsoncodec import load
            bands = load(raw_bands)
        min_sample = 100
        raw_min = query.get("min_sample") if isinstance(query, dict) else None
        if raw_min is not None:
            if not raw_min.isascii() or not raw_min.isdecimal():
                raise BusinessError("Invalid min_sample")
            min_sample = int(raw_min)
        return self.ab.compare_live(bands=bands, min_sample=min_sample)

    def ab_feedback(self, actor, payload):
        actor.require("feedback")
        body = object_value(payload)
        with self.store.transaction(write=True) as db:
            return self.ab.record_feedback(db, body)

    def _ab_idempotent(self, actor, key, action, payload, operation):
        actor.require({"ab_exposures": "edit", "ab_backfill": "edit",
                       "ab_publish": "publish"}[action])
        body = object_value(payload)
        with self.store.transaction(write=True) as db:
            def apply():
                result = operation(db, body)
                journal.append(db, actor.name, action,
                               result.get("report_no") if isinstance(result, dict) else None,
                               {"summary": self._ab_audit_summary(action, result)})
                return result
            return journal.once(db, actor.name, key, action, body, apply)

    @staticmethod
    def _ab_audit_summary(action, result):
        if action == "ab_publish":
            decision = result.get("decision", {})
            return {"report_no": result.get("report_no"),
                    "action": decision.get("action"),
                    "continue_rollout": decision.get("continue_rollout"),
                    "raw_delta": result.get("decomposition", {}).get("raw_delta"),
                    "adjusted_delta": result.get("standardized_overlap", {}).get("delta_new_minus_old")}
        if action == "ab_exposures":
            return {key: result.get(key) for key in ("received", "exposures_inserted",
                                                     "exposures_duplicated", "car_items")}
        if action == "ab_backfill":
            return {key: result.get(key) for key in ("batch_id", "records", "inserted", "duplicated")}
        return {}

    def ab_exposures(self, actor, payload, key):
        return self._ab_idempotent(actor, key, "ab_exposures", payload,
                                   lambda db, body: self.ab.register_exposures(db, body))

    def ab_backfill(self, actor, payload, key):
        return self._ab_idempotent(actor, key, "ab_backfill", payload,
                                   lambda db, body: self.ab.backfill(db, body))

    def ab_publish(self, actor, payload, key):
        return self._ab_idempotent(actor, key, "ab_publish", payload,
                                   lambda db, body: self.ab.publish_report(db, actor.name, body))

    def ab_demo(self):
        """生成题目所述的辛普森叙事数据集并发布一份对照，返回报告与写入计数。"""
        from app.abtest import scenario
        totals = scenario.build_narrative(self.ab)
        report = self.ab.publish(actor="ab-demo", payload={"note": "narrative-simpson-demo"})
        return {"seed": totals, "report": report}

