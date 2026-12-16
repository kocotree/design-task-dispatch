#!/usr/bin/env bash
set -euo pipefail
umask 077
[[ "$SSH_USERNAME" == deploy && "$SSH_PORT" == 22 && "$SSH_HOST" =~ ^[0-9.]+$ ]]
[[ "$FINGERPRINT" == SHA256:* && -n "$SSH_KEY" && "$DIGEST" =~ ^sha256:[0-9a-f]{64}$ ]]
[[ "$GITHUB_RUN_ID" =~ ^[0-9]+$ && "$GITHUB_RUN_ATTEMPT" =~ ^[0-9]+$ ]]
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
printf '%s\n' "$SSH_KEY" > "$work/key"
unset SSH_KEY
bundle=$BOOTSTRAP
unset BOOTSTRAP
echo "::add-mask::$SSH_HOST"
ssh-keyscan -T 15 -p "$SSH_PORT" "$SSH_HOST" > "$work/scan" 2>/dev/null
while read -r line; do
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
incoming=".prepare-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"
project=/opt/apps/design-dispatch
tar -cf - compose.platform.yaml compose.standby.yaml config/*.json config/notifications.toml prompts/*.md \
    ci/verify-standby.py ci/install-standby.sh | \
    remote "umask 077 && cd $project && test -s .env.platform && mkdir '$incoming' && tar -xf - -C '$incoming'"
printf '%s\n' "$bundle" | remote "cd $project && bash '$incoming/ci/install-standby.sh' '$incoming' '$DIGEST'"
unset bundle
host=design-dispatch.kktree.cn
probe() {
    curl --noproxy '*' --silent --show-error --connect-timeout 10 --max-time 20 \
        --resolve "$host:443:$SSH_HOST" "$@"
}
probe --fail "https://$host/health" | jq -e '. == {"status":"ok","mode":"standby"}'
for name in task notify; do
    code=$(probe -X POST -o /dev/null -w '%{http_code}' "https://$host/webhook/$name")
    [[ "$code" == 404 ]]
done
echo "HTTPS passed, both public webhook routes absent"
