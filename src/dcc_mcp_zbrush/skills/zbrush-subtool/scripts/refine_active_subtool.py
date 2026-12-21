"""Apply a bounded subdivision and deformation pass to the active subtool."""

from __future__ import annotations

import math

from dcc_mcp_core.skill import skill_entry

from dcc_mcp_zbrush._skill_host import subtool_name_from_path
from dcc_mcp_zbrush.api import with_zbrush, zb_success


def _refine(
    zbc,
    subdivision_levels: int,
    polish: float,
    inflate: float,
) -> dict:
    if (
        isinstance(subdivision_levels, bool)
        or not isinstance(subdivision_levels, int)
        or not 0 <= subdivision_levels <= 3
    ):
        raise ValueError("subdivision_levels must be between 0 and 3")
    if (
        not math.isfinite(float(polish))
        or not math.isfinite(float(inflate))
        or not -100 <= polish <= 100
        or not -100 <= inflate <= 100
    ):
        raise ValueError("polish and inflate must be between -100 and 100")
    before = _mesh_count(zbc)
    for _ in range(subdivision_levels):
        zbc.press("Tool:Geometry:Divide")
    if polish:
        zbc.set("Tool:Deformation:Polish", float(polish))
    if inflate:
        zbc.set("Tool:Deformation:Inflate", float(inflate))
    path = str(zbc.get_active_tool_path() or "")
    after, measurement_error = _mesh_count(zbc, with_diagnostic=True)
    result = {
        "active_tool_path": path,
        "subtool_name": subtool_name_from_path(path),
        "subdivision_levels": subdivision_levels,
        "polish": float(polish),
        "inflate": float(inflate),
        "face_count_before": before,
        "face_count_after": after,
    }
    if measurement_error:
        result["measurement_error"] = measurement_error
    return result


def _mesh_count(zbc, property_id: int = 1, with_diagnostic: bool = False):
    try:
        values = zbc.query_mesh3d(property_id)
        if not values:
            error = f"ZBrush returned no mesh count for property {property_id}"
        else:
            value = float(values[0])
            if not math.isfinite(value) or value < 0:
                error = f"ZBrush returned invalid mesh count for property {property_id}"
            else:
                return (int(value), None) if with_diagnostic else int(value)
    except (TypeError, ValueError, IndexError, OverflowError, RuntimeError) as exc:
        error = f"ZBrush mesh count query failed for property {property_id}: {exc}"
    return (None, error) if with_diagnostic else None


@skill_entry
@with_zbrush
def refine_active_subtool(
    subdivision_levels: int = 1,
    polish: float = 0,
    inflate: float = 0,
    **kwargs,
) -> dict:
    if (
        isinstance(subdivision_levels, bool)
        or not isinstance(subdivision_levels, int)
        or not 0 <= subdivision_levels <= 3
    ):
        raise ValueError("subdivision_levels must be an integer between 0 and 3")
    if (
        not math.isfinite(float(polish))
        or not math.isfinite(float(inflate))
        or not -100 <= polish <= 100
        or not -100 <= inflate <= 100
    ):
        raise ValueError("polish and inflate must be finite values between -100 and 100")
    from dcc_mcp_zbrush._skill_host import run_in_zbrush  # noqa: PLC0415

    payload = run_in_zbrush(
        lambda zbc: _refine(zbc, subdivision_levels, polish, inflate),
        "refine_active_subtool",
        subdivision_levels=subdivision_levels,
        polish=polish,
        inflate=inflate,
    )
    return zb_success(
        f"Refined active subtool with {subdivision_levels} subdivision level(s)",
        prompt="Export the active subtool or inspect it before further sculpting.",
        **payload,
    )


def main(**kwargs) -> dict:
    return refine_active_subtool(**kwargs)


if __name__ == "__main__":
    from dcc_mcp_core.skill import run_main

    run_main(main)
