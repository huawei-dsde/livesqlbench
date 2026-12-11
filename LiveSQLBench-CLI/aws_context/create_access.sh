#!/usr/bin/env bash
# Give each database's gateway an AWS key that can only read its Agent Context.
#
# Creates the IAM user livesqlbench-context-<db> with one access key, and writes
# data/aws_context/<db>/gateway.env (gitignored). Databases that already have the
# file are skipped.
#
# Usage:
#   aws_context/create_access.sh                          every graph built by setup.py
#   aws_context/create_access.sh <db> <agent-context-id>  one database
set -euo pipefail

region="${AWS_REGION:-us-east-1}"
cd "$(dirname "$0")/.."

create_key() {
  local db="$1" context="$2" user arn key id secret env_file
  user="livesqlbench-context-${db//_/-}"
  env_file="data/aws_context/$db/gateway.env"
  if [ -e "$env_file" ]; then echo "$db: already has a key"; return; fi

  arn="$(aws context get-agent-context --region "$region" --agent-context-id "$context" --query arn --output text)"
  aws iam get-user --user-name "$user" >/dev/null 2>&1 \
    || aws iam create-user --user-name "$user" >/dev/null
  aws iam put-user-policy --user-name "$user" --policy-name read-agent-context --policy-document "{
    \"Version\": \"2012-10-17\",
    \"Statement\": [{
      \"Effect\": \"Allow\",
      \"Action\": [\"context:SearchAgentContext\", \"context:TraverseAgentContext\"],
      \"Resource\": \"$arn\"
    }]
  }"
  key="$(aws iam create-access-key --user-name "$user" \
    --query 'AccessKey.[AccessKeyId,SecretAccessKey]' --output text)"
  read -r id secret <<<"$key"

  mkdir -p "$(dirname "$env_file")"
  (
    umask 077
    printf 'AGENT_CONTEXT_ID=%s\nAWS_REGION=%s\nAWS_ACCESS_KEY_ID=%s\nAWS_SECRET_ACCESS_KEY=%s\n' \
      "$context" "$region" "$id" "$secret" >"$env_file"
  )
  echo "$db: wrote $env_file for IAM user $user"
}

if [ $# -eq 2 ]; then
  create_key "$1" "$2"
elif [ $# -eq 0 ]; then
  for graph in data/aws_context/*/graph.json; do
    [ -e "$graph" ] || { echo "No graphs yet: run aws_context/setup.py first" >&2; exit 1; }
    db="$(basename "$(dirname "$graph")")"
    create_key "$db" "$(sed -n 's/.*"agentContextId": "\(.*\)".*/\1/p' "$graph")"
  done
else
  echo "Usage: create_access.sh [<db> <agent-context-id>]" >&2
  exit 1
fi
