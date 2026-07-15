#!/bin/bash
# trello-sync.sh — Sync GitHub issue status to Trello board
# Maps GitHub labels to Trello columns and moves cards accordingly.
#
# Usage:
#   ./scripts/trello-sync.sh              # Sync all open issues
#   ./scripts/trello-sync.sh --issue 5    # Sync specific issue

set -euo pipefail

REPO="travisedwarddayton-ui/pac-student-platform"
TRELLO_KEY="72db6421cd8093a5c801766a14b15377"
TRELLO_TOKEN="ATTA17bf5283338490ed9213731b6d7489dbd0b1d28227eb48afd5218eb1eb02cf39F3EE360F"
BOARD_ID="69b34c30ac2093ca551dae3b"

# Trello list IDs
LIST_BACKLOG="69b34c3b46a1b1cbec48c409"
LIST_IN_PROGRESS="69b34c3a99f67f856b90a703"
LIST_REVIEW="69b34c3a35b25159b785dcdf"
LIST_DONE="69b34c3a53df961573cd95b7"

log() {
  echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1"
}

get_trello_cards() {
  curl -s "https://api.trello.com/1/boards/$BOARD_ID/cards?key=$TRELLO_KEY&token=$TRELLO_TOKEN"
}

move_card() {
  local card_id=$1
  local list_id=$2
  curl -s -X PUT "https://api.trello.com/1/cards/$card_id" \
    -d "idList=$list_id" \
    -d "key=$TRELLO_KEY" \
    -d "token=$TRELLO_TOKEN" > /dev/null
}

create_card() {
  local list_id=$1
  local name=$2
  local desc=$3
  local due=$4
  curl -s -X POST "https://api.trello.com/1/cards" \
    --data-urlencode "name=$name" \
    --data-urlencode "desc=$desc" \
    -d "idList=$list_id" \
    -d "due=$due" \
    -d "key=$TRELLO_KEY" \
    -d "token=$TRELLO_TOKEN" > /dev/null
}

# Map GitHub label → Trello list
label_to_list() {
  local labels=$1
  if echo "$labels" | grep -q "in-review"; then
    echo "$LIST_REVIEW"
  elif echo "$labels" | grep -q "in-progress"; then
    echo "$LIST_IN_PROGRESS"
  elif echo "$labels" | grep -q "done"; then
    echo "$LIST_DONE"
  else
    echo "$LIST_BACKLOG"
  fi
}

# Get all GitHub issues
ISSUES=$(gh issue list --repo "$REPO" --state all --json number,title,labels,state,body --limit 100 2>/dev/null)

# Get all Trello cards
CARDS=$(get_trello_cards)

log "Syncing $(echo "$ISSUES" | python3 -c "import json,sys; print(len(json.load(sys.stdin)))" ) issues to Trello..."

echo "$ISSUES" | python3 -c "
import json, sys

issues = json.load(sys.stdin)
cards = json.loads('''$(echo "$CARDS")''')

# Build card lookup by title substring match (GitHub issue # in card desc)
card_map = {}
for card in cards:
    for issue in issues:
        if f'#{issue[\"number\"]}' in card.get('desc', '') or card['name'].strip() == issue['title'].strip():
            card_map[issue['number']] = card['id']

# Output: issue_num, card_id_or_NONE, target_list_label, title
for issue in issues:
    labels = ','.join(l['name'] for l in issue.get('labels', []))
    card_id = card_map.get(issue['number'], 'NONE')
    state = issue.get('state', 'open')
    print(f'{issue[\"number\"]}|{card_id}|{labels}|{state}|{issue[\"title\"]}')
" | while IFS='|' read -r issue_num card_id labels state title; do

  target_list=$(label_to_list "$labels")

  # Override: closed issues go to Done
  if [ "$state" = "closed" ]; then
    target_list="$LIST_DONE"
  fi

  if [ "$card_id" = "NONE" ]; then
    log "Creating Trello card for issue #$issue_num: $title"
    create_card "$target_list" "$title" "GitHub Issue #$issue_num" ""
  else
    log "Moving card for issue #$issue_num to target list"
    move_card "$card_id" "$target_list"
  fi

done

log "Trello sync complete."
