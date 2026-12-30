#!/usr/bin/env bash
# Call the reçu API from the command line, as BeeSpace's server does: API key + HMAC-SHA256 signature.
# Needs bash, curl, openssl and base64 (Linux, macOS, Windows Git Bash).
#
#   export RECU_API=https://recu.munisys.example/beespace/v1      # given by Munisys IT
#   export RECU_API_KEY=bsk_...                                   # given by Munisys IT
#   export RECU_SIGNING_SECRET=bss_...                            # given by Munisys IT, never sent
#   export RECU_REVOKED_KEY=bsk_...                               # optional, a revoked key, for "revoked-key"
#   ./recu-call.sh <scenario> <receipt.jpg> [employee_ref]
#
# Scenarios:
#   valid          the normal call: the receipt is read, its BeeSpace line comes back       -> 200
#   csv            same, asking for the CSV alone (?format=csv)                             -> 200
#   no-key         without the X-API-Key header                                             -> 401
#   unknown-key    a well-formed key reçu never issued                                      -> 401
#   malformed-key  a value that isn't a reçu key                                            -> 401
#   revoked-key    a key Munisys has revoked (RECU_REVOKED_KEY)                             -> 401
#   wrong-secret   the real key, signed with another secret                                 -> 401
#   no-signature   without X-Timestamp / X-Signature                                        -> 401
#   tampered       signed, then the body changed (employee_ref) before sending              -> 401
#   expired        signed with a timestamp 10 minutes old                                   -> 401
#   replay         the same signed request sent twice                                       -> 200, then 401
set -euo pipefail

scenario=${1:-}; image=${2:-}; employee=${3:-EMP-042}
if [[ -z "$scenario" || -z "$image" ]]; then sed -n '2,25p' "$0" | sed 's/^# \{0,1\}//'; exit 1; fi
[[ -f "$image" ]] || { echo "No such file: $image" >&2; exit 1; }
: "${RECU_API:=http://127.0.0.1:4100/beespace/v1}"
: "${RECU_API_KEY:?set RECU_API_KEY}"; : "${RECU_SIGNING_SECRET:?set RECU_SIGNING_SECRET}"

work=$(mktemp -d); trap 'rm -rf "$work"' EXIT

# 1. the body, written ONCE to a file: these exact bytes are signed and sent
printf '{"employee_ref":"%s","images":[{"filename":"%s","content":"%s"}]}' \
  "$employee" "$(basename "$image")" "$(base64 < "$image" | tr -d '\n\r')" > "$work/body.json"

# 2. the timestamp: now, in Unix seconds (10 minutes ago for "expired")
ts=$(date +%s); [[ "$scenario" == expired ]] && ts=$((ts - 600))

# 3-5. the signature: hex( HMAC-SHA256( secret, timestamp + "." + body ) )
secret=$RECU_SIGNING_SECRET; [[ "$scenario" == wrong-secret ]] && secret="bss_this_is_not_beespace_secret_0000000000000"
sig=$( { printf '%s.' "$ts"; cat "$work/body.json"; } | openssl dgst -sha256 -hmac "$secret" | sed 's/^.*= //' )

# the key for this scenario
key=$RECU_API_KEY
case "$scenario" in
  unknown-key)   key="bsk_$(openssl rand -base64 32 | tr '+/' '-_' | tr -d '=\r\n')" ;;
  malformed-key) key="hello-i-am-beespace" ;;
  revoked-key)   key=${RECU_REVOKED_KEY:?set RECU_REVOKED_KEY to a revoked key} ;;
esac

# "tampered": the body is changed AFTER signing
[[ "$scenario" == tampered ]] && sed -i.bak "s/\"employee_ref\":\"$employee\"/\"employee_ref\":\"EMP-999\"/" "$work/body.json"

headers=(-H "Content-Type: application/json")
[[ "$scenario" != no-key ]] && headers+=(-H "X-API-Key: $key")
[[ "$scenario" != no-signature ]] && headers+=(-H "X-Timestamp: $ts" -H "X-Signature: v1=$sig")
url="$RECU_API/receipts"; [[ "$scenario" == csv ]] && url="$url?format=csv"

echo "POST $url"
echo "  X-API-Key:   $([[ "$scenario" == no-key ]] && echo '(not sent)' || echo "${key:0:12}…")"
echo "  X-Timestamp: $([[ "$scenario" == no-signature ]] && echo '(not sent)' || echo "$ts")"
echo "  X-Signature: $([[ "$scenario" == no-signature ]] && echo '(not sent)' || echo "v1=$sig")"
echo "  body:        $(wc -c < "$work/body.json" | tr -d ' ') bytes ($(basename "$image"), employee_ref $employee)"

send() { curl -sS -w '\nHTTP %{http_code}\n' "$url" "${headers[@]}" --data-binary "@$work/body.json"; }
echo; send
if [[ "$scenario" == replay ]]; then echo; echo "Same request again:"; send; fi
