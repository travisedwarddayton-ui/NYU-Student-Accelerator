"""Gateway: classify requests as simple (direct query) or reasoning (agent)."""

import re

# Simple patterns — can be answered with a single Neo4j query, no LLM needed
SIMPLE_PATTERNS = [
    (re.compile(r"^(how many|count)\s+(emails?|events?|contacts?)", re.I), "stats"),
    (re.compile(r"^(list|show|get)\s+(courses?|classes)", re.I), "courses"),
    (re.compile(r"^(what.?s|show)\s+(coming up|upcoming|next|due)", re.I), "upcoming"),
    (re.compile(r"^(sync|status)\b", re.I), "sync_status"),
]


def classify(message: str) -> dict:
    """Classify a chat message.

    Returns:
        {"type": "simple", "action": "stats"} or
        {"type": "agent", "action": None}
    """
    msg = message.strip()
    for pattern, action in SIMPLE_PATTERNS:
        if pattern.search(msg):
            return {"type": "simple", "action": action}
    return {"type": "agent", "action": None}
