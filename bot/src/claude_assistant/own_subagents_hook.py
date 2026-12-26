"""PreToolUse hook on ``SendMessage``: an agent messages only its own subagents.

The CLI's ``SendMessage`` also reaches the other Claude sessions on the machine, which in Claub's container
are the other agents. A subagent is addressed by the agent ID the ``Agent`` tool returned; every other
address (a name, a session, a socket) is refused. Run as a script by the settings ``ClaudeProcess`` writes
for generated config; exit code 2 blocks the call, and anything unexpected in the input does too.
"""
import json
import re
import sys

AGENT_ID = re.compile(r"a[0-9a-f]{16}")


def main() -> int:
    try:
        to = json.load(sys.stdin)["tool_input"]["to"]
        if isinstance(to, str) and AGENT_ID.fullmatch(to):
            return 0
    except (ValueError, KeyError, TypeError):
        pass
    print("SendMessage reaches only subagents you started yourself: set `to` to the agent ID the Agent tool "
          "returned, not a name.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
