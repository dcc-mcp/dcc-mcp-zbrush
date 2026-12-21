"""ZBrush socket bridge plugin for sidecar MCP mode.

Copy this file into ZStartup/ZPlugs64 or expose it via ZBRUSH_PLUGIN_PATH.
It listens on TCP port 9876 (override with DCC_MCP_ZBRUSH_SOCKET_PORT) and
executes JSON-RPC requests against ``zbrush.commands``.

Registers a top-level DCC Buddy palette with Copy Instance ID, Server Info, and
About DCC Buddy actions through the official ZBrush Python SDK.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import math
import ntpath
import os
import queue
import socket
import sys
import threading
import time
import traceback
import uuid
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterator, Optional

_ZBRUSH_REQUEST_LOCK = threading.Lock()
_CLIENT_READ_SECONDS = 1.0
_UI_POLL_SECONDS = 0.02
_REQUEST_TIMEOUT_SECONDS = 600.0
_REQUEST_QUEUE: "queue.Queue[Dict[str, Any]]" = queue.Queue()
_BRIDGE_THREAD: Optional[threading.Thread] = None
_REQUEST_STATE_LOCK = threading.Lock()
_ACTIVE_REQUEST: Optional[Dict[str, Any]] = None
_PUMP_TIMER_ID = 0
_PUMP_TIMER_CALLBACK: Any = None
_BRIDGE_INSTANCE_ID = str(uuid.uuid4())


def _mark(message: str) -> None:
    """Append optional startup diagnostics without depending on host logging."""
    log_path = os.environ.get("DCC_MCP_ZBRUSH_BRIDGE_LOG", "").strip()
    if not log_path:
        return
    with open(log_path, "a", encoding="utf-8") as stream:
        stream.write(message + "\n")


def _capture_bootstrap_error(stage: str, error: BaseException) -> None:
    """Persist a bounded JSONL startup error for ``dcc-mcp-zbrush verify``."""
    configured = os.environ.get("DCC_MCP_ZBRUSH_BOOTSTRAP_ERRORS", "").strip()
    default_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = configured or os.path.join(default_root, ".dcc-mcp", "bootstrap-errors.jsonl")
    payload = {
        "timestamp": time.time(),
        "stage": stage,
        "reason": str(error),
        "exception_type": type(error).__name__,
    }
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, "a", encoding="utf-8") as stream:
            stream.write(json.dumps(payload, sort_keys=True) + "\n")
    except BaseException:
        # Startup error reporting must not hide the original bootstrap failure.
        pass


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, str(default)).strip()
    try:
        return int(raw)
    except ValueError:
        return default


def _handle_request(payload: Dict[str, Any]) -> Dict[str, Any]:
    method = payload.get("method")
    params = payload.get("params") or {}
    req_id = payload.get("id", 0)

    if method == "ping":
        with _REQUEST_STATE_LOCK:
            active = _ACTIVE_REQUEST
            active_method = active["payload"].get("method") if active else None
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"ok": True, "busy": active is not None, "active_method": active_method},
        }

    with _ZBRUSH_REQUEST_LOCK:
        return _handle_zbrush_request(method, params, req_id)


def _handle_zbrush_request(method: Any, params: Dict[str, Any], req_id: Any) -> Dict[str, Any]:
    try:
        if method == "get_session_info":
            result = _get_session_info()
        elif method == "get_scene_info":
            result = _get_scene_info()
        elif method == "list_subtools":
            result = _list_subtools()
        elif method == "execute_python":
            result = _execute_python(params.get("code", ""), params.get("context") or {})
        elif method == "select_subtool":
            result = _select_subtool(int(params.get("index", -1)))
        elif method == "get_subtool_status":
            index = params.get("index")
            result = _get_subtool_status(None if index is None else int(index))
        elif method == "refine_active_subtool":
            result = _refine_active_subtool(
                params.get("subdivision_levels", 1),
                params.get("polish", 0),
                params.get("inflate", 0),
            )
        elif method == "remesh_active_subtool":
            result = _remesh_active_subtool(
                int(params.get("target_face_count", 100_000)),
                bool(params.get("duplicate", True)),
            )
        elif method == "inspect_active_mesh":
            result = _inspect_active_mesh()
        elif method == "export_model_state":
            result = _export_model_state()
        elif method == "bake_active_subtool_map":
            result = _bake_active_subtool_map(
                str(params.get("map_type", "")),
                str(params.get("output_path", "")),
                int(params.get("width", 2048)),
                int(params.get("height", 2048)),
                bool(params.get("smooth", True)),
                int(params.get("border", 8)),
            )
        elif method == "create_wrinkle_brush":
            result = _create_wrinkle_brush(str(params.get("output_path", "")))
        elif method == "load_wrinkle_brush":
            result = _load_wrinkle_brush(str(params.get("brush_path", "")))
        elif method == "export_active_subtool_obj":
            result = _export_active_subtool_obj(str(params.get("output_path", "")))
        elif method == "capture_turntable":
            result = _capture_turntable(
                str(params.get("output_dir", "")),
                params.get("angles"),
                str(params.get("prefix", "zbrush-turntable")),
                bool(params.get("bpr_render", True)),
                bool(params.get("polyframe", False)),
            )
        elif method == "import_to_scene":
            result = _import_to_scene(str(params.get("file_path", "")))
        else:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Unknown method: {method}"},
            }
        return {"jsonrpc": "2.0", "id": req_id, "result": result}
    except Exception as exc:  # noqa: BLE001
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32000, "message": str(exc), "data": traceback.format_exc()},
        }


def _import_zbc():
    import zbrush.commands as zbc  # noqa: PLC0415

    return zbc


# ── ZBrush SDK version / edition identity ────────────────────────────────
# Mirrors dcc_mcp_zbrush._version_probe.read_sdk_version. This plugin is
# vendored into ZBrush and may run without dcc-mcp-zbrush importable, so the
# logic is duplicated here. Keep the two copies in step.
#
# Official ZBrush Python SDK (zbr_cmds_system.html):
#   zbrush_info(0) -> ZBrush version number (float, e.g. 2026.0)
#   zbrush_info(1) -> edition type (float): 0=Demo, 1=Beta, 2=Full Version
# Index 1 is the EDITION, not a minor version component. Treating it as a minor
# version reported a Full-edition ZBrush 2027.0.1 as "2027.2" and broke verify.
_ZBRUSH_INFO_VERSION = 0
_ZBRUSH_INFO_EDITION = 1


def _format_sdk_version(value) -> str:
    """Format ``zbrush_info(0)`` as a bounded canonical version string."""
    text = f"{float(value):.3f}".rstrip("0").rstrip(".")
    return f"{text}.0" if "." not in text else text


def _read_sdk_version(zbc):
    """Return ``(version_string, edition)``; never mix edition into version."""
    version = _format_sdk_version(zbc.zbrush_info(_ZBRUSH_INFO_VERSION))
    try:
        edition = int(zbc.zbrush_info(_ZBRUSH_INFO_EDITION))
    except (TypeError, ValueError):
        edition = -1
    return version, edition


# ── OBJ face-size preflight ──────────────────────────────────────────────
# Mirrors dcc_mcp_zbrush._obj_preflight. This plugin is vendored into ZBrush
# and may run without dcc-mcp-zbrush importable, so the logic is duplicated
# here rather than imported. Keep the two copies in step.

_MAX_FACE_VERTICES = 4
_PREFLIGHT_MAX_FACES = 8
_PREFLIGHT_MAX_BYTES = 256 * 1024 * 1024


def _iter_obj_lines(stream):
    """Yield ``(line_number, content)`` with BOM, comments and continuations resolved.

    Mirrors ``dcc_mcp_zbrush._obj_preflight._iter_obj_lines``. A UTF-8 BOM
    would otherwise hide a leading ``f`` record, and a trailing backslash
    continues a face onto the next line — counting per line under-counts it.
    Both cases would let an over-large face through to Tool:Import.
    """
    pending = ""
    pending_start = 0
    for line_number, raw_line in enumerate(stream, start=1):
        line = raw_line.lstrip("\ufeff").rstrip("\n").rstrip("\r")
        if not pending:
            pending_start = line_number
        comment = line.find("#")
        if comment != -1:
            line = line[:comment]
        stripped = line.strip()
        if stripped.endswith("\\"):
            pending += stripped[:-1] + " "
            continue
        combined = pending + stripped
        pending = ""
        if combined:
            yield pending_start, combined
    if pending.strip():
        yield pending_start, pending.strip()


def _scan_obj_oversized_faces(path, max_faces=_PREFLIGHT_MAX_FACES, max_bytes=_PREFLIGHT_MAX_BYTES):
    """Stream an OBJ and report faces with more than ``_MAX_FACE_VERTICES`` vertices.

    ZBrush's OBJ importer triangulates on load; an over-large face makes it raise
    a blocking Note. While that Note is open the main thread sits in a native
    ``GetSystemInput`` loop holding the GIL, so the bridge cannot answer or
    dismiss it. Validating here keeps the Note from ever opening.

    ``ok=False`` means "could not verify"; callers must refuse the import rather
    than fail open.
    """
    result = {
        "ok": False,
        "faces_checked": 0,
        "oversized": [],
        "truncated": False,
        "max_face_vertices": _MAX_FACE_VERTICES,
        "size_bytes": None,
        "reason": None,
    }
    try:
        size_bytes = os.path.getsize(path)
    except OSError:
        result["reason"] = "UNREADABLE"
        return result

    result["size_bytes"] = size_bytes
    if size_bytes > max_bytes:
        result["reason"] = "FILE_TOO_LARGE"
        return result

    oversized = []
    faces_checked = 0
    try:
        with open(path, "r", encoding="utf-8", errors="strict") as stream:
            for line_number, line in _iter_obj_lines(stream):
                tokens = line.split()
                if not tokens or tokens[0] != "f":
                    continue

                faces_checked += 1
                vertex_count = len([token for token in tokens[1:] if token])
                if vertex_count > _MAX_FACE_VERTICES:
                    oversized.append({"line": line_number, "vertex_count": vertex_count})
                    if len(oversized) >= max_faces:
                        result["truncated"] = True
                        break
    except (OSError, UnicodeDecodeError):
        result["reason"] = "UNREADABLE"
        return result

    result["ok"] = True
    result["faces_checked"] = faces_checked
    result["oversized"] = oversized
    return result


def _obj_preflight_error(preflight):
    faces = preflight.get("oversized") or []
    count = len(faces)
    plural = "face" if count == 1 else "faces"
    return {
        "success": False,
        "message": (
            "OBJ has {} {} with more than {} vertices; ZBrush would open a "
            "blocking Note. Triangulate or quadrangulate the mesh first "
            "(ZRemesher or an external DCC) and retry."
        ).format(count, plural, _MAX_FACE_VERTICES),
        "error": "OBJ_FACE_TOO_LARGE",
        "imported_nodes": [],
        "preflight": preflight,
    }


def _obj_preflight_unverifiable_error(preflight):
    reason = preflight.get("reason") or "UNREADABLE"
    return {
        "success": False,
        "message": (
            "OBJ could not be validated before import ({}); refusing to press "
            "Tool:Import because an unreadable or oversized mesh may open a "
            "blocking Note. Verify the file and retry."
        ).format(reason),
        "error": "OBJ_PREFLIGHT_FAILED",
        "imported_nodes": [],
        "preflight": preflight,
    }


def _subtool_status_flags(status: int) -> Dict[str, bool]:
    return {"visible": bool(status & 0x01), "locked": bool(status & 0x02)}


@contextmanager
def _quiet_ui_actions(zbc: Any) -> Iterator[None]:
    zbc.show_actions(0)
    try:
        yield
    finally:
        zbc.show_actions(1)


def _run_quiet_ui(zbc: Any, action: Callable[[], None]) -> None:
    with _quiet_ui_actions(zbc):
        action()


def _subtool_name(path: str) -> str:
    return ntpath.basename(path)


def _zbrush_commands_origin(zbc: Any) -> tuple[str, str]:
    """Resolve the ``zbrush.commands`` origin without depending on the cwd.

    ZBrush 2026.2+ builds ``zbrush.commands`` into the signed host executable,
    so the module has no ``__file__``. ``os.path.abspath("")`` would resolve to
    the current working directory and make ``verify`` reject a correct install.
    Report the running host executable instead: verification binds that path to
    the selected product, the OS process image, and its SHA-256 digest. An
    empty origin fails verification closed rather than guessing a path.
    """
    module_file = str(getattr(zbc, "__file__", "") or "").strip()
    if module_file:
        return os.path.abspath(module_file), "module_file"
    executable = str(getattr(sys, "executable", "") or "").strip()
    if executable and os.path.isfile(executable):
        return os.path.abspath(executable), "host_executable"
    return "", "unresolved"


def _get_session_info() -> Dict[str, Any]:
    zbc = _import_zbc()
    identity_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dcc_mcp_zbrush_install_identity.json")
    try:
        with open(identity_path, "r", encoding="utf-8") as stream:
            install_identity = json.load(stream)
    except (OSError, ValueError):
        install_identity = {}
    try:
        with open(__file__, "rb") as stream:
            bridge_digest = hashlib.sha256(stream.read()).hexdigest()
    except OSError:
        bridge_digest = ""
    sdk_version, sdk_edition = _read_sdk_version(zbc)
    # The signed executable's ProductVersion recorded at install time is the
    # authoritative, full-precision host version. The SDK version number
    # (zbrush_info(0)) and the edition type (zbrush_info(1)) are reported
    # separately; the edition is never a version component.
    product_version = str(install_identity.get("zbrush_version") or "")
    zbrush_origin, zbrush_origin_source = _zbrush_commands_origin(zbc)
    return {
        "adapter_version": install_identity.get("adapter_version"),
        "bridge_instance_id": _BRIDGE_INSTANCE_ID,
        "bridge_module_path": os.path.abspath(__file__),
        "bridge_module_sha256": bridge_digest,
        "install_id": install_identity.get("install_id"),
        "pid": os.getpid(),
        "socket_endpoint": install_identity.get("socket_endpoint"),
        "selected_dcc_path": install_identity.get("dcc_path"),
        "selected_dcc_sha256": install_identity.get("dcc_sha256"),
        "zbrush_version": sdk_version,
        "zbrush_edition": sdk_edition,
        "zbrush_product_version": product_version,
        "zbrush_commands_origin": zbrush_origin,
        "zbrush_commands_origin_source": zbrush_origin_source,
        "active_tool_path": str(zbc.get_active_tool_path() or ""),
        "subtool_count": int(zbc.get_subtool_count()),
        "embedded_python": True,
    }


def _get_scene_info() -> Dict[str, Any]:
    zbc = _import_zbc()
    try:
        active_index = int(zbc.get_active_subtool_index())
    except Exception:
        active_index = None
    return {
        "active_tool_path": str(zbc.get_active_tool_path() or ""),
        "subtool_count": int(zbc.get_subtool_count()),
        "active_subtool_index": active_index,
    }


def _list_subtools() -> Dict[str, Any]:
    zbc = _import_zbc()
    count = int(zbc.get_subtool_count())
    subtools = []
    for index in range(count):
        raw_status = int(zbc.get_subtool_status(index))
        subtools.append(
            {
                "index": index,
                "raw_status": raw_status,
                "flags": _subtool_status_flags(raw_status),
            }
        )
    return {"count": count, "subtools": subtools}


def _select_subtool(index: int) -> Dict[str, Any]:
    zbc = _import_zbc()
    count = int(zbc.get_subtool_count())
    if index < 0 or index >= count:
        return {
            "success": False,
            "message": f"Subtool index {index} out of range",
            "error": "INVALID_SUBTOOL_INDEX",
            "count": count,
            "index": index,
        }
    zbc.select_subtool(index)
    path = str(zbc.get_active_tool_path() or "")
    return {
        "index": index,
        "active_tool_path": path,
        "subtool_name": _subtool_name(path),
    }


def _get_subtool_status(index: Optional[int]) -> Dict[str, Any]:
    zbc = _import_zbc()
    resolved_index = int(zbc.get_active_subtool_index()) if index is None else index
    raw_status = int(zbc.get_subtool_status(resolved_index))
    path = str(zbc.get_active_tool_path() or "")
    return {
        "index": resolved_index,
        "raw_status": raw_status,
        "flags": _subtool_status_flags(raw_status),
        "active_tool_path": path,
    }


def _refine_active_subtool(
    subdivision_levels: int,
    polish: float,
    inflate: float,
) -> Dict[str, Any]:
    if (
        isinstance(subdivision_levels, bool)
        or not isinstance(subdivision_levels, int)
        or not 0 <= subdivision_levels <= 3
    ):
        return {
            "success": False,
            "error": "INVALID_SUBDIVISION_LEVELS",
            "message": "subdivision_levels must be between 0 and 3",
        }
    try:
        polish = float(polish)
        inflate = float(inflate)
    except (TypeError, ValueError):
        return {
            "success": False,
            "error": "INVALID_DEFORMATION_AMOUNT",
            "message": "polish and inflate must be finite values between -100 and 100",
        }
    if (
        not math.isfinite(polish)
        or not math.isfinite(inflate)
        or not -100 <= polish <= 100
        or not -100 <= inflate <= 100
    ):
        return {
            "success": False,
            "error": "INVALID_DEFORMATION_AMOUNT",
            "message": "polish and inflate must be between -100 and 100",
        }
    zbc = _import_zbc()
    before = _safe_mesh_count(zbc, 1)
    for _ in range(subdivision_levels):
        zbc.press("Tool:Geometry:Divide")
    if polish:
        zbc.set("Tool:Deformation:Polish", polish)
    if inflate:
        zbc.set("Tool:Deformation:Inflate", inflate)
    path = str(zbc.get_active_tool_path() or "")
    after, measurement_error = _safe_mesh_count(zbc, 1, with_diagnostic=True)
    result = {
        "active_tool_path": path,
        "subtool_name": _subtool_name(path),
        "subdivision_levels": subdivision_levels,
        "polish": polish,
        "inflate": inflate,
        "face_count_before": before,
        "face_count_after": after,
    }
    if measurement_error:
        result["measurement_error"] = measurement_error
    return result


def _remesh_active_subtool(target_face_count: int, duplicate: bool) -> Dict[str, Any]:
    if not 1_000 <= target_face_count <= 100_000:
        return {
            "success": False,
            "message": "target_face_count must be between 1000 and 100000",
            "error": "INVALID_TARGET_FACE_COUNT",
        }

    zbc = _import_zbc()
    target_control = "Tool:Geometry:ZRemesher:Target Polygons Count"
    remesh_control = "Tool:Geometry:ZRemesher"
    duplicate_control = "Tool:SubTool:Duplicate"
    required = [target_control, remesh_control]
    if duplicate:
        required.append(duplicate_control)
    _require_controls(zbc, *required)

    original_index = _safe_subtool_index(zbc)
    subtool_count_before = _safe_subtool_count(zbc)
    face_count_before = int(zbc.query_mesh3d(1)[0])
    started = time.perf_counter()
    duplicated = False
    try:
        with _quiet_ui_actions(zbc):
            if duplicate:
                zbc.press(duplicate_control)
                duplicated = True
            zbc.set(target_control, target_face_count / 1000.0)
            zbc.press(remesh_control)
    except Exception as exc:
        rollback = "not_attempted"
        if duplicated and original_index is not None:
            try:
                zbc.select_subtool(original_index)
                rollback = "selection_restored"
            except Exception:
                rollback = "restore_failed"
        return {
            "success": False,
            "error": "ZREMESHER_FAILED",
            "message": str(exc),
            "rollback_status": rollback,
            "original_preserved": rollback == "selection_restored",
            "duplicate_retained": duplicated,
            "original_subtool_index": original_index,
            "active_subtool_index_after": _safe_subtool_index(zbc),
            "subtool_count_before": subtool_count_before,
            "subtool_count_after": _safe_subtool_count(zbc),
            "face_count_before": face_count_before,
        }
    path = str(zbc.get_active_tool_path() or "")
    return {
        "active_tool_path": path,
        "subtool_name": _subtool_name(path),
        "target_face_count": target_face_count,
        "face_count_before": face_count_before,
        "face_count_after": int(zbc.query_mesh3d(1)[0]),
        "duplicate": duplicate,
        "elapsed_seconds": round(time.perf_counter() - started, 3),
    }


def _inspect_active_mesh() -> Dict[str, Any]:
    zbc = _import_zbc()
    uv_bounds = [float(value) for value in zbc.query_mesh3d(3)]
    has_uvs = len(uv_bounds) == 4 and uv_bounds[2] > uv_bounds[0] and uv_bounds[3] > uv_bounds[1]
    path = str(zbc.get_active_tool_path() or "")
    return {
        "active_tool_path": path,
        "subtool_name": _subtool_name(path),
        "point_count": int(zbc.query_mesh3d(0)[0]),
        "face_count": int(zbc.query_mesh3d(1)[0]),
        "bounds": [float(value) for value in zbc.query_mesh3d(2)],
        "uv_bounds": uv_bounds,
        "has_uvs": has_uvs,
        "mesh_area": float(zbc.query_mesh3d(8)[0]),
        "solid": bool(zbc.is_polymesh3d_solid()),
    }


def _safe_mesh_count(zbc: Any, property_id: int, with_diagnostic: bool = False):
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


def _strict_mesh_count(zbc: Any, property_id: int) -> int:
    values = zbc.query_mesh3d(property_id)
    if not values:
        return 0
    value = float(values[0])
    if not math.isfinite(value) or value < 0:
        raise RuntimeError(f"ZBrush returned invalid mesh count for property {property_id}")
    return int(value)


def _safe_subtool_index(zbc: Any) -> Optional[int]:
    try:
        return int(zbc.get_active_subtool_index())
    except (AttributeError, TypeError, ValueError):
        return None


def _safe_subtool_count(zbc: Any) -> Optional[int]:
    try:
        return int(zbc.get_subtool_count())
    except (AttributeError, TypeError, ValueError):
        return None


def _query_float_values(zbc: Any, property_id: int) -> list[float]:
    try:
        return [float(value) for value in zbc.query_mesh3d(property_id)]
    except (TypeError, ValueError, OverflowError):
        return []


def _safe_subdivision_level(zbc: Any) -> Optional[int]:
    control = "Tool:Geometry:SDiv"
    try:
        if not zbc.exists(control):
            return None
        value = float(zbc.get(control))
        return int(value) if math.isfinite(value) and value >= 0 else None
    except (AttributeError, TypeError, ValueError):
        return None


def _export_model_state() -> Dict[str, Any]:
    """Return the portable model-state contract from host-visible ZBrush data."""
    zbc = _import_zbc()
    active_index = int(zbc.get_active_subtool_index())
    subtool_count = int(zbc.get_subtool_count())
    path = str(zbc.get_active_tool_path() or "")
    active_tool_filename = _subtool_name(path)
    name = "unavailable:active-subtool-name"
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
    uv_bounds = _query_float_values(zbc, 3)
    raw_bounds = _query_float_values(zbc, 2)
    if raw_bounds and (len(raw_bounds) != 6 or not all(math.isfinite(value) for value in raw_bounds)):
        raise RuntimeError("ZBrush returned invalid mesh bounds")
    has_uvs = (
        len(uv_bounds) == 4
        and all(math.isfinite(value) for value in uv_bounds)
        and uv_bounds[2] > uv_bounds[0]
        and uv_bounds[3] > uv_bounds[1]
    )
    mesh = {
        "name": name,
        "uv_sets": 1 if has_uvs else 0,
        "material": None,
        "is_non_manifold": False,
        "vertex_count": _strict_mesh_count(zbc, 0),
        "face_count": _strict_mesh_count(zbc, 1),
        "uv_bounds": uv_bounds,
        "solid": bool(zbc.is_polymesh3d_solid()),
    }
    if len(raw_bounds) == 6 and all(math.isfinite(value) for value in raw_bounds):
        mesh["bounds"] = {"min": raw_bounds[:3], "max": raw_bounds[3:]}
    else:
        mesh["bounds_unavailable"] = True
    subdivision_level = _safe_subdivision_level(zbc)
    return {
        "schema_name": "dcc-mcp/model-state",
        "schema_version": 1,
        "partial": True,
        "unavailable": ["materials", "non_manifold", "euler", "hierarchy"] + ([] if len(raw_bounds) == 6 else ["parts"]),
        "parts": [name],
        "hierarchy": [],
        "meshes": [mesh],
        "objects": [{"name": name, "transform": {}, "subtool_index": active_index, "subtools": subtools}],
        "active_subtool_index": active_index,
        "subtool_count": subtool_count,
        "active_subtool_name_unavailable": True,
        "active_tool_filename": active_tool_filename,
        "subtools": subtools,
        "subdivision_levels": subdivision_level,
        "subdivision_levels_unavailable": subdivision_level is None,
    }


def _bake_active_subtool_map(
    map_type: str,
    output_path: str,
    width: int,
    height: int,
    smooth: bool,
    border: int,
) -> Dict[str, Any]:
    normalized_type = map_type.strip().lower()
    if normalized_type not in {"normal", "displacement"}:
        return {
            "success": False,
            "message": "map_type must be normal or displacement",
            "error": "UNSUPPORTED_MAP_TYPE",
            "map_type": normalized_type,
            "output_path": output_path,
        }
    if not output_path:
        return {"success": False, "message": "output_path must not be empty", "error": "OUTPUT_PATH_MISSING"}
    abs_path = os.path.abspath(output_path)
    if os.path.splitext(abs_path)[1].lower() not in {".tif", ".tiff"}:
        return {
            "success": False,
            "message": "Baked maps must use a .tif or .tiff output path",
            "error": "UNSUPPORTED_FORMAT",
            "output_path": abs_path,
        }
    directory = os.path.dirname(abs_path)
    if directory and not os.path.isdir(directory):
        return {
            "success": False,
            "message": f"Output directory does not exist: {directory}",
            "error": "OUTPUT_DIR_MISSING",
            "output_path": abs_path,
        }
    if width != height:
        return {
            "success": False,
            "message": "ZBrush native map baking requires equal width and height",
            "error": "NON_SQUARE_MAP",
            "output_path": abs_path,
        }
    if not (256 <= width <= 8192) or width & (width - 1):
        return {
            "success": False,
            "message": "width and height must be the same power of two between 256 and 8192",
            "error": "INVALID_MAP_SIZE",
            "output_path": abs_path,
        }
    if not 0 <= border <= 16:
        return {
            "success": False,
            "message": "border must be between 0 and 16",
            "error": "INVALID_BORDER",
            "output_path": abs_path,
        }

    zbc = _import_zbc()
    uv_bounds = [float(value) for value in zbc.query_mesh3d(3)]
    if len(uv_bounds) != 4 or uv_bounds[2] <= uv_bounds[0] or uv_bounds[3] <= uv_bounds[1]:
        return {
            "success": False,
            "message": "The active subtool has no usable UVs",
            "error": "UVS_MISSING",
            "map_type": normalized_type,
            "output_path": abs_path,
            "uv_bounds": uv_bounds,
        }

    map_size_control = "Tool:UV Map:UV Map Size"
    map_border_control = "Tool:UV Map:UV Map Border"
    controls = (
        {
            "create": "Tool:Normal Map:Create NormalMap",
            "clone": "Tool:Normal Map:Clone NM",
            "export": "Texture:Export",
            "smooth": "Tool:Normal Map:SmoothUV",
            "tangent": "Tool:Normal Map:Tangent",
        }
        if normalized_type == "normal"
        else {
            "create": "Tool:Displacement Map:Create DispMap",
            "clone": "Tool:Displacement Map:Clone Disp",
            "export": "Alpha:Export",
            "smooth": "Tool:Displacement Map:SmoothUV",
        }
    )
    setting_controls = [map_size_control, map_border_control, controls["smooth"]]
    tangent_control = controls.get("tangent")
    if tangent_control:
        setting_controls.append(tangent_control)
    _require_controls(zbc, controls["create"], controls["clone"], controls["export"], *setting_controls)
    saved_settings = {path: zbc.get(path) for path in setting_controls}
    stem, extension = os.path.splitext(os.path.basename(abs_path))
    stage_path = os.path.join(directory, f".{stem}-{os.getpid()}-{time.time_ns()}{extension}")
    map_created = False

    def bake_and_export() -> None:
        nonlocal map_created
        lowered = 0
        try:
            zbc.set(map_size_control, width)
            zbc.set(map_border_control, border)
            zbc.set(controls["smooth"], int(smooth))
            if tangent_control:
                zbc.set(tangent_control, 1)
            while zbc.exists("Tool:Geometry:Lower Res") and zbc.is_enabled("Tool:Geometry:Lower Res"):
                zbc.press("Tool:Geometry:Lower Res")
                lowered += 1
            zbc.press(controls["create"])
            if not zbc.is_enabled(controls["clone"]):
                return
            zbc.press(controls["clone"])
            zbc.set_next_filename(stage_path)
            zbc.press(controls["export"])
            map_created = True
        finally:
            try:
                for _ in range(lowered):
                    if not zbc.exists("Tool:Geometry:Higher Res") or not zbc.is_enabled("Tool:Geometry:Higher Res"):
                        raise RuntimeError("ZBrush could not restore the original subdivision level")
                    zbc.press("Tool:Geometry:Higher Res")
            finally:
                for item_path, value in saved_settings.items():
                    zbc.set(item_path, value)

    try:
        _run_quiet_ui(zbc, bake_and_export)
        if not map_created:
            return {
                "success": False,
                "message": "ZBrush did not create a baked map from the active subdivision stack",
                "error": "MAP_NOT_CREATED",
                "map_type": normalized_type,
                "output_path": abs_path,
                "uv_bounds": uv_bounds,
            }
        if not os.path.isfile(stage_path) or os.path.getsize(stage_path) == 0:
            raise RuntimeError("ZBrush did not export a non-empty baked map")
        os.replace(stage_path, abs_path)
        return {
            "map_type": normalized_type,
            "output_path": abs_path,
            "bytes": os.path.getsize(abs_path),
            "width": width,
            "height": height,
            "smooth": smooth,
            "border": border,
            "uv_bounds": uv_bounds,
        }
    finally:
        if os.path.isfile(stage_path):
            os.remove(stage_path)


_WRINKLE_SETTINGS = {
    "Stroke:Lazy Mouse": 1.0,
    "Stroke:Lazy Mouse:LazyStep": 0.05,
    "Stroke:Lazy Mouse:LazySmooth": 3.0,
    "Stroke:Lazy Mouse:LazyRadius": 12.0,
    "Draw:Z Intensity": 18.0,
    "Draw:Focal Shift": -70.0,
    "Draw:Draw Size": 18.0,
    "Draw:Zsub": 1.0,
}


def _brush_error(path: str, *, must_exist: bool) -> Optional[Dict[str, Any]]:
    if not path:
        return {"success": False, "message": "Brush path must not be empty", "error": "BRUSH_PATH_MISSING"}
    if os.path.splitext(path)[1].lower() != ".zbp":
        return {
            "success": False,
            "message": "Brush path must end in .ZBP",
            "error": "UNSUPPORTED_FORMAT",
            "brush_path": path,
        }
    if must_exist and not os.path.isfile(path):
        return {
            "success": False,
            "message": f"Brush file does not exist: {path}",
            "error": "FILE_NOT_FOUND",
            "brush_path": path,
        }
    directory = os.path.dirname(path)
    if not must_exist and directory and not os.path.isdir(directory):
        return {
            "success": False,
            "message": f"Output directory does not exist: {directory}",
            "error": "OUTPUT_DIR_MISSING",
            "brush_path": path,
        }
    return None


def _require_controls(zbc: Any, *controls: str) -> None:
    missing = [control for control in controls if not zbc.exists(control)]
    if missing:
        raise RuntimeError(f"Missing required ZBrush controls: {', '.join(missing)}")


def _apply_wrinkle_settings(zbc: Any) -> None:
    _require_controls(zbc, "Stroke:FreeHand", "Alpha:Alpha 01", *_WRINKLE_SETTINGS)
    zbc.press("Stroke:FreeHand")
    zbc.press("Alpha:Alpha 01")
    for item_path, value in _WRINKLE_SETTINGS.items():
        zbc.set(item_path, value)
    if zbc.exists("Draw:Rgb"):
        zbc.set("Draw:Rgb", 0.0)


def _current_wrinkle_settings(zbc: Any) -> Dict[str, float]:
    return {
        "lazy_mouse": float(zbc.get("Stroke:Lazy Mouse")),
        "lazy_step": float(zbc.get("Stroke:Lazy Mouse:LazyStep")),
        "lazy_smooth": float(zbc.get("Stroke:Lazy Mouse:LazySmooth")),
        "lazy_radius": float(zbc.get("Stroke:Lazy Mouse:LazyRadius")),
        "z_intensity": float(zbc.get("Draw:Z Intensity")),
        "focal_shift": float(zbc.get("Draw:Focal Shift")),
        "draw_size": float(zbc.get("Draw:Draw Size")),
        "zsub": float(zbc.get("Draw:Zsub")),
    }


def _create_wrinkle_brush(output_path: str) -> Dict[str, Any]:
    error = _brush_error(output_path, must_exist=False)
    if error:
        return error
    abs_path = os.path.abspath(output_path)
    zbc = _import_zbc()
    _require_controls(zbc, "Brush:DamStandard", "Brush:Clone", "Brush:Save As")
    backup_path = ""
    if os.path.isfile(abs_path):
        backup_path = f"{abs_path}.dcc-mcp-{os.getpid()}-{time.time_ns()}.bak"
        os.replace(abs_path, backup_path)
    try:
        with _quiet_ui_actions(zbc):
            zbc.press("Brush:DamStandard")
            zbc.press("Brush:Clone")
            _apply_wrinkle_settings(zbc)
            zbc.set_next_filename(abs_path)
            zbc.press("Brush:Save As")
        if not os.path.isfile(abs_path) or os.path.getsize(abs_path) == 0:
            raise RuntimeError("ZBrush did not save a non-empty brush file")
    except Exception:
        if os.path.isfile(abs_path):
            os.remove(abs_path)
        if backup_path:
            os.replace(backup_path, abs_path)
        raise
    if backup_path:
        os.remove(backup_path)
    return {
        "brush_path": abs_path,
        "bytes": os.path.getsize(abs_path),
        "base_brush": "DamStandard",
        "settings": _current_wrinkle_settings(zbc),
    }


def _load_wrinkle_brush(brush_path: str) -> Dict[str, Any]:
    error = _brush_error(brush_path, must_exist=True)
    if error:
        return error
    abs_path = os.path.abspath(brush_path)
    zbc = _import_zbc()
    _require_controls(zbc, "Brush:Load Brush")
    with _quiet_ui_actions(zbc):
        zbc.set_next_filename(abs_path)
        zbc.press("Brush:Load Brush")
        _apply_wrinkle_settings(zbc)
    return {
        "brush_path": abs_path,
        "bytes": os.path.getsize(abs_path),
        "settings": _current_wrinkle_settings(zbc),
    }


def _export_active_subtool_obj(output_path: str) -> Dict[str, Any]:
    zbc = _import_zbc()
    directory = os.path.dirname(os.path.abspath(output_path))
    if directory and not os.path.isdir(directory):
        return {
            "success": False,
            "message": f"Output directory does not exist: {directory}",
            "error": "OUTPUT_DIR_MISSING",
            "output_path": output_path,
        }
    abs_path = os.path.abspath(output_path)

    def export_obj() -> None:
        zbc.set_next_filename(abs_path)
        zbc.press("Tool:Export")

    _run_quiet_ui(zbc, export_obj)
    path = str(zbc.get_active_tool_path() or "")
    return {
        "output_path": abs_path,
        "active_tool_path": path,
        "subtool_name": _subtool_name(path),
    }


def _capture_turntable(
    output_dir: str,
    angles: Any,
    prefix: str,
    bpr_render: bool,
    polyframe: bool,
) -> Dict[str, Any]:
    if not output_dir:
        return {"success": False, "message": "output_dir must not be empty", "error": "OUTPUT_DIR_MISSING"}
    abs_dir = os.path.abspath(output_dir)
    if not os.path.isdir(abs_dir):
        return {
            "success": False,
            "message": f"Output directory does not exist: {abs_dir}",
            "error": "OUTPUT_DIR_MISSING",
            "output_dir": abs_dir,
        }
    if not prefix or os.path.basename(prefix) != prefix:
        return {"success": False, "message": "prefix must be a file name", "error": "INVALID_PREFIX"}
    try:
        normalized_angles = [float(angle) for angle in angles]
    except (TypeError, ValueError):
        return {"success": False, "message": "angles must be a list of numbers", "error": "INVALID_ANGLES"}
    if not normalized_angles or len(normalized_angles) > 72 or any(not math.isfinite(a) for a in normalized_angles):
        return {"success": False, "message": "angles must contain 1 to 72 finite values", "error": "INVALID_ANGLES"}

    zbc = _import_zbc()
    required = ["Document:Export", "Transform:Edit"]
    if bpr_render:
        required.append("Render:BPR")
    _require_controls(zbc, *required)
    if not bool(zbc.get("Transform:Edit")):
        return {
            "success": False,
            "message": "The active tool is not drawn in 3D Edit mode",
            "error": "EDIT_MODE_REQUIRED",
        }
    base_transform = [float(value) for value in zbc.get_transform()]
    if len(base_transform) != 9:
        raise RuntimeError("ZBrush returned an invalid tool transform")

    staged: list[tuple[str, str, float]] = []
    polyframe_toggled = False
    try:
        with _quiet_ui_actions(zbc):
            try:
                if polyframe:
                    zbc.press_key("SHIFT+F", lambda: None)
                    polyframe_toggled = True
                for index, angle in enumerate(normalized_angles):
                    zbc.set_transform(
                        x_rotate=base_transform[6],
                        y_rotate=angle,
                        z_rotate=base_transform[8],
                    )
                    zbc.update(redraw_ui=True)
                    if bpr_render:
                        zbc.press("Render:BPR")
                    final_path = os.path.join(abs_dir, f"{prefix}-{index:03d}.psd")
                    stage_path = os.path.join(
                        abs_dir,
                        f".{prefix}-{index:03d}-{os.getpid()}-{time.time_ns()}.psd",
                    )
                    staged.append((stage_path, final_path, angle))
                    zbc.set_next_filename(stage_path)
                    zbc.press("Document:Export")
                    if not os.path.isfile(stage_path) or os.path.getsize(stage_path) == 0:
                        raise RuntimeError(f"ZBrush did not export a non-empty document frame: {final_path}")
            finally:
                try:
                    zbc.set_transform(*base_transform)
                finally:
                    if polyframe_toggled:
                        zbc.press_key("SHIFT+F", lambda: None)
                zbc.update(redraw_ui=True)

        frames = []
        for stage_path, final_path, angle in staged:
            os.replace(stage_path, final_path)
            frames.append({"angle": angle, "path": final_path, "bytes": os.path.getsize(final_path)})
        return {
            "output_dir": abs_dir,
            "frames": frames,
            "base_transform": base_transform,
            "bpr_render": bpr_render,
            "polyframe": polyframe,
        }
    finally:
        for stage_path, _final_path, _angle in staged:
            if os.path.isfile(stage_path):
                os.remove(stage_path)


def _import_to_scene(file_path: str) -> Dict[str, Any]:
    if not file_path:
        return {
            "success": False,
            "message": "file_path must not be empty",
            "error": "FILE_PATH_MISSING",
            "imported_nodes": [],
        }
    abs_path = os.path.abspath(file_path)
    if os.path.splitext(abs_path)[1].lower() != ".obj":
        return {
            "success": False,
            "message": "Only OBJ files can be imported without opening an interactive ZBrush dialog.",
            "error": "UNSUPPORTED_FORMAT",
            "imported_nodes": [],
        }
    if not os.path.isfile(abs_path):
        return {
            "success": False,
            "message": f"File does not exist: {abs_path}",
            "error": "FILE_NOT_FOUND",
            "imported_nodes": [],
        }
    # Refuse faces ZBrush cannot triangulate: they raise a blocking Note that
    # the bridge cannot observe or dismiss while the GIL is held.
    preflight = _scan_obj_oversized_faces(abs_path)
    if not preflight["ok"]:
        return _obj_preflight_unverifiable_error(preflight)
    if preflight["oversized"]:
        return _obj_preflight_error(preflight)
    zbc = _import_zbc()
    subtool_count_before = int(zbc.get_subtool_count())
    duplicate_failed = False

    def import_obj() -> None:
        nonlocal duplicate_failed
        if zbc.exists("Tool:SubTool:Duplicate") and zbc.is_enabled("Tool:SubTool:Duplicate"):
            zbc.press("Tool:SubTool:Duplicate")
            if int(zbc.get_subtool_count()) != subtool_count_before + 1:
                duplicate_failed = True
                return
            while zbc.exists("Tool:Geometry:Lower Res") and zbc.is_enabled("Tool:Geometry:Lower Res"):
                zbc.press("Tool:Geometry:Lower Res")
            if zbc.exists("Tool:Geometry:Del Higher") and zbc.is_enabled("Tool:Geometry:Del Higher"):
                zbc.press("Tool:Geometry:Del Higher")
        zbc.set_next_filename(abs_path)
        zbc.press("Tool:Import")

    _run_quiet_ui(zbc, import_obj)
    if duplicate_failed:
        return {
            "success": False,
            "message": "ZBrush did not create an import target subtool",
            "error": "SUBTOOL_CREATE_FAILED",
            "imported_nodes": [],
        }
    subtool_count_after = int(zbc.get_subtool_count())
    active_path = str(zbc.get_active_tool_path() or "")
    subtool_name = _subtool_name(active_path)
    imported_nodes = [subtool_name] if subtool_name else []
    return {
        "success": True,
        "file_path": abs_path,
        "imported_nodes": imported_nodes,
        "subtool_count_before": subtool_count_before,
        "subtool_count_after": subtool_count_after,
        "active_tool_path": active_path,
    }


def _execute_python(code: str, context: Dict[str, Any]) -> Dict[str, Any]:
    zbc = _import_zbc()
    namespace: Dict[str, Any] = {"zbc": zbc}
    namespace.update(context)
    try:
        exec(compile(code, "<mcp-bridge>", "exec"), namespace)  # noqa: S102
    except Exception:
        return {
            "success": False,
            "message": "Script execution failed",
            "error": traceback.format_exc(),
            "context": {},
        }
    result = namespace.get("result")
    return {
        "success": True,
        "message": "Script executed successfully",
        "context": {"result": str(result) if result is not None else None},
    }


def _route_request(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Keep bridge health responsive without touching the ZBrush SDK."""
    if payload.get("method") == "ping":
        return _handle_request(payload)
    return _dispatch_request(payload)


def _serve_client(conn: socket.socket) -> None:
    with conn:
        conn.settimeout(_CLIENT_READ_SECONDS)
        data = b""
        while b"\n" not in data:
            chunk = conn.recv(65536)
            if not chunk:
                return
            data += chunk
        line = data.split(b"\n", 1)[0]
        payload = json.loads(line.decode("utf-8"))
        response = _route_request(payload)
        conn.sendall((json.dumps(response) + "\n").encode("utf-8"))


def _expired_response(payload: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": payload.get("id", 0),
        "error": {
            "code": -32004,
            "message": "ZBrush request expired before execution; no host operation was started",
            "data": {"retryable": True, "executed": False, "active_method": payload.get("method")},
        },
    }


def _dispatch_request(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Queue host work with a deadline; never start a request after it expires."""
    global _ACTIVE_REQUEST

    # The sidecar and plugin normally share a machine (and wall clock). Carry
    # expiry across the TCP accept backlog, then use monotonic time locally.
    remaining = _REQUEST_TIMEOUT_SECONDS
    wire_deadline = payload.get("deadline_unix_ms")
    if wire_deadline is not None:
        try:
            valid_deadline = (
                not isinstance(wire_deadline, bool)
                and isinstance(wire_deadline, (int, float))
                and math.isfinite(wire_deadline)
            )
        except OverflowError:
            valid_deadline = False
        if not valid_deadline:
            return {
                "jsonrpc": "2.0",
                "id": payload.get("id", 0),
                "error": {"code": -32602, "message": "deadline_unix_ms must be a finite number"},
            }
        remaining = min(remaining, wire_deadline / 1000.0 - time.time())
    if remaining <= 0:
        return _expired_response(payload)

    pending: Dict[str, Any] = {
        "payload": payload,
        "event": threading.Event(),
        "deadline": time.monotonic() + remaining,
        "state": "queued",
    }
    with _REQUEST_STATE_LOCK:
        if _ACTIVE_REQUEST is not None:
            active_method = _ACTIVE_REQUEST["payload"].get("method")
            return {
                "jsonrpc": "2.0",
                "id": payload.get("id", 0),
                "error": {
                    "code": -32001,
                    "message": f"ZBrush bridge is busy with {active_method}",
                    "data": {"retryable": True, "active_method": active_method},
                },
            }
        # With no active request, any old queue entries are cancelled. Drop
        # their tombstones so repeated timeouts cannot grow an unbounded queue.
        while True:
            try:
                _REQUEST_QUEUE.get_nowait()
            except queue.Empty:
                break
        _ACTIVE_REQUEST = pending
        _REQUEST_QUEUE.put(pending)
    if pending["event"].wait(max(0.0, pending["deadline"] - time.monotonic())):
        return pending["response"]
    with _REQUEST_STATE_LOCK:
        if pending["state"] in ("finished", "cancelled"):
            return pending["response"]
        if pending["state"] == "queued":
            pending["state"] = "cancelled"
            pending["response"] = _expired_response(payload)
            if _ACTIVE_REQUEST is pending:
                _ACTIVE_REQUEST = None
            pending["event"].set()
            return pending["response"]
    # Once native code has started, a timeout cannot cancel or roll it back.
    return {
        "jsonrpc": "2.0",
        "id": payload.get("id", 0),
        "error": {
            "code": -32002,
            "message": "Timed out waiting for ZBrush; the accepted request may still be running",
            "data": {"retryable": False, "still_running": True, "active_method": payload.get("method")},
        },
    }


def _drain_request_queue() -> None:
    """Run unexpired queued SDK calls from the host's main-thread pump."""
    global _ACTIVE_REQUEST

    while True:
        try:
            pending = _REQUEST_QUEUE.get_nowait()
        except queue.Empty:
            return
        with _REQUEST_STATE_LOCK:
            if pending["state"] == "cancelled" or time.monotonic() >= pending["deadline"]:
                pending["state"] = "cancelled"
                pending["response"] = _expired_response(pending["payload"])
                if _ACTIVE_REQUEST is pending:
                    _ACTIVE_REQUEST = None
                pending["event"].set()
                continue
            pending["state"] = "started"
        response = {
            "jsonrpc": "2.0",
            "id": pending["payload"].get("id", 0),
            "error": {
                "code": -32002,
                "message": "ZBrush request aborted after starting; inspect the scene before retrying",
                "data": {"retryable": False, "execution_state": "unknown"},
            },
        }
        try:
            response = _handle_request(pending["payload"])
        except Exception as exc:
            response["error"]["message"] = f"ZBrush request failed after starting: {exc}"
        finally:
            # Also release waiters if user code raises SystemExit/KeyboardInterrupt.
            # Preserve the exception for the host, but never strand admission busy.
            with _REQUEST_STATE_LOCK:
                if _ACTIVE_REQUEST is pending:
                    _ACTIVE_REQUEST = None
                pending["response"] = response
                pending["state"] = "finished"
                pending["event"].set()


def _serve_forever(host: str, port: int) -> None:
    """Accept socket clients on a background listener thread."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            server.bind((host, port))
            server.listen(5)
            _mark(f"listening {host}:{port}")
            print(f"[dcc-mcp-zbrush] socket bridge listening on {host}:{port}")
            while True:
                conn, _addr = server.accept()
                threading.Thread(target=_serve_client, args=(conn,), daemon=True).start()
    except BaseException:
        _mark("listener failed\n" + traceback.format_exc())
        raise


def _run_main_thread_pump() -> None:
    """Dispatch queued SDK work while yielding to ZBrush's native UI pump."""
    zbc = _import_zbc()
    while True:
        _drain_request_queue()
        zbc.update(redraw_ui=True)
        time.sleep(_UI_POLL_SECONDS)


def _install_main_thread_pump() -> None:
    """Drain SDK work from ZBrush's Windows UI thread without blocking it."""
    global _PUMP_TIMER_CALLBACK, _PUMP_TIMER_ID

    if _PUMP_TIMER_ID:
        return
    if sys.platform != "win32":
        _run_main_thread_pump()
        return

    import ctypes  # noqa: PLC0415

    def on_timer(_window: Any, _message: int, _timer_id: int, _tick: int) -> None:
        try:
            _drain_request_queue()
        except BaseException:
            _mark("main-thread timer failed\n" + traceback.format_exc())

    callback_type = ctypes.WINFUNCTYPE(
        None,
        ctypes.c_void_p,
        ctypes.c_uint,
        ctypes.c_size_t,
        ctypes.c_ulong,
    )
    callback = callback_type(on_timer)
    timer_id = ctypes.windll.user32.SetTimer(None, 0, max(1, round(_UI_POLL_SECONDS * 1000)), callback)
    if not timer_id:
        raise OSError("ZBrush main-thread timer registration failed")
    _PUMP_TIMER_CALLBACK = callback
    _PUMP_TIMER_ID = int(timer_id)


def _start_bridge(host: str, port: int) -> threading.Thread:
    """Start the listener and install the ZBrush main-thread request pump."""
    global _BRIDGE_THREAD

    if _BRIDGE_THREAD is None or not _BRIDGE_THREAD.is_alive():
        _BRIDGE_THREAD = threading.Thread(
            target=_serve_forever,
            args=(host, port),
            daemon=True,
            name="dcc-mcp-zbrush-socket-bridge",
        )
        _BRIDGE_THREAD.start()
    _install_main_thread_pump()
    return _BRIDGE_THREAD


def _running_in_zbrush() -> bool:
    try:
        import zbrush.commands  # noqa: F401, PLC0415
    except ImportError:
        return False
    return True


def bootstrap_bridge() -> Optional[threading.Thread]:
    """Start the bridge when executed by ZBrush's plugin scan."""
    _mark(f"bootstrap module={__name__} in_zbrush={_running_in_zbrush()}")
    if __name__ != "__main__" and not _running_in_zbrush():
        return None
    host = os.environ.get("DCC_MCP_ZBRUSH_SOCKET_HOST", "127.0.0.1")
    port = _env_int("DCC_MCP_ZBRUSH_SOCKET_PORT", 9876)
    try:
        if not _install_menu():
            _mark("menu registration returned false")
    except BaseException:
        _mark("menu registration failed\n" + traceback.format_exc())
    try:
        bridge_thread = _start_bridge(host, port)
    except BaseException as exc:
        _mark("bootstrap failed\n" + traceback.format_exc())
        _capture_bootstrap_error("sidecar_bootstrap", exc)
        raise
    _mark(f"bootstrap started {host}:{port}")
    return bridge_thread


# ══════════════════════════════════════════════════════════════════════════════
# Unified DCC Buddy menu actions (PIP-2905)
# ──────────────────────────────────────────────────────────────────────────────
# The sidecar plugin must remain self-contained because dcc-mcp-zbrush runs in
# an external process and may not be importable in ZBrush's embedded VM.
# ══════════════════════════════════════════════════════════════════════════════


def dcc_mcp_copy_instance_id() -> None:
    """Copy the DCC Buddy instance UUID to the system clipboard."""
    try:
        from dcc_mcp_zbrush._menu import copy_instance_id

        copy_instance_id()
    except ImportError:
        _fallback_copy_instance_id()


def dcc_mcp_show_server_info() -> None:
    """Show DCC Buddy server information."""
    try:
        from dcc_mcp_zbrush._menu import show_server_info

        show_server_info()
    except ImportError:
        _fallback_server_info()


def dcc_mcp_show_about() -> None:
    """Show About DCC Buddy dialog."""
    try:
        from dcc_mcp_zbrush._menu import show_about

        show_about()
    except ImportError:
        _fallback_about()


def _qt_widgets_modules() -> Iterator[Any]:
    for binding in ("PySide2", "PySide6"):
        try:
            yield importlib.import_module(f"{binding}.QtWidgets")
        except Exception:
            continue


def _show_message(title: str, message: str) -> None:
    try:
        _import_zbc().message_ok(message, title)
        return
    except Exception:
        pass
    for widgets in _qt_widgets_modules():
        try:
            widgets.QMessageBox.information(None, title, message)
            return
        except Exception:
            continue
    print(f"[dcc-mcp-zbrush] {title}\n{message}")  # noqa: T201


# ── fallback implementations when dcc-mcp-zbrush is not importable ────────


def _fallback_copy_instance_id() -> None:
    """Fail closed when the external sidecar identity is unavailable."""
    _show_message(
        "DCC Buddy — Copy Instance ID",
        "Instance ID is owned by the external MCP server and is unavailable "
        "inside this standalone plugin. Run `dcc-mcp-cli list` from a terminal.",
    )


def _fallback_server_info() -> None:
    """Fallback: show server info using available tools."""
    import sys

    gateway_port = os.environ.get("DCC_MCP_GATEWAY_PORT", "9765")

    try:
        import zbrush.commands as zbc  # noqa: PLC0415

        zb_version, zb_edition = _read_sdk_version(zbc)
        edition_label = {0: "Demo", 1: "Beta", 2: "Full"}.get(zb_edition, "Unknown")
        zb_display = f"{zb_version} ({edition_label} edition)"
    except Exception:
        zb_display = "unknown"

    msg = (
        "Instance UUID: unavailable in standalone plugin\n"
        f"DCC: ZBrush {zb_display}\n"
        f"ZBrush PID: {os.getpid()}\n"
        f"Gateway Port: {gateway_port}\n"
        f"Python: {sys.version.split()[0]}\n\n"
        "Run `dcc-mcp-cli list` for the external server identity and URL."
    )
    _show_message("DCC Buddy — Server Info", msg)


def _fallback_about() -> None:
    """Fallback: show about dialog."""
    msg = "DCC Buddy for ZBrush\ndcc-mcp-zbrush\nhttps://github.com/dcc-mcp/dcc-mcp-zbrush"
    _show_message("About DCC Buddy", msg)


def _on_copy_instance_id(_sender: str) -> None:
    dcc_mcp_copy_instance_id()


def _on_show_server_info(_sender: str) -> None:
    dcc_mcp_show_server_info()


def _on_show_about(_sender: str) -> None:
    dcc_mcp_show_about()


def _install_menu(zbc: Any = None) -> bool:
    """Install the top-level DCC Buddy palette before entering the host pump."""
    zbc = zbc or _import_zbc()
    if not zbc.exists("DCC Buddy") and not zbc.add_palette("DCC Buddy", docking_bar=1):
        return False
    actions = (
        ("Copy Instance ID", "Copy the DCC Buddy instance UUID to the clipboard.", _on_copy_instance_id),
        ("Server Info", "Show DCC Buddy server and runtime information.", _on_show_server_info),
        ("About DCC Buddy", "Show adapter and ZBrush version information.", _on_show_about),
    )
    for label, info, callback in actions:
        item_path = f"DCC Buddy:{label}"
        if not zbc.exists(item_path) and not zbc.add_button(item_path, info, callback):
            return False
    return True


_BRIDGE_BOOTSTRAP = bootstrap_bridge()
