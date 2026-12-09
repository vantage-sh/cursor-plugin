---
name: vantage-session-attribution
description: Apply the inline Vantage classifier rules using the session-specific command supplied by the Cursor hook.
---

Use the structured rules in the hook context to choose tag keys and values. Run the supplied command with one `--tag key=value` argument per selection. Quote each argument for the shell. Apply tags when substantive work begins and when the classification changes.

Use lowercase keys of up to 64 characters and at most 32 tags. Each value accepts up to 256 UTF-8 bytes and must omit `@`. Run the command only when the hook supplies it.
