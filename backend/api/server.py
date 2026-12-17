"""
PowerTopo AI — Local HTTP API & Static Frontend Server (Zero third-party web deps).

Run via:
  python app.py
Opens interactive workbench at http://127.0.0.1:8765
"""

from __future__ import annotations

import json
import mimetypes
import os
import re
import shutil
import subprocess
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional

from backend.agent_harness.harness import PROVIDER_PRESETS, PowerTopoAgentHarness
from backend.power_engine.engine import (
    compute_node_energization,
    run_consistency_checks,
    simulate_fault,
    trace_upstream,
)
from backend.state_store.store import DualLayerTopologyStore
from backend.topology_extractor.extractor import extract_project_c_raw_topology

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
DATA_DIR = os.path.join(ROOT_DIR, "data")
MANIFEST_DIR = os.path.join(DATA_DIR, "manifests")
RENDER_DIR = os.path.join(DATA_DIR, "renders")
TOPO_DIR = os.path.join(DATA_DIR, "topology")
PATCH_DIR = os.path.join(DATA_DIR, "patches")
UPLOAD_DIR = os.path.join(DATA_DIR, "uploads")
TEXT_INDEX_PATH = os.path.join(DATA_DIR, "cad_text_index.json")
FRONTEND_DIR = os.path.join(ROOT_DIR, "frontend")

BUILTIN_PROJECTS = ("project-c", "project-b", "project-a")
STORE = DualLayerTopologyStore(TOPO_DIR, PATCH_DIR)
HARNESS = PowerTopoAgentHarness(DATA_DIR, STORE)


def _find_dwg2dxf() -> Optional[str]:
    env_bin = os.environ.get("DWG2DXF_PATH", "").strip()
    if env_bin and os.path.isfile(env_bin):
        return env_bin
    on_path = shutil.which("dwg2dxf")
    if on_path:
        return on_path
    candidates = [
        os.path.join(ROOT_DIR, "tools", "libredwg", "dwg2dxf.exe"),
        os.path.join(ROOT_DIR, "tools", "libredwg", "dwg2dxf"),
        r"C:\Users\ikun\.gemini\antigravity\brain\88974532-9950-4aec-899c-eb328b9f82f6\scratch\libredwg\dwg2dxf.exe",
    ]
    for c in candidates:
        if os.path.isfile(c):
            return c
    return None


def _slugify_project_id(filename: str) -> str:
    stem = os.path.splitext(os.path.basename(filename))[0]
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", stem).strip("-").lower()[:24] or "cad"
    ts = time.strftime("%H%M%S")
    return f"import-{slug}-{ts}"


def _json_response(handler: BaseHTTPRequestHandler, payload: Any, status: int = 200) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(body)


def _read_json_body(handler: BaseHTTPRequestHandler) -> Dict[str, Any]:
    length = int(handler.headers.get("Content-Length", "0"))
    if length <= 0:
        return {}
    raw = handler.rfile.read(length)
    return json.loads(raw.decode("utf-8"))


def _build_topology_bundle(project_id: str) -> Dict[str, Any]:
    eff = STORE.get_effective_topology(project_id)
    energization = compute_node_energization(eff)
    consistency = run_consistency_checks(eff)
    return {
        "project_id": project_id,
        "topology": eff,
        "energization": energization,
        "consistency": consistency,
    }


class PowerTopoHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        # Clean concise logging
        print(f"[HTTP] {self.address_string()} - {format % args}")

    def _serve_file(self, abs_path: str) -> None:
        if not os.path.isfile(abs_path):
            self.send_error(404, "File not found")
            return
        ctype, _ = mimetypes.guess_type(abs_path)
        if not ctype:
            ctype = "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        with open(abs_path, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(parsed.path)
        qs = urllib.parse.parse_qs(parsed.query)

        # Static frontend & CAD renders
        if path == "/" or path == "/index.html":
            self._serve_file(os.path.join(FRONTEND_DIR, "index.html"))
            return
        if path.startswith("/renders/"):
            rel = path[len("/renders/"):].lstrip("/\\")
            target = os.path.abspath(os.path.join(RENDER_DIR, rel))
            if target.startswith(os.path.abspath(RENDER_DIR)):
                self._serve_file(target)
                return
            self.send_error(403)
            return
        if path.startswith("/assets/"):
            rel = path[len("/assets/"):].lstrip("/\\")
            target = os.path.abspath(os.path.join(FRONTEND_DIR, rel))
            if target.startswith(os.path.abspath(FRONTEND_DIR)):
                self._serve_file(target)
                return
            self.send_error(403)
            return

        # API routes
        try:
            if path == "/api/projects":
                items = []
                seen = set()
                # Built-in 3 real samples first, then any newly imported CAD projects (newest first)
                extra_files = []
                if os.path.isdir(MANIFEST_DIR):
                    for fn in os.listdir(MANIFEST_DIR):
                        if fn.endswith(".json"):
                            pid_c = fn[:-5]
                            if pid_c not in BUILTIN_PROJECTS:
                                extra_files.append((os.path.getmtime(os.path.join(MANIFEST_DIR, fn)), pid_c))
                extra_files.sort(reverse=True)
                ordered_pids = list(BUILTIN_PROJECTS) + [p for _, p in extra_files]
                for pid in ordered_pids:
                    if pid in seen:
                        continue
                    seen.add(pid)
                    mp = os.path.join(MANIFEST_DIR, f"{pid}.json")
                    if os.path.exists(mp):
                        with open(mp, "r", encoding="utf-8") as mf:
                            m = json.load(mf)
                        items.append({
                            "project_id": m["project_id"],
                            "project_label": m["project_label"],
                            "source_file": m["source_file"],
                            "stats": m["stats"],
                            "has_deep_topology": os.path.exists(os.path.join(TOPO_DIR, f"{pid}_raw.json")),
                            "is_custom": pid not in BUILTIN_PROJECTS,
                        })
                _json_response(self, {"projects": items, "supports_dwg": _find_dwg2dxf() is not None})
                return

            if path.startswith("/api/projects/") and path.endswith("/manifest"):
                pid = path.split("/")[3]
                mp = os.path.join(MANIFEST_DIR, f"{pid}.json")
                if not os.path.exists(mp):
                    _json_response(self, {"error": f"Manifest not found for {pid}"}, 404)
                    return
                _json_response(self, json.load(open(mp, "r", encoding="utf-8")))
                return

            if path.startswith("/api/topology/"):
                parts = path.strip("/").split("/")
                pid = parts[2]
                if len(parts) == 3:
                    _json_response(self, _build_topology_bundle(pid))
                    return
                if len(parts) == 4 and parts[3] == "trace":
                    anchor = qs.get("anchor", [""])[0]
                    eff = STORE.get_effective_topology(pid)
                    res = trace_upstream(eff, anchor)
                    _json_response(self, res)
                    return

            if path == "/api/agent/presets":
                _json_response(
                    self,
                    {
                        "providers": PROVIDER_PRESETS,
                        "default_provider": "gemini",
                        "default_model": PROVIDER_PRESETS["gemini"]["default_model"],
                        "has_env_gemini_key": bool(os.environ.get("GEMINI_API_KEY", "").strip()),
                    },
                )
                return

            _json_response(self, {"error": f"Route not found: {path}"}, 404)
        except Exception as exc:
            _json_response(self, {"error": str(exc)}, 500)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(parsed.path)
        qs = urllib.parse.parse_qs(parsed.query)
        try:
            # Module 1: Live New CAD File Import (raw binary upload of .dxf or .dwg)
            if path == "/api/projects/import":
                length = int(self.headers.get("Content-Length", "0"))
                if length <= 0:
                    _json_response(self, {"error": "上传的文件为空，请选择有效的 .dxf 或 .dwg 图纸文件。"}, 400)
                    return
                if length > 80 * 1024 * 1024:
                    _json_response(self, {"error": "单次上传文件超过 80MB 上限，请先拆分或压缩后重试。"}, 413)
                    return

                filename = os.path.basename((qs.get("filename", ["uploaded.dxf"])[0] or "uploaded.dxf").strip())
                ext = os.path.splitext(filename)[1].lower()
                if ext not in (".dxf", ".dwg"):
                    _json_response(self, {"error": f"暂不支持 {ext or '未知'} 格式，请上传 AutoCAD .dxf 或 .dwg 文件。"}, 400)
                    return

                raw_bytes = self.rfile.read(length)
                pid = _slugify_project_id(filename)
                custom_label = (qs.get("label", [""])[0] or "").strip() or f"新导入项目：{os.path.splitext(filename)[0]}"
                proj_up_dir = os.path.join(UPLOAD_DIR, pid)
                os.makedirs(proj_up_dir, exist_ok=True)
                saved_path = os.path.join(proj_up_dir, f"source{ext}")
                with open(saved_path, "wb") as wf:
                    wf.write(raw_bytes)

                t0 = time.time()
                dxf_path = saved_path
                if ext == ".dwg":
                    dwg_bin = _find_dwg2dxf()
                    if not dwg_bin:
                        shutil.rmtree(proj_up_dir, ignore_errors=True)
                        _json_response(
                            self,
                            {"error": "本机未检测到 LibreDWG (dwg2dxf) 转换器，暂无法直接解包 .dwg；请先用 CAD 另存为 .dxf 后直接拖入，或安装 dwg2dxf 并加入 PATH。"},
                            400,
                        )
                        return
                    dxf_path = os.path.join(proj_up_dir, "converted.dxf")
                    proc = subprocess.run(
                        [dwg_bin, "-o", dxf_path, saved_path],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=120,
                    )
                    if not os.path.exists(dxf_path) or os.path.getsize(dxf_path) < 100:
                        shutil.rmtree(proj_up_dir, ignore_errors=True)
                        _json_response(self, {"error": f"DWG 转 DXF 失败（exit={proc.returncode}）：{(proc.stderr or proc.stdout)[:240]}"}, 400)
                        return

                try:
                    from backend.cad_ingestion.splitter import ingest_project
                except ImportError as ie:
                    _json_response(self, {"error": f"缺少 CAD 解析依赖（ezdxf / matplotlib / Pillow），请先运行 pip install -r requirements.txt：{ie}"}, 500)
                    return

                manifest = ingest_project(
                    project_id=pid,
                    project_label=custom_label,
                    dxf_path=dxf_path,
                    out_manifest_dir=MANIFEST_DIR,
                    out_render_dir=RENDER_DIR,
                    render_first_n_sld=3,
                    text_index_path=TEXT_INDEX_PATH,
                )
                # Preserve original uploaded filename in manifest metadata
                manifest["source_file"] = filename
                with open(os.path.join(MANIFEST_DIR, f"{pid}.json"), "w", encoding="utf-8") as mf:
                    json.dump(manifest, mf, ensure_ascii=False, indent=2)
                HARNESS._text_index_cache = None

                _json_response(
                    self,
                    {
                        "project_id": pid,
                        "elapsed_sec": round(time.time() - t0, 2),
                        "manifest": manifest,
                    },
                )
                return

            body = _read_json_body(self)

            # Module 1: human review / approve / toggle sheet selection
            if path.startswith("/api/projects/") and "/sheets/" in path and path.endswith("/review"):
                parts = path.strip("/").split("/")
                pid, sheet_id = parts[2], parts[4]
                mp = os.path.join(MANIFEST_DIR, f"{pid}.json")
                manifest = json.load(open(mp, "r", encoding="utf-8"))
                updated = None
                for sh in manifest["sheets"]:
                    if sh["sheet_id"] == sheet_id:
                        if "selected_for_topology" in body:
                            sh["selected_for_topology"] = bool(body["selected_for_topology"])
                        if "human_review_status" in body:
                            sh["human_review_status"] = body["human_review_status"]
                        if "title" in body and body["title"].strip():
                            sh["title"] = body["title"].strip()
                        updated = sh
                        break
                manifest["stats"]["power_sld_count"] = sum(1 for s in manifest["sheets"] if s["selected_for_topology"])
                manifest["stats"]["filtered_out_count"] = sum(1 for s in manifest["sheets"] if not s["selected_for_topology"])
                with open(mp, "w", encoding="utf-8") as f:
                    json.dump(manifest, f, ensure_ascii=False, indent=2)
                _json_response(self, {"updated": updated, "stats": manifest["stats"]})
                return

            if path.startswith("/api/topology/"):
                parts = path.strip("/").split("/")
                pid = parts[2]
                action = parts[3] if len(parts) > 3 else ""

                if action == "simulate":
                    eff = STORE.get_effective_topology(pid)
                    res = simulate_fault(
                        eff,
                        open_switches=body.get("open_switches", []),
                        failed_nodes=body.get("failed_nodes", []),
                        closed_switches=body.get("closed_switches", []),
                    )
                    _json_response(self, res)
                    return

                if action == "patches":
                    patch = STORE.add_patch(
                        project_id=pid,
                        op=body["op"],
                        target_anchor=body["target_anchor"],
                        payload=body.get("payload", {}),
                        operator=body.get("operator", "engineer"),
                        note=body.get("note", ""),
                    )
                    bundle = _build_topology_bundle(pid)
                    bundle["created_patch"] = patch
                    _json_response(self, bundle)
                    return

                if action == "reparse":
                    # Re-extract raw topology from scratch & replay persistent human patches!
                    raw = extract_project_c_raw_topology(MANIFEST_DIR)
                    STORE.save_raw(pid, raw)
                    bundle = _build_topology_bundle(pid)
                    bundle["reparse_notice"] = (
                        f"已重新执行底层 CAD 拓扑解析（快照时间：{raw['meta'].get('last_parsed_at', '')}），"
                        f"成功自动重放并保留 {bundle['topology']['patch_summary']['applied_count']} 条人工修正补丁"
                        f"（冲突 {bundle['topology']['patch_summary']['conflict_count']} 条）。"
                    )
                    _json_response(self, bundle)
                    return

                if action == "reset-patches":
                    cleared = STORE.clear_patches(pid)
                    bundle = _build_topology_bundle(pid)
                    bundle["cleared_count"] = cleared
                    _json_response(self, bundle)
                    return

            if path == "/api/agent/offline-replay":
                result = HARNESS.run_offline_replay()
                _json_response(self, result)
                return

            if path == "/api/agent/run":
                prompt = (body.get("prompt") or "").strip()
                if not prompt:
                    _json_response(self, {"error": "请先输入您想让 AI 排查的问题。"}, 400)
                    return
                try:
                    result = HARNESS.run_live(
                        user_prompt=prompt,
                        provider=body.get("provider", "gemini"),
                        model=body.get("model", "gemini-4-hydrogen"),
                        api_key=body.get("api_key", ""),
                        base_url=body.get("base_url", ""),
                        max_turns=int(body.get("max_turns", 6)),
                    )
                    _json_response(self, result)
                except ValueError as ve:
                    _json_response(self, {"error": str(ve)}, 400)
                return

            _json_response(self, {"error": f"POST route not found: {path}"}, 404)
        except Exception as exc:
            _json_response(self, {"error": str(exc)}, 500)

    def do_DELETE(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(parsed.path)
        try:
            if path.startswith("/api/projects/"):
                parts = path.strip("/").split("/")
                if len(parts) == 3:
                    pid = parts[2]
                    if pid in BUILTIN_PROJECTS:
                        _json_response(self, {"error": "内置示例项目不可删除。"}, 400)
                        return
                    mp = os.path.join(MANIFEST_DIR, f"{pid}.json")
                    if os.path.exists(mp):
                        os.remove(mp)
                    shutil.rmtree(os.path.join(RENDER_DIR, pid), ignore_errors=True)
                    shutil.rmtree(os.path.join(UPLOAD_DIR, pid), ignore_errors=True)
                    if os.path.exists(TEXT_INDEX_PATH):
                        with open(TEXT_INDEX_PATH, "r", encoding="utf-8") as tf:
                            idx_data = json.load(tf)
                        if pid in idx_data:
                            del idx_data[pid]
                            with open(TEXT_INDEX_PATH, "w", encoding="utf-8") as tf:
                                json.dump(idx_data, tf, ensure_ascii=False)
                        HARNESS._text_index_cache = None
                    _json_response(self, {"deleted": pid})
                    return

            if path.startswith("/api/topology/") and "/patches/" in path:
                parts = path.strip("/").split("/")
                pid, patch_id = parts[2], parts[4]
                STORE.delete_patch(pid, patch_id)
                _json_response(self, _build_topology_bundle(pid))
                return
            _json_response(self, {"error": f"DELETE route not found: {path}"}, 404)
        except Exception as exc:
            _json_response(self, {"error": str(exc)}, 500)


def run_server(host: str = "127.0.0.1", port: int = 8765) -> None:
    # Ensure initial raw topology exists
    if not os.path.exists(os.path.join(TOPO_DIR, "project-c_raw.json")):
        raw = extract_project_c_raw_topology(MANIFEST_DIR)
        STORE.save_raw("project-c", raw)

    httpd = ThreadingHTTPServer((host, port), PowerTopoHandler)
    print(f"PowerTopo AI Workbench running at http://{host}:{port}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down PowerTopo AI server.")
        httpd.server_close()
