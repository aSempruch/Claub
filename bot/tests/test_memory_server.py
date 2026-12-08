from unittest.mock import MagicMock

import pytest

from claude_assistant.archive import ArchiveRegistry
from claude_assistant.memory_server import create_memory_server
from tests.fakes import Said, harness_auth, harness_request, make_topics


def _request(agent: str, conversation: str = "c_calling") -> MagicMock:
    return harness_request(agent, conversation)


@pytest.fixture
def layout(store, tmp_path):
    return make_topics(store, tmp_path, ("main", "journalist"), channels={"main": "1", "journalist": "2"})


@pytest.fixture
def registry(store, layout) -> ArchiveRegistry:
    return ArchiveRegistry(store)


@pytest.fixture
def said(store, registry) -> Said:
    return Said(store)


async def _call(server, name: str, agent: str = "main", calling: str = "c_calling", **args) -> str:
    tool = await server.get_tool(name)
    return await tool.fn(request=_request(agent, calling), **args)


@pytest.mark.asyncio
async def test_search_shows_the_best_match_in_context_and_marks_the_current_conversation(
    registry: ArchiveRegistry, said: Said, layout,
) -> None:
    said.record("555", "chat", "user", "where should we stay?", at=1000)
    said.record("555", "chat", "assistant", "Stay near Gion in Kyoto.", at=1001)
    said.record("555", "chat", "user", "booked it", at=1002)
    said.set_title("555", "Kyoto stay")
    server = create_memory_server(registry, layout, ["main"], auth=harness_auth())

    out = await _call(server, "search", query="gion", calling=said.ids["555"])

    assert '"Kyoto stay"' in out and "thread <#555>" in out and "this conversation" in out
    assert f"conversation {said.ids['555']}" in out  # core ids, shown to the agent
    assert "] assistant (message " in out
    assert "where should we stay?" in out and "booked it" in out  # the messages around it


@pytest.mark.asyncio
async def test_search_includes_notes_and_says_when_nothing_matches(
    registry: ArchiveRegistry, layout,
) -> None:
    memory = layout.agent_dir("main") / "memory"
    memory.mkdir(parents=True)
    (memory / "index.md").write_text("## Travel\nPrefers trains over flights.\n")
    server = create_memory_server(registry, layout, ["main"], auth=harness_auth())

    assert "memory/index.md › Travel" in await _call(server, "search", query="trains")
    assert "Nothing in your notes" in await _call(server, "search", query="submarine")


@pytest.mark.asyncio
async def test_search_from_one_topic_finds_anothers_conversation_ranked_below_its_own(
    registry: ArchiveRegistry, said: Said, store, layout,
) -> None:
    """Review focus 5 (replaces test_agents_only_see_their_own_past): every topic is searched, this one first."""
    said.record("555", "chat", "user", "kyoto kyoto kyoto plans", at=1000)  # main's: the better BM25 match
    journalist = Said(store, "journalist")
    journalist.record("777", "chat", "user", "an article about kyoto and its temples", at=2000)
    server = create_memory_server(registry, layout, ["main", "journalist"], auth=harness_auth())

    out = await _call(server, "search", agent="journalist", calling=journalist.ids["777"], query="kyoto")
    assert out.index(f"conversation {journalist.ids['777']}") < out.index(f"conversation {said.ids['555']}")
    assert "topic main" in out and "topic journalist" not in out
    read = await _call(server, "read", agent="journalist", calling=journalist.ids["777"], conversation="555")
    assert "kyoto kyoto kyoto plans" in read and "topic main" in read
    recent = await _call(server, "recent", agent="journalist", calling=journalist.ids["777"])
    assert recent.index("an article") < recent.index("kyoto kyoto")
    with pytest.raises(ValueError):
        await _call(server, "search", agent="stranger", query="kyoto")


@pytest.mark.asyncio
async def test_search_ranks_this_topic_then_its_ancestors_then_the_rest_open_before_closed(
    registry: ArchiveRegistry, store, layout,
) -> None:
    main, journalist = store.topics.id_of("main"), store.topics.id_of("journalist")
    child = store.topics.create_child(main, "Japan", actor="test")
    other_child = store.topics.create_child(journalist, "Old", actor="test")
    convs = {}
    for name, topic in (("child", child.id), ("main", main), ("journalist", journalist), ("closed", other_child.id)):
        convs[name] = store.conversations.create(topic, "chat").id
        store.messages.record(convs[name], "user", "chat", said=f"{name} talks about lanterns", at=1000)
    store.topics.close(other_child.id, actor="test")
    server = create_memory_server(registry, layout, ["main", "journalist"], auth=harness_auth())
    out = await _call(server, "search", agent="main", calling=convs["child"], query="lanterns", limit=10)
    order = [out.index(f"conversation {convs[n]}") for n in ("child", "main", "journalist", "closed")]
    assert order == sorted(order)


@pytest.mark.asyncio
async def test_notes_of_every_topic_are_searched_this_topics_first(
    registry: ArchiveRegistry, store, layout,
) -> None:
    child = store.topics.create_child(store.topics.id_of("main"), "Japan", actor="test")
    for folder, text in ((layout.agent_dir("main"), "## Trains\nShinkansen passes."),
                         (layout.folder_path(child.id), "## Trains\nJR pass for Japan."),
                         (layout.agent_dir("journalist"), "## Trains\nA story about trains.")):
        (folder / "memory").mkdir(parents=True)
        (folder / "memory" / "index.md").write_text(text)
    in_child = store.conversations.create(child.id, "chat").id
    server = create_memory_server(registry, layout, ["main", "journalist"], auth=harness_auth())
    out = await _call(server, "search", agent="main", calling=in_child, query="trains")
    assert out.index("JR pass") < out.index("Shinkansen") < out.index("A story")
    assert "(topic main;" in out and "(topic journalist;" in out


@pytest.mark.asyncio
async def test_read_pages_long_conversations(registry: ArchiveRegistry, said: Said, layout) -> None:
    archive = registry.get("main")
    for i in range(30):
        said.record("555", "chat", "user" if i % 2 == 0 else "assistant", f"line {i}", at=1000 + i)
    server = create_memory_server(registry, layout, ["main"], auth=harness_auth())

    whole = await _call(server, "read", conversation="<#555>", window=3)
    assert "line 0" in whole and "line 29" in whole and "line 15" not in whole
    assert "24 messages in between" in whole

    middle_id = archive.messages(said.ids["555"])[15].id
    around = await _call(server, "read", conversation=said.ids["555"], around=middle_id, window=2)
    assert "line 13" in around and "line 17" in around and "line 18" not in around


@pytest.mark.asyncio
async def test_recent_lists_newest_first_without_tidy_ups(registry: ArchiveRegistry, said: Said, layout) -> None:
    said.record("111", "chat", "user", "older", at=1000)
    said.record("222", "chat", "user", "newer", at=2000)
    said.record("t", "memory", "user", "tidy", at=3000)
    server = create_memory_server(registry, layout, ["main"], auth=harness_auth())

    out = await _call(server, "recent")
    assert out.index("newer") < out.index("older") and "tidy" not in out


@pytest.mark.asyncio
async def test_search_rejects_malformed_dates(registry: ArchiveRegistry, layout) -> None:
    server = create_memory_server(registry, layout, ["main"], auth=harness_auth())
    with pytest.raises(ValueError):
        await _call(server, "search", query="kyoto", after="last week")


@pytest.mark.asyncio
async def test_a_call_without_its_conversation_is_refused(registry: ArchiveRegistry, layout) -> None:
    server = create_memory_server(registry, layout, ["main"], auth=harness_auth())
    tool = await server.get_tool("recent")
    request = MagicMock()
    request.headers = {"x-agent-name": "main"}
    with pytest.raises(ValueError, match="X-Claub-Conversation"):
        await tool.fn(request=request)


@pytest.mark.asyncio
async def test_a_note_of_another_topic_is_shown_with_its_own_path_and_its_text(registry, store, layout) -> None:
    """Review S3: never a relative path that names the caller's own file of the same name."""
    for agent, text in (("main", "# Profile\nlikes tea"),
                        ("journalist", "# Profile\nzebra secret fact, " + "with a long tail of detail " * 20)):
        (layout.agent_dir(agent) / "memory").mkdir(parents=True)
        (layout.agent_dir(agent) / "memory" / "profile.md").write_text(text)
    server = create_memory_server(registry, layout, ["main", "journalist"], auth=harness_auth())
    out = await _call(server, "search", agent="main", query="zebra")
    beta = layout.agent_dir("journalist") / "memory" / "profile.md"
    assert f"- {beta} › Profile (topic journalist" in out
    assert "- memory/profile.md" not in out
    assert ("with a long tail of detail " * 20).strip() in out  # its text, so the file need not be opened
    mine = await _call(server, "search", agent="main", query="tea")
    assert "- memory/profile.md › Profile: likes «tea»" in mine


@pytest.mark.asyncio
async def test_search_syncs_the_notes_off_the_event_loop_and_still_finds_a_fresh_note(
    registry: ArchiveRegistry, store, layout, monkeypatch,
) -> None:
    import threading

    threads: list[int] = []
    sync = store.notes.sync

    def recording(topic_id, folder):
        threads.append(threading.get_ident())
        return sync(topic_id, folder)

    monkeypatch.setattr(store.notes, "sync", recording)
    memory = layout.agent_dir("main") / "memory"
    memory.mkdir(parents=True)
    (memory / "index.md").write_text("## Boats\nThe ferry leaves at nine.\n")
    server = create_memory_server(registry, layout, ["main"], auth=harness_auth())
    assert "Boats: The «ferry» leaves" in await _call(server, "search", query="ferry")
    assert threads and threading.get_ident() not in threads
