"""The prompt and the file rules of a process: its topic chain's TOPIC.md, skills and subagents."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from claude_assistant.agent_runtime import AgentRuntime
from claude_assistant.claub_config import compile_config
from claude_assistant.config import discover_skills, load_config
from claude_assistant.layout import KEEP_WHOLE
from claude_assistant.store import Store
from tests.fakes import make_topics


def _w(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


@pytest.fixture
def moved(tmp_path):
    """An instance: top-level topics main and research, a child of research, the root."""
    def make(caps: str | None = None):
        home = tmp_path / "instance"
        source = home / "config"
        _w(source / "claub.yaml", yaml.safe_dump({
            "version": 1, "tools": {"delegation": True}, "files": {"deny": ["secrets/**"]}}))
        _w(source / "INSTRUCTIONS.md", "INSTANCE TEXT\n")
        _w(source / "skills" / "shared" / "SKILL.md", "---\nname: shared\ndescription: global\n---\n")
        compiled = tmp_path / "compiled"
        compile_config(source, compiled)
        store = Store.open(home / "data" / "claub.sqlite3")
        layout = make_topics(store, home, ("main", "research"), caps=caps)
        runtime = AgentRuntime(config=load_config(compiled / "agents.yaml"), store=store, config_dir=compiled,
                               mcp_config=compiled / "mcp.json", all_skills=discover_skills(compiled / "skills"),
                               layout=layout)
        runtime.builder.mcp_port = 9400
        topics = home / "workspace" / "topics"
        child = store.topics.create_child(store.topics.id_of("research"), "Prep", actor="test")
        return runtime, topics, child
    return make


def _prompt(runtime, agent, conv) -> tuple[str, list[str], dict]:
    process = runtime.builder.build_process(agent, conv)
    cmd = process._build_command(None)
    text = Path(cmd[cmd.index("--append-system-prompt-file") + 1]).read_text()
    agents = json.loads(Path(cmd[cmd.index("--agents") + 1]).read_text()) if "--agents" in cmd else {}
    settings = json.loads(cmd[cmd.index("--settings") + 1])
    process.discard_private_files()
    return text, settings["permissions"]["deny"], agents


def test_a_top_level_topic_reads_topic_md_cut_at_4kb_with_the_marker(moved):
    runtime, topics, _ = moved()
    _w(topics / "research-000001" / "TOPIC.md", "RESEARCH RULES\n" + "x" * 80 + "\n" * 1 + ("line\n" * 1200))
    conv = runtime.new_conversation("research", "chat")
    text, _, _ = _prompt(runtime, "research", conv)
    assert f"Your working directory is {topics.parent.resolve()}" in text and "TOPIC.md" in text
    assert "INSTANCE TEXT" in text
    section = text[text.index("## Topic: research"):]
    assert f"Folder: {(topics / 'research-000001').resolve()}" in section or f"Folder: {topics / 'research-000001'}" in section
    assert "RESEARCH RULES" in section and "is cut here" in section
    assert len(section.split("## Notes index")[0].encode()) < 4 * 1024 + 600


def test_keep_whole_leaves_a_top_level_topic_md_uncapped_and_children_capped(moved, caplog):
    runtime, topics, child = moved(KEEP_WHOLE)
    _w(topics / "research-000001" / "TOPIC.md", "RESEARCH RULES\n" + "line\n" * 4000)
    _w(topics / child.folder / "TOPIC.md", "PREP\n" + "p\n" * 4000)
    conv = runtime.new_conversation("research", "chat", topic_id=child.id)
    text, _, _ = _prompt(runtime, "research", conv)
    research = text[text.index("## Topic: research"):text.index("## Topic: Prep")]
    assert "is cut here" not in research and research.count("line\n") == 4000
    assert "is cut here" in text[text.index("## Topic: Prep"):]
    assert "goes in whole (keep-whole)" in caplog.text


def test_the_chain_shares_16kb_top_level_included(moved):
    runtime, topics, child = moved()
    grandchild = runtime.store.topics.create_child(child.id, "Deep", actor="test")
    for folder in ("research-000001", child.folder, grandchild.folder):
        _w(topics / folder / "TOPIC.md", "t\n" * 2000)
        _w(topics / folder / "memory" / "index.md", "i\n" * 2000)
    conv = runtime.new_conversation("research", "chat", topic_id=grandchild.id)
    text, _, _ = _prompt(runtime, "research", conv)
    chain = text[text.index("## Topic: research"):]
    assert len(chain.encode()) <= 16 * 1024 + 400
    assert "over its 16 KB cap" in chain


def test_skills_and_subagents_of_every_chain_topic_are_indexed_and_the_nearest_wins(moved):
    runtime, topics, child = moved()
    top, near = topics / "research-000001", topics / child.folder
    _w(top / "skills" / "resume" / "SKILL.md", "---\nname: resume\ndescription: TOP RESUME\n---\n")
    _w(top / "skills" / "both" / "SKILL.md", "---\nname: both\ndescription: TOP BOTH\n---\n")
    _w(near / "skills" / "both" / "SKILL.md", "---\nname: both\ndescription: NEAR BOTH\n---\n")
    _w(top / "subagents" / "scout.md", "---\nname: scout\ndescription: top scout\n---\nTOP SCOUT")
    _w(near / "subagents" / "scout.md", "---\nname: scout\ndescription: near scout\n---\nNEAR SCOUT")
    _w(near / "subagents" / "drill.md", "---\nname: drill\ndescription: drills\n---\nDRILL")
    runtime.store.topics.set_setting(runtime.store.topics.id_of("research"), "skills", ["shared"], actor="test")
    conv = runtime.new_conversation("research", "chat", topic_id=child.id)
    text, _, agents = _prompt(runtime, "research", conv)
    assert "TOP RESUME" in text and "NEAR BOTH" in text and "TOP BOTH" not in text
    assert "shared: global" in text
    assert agents == {}  # saved subagents go through Claub's start_subagent, not Claude's --agents
    assert "## Subagents" in text
    assert "- scout: near scout" in text and "top scout" not in text
    assert "- drill: drills" in text
    defs = runtime.builder.subagent_defs("research", conv)
    assert set(defs) == {"scout", "drill"} and defs["scout"].prompt == "NEAR SCOUT"


def test_a_sibling_topics_skills_are_not_indexed(moved):
    runtime, topics, _ = moved()
    _w(topics / "main-000000" / "skills" / "shopping" / "SKILL.md", "---\nname: shopping\n---\n")
    text, _, _ = _prompt(runtime, "research", runtime.new_conversation("research", "chat"))
    assert "shopping" not in text


def test_a_stray_claude_md_is_named_as_not_loaded(moved):
    runtime, topics, _ = moved()
    _w(topics / "research-000001" / "CLAUDE.md", "OLD RULES NOBODY LOADS")
    text, _, _ = _prompt(runtime, "research", runtime.new_conversation("research", "chat"))
    assert "CLAUDE.md in this folder: not loaded" in text and "OLD RULES" not in text


def test_files_deny_patterns_apply_inside_every_topic_folder(moved):
    runtime, topics, _ = moved()
    _, deny, _ = _prompt(runtime, "research", runtime.new_conversation("research", "chat"))
    ws = topics.parent.resolve().as_posix()
    assert f"Read(/{ws}/topics/*/secrets/**)" in deny and f"Write(/{ws}/topics/*/secrets/**)" in deny
    assert f"Write(/{ws}/**/.git/**)" in deny


def test_no_conversation_runs_in_the_root(moved):
    """The root is only the container: no label, no folder, no files in any prompt."""
    runtime, topics, _ = moved()
    assert not (topics / "root").exists()
    with pytest.raises(KeyError):
        runtime.new_conversation("inbox", "chat")
    assert "inbox" not in runtime.known

def test_review_8_keep_whole_guidance_never_asks_to_shrink_topic_md(moved):
    from claude_assistant.claude_process import base_instructions

    workspace = Path("/claub/workspace")
    split = base_instructions(workspace, workspace, tools=None)
    whole = base_instructions(workspace, workspace, tools=None, keep_whole=True)
    assert "Keep a TOPIC.md and a notes index each under 4 KB" in split
    assert "TOPIC.md" in whole and "under 4 KB" not in whole.split("notes index")[0]
    assert "kept whole" in whole and "do not shorten" in whole
    runtime, topics, _ = moved(KEEP_WHOLE)
    text, _, _ = _prompt(runtime, "research", runtime.new_conversation("research", "chat"))
    assert "Keep a TOPIC.md" not in text and "kept whole" in text


def test_a_voice_copys_prompt_ends_with_its_conversation_and_a_chat_process_has_none(moved):
    runtime, _, _ = moved()
    conv = runtime.new_conversation("main", "chat")
    runtime.store.messages.record(conv, "user", "chat", shown="Plan Rome", said="Plan Rome")
    process = runtime.builder.build_process("main", conv, voice=True)
    cmd = process._build_command(None)
    voice = Path(cmd[cmd.index("--append-system-prompt-file") + 1]).read_text()
    process.discard_private_files()
    chat, _, _ = _prompt(runtime, "main", conv)
    assert voice.startswith(chat.rstrip()) and voice.rstrip().endswith("User: Plan Rome")
    assert "This call's conversation" in voice and "This call's conversation" not in chat
