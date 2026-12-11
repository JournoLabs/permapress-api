#!/usr/bin/env bash
# PreToolUse guard (0187): agents never move main. main moves only when a person runs
# scripts/promote, so this refuses Bash commands that push to main, update its ref through the API,
# skip the pre-push hook, or run promote itself (`promote --check` only reads, so it's allowed).
# .githooks/pre-push is the guard that sees real refs; this one is a text match and errs towards
# refusing.
set -euo pipefail

cmd=$(jq -r '.tool_input.command // empty')
[ -z "$cmd" ] && exit 0

deny() {
  jq -n --arg r "$1" '{
    hookSpecificOutput: {
      hookEventName: "PreToolUse",
      permissionDecision: "deny",
      permissionDecisionReason: ("Blocked (0187): " + $r)
    }
  }'
  exit 0
}

# One shell segment per line, split on ; & | and newlines; quotes dropped.
while IFS= read -r seg; do
  seg=$(printf '%s' "$seg" | tr -d "\"'")

  if printf '%s' "$seg" | grep -qE '^[[:space:]]*(([A-Za-z_][A-Za-z0-9_]*=[^[:space:]]*|env|exec|bash|sh|zsh|bun|node)[[:space:]]+)*[^[:space:]]*scripts/promote([[:space:]]|$)' \
    && ! printf '%s' " $seg " | grep -qE '[[:space:]]--check[[:space:]]'; then
    deny "scripts/promote is run by a person; starting it is the production approval. Ask the user to run it, or run scripts/promote --check."
  fi

  if printf '%s' "$seg" | grep -qE '(^|[[:space:]/])gh[[:space:]].*git/refs/heads/main([[:space:]]|$)'; then
    deny "this updates main through the GitHub API. main moves only through scripts/promote."
  fi

  printf '%s' "$seg" | grep -qE '(^|[[:space:]/])git([[:space:]]+-[^[:space:]]+([[:space:]]+[^-[:space:]][^[:space:]]*)?)*[[:space:]]+push([[:space:]]|$)' || continue

  case " $seg " in
    *core.hooksPath*|*" --no-verify "*)
      deny "this push skips the pre-push hook that guards main." ;;
    *" --mirror "*|*" --all "*)
      deny "--all and --mirror can move main. Push the branch by name." ;;
  esac

  for word in $seg; do
    word=${word#+}
    case "$word" in
      main|refs/heads/main|*:main|*:refs/heads/main)
        deny "main moves only through scripts/promote, after production runs the commit. Push to staging or a feature branch." ;;
    esac
  done
done < <(printf '%s\n' "$cmd" | tr ';&|' '\n\n\n')

exit 0
