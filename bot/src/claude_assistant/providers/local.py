"""The instance's own model server (``claub.yaml`` ``local_models``, ``local_llm``): ``local/<model>``.

What runs a local model depends on where the conversation is: an agent's topic (or a machine that is not private)
runs Claude Code against Claub's local model proxy (``LocalClaudeProcess``), whose Anthropic-compatible endpoint
the server offers; a private machine runs OpenCode on itself (``OpenCodeProcess``) against the same proxy, through
the machine's forwarded port. Either way every request passes ``local_llm.LocalModelProxy``, which holds the
server's key, wakes its computer and reports progress to the turn. The models are config, listed in the catalog by
``model_catalog.with_local_models``, not by a CLI.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from . import ModelOption, Provider, ProviderUsage

if TYPE_CHECKING:
    from ..local_process import LocalClaudeProcess

NAME = "local"
PREFIX = "local/"
USAGE_EVENT = "local_usage"
USAGE_LABEL = "Local"


def _process_class() -> type[LocalClaudeProcess]:
    from ..local_process import LocalClaudeProcess  # noqa: PLC0415 (local_process imports this package)

    return LocalClaudeProcess


def available() -> bool:
    """Its models are config; their server's availability shows in each turn (``local_llm``)."""
    return True


async def _no_models(timeout: float) -> list[ModelOption]:
    return []


def _no_usage(event: dict, now: float) -> ProviderUsage | None:
    return None


LOCAL = Provider(
    name=NAME,
    cli="claude",
    prefix=PREFIX,
    families=(),
    process_class=_process_class,
    available=available,
    list_models=_no_models,
    sign_in_file=None,
    credentials_message=("The local model server refused Claub's key (`local_models.key` in claub.yaml, from the "
                         "environment). Fix it and retry."),
    # One-shots for a conversation on a local model run on the fallback provider's CLI (a private machine's make none).
    triage_model=None,
    triage_argv=None,
    usage_event=USAGE_EVENT,
    read_usage=_no_usage,
    usage_key=NAME,
    usage_label=USAGE_LABEL,
)
