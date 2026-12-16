#!/usr/bin/env bash
# 仅在平台项目目录内安装待机版本。不替换已接单的服务或已交接的状态。
set -euo pipefail
umask 077
root=/opt/apps/design-dispatch
cd "$root"
[[ "$(pwd -P)" == "$root" && -s .env.platform && ! -L .env.platform ]]
[[ "$1" =~ ^\.prepare-[0-9]+-[0-9]+$ && "$2" =~ ^sha256:[0-9a-f]{64}$ ]]
incoming=$root/$1
image=ghcr.io/kocotree/design-task-dispatch@$2
exec 9>.standby.lock
flock -n 9
echo "Checking platform project and existing deployment"
test -d "$incoming" && test ! -L "$incoming"
trap 'rm -rf -- "$incoming"' EXIT
for path in .env config prompts cache transfer compose.platform.yaml compose.standby.yaml; do
    test ! -L "$path"
done
if [[ -e .env ]]; then
    for flag in DESIGN_DISPATCH_MODE=standby DESIGN_DISPATCH_INGRESS=false DESIGN_DISPATCH_ENABLE_SYNC=0 VISUAL_SYNC_ENABLED=0; do
        grep -Fxq "$flag" .env
    done
    test -f .standby-installed
else
    for path in config prompts cache transfer compose.platform.yaml compose.standby.yaml; do
        test ! -e "$path"
    done
fi
existing=$(docker ps -aq --filter label=com.docker.compose.project=design-dispatch)
for id in $existing; do
    test -f .standby-installed
    test "$(docker inspect --format '{{index .Config.Labels "design-dispatch.mode"}}' "$id")" = standby
done
docker network inspect traefik >/dev/null
echo "Pulling immutable candidate"
docker pull "$image" >/dev/null
IFS= read -r bundle
if [[ ! -f .env ]]; then
    [[ "$bundle" =~ ^[A-Za-z0-9+/=]+\.[A-Za-z0-9+/=]+$ ]]
    printf '%s' "${bundle%%.*}" | base64 -d > "$incoming/.env"
    printf '%s' "${bundle#*.}" | base64 -d > "$incoming/config/notifications.toml"
    test "$(wc -l < "$incoming/.env")" -eq 19
    ! grep -qEv '^(FEISHU_[A-Z0-9_]+|DEEPSEEK_[A-Z0-9_]+|WEBHOOK_TOKEN|VISUAL_SYNC_CHAT_ID)=[A-Za-z0-9.:/_+=-]+$' "$incoming/.env" || exit 1
    printf '%s\n' DESIGN_DISPATCH_MODE=standby DESIGN_DISPATCH_ENABLE_SYNC=0 DESIGN_DISPATCH_INGRESS=false VISUAL_SYNC_ENABLED=0 >> "$incoming/.env"
    mkdir -m 700 cache transfer
    mv "$incoming/config" "$incoming/prompts" .
    docker run --rm --network none --user 0:0 --cap-drop ALL --cap-add CHOWN --cap-add FOWNER --cap-add DAC_OVERRIDE \
        -v "$root/cache:/cache" -v "$root/transfer:/transfer" -v "$root/config:/cfg" -v "$root/prompts:/templates" \
        --entrypoint sh "$image" -ec '
        chmod 750 /cfg /templates
        chmod 640 /cfg/* /templates/*
        chgrp -R 10001 /cfg /templates
        chown 10001:10001 /cache /transfer'
    touch .standby-installed
else
    # 已安装后禁止用仓库中的样例覆盖线上挂载。
    test -s config/notifications.toml
    for path in "$incoming"/config/*.json "$incoming"/prompts/*.md; do
        cmp -s "$path" "${path#"$incoming/"}"
    done
    sed '/^DESIGN_DISPATCH_IMAGE=/d' .env > "$incoming/.env"
fi
if [[ -n "$bundle" ]]; then
    # 精确比对首次交接的配置，不在日志里输出任何文件内容或摘要。
    printf '%s' "${bundle%%.*}" | base64 -d | cmp -s - <(grep -E '^(FEISHU_|DEEPSEEK_|WEBHOOK_TOKEN=|VISUAL_SYNC_CHAT_ID=)' "$incoming/.env")
    printf '%s' "${bundle#*.}" | base64 -d | cmp -s - config/notifications.toml
    echo "Business environment and notification file match the handoff"
fi
unset bundle
printf 'DESIGN_DISPATCH_IMAGE=%s\n' "$image" >> "$incoming/.env"
chmod 600 "$incoming/.env"
mv "$incoming/.env" .env
mv "$incoming"/compose.*.yaml .
compose() {
    docker compose -f compose.platform.yaml -f compose.standby.yaml --profile live "$@"
}
compose --profile migrate config --quiet
echo "Checking migration connection and schema"
compose run --rm -T --no-deps --entrypoint .venv/bin/python migrate - <<'PY'
import sys
from app.visual_state import postgres
try:
    with postgres(migrate=True) as db:
        if db.info.dbname != "design_task_dispatch" or db.info.port != 5432:
            sys.exit("Unexpected migration database or port")
        # 平台给迁移账号设置了默认角色，建表必须归专库 owner 所有。
        if db.execute("SELECT session_user, current_user").fetchone() != (
                "design_task_dispatch_migrator", "design_task_dispatch_owner"):
            sys.exit("Unexpected migration login or effective role")
        print("Direct connection, migration login and owner role verified")
except Exception as exc:
    sys.exit(f"Migration preflight failed ({type(exc).__name__})")
PY
compose run --rm -T --no-deps migrate
compose run --rm -T --no-deps --entrypoint .venv/bin/python web - <<'PY'
import sys
from app.visual_state import check_standby, postgres
try:
    with postgres() as db, db.transaction():
        check_standby(db)
except Exception as exc:
    sys.exit(f"Empty database or permission check failed ({type(exc).__name__})")
PY
echo "Starting health-only web service"
compose up -d --no-deps --wait --wait-timeout 100 web
compose exec -T web .venv/bin/python - < "$incoming/ci/verify-standby.py"
web=$(compose ps -q web)
test "$(docker inspect -f '{{.State.Health.Status}} {{.RestartCount}}' "$web")" = "healthy 0"
test "$(docker inspect -f '{{.Config.Image}}' "$web")" = "$image"
echo "Healthy standby, no restarts, exact image verified"
