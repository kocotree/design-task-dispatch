"""Read-only release checks. Do not instantiate a dispatcher or open a second listener."""

import json
import os
import sys
from pathlib import Path

import httpx

from app.config import Settings, load_fields
from app.notifications import EVENT_LABELS, load_notifications
from app.visual_state import check_progress, postgres
from app.visual_sync import VisualSync
from app.feishu import FeishuClient


def require(value):
    if not value:
        raise ValueError("check failed")


def check_unsent(db, fields):
    """仅跳过已成功登记且设计上无需通知的待核对款式。"""
    for record, retry_at, attempts, payload in db.execute(
            "SELECT record, retry_at, notify_attempts, payload FROM jobs WHERE sent=0"):
        require(record and retry_at is None and attempts == 0)
        row = json.loads(payload)
        require(row.get(fields["code"]) and fields["owner"] not in row
                and row.get(fields["body"], "").startswith("【待确认】"))


def check(phase):
    candidate = phase == "candidate"
    require(os.geteuid() == 10001)
    require(os.environ["DESIGN_DISPATCH_MODE"] == ("standby" if candidate else "live"))
    require(os.environ["VISUAL_SYNC_ENABLED"] == ("0" if candidate else "1"))
    require(os.environ["VISUAL_SYNC_STORE"] == "postgresql")
    require(not os.getenv("MIGRATION_DATABASE_URL"))
    settings = Settings.from_env()
    settings.validate_ai()
    load_fields(settings.fields_path)
    require(settings.prompt_path.read_text().strip())
    require(settings.alert_app_id and settings.alert_app_secret)
    for event in EVENT_LABELS:
        load_notifications(settings.fields_path.parent / 'notifications.toml', event)
    worker = VisualSync(FeishuClient(settings))
    require(settings.rules_cache_path.parent == Path("/app/cache"))
    require(os.access(settings.rules_cache_path.parent, os.W_OK))
    with postgres() as db, db.transaction(force_rollback=True):
        require(db.info.dbname == "design_task_dispatch" and db.info.port == 6432)
        require(db.execute("SELECT current_user").fetchone() == ("design_task_dispatch_app",))
        check_progress(db, settings.visual_sync_chat_id)
        if candidate:
            require(not db.execute("SELECT 1 FROM read_retries LIMIT 1").fetchone())
            check_unsent(db, worker.config["fields"])
    if not candidate:
        with httpx.Client(base_url="http://127.0.0.1:8000", trust_env=False) as client:
            require(client.get("/health").json() == {"status": "ok"})
            for name in ("task", "notify"):
                path = "/webhook/" + name
                require(client.post(path, json={}).status_code == 401)
                require(client.post(path, json={}, headers={"X-Webhook-Token": settings.webhook_token}).status_code == 400)
    print(phase, "configuration, runtime and progress verified")


if __name__ == "__main__":
    try:
        check(sys.argv[1])
    except Exception as error:
        sys.exit(f"Release check failed ({type(error).__name__})")
