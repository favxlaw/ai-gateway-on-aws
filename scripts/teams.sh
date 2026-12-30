#!/usr/bin/env bash
set -euo pipefail

: "${MK:?Export the LiteLLM master key as MK first}"
command -v jq >/dev/null || { echo "Install jq first." >&2; exit 1; }

post() {
  curl -fsS "http://127.0.0.1:4001$1" \
    -H "Authorization: Bearer $MK" \
    -H "Content-Type: application/json" \
    --data "$2"
}

create_team() {
  local team=$1 team_id key_request key

  # Bind the key to the returned ID, since team names need not be unique.
  team_id=$(post /team/new "$team" | jq -er '.team_id // empty')
  key_request=$(jq -cn --arg id "$team_id" --argjson team "$team" \
    '{team_id: $id, models: $team.models, max_budget: $team.max_budget}')
  key=$(post /key/generate "$key_request" | jq -er '.key // empty')

  # Save this key in a password manager before closing the terminal.
  printf '%s: %s\n' "$(jq -r '.team_alias' <<< "$team")" "$key"
}

create_team '{
  "team_alias": "research",
  "models": ["private", "default", "hard"],
  "max_budget": 1.00,
  "rpm_limit": 20
}'

create_team '{
  "team_alias": "batch",
  "models": ["private", "default"],
  "max_budget": 2.00
}'
