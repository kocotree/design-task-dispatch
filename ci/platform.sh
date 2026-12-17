#!/usr/bin/env bash
set -euo pipefail
umask 077
[[ "$SSH_USERNAME" == deploy && "$SSH_PORT" == 22 && "$SSH_HOST" =~ ^[0-9.]+$ ]]
[[ "$FINGERPRINT" == SHA256:* && -n "$SSH_KEY" ]]
[[ "$GITHUB_RUN_ID" =~ ^[0-9]+$ && "$GITHUB_RUN_ATTEMPT" =~ ^[0-9]+$ ]]
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
printf '%s\n' "$SSH_KEY" > "$work/key"
unset SSH_KEY
echo "::add-mask::$SSH_HOST"
for i in {1..3}; do
    if ssh-keyscan -T 12 -t ed25519 -p "$SSH_PORT" "$SSH_HOST" > "$work/scan" 2>/dev/null; then break; fi
    sleep 3
done
while read -r line; do
    [[ -n "$line" && "$line" != \#* ]] || continue
    if [[ $(ssh-keygen -lf - <<< "$line" | awk '{print $2}') == "$FINGERPRINT" ]]; then
        printf '%s\n' "$line" > "$work/known"
        break
    fi
done < "$work/scan"
test -s "$work/known" || { echo 'Host fingerprint mismatch'; exit 1; }
remote() {
    ssh -o BatchMode=yes -o IdentitiesOnly=yes -o ConnectTimeout=20 -o ServerAliveInterval=15 \
        -o StrictHostKeyChecking=yes -o UserKnownHostsFile="$work/known" -i "$work/key" \
        -p "$SSH_PORT" "$SSH_USERNAME@$SSH_HOST" "$@"
}
echo "Platform host fingerprint verified"
[[ "$MODE" == check || "$MODE" == deploy ]]
[[ "$DIGEST" =~ ^sha256:[0-9a-f]{64}$ ]]
host=design-dispatch.kktree.cn
project=/opt/apps/design-dispatch
incoming=".release-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"
probe() {
    local address
    address=$(curl --noproxy '*' -fsS --connect-timeout 8 --max-time 20 \
        -D "$work/headers" -o "$work/health" -w '%{remote_ip}' "https://$host/health")
    [[ "$address" == "$SSH_HOST" ]]
    if grep -qi '^x-dispatch-route:' "$work/headers"; then exit 1; fi
    jq -e '. == {"status":"ok"}' "$work/health" >/dev/null
}
probe
tar -cf - compose.platform.yaml ci/check.py ci/release.sh | \
    remote "set -eu; umask 077; cd $project; test -s .env.platform; mkdir '$incoming'; tar -xf - -C '$incoming'"
remote "set -eu; cd $project; trap 'rm -rf -- $incoming' EXIT
    cmp -s compose.platform.yaml $incoming/compose.platform.yaml || { echo 'Compose changed. Review platform configuration first.'; exit 1; }
    bash $incoming/ci/release.sh $MODE $DIGEST"
probe
echo "Direct HTTPS endpoint verified"
