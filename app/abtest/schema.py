"""版本对照子系统的 SQLite 表结构。

设计要点：
- ``ab_exposures`` 一行=一次筛选曝光（请求/会话），``version`` 在曝光落库时
  固定为当时的筛选版本，之后任何发布/回滚都不修改；
- ``ab_exposure_items`` 保存曝光内每辆车的曝光时价格与价位段（价格快照，
  不依赖可变目录）；
- ``ab_selections`` 是反馈流，晚到记录只追加，通过
  (exposure_id, car_id, event='selected') 回连到曝光时版本；
- ``ab_reports`` 是不可变的已发布对照快照，``ab_live_report`` 只是单例指针，
  发布在同一事务内“先写快照、再切指针”，失败整体回滚，旧对照始终完整可读。
"""

AB_SCHEMA = """
CREATE TABLE IF NOT EXISTS ab_exposures (
    id TEXT PRIMARY KEY,
    version TEXT NOT NULL CHECK(version IN ('old','new')),
    actor TEXT NOT NULL DEFAULT 'ab-pipeline',
    channel TEXT,
    exposed_at TEXT,
    seq INTEGER NOT NULL DEFAULT 0,
    batch TEXT,
    created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS ab_exposure_items (
    exposure_id TEXT NOT NULL REFERENCES ab_exposures(id) ON DELETE CASCADE,
    version TEXT NOT NULL CHECK(version IN ('old','new')),
    car_id TEXT NOT NULL,
    price INTEGER NOT NULL CHECK(price > 0),
    segment TEXT NOT NULL,
    position INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (exposure_id, car_id)
);
CREATE INDEX IF NOT EXISTS ab_items_version_segment ON ab_exposure_items(version, segment, car_id);
CREATE INDEX IF NOT EXISTS ab_items_segment_car ON ab_exposure_items(segment, car_id);
CREATE INDEX IF NOT EXISTS ab_items_car ON ab_exposure_items(car_id);
CREATE TABLE IF NOT EXISTS ab_selections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    exposure_id TEXT NOT NULL REFERENCES ab_exposures(id) ON DELETE CASCADE,
    car_id TEXT NOT NULL,
    event TEXT NOT NULL DEFAULT 'selected',
    record_id TEXT,
    arrived_at TEXT,
    batch TEXT,
    created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(exposure_id, car_id, event),
    UNIQUE(record_id)
);
CREATE TABLE IF NOT EXISTS ab_batches (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    actor TEXT NOT NULL,
    records INTEGER NOT NULL,
    inserted INTEGER NOT NULL,
    duplicated INTEGER NOT NULL,
    created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS ab_reports (
    no INTEGER PRIMARY KEY AUTOINCREMENT,
    status TEXT NOT NULL CHECK(status IN ('published','failed')),
    expected_no INTEGER,
    bands TEXT NOT NULL,
    report_json TEXT NOT NULL,
    checksum TEXT NOT NULL,
    actor TEXT NOT NULL,
    note TEXT,
    created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS ab_report_segments (
    report_no INTEGER NOT NULL REFERENCES ab_reports(no) ON DELETE CASCADE,
    scope TEXT NOT NULL CHECK(scope IN ('all','overlap')),
    version TEXT NOT NULL CHECK(version IN ('old','new')),
    segment TEXT NOT NULL,
    exposed_items INTEGER NOT NULL,
    selected INTEGER NOT NULL,
    rate REAL,
    PRIMARY KEY (report_no, scope, version, segment)
);
CREATE TABLE IF NOT EXISTS ab_report_cars (
    report_no INTEGER NOT NULL REFERENCES ab_reports(no) ON DELETE CASCADE,
    version TEXT NOT NULL CHECK(version IN ('old','new')),
    segment TEXT NOT NULL,
    car_id TEXT NOT NULL,
    exposed_items INTEGER NOT NULL,
    selected INTEGER NOT NULL,
    rate REAL,
    PRIMARY KEY (report_no, version, segment, car_id)
);
CREATE TABLE IF NOT EXISTS ab_live_report (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    report_no INTEGER NOT NULL REFERENCES ab_reports(no)
);
CREATE INDEX IF NOT EXISTS ab_sel_exposure ON ab_selections(exposure_id);
CREATE INDEX IF NOT EXISTS ab_sel_event ON ab_selections(event);
CREATE INDEX IF NOT EXISTS ab_reports_status ON ab_reports(status, no DESC);
"""


def ensure_ab_schema(db):
    for statement in AB_SCHEMA.split(";"):
        if statement.strip():
            db.execute(statement)
