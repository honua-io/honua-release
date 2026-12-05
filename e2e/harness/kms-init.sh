#!/bin/sh
set -eu

# Give the Compose server stable resource identifiers. KMS generates the key material.
for key in 11111111-1111-4111-8111-111111111111 22222222-2222-4222-8222-222222222222; do
    if awslocal kms describe-key --key-id "$key" >/dev/null 2>&1; then
        continue
    fi
    awslocal kms create-key --tags "TagKey=_custom_id_,TagValue=$key" >/dev/null
done
