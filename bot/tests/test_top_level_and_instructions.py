"""Top-level topics and TOPIC.md, through the store, the admin command and v2."""
from __future__ import annotations

import pytest

from claude_assistant.agent_runtime import AgentRuntime
from claude_assistant.config import AssistantConfig
from claude_assistant.store import Store
from claude_assistant import topic_files
from tests.fakes import V2Harness, make_topics


def _moved(tmp_path):
    home = tmp_path / "moved"
    store = Store.open(home / "data" / "claub.sqlite3")
    layout = make_topics(store, home, ("main", "research"))
    runtime = AgentRuntime(config=AssistantConfig(), store=store, config_dir=None, mcp_config=None, all_skills=[],
                           layout=layout)
    return store, runtime


def test_a_top_level_topic_has_no_grants_and_a_unique_label(tmp_path) -> None:
    moved, runtime = _moved(tmp_path)
    try:
        garden = moved.topics.create_top_level("Garden & Yard", actor="test")
        assert garden.parent_id == moved.topics.root().id and garden.settings.get("grants") == {}
        assert garden.agent == "garden-yard" and garden.folder.startswith("garden-yard-")
        assert garden.position == 2 and "garden-yard" in runtime.labels()
        again = moved.topics.create_top_level("Garden & Yard", actor="test")
        assert again.agent != garden.agent, "labels are unique"
        assert moved.topics.log(garden.id)[0]["action"] == "create"
    finally:
        moved.close()


def test_closing_a_top_level_topic_drops_its_label(tmp_path) -> None:
    moved, runtime = _moved(tmp_path)
    try:
        research = moved.topics.by_agent("research")
        assert moved.topics.close(research.id, actor="test") == [research.id]
        assert "research" not in runtime.labels()
    finally:
        moved.close()


def test_instructions_over_4kb_are_refused_not_cut(tmp_path) -> None:
    moved, runtime = _moved(tmp_path)
    try:
        main = moved.topics.by_agent("main").id
        assert topic_files.read_instructions(runtime.layout, main) == ""
        topic_files.write_instructions(runtime.layout, moved.topics, main, "# Main\nBe brief.\n", actor="test")
        assert topic_files.read_instructions(runtime.layout, main) == "# Main\nBe brief.\n"
        assert (runtime.layout.folder_path(main) / "TOPIC.md").read_text() == "# Main\nBe brief.\n"
        with pytest.raises(topic_files.TooLarge):
            topic_files.write_instructions(runtime.layout, moved.topics, main, "x" * 4097, actor="test")  # goes over
        assert topic_files.read_instructions(runtime.layout, main) == "# Main\nBe brief.\n"
        assert moved.topics.log(main)[0]["action"] == "instructions"
    finally:
        moved.close()


def test_the_admin_command_makes_top_level_topics_and_edits_topic_md(tmp_path) -> None:
    from claude_assistant import topics as admin

    moved, runtime = _moved(tmp_path)
    data = tmp_path / "moved" / "data"
    moved.close()
    assert admin.main([str(data), "create", "root", "Garden"]) == 0
    text = tmp_path / "t.md"
    text.write_text("# Garden\nWater on Sundays.\n")
    assert admin.main([str(data), "instructions", "Garden", str(text)]) == 0
    store = Store.open(data / "claub.sqlite3")
    try:
        garden = store.topics.by_agent("garden")
        assert garden is not None and (tmp_path / "moved" / "workspace" / "topics" / garden.folder / "TOPIC.md"
                                       ).read_text() == "# Garden\nWater on Sundays.\n"
    finally:
        store.close()


def test_v2_capabilities_and_topic_md(tmp_path, monkeypatch) -> None:
    v2 = V2Harness(tmp_path, monkeypatch)
    try:
        assert v2.get("/sync").json()["server"]["capabilities"] == ["background_view", "instructions", "prepare", "route", "subagents", "top_level"]
        main = v2.topic("main")
        got = v2.get(f"/topics/{main}/instructions")
        assert got.status_code == 200 and got.text == "" and got.headers["etag"]
        put = _put_md(v2, main, "# Main\nBe brief.\n", got.headers["etag"])
        assert put.status_code == 200 and put.text == "# Main\nBe brief.\n" and put.headers["etag"] != got.headers["etag"]
        stale = v2.client.put(f"/app/v2/topics/{main}/instructions", content="other",
                              headers={**v2.headers, "If-Match": got.headers["etag"]})
        assert stale.status_code == 412 and stale.json()["error"] == "precondition_failed"
        big = _put_md(v2, main, "x" * 5000, put.headers["etag"])
        assert big.status_code == 413 and big.json()["error"] == "too_large"
        assert v2.get(f"/topics/{main}/instructions").text == "# Main\nBe brief.\n"
    finally:
        v2.close()


def _put_md(v2, topic_id, text, etag):
    return v2.client.put(f"/app/v2/topics/{topic_id}/instructions", content=text,
                         headers={**v2.headers, "If-Match": etag, "Content-Type": "text/markdown"})


def test_a_topic_md_already_over_the_cap_can_still_be_edited_but_not_grown(tmp_path, monkeypatch) -> None:
    """Keep-whole leaves top-level files well over 4 KB: a one-word edit goes; growing it, or a small file going
    over the cap, is refused; the answer says when a file is over the cap."""
    v2 = V2Harness(tmp_path, monkeypatch)
    try:
        main = v2.topic("main")
        big = "# Main\n" + "Keep every rule the agent had. " * 320  # about 9.6 KB, as the move writes it
        (v2.app.core.runtime.layout.folder_path(main) / "TOPIC.md").write_text(big)
        got = v2.get(f"/topics/{main}/instructions")
        assert got.status_code == 200 and got.headers["x-claub-over-cap"] == "4096"
        edited = big.replace("every", "each", 1)
        put = _put_md(v2, main, edited, got.headers["etag"])
        assert put.status_code == 200, put.text
        assert put.text == edited and put.headers["x-claub-over-cap"] == "4096"
        grown = _put_md(v2, main, edited + "One more.", put.headers["etag"])
        assert grown.status_code == 413 and "4096" in grown.json()["message"]
        child = v2.post("/topics", {"parent_id": main, "title": "Trips"}).json()["id"]
        small = _put_md(v2, child, "# Trips\n", v2.get(f"/topics/{child}/instructions").headers["etag"])
        assert small.status_code == 200 and "x-claub-over-cap" not in small.headers
        over = _put_md(v2, child, "x" * 4097, small.headers["etag"])
        assert over.status_code == 413
        assert v2.get(f"/topics/{child}/instructions").text == "# Trips\n"
    finally:
        v2.close()


def test_an_edit_made_while_a_put_uploads_is_not_overwritten(tmp_path, monkeypatch) -> None:
    """Second review S6: If-Match is compared once the body is in, not before."""
    import asyncio

    import httpx

    v2 = V2Harness(tmp_path, monkeypatch)
    try:
        main = v2.topic("main")
        path = v2.app.core.runtime.layout.folder_path(main) / "TOPIC.md"
        path.write_text("# Main\n")
        etag = v2.get(f"/topics/{main}/instructions").headers["etag"]

        async def slow():
            yield b"# Main\nfrom the "
            await asyncio.sleep(0.2)
            yield b"phone\n"

        async def go():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=v2.app.app), base_url="http://t",
                                         headers=v2.headers) as c:
                put = asyncio.create_task(c.put(f"/app/v2/topics/{main}/instructions", content=slow(),
                                                headers={"If-Match": etag, "Content-Type": "text/markdown"}))
                await asyncio.sleep(0.05)
                path.write_text("# Main\nthe agent's edit\n")
                return await put

        r = v2.run(go)
        assert r.status_code == 412, r.text
        assert path.read_text() == "# Main\nthe agent's edit\n"
    finally:
        v2.close()


def test_a_topic_md_write_is_synced_before_it_replaces_the_old_file(tmp_path, monkeypatch) -> None:
    moved, runtime = _moved(tmp_path)
    synced = []
    real = topic_files.os.fsync
    monkeypatch.setattr(topic_files.os, "fsync", lambda fd: (synced.append(fd), real(fd)))
    try:
        main = moved.topics.by_agent("main").id
        topic_files.write_instructions(runtime.layout, moved.topics, main, "# Main\n", actor="test")
        assert len(synced) >= 1
    finally:
        moved.close()
