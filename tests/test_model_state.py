"""Tests for the normalized ZBrush modeling state export."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from tests.test_skills import _load_script


def test_export_model_state_maps_mesh_and_explicit_unknown_checks() -> None:
    mod = _load_script("zbrush-model-state", "export_model_state.py")
    zbc = MagicMock()
    zbc.get_active_subtool_index.return_value = 1
    zbc.get_subtool_count.return_value = 2
    zbc.get_subtool_status.side_effect = [1, 3]
    zbc.get_active_tool_path.return_value = "/ZBrush/hero.ZTL"
    zbc.query_mesh3d.side_effect = lambda prop: {
        0: [1234.0],
        1: [2468.0],
        2: [-1.0, -2.0, -3.0, 1.0, 2.0, 3.0],
        3: [0.0, 0.0, 1.0, 1.0],
    }[prop]
    zbc.is_polymesh3d_solid.return_value = True
    zbc.exists.return_value = True
    zbc.get.return_value = 4

    with patch(
        "dcc_mcp_zbrush._skill_host.run_in_zbrush",
        lambda embedded, *_args, **_kwargs: embedded(zbc),
    ):
        result = mod.export_model_state()

    state = result["context"]
    assert state["schema_name"] == "dcc-mcp/model-state"
    assert state["schema_version"] == 1
    assert state["partial"] is True
    assert state["unavailable"] == ["materials", "non_manifold", "euler", "hierarchy"]
    assert state["hierarchy"] == []
    assert state["active_subtool_name_unavailable"] is True
    assert state["active_tool_filename"] == "hero.ZTL"
    assert state["meshes"][0]["name"] == "unavailable:active-subtool-name"
    assert state["parts"] == ["unavailable:active-subtool-name"]
    assert state["objects"][0]["name"] == "unavailable:active-subtool-name"
    assert state["meshes"][0]["vertex_count"] == 1234
    assert state["meshes"][0]["bounds"]["max"] == [1.0, 2.0, 3.0]
    assert state["subtools"][1]["active"] is True
    assert state["subtools"][1]["raw_status"] == 3
    assert state["subtools"][1]["folder_visible"] is True
    assert state["subtools"][1]["lock_state"] == "unavailable"
    assert state["subdivision_levels"] == 4
    assert state["subdivision_levels_unavailable"] is False


def test_export_model_state_requires_six_bound_values() -> None:
    mod = _load_script("zbrush-model-state", "export_model_state.py")
    zbc = MagicMock()
    zbc.get_active_subtool_index.return_value = 0
    zbc.get_subtool_count.return_value = 1
    zbc.get_subtool_status.return_value = 1
    zbc.get_active_tool_path.return_value = "/ZBrush/hero.ZTL"
    zbc.query_mesh3d.side_effect = lambda prop: {0: [1.0], 1: [1.0], 2: [0.0, 0.0], 3: [0.0, 0.0, 1.0, 1.0]}[prop]
    with patch(
        "dcc_mcp_zbrush._skill_host.run_in_zbrush",
        lambda embedded, *_args, **_kwargs: embedded(zbc),
    ):
        result = mod.export_model_state()

    assert result["success"] is False
    assert result["error"] == "RuntimeError"
    assert "invalid mesh bounds" in result["message"]


def test_export_model_state_allows_missing_bounds_for_non_polymesh() -> None:
    mod = _load_script("zbrush-model-state", "export_model_state.py")
    zbc = MagicMock()
    zbc.get_active_subtool_index.return_value = 0
    zbc.get_subtool_count.return_value = 1
    zbc.get_subtool_status.return_value = 1
    zbc.get_active_tool_path.return_value = ""
    zbc.query_mesh3d.side_effect = lambda prop: {0: [], 1: [], 2: [], 3: []}[prop]
    zbc.is_polymesh3d_solid.return_value = False
    with patch(
        "dcc_mcp_zbrush._skill_host.run_in_zbrush",
        lambda embedded, *_args, **_kwargs: embedded(zbc),
    ):
        result = mod.export_model_state()

    assert result["success"] is True
    assert result["context"]["meshes"][0]["bounds_unavailable"] is True
