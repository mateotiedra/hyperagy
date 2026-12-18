---
name: pin
description: Pin or unpin the current (or specified) conversation at the top of the resume list.
disable-model-invocation: true
---
<!-- hyperagy:cmd=pin -->
Toggle the pinned state of the current conversation (or the specified session ID) by running:
`python3 ~/.gemini/antigravity-cli/session_pins.py toggle "${1:-$ANTIGRAVITY_CONVERSATION_ID}"`
Then report whether the session was pinned or unpinned in one short sentence.
