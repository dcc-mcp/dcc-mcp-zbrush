"""Export the active ZBrush modeling state using dcc-mcp/model-state@1."""

from __future__ import annotations

from typing import Any, Dict, List

from dcc_mcp_core.skill import skill_entry

from dcc_mcp_zbrush._skill_host import subtool_name_from_path
from dcc_mcp_zbrush.api import with_zbrush, zb_success

SCHEMA_NAME = "dcc-mcp/model-state"
SCHEMA_VERSION = 1
_UNAVAILABLE = ["materials", "non_manifold", "euler"]


def _bounds(values: List[float]) -> Dict[str, List[float]]:
    if len(values) != 6:
        raise RuntimeError("ZBrush returned invalid mesh bounds")
    return {"min": values[:3], "max": values[3:]}


def _collect(zbc: Any) -> Dict[str, Any]:
    active_index = int(zbc.get_active_subtool_index())
    subtool_count = int(zbc.get_subtool_count())
    active_path = str(zbc.get_active_tool_path() or "")
    active_name = subtool_name_from_path(active_path) or "active-subtool"
    subtools = []
    for index in range(subtool_count):
        status = int(zbc.get_subtool_status(index))
        subtools.append(
            {
                "index": index,
                "visible": bool(status & 0x01),
                "locked": bool(status & 0x02),
                "active": index == active_index,
            }
        )

    uv_bounds = [float(value) for value in zbc.query_mesh3d(3)]
    mesh_bounds = [float(value) for value in zbc.query_mesh3d(2)]
    has_uvs = len(uv_bounds) == 4 and uv_bounds[2] > uv_bounds[0] and uv_bounds[3] > uv_bounds[1]
    mesh: Dict[str, Any] = {
        "name": active_name,
        "uv_sets": 1 if has_uvs else 0,
        "material": None,
        "is_non_manifold": False,
        "vertex_count": int(zbc.query_mesh3d(0)[0]),
        "bounds": _bounds(mesh_bounds),
        "face_count": int(zbc.query_mesh3d(1)[0]),
        "uv_bounds": uv_bounds,
        "solid": bool(zbc.is_polymesh3d_solid()),
    }
    return {
        "schema_name": SCHEMA_NAME,
        "schema_version": SCHEMA_VERSION,
        "partial": True,
        "unavailable": list(_UNAVAILABLE),
        "parts": [active_name],
        "hierarchy": [f"subtool:{item['index']}" for item in subtools],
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
        "subtools": subtools,
        "subdivision_levels": None,
        "subdivision_levels_unavailable": True,
    }


@skill_entry
@with_zbrush
def export_model_state(**kwargs: Any) -> dict:
    from dcc_mcp_zbrush._skill_host import run_in_zbrush  # noqa: PLC0415

    payload = run_in_zbrush(_collect, "export_model_state")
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
