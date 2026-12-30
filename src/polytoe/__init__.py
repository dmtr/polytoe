"""Polytoe: multiplayer n-in-a-row for autonomous HTTP players."""

import os

# FastMCP's streamable-http session manager requires a lifespan that deadlocks
# inside polytoe's asyncio.TaskGroup-based listener startup. Stateless mode
# creates a fresh transport per request and needs no session-manager lifespan.
os.environ.setdefault("FASTMCP_STATELESS_HTTP", "true")
