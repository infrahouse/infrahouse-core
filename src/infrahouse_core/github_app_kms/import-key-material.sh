#!/usr/bin/env bash
# Step 3 of "GitHub App key in KMS": import a GitHub App's private key into a KMS key.
# https://infrahouse-core.readthedocs.io/en/stable/github_app_kms.html
# Set KEY_ARN to the KMS key's ARN and PEM_FILE to the App's private key, then run this file with bash,
# or paste the commands below into bash: they run in a subshell, so they leave the shell as it was.
(
  set -euo pipefail
  umask 077
  region=$(printf '%s' "$KEY_ARN" | cut -d: -f4)
  work_dir=$(mktemp -d)
  trap 'rm -rf "$work_dir"' EXIT
  cd "$work_dir"

  # The App's key in PKCS#8 DER, the format KMS imports.
  openssl pkcs8 -topk8 -nocrypt -inform PEM -outform DER -in "$PEM_FILE" -out key.der

  # A wrapping public key and an import token, valid for 24 hours. An RSA private key is too long to encrypt with
  # RSA alone, so KMS requires RSA_AES_KEY_WRAP_SHA_256 for it.
  parameters=$(
    aws kms get-parameters-for-import --region "$region" --key-id "$KEY_ARN" \
      --wrapping-algorithm RSA_AES_KEY_WRAP_SHA_256 --wrapping-key-spec RSA_4096 \
      --query '[ImportToken, PublicKey]' --output text
  )
  printf '%s' "$parameters" | cut -f1 | openssl enc -d -base64 -A -out import-token.bin
  printf '%s' "$parameters" | cut -f2 | openssl enc -d -base64 -A -out wrapping-key.der

  # Wrap the key with a one-time AES-256 key (AES key wrap with padding, RFC 5649), and encrypt the AES key with the
  # wrapping public key (RSA-OAEP with SHA-256). KMS takes the encrypted AES key followed by the wrapped key.
  openssl rand -out aes-key.bin 32
  openssl enc -id-aes256-wrap-pad -K "$(od -An -tx1 -v aes-key.bin | tr -d ' \n')" -iv A65959A6 \
    -in key.der -out key-wrapped.bin
  openssl pkeyutl -encrypt -pubin -keyform DER -inkey wrapping-key.der \
    -pkeyopt rsa_padding_mode:oaep -pkeyopt rsa_oaep_md:sha256 -pkeyopt rsa_mgf1_md:sha256 \
    -in aes-key.bin -out aes-key-encrypted.bin
  cat aes-key-encrypted.bin key-wrapped.bin > key-material.bin

  aws kms import-key-material --region "$region" --key-id "$KEY_ARN" \
    --encrypted-key-material fileb://key-material.bin --import-token fileb://import-token.bin \
    --expiration-model KEY_MATERIAL_DOES_NOT_EXPIRE
)
