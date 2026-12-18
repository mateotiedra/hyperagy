---
name: unpin
description: Unpin the current (or specified) conversation from the top of the resume list.
disable-model-invocation: true
---
<!-- hyperagy:cmd=unpin -->
Unpin the current conversation (or the specified session ID) by running:
`python3 ~/.gemini/antigravity-cli/session_pins.py unpin "${1:-$ANTIGRAVITY_CONVERSATION_ID}"`
Then report the result in one short sentence.
