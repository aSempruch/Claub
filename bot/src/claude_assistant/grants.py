"""What a process may reach: its topic's granted connections, with their secrets, and nothing else.

A conversation's process gets only the MCP servers Claub defines that its
topic's grants name (``store.topics.resolve``), plus the harness servers,
which are never granted. On the user's own Claude config the user's own
servers load too (the CLI reports them at ``init``): those are allowed
unless the grants narrow them, which Claub enforces with denies. Each granted server's ``${VAR}`` references (in its command,
args, env, url and headers) are filled in here from the container's
environment and the process's identity, and the result goes into the
process's private 0600 MCP file: a secret reaches the server that needs it,
not the CLI's environment, which is an allowlist (``process_env``).
"""
from __future__ import annotations

import logging
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from claude_assistant import browser
from claude_assistant.embedded_mcp import HARNESS_SERVERS

log = logging.getLogger(__name__)

# Names a process's environment keeps from the container's, besides the
# identity variables Claub sets and ``runtime.pass_env``.
PASSED_ENV = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TERM", "TMPDIR", "TZ", "LANG", "LANGUAGE",
    "CLAUDE_CODE_OAUTH_TOKEN", "DISABLE_AUTOUPDATER", "MCP_TOOL_TIMEOUT",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "no_proxy", "all_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS",
})
PASSED_PREFIXES = ("LC_",)
# The process's identity, set by Claub for each process.
IDENTITY_ENV = ("CLAUB_AGENT_NAME", "CLAUB_CONVERSATION_ID", "CLAUB_TOPIC_ID", browser.PROFILE_ENV,
                # The topics layout only (``Layout.env``): the workspace, the topic's folder, its top-level topic's.
                "CLAUB_WORKSPACE", "CLAUB_TOPIC_DIR", "CLAUB_TOP_DIR")

_TOOL_NAME_UNSAFE = re.compile(r"[^A-Za-z0-9_-]")


def tool_server(name: str) -> str:
    """A server's name as its tool names carry it (``mcp__<this>__<tool>``): every character outside
    ``[A-Za-z0-9_-]`` becomes ``_``, so ``plugin:playwright:playwright`` is ``plugin_playwright_playwright``.
    Grants, denies, learnt tools and the app all use this form."""
    return _TOOL_NAME_UNSAFE.sub("_", name)


_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def process_env(environ: Mapping[str, str], pass_env: Iterable[str] = ()) -> dict[str, str]:
    """The part of *environ* a conversation's process may see: ``PASSED_ENV`` and *pass_env*, no secrets.

    With ``runtime.pass_env: ["*"]`` that is all of it: the processes
    get what a plain Claude Code run has (cloud provider, proxy, ``apiKeyHelper``).
    """
    extra = set(pass_env)
    if "*" in extra:
        return dict(environ)
    return {
        key: value for key, value in environ.items()
        if key in PASSED_ENV or key in extra or key.startswith(PASSED_PREFIXES)
    }


# Servers already warned about, with what was missing: once per server and bot start.
_warned: dict[str, set[str]] = {}


def forget_warnings() -> None:
    """Warn afresh (a new bot start; tests)."""
    _warned.clear()


def _missing(value: Any, environ: Mapping[str, str]) -> set[str]:
    if isinstance(value, str):
        return {m.group(1) for m in _REF.finditer(value) if m.group(1) not in environ and m.group(2) is None}
    if isinstance(value, list):
        return set().union(*(_missing(item, environ) for item in value)) if value else set()
    if isinstance(value, dict):
        return set().union(*(_missing(item, environ) for item in value.values())) if value else set()
    return set()


def fill_references(value: Any, environ: Mapping[str, str], where: str = "") -> Any:
    """*value* with every ``${VAR}`` / ``${VAR:-default}`` replaced from *environ* (missing: default, else empty).

    A missing variable without a default is warned about once per *where*
    (a server) for as long as the bot runs, not at every process start.
    """
    missing = _missing(value, environ)
    new = missing - _warned.get(where, set())
    if new:
        _warned.setdefault(where, set()).update(new)
        log.warning("%s: %s not set; left empty (said once until the bot restarts)",
                    where or "MCP server", ", ".join(f"${{{name}}}" for name in sorted(new)))
    return _fill(value, environ)


def _fill(value: Any, environ: Mapping[str, str]) -> Any:
    if isinstance(value, str):
        def replace(match: re.Match) -> str:
            name, default = match.group(1), match.group(2)
            if name in environ:
                return environ[name]
            return "" if default is None else default
        return _REF.sub(replace, value)
    if isinstance(value, list):
        return [_fill(item, environ) for item in value]
    if isinstance(value, dict):
        return {key: _fill(item, environ) for key, item in value.items()}
    return value


@dataclass(frozen=True)
class Granted:
    """A process's connections: the filled-in server entries, the servers it has whole (whose shared
    allow rules it keeps), and for the servers it has only some tools of, those tools' allows and the
    other tools' denies."""

    servers: dict[str, dict]
    allowed_servers: frozenset[str]
    allowed_tools: list[str]
    denied_tools: list[str]
    # The servers the grants narrow (some tools or none): their init lists only what is left, so they teach nothing.
    narrowed: frozenset[str] = frozenset()


def granted(
    definitions: Mapping[str, dict], grants: Mapping[str, list[str]] | None, environ: Mapping[str, str],
    identity: Mapping[str, str | None] | None = None, known: Mapping[str, list[str]] | None = None,
    reported: Iterable[str] = (),
) -> Granted:
    """The connections *grants* gives out of *definitions* (None: all of them, whole).

    A grant is the tools of a server the topic may use: ``["*"]`` all of
    them, all allowed (the instance's deny rules still apply); a list exactly those.
    For a listed server the shared allow rules are dropped, the listed tools
    allowed, and its other *known* tools (``Topics.known_tools``) denied,
    which takes them out of the model's context. A grant of a harness server
    only narrows its tools (the server itself is always there); a grant
    naming a server no config defines is skipped.
    Every stdio server's ``env`` gets the process's *identity* variables
    (``IDENTITY_ENV``) unless the entry sets that key itself, so a server
    never depends on the CLI passing its own environment on.

    A *reported* server (one of the user's own, ``Topics.reported``) is
    allowed by the user's own rules, so Claub adds no allow for it: not
    named or ``["*"]``, nothing; ``[]``, a deny of the whole server
    (``mcp__<server>``); some tools, denies of its other known tools. A
    server Claub defines granted ``[]`` is not there.
    """
    reported = set(reported) - set(definitions) - set(HARNESS_SERVERS)
    if grants is None:
        names, listed, narrowed_own = list(definitions), {}, {}
    else:
        names = [name for name in grants if name in definitions and grants[name]]
        listed = {name: tools for name, tools in grants.items()
                  if "*" not in tools and (name in names or name in HARNESS_SERVERS)}
        narrowed_own = {name: tools for name, tools in grants.items() if name in reported and "*" not in tools}
        for name in grants:
            if name not in definitions and name not in HARNESS_SERVERS and name not in reported:
                log.warning("Granted MCP server %r is not defined in claub.yaml; skipped", name)
    servers = {name: fill_references(definitions[name], environ, f"mcp_servers.{name}") for name in names}
    own = {key: value for key, value in (identity or {}).items() if key in IDENTITY_ENV and value}
    for server in servers.values():
        if server.get("type", "stdio") == "stdio" and own:
            server["env"] = {**own, **server.get("env", {})}
    whole = (frozenset(names) | frozenset(HARNESS_SERVERS)) - set(listed)
    # A server granted whole is usable whole: processes run without a prompt, so an unallowed tool is a refused one.
    allow = [f"mcp__{server}__*" for server in names if server not in listed]
    allow += [f"mcp__{server}__{tool}" for server, tools in listed.items() for tool in tools]
    narrowed = {**listed, **narrowed_own}
    deny = [f"mcp__{server}__{tool}" for server, tools in narrowed.items() if tools
            for tool in (known or {}).get(server, []) if tool not in tools]
    deny += [f"mcp__{server}" for server, tools in narrowed.items() if not tools]  # none of it: the whole server
    return Granted(servers=servers, allowed_servers=whole, allowed_tools=allow, denied_tools=deny,
                   narrowed=frozenset(narrowed))


def without_stdio(given: Granted, *, machine_servers: Mapping[str, dict]) -> tuple[Granted, list[str]]:
    """Remove stdio servers whose commands run on the bot's host from a remote process's grants.
    Returns what is left and the names left out."""
    skipped = sorted(name for name, server in given.servers.items()
                     if name not in machine_servers and server.get("type", "stdio") == "stdio")
    if not skipped:
        return given, []

    def ours(rule: str) -> bool:
        return rule.split("__")[1] not in skipped if rule.startswith("mcp__") else True

    return Granted(
        servers={name: server for name, server in given.servers.items() if name not in skipped},
        allowed_servers=given.allowed_servers - set(skipped),
        allowed_tools=[rule for rule in given.allowed_tools if ours(rule)],
        denied_tools=[rule for rule in given.denied_tools if ours(rule)],
        narrowed=given.narrowed - set(skipped),
    ), skipped


def reference_env(identity: Mapping[str, str | None], environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment ``${VAR}`` references are filled from: the container's plus the process's identity."""
    env = dict(os.environ if environ is None else environ)
    env.update({key: value for key, value in identity.items() if value})
    return env
