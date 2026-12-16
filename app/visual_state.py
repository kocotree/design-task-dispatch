"""视觉群状态的离线交接工具。仅迁移命令可以建表，运行进程只使用 DATABASE_URL。"""

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys


# 顺序固定，SQLite 历史升级产生的列顺序可能不同。时间戳保留毫秒和双精度秒。
COLUMNS = {
    "progress": ("chat", "cursor"),
    "read_retries": ("chat", "attempts", "retry_at"),
    "jobs": ("id", "source", "payload", "record", "sent", "notification_body",
             "notify_attempts", "register_attempts", "retry_at", "notify_after"),
    "message_images": ("message", "image", "position", "token"),
    "owner_rotation": ("owner", "last_member"),
}
DDL = (
    "CREATE TABLE IF NOT EXISTS progress (chat TEXT PRIMARY KEY, cursor BIGINT NOT NULL CHECK (cursor > 0))",
    "CREATE TABLE IF NOT EXISTS read_retries (chat TEXT PRIMARY KEY, attempts INTEGER NOT NULL, retry_at DOUBLE PRECISION)",
    """CREATE TABLE IF NOT EXISTS jobs (
        id TEXT PRIMARY KEY, source TEXT UNIQUE NOT NULL, payload TEXT, record TEXT,
        sent INTEGER NOT NULL DEFAULT 0 CHECK (sent IN (0,1)), notification_body TEXT,
        notify_attempts INTEGER NOT NULL DEFAULT 0, register_attempts INTEGER NOT NULL DEFAULT 0,
        retry_at DOUBLE PRECISION DEFAULT 0, notify_after DOUBLE PRECISION NOT NULL DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS message_images (
        message TEXT, image TEXT, position INTEGER NOT NULL, token TEXT, PRIMARY KEY (message, image))""",
    "CREATE TABLE IF NOT EXISTS owner_rotation (owner TEXT PRIMARY KEY, last_member TEXT NOT NULL)",
)


def uses_postgres():
    """旧机未配置数据库时保持原行为。平台显式指定 PostgreSQL，缺失凭据时禁止回落。"""
    configured = "DATABASE_URL" in os.environ or "MIGRATION_DATABASE_URL" in os.environ
    default = "postgresql" if configured else "sqlite"
    backend = os.getenv("VISUAL_SYNC_STORE", default)
    if backend not in ("postgresql", "sqlite"):
        raise ValueError("VISUAL_SYNC_STORE 必须是 postgresql 或 sqlite")
    return backend == "postgresql"


def postgres(*, migrate=False):
    import psycopg

    key = "MIGRATION_DATABASE_URL" if migrate else "DATABASE_URL"
    url = os.getenv(key, "").strip()
    if not url:
        raise ValueError(f"缺少 {key}")
    try:
        # 运行账号通过事务池连接。禁用服务端预编译，不依赖跨事务的会话状态。
        db = psycopg.connect(url, connect_timeout=5, prepare_threshold=None, autocommit=True)
    except (psycopg.Error, ValueError):
        raise RuntimeError(f"{key} 连接失败，请检查地址、权限和数据库状态") from None
    if db.info.dbname not in {"design_task_dispatch", "design_task_dispatch_test"}:
        db.close()
        raise ValueError(f"{key} 未指向美工分配专用库")
    return db


def check_schema(db):
    """检查字段和运行账号权限，不通过写入测试数据探测权限。"""
    if db.execute("SHOW transaction_read_only").fetchone() == ("on",):
        raise ValueError("视觉群数据库处于只读状态")
    for table, columns in COLUMNS.items():
        db.execute(f"SELECT {','.join(columns)} FROM {table} LIMIT 0")
        required = ["UPDATE"]
        if table != "progress":
            required.append("INSERT")
        if table == "read_retries":
            required.append("DELETE")
        allowed, = db.execute(
            "SELECT bool_and(has_table_privilege(%s::text, privilege)) FROM unnest(%s::text[]) AS p(privilege)",
            (table, required),
        ).fetchone()
        if not allowed:
            raise ValueError(f"视觉群运行账号缺少 {table} 写权限")


def check_standby(db):
    check_schema(db)
    for table in COLUMNS:
        if db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
            raise ValueError(f"视觉群状态表 {table} 非空，停止预部署")


def check_progress(db, chat):
    """空库和配错群都不能按当前时间重置游标。"""
    check_schema(db)
    rows = db.execute("SELECT chat, cursor FROM progress").fetchall()
    if len(rows) != 1 or rows[0][0] != chat or not rows[0][1] or rows[0][1] < 0:
        raise ValueError("缺少唯一且匹配目标群的有效进度，请先核对并导入旧机快照")


def read_tables(db):
    """仅使用固定表名和列名，按主键排序后逐字段核对。"""
    tables = {}
    for table, columns in COLUMNS.items():
        fields = ",".join(columns)
        if isinstance(db, sqlite3.Connection):
            names = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
            if names - set(columns):
                raise ValueError(f"旧库 {table} 有未识别字段，需先确认迁移方式")
            if table == "jobs" and "notify_after" not in names:
                # 新装的 SQLite 库没有早期版本的遗留列。
                fields = ",".join(columns[:-1]) + ",0.0"
        rows = db.execute(f"SELECT {fields} FROM {table}").fetchall()
        tables[table] = sorted(map(list, rows), key=lambda row: row[:2] if table == "message_images" else row[0])
    return tables


def digest(tables):
    encoded = json.dumps(tables, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def validate(tables, chat):
    if set(tables) != set(COLUMNS) or any(len(row) != len(COLUMNS[t]) for t in tables for row in tables[t]):
        raise ValueError("快照表或列不完整")
    progress = tables["progress"]
    if (len(progress) != 1 or progress[0][0] != chat or type(progress[0][1]) is not int
            or progress[0][1] <= 0 or any(row[0] != chat for row in tables["read_retries"])):
        raise ValueError("快照进度与目标群不符或无效")


def read_sqlite(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("SQLite 完整性检查未通过")
        return read_tables(db)


def write_new(path, data):
    with open(path, "xb", opener=lambda name, flags: os.open(name, flags, 0o600)) as file:
        file.write(data)
        file.flush()
        os.fsync(file.fileno())


def create_schema(db):
    for statement in DDL:
        db.execute(statement)


def copy_rows(db, tables):
    marker = "?" if isinstance(db, sqlite3.Connection) else "%s"
    for table, columns in COLUMNS.items():
        if tables[table]:
            values = ",".join([marker] * len(columns))
            db.cursor().executemany(f"INSERT INTO {table} ({','.join(columns)}) VALUES ({values})", tables[table])
    compare(db, tables)


def compare(db, tables):
    if digest(read_tables(db)) != digest(tables):
        raise ValueError("数据库与快照不一致，拒绝覆盖")


def restore_sqlite(path, tables):
    # 仅供旧机离线回退。先在内存完成事务，再独占创建新文件，绝不写原库。
    with closing(sqlite3.connect(":memory:")) as db:
        create_schema(db)
        with db:
            copy_rows(db, tables)
        write_new(path, db.serialize())


def main(argv=None):
    parser = argparse.ArgumentParser(description="视觉群同步状态迁移与比对")
    actions = parser.add_subparsers(dest="action", required=True)
    for name in ("migrate", "check", "export-sqlite", "import", "verify", "export-postgres", "restore-sqlite"):
        command = actions.add_parser(name)
        if name == "export-sqlite":
            command.add_argument("database", type=Path)
        if name not in ("migrate", "check"):
            command.add_argument("snapshot", type=Path)
        if name == "restore-sqlite":
            command.add_argument("database", type=Path)
    args = parser.parse_args(argv)
    action = args.action
    if action == "migrate":
        with postgres(migrate=True) as db, db.transaction():
            create_schema(db)
        print("视觉群状态表已就绪")
        return

    chat = os.getenv("VISUAL_SYNC_CHAT_ID", "").strip()
    if not chat.startswith("oc_"):
        raise ValueError("缺少有效 VISUAL_SYNC_CHAT_ID")
    if action == "check":
        with postgres() as db, db.transaction():
            check_progress(db, chat)
        print("视觉群状态表与群进度检查通过")
        return
    if action.startswith("export-"):
        if action == "export-sqlite":
            tables = read_sqlite(args.database)
        else:
            with postgres() as db, db.transaction():
                db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                tables = read_tables(db)
        validate(tables, chat)
        snapshot = dict(version=1, sha256=digest(tables), tables=tables)
        write_new(args.snapshot, json.dumps(snapshot, ensure_ascii=False).encode())
    else:
        snapshot = json.loads(args.snapshot.read_bytes())
        tables = snapshot["tables"]
        if snapshot.get("version") != 1 or snapshot.get("sha256") != digest(tables):
            raise ValueError("快照版本或校验值不正确")
        validate(tables, chat)
        if action == "restore-sqlite":
            restore_sqlite(args.database, tables)
        elif action == "verify":
            with postgres() as db, db.transaction():
                db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                compare(db, tables)
        else:
            with postgres(migrate=True) as db, db.transaction():
                db.execute("SET LOCAL lock_timeout = '3s'")
                db.execute("LOCK TABLE " + ",".join(COLUMNS) + " IN SHARE ROW EXCLUSIVE MODE")
                if any(read_tables(db).values()):
                    compare(db, tables)
                else:
                    copy_rows(db, tables)
    print(action, {name: len(rows) for name, rows in tables.items()}, "sha256", digest(tables))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # 数据库异常详情可能包含原消息、人员或连接凭据。
        reason = str(exc) if type(exc) is ValueError else type(exc).__name__
        sys.exit(f"视觉群状态操作失败，{reason}")
