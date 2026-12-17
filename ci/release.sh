#!/usr/bin/env bash
# Execute inside the single platform project. The caller has already compared the Compose file.
set -euo pipefail
umask 077
mode=$1
[[ "$mode" == check || "$mode" == deploy ]]
[[ "$2" =~ ^sha256:[a-f0-9]{64}$ ]]
candidate="ghcr.io/kocotree/design-task-dispatch@$2"
scripts=$(cd "$(dirname "$0")" && pwd)
exec 9>.standby.lock
flock -n 9
unset DESIGN_DISPATCH_IMAGE DESIGN_DISPATCH_INGRESS DESIGN_DISPATCH_ENABLE_SYNC DESIGN_DISPATCH_MODE
for f in .env .env.platform compose.platform.yaml; do
    [[ -f "$f" && ! -L "$f" ]]
done
for flag in DESIGN_DISPATCH_MODE=live DESIGN_DISPATCH_ENABLE_SYNC=1 DESIGN_DISPATCH_INGRESS=true; do
    grep -Fxq "$flag" .env
done
current=$(sed -n 's/^DESIGN_DISPATCH_IMAGE=//p' .env)
[[ "$current" =~ ^ghcr.io/kocotree/design-task-dispatch@sha256:[a-f0-9]{64}$ ]]

compose() {
    docker compose -f compose.platform.yaml --profile live "$@"
}
healthy() {
    local web
    web=$(compose ps -q web) || return 1
    [[ -n "$web" && "$web" != *$'\n'* ]] || return 1
    [[ $(docker inspect -f '{{.Config.Image}}' "$web") == "$1" ]] || return 1
    [[ $(docker inspect -f '{{.State.Health.Status}}' "$web") == healthy ]] || return 1
    compose exec -T web .venv/bin/python -B - live < "$scripts/check.py"
}
restart() {
    local web
    compose up --no-deps -d --wait --wait-timeout 100 web || return 1
    healthy "$1" || return 1
    web=$(compose ps -q web) || return 1
    for _ in {1..15}; do
        if docker logs --tail 300 "$web" 2>&1 | grep -F '视觉群长连接已就绪' >/dev/null; then
            return 0
        fi
        sleep 2
    done
    return 1
}
compose config --quiet
healthy "$current"
if [[ "$current" == "$candidate" ]]; then
    echo "Already running the selected digest"
    exit 0
fi
docker pull "$candidate" >/dev/null
DESIGN_DISPATCH_IMAGE="$candidate" compose run --rm -T --no-deps \
    -e DESIGN_DISPATCH_MODE=standby -e VISUAL_SYNC_ENABLED=0 \
    --entrypoint .venv/bin/python web -B - candidate < "$scripts/check.py"
if [[ "$mode" == check ]]; then
    echo "Candidate validated without replacing the running service"
    exit 0
fi
# A running task can still be using the model when no new requests arrive.
web=$(compose ps -q web)
recent=$(docker logs --since 5m "$web" 2>&1)
if grep -Eq '任务开始|任务完成|任务失败|视觉群消息|\[需求\]|\[优化\]' <<< "$recent"; then
    echo 'Recent work detected. Retry after the service is idle.' >&2
    exit 1
fi
previous=$(mktemp ./.release-previous.XXXXXXXX)
next=$(mktemp ./.release-next.XXXXXXXX)
trap 'rm -f -- "$next" "$previous"' EXIT
cp -p .env "$previous"
sed "s|^DESIGN_DISPATCH_IMAGE=.*|DESIGN_DISPATCH_IMAGE=$candidate|" "$previous" > "$next"
cmp -s .env "$previous"
mv "$next" .env
if compose config --quiet && restart "$candidate"; then
    echo 'Release healthy, visual listener connected'
    exit 0
fi
echo 'Release failed. Restoring the previous image.' >&2
mv "$previous" .env
restart "$current" || { echo 'Previous image needs operator attention' >&2; exit 2; }
exit 1
