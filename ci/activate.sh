#!/usr/bin/env bash
set -euo pipefail
umask 077
cd /opt/apps/design-dispatch
[[ "$1" =~ ^\.handoff-[0-9]+-[0-9]+$ && -d "$1" && ! -L "$1" ]]
incoming="$PWD/$1"
trap 'rm -rf -- "$incoming"' EXIT
exec 9>.standby.lock
flock -n 9
IFS= read -r payload
image=ghcr.io/kocotree/design-task-dispatch@sha256:5d9a183fd8617b42f8ca12ad4147b27f523038e73c3aa647fcb8e2dc6ed23eea
grep -Fxq "DESIGN_DISPATCH_IMAGE=$image" .env
[[ -f .standby-installed && ! -L .env && ! -L .env.platform ]]
compose() {
    docker compose -f compose.platform.yaml --profile live "$@"
}
web=$(compose ps -q web)
test -n "$web"
test "$(docker inspect -f '{{.Config.Image}}' "$web")" = "$image"
test "$(docker inspect -f '{{.State.Health.Status}} {{.RestartCount}}' "$web")" = 'healthy 0'
script=$(cat "$incoming/ci/transfer.py")
transfer() {
    if [[ "$1" == import ]]; then
        printf '%s\n' "$payload" | compose run -T --rm --no-deps --entrypoint .venv/bin/python migrate -c "$script" import
    else
        printf '%s\n' "$payload" | compose run -T --rm --no-deps -v "$PWD/transfer:/transfer" \
            --entrypoint .venv/bin/python web -c "$script" "$1"
    fi
}
if [[ "$2" != verify ]]; then
    test "$(docker inspect -f '{{index .Config.Labels "design-dispatch.mode"}}' "$web")" = standby
    for flag in DESIGN_DISPATCH_MODE=standby DESIGN_DISPATCH_ENABLE_SYNC=0 DESIGN_DISPATCH_INGRESS=false VISUAL_SYNC_ENABLED=0; do
        grep -Fxq "$flag" .env
    done
    if [[ "$2" == stage ]]; then
        transfer stage
        exit 0
    fi
    [[ "$2" == activate && "$payload" =~ ^[0-9a-f]{64}$ ]]
    transfer cache
    transfer import
    transfer verify
    echo "Promoting the verified image"
    sed -e 's/^DESIGN_DISPATCH_MODE=standby$/DESIGN_DISPATCH_MODE=live/' \
        -e 's/^DESIGN_DISPATCH_ENABLE_SYNC=0$/DESIGN_DISPATCH_ENABLE_SYNC=1/' \
        -e 's/^DESIGN_DISPATCH_INGRESS=false$/DESIGN_DISPATCH_INGRESS=true/' \
        -e 's/^VISUAL_SYNC_ENABLED=0$/VISUAL_SYNC_ENABLED=1/' .env > "$incoming/live"
    chmod 600 "$incoming/live"
    cp -p .env "$incoming/standby"
    mv "$incoming/live" .env
    if ! compose config --quiet; then
        mv "$incoming/standby" .env
        exit 1
    fi
    compose up --wait --wait-timeout 90 --no-deps -d web
fi
web=$(compose ps -q web)
test -n "$web"
test "$(docker inspect -f '{{.Config.Image}}' "$web")" = "$image"
test "$(docker inspect -f '{{.State.Health.Status}} {{.RestartCount}}' "$web")" = 'healthy 0'
compose exec -T web .venv/bin/python - <<'PY'
import os, httpx
assert os.environ["DESIGN_DISPATCH_MODE"]=="live"
assert os.environ["VISUAL_SYNC_ENABLED"]=="1" and not os.environ.get("MIGRATION_DATABASE_URL")
with httpx.Client(base_url="http://127.0.0.1:8000", trust_env=False) as client:
    assert client.get("/health").json()=={"status":"ok"}
    for path in ("/webhook/task", "/webhook/notify"):
        assert client.post(path, json={}).status_code==401
        assert client.post(path, json={}, headers={"X-Webhook-Token":os.environ["WEBHOOK_TOKEN"]}).status_code==400
print("Live service, auth and invalid-input rejection verified")
PY
if [[ "$2" == verify ]]; then
    test "$(compose ps -q web | wc -l)" = 1
    compose exec -T web .venv/bin/python - <<'PYVERIFY'
import sys, os
from pathlib import Path
from app.visual_state import postgres, check_progress
try:
    with postgres() as db, db.transaction():
        assert db.info.port == 6432
        assert db.execute("SELECT current_user").fetchone() == ("design_task_dispatch_app",)
        check_progress(db, os.environ["VISUAL_SYNC_CHAT_ID"])
        assert not db.execute("SELECT 1 FROM read_retries LIMIT 1").fetchone()
        assert not db.execute("SELECT 1 FROM jobs WHERE sent=0 AND retry_at IS NULL LIMIT 1").fetchone()
    cache=Path("/app/cache")
    assert not list(cache.glob("*.sqlite3*"))
    assert (cache/"rules.json").is_file() and (cache/"rotation.json").is_file()
    assert os.access(cache, os.W_OK)
    print("Single healthy live web service, correct runtime role, no exhausted jobs or read retries")
except Exception as error:
    sys.exit(f"Live database check failed ({type(error).__name__})")
PYVERIFY
    if docker logs --tail 400 "$web" 2>&1 | grep -E 'Traceback|视觉群长连接中断|视觉群处理线程异常|视觉群.*补读失败|Worker failed to boot' >/dev/null; then
        echo "Check live service logs before proceeding"
        exit 1
    fi
fi
for i in {1..12}; do
    if docker logs --tail 300 "$web" 2>&1 | grep -F '视觉群长连接已就绪' >/dev/null; then
        echo 'Visual listener connected'
        break
    fi
    sleep 2
done
for i in {1..5}; do
    if transfer online; then
        echo 'Live application and history sync verified'
        exit 0
    fi
    sleep 4
done
exit 1
