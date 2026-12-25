"""离线迁移和真实 PostgreSQL 回归。仅使用独立测试库，飞书均由测试替身提供。"""

import json
import os
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock
import uuid

import pytest

from app.visual_sync import VisualSync
from test_visual_sync import message, worker_with_catalog


def test_bad_database_config_never_starts_at_now(tmp_path, monkeypatch):
    worker = worker_with_catalog()
    worker.client.settings.rules_cache_path = tmp_path / "rules.json"
    monkeypatch.setenv("VISUAL_SYNC_STORE", "postgresql")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("MIGRATION_DATABASE_URL", "postgres://wrong:secret@localhost/no")
    with pytest.raises(ValueError, match="DATABASE_URL"):
        worker.poll(Mock(), 20000, Mock())
    assert not list(tmp_path.iterdir())


def test_unknown_backend_cannot_select_sqlite(tmp_path, monkeypatch):
    worker = worker_with_catalog()
    worker.client.settings.rules_cache_path = tmp_path / "rules.json"
    monkeypatch.setenv("VISUAL_SYNC_STORE", "postgre")
    with pytest.raises(ValueError, match="VISUAL_SYNC_STORE"):
        worker.poll(Mock(), 20000, Mock())
    assert not list(tmp_path.iterdir())


@pytest.fixture
def legacy(tmp_path):
    path = tmp_path / "visual_sync.sqlite3"
    worker = worker_with_catalog()
    with sqlite3.connect(path) as db:
        worker.prepare_jobs(db)
        # 正式旧库保留了升级前的 notify_after。
        db.execute("ALTER TABLE jobs ADD COLUMN notify_after REAL NOT NULL DEFAULT 0")
        db.execute("CREATE TABLE progress (chat TEXT PRIMARY KEY, cursor INTEGER)")
        db.execute("CREATE TABLE read_retries (chat TEXT PRIMARY KEY, attempts INTEGER, retry_at REAL)")
        db.execute("INSERT INTO progress VALUES ('oc_test', 1797000000123)")
        db.execute("INSERT INTO read_retries VALUES ('oc_test', 2, 1797000060.812345)")
        db.execute("INSERT INTO owner_rotation VALUES ('甲', '甲')")
        db.execute("INSERT INTO message_images VALUES ('sample','first',0,'uploaded')")
        msg = message(worker, worker.config["always_mention"], "ABC1234帽子 主图修改")
        worker.queue_message(db, msg)
        db.execute("UPDATE jobs SET id='pending',record='rec',notify_attempts=2,register_attempts=1,"
                   "notify_after=99.25,retry_at=1797000010.123456")
        db.execute("INSERT INTO jobs (id, source, payload, record, sent) "
                   "SELECT 'done', '[\"done\",\"A\",\"B\"]',payload,'rec2',1 FROM jobs")
        db.execute("INSERT INTO jobs (id, source, payload, register_attempts, retry_at) "
                   "SELECT 'stopped', '[\"stop\",\"A\",\"B\"]',payload,5,NULL FROM jobs WHERE id='pending'")
    return path


@pytest.fixture
def pg(monkeypatch):
    url = os.getenv("VISUAL_TEST_DATABASE_URL")
    if not url:
        pytest.skip("需要独立 VISUAL_TEST_DATABASE_URL")
    import psycopg
    from psycopg.conninfo import make_conninfo

    schema = "test_" + uuid.uuid4().hex
    with psycopg.connect(url, autocommit=True) as admin:
        assert admin.info.dbname == "design_task_dispatch_test"
        admin.execute(f"CREATE SCHEMA {schema}")
        try:
            dsn = make_conninfo(url, options=f"-csearch_path={schema}")
            monkeypatch.setenv("DATABASE_URL", dsn)
            monkeypatch.setenv("MIGRATION_DATABASE_URL", dsn)
            monkeypatch.setenv("VISUAL_SYNC_STORE", "postgresql")
            monkeypatch.setenv("VISUAL_SYNC_CHAT_ID", "oc_test")
            with psycopg.connect(dsn, autocommit=True) as db:
                yield db
        finally:
            admin.execute(f"DROP SCHEMA {schema} CASCADE")


def test_snapshot_requires_matching_progress_and_protects_file(legacy, tmp_path, monkeypatch):
    from app.visual_state import main

    original = legacy.read_bytes()
    snapshot = tmp_path / "state.json"
    monkeypatch.setenv("VISUAL_SYNC_CHAT_ID", "oc_wrong")
    with pytest.raises(ValueError, match="进度"):
        main(["export-sqlite", str(legacy), str(snapshot)])
    assert not snapshot.exists()
    monkeypatch.setenv("VISUAL_SYNC_CHAT_ID", "oc_test")
    main(["export-sqlite", str(legacy), str(snapshot)])
    assert snapshot.stat().st_mode & 0o077 == 0
    with pytest.raises(FileExistsError):
        main(["export-sqlite", str(legacy), str(snapshot)])
    assert legacy.read_bytes() == original


def test_runtime_cannot_migrate_or_start_empty(pg, tmp_path, monkeypatch):
    from app.visual_state import main
    from app.visual_sync import start_visual_sync

    monkeypatch.delenv("MIGRATION_DATABASE_URL")
    with pytest.raises(ValueError, match="MIGRATION_DATABASE_URL"):
        main(["migrate"])
    assert pg.execute("SELECT to_regclass('progress')").fetchone() == (None,)
    monkeypatch.setenv("MIGRATION_DATABASE_URL", os.environ["DATABASE_URL"])
    main(["migrate"])
    main(["migrate"])
    settings = SimpleNamespace(visual_sync_chat_id="oc_test", rules_cache_path=tmp_path / "rules.json")
    with pytest.raises(ValueError, match="进度"):
        start_visual_sync(settings)
    assert pg.execute("SELECT COUNT(*) FROM progress").fetchone() == (0,)
    assert not list(tmp_path.iterdir())


@pytest.fixture
def imported(pg, legacy, tmp_path):
    from app.visual_state import main

    snapshot = tmp_path / "state.json"
    main(["migrate"])
    main(["export-sqlite", str(legacy), str(snapshot)])
    main(["import", str(snapshot)])
    main(["verify", str(snapshot)])
    main(["check"])
    return snapshot


def test_roundtrip_exact_non_overwriting_import_and_rollback(pg, imported, tmp_path):
    from app.visual_state import main

    main(["import", str(imported)])
    assert pg.execute("SELECT cursor FROM progress").fetchone() == (1797000000123,)
    assert pg.execute("SELECT * FROM read_retries").fetchone() == ("oc_test", 2, 1797000060.812345)
    assert pg.execute("SELECT token FROM message_images").fetchone() == ("uploaded",)
    assert pg.execute("SELECT owner, last_member FROM owner_rotation").fetchone() == ("甲", "甲")
    assert pg.execute("SELECT id, sent, register_attempts, notify_attempts, retry_at, notify_after "
                      "FROM jobs ORDER BY id").fetchall() == [
        ("done", 1, 0, 0, 0, 0), ("pending", 0, 1, 2, 1797000010.123456, 99.25),
        ("stopped", 0, 5, 0, None, 0)]
    back = tmp_path / "back.json"
    path = tmp_path / "rollback.sqlite3"
    main(["export-postgres", str(back)])
    main(["restore-sqlite", str(back), str(path)])
    restored = tmp_path / "restored.json"
    main(["export-sqlite", str(path), str(restored)])
    assert json.loads(restored.read_text()) == json.loads(imported.read_text())
    with pytest.raises(FileExistsError):
        main(["restore-sqlite", str(back), str(path)])
    pg.execute("UPDATE jobs SET sent=1 WHERE id='pending'")
    for action in ["import", "verify"]:
        with pytest.raises(ValueError, match="不一致"):
            main([action, str(imported)])
    assert pg.execute("SELECT sent FROM jobs WHERE id='pending'").fetchone() == (1,)


def test_corrupt_or_partial_import_never_leaves_progress(pg, legacy, tmp_path):
    from app.visual_state import main
    import psycopg

    snapshot = tmp_path / "state.json"
    main(["migrate"])
    main(["export-sqlite", str(legacy), str(snapshot)])
    content = snapshot.read_text()
    snapshot.write_text(content.replace("1797000000123", "1797000000124"))
    with pytest.raises(ValueError, match="校验"):
        main(["import", str(snapshot)])
    snapshot.write_text(content)
    pg.execute("ALTER TABLE jobs ADD CONSTRAINT stop_import CHECK (id != 'pending')")
    with pytest.raises(psycopg.errors.CheckViolation):
        main(["import", str(snapshot)])
    for name in ("progress", "read_retries", "jobs", "message_images", "owner_rotation"):
        assert pg.execute(f"SELECT count(*) FROM {name}").fetchone() == (0,)


def poll(worker, events):
    stop, wake = Mock(), Mock()
    stop.is_set.side_effect = [False] * len(events) + [True]
    wake.wait.side_effect = events
    worker.poll(stop, 1897000000000, wake)
    return wake


def test_pg_recovery_replay_rotation_images_and_delivery(pg, imported, monkeypatch, tmp_path):
    worker = worker_with_catalog()
    worker.client.settings = SimpleNamespace(base_token="base", rules_cache_path=tmp_path / "rules.json")
    worker.bot = Mock()
    worker.client.create_visual_record.return_value = "rec_new"
    worker.client.upload_message_image.return_value = "token"
    worker.owner_routes = {"甲": ["甲", "乙"]}
    monkeypatch.setattr("app.visual_sync.alert_open_id", lambda uid, *_: uid)
    monkeypatch.setattr("app.visual_sync.send_error", Mock())
    now = 1797000001
    monkeypatch.setattr("app.visual_sync.time.time", lambda: now)
    wake = poll(worker, [True, False])
    assert wake.wait.call_args_list[0].args[0] == pytest.approx(9.123456)
    worker.bot.send_card.assert_not_called()
    now += 10
    poll(worker, [False])
    worker.client.create_visual_record.assert_not_called()
    assert worker.bot.send_card.call_args.args[2] == "pending"
    old = message(worker, worker.config["always_mention"], "ABC1234帽子 主图修改")
    new = dict(old, message_id="new", msg_type="post", body={"content": json.dumps({"content": [[
        {"tag": "text", "text": "ABC1234帽子 主图修改"}, {"tag": "img", "image_key": "img"}]]})})
    catalog = worker.catalog
    worker.client.get_records.return_value = catalog
    worker.client.settings.product_base_token = "base"
    for source in worker.product["sources"]:
        setattr(worker.client.settings, source["table_setting"], "table")
    worker.messages = Mock(side_effect=[[old, new, {}], [old, new, new], [old, new]])
    now += 60
    poll(worker, [False])
    assert pg.execute("SELECT cursor FROM progress").fetchone() == (1797000000123,)
    assert pg.execute("SELECT last_member FROM owner_rotation").fetchone() == ("甲",)
    assert pg.execute("SELECT count(*) FROM jobs").fetchone() == (3,)
    assert pg.execute("SELECT attempts FROM read_retries").fetchone() == (3,)
    now += 120
    poll(worker, [False])
    assert worker.messages.call_args.args == (1797000000123, now * 1000 - 3000)
    assert pg.execute("SELECT cursor FROM progress").fetchone() == (now * 1000 - 3000,)
    assert pg.execute("SELECT count(*) FROM read_retries").fetchone() == (0,)
    assert pg.execute("SELECT last_member FROM owner_rotation").fetchone() == ("乙",)
    assert pg.execute("SELECT token FROM message_images WHERE message='new'").fetchone() == ("token",)
    now += 10
    poll(worker, [True, False])
    worker.client.create_visual_record.assert_called_once()
    assert worker.client.create_visual_record.call_args.args[1]["负责人"] == [{"id": "b"}]
    assert worker.bot.send_card.call_count == 2
    assert pg.execute("SELECT count(*) FROM jobs WHERE sent=1").fetchone() == (3,)
    assert not (tmp_path / "visual_sync.sqlite3-journal").exists()


def test_retry_after_pg_restart_keeps_same_key_and_no_second_record(pg, imported, monkeypatch):
    worker = worker_with_catalog()
    worker.client.settings = SimpleNamespace(base_token="base")
    worker.client.create_visual_record.side_effect = [RuntimeError("模拟登记失败"), "rec-new"]
    worker.bot = Mock()
    worker.bot.send_card.side_effect = [RuntimeError("模拟通知失败"), "ok"]
    monkeypatch.setattr("app.visual_sync.alert_open_id", lambda uid, *_: uid)
    monkeypatch.setattr("app.visual_sync.send_error", Mock())
    pg.execute("DELETE FROM read_retries")
    pg.execute("UPDATE jobs SET record=NULL, register_attempts=0, notify_attempts=0, retry_at=0 WHERE id='pending'")
    monkeypatch.setattr("app.visual_sync.time.time", lambda: now)
    for now, registers, notifications in [(10, 1, 0), (39, 1, 0), (40, 2, 1), (69, 2, 1), (70, 2, 2), (100, 2, 2)]:
        poll(worker, [False])
        assert worker.client.create_visual_record.call_count == registers
        assert worker.bot.send_card.call_count == notifications
    assert pg.execute("SELECT record,sent,register_attempts,notify_attempts FROM jobs WHERE id='pending'").fetchone() == (
        "rec-new", 1, 2, 2)
    assert [args.args[2] for args in worker.bot.send_card.call_args_list] == ["pending", "pending"]
    assert [args.args[2] for args in worker.client.create_visual_record.call_args_list] == ["pending", "pending"]
    worker.client.upload_message_image.assert_not_called()


def test_pg_failure_after_rotation_rolls_back_whole_window(pg, imported, monkeypatch):
    worker = worker_with_catalog()
    worker.owner_routes = {"甲": ["甲", "乙"]}
    worker.client.settings = SimpleNamespace(base_token="base")
    msg = dict(message(worker, worker.config["always_mention"], "ABC1234帽子 主图修改"), message_id="added")
    worker.messages = Mock(return_value=[msg])
    worker.plan = Mock(return_value=worker.plan(msg))
    worker.register_images = Mock(side_effect=ValueError("模拟图片处理故障"))
    monkeypatch.setattr("app.visual_sync.send_error", Mock())
    monkeypatch.setattr("app.visual_sync.time.time", lambda: 1797000200)
    pg.execute("UPDATE jobs SET sent=1 WHERE id='pending'")
    poll(worker, [False])
    assert pg.execute("SELECT attempts FROM read_retries").fetchone() == (3,)
    assert pg.execute("SELECT cursor FROM progress").fetchone() == (1797000000123,)
    assert pg.execute("SELECT count(*) FROM jobs").fetchone() == (3,)
    assert pg.execute("SELECT last_member FROM owner_rotation").fetchone() == ("甲",)


def test_pg_preview_does_not_use_either_database(monkeypatch, caplog):
    import app.visual_sync as sync

    worker = worker_with_catalog()
    worker.owner_routes = {"甲": ["甲", "乙"]}
    msg = message(worker, worker.config["always_mention"], "ABC1234帽子 主图修改")
    worker.messages = Mock(return_value=[dict(msg, message_id="next"), msg, msg])
    monkeypatch.setattr(sync, "VisualSync", lambda _: worker)
    monkeypatch.setattr(sync.Settings, "from_env", Mock(return_value=SimpleNamespace()))
    monkeypatch.setenv("VISUAL_SYNC_STORE", "postgresql")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(sqlite3, "connect", Mock(side_effect=AssertionError("新平台禁止 SQLite")))
    monkeypatch.setattr("sys.argv", ["app.visual_sync", "--preview", "3"])
    with caplog.at_level("INFO", logger="app.visual_sync"):
        sync.main()
    assert [r.message.split("→ ")[-1] for r in caplog.records if "→ " in r.message] == ["甲", "乙"]
    worker.client.create_visual_record.assert_not_called()


def test_platform_logging_creates_no_log_file(tmp_path, monkeypatch):
    from app.task_logging import configure_logging

    monkeypatch.setenv("LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("LOG_STDOUT_ONLY", "1")
    configure_logging()
    assert not (tmp_path / "logs").exists()


def test_readonly_server_cannot_start_sync(pg, imported):
    from app.visual_state import check_progress

    with pg.transaction():
        pg.execute("SET TRANSACTION READ ONLY")
        with pytest.raises(ValueError, match="只读"):
            check_progress(pg, "oc_test")


def test_snapshot_refuses_an_unknown_state_column(legacy, tmp_path, monkeypatch):
    from app.visual_state import main

    monkeypatch.setenv("VISUAL_SYNC_CHAT_ID", "oc_test")
    with sqlite3.connect(legacy) as db:
        db.execute("ALTER TABLE jobs ADD COLUMN next_phase TEXT")
        db.execute("UPDATE jobs SET next_phase='review' WHERE sent=0")
    target = tmp_path / "state.json"
    with pytest.raises(ValueError, match="字段"):
        main(["export-sqlite", str(legacy), str(target)])
    assert not target.exists()


def test_migration_only_config_never_opens_local_store(tmp_path, monkeypatch):
    worker = worker_with_catalog()
    worker.client.settings.rules_cache_path = tmp_path / "rules.json"
    monkeypatch.delenv("VISUAL_SYNC_STORE", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("MIGRATION_DATABASE_URL", "postgres://nonruntime@127.0.0.1")
    with pytest.raises(ValueError, match="DATABASE_URL"):
        worker.poll(Mock(), 1000, Mock())
    assert not list(tmp_path.iterdir())


def test_standby_checks_schema_but_requires_empty_tables(pg):
    from app.visual_state import check_standby, main

    main(["migrate"])
    check_standby(pg)
    pg.execute("INSERT INTO progress VALUES ('oc_test', 123)")
    with pytest.raises(ValueError, match="非空"):
        check_standby(pg)
    assert pg.execute("SELECT cursor FROM progress").fetchone() == (123,)


def test_pg_person_owner_and_pending_product_survive_replay(pg, monkeypatch):
    from app.visual_state import main

    main(["migrate"])
    worker = worker_with_catalog()
    worker.client.settings = SimpleNamespace(base_token="test", members_table_id="load")
    worker.catalog[0]["fields"]["负责人"] = [{"id": "c", "name": "甲"}]
    worker.client.get_records.return_value = [{"fields": {"人员": [{"id": "c"}]}}]
    worker.client.create_visual_record.side_effect = ["rec1", "rec2"]
    worker.bot = Mock()
    monkeypatch.setattr("app.visual_sync.alert_open_id", lambda uid, *_: "alert_" + uid)
    error = Mock()
    monkeypatch.setattr("app.visual_sync.send_error", error)
    msg = message(worker, worker.config["always_mention"], "ABC1234帽子 上新\nABC1234手套 上新")
    for expected in (2, 0):
        with pg.transaction():
            assert len(worker.queue_message(pg, msg)) == expected
        worker.deliver(pg)
    assert worker.client.create_visual_record.call_count == 2
    worker.client.get_records.assert_called_once_with("load", fields=["人员"])
    worker.bot.send_card.assert_called_once()
    assert worker.bot.send_card.call_args.args[0] == "alert_c"
    assert pg.execute("SELECT sent, notify_attempts, retry_at IS NULL FROM jobs ORDER BY sent").fetchall() == [
        (0, 0, True), (1, 1, False)]
    error.assert_not_called()


def test_release_allows_only_registered_manual_reviews(pg):
    from app.visual_state import main
    from ci.check import check_unsent

    main(["migrate"])
    fields = worker_with_catalog().config["fields"]
    pending = {"货号": "ABC1234", "修改信息": "【待确认】品名冲突"}
    pg.execute("INSERT INTO jobs(id,source,payload,record,retry_at) VALUES ('j','s',%s,'rec',NULL)",
               (json.dumps(pending),))
    check_unsent(pg, fields)
    for invalid in ({"负责人": [{"id": "a"}]}, {"货号": ""}, {"修改信息": "业务消息"}):
        pg.execute("UPDATE jobs SET payload=%s", (json.dumps(pending | invalid),))
        with pytest.raises(ValueError):
            check_unsent(pg, fields)
    for record, retry, attempts in [(None, None, 0), ("rec", 0, 0), ("rec", None, 1)]:
        pg.execute("UPDATE jobs SET payload=%s, record=%s, retry_at=%s, notify_attempts=%s",
                   (json.dumps(pending), record, retry, attempts))
        with pytest.raises(ValueError):
            check_unsent(pg, fields)
