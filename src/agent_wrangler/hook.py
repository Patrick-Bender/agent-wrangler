"""Hook forwarder, run by the agent (e.g. a Claude Code hook) on each event.

Reads the event JSON on stdin and POSTs it to the Agent Wrangler server. It
uses only the standard library, never prints (Claude Code would add stdout
to the conversation for some events), and always exits 0 so it can't block
or break the agent.
"""

import os
import sys
import urllib.request


def main() -> None:
    try:
        url, agent_id = os.environ.get("AGENT_WRANGLER_URL"), os.environ.get("AGENT_WRANGLER_AGENT_ID")
        if not url or not agent_id:
            return
        req = urllib.request.Request(
            f"{url}/api/agents/{agent_id}/hook",
            data=sys.stdin.buffer.read(),
            headers={
                "Content-Type": "application/json",
                "X-Agent-Wrangler-Token": os.environ.get("AGENT_WRANGLER_TOKEN", ""),
            },
            method="POST",
        )
        urllib.request.urlopen(req, timeout=3).read()
    except Exception:  # noqa: BLE001 - never interfere with the agent
        pass


if __name__ == "__main__":
    main()
    sys.exit(0)
