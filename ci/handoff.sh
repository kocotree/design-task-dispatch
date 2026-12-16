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
bundle="$PART0$PART1$PART2$PART3$PART4$PART5"
approval=$CONFIRM
unset PART0 PART1 PART2 PART3 PART4 PART5 CONFIRM
echo "::add-mask::$SSH_HOST"
ssh-keyscan -T 15 -p "$SSH_PORT" "$SSH_HOST" > "$work/scan" 2>/dev/null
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
phase=${OPERATION#handoff: }
project=/opt/apps/design-dispatch
incoming=".handoff-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"
host=design-dispatch.kktree.cn
probe() {
    curl --noproxy '*' --silent --show-error --connect-timeout 8 --max-time 15 "$@"
}
case "$phase" in
    stage)
        test -n "$bundle"
        test -z "$approval"
        content=$bundle
        ;;
    activate)
        [[ "$approval" =~ ^[0-9a-f]{64}$ ]]
        test "$(printf '%s' "$bundle" | base64 -d | sha256sum | cut -d' ' -f1)" = "$approval"
        probe -f "https://$host/health" | jq -e '.mode=="handoff" and .status=="ok"' >/dev/null
        content=$approval
        ;;
    verify)
        [[ "$approval" =~ ^[0-9a-f]{64}$ ]]
        content=$approval
        ;;
    *) exit 2 ;;
esac
tar -cf - ci/activate.sh ci/transfer.py | remote "umask 077 && cd $project && test -s .env.platform && mkdir '$incoming' && tar -xf - -C '$incoming'"
printf '%s\n' "$content" | remote "cd $project && bash '$incoming/ci/activate.sh' '$incoming' '$phase'"
unset approval content bundle
if [[ "$phase" == stage ]]; then
    probe --resolve "$host:443:$SSH_HOST" -f "https://$host/health" | jq -e '.mode=="standby"' >/dev/null
    probe -f "https://$host/health" | jq -e '.status=="ok"' >/dev/null
    echo "Both HTTPS endpoints verified before promotion"
else
    probe --resolve "$host:443:$SSH_HOST" -f "https://$host/health" | jq -e '.=={"status":"ok"}' >/dev/null
    for name in task notify; do
        code=$(probe --resolve "$host:443:$SSH_HOST" -X POST -o /dev/null -w '%{http_code}' "https://$host/webhook/$name")
        [[ "$code" == 401 ]]
    done
    echo "Production HTTPS and both authentication checks passed"
    if [[ "$phase" == verify ]]; then
        probe -f "https://$host/health" -D "$work/headers" | jq -e '.=={"status":"ok"}' >/dev/null
        grep -iq '^x-dispatch-route: relay' "$work/headers"
        echo "The DNS endpoint is forwarding to the verified service"
    fi
fi
