"""FastMCP server that lets an agent reach Alan on his phone: the ``reach`` MCP.

Served at ``/reach/mcp`` on the bot's local MCP port, and only on instances
with ``app: {enabled: true}``: a Discord-only instance has no phone to reach,
so its agents never see these tools. The agent and the calling
conversation come from the headers Claub writes into each process's harness
MCP config (``HarnessAuth.caller``), as for the memory server. The engine (steps, ceilings, escalation) is ``reach_engine``; this
module only turns tool calls into ``ReachEngine.reach_user`` and
``reminder_outcomes`` and their results into words for the agent.
"""
from __future__ import annotations

import json
from typing import TYPE_CHECKING

import fastmcp
from starlette.requests import Request

from claude_assistant.embedded_mcp import HarnessAuth
from claude_assistant.reach import Step

if TYPE_CHECKING:
    from claude_assistant.claub_core import ClaubCore

_STEP_NAMES = ", ".join(s.label for s in Step)

# Said when no connector is ready for outreach: the core posted the message in
# Discord as an ordinary message and stored nothing.
NOT_TRACKED = (
    "The app is not ready to reach the user (no phone is registered or push is not set up), so this went to "
    "Discord as an ordinary message instead. It is not tracked: it was shown once, "
    "will not climb, and list_reminders will not show it."
)


def _step(value: str | None, field: str) -> Step | None:
    if value is None:
        return None
    try:
        return Step.parse(value.strip())
    except (ValueError, AttributeError):
        raise ValueError(f"{field} must be one of {_STEP_NAMES}, got {value!r}") from None


def create_reach_server(core: ClaubCore, *, auth: HarnessAuth) -> fastmcp.FastMCP:
    """Serve ``reach_user`` and ``list_reminders`` for the agents of *core*'s config."""
    known = core.runtime.known
    mcp = fastmcp.FastMCP(name="reach")


    @mcp.tool()
    async def reach_user(
        message: str,
        step: str = "bubble",
        reminder: bool = False,
        top_step: str | None = None,
        request: Request = fastmcp.server.dependencies.CurrentRequest(),  # type: ignore[assignment]
    ) -> str:
        """Get the user's attention on their phone, at a loudness you choose.

        Use this to reach the user on your own initiative: a scheduled or
        heartbeat finding, a finished job, something they asked to be
        reminded of. When you are answering them in a conversation, just
        reply as usual; a reply arrives once as an ordinary notification and
        needs no tool. A reply while you still have a background task
        running or a continuation pending notifies nobody (it waits in the
        app, unread): use this only when the user needs to know before
        you are done. The message goes into this conversation when it is
        one in the app, and otherwise opens a new one there.

        Steps, quietest first (quiet < bubble < nag < call):
        - quiet: lands in the app's inbox; no buzz, nothing on screen. For
          FYIs, "done", finished research.
        - bubble: your face floats over whatever app they are in until they
          deal with it. Where reminders usually start.
        - nag: a lock-screen notification that buzzes and comes back until
          they act. For things that cannot wait long.
        - call: the phone rings like a real call, and answering puts them on
          a voice call with you. Only for what is truly urgent.

        A reminder or a message:
        - reminder=True asks the user to do something (take the bins out,
          leave for the airport). It stays open and climbs a step at a time,
          about an hour apart, until they tap Done, reply or skip it; a
          snooze hides it for a while, then it comes back at the same step.
          It climbs no higher than top_step (default nag).
        - reminder=False (the default) tells them something. It arrives once
          at the step and never climbs. Snoozing or swiping it away closes
          it; it does not come back.

        The user sets a ceiling for each agent, and quiet hours with a lower
        ceiling of their own. These cap every step: ask for more than you are
        allowed and it goes out at the cap, and a reminder climbs only as far
        as the cap allows (it resumes when quiet hours end). The result names
        the step it actually went out at. Pick the lowest step that will do;
        a nag or a call for something minor teaches the user to ignore you.

        In a scheduled or heartbeat turn, reply [NO_POST] after calling this,
        so the same news is not posted a second time.

        Args:
            message: What the user should see, written to them. For a
                reminder, say plainly what to do.
            step: quiet, bubble, nag or call (default bubble).
            reminder: True for something the user should do, which climbs
                until they act; False for a one-off message.
            top_step: The highest step a reminder may climb to (at least
                step). Defaults to nag for a reminder, and to step for a
                message.
        """
        agent, conversation = auth.caller(request, known)
        try:
            at = _step(step, "step")
            top = _step(top_step, "top_step")
            sent = await core.reach_engine.reach_user(
                agent, message, step=at, reminder=reminder, top_step=top, conversation=conversation,
            )
        except ValueError as exc:
            return f"Error: {exc}"
        if sent is None:
            return NOT_TRACKED
        kind = "reminder" if sent.reminder else "message"
        return f"Sent as {kind} {sent.id} at {sent.step.label}."

    @mcp.tool()
    async def list_reminders(
        days: int = 7,
        request: Request = fastmcp.server.dependencies.CurrentRequest(),  # type: ignore[assignment]
    ) -> str:
        """List what happened to the reminders and messages you sent with reach_user.

        Returns a JSON list, newest first: every one updated in the last
        *days*, plus every reminder still open however old. Each has its
        ``state`` (open, snoozed, done, skipped or replied), the ``step`` it
        is at, and its ``outcomes``: when it was delivered, seen, escalated,
        snoozed, declined, done, skipped, replied, ignored or unanswered, and
        at which step. Use it to see whether the user dealt with something
        before reminding them again, and to learn which steps they respond to.

        Args:
            days: How many days back to look (default 7).
        """
        agent, _ = auth.caller(request, known)
        return json.dumps(core.reach_engine.reminder_outcomes(agent, days=max(int(days), 1)))

    return mcp
