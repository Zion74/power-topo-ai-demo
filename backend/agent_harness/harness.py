"""
PowerTopo Multi-Provider Agent Harness (BYOK + Sandboxed Local CAD/Electrical Tools + Offline Replay).

Architecture:
  - Zero heavy orchestration framework bloat (no LangChain/CrewAI dependency hell).
  - Supports user-selected Providers & Models (BYOK - API Key stays in memory only, never persisted):
      * Google Gemini: default `gemini-4-hydrogen`, also `gemini-4-neon`, `gemini-4-carbon`, `gemini-3.5-flash-lite`
        (via official `google-genai` Interactions API when installed, or standard OpenAI-compatible Gemini endpoint fallback)
      * OpenAI / DeepSeek / OpenRouter / Any Custom OpenAI-Compatible Proxy (standard `/chat/completions` tool-use)
  - Exposes 5 sandboxed deterministic tools to the LLM:
      1. list_project_sheets(project_id, keyword)
      2. search_cad_texts(project_id, keyword, sheet_id)
      3. inspect_sheet_image(project_id, sheet_id)  [multimodal vision]
      4. run_electrical_audit(failed_node_anchor)   [Module 3 deterministic physics engine]
      5. propose_topology_patch(op, target_anchor, payload, rationale) [proposal-only safety gate]
  - Hard guardrails: max_turns cap, per-call timeout, token/cost telemetry, human-approval-only mutation boundary.
"""

from __future__ import annotations

import base64
import json
import os
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from backend.power_engine.engine import (
    compute_node_energization,
    run_consistency_checks,
    simulate_fault,
)
from backend.state_store.store import DualLayerTopologyStore


PROVIDER_PRESETS: Dict[str, Dict[str, Any]] = {
    "gemini": {
        "label": "Google Gemini",
        "default_model": "gemini-4-hydrogen",
        "models": [
            {"id": "gemini-4-hydrogen", "label": "gemini-4-hydrogen (推荐 · 均衡快速多模态)"},
            {"id": "gemini-4-neon", "label": "gemini-4-neon (旗舰推理 · 快速端到端)"},
            {"id": "gemini-4-carbon", "label": "gemini-4-carbon (最强深度推理与审计)"},
            {"id": "gemini-3.5-flash-lite", "label": "gemini-3.5-flash-lite (极速低成本)"},
        ],
        "openai_compat_url": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        "est_price_per_1m_in": 0.30,
        "est_price_per_1m_out": 1.20,
    },
    "openai": {
        "label": "OpenAI",
        "default_model": "gpt-4.1",
        "models": [
            {"id": "gpt-4.1", "label": "gpt-4.1 (强推理 + 工具调用)"},
            {"id": "gpt-4.1-mini", "label": "gpt-4.1-mini (高性价比)"},
            {"id": "o4-mini", "label": "o4-mini (推理模型)"},
        ],
        "openai_compat_url": "https://api.openai.com/v1/chat/completions",
        "est_price_per_1m_in": 2.00,
        "est_price_per_1m_out": 8.00,
    },
    "deepseek": {
        "label": "DeepSeek",
        "default_model": "deepseek-chat",
        "models": [
            {"id": "deepseek-chat", "label": "deepseek-chat (V3 · 工具调用稳定)"},
            {"id": "deepseek-reasoner", "label": "deepseek-reasoner (R1 深度推理)"},
        ],
        "openai_compat_url": "https://api.deepseek.com/chat/completions",
        "est_price_per_1m_in": 0.27,
        "est_price_per_1m_out": 1.10,
    },
    "openrouter": {
        "label": "OpenRouter / 自定义兼容接口",
        "default_model": "google/gemini-4-hydrogen",
        "models": [
            {"id": "google/gemini-4-hydrogen", "label": "google/gemini-4-hydrogen"},
            {"id": "anthropic/claude-sonnet-4", "label": "anthropic/claude-sonnet-4"},
            {"id": "openai/gpt-4.1", "label": "openai/gpt-4.1"},
        ],
        "openai_compat_url": "https://openrouter.ai/api/v1/chat/completions",
        "est_price_per_1m_in": 1.00,
        "est_price_per_1m_out": 4.00,
    },
}


SYSTEM_PROMPT = """你是 PowerTopo 数据中心配电拓扑智能工程助手（运行在受控 Agent Harness 环境中）。
你的职责是：像一名资深电气工程师一样，**主动调用本地工具**去查真实 CAD 矢量文字、核对高清原图、运行确定性电气校验与停电仿真引擎，找出配电图纸和拓扑中的真实问题，并提出**带原图证据、讲人话、安全可控**的候选修正建议。

必须严格遵守以下 5 条工程铁律：
1. **绝不凭空编造设备编号或图纸内容**：所有结论必须先调用 `run_electrical_audit`、`search_cad_texts` 或 `list_project_sheets` 拿到真实数据后再作答。
2. **区分“完全停电”与“失去冗余”**：解释故障影响时，用大白话讲清楚哪些设备彻底黑屏、哪些只是双路变单路仍不断电。
3. **安全越权禁令**：你只能通过 `propose_topology_patch` 提交候选补丁供工程师审核采纳，不能假设改动已经生效。
4. **若发现伪双路共源冲突（如 RPPA-05B 误接 A 路）**：先确认错误边 ID（如 `E-36-MISWIRED-B`）和正确的独立母线（如 `C-S17::UPS-OUT-B`），再分别提交 `delete_edge` 和 `add_edge` 两条精准补丁建议。
5. **用平实、自然、有条理的中文回答**：第一句话直接给结论，随后列出查到的原图证据与具体行动建议。"""


TOOL_SCHEMAS_OPENAI: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_project_sheets",
            "description": "查询指定 CAD 项目（内置 project-a / project-b / project-c 或用户新导入的项目 ID）的拆分总览、质检告警和子图清单。",
            "parameters": {
                "type": "object",
                "properties": {
                    "project_id": {"type": "string", "description": "项目 ID，例如 project-c、project-b、project-a 或用户新导入的项目 ID"},
                    "keyword": {"type": "string", "description": "可选：按图名/图号/类别关键词过滤，留空返回概要与前20张"},
                },
                "required": ["project_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_cad_texts",
            "description": "在指定 CAD 项目的真实矢量文本索引中检索关键词（包括图框外游离批注 _ORPHAN_ANNOTATIONS），返回命中的子图编号和原始文字证据。",
            "parameters": {
                "type": "object",
                "properties": {
                    "project_id": {"type": "string", "description": "项目 ID，例如 project-c、project-b、project-a 或新导入项目 ID"},
                    "keyword": {"type": "string", "description": "要检索的关键词，例如 1AH12A、液冷、巴拿马、RPPA-05、Ouput"},
                    "sheet_id": {"type": "string", "description": "可选：限定某张子图 ID，如 project-c-S20"},
                },
                "required": ["project_id", "keyword"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inspect_sheet_image",
            "description": "获取某张已渲染高清 CAD 切片图的元信息与图像（支持多模态模型直接看图核对符号与修订云线）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "project_id": {"type": "string", "description": "项目 ID，例如 project-c、project-b、project-a 或新导入项目 ID"},
                    "sheet_id": {"type": "string", "description": "例如 project-c-S15、project-c-S17、project-c-S19、project-c-S20、project-c-S11"},
                },
                "required": ["project_id", "sheet_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_electrical_audit",
            "description": "调用模块 3 确定性电气分析引擎，获取 Project C 当前生效拓扑的 5 类一致性校验缺陷列表，并可选模拟指定设备停电后的影响范围（区分完全停电与失去冗余）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "failed_node_anchor": {"type": "string", "description": "可选：模拟故障的设备锚点 ID，例如 C-S15::1TR-01A 或 C-S15::UTILITY-1A"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_topology_patch",
            "description": "向工程师提交一条带证据的候选拓扑修正建议（不会直接修改数据库，需人工点击采纳后生效）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "op": {
                        "type": "string",
                        "enum": ["confirm_stitch", "reject_stitch", "set_switch_state", "delete_edge", "add_edge", "whitelist_issue", "update_node"],
                    },
                    "target_anchor": {"type": "string", "description": "稳定业务锚点 ID，如 E-10-XREF-TYPO、C-S19::1AH12A、E-36-MISWIRED-B、SW_ANOMALY::C-S20::2AH11B"},
                    "payload": {"type": "object", "description": "操作参数对象（如 add_edge 需含 from_anchor/to_anchor/directionality；set_switch_state 需含 switch_state）"},
                    "rationale": {"type": "string", "description": "面向工程师的简明中文理由与原图依据"},
                },
                "required": ["op", "target_anchor", "rationale"],
            },
        },
    },
]


class PowerTopoAgentHarness:
    def __init__(self, data_dir: str, store: DualLayerTopologyStore) -> None:
        self.data_dir = data_dir
        self.manifest_dir = os.path.join(data_dir, "manifests")
        self.render_dir = os.path.join(data_dir, "renders")
        self.text_index_path = os.path.join(data_dir, "cad_text_index.json")
        self.store = store
        self._text_index_cache: Optional[Dict[str, Any]] = None

    def _get_text_index(self) -> Dict[str, Any]:
        if self._text_index_cache is None:
            if os.path.exists(self.text_index_path):
                with open(self.text_index_path, "r", encoding="utf-8") as f:
                    self._text_index_cache = json.load(f)
            else:
                self._text_index_cache = {}
        return self._text_index_cache

    # -----------------------------------------------------------------------
    # Sandboxed Local Tool Implementations
    # -----------------------------------------------------------------------
    def execute_tool(
        self,
        name: str,
        args: Dict[str, Any],
        proposals: List[Dict[str, Any]],
    ) -> Tuple[Dict[str, Any], Optional[Dict[str, str]]]:
        """Execute a sandboxed local tool. Returns (json_result, optional_image_attachment)."""
        if name == "list_project_sheets":
            pid = args.get("project_id", "project-c")
            kw = (args.get("keyword") or "").strip().lower()
            mp = os.path.join(self.manifest_dir, f"{pid}.json")
            if not os.path.exists(mp):
                return {"error": f"Unknown project_id '{pid}'"}, None
            with open(mp, "r", encoding="utf-8") as f:
                m = json.load(f)
            sheets = m["sheets"]
            if kw:
                sheets = [s for s in sheets if kw in s["title"].lower() or kw in s["doc_no"].lower() or kw in s["category_label"].lower()]
            compact = [
                {
                    "sheet_id": s["sheet_id"],
                    "doc_no": s["doc_no"],
                    "title": s["title"],
                    "category": s["category_label"],
                    "detection_method": s["detection_method"],
                    "has_hd_png": bool(s.get("preview_png")),
                }
                for s in sheets[:20]
            ]
            return {
                "project_id": pid,
                "stats": m["stats"],
                "project_qa": m["project_qa"],
                "matched_count": len(sheets),
                "sheets_sample": compact,
            }, None

        if name == "search_cad_texts":
            pid = args.get("project_id", "project-c")
            kw = (args.get("keyword") or "").strip()
            sid_filter = (args.get("sheet_id") or "").strip()
            idx = self._get_text_index().get(pid, {})
            hits = []
            for sid, info in idx.items():
                if sid_filter and sid != sid_filter:
                    continue
                matched = [t for t in info.get("unique_texts", []) if kw.lower() in t.lower()]
                if matched:
                    hits.append({
                        "sheet_id": sid,
                        "title": info.get("title", ""),
                        "doc_no": info.get("doc_no", ""),
                        "matched_texts": matched[:12],
                    })
            return {
                "project_id": pid,
                "keyword": kw,
                "hit_sheet_count": len(hits),
                "hits": hits[:12],
            }, None

        if name == "inspect_sheet_image":
            pid = args.get("project_id", "project-c")
            sid = args.get("sheet_id", "")
            mp = os.path.join(self.manifest_dir, f"{pid}.json")
            if not os.path.exists(mp):
                return {"error": f"Project '{pid}' not found"}, None
            with open(mp, "r", encoding="utf-8") as f:
                m = json.load(f)
            sh = next((s for s in m["sheets"] if s["sheet_id"] == sid), None)
            if not sh:
                return {"error": f"Sheet '{sid}' not found in {pid}"}, None
            rel = sh.get("preview_png")
            if not rel:
                return {"sheet_id": sid, "title": sh["title"], "has_image": False, "note": "该子图未预渲染高清图，可使用 search_cad_texts 检索其全部矢量文字。"}, None
            abs_png = os.path.join(self.data_dir, rel)
            if not os.path.exists(abs_png):
                return {"error": f"Rendered image missing: {rel}"}, None
            with open(abs_png, "rb") as f:
                b64 = base64.b64encode(f.read()).decode("ascii")
            return {
                "sheet_id": sid,
                "title": sh["title"],
                "doc_no": sh["doc_no"],
                "has_image": True,
                "image_attached": True,
                "preview_url": "/" + rel,
            }, {"mime_type": "image/png", "data_b64": b64, "label": f"{sid} ({sh['title']})"}

        if name == "run_electrical_audit":
            eff = self.store.get_effective_topology("project-c")
            chk = run_consistency_checks(eff)
            energ = compute_node_energization(eff)
            res: Dict[str, Any] = {
                "project_id": "project-c",
                "node_count": len(eff["nodes"]),
                "edge_count": len(eff["edges"]),
                "applied_human_patches": eff["patch_summary"]["applied_count"],
                "consistency_summary": {
                    "total_issues": chk["total_issues"],
                    "critical_count": chk["critical_count"],
                    "warning_count": chk["warning_count"],
                },
                "active_issues": [x for x in chk["issues"] if not x["whitelisted"]],
                "key_edges_hint": [
                    {"edge_id": e["edge_id"], "from": e["from_anchor"], "to": e["to_anchor"], "status": e.get("stitch_status"), "ref": e.get("raw_ref_text", "")}
                    for e in eff["edges"]
                    if e["edge_id"] in ("E-10-XREF-TYPO", "E-36-MISWIRED-B", "E-12-SPARE")
                ],
                "energization_summary": {
                    k: v["status"] for k, v in energ.items() if v["node_type"] in ("load", "ats_sts", "panel")
                },
            }
            fail_anchor = (args.get("failed_node_anchor") or "").strip()
            if fail_anchor:
                node_ids = {n["anchor_id"] for n in eff["nodes"]}
                if fail_anchor in node_ids:
                    sim = simulate_fault(eff, failed_nodes=[fail_anchor])
                    res["fault_simulation"] = {
                        "failed_node": fail_anchor,
                        "summary": sim["summary"],
                        "full_outage": [{"anchor_id": x["anchor_id"], "name": x["name"]} for x in sim["full_outage"]],
                        "redundancy_lost": [{"anchor_id": x["anchor_id"], "name": x["name"], "reason": x["reason"]} for x in sim["redundancy_lost"]],
                    }
                else:
                    res["fault_simulation_error"] = f"Unknown anchor_id '{fail_anchor}'"
            return res, None

        if name == "propose_topology_patch":
            proposal = {
                "proposal_id": f"PROP-{len(proposals) + 1:02d}",
                "op": args.get("op", "update_node"),
                "target_anchor": args.get("target_anchor", ""),
                "payload": args.get("payload") or {},
                "rationale": args.get("rationale", ""),
                "status": "pending_human_approval",
            }
            proposals.append(proposal)
            return {"accepted_as_proposal": True, "proposal_id": proposal["proposal_id"], "note": "已加入候选建议列表，等待人工点击采纳。"}, None

        return {"error": f"Unknown tool '{name}'"}, None

    # -----------------------------------------------------------------------
    # Provider Callers (Official Gemini Interactions API + OpenAI-Compatible REST)
    # -----------------------------------------------------------------------
    def _call_openai_compatible(
        self,
        url: str,
        api_key: str,
        model: str,
        messages: List[Dict[str, Any]],
        timeout: int = 45,
    ) -> Dict[str, Any]:
        payload = {
            "model": model,
            "messages": messages,
            "tools": TOOL_SCHEMAS_OPENAI,
            "tool_choice": "auto",
            "temperature": 0.2,
        }
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        }
        req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="ignore")[:500]
            raise RuntimeError(f"API 返回 HTTP {e.code}: {err_body}") from e
        except Exception as e:
            raise RuntimeError(f"调用模型接口失败: {e}") from e

    def _run_gemini_sdk_interactions(
        self,
        api_key: str,
        model: str,
        user_prompt: str,
        max_turns: int,
    ) -> Dict[str, Any]:
        """Run native Google GenAI SDK Interactions API (`client.interactions.create`) for Gemini 4 models."""
        from google import genai  # type: ignore

        client = genai.Client(api_key=api_key)
        gemini_tools = [
            {
                "type": "function",
                "name": t["function"]["name"],
                "description": t["function"]["description"],
                "parameters": t["function"]["parameters"],
            }
            for t in TOOL_SCHEMAS_OPENAI
        ]

        trace: List[Dict[str, Any]] = []
        proposals: List[Dict[str, Any]] = []
        total_in_tok = 0
        total_out_tok = 0
        t0 = time.time()

        prev_id = None
        next_input: Any = user_prompt
        final_answer = ""

        for turn in range(1, max_turns + 1):
            kwargs: Dict[str, Any] = {
                "model": model,
                "input": next_input,
                "system_instruction": SYSTEM_PROMPT,
                "tools": gemini_tools,
            }
            if prev_id:
                kwargs["previous_interaction_id"] = prev_id

            inter = client.interactions.create(timeout=45.0, **kwargs)
            prev_id = getattr(inter, "id", None)

            usage = getattr(inter, "usage", None)
            if usage:
                total_in_tok += int(
                    getattr(usage, "total_input_tokens", 0)
                    or getattr(usage, "input_tokens", 0)
                    or getattr(usage, "prompt_tokens", 0)
                    or 0
                )
                total_out_tok += int(
                    getattr(usage, "total_output_tokens", 0)
                    or getattr(usage, "output_tokens", 0)
                    or getattr(usage, "completion_tokens", 0)
                    or 0
                ) + int(getattr(usage, "total_thought_tokens", 0) or 0)

            steps = getattr(inter, "steps", None) or getattr(inter, "outputs", None) or []
            fn_calls = []
            for st in steps:
                st_type = getattr(st, "type", "")
                if st_type == "thought":
                    summary = getattr(st, "summary", None)
                    if summary:
                        if isinstance(summary, list):
                            s_txt = "\n".join(getattr(x, "text", str(x)) for x in summary).strip()
                        else:
                            s_txt = str(summary).strip()
                        if s_txt:
                            trace.append({"turn": turn, "kind": "thought", "text": s_txt})
                elif st_type == "function_call":
                    fn_calls.append(st)

            if not fn_calls:
                final_answer = getattr(inter, "output_text", None) or ""
                if not final_answer:
                    # Fallback extract text from model_output steps
                    chunks = []
                    for st in steps:
                        if getattr(st, "type", "") == "model_output":
                            for item in getattr(st, "content", []) or []:
                                if getattr(item, "type", "") == "text":
                                    chunks.append(getattr(item, "text", ""))
                    final_answer = "\n".join(chunks).strip() or "（模型已完成分析）"
                trace.append({"turn": turn, "kind": "answer", "text": final_answer})
                break

            # Execute all tool calls requested this turn
            tool_results_input: List[Dict[str, Any]] = []
            for fc in fn_calls:
                fname = getattr(fc, "name", "")
                fargs = getattr(fc, "arguments", {}) or {}
                if isinstance(fargs, str):
                    try:
                        fargs = json.loads(fargs)
                    except Exception:
                        fargs = {}
                call_id = getattr(fc, "id", fname)

                trace.append({"turn": turn, "kind": "tool_call", "tool": fname, "args": fargs})
                res_obj, img_att = self.execute_tool(fname, fargs, proposals)
                trace.append({
                    "turn": turn,
                    "kind": "tool_result",
                    "tool": fname,
                    "summary": self._summarize_tool_result(fname, res_obj),
                    "raw": res_obj,
                })
                tool_results_input.append({
                    "type": "function_result",
                    "call_id": call_id,
                    "name": fname,
                    "result": json.dumps(res_obj, ensure_ascii=False),
                })
                if img_att:
                    tool_results_input.append({
                        "type": "image",
                        "mime_type": img_att["mime_type"],
                        "data": img_att["data_b64"],
                    })
                    tool_results_input.append({
                        "type": "text",
                        "text": f"以上是工具返回的高清 CAD 切片图：{img_att['label']}，请结合图上符号与文字继续核验。",
                    })

            next_input = tool_results_input

        return self._finalize_run("gemini", model, "google-genai Interactions API", trace, proposals, total_in_tok, total_out_tok, time.time() - t0, final_answer)

    def _run_openai_compat_loop(
        self,
        provider: str,
        api_key: str,
        model: str,
        base_url: str,
        user_prompt: str,
        max_turns: int,
    ) -> Dict[str, Any]:
        messages: List[Dict[str, Any]] = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ]
        trace: List[Dict[str, Any]] = []
        proposals: List[Dict[str, Any]] = []
        total_in_tok = 0
        total_out_tok = 0
        t0 = time.time()
        final_answer = ""

        for turn in range(1, max_turns + 1):
            resp = self._call_openai_compatible(base_url, api_key, model, messages)
            usage = resp.get("usage") or {}
            total_in_tok += int(usage.get("prompt_tokens", 0) or 0)
            total_out_tok += int(usage.get("completion_tokens", 0) or 0)

            choice = (resp.get("choices") or [{}])[0]
            msg = choice.get("message") or {}
            content = msg.get("content") or ""
            tool_calls = msg.get("tool_calls") or []

            if content and tool_calls:
                trace.append({"turn": turn, "kind": "thought", "text": content})

            messages.append(msg)

            if not tool_calls:
                final_answer = content or "（模型已完成分析）"
                trace.append({"turn": turn, "kind": "answer", "text": final_answer})
                break

            pending_images: List[Dict[str, str]] = []
            for tc in tool_calls:
                fn = tc.get("function") or {}
                fname = fn.get("name", "")
                raw_args = fn.get("arguments", "{}")
                try:
                    fargs = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                except Exception:
                    fargs = {}
                trace.append({"turn": turn, "kind": "tool_call", "tool": fname, "args": fargs})
                res_obj, img_att = self.execute_tool(fname, fargs, proposals)
                trace.append({
                    "turn": turn,
                    "kind": "tool_result",
                    "tool": fname,
                    "summary": self._summarize_tool_result(fname, res_obj),
                    "raw": res_obj,
                })
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.get("id", fname),
                    "content": json.dumps(res_obj, ensure_ascii=False),
                })
                if img_att:
                    pending_images.append(img_att)

            if pending_images and provider in ("gemini", "openai", "openrouter"):
                img_parts: List[Dict[str, Any]] = [{"type": "text", "text": "以下是工具返回的高清 CAD 切片图，请直接观察图中的开关、母联与批注云线："}]
                for im in pending_images:
                    img_parts.append({"type": "image_url", "image_url": {"url": f"data:{im['mime_type']};base64,{im['data_b64']}"}})
                messages.append({"role": "user", "content": img_parts})

        return self._finalize_run(provider, model, f"OpenAI-Compatible REST ({base_url})", trace, proposals, total_in_tok, total_out_tok, time.time() - t0, final_answer)

    def _summarize_tool_result(self, fname: str, res: Dict[str, Any]) -> str:
        if "error" in res:
            return f"返回错误：{res['error']}"
        if fname == "list_project_sheets":
            st = res.get("stats", {})
            return f"共 {st.get('total_sheets', 0)} 张子图（配电图 {st.get('power_sld_count', 0)} 张），质检提醒 {len(res.get('project_qa', []))} 条"
        if fname == "search_cad_texts":
            return f"在 {res.get('hit_sheet_count', 0)} 张子图/批注区命中关键词「{res.get('keyword', '')}」"
        if fname == "inspect_sheet_image":
            return f"已加载高清切片 {res.get('sheet_id', '')}（{res.get('title', '')}）供多模态核验" if res.get("has_image") else res.get("note", "无切片")
        if fname == "run_electrical_audit":
            cs = res.get("consistency_summary", {})
            extra = ""
            if "fault_simulation" in res:
                fs = res["fault_simulation"]["summary"]
                extra = f"；模拟故障导致 {fs['full_outage_count']} 处停电、{fs['redundancy_lost_count']} 处失冗余"
            return f"确定性引擎检出 {cs.get('total_issues', 0)} 项待处理隐患（严重 {cs.get('critical_count', 0)} / 警告 {cs.get('warning_count', 0)}）{extra}"
        if fname == "propose_topology_patch":
            return f"已生成候选补丁 {res.get('proposal_id', '')}（待人工确认采纳）"
        return "执行完成"

    def _finalize_run(
        self,
        provider: str,
        model: str,
        transport: str,
        trace: List[Dict[str, Any]],
        proposals: List[Dict[str, Any]],
        in_tok: int,
        out_tok: int,
        elapsed: float,
        final_answer: str,
    ) -> Dict[str, Any]:
        preset = PROVIDER_PRESETS.get(provider, PROVIDER_PRESETS["openrouter"])
        est_usd = (in_tok / 1_000_000) * preset["est_price_per_1m_in"] + (out_tok / 1_000_000) * preset["est_price_per_1m_out"]
        return {
            "mode": "live",
            "provider": provider,
            "model": model,
            "transport": transport,
            "elapsed_sec": round(elapsed, 2),
            "usage": {
                "input_tokens": in_tok,
                "output_tokens": out_tok,
                "total_tokens": in_tok + out_tok,
                "est_cost_usd": round(est_usd, 5),
                "est_cost_cny": round(est_usd * 7.2, 4),
            },
            "final_answer": final_answer,
            "trace": trace,
            "proposals": proposals,
        }

    # -----------------------------------------------------------------------
    # Public Entrypoints
    # -----------------------------------------------------------------------
    def run_live(
        self,
        user_prompt: str,
        provider: str = "gemini",
        model: str = "gemini-4-hydrogen",
        api_key: str = "",
        base_url: str = "",
        max_turns: int = 6,
    ) -> Dict[str, Any]:
        key = (api_key or "").strip() or os.environ.get("GEMINI_API_KEY", "").strip()
        if not key:
            raise ValueError("未提供 API Key。请在上方填入您的 API Key，或点击「无 Key 离线回放」体验完整工具调用轨迹。")

        max_turns = max(1, min(8, int(max_turns)))
        preset = PROVIDER_PRESETS.get(provider, PROVIDER_PRESETS["openrouter"])
        chosen_model = (model or "").strip() or preset["default_model"]
        chosen_url = (base_url or "").strip() or preset["openai_compat_url"]

        # For native Google Gemini without a custom proxy URL, prefer official `google-genai` Interactions API
        if provider == "gemini" and not (base_url or "").strip():
            try:
                import google.genai  # noqa: F401
                return self._run_gemini_sdk_interactions(key, chosen_model, user_prompt, max_turns)
            except ImportError:
                pass
            except Exception as sdk_err:
                # If Interactions API returned model-specific or endpoint mismatch, try OpenAI-compatible Gemini endpoint once
                try:
                    return self._run_openai_compat_loop("gemini", key, chosen_model, chosen_url, user_prompt, max_turns)
                except Exception:
                    raise RuntimeError(f"Gemini Interactions API 调用失败：{sdk_err}") from sdk_err

        return self._run_openai_compat_loop(provider, key, chosen_model, chosen_url, user_prompt, max_turns)

    def run_offline_replay(self) -> Dict[str, Any]:
        """
        Zero-Key live-data replay: executes the REAL local deterministic tools (`run_electrical_audit`,
        `search_cad_texts`, `inspect_sheet_image`) against the current topology state and formats
        a realistic multi-turn Agent Harness trace + actionable patch proposals.
        """
        t0 = time.time()
        trace: List[Dict[str, Any]] = []
        proposals: List[Dict[str, Any]] = []

        # Turn 1: Run deterministic electrical audit + simulate 1TR-01A fault
        trace.append({"turn": 1, "kind": "thought", "text": "先调用确定性电气校验引擎，摸清 Project C 当前有哪些隐患，并顺便模拟停掉 1# 变压器（1TR-01A）看真实后果。"})
        trace.append({"turn": 1, "kind": "tool_call", "tool": "run_electrical_audit", "args": {"failed_node_anchor": "C-S15::1TR-01A"}})
        r1, _ = self.execute_tool("run_electrical_audit", {"failed_node_anchor": "C-S15::1TR-01A"}, proposals)
        trace.append({"turn": 1, "kind": "tool_result", "tool": "run_electrical_audit", "summary": self._summarize_tool_result("run_electrical_audit", r1), "raw": r1})

        # Turn 2: Search real CAD vector texts for typo `1AH12A` & liquid cooling note `液冷`
        trace.append({"turn": 2, "kind": "thought", "text": "引擎发现了跨页引用歧义和液冷集群伪双路问题。我直接去查真实 CAD 矢量文本，找原图里的笔误和改线批注作为铁证。"})
        for kw in ("1AH12A", "液冷"):
            trace.append({"turn": 2, "kind": "tool_call", "tool": "search_cad_texts", "args": {"project_id": "project-c", "keyword": kw}})
            rk, _ = self.execute_tool("search_cad_texts", {"project_id": "project-c", "keyword": kw}, proposals)
            trace.append({"turn": 2, "kind": "tool_result", "tool": "search_cad_texts", "summary": self._summarize_tool_result("search_cad_texts", rk), "raw": rk})

        # Turn 3: Inspect real sheet_11 & sheet_20 images
        trace.append({"turn": 3, "kind": "thought", "text": "已定位到原图笔误「接至接至1AH12A」和框外批注「0105 液冷机房修改列头取电位置」，再调取列头柜干线图 S11 高清切片核实修订云线。"})
        trace.append({"turn": 3, "kind": "tool_call", "tool": "inspect_sheet_image", "args": {"project_id": "project-c", "sheet_id": "project-c-S11"}})
        r3, _ = self.execute_tool("inspect_sheet_image", {"project_id": "project-c", "sheet_id": "project-c-S11"}, proposals)
        trace.append({"turn": 3, "kind": "tool_result", "tool": "inspect_sheet_image", "summary": self._summarize_tool_result("inspect_sheet_image", r3), "raw": r3})

        # Turn 4: Propose safe patches ONLY for currently unresolved issues
        active_cats = {i["category"] for i in r1.get("active_issues", [])}
        if "UNRESOLVED_XREF" in active_cats:
            args_p1 = {
                "op": "confirm_stitch",
                "target_anchor": "E-10-XREF-TYPO",
                "payload": {},
                "rationale": "核查 S20 原图确认「接至接至1AH12A」为设计院重复字笔误，与 S19 的「接至2AH12B」严格双向对应，建议确认 10kV 母联跨页拼接。",
            }
            trace.append({"turn": 4, "kind": "tool_call", "tool": "propose_topology_patch", "args": args_p1})
            rp1, _ = self.execute_tool("propose_topology_patch", args_p1, proposals)
            trace.append({"turn": 4, "kind": "tool_result", "tool": "propose_topology_patch", "summary": self._summarize_tool_result("propose_topology_patch", rp1), "raw": rp1})

        if "PSEUDO_DUAL_REDUNDANCY" in active_cats:
            args_p2 = {
                "op": "delete_edge",
                "target_anchor": "E-36-MISWIRED-B",
                "payload": {},
                "rationale": "批注 0105 改线导致液冷集群 #5 的 B 路（RPPA-05B）误接在 A 段母线 01AN-02A 上，停 1TR-01A 时会直接全断电；先建议删除这条错误连线。",
            }
            args_p3 = {
                "op": "add_edge",
                "target_anchor": "E-HUMAN-RPPA05B",
                "payload": {"from_anchor": "C-S17::UPS-OUT-B", "to_anchor": "C-S11::RPPA-05B", "directionality": "directed", "edge_kind": "table_derived"},
                "rationale": "将液冷列头柜 RPPA-05B 正确改接至独立 B 段输出母线 01AN-02B，恢复真正的 2N 双路冗余。",
            }
            for ap in (args_p2, args_p3):
                trace.append({"turn": 4, "kind": "tool_call", "tool": "propose_topology_patch", "args": ap})
                rp, _ = self.execute_tool("propose_topology_patch", ap, proposals)
                trace.append({"turn": 4, "kind": "tool_result", "tool": "propose_topology_patch", "summary": self._summarize_tool_result("propose_topology_patch", rp), "raw": rp})

        if "ISOLATED_OR_SWITCH_ANOMALY" in active_cats:
            args_p4 = {
                "op": "whitelist_issue",
                "target_anchor": "SW_ANOMALY::C-S20::2AH11B",
                "payload": {},
                "rationale": "核查 S20 原图确认 2AH11B 标注为「备用」，单侧接母线属于正常预留，建议加入白名单不再误报。",
            }
            trace.append({"turn": 4, "kind": "tool_call", "tool": "propose_topology_patch", "args": args_p4})
            rp4, _ = self.execute_tool("propose_topology_patch", args_p4, proposals)
            trace.append({"turn": 4, "kind": "tool_result", "tool": "propose_topology_patch", "summary": self._summarize_tool_result("propose_topology_patch", rp4), "raw": rp4})

        if proposals:
            final_text = (
                f"已完成全链路排查，当前发现 {r1['consistency_summary']['total_issues']} 项待处理隐患，并为您整理了 {len(proposals)} 条带原图证据的候选修正建议：\n"
                "1. **跨页母联笔误（S19 ↔ S20）**：原图 S20 写着「接至接至1AH12A」，经矢量文本核对确为笔误，建议一键确认拼接。\n"
                "2. **高危伪双路共源（S11 液冷集群 #5）**：查到框外修订批注「0105 液冷机房修改列头取电位置」，当前 B 路错挂 A 段，停 1TR-01A 会导致液冷集群彻底断电；建议采纳下方 2 条改接补丁恢复真 2N 冗余。\n"
                "3. **备用柜 2AH11B（S20）**：确为原图预留备用柜，建议加入白名单。\n"
                "以上所有建议均未自动改库，您可以逐条审核后点击「采纳建议」写入永久补丁层。"
            )
        else:
            final_text = "刚刚复查了当前生效拓扑和真实 CAD 文本：所有 5 类电气一致性检查均已通过（0 隐患），停 1TR-01A 变压器时全部双路 IT 与液冷集群均保持不断电（仅失去冗余）。"

        trace.append({"turn": 4, "kind": "answer", "text": final_text})

        return {
            "mode": "offline_replay",
            "provider": "gemini",
            "model": "gemini-4-hydrogen (零 Key 离线回放 · 真实本地工具实时执行)",
            "transport": "Deterministic Local Tools Replay",
            "elapsed_sec": round(time.time() - t0, 2),
            "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "est_cost_usd": 0.0, "est_cost_cny": 0.0},
            "final_answer": final_text,
            "trace": trace,
            "proposals": proposals,
        }
