from claude_assistant.discord.router import Router
from claude_assistant.store import Store
from tests.fakes import make_topics


def _router(store: Store, tmp_path) -> Router:
    """Channels come from the topics' links."""
    make_topics(store, tmp_path, ("main", "journalist", "researcher"),
                channels={"main": "100", "journalist": "200", "researcher": "300"})
    return Router(store, {"main", "journalist", "researcher"})


def test_route_main_channel(store: Store, tmp_path) -> None:
    assert _router(store, tmp_path).route("100") == "main"


def test_route_agent_channel(store: Store, tmp_path) -> None:
    router = _router(store, tmp_path)
    assert router.route("200") == "journalist"
    assert router.route("300") == "researcher"


def test_route_unknown_channel(store: Store, tmp_path) -> None:
    assert _router(store, tmp_path).route("999") is None


def test_a_relinked_channel_routes_to_its_new_topic(store: Store, tmp_path) -> None:
    router = _router(store, tmp_path)
    store.topics.link(store.topics.id_of("main"), "discord", "101", actor="admin")
    assert router.route("100") is None and router.route("101") == "main"


def test_an_agent_no_longer_configured_is_not_routed(store: Store, tmp_path) -> None:
    router = _router(store, tmp_path)
    assert Router(store, {"main"}).route("200") is None and router.route("200") == "journalist"
