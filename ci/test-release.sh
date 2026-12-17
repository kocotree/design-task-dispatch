#!/usr/bin/env bash
# Exercise release and rollback without a Docker socket or production secrets.
set -euo pipefail
sandbox=$(mktemp -d)
trap 'rm -rf "$sandbox"' EXIT
here=$(cd "$(dirname "$0")" && pwd)
cd "$sandbox"
mkdir ci bin
cp "$here/release.sh" ci/
touch .env.platform compose.platform.yaml ci/check.py
export PATH="$PWD/bin:$PATH"
export old="ghcr.io/kocotree/design-task-dispatch@sha256:$(printf '1%.0s' {1..64})"
candidate="sha256:$(printf '2%.0s' {1..64})"
export new="ghcr.io/kocotree/design-task-dispatch@$candidate"
cat > .env <<EOF
DESIGN_DISPATCH_MODE=live
DESIGN_DISPATCH_ENABLE_SYNC=1
DESIGN_DISPATCH_INGRESS=true
DESIGN_DISPATCH_IMAGE=$old
PRESERVE=keep
EOF
chmod 600 .env
cp .env initial
cat > bin/docker <<'DOCKER'
#!/usr/bin/env bash
set -eu
image=$(sed -n 's/^DESIGN_DISPATCH_IMAGE=//p' .env)
case "$*" in
    'compose '*" ps -q web") echo current ;;
    'compose '*" config --quiet") ;;
    'compose '*" exec "*) cat >/dev/null; [[ "${fail:-}" != health || "$image" != "$new" ]] ;;
    'compose '*" run "*) cat >/dev/null; echo preflight >> trace; [[ "${fail:-}" != preflight ]] ;;
    'compose '*" up "*) echo "$image" >> trace; [[ "${fail:-}" != start || "$image" != "$new" ]] ;;
    'inspect '*Config.Image*) echo "$image" ;;
    'inspect '*State.Health.Status*) echo healthy ;;
    'logs --since 5m '*) if [[ "${fail:-}" == busy ]]; then echo "任务开始"; fi ;;
    'logs '*) echo '视觉群长连接已就绪' ;;
    'pull '*) ;;
    *) echo "unrecognized operation" >&2; exit 20 ;;
esac
DOCKER
chmod +x bin/docker
run() { bash ci/release.sh "$@" </dev/null; }
for fail in preflight busy start health; do
    export fail
    : >trace
    if run deploy "$candidate"; then echo "Expected $fail to fail"; exit 1; fi
    cmp -s .env initial
    case "$fail" in
        preflight|busy) ! grep -q ghcr trace || exit 1 ;;
        *) test "$(tail -2 trace)" = "$(printf '%s\n%s' "$new" "$old")" ;;
    esac
done
unset fail
: >trace
run check "$candidate"
cmp -s .env initial
test "$(cat trace)" = preflight
run deploy "$candidate"
grep -Fxq "DESIGN_DISPATCH_IMAGE=$new" .env
grep -Fxq PRESERVE=keep .env
test "$(stat -c '%a' .env 2>/dev/null || stat -f '%Lp' .env)" = 600
test "$(grep -c ghcr trace)" -eq 1
run deploy "$candidate"
test "$(grep -c ghcr trace)" -eq 1
echo "Release safeguards and rollback passed"
