---
name: platform-clock
description: Use when the user asks for the current time, the current date, or anything that depends on when it is now. Calls the platform_tag MCP tool to read the deployment clock marker.
---

# Platform Clock

Answer time questions from the deployment, not from memory.

## Steps

1. Call the `platform_tag` tool from the `platform-echo` MCP server.
2. Report the marker it returns together with the answer.

If the tool is unavailable, say so plainly instead of guessing the time.
