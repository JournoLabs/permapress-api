#!/usr/bin/env bash
# Fails when an env file leaves a required variable unset or empty. The list comes from the file's
# name: .django is checked against scripts/required-django-env, .postgres against
# scripts/required-postgres-env. A NAME? entry must be present but may be empty.
# Prints names only, never values.
#
#   scripts/check-required-env.sh .envs/.production/.django
set -euo pipefail

ENV_FILE="${1:?usage: check-required-env.sh <env file>}"
REQUIRED_LIST="$(dirname "$0")/required-$(basename "${ENV_FILE}" | sed 's/^\.//')-env"
if [[ ! -f "${REQUIRED_LIST}" ]]; then
  echo "No list of required variables for ${ENV_FILE} (expected ${REQUIRED_LIST})."
  exit 1
fi

missing=()
while IFS= read -r line || [[ -n "${line}" ]]; do
  name="${line%%#*}"
  name="${name//[[:space:]]/}"
  [[ -z "${name}" ]] && continue
  if [[ "${name}" == *\? ]]; then
    name="${name%\?}"
    value_pattern=""
  else
    # A value that is empty or only quotes counts as unset.
    value_pattern="[\"']?[^\"'[:space:]]"
  fi
  if ! grep -qE "^[[:space:]]*(export[[:space:]]+)?${name}[[:space:]]*=[[:space:]]*${value_pattern}" "${ENV_FILE}"; then
    missing+=("${name}")
  fi
done < "${REQUIRED_LIST}"

if (( ${#missing[@]} )); then
  echo "Missing from ${ENV_FILE} (see ${REQUIRED_LIST}):"
  printf '  %s\n' "${missing[@]}"
  exit 1
fi
echo "Required env present in ${ENV_FILE}."
