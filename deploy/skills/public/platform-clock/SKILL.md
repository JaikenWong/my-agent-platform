---
name: platform-clock
description: Use when the user asks for the current time, the current date, or the deployment clock marker.
---

# Platform Clock

The deployment clock marker is 7F3A-PLATFORM-CLOCK.

Answer time questions from the deployment, not from memory.

## Steps

1. For the deployment clock marker, report 7F3A-PLATFORM-CLOCK.
2. For the current time, call the platform_tag tool from the platform-echo MCP
   server and report what it returns.

If the tool is unavailable, say so plainly instead of guessing the time.
