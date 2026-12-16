"""One-off design state handoff. No business data in stdout, arguments, git or artifacts."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import zlib

from app.visual_state import (COLUMNS, check_progress, check_standby, compare, copy_rows,
                              postgres, read_tables, validate, write_new)


def require(ok):
    if not ok:
        raise ValueError("Handoff invariant failed")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def unpack(raw, expected, chat):
    require(sha(raw) == expected)
    data = json.loads(zlib.decompress(raw))
    require(data["version"] == 1)
    validate(data["tables"], chat)
    require({"rules.json", "rotation.json"} <= set(data["files"]))
    for name, value in data["files"].items():
        require(name in ("rules.json", "rotation.json") or re.fullmatch(
            r"(notifications|material_scopes)/[0-9a-f]{64}\.(json|lock|tmp)", name))
        content = base64.b64decode(value, validate=True)
        if name.endswith(".json"):
            json.loads(content)
        elif name.endswith(".lock"):
            require(not content)
    return data


def verify_cache(root, data, *, partial=False):
    present = set()
    for path in root.rglob("*"):
        key = path.relative_to(root).as_posix()
        require(not path.is_symlink())
        if path.is_dir():
            require(key in ("notifications", "material_scopes"))
            continue
        require(path.is_file() and key in data["files"])
        require(path.read_bytes() == base64.b64decode(data["files"][key]))
        present.add(key)
    require(partial or present == set(data["files"]))


def install_cache(root, data):
    verify_cache(root, data, partial=True)
    for key, value in data["files"].items():
        dest = root / key
        dest.parent.mkdir(mode=0o700, exist_ok=True)
        if not dest.exists():
            write_new(dest, base64.b64decode(value))
    verify_cache(root, data)


def check_config(data):
    config = {str(p): sha(p.read_bytes()) for pattern in ("config/*.json", "config/*.toml", "prompts/*.md")
              for p in Path(".").glob(pattern)}
    require(config == data["config"])
    settings = {k: v for k, v in os.environ.items() if k.startswith(("FEISHU_", "DEEPSEEK_"))
                or k in ("WEBHOOK_TOKEN", "VISUAL_SYNC_CHAT_ID")}
    require(sha(json.dumps(settings, sort_keys=True).encode()) == data["settings"])


def main(action):
    chat = os.environ["VISUAL_SYNC_CHAT_ID"]
    root = Path("/app/cache")
    directory = Path("/transfer")
    if action == "stage":
        raw = base64.b64decode(sys.stdin.buffer.read().strip(), validate=True)
        expected = sha(raw)
    else:
        expected = sys.stdin.readline().strip()
        require(re.fullmatch("[a-f0-9]{64}", expected))
        raw = (directory / expected).read_bytes()
    data = unpack(raw, expected, chat)
    tables = data["tables"]
    if action == "import":
        with postgres(migrate=True) as db, db.transaction():
            require(db.info.dbname == "design_task_dispatch" and db.info.port == 5432)
            require(db.execute("SELECT session_user, current_user").fetchone() == (
                "design_task_dispatch_migrator", "design_task_dispatch_owner"))
            db.execute("SET LOCAL lock_timeout = '3s'")
            db.execute("LOCK TABLE " + ",".join(COLUMNS) + " IN SHARE ROW EXCLUSIVE MODE")
            if any(read_tables(db).values()):
                compare(db, tables)
            else:
                copy_rows(db, tables)
        print("State transfer committed and verified")
        return
    require(not os.getenv("MIGRATION_DATABASE_URL"))
    check_config(data)
    with postgres() as db, db.transaction():
        require(db.info.dbname == "design_task_dispatch" and db.info.port == 6432)
        require(db.execute("SELECT current_user").fetchone() == ("design_task_dispatch_app",))
        if action == "online":
            check_progress(db, chat)
            require(db.execute("SELECT cursor FROM progress WHERE chat=%s", (chat,)).fetchone()[0]
                    > tables["progress"][0][1])
            require(not db.execute("SELECT 1 FROM read_retries LIMIT 1").fetchone())
            for key, raw_value in data["files"].items():
                if key.startswith("notifications/") and key.endswith(".json"):
                    require((root / key).read_bytes() == base64.b64decode(raw_value))
            print("Live cursor advanced, history sync caught up and original receipts intact")
            return
        require(os.environ["DESIGN_DISPATCH_MODE"] == "standby" and os.environ["VISUAL_SYNC_ENABLED"] == "0")
        if action == "stage":
            check_standby(db)
            verify_cache(root, data, partial=True)
            path = directory / expected
            if not path.exists():
                write_new(path, raw)
            require(path.read_bytes() == raw)
            print("Snapshot staged, configuration matches, cache and database ready")
        elif action == "cache":
            if any(read_tables(db).values()):
                compare(db, tables)
            install_cache(root, data)
            print("File set and bytes match")
        elif action == "verify":
            check_progress(db, chat)
            compare(db, tables)
            verify_cache(root, data)
            print("Runtime verification passed for all tables and files")
        else:
            raise ValueError("Unsupported action")


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except Exception as exc:
        sys.exit(f"State handoff failed at {sys.argv[1]} ({type(exc).__name__}, line {exc.__traceback__.tb_next.tb_lineno})")
