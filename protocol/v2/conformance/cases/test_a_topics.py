"""Group A: the topics tree (spec section 4 "Topic", section 7 "Topics"; shared design 10 and 10a)."""
import pytest

from client import PALETTE, Client, open_topic, top_level


@pytest.mark.needs("topics.read")
def test_get_topics_is_the_tree_and_get_topic_matches_it(client: Client) -> None:
    tree = client.get("/topics", expect=200)["topics"]
    assert sorted(t["id"] for t in tree) == sorted(t["id"] for t in client.sync()["topics"])
    for t in tree:
        assert client.get(f"/topics/{t['id']}", expect=200).body == t


@pytest.mark.needs("topics.read")
def test_an_unknown_topic_is_404(client: Client) -> None:
    r = client.get("/topics/t_nosuchtopic")
    assert r.status == 404 and r["error"] in ("unknown_topic", "not_found")


@pytest.mark.needs("topics.read")
def test_positions_are_dense_among_siblings(client: Client) -> None:
    """`position` orders siblings, 0-based and dense."""
    tree = client.get("/topics", expect=200)["topics"]
    by_parent: dict = {}
    for t in tree:
        by_parent.setdefault(t["parent_id"], []).append(t["position"])
    for positions in by_parent.values():
        assert sorted(positions) == list(range(len(positions)))


@pytest.mark.needs("topics.read")
def test_resolved_names_the_topic_each_value_comes_from(client: Client) -> None:
    """Every resolved setting says where it comes from: the topic itself, an ancestor, or null for the instance default."""
    tree = {t["id"]: t for t in client.get("/topics", expect=200)["topics"]}
    for t in tree.values():
        chain, x = set(), t
        while x is not None:
            chain.add(x["id"])
            x = tree.get(x["parent_id"]) if x["parent_id"] else None
        for key in ("ceiling", "notify", "color"):
            assert key in t["resolved"], f"{t['title']} lacks resolved {key}"
        for key, sourced in t["resolved"].items():
            assert sourced["from"] is None or sourced["from"] in chain, (t["title"], key)
            if sourced["from"] == t["id"]:
                assert t["settings"][key] == sourced["value"] or key in ("voice", "heartbeat")


@pytest.mark.needs("topics.read")
def test_every_topic_below_the_root_resolves_a_palette_colour(client: Client) -> None:
    """Every top-level topic has a colour of its own (the server assigns one), so every topic below the root resolves one."""
    sync = client.sync()
    for t in top_level(sync):
        assert t["settings"].get("color") in PALETTE
    for t in sync["topics"]:
        if t["parent_id"] is not None:
            assert t["resolved"]["color"]["value"] in PALETTE, t["title"]


@pytest.mark.needs("topics.read", "topics.create", "send")
def test_a_childs_colour_is_its_own_or_its_parents_and_paths_carry_each_colour(client: Client) -> None:
    """A child with its own colour resolves to it, a child without resolves to its parent's, and a
    conversation's topic path carries each segment's resolved colour."""
    parent = open_topic(client.sync())
    inherited = parent["resolved"]["color"]["value"]
    own = next(c for c in PALETTE if c != inherited)
    coloured = client.post("/topics", {"parent_id": parent["id"], "title": "Coloured", "settings": {"color": own}},
                           expect=201).body
    plain = client.post("/topics", {"parent_id": parent["id"], "title": "Plain"}, expect=201).body
    assert coloured["resolved"]["color"] == {"value": own, "from": coloured["id"]}
    assert plain["resolved"]["color"]["value"] == inherited
    assert plain["resolved"]["color"]["from"] == parent["resolved"]["color"]["from"]

    tree = {t["id"]: t for t in client.sync()["topics"]}
    for topic, colour in ((coloured, own), (plain, inherited)):
        conv = client.start("which colour?", topic["id"])["conversation"]
        path = conv["topic_path"]
        assert [s["id"] for s in path][-2:] == [parent["id"], topic["id"]]
        assert {k: path[-1][k] for k in ("id", "title", "color")} == {"id": topic["id"], "title": topic["title"], "color": colour}
        for seg in path:
            assert seg["color"] == tree[seg["id"]]["resolved"]["color"]["value"]
            assert seg["title"] == tree[seg["id"]]["title"]


@pytest.mark.needs("topics.read", "topics.create", "send")
def test_an_emoji_is_the_topics_own_and_paths_carry_it(client: Client) -> None:
    """`emoji` (2.14) is never inherited: a child without one resolves to null whatever its parent has, and a
    conversation's topic path carries each topic's own. A value that is not one emoji is refused."""
    parent = open_topic(client.sync())
    client.patch(f"/topics/{parent['id']}", {"settings": {"emoji": "🧪"}}, expect=200)
    child = client.post("/topics", {"parent_id": parent["id"], "title": "Plain"}, expect=201).body
    assert child["resolved"]["emoji"]["value"] is None
    marked = client.patch(f"/topics/{child['id']}", {"settings": {"emoji": "🐙"}}, expect=200).body
    assert marked["resolved"]["emoji"] == {"value": "🐙", "from": child["id"]}
    path = client.start("which emoji?", child["id"])["conversation"]["topic_path"]
    assert [s.get("emoji") for s in path][-2:] == ["🧪", "🐙"]
    for bad in ("x", "", " 🐙", "🐙 🐙", 7):
        r = client.patch(f"/topics/{child['id']}", {"settings": {"emoji": bad}})
        assert r.status == 400 and r["error"] == "bad_setting", bad
    cleared = client.patch(f"/topics/{child['id']}", {"settings": {"emoji": None}}, expect=200).body
    assert cleared["resolved"]["emoji"]["value"] is None and "emoji" not in cleared["settings"]


@pytest.mark.needs("topics.read", "topics.create", "send")
def test_an_icon_replaces_the_emoji_and_carries_its_path(client: Client) -> None:
    """`icon` (2.44) names a Material Design icon: the topic carries its SVG path as `icon_path`, a path segment
    likewise, and a child has none of its parent's. Setting an icon removes the emoji and the other way round; a name
    that is no icon is refused. `GET /icons?q=` finds it, the name itself first."""
    found = client.get("/icons?q=thermometer", expect=200).body["icons"]
    assert found[0]["name"] == "thermometer" and found[0]["path"].startswith("M")
    assert client.get("/icons", expect=None).status == 400
    parent = open_topic(client.sync())
    child = client.post("/topics", {"parent_id": parent["id"], "title": "Gauges"}, expect=201).body
    client.patch(f"/topics/{child['id']}", {"settings": {"emoji": "🐙"}}, expect=200)
    iconed = client.patch(f"/topics/{child['id']}", {"settings": {"icon": "thermometer"}}, expect=200).body
    assert iconed["settings"].get("icon") == "thermometer" and "emoji" not in iconed["settings"]
    assert iconed["icon_path"] == found[0]["path"]
    below = client.post("/topics", {"parent_id": child["id"], "title": "Plain"}, expect=201).body
    assert below["icon_path"] is None and below["resolved"]["icon"]["value"] is None
    path = client.start("which icon?", child["id"])["conversation"]["topic_path"]
    assert path[-1]["icon_path"] == found[0]["path"] and path[-1]["emoji"] is None
    r = client.patch(f"/topics/{child['id']}", {"settings": {"icon": "no-such-icon-at-all"}})
    assert r.status == 400 and r["error"] == "bad_setting"
    back = client.patch(f"/topics/{child['id']}", {"settings": {"emoji": "🐙"}}, expect=200).body
    assert back["settings"].get("emoji") == "🐙" and "icon" not in back["settings"] and back["icon_path"] is None
