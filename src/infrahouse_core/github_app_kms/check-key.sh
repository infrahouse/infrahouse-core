#!/usr/bin/env bash
# Step 4 of "GitHub App key in KMS": check that the KMS key holds the App's key and signs as the App.
# https://infrahouse-core.readthedocs.io/en/latest/github_app_kms.html
# Set GITHUB_APP_ID to the App ID, KEY_ARN to the KMS key's ARN and PEM_FILE to the App's private key, then run
# this file with bash, or paste the commands below into bash: they run in a subshell, so they leave the shell as it
# was.
(
  set -euo pipefail
  umask 077
  region=$(printf '%s' "$KEY_ARN" | cut -d: -f4)
  work_dir=$(mktemp -d)
  trap 'rm -rf "$work_dir"' EXIT
  cd "$work_dir"
  b64url() { openssl enc -base64 -A | tr '+/' '-_' | tr -d '='; }

  # The KMS key's public key is the App key's.
  aws kms get-public-key --region "$region" --key-id "$KEY_ARN" --query PublicKey --output text \
    | openssl enc -d -base64 -A -out kms-public-key.der
  openssl pkey -in "$PEM_FILE" -pubout -outform DER -out app-public-key.der
  cmp kms-public-key.der app-public-key.der

  # GitHub accepts a JWT that KMS signed: GET /app returns the App.
  now=$(date +%s)
  header=$(printf '{"alg":"RS256","typ":"JWT"}' | b64url)
  payload=$(printf '{"iat":%d,"exp":%d,"iss":"%s"}' "$((now - 60))" "$((now + 540))" "$GITHUB_APP_ID" | b64url)
  printf '%s.%s' "$header" "$payload" > signing-input.txt
  signature=$(
    aws kms sign --region "$region" --key-id "$KEY_ARN" --message fileb://signing-input.txt \
      --message-type RAW --signing-algorithm RSASSA_PKCS1_V1_5_SHA_256 --query Signature --output text \
      | openssl enc -d -base64 -A | b64url
  )
  printf 'Authorization: Bearer %s.%s.%s\n' "$header" "$payload" "$signature" > headers.txt
  curl --fail --silent --show-error -H @headers.txt -H 'Accept: application/vnd.github+json' \
    https://api.github.com/app | grep -o '"slug": *"[^"]*"'
)
