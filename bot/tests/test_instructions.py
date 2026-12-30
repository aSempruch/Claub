import os
import pytest

from claude_assistant.instructions import ChainTopic, cap, load_instructions

BASE = 'Base instructions'
TOP = ChainTopic('Main', top_level=True)


def load(workspace, config=None, denied=(), chain=None, **kwargs):
    return load_instructions(workspace, chain or [TOP], config, list(denied), base_instructions=BASE, **kwargs)


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def test_global_instructions_skills_and_topic_files(tmp_path):
    workspace = tmp_path / 'workspace'
    config = tmp_path / 'config'
    write(config / 'CLAUDE.md', 'Global instructions')
    write(workspace / 'TOPIC.md', 'Topic instructions')
    skill = write(config / 'skills/folder-alias/SKILL.md', '---\nname: useful\ndescription: Does a thing\n---\nUse reference.md')
    write(skill.parent / 'reference.md', 'Reference contents')
    authored = write(workspace / 'skills/authored/SKILL.md', '# Authored skill')
    text, roots = load(workspace, config)
    for expected in ['Global instructions', 'Topic instructions',
                     f'- useful: Does a thing ({skill})', f'- authored: (no description) ({authored})']:
        assert expected in text
    # Skills are an index: their text is read on demand, not pasted in.
    assert 'Use reference.md' not in text and '# Authored skill' not in text
    assert text.startswith(BASE)
    assert text.index('Global instructions') < text.index('- useful') < text.index('Topic instructions')
    assert roots == [skill.parent]


def test_a_topic_folders_stray_instruction_files_are_named_and_not_loaded(tmp_path):
    workspace = tmp_path / 'workspace'
    write(workspace / 'CLAUDE.md', 'STRAY_CLAUDE')
    write(workspace / 'AGENTS.md', 'STRAY_AGENTS')
    text, _ = load(workspace)
    assert 'STRAY_CLAUDE' not in text and 'STRAY_AGENTS' not in text
    assert '[CLAUDE.md, AGENTS.md in this folder: not loaded' in text


def test_denied_skill_has_no_instructions_or_read_root(tmp_path):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    config = tmp_path / 'config'
    write(config / 'skills/alias/SKILL.md', '---\nname: denied\n---\nSECRET_SKILL')
    write(config / 'skills/allowed/SKILL.md', 'Allowed skill')
    text, roots = load(workspace, config, ['denied'])
    assert 'SECRET_SKILL' not in text
    assert roots == [config / 'skills/allowed']


@pytest.mark.parametrize('filename', ['TOPIC.md', 'memory/index.md', 'skills/a/SKILL.md', 'subagents/a.md'])
@pytest.mark.parametrize('link_kind', ['symlink', 'hardlink'])
def test_untrusted_instruction_links_cannot_read_external_files(tmp_path, filename, link_kind):
    workspace = tmp_path / 'workspace'
    target = workspace / filename
    target.parent.mkdir(parents=True)
    outside = write(tmp_path / 'secret.txt', 'EXTERNAL_SECRET_SENTINEL')
    if link_kind == 'symlink':
        target.symlink_to(outside)
    else:
        os.link(outside, target)
    with pytest.raises((ValueError, OSError)):
        load(workspace)


def test_an_index_over_its_cap_is_cut_with_a_marker(tmp_path):
    workspace = tmp_path / 'workspace'
    write(workspace / 'memory/index.md', ''.join(f'- note {i:04d}\n' for i in range(1000)))
    text, _ = load(workspace)
    assert '- note 0000' in text and '- note 0999' not in text
    assert 'notes index of Main is cut here' in text
    small = tmp_path / 'small'
    write(small / 'memory/index.md', '- one note')
    assert '- one note' in load(small)[0]


def test_keep_whole_lets_the_top_files_in_uncut_and_warns(tmp_path, caplog):
    import logging
    workspace = tmp_path / 'workspace'
    config = tmp_path / 'config'
    body = ''.join(f'line {i:06d} of the living config\n' for i in range(5000))
    assert len(body.encode()) > 150 * 1024
    write(workspace / 'TOPIC.md', body)
    write(config / 'CLAUDE.md', 'i' * 23_000)
    with caplog.at_level(logging.WARNING, logger='claude_assistant.instructions'):
        text, _ = load(workspace, config, keep_whole=True)
    assert body in text and 'i' * 23_000 in text and 'cut here' not in text
    assert 'it goes in whole (keep-whole)' in caplog.text and "INSTRUCTIONS.md is 22.5 KB" in caplog.text
    cut, _ = load(workspace, config)
    assert body not in cut and 'i' * 23_000 not in cut and 'cut here' in cut


def test_instruction_total_size_is_bounded(tmp_path, monkeypatch):
    import claude_assistant.instructions as module
    workspace = tmp_path / 'workspace'
    write(workspace / 'TOPIC.md', 'x' * 200)
    monkeypatch.setattr(module, 'MAX_INSTRUCTION_BYTES', len(BASE.encode()) + 150)
    with pytest.raises(ValueError, match='limit'):
        load(workspace)


def test_caps_by_kind(tmp_path):
    workspace = tmp_path / 'workspace'
    write(workspace / 'TOPIC.md', 'w\n' * 9_000)
    write(workspace / 'topics/trips-abc123/TOPIC.md', 'Trips\n' * 2_000)
    text, _ = load(workspace, chain=[TOP, ChainTopic('Trips', 'trips-abc123')], keep_whole=True)
    assert 'w\n' * 9_000 in text  # the top-level file goes in whole
    assert 'TOPIC.md of Trips is cut here' in text and '## Topic: Trips' in text
    assert cap('short', 10, 'x') == ('short', False)
    assert cap('ab\ncd\nef', 6, 'x')[0].startswith('ab\ncd\n\n[x is cut here')


def test_the_chain_reads_each_topic_from_the_top_down(tmp_path):
    workspace = tmp_path / 'workspace'
    write(workspace / 'TOPIC.md', 'TOP')
    write(workspace / 'memory/index.md', 'TOP_INDEX')
    write(workspace / 'topics/a-111111/TOPIC.md', 'CHILD')
    write(workspace / 'topics/a-111111/memory/index.md', 'CHILD_INDEX')
    write(workspace / 'topics/b-222222/TOPIC.md', 'GRANDCHILD')
    text, _ = load(workspace, chain=[TOP, ChainTopic('A', 'a-111111'), ChainTopic('B', 'b-222222')])
    order = ['TOP', 'TOP_INDEX', 'CHILD', 'CHILD_INDEX', 'GRANDCHILD']
    assert [text.index(x) for x in order] == sorted(text.index(x) for x in order)


def test_the_rest_of_the_chain_shares_one_cap(tmp_path):
    workspace = tmp_path / 'workspace'
    chain = [TOP]
    for i in range(6):
        write(workspace / f'topics/t{i}-00000{i}/TOPIC.md', f'T{i} ' + 'x' * 5000)
        chain.append(ChainTopic(f'T{i}', f't{i}-00000{i}'))
    text, _ = load(workspace, chain=chain)
    assert 'T3 ' in text and 'T4 ' not in text and 'over its 16 KB cap' in text


@pytest.mark.parametrize('frontmatter', [
    '---\n- unexpected-list\n---\nText',
    '---\nname: [unclosed\n---\nText',
    '---\nname: 7\ndescription: Numbered\n---\nText',
    '---\nname: "  "\n---\nText',
])
def test_malformed_skill_metadata_warns_and_falls_back_to_the_folder(tmp_path, caplog, frontmatter):
    """A broken SKILL.md never fails a process start: the skill is listed by its folder, with a warning naming
    the file (``discover_skills`` reads it the same way)."""
    workspace = tmp_path / 'workspace'
    write(workspace / 'skills/bad/SKILL.md', frontmatter)
    write(workspace / 'skills/good/SKILL.md', '---\nname: good\ndescription: Fine\n---\n')
    text, _ = load(workspace)
    assert '- bad:' in text and '- good: Fine' in text
    assert any('bad/SKILL.md' in r.getMessage() for r in caplog.records if r.levelname == 'WARNING')
    from claude_assistant.config import discover_skills
    assert discover_skills(workspace / 'skills') == ['bad', 'good']


def test_skill_count_is_bounded(tmp_path, monkeypatch):
    """Past the limit the index names how many more there are; the start never fails on it."""
    import claude_assistant.instructions as module
    workspace = tmp_path / 'workspace'
    write(workspace / 'skills/a/SKILL.md', 'One skill')
    write(workspace / 'skills/b/SKILL.md', 'Another skill')
    monkeypatch.setattr(module, 'MAX_SKILLS', 1)
    text, _ = load(workspace)
    assert '- a:' in text and '- b:' not in text and 'and 1 more' in text


def test_workspace_skill_directory_cannot_redirect_outside(tmp_path):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    external = tmp_path / 'outside'
    write(external / 'a/SKILL.md', 'EXTERNAL_SKILL')
    (workspace / 'skills').symlink_to(external, target_is_directory=True)
    with pytest.raises(ValueError, match='outside'):
        load(workspace)


def test_denied_workspace_skill_is_not_loaded(tmp_path):
    workspace = tmp_path / 'workspace'
    write(workspace / 'skills/nope/SKILL.md', 'DENIED_WORKSPACE_SKILL')
    text, roots = load(workspace, denied=['nope'])
    assert 'DENIED_WORKSPACE_SKILL' not in text
    assert roots == []


def test_a_machine_topics_files_load_from_its_folder_beside_the_workspace(tmp_path):
    # A machine's topic folders are machines/<name>/topics/<folder>, outside the workspace; reading them
    # confined to the workspace failed every start of such a topic ("outside the approved workspace").
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    play = ChainTopic('Playground', 'playground-abc123', top_level=True, machine='playground')
    child = ChainTopic('Claub', 'claub-def456', machine='playground')
    folder = tmp_path / 'machines/playground/topics/claub-def456'
    write(play.dir(workspace) / 'TOPIC.md', 'PLAYGROUND_TOPIC')
    write(folder / 'TOPIC.md', 'CLAUB_TOPIC')
    write(folder / 'memory/index.md', 'CLAUB_NOTES')
    write(folder / 'skills/dev/SKILL.md', '---\nname: dev\ndescription: DEV_SKILL\n---\n')
    write(folder / 'subagents/reviewer.md', '---\nname: reviewer\ndescription: DEV_SUBAGENT\n---\nReview carefully.')
    text, _ = load(workspace, chain=[play, child])
    for expected in ('PLAYGROUND_TOPIC', 'CLAUB_TOPIC', 'CLAUB_NOTES', 'DEV_SKILL', 'DEV_SUBAGENT'):
        assert expected in text


def test_saved_subagents_are_parsed_shadowed_and_omitted_for_subagents(tmp_path, caplog):
    import logging
    from claude_assistant.instructions import load_subagents

    workspace = tmp_path / 'workspace'
    top = ChainTopic('Research', 'research-000001', top_level=True)
    child = ChainTopic('Prep', 'prep-000002')
    write(top.dir(workspace) / 'subagents/scout.md',
          '---\nname: scout\ndescription: Top scout\nmodel: inherit\nallowed-tools:\n  - Read\n  - WebSearch\n---\nTOP PROMPT')
    write(child.dir(workspace) / 'subagents/scout.md',
          '---\nname: scout\ndescription: Near scout\nmodel: opus\neffort: high\ntools: Read, WebFetch\n---\nNEAR PROMPT')
    write(top.dir(workspace) / 'subagents/broken.md', 'no frontmatter at all')

    with caplog.at_level(logging.WARNING, logger='claude_assistant.instructions'):
        defs = load_subagents(workspace, [top, child])
    assert set(defs) == {'scout'}
    assert defs['scout'].description == 'Near scout'
    assert defs['scout'].model == 'opus'
    assert defs['scout'].effort == 'high'
    assert defs['scout'].tools == ('Read', 'WebFetch')
    assert defs['scout'].prompt == 'NEAR PROMPT'
    assert 'broken.md' in caplog.text

    top_only = load_subagents(workspace, [top])
    assert top_only['scout'].model is None  # model: inherit -> None
    assert top_only['scout'].tools == ('Read', 'WebSearch')

    parent_prompt, _ = load(workspace, chain=[top, child])
    assert '## Subagents' in parent_prompt and '- scout (model: opus): Near scout' in parent_prompt
    sub_prompt, _ = load(workspace, chain=[top, child], include_subagents=False)
    assert '## Subagents' not in sub_prompt


def test_a_machine_topic_cannot_read_through_a_link_out_of_its_machine(tmp_path):
    workspace = tmp_path / 'workspace'
    write(workspace / 'secret.md', 'WORKSPACE_SECRET')
    topic = ChainTopic('Claub', 'claub-def456', machine='playground')
    folder = topic.dir(workspace)
    folder.mkdir(parents=True)
    (folder / 'TOPIC.md').symlink_to(workspace / 'secret.md')
    with pytest.raises(ValueError):
        load(workspace, chain=[topic])
