"""Export the active ZBrush modeling state using dcc-mcp/model-state@1."""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional

from dcc_mcp_core.skill import skill_entry

from dcc_mcp_zbrush._skill_host import subtool_name_from_path
from dcc_mcp_zbrush.api import with_zbrush, zb_success

SCHEMA_NAME = "dcc-mcp/model-state"
SCHEMA_VERSION = 1
_UNAVAILABLE = ["materials", "non_manifold", "euler", "hierarchy"]


def _bounds(values: List[float]) -> Dict[str, List[float]]:
    if len(values) != 6 or not all(math.isfinite(value) for value in values):
        raise RuntimeError("ZBrush returned invalid mesh bounds")
    return {"min": values[:3], "max": values[3:]}


def _query_count(zbc: Any, property_id: int) -> int:
    values = zbc.query_mesh3d(property_id)
    if not values:
        return 0
    value = float(values[0])
    if not math.isfinite(value) or value < 0:
        raise RuntimeError(f"ZBrush returned invalid mesh count for property {property_id}")
    return int(value)


def _query_values(zbc: Any, property_id: int) -> List[float]:
    try:
        values = zbc.query_mesh3d(property_id)
        return [float(value) for value in values]
    except (TypeError, ValueError):
        return []


def _subdivision_level(zbc: Any) -> Optional[int]:
    control = "Tool:Geometry:SDiv"
    try:
        if not zbc.exists(control):
            return None
        value = float(zbc.get(control))
        if math.isfinite(value) and value >= 0:
            return int(value)
    except (AttributeError, TypeError, ValueError):
        pass
    return None


def _collect(zbc: Any) -> Dict[str, Any]:
    active_index = int(zbc.get_active_subtool_index())
    subtool_count = int(zbc.get_subtool_count())
    active_path = str(zbc.get_active_tool_path() or "")
    active_tool_filename = subtool_name_from_path(active_path)
    active_name = "unavailable:active-subtool-name"
    subtools = []
    for index in range(subtool_count):
        status = int(zbc.get_subtool_status(index))
        subtools.append(
            {
                "index": index,
                "visible": bool(status & 0x01),
                "raw_status": status,
                "folder_visible": bool(status & 0x02),
                "lock_state": "unavailable",
                "active": index == active_index,
            }
        )

    uv_bounds = _query_values(zbc, 3)
    mesh_bounds = _query_values(zbc, 2)
    if mesh_bounds and (len(mesh_bounds) != 6 or not all(math.isfinite(value) for value in mesh_bounds)):
        raise RuntimeError("ZBrush returned invalid mesh bounds")
    has_uvs = (
        len(uv_bounds) == 4
        and all(math.isfinite(value) for value in uv_bounds)
        and uv_bounds[2] > uv_bounds[0]
        and uv_bounds[3] > uv_bounds[1]
    )
    solid = bool(zbc.is_polymesh3d_solid())
    mesh: Dict[str, Any] = {
        "name": active_name,
        "uv_sets": 1 if has_uvs else 0,
        "material": None,
        "is_non_manifold": False,
        "vertex_count": _query_count(zbc, 0),
        "uv_bounds": uv_bounds,
        "face_count": _query_count(zbc, 1),
        "solid": solid,
    }
    if len(mesh_bounds) == 6 and all(math.isfinite(value) for value in mesh_bounds):
        mesh["bounds"] = _bounds(mesh_bounds)
    else:
        mesh["bounds_unavailable"] = True
    subdivision_level = _subdivision_level(zbc)
    return {
        "schema_name": SCHEMA_NAME,
        "schema_version": SCHEMA_VERSION,
        "partial": True,
        "unavailable": list(_UNAVAILABLE) + ([] if len(mesh_bounds) == 6 else ["parts"]),
        "parts": [active_name],
        "hierarchy": [],
        "meshes": [mesh],
        "objects": [
            {
                "name": active_name,
                "transform": {},
                "subtool_index": active_index,
                "subtools": subtools,
            }
        ],
        "active_subtool_index": active_index,
        "subtool_count": subtool_count,
        "active_subtool_name_unavailable": True,
        "active_tool_filename": active_tool_filename,
        "subtools": subtools,
        "subdivision_levels": subdivision_level,
        "subdivision_levels_unavailable": subdivision_level is None,
    }


@skill_entry
@with_zbrush
def export_model_state(**kwargs: Any) -> dict:
    from dcc_mcp_zbrush._skill_host import run_in_zbrush  # noqa: PLC0415

    payload = run_in_zbrush(_collect, "export_model_state")
    from dcc_mcp_core.verification import validate_state_export

    validate_state_export(payload, SCHEMA_NAME)
    return zb_success(
        "Exported partial ZBrush modeling state",
        prompt="Use the state for acceptance checks, then capture fixed-view evidence with zbrush-viewport.",
        **payload,
    )


def main(**kwargs: Any) -> dict:
    return export_model_state(**kwargs)


if __name__ == "__main__":
    from dcc_mcp_core.skill import run_main

    run_main(main)
