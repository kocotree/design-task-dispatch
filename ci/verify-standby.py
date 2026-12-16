"""从标准输入在待机容器执行。任何失败只报告阶段，不记录密钥、连接信息或业务内容。"""

from dataclasses import replace
import logging
import os
from pathlib import Path
import sys
import tempfile

import httpx

from app.config import Settings, load_fields
from app.feishu import FeishuClient
from app.notifications import EVENT_LABELS, load_notifications
from app.rules import normalize_rules
from app.visual_state import check_standby, postgres
from app.visual_sync import VisualSync


def require(ok):
    if not ok:
        raise RuntimeError("verification failed")


def database():
    with postgres() as db, db.transaction():
        require(db.info.dbname == "design_task_dispatch" and db.info.port == 6432)
        require(db.execute("SELECT current_user").fetchone() == ("design_task_dispatch_app",))
        check_standby(db)


logging.disable(logging.CRITICAL)
stage = "isolation"
try:
    require(os.getenv("DESIGN_DISPATCH_MODE") == "standby")
    require(os.getenv("VISUAL_SYNC_ENABLED") == "0")
    require(os.getenv("VISUAL_SYNC_STORE") == "postgresql" and not os.getenv("MIGRATION_DATABASE_URL"))
    require(os.geteuid() == 10001)
    with httpx.Client(base_url="http://127.0.0.1:8000", trust_env=False) as local:
        require(local.get("/health").json() == {"mode": "standby", "status": "ok"})
        for name in ("task", "notify"):
            require(local.post("/webhook/" + name, json={}).status_code == 503)
    print("Standby health and both internal webhook blocks OK")
    stage = "runtime database, privileges and empty tables"
    database()
    print("Pooled runtime connection and five empty tables OK")
    stage = "configuration and mounts"
    settings = Settings.from_env()
    settings.validate_ai()
    require(settings.prompt_path.read_text().strip())
    mapping = load_fields(settings.fields_path)
    for event in EVENT_LABELS:
        load_notifications(settings.fields_path.parent / "notifications.toml", event)
    require(not os.access(settings.fields_path, os.W_OK))
    with tempfile.TemporaryFile(dir=settings.rules_cache_path.parent) as probe:
        probe.write(b"ok")
        probe.flush()
    require(not list(Path("/app/cache").glob("*.sqlite3*")))
    stage = "Feishu data, members and rules"
    client = FeishuClient(settings)
    fields = {field["field_name"] for field in client.get_fields()}
    require({mapping["title"], mapping["description"]} <= fields)
    require(normalize_rules(client.get_rules(), settings.rule_fields_path))
    require(client._list_all(settings.members_table_id, "fields"))
    stage = "Feishu notification credentials"
    require(settings.alert_app_id and settings.alert_app_secret)
    require(FeishuClient(replace(settings, app_id=settings.alert_app_id,
                                app_secret=settings.alert_app_secret))._access_token())
    print("Mounts, notification configuration and both Feishu apps OK")
    stage = "read-only history preview"
    worker = VisualSync(client)
    require(client._list_all(worker.config["table"], "fields"))
    messages = list(worker.messages(limit=20))
    require(messages)
    seen, rotation = set(), {}
    for message in reversed(messages):
        worker.preview(message, seen, rotation)
    print("Visual history preview OK")
    stage = "model list"
    require(settings.ai_base_url in ("https://api.deepseek.com", "https://api.deepseek.com/v1"))
    response = httpx.get(settings.ai_base_url + "/models", timeout=15,
                         headers={"Authorization": f"Bearer {settings.ai_key}"})
    response.raise_for_status()
    require(settings.ai_model in {item["id"] for item in response.json()["data"]})
    print("Configured model available via GET /models")
    stage = "final database check"
    database()
    print("Standby verified, state tables remain empty")
except Exception as exc:
    sys.exit(f"Standby verification failed at {stage} ({type(exc).__name__})")
