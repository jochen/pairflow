"""Tests for the mutating flow helpers (add/update/delete/wire/unwire)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from pairflow import flows


@pytest.fixture
def fw(tmp_path: Path) -> Path:
    data = [
        {"id": "tab1", "type": "tab", "label": "Main"},
        {"id": "inj",  "type": "inject",   "name": "Boot",    "z": "tab1",
         "x": 100, "y": 80, "wires": [["fn"]]},
        {"id": "fn",   "type": "function", "name": "Format",  "z": "tab1",
         "x": 250, "y": 80, "func": "return msg;", "wires": [["dbg"]]},
        {"id": "dbg",  "type": "debug",    "name": "out",     "z": "tab1",
         "x": 400, "y": 80, "wires": []},
        {"id": "lo",   "type": "link out", "z": "tab1", "links": ["li"], "wires": []},
        {"id": "li",   "type": "link in",  "z": "tab1", "links": ["lo"], "wires": []},
    ]
    p = tmp_path / "flows.json"
    p.write_text(json.dumps(data, indent=4))
    return p


# ---- add_node -------------------------------------------------------------- #


def test_add_node_basic(fw: Path):
    node = flows.add_node(fw, tab_id="tab1", node_type="debug", x=500, y=80)
    assert node["type"] == "debug"
    assert node["z"] == "tab1"
    assert node["x"] == 500 and node["y"] == 80
    assert len(node["id"]) == 16

    # Persisted to disk:
    assert flows.get_node(fw, node["id"]) is not None


def test_add_node_unknown_tab_rejected(fw: Path):
    with pytest.raises(ValueError, match="No tab with id"):
        flows.add_node(fw, tab_id="nope", node_type="debug")


def test_add_node_with_explicit_id_and_props(fw: Path):
    node = flows.add_node(
        fw,
        tab_id="tab1",
        node_type="mqtt out",
        node_id="my_mqtt_out",
        props={"topic": "test/topic", "qos": "1", "retain": False},
    )
    assert node["id"] == "my_mqtt_out"
    assert node["topic"] == "test/topic"


def test_add_node_rejects_duplicate_id(fw: Path):
    with pytest.raises(ValueError, match="already exists"):
        flows.add_node(fw, tab_id="tab1", node_type="debug", node_id="dbg")


def test_add_node_function_with_valid_code(fw: Path):
    if shutil.which("node") is None:
        pytest.skip("node binary not on PATH")
    node = flows.add_node(
        fw,
        tab_id="tab1",
        node_type="function",
        props={"name": "x", "func": "return msg;"},
    )
    assert node["func"] == "return msg;"


def test_add_node_function_with_invalid_code_rejected(fw: Path):
    if shutil.which("node") is None:
        pytest.skip("node binary not on PATH")
    with pytest.raises(ValueError, match="Invalid function body"):
        flows.add_node(
            fw,
            tab_id="tab1",
            node_type="function",
            props={"name": "x", "func": "if (true) {\nreturn"},
        )


# ---- update_node ----------------------------------------------------------- #


def test_update_node_basic(fw: Path):
    node = flows.update_node(fw, "dbg", {"name": "renamed", "active": False})
    assert node["name"] == "renamed"
    assert node["active"] is False
    assert flows.get_node(fw, "dbg")["name"] == "renamed"


def test_update_node_cannot_change_id_type_z(fw: Path):
    node = flows.update_node(
        fw, "dbg",
        {"id": "evil", "type": "evil", "z": "evil", "name": "renamed"},
    )
    assert node["id"] == "dbg"
    assert node["type"] == "debug"
    assert node["z"] == "tab1"
    assert node["name"] == "renamed"


def test_update_node_function_with_invalid_code(fw: Path):
    if shutil.which("node") is None:
        pytest.skip("node binary not on PATH")
    with pytest.raises(ValueError, match="Invalid function body"):
        flows.update_node(fw, "fn", {"func": "if (true) {\nbreak"})


def test_update_node_missing(fw: Path):
    with pytest.raises(KeyError):
        flows.update_node(fw, "nope", {"name": "x"})


def test_update_node_debug_active_returns_deploy_hint(fw: Path):
    """Patching active on a debug node surfaces the deploy-reminder hint."""
    result = flows.update_node(fw, "dbg", {"active": True})
    assert "hint" in result
    assert "nr_deploy" in result["hint"]


def test_update_node_debug_active_no_hint_when_active_not_in_patch(fw: Path):
    """Patching a debug node's name (not active) must not add the hint."""
    result = flows.update_node(fw, "dbg", {"name": "silent"})
    assert "hint" not in result


def test_update_node_non_debug_no_hint(fw: Path):
    """Patching active on a non-debug node must not add the hint."""
    result = flows.update_node(fw, "inj", {"active": True})
    assert "hint" not in result


def test_update_node_verbose_false_returns_summary_only(fw: Path):
    """verbose=False returns compact {ok, node_id, applied_keys} with no node body."""
    result = flows.update_node(fw, "dbg", {"name": "compact"}, verbose=False)
    assert result == {"ok": True, "node_id": "dbg", "applied_keys": ["name"]}


def test_update_node_verbose_true_default_unchanged(fw: Path):
    """Default (verbose=True) still returns the full post-patch node body."""
    result = flows.update_node(fw, "dbg", {"name": "verbose"})
    assert result["name"] == "verbose"
    assert result["type"] == "debug"
    assert result["id"] == "dbg"


# ---- delete_node ----------------------------------------------------------- #


def test_delete_node_removes_and_cleans_wires(fw: Path):
    result = flows.delete_node(fw, "fn")
    assert result["deleted"]["id"] == "fn"
    # The "inj" node's wires pointed to "fn"; that reference should be gone.
    inj = flows.get_node(fw, "inj")
    assert "fn" not in inj["wires"][0]
    # references_removed should count: inj -> fn (1)
    assert result["references_removed"] == 1


def test_delete_node_cleans_link_references(fw: Path):
    flows.delete_node(fw, "li")
    lo = flows.get_node(fw, "lo")
    assert "li" not in lo["links"]


def test_delete_node_missing(fw: Path):
    with pytest.raises(KeyError):
        flows.delete_node(fw, "nope")


def test_delete_node_missing_ok_returns_not_found(fw: Path):
    """missing_ok=True turns a stale-id call into a clean no-op."""
    result = flows.delete_node(fw, "definitely-not-there", missing_ok=True)
    assert result == {"deleted": None, "references_removed": 0, "found": False}


def test_delete_node_missing_ok_still_deletes_when_present(fw: Path):
    """missing_ok=True only changes the not-found path, not the success path."""
    result = flows.delete_node(fw, "fn", missing_ok=True)
    assert result["deleted"]["id"] == "fn"
    assert result["references_removed"] == 1
    assert "found" not in result  # success path unchanged


# ---- wire / unwire --------------------------------------------------------- #


def test_wire_adds_to_existing_port(fw: Path):
    # inj already wires to fn; add a wire to dbg too.
    result = flows.wire(fw, "inj", 0, "dbg")
    assert result["added"] is True
    inj = flows.get_node(fw, "inj")
    assert inj["wires"][0] == ["fn", "dbg"]


def test_wire_idempotent(fw: Path):
    flows.wire(fw, "inj", 0, "dbg")
    result = flows.wire(fw, "inj", 0, "dbg")
    assert result["added"] is False


def test_wire_creates_new_output_port(fw: Path):
    result = flows.wire(fw, "dbg", 2, "fn")
    assert result["added"] is True
    dbg = flows.get_node(fw, "dbg")
    # Output port 2 created, intermediate ports filled with empty lists.
    assert dbg["wires"] == [[], [], ["fn"]]


def test_wire_rejects_unknown_src(fw: Path):
    with pytest.raises(KeyError):
        flows.wire(fw, "nope", 0, "dbg")


def test_wire_rejects_unknown_dst(fw: Path):
    with pytest.raises(KeyError):
        flows.wire(fw, "inj", 0, "nope")


def test_unwire_removes(fw: Path):
    result = flows.unwire(fw, "inj", 0, "fn")
    assert result["removed"] is True
    inj = flows.get_node(fw, "inj")
    assert inj["wires"][0] == []


def test_unwire_noop_if_not_present(fw: Path):
    result = flows.unwire(fw, "inj", 0, "dbg")
    assert result["removed"] is False


def test_wire_returns_kind_for_wire_pair(fw: Path):
    result = flows.wire(fw, "inj", 0, "dbg")
    assert result["kind"] == "wire"


# ---- wire / unwire on link pairs ------------------------------------------ #


def test_wire_link_pair_fixes_asymmetric_to_symmetric(fw: Path):
    # Start from a clean asymmetric state: link-out knows about link-in,
    # link-in's .links is empty (the exact bug we hit on 2026-05-23).
    flows.update_node(fw, "lo", {"links": ["li"]})
    flows.update_node(fw, "li", {"links": []})

    result = flows.wire(fw, "lo", 0, "li")

    assert result == {"src": "lo", "dst": "li", "added": True, "kind": "link"}
    assert flows.get_node(fw, "lo")["links"] == ["li"]
    assert flows.get_node(fw, "li")["links"] == ["lo"]


def test_wire_link_pair_idempotent(fw: Path):
    # Fixture already has both sides linked.
    result = flows.wire(fw, "lo", 0, "li")
    assert result["added"] is False
    assert result["kind"] == "link"


def test_wire_link_pair_connects_fresh_pair(fw: Path):
    flows.add_node(fw, tab_id="tab1", node_type="link out", node_id="lo2")
    flows.add_node(fw, tab_id="tab1", node_type="link in",  node_id="li2")

    result = flows.wire(fw, "lo2", 0, "li2")

    assert result["added"] is True
    assert flows.get_node(fw, "lo2")["links"] == ["li2"]
    assert flows.get_node(fw, "li2")["links"] == ["lo2"]


def test_wire_link_pair_does_not_touch_wires_field(fw: Path):
    flows.wire(fw, "lo", 0, "li")
    # wires stays as the fixture set it (empty list); we did not accidentally
    # append to it.
    assert flows.get_node(fw, "lo")["wires"] == []
    assert flows.get_node(fw, "li")["wires"] == []


def test_wire_link_pair_src_port_is_ignored(fw: Path):
    flows.update_node(fw, "lo", {"links": []})
    flows.update_node(fw, "li", {"links": []})
    # Any port value should land on the same `.links` arrays — link nodes
    # don't have ports.
    flows.wire(fw, "lo", 7, "li")
    assert flows.get_node(fw, "lo")["links"] == ["li"]
    assert flows.get_node(fw, "li")["links"] == ["lo"]


def test_wire_link_out_to_non_link_in_rejected(fw: Path):
    with pytest.raises(ValueError, match="Link wiring requires"):
        flows.wire(fw, "lo", 0, "dbg")


def test_wire_non_link_out_to_link_in_rejected(fw: Path):
    with pytest.raises(ValueError, match="Link wiring requires"):
        flows.wire(fw, "inj", 0, "li")


def test_wire_link_in_as_source_rejected(fw: Path):
    # link-in as src is wrong direction.
    with pytest.raises(ValueError, match="Link wiring requires"):
        flows.wire(fw, "li", 0, "lo")


def test_unwire_link_pair_removes_from_both_sides(fw: Path):
    result = flows.unwire(fw, "lo", 0, "li")

    assert result == {"src": "lo", "dst": "li", "removed": True, "kind": "link"}
    assert flows.get_node(fw, "lo")["links"] == []
    assert flows.get_node(fw, "li")["links"] == []


def test_unwire_link_pair_noop_if_already_disconnected(fw: Path):
    flows.unwire(fw, "lo", 0, "li")
    result = flows.unwire(fw, "lo", 0, "li")
    assert result["removed"] is False
    assert result["kind"] == "link"


def test_unwire_link_pair_cleans_orphan_backref(fw: Path):
    # Half-broken state: link-out forgot about link-in, but link-in still
    # holds a stale backref. unwire should still tidy the surviving side.
    flows.update_node(fw, "lo", {"links": []})
    # li.links still contains "lo" from the fixture.
    result = flows.unwire(fw, "lo", 0, "li")
    assert result["removed"] is True
    assert flows.get_node(fw, "li")["links"] == []


def test_unwire_type_mismatch_rejected(fw: Path):
    with pytest.raises(ValueError, match="Link wiring requires"):
        flows.unwire(fw, "lo", 0, "dbg")


# ---- apply_ops (batch) ---------------------------------------------------- #


def _ids(fw: Path) -> dict:
    return {n["id"]: n for n in json.loads(fw.read_text())}


def test_apply_ops_refs_and_wiring(fw: Path):
    res = flows.apply_ops(fw, [
        {"op": "add", "ref": "f2", "tab_id": "tab1", "node_type": "function",
         "props": {"name": "map", "func": "return msg;"}},
        {"op": "add", "ref": "d2", "tab_id": "tab1", "node_type": "debug",
         "props": {"wires": []}},
        {"op": "wire", "src_id": "$f2", "dst_id": "$d2"},
        {"op": "wire", "src_id": "inj", "dst_id": "$f2"},
        {"op": "update", "node_id": "dbg", "patch": {"name": "renamed"}},
    ])
    assert res["applied"] == 5
    f2, d2 = res["refs"]["f2"], res["refs"]["d2"]
    nodes = _ids(fw)
    assert nodes[f2]["wires"] == [[d2]]
    assert nodes["inj"]["wires"] == [["fn", f2]]
    assert nodes["dbg"]["name"] == "renamed"


def test_apply_ops_ref_inside_props(fw: Path):
    res = flows.apply_ops(fw, [
        {"op": "add", "ref": "d", "tab_id": "tab1", "node_type": "debug"},
        {"op": "add", "tab_id": "tab1", "node_type": "change",
         "props": {"wires": [["$d"]]}, "node_id": "chg"},
    ])
    assert _ids(fw)["chg"]["wires"] == [[res["refs"]["d"]]]


def test_apply_ops_all_or_nothing(fw: Path):
    before = fw.read_text()
    with pytest.raises(ValueError, match=r"op #1 .*nothing was written"):
        flows.apply_ops(fw, [
            {"op": "add", "tab_id": "tab1", "node_type": "debug", "node_id": "new"},
            {"op": "wire", "src_id": "new", "dst_id": "does-not-exist"},
        ])
    assert fw.read_text() == before


@pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")
def test_apply_ops_validates_function(fw: Path):
    before = fw.read_text()
    with pytest.raises(ValueError, match="op #0"):
        flows.apply_ops(fw, [{"op": "update", "node_id": "fn", "patch": {"func": "return {"}}])
    assert fw.read_text() == before


def test_apply_ops_rejects_bad_ops(fw: Path):
    with pytest.raises(ValueError, match="unknown op"):
        flows.apply_ops(fw, [{"op": "explode"}])
    with pytest.raises(ValueError, match="missing"):
        flows.apply_ops(fw, [{"op": "wire", "src_id": "inj"}])
    with pytest.raises(ValueError, match="unknown"):
        flows.apply_ops(fw, [{"op": "delete", "node_id": "dbg", "bogus": 1}])
    with pytest.raises(ValueError, match="empty"):
        flows.apply_ops(fw, [])


def test_apply_ops_delete_and_unwire(fw: Path):
    res = flows.apply_ops(fw, [
        {"op": "unwire", "src_id": "inj", "dst_id": "fn"},
        {"op": "delete", "node_id": "dbg"},
        {"op": "unwire", "src_id": "lo", "dst_id": "li"},
    ])
    nodes = _ids(fw)
    assert "dbg" not in nodes
    assert nodes["inj"]["wires"] == [[]]
    assert nodes["fn"]["wires"] == [[]]
    assert nodes["lo"]["links"] == [] and nodes["li"]["links"] == []
    assert res["results"][1] == {"op": "delete", "deleted": "dbg", "references_removed": 1}
