#!/bin/bash
# enhance-loop.sh — Recursive code quality enhancement
# Reviews completed modules and files improvement issues for the dev-loop to pick up.
#
# Usage:
#   ./scripts/enhance-loop.sh                    # Review all modules
#   ./scripts/enhance-loop.sh canvas-sync        # Review specific module
#
# This creates a self-feeding cycle:
#   enhance-loop finds issues → dev-loop fixes them → enhance-loop reviews again

set -euo pipefail

REPO="travisedwarddayton-ui/pac-student-platform"
REPO_ROOT="$(git rev-parse --show-toplevel)"
TARGET_MODULE="${1:-all}"

log() {
  echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1"
}

review_module() {
  local module=$1
  local module_path="$REPO_ROOT/modules/$module"

  if [ ! -d "$module_path/src" ]; then
    log "Skipping $module — no src directory"
    return
  fi

  # Check if module has any code to review
  local file_count=$(find "$module_path/src" -type f -name "*.py" -o -name "*.ts" -o -name "*.tsx" | wc -l | tr -d ' ')
  if [ "$file_count" -eq 0 ]; then
    log "Skipping $module — no source files"
    return
  fi

  log "Reviewing module: $module ($file_count source files)"

  claude --print \
    "You are a code reviewer for the Dio platform.

Review the module at modules/$module/:
1. Read modules/$module/CLAUDE.md for module context
2. Read all source files in modules/$module/src/
3. Read all tests in modules/$module/tests/
4. Check the contract in contracts/ if relevant

For each issue found, output a JSON line:
{\"title\": \"...\", \"body\": \"...\", \"labels\": [\"module:$module\", \"ready\"], \"severity\": \"bug|improvement|performance\"}

Look for:
- Bugs or logic errors
- Missing edge cases
- Missing or weak tests
- Performance issues
- Security concerns
- Deviations from the module's CLAUDE.md spec
- Missing error handling at system boundaries

Do NOT flag:
- Style preferences or minor formatting
- Missing docstrings on obvious code
- Hypothetical future issues

Only output JSON lines. No other text." \
    --allowedTools "Read,Grep,Glob" 2>&1 | while IFS= read -r line; do

    # Try to parse each line as JSON and create an issue
    if echo "$line" | python3 -c "import json,sys; json.load(sys.stdin)" 2>/dev/null; then
      local title=$(echo "$line" | python3 -c "import json,sys; print(json.load(sys.stdin)['title'])")
      local body=$(echo "$line" | python3 -c "import json,sys; print(json.load(sys.stdin)['body'])")
      local labels=$(echo "$line" | python3 -c "import json,sys; print(','.join(json.load(sys.stdin)['labels']))")

      # Check for duplicate issues
      local existing=$(gh issue list --repo "$REPO" --search "$title" --state open --json number --limit 1 2>/dev/null || echo "[]")
      local existing_count=$(echo "$existing" | python3 -c "import json,sys; print(len(json.load(sys.stdin)))" 2>/dev/null || echo "0")

      if [ "$existing_count" -eq 0 ]; then
        gh issue create --repo "$REPO" --title "$title" --body "$body" --label "$labels" 2>/dev/null || true
        log "Created issue: $title"
      else
        log "Skipping duplicate: $title"
      fi
    fi
  done

  log "Finished reviewing $module"
}

# Main
log "Starting enhancement review..."

if [ "$TARGET_MODULE" = "all" ]; then
  for module_dir in "$REPO_ROOT"/modules/*/; do
    module=$(basename "$module_dir")
    review_module "$module"
  done
else
  review_module "$TARGET_MODULE"
fi

log "Enhancement review complete."
