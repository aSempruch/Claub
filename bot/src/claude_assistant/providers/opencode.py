"""OpenCode (``opencode acp``): ``opencode/<provider>/<model>``, on machine topics only.

OpenCode runs whatever its machine's own config defines (``~/.config/opencode``): a private machine's points it at
a local model server, so its conversations never reach a cloud model. Its models are the machine's, not this
server's, so Claub lists none of its own: a machine names the ones its topics may pick (``claub.yaml``
``machines.<name>.models``).
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from . import ModelOption, Provider, ProviderUsage

if TYPE_CHECKING:
    from ..opencode_process import OpenCodeProcess

NAME = "opencode"
PREFIX = "opencode/"
USAGE_EVENT = "opencode_usage"
USAGE_LABEL = "OpenCode"


def _process_class() -> type[OpenCodeProcess]:
    from ..opencode_process import OpenCodeProcess  # noqa: PLC0415 (opencode_process imports this package)

    return OpenCodeProcess


def available() -> bool:
    """OpenCode runs on its machines, never on this server: there is nothing to install here."""
    return True


async def _no_models(timeout: float) -> list[ModelOption]:
    return []


def _no_usage(event: dict, now: float) -> ProviderUsage | None:
    return None


OPENCODE = Provider(
    name=NAME,
    cli="opencode",
    prefix=PREFIX,
    families=(),
    process_class=_process_class,
    available=available,
    list_models=_no_models,
    sign_in_file=None,
    credentials_message=("OpenCode rejected the machine's credentials for its model server "
                         "(the provider's key in its ~/.config/opencode). Fix them and retry."),
    # One-shots for a conversation on OpenCode run on the fallback provider's CLI (a private machine's make none).
    triage_model=None,
    triage_argv=None,
    usage_event=USAGE_EVENT,
    read_usage=_no_usage,
    usage_key=NAME,
    usage_label=USAGE_LABEL,
)
