"""
Dual-Layer State Store: Raw Auto-Extracted Topology + Anchor-Keyed Human Patch Overlay.

Guarantees Module 4 requirement:
  "When underlying CAD re-parsing runs again, previous human confirmations and corrections
   must NOT be overwritten or lost."
"""

from __future__ import annotations

import copy
import datetime
import json
import os
import uuid
from typing import Any, Dict, List, Optional, Tuple


class DualLayerTopologyStore:
    def __init__(self, topology_dir: str, patches_dir: str) -> None:
        self.topology_dir = topology_dir
        self.patches_dir = patches_dir
        os.makedirs(self.topology_dir, exist_ok=True)
        os.makedirs(self.patches_dir, exist_ok=True)

    def _raw_path(self, project_id: str) -> str:
        return os.path.join(self.topology_dir, f"{project_id}_raw.json")

    def _patch_path(self, project_id: str) -> str:
        return os.path.join(self.patches_dir, f"{project_id}_patches.json")

    def save_raw(self, project_id: str, raw_graph: Dict[str, Any]) -> None:
        raw_copy = copy.deepcopy(raw_graph)
        raw_copy.setdefault("meta", {})
        raw_copy["meta"]["last_parsed_at"] = datetime.datetime.now().isoformat(timespec="seconds")
        with open(self._raw_path(project_id), "w", encoding="utf-8") as f:
            json.dump(raw_copy, f, ensure_ascii=False, indent=2)

    def load_raw(self, project_id: str) -> Dict[str, Any]:
        p = self._raw_path(project_id)
        if not os.path.exists(p):
            raise FileNotFoundError(f"Raw topology not found for project '{project_id}': {p}")
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)

    def load_patches(self, project_id: str) -> List[Dict[str, Any]]:
        p = self._patch_path(project_id)
        if not os.path.exists(p):
            return []
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)

    def save_patches(self, project_id: str, patches: List[Dict[str, Any]]) -> None:
        with open(self._patch_path(project_id), "w", encoding="utf-8") as f:
            json.dump(patches, f, ensure_ascii=False, indent=2)

    def add_patch(
        self,
        project_id: str,
        op: str,
        target_anchor: str,
        payload: Dict[str, Any],
        operator: str = "engineer",
        note: str = "",
    ) -> Dict[str, Any]:
        patches = self.load_patches(project_id)
        patch = {
            "patch_id": f"P-{uuid.uuid4().hex[:8].upper()}",
            "timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
            "operator": operator,
            "op": op,
            "target_anchor": target_anchor,
            "payload": payload,
            "note": note,
        }
        patches.append(patch)
        self.save_patches(project_id, patches)
        return patch

    def delete_patch(self, project_id: str, patch_id: str) -> bool:
        patches = self.load_patches(project_id)
        new_patches = [p for p in patches if p.get("patch_id") != patch_id]
        if len(new_patches) == len(patches):
            return False
        self.save_patches(project_id, new_patches)
        return True

    def clear_patches(self, project_id: str) -> int:
        patches = self.load_patches(project_id)
        n = len(patches)
        self.save_patches(project_id, [])
        return n

    def get_effective_topology(self, project_id: str) -> Dict[str, Any]:
        """
        Deterministically apply all human patches onto raw topology by stable anchor_id.
        Returns effective graph plus detailed patch replay audit report.
        """
        raw = self.load_raw(project_id)
        patches = self.load_patches(project_id)
        eff = copy.deepcopy(raw)

        nodes_by_anchor: Dict[str, Dict[str, Any]] = {n["anchor_id"]: n for n in eff.get("nodes", [])}
        edges_by_id: Dict[str, Dict[str, Any]] = {e["edge_id"]: e for e in eff.get("edges", [])}
        whitelisted_issues: List[str] = []

        applied_patches: List[Dict[str, Any]] = []
        conflict_patches: List[Dict[str, Any]] = []

        for p in patches:
            op = p["op"]
            tgt = p["target_anchor"]
            pay = p.get("payload", {})
            status = "applied"
            reason = ""

            if op == "update_node":
                if tgt in nodes_by_anchor:
                    node = nodes_by_anchor[tgt]
                    for k in ("name", "node_type", "voltage_level", "rated_capacity", "cabinet_id", "zone", "is_backup_source", "switch_state", "is_dangling_ref"):
                        if k in pay:
                            node[k] = pay[k]
                    node["human_modified"] = True
                else:
                    status, reason = "conflict", f"Anchor '{tgt}' no longer exists in re-parsed raw graph"

            elif op == "set_switch_state":
                if tgt in nodes_by_anchor:
                    nodes_by_anchor[tgt]["switch_state"] = pay["switch_state"]
                    nodes_by_anchor[tgt]["human_modified"] = True
                else:
                    status, reason = "conflict", f"Switch anchor '{tgt}' missing in raw graph"

            elif op == "add_node":
                new_node = copy.deepcopy(pay)
                new_node["anchor_id"] = tgt
                new_node["human_modified"] = True
                new_node.setdefault("provenance", {"sheet_id": pay.get("sheet_id", "MANUAL"), "extraction_source": "human"})
                nodes_by_anchor[tgt] = new_node

            elif op == "delete_node":
                if tgt in nodes_by_anchor:
                    del nodes_by_anchor[tgt]
                    # Remove incident edges
                    edges_by_id = {
                        eid: e for eid, e in edges_by_id.items()
                        if e["from_anchor"] != tgt and e["to_anchor"] != tgt
                    }
                else:
                    status, reason = "conflict", f"Node '{tgt}' already absent"

            elif op == "add_edge":
                eid = pay.get("edge_id") or f"E-HUMAN-{p['patch_id']}"
                from_a = pay["from_anchor"]
                to_a = pay["to_anchor"]
                if from_a in nodes_by_anchor and to_a in nodes_by_anchor:
                    edges_by_id[eid] = {
                        "edge_id": eid,
                        "from_anchor": from_a,
                        "to_anchor": to_a,
                        "directionality": pay.get("directionality", "directed"),
                        "edge_kind": pay.get("edge_kind", "human_added"),
                        "confidence": 1.0,
                        "stitch_status": "human_confirmed",
                        "raw_ref_text": pay.get("raw_ref_text", p.get("note", "人工新增连接")),
                        "human_modified": True,
                    }
                    # Clear dangling flag on endpoints if repaired
                    nodes_by_anchor[from_a]["is_dangling_ref"] = False
                    nodes_by_anchor[to_a]["is_dangling_ref"] = False
                else:
                    status, reason = "conflict", f"Edge endpoints '{from_a}' -> '{to_a}' missing in raw graph"

            elif op == "delete_edge":
                if tgt in edges_by_id:
                    del edges_by_id[tgt]
                else:
                    status, reason = "conflict", f"Edge '{tgt}' not found"

            elif op == "confirm_stitch":
                if tgt in edges_by_id:
                    e = edges_by_id[tgt]
                    e["stitch_status"] = "human_confirmed"
                    e["confidence"] = 1.0
                    e["human_modified"] = True
                    if "to_anchor" in pay and pay["to_anchor"] in nodes_by_anchor:
                        e["to_anchor"] = pay["to_anchor"]
                    if "from_anchor" in pay and pay["from_anchor"] in nodes_by_anchor:
                        e["from_anchor"] = pay["from_anchor"]
                else:
                    status, reason = "conflict", f"Cross-sheet edge '{tgt}' not found"

            elif op == "reject_stitch":
                if tgt in edges_by_id:
                    e = edges_by_id[tgt]
                    e["stitch_status"] = "human_rejected"
                    e["human_modified"] = True
                else:
                    status, reason = "conflict", f"Cross-sheet edge '{tgt}' not found"

            elif op == "whitelist_issue":
                whitelisted_issues.append(tgt)

            else:
                status, reason = "conflict", f"Unknown patch op '{op}'"

            rec = dict(p, replay_status=status, replay_reason=reason)
            if status == "applied":
                applied_patches.append(rec)
            else:
                conflict_patches.append(rec)

        eff["nodes"] = list(nodes_by_anchor.values())
        eff["edges"] = list(edges_by_id.values())
        eff["whitelisted_issues"] = whitelisted_issues
        eff["patch_summary"] = {
            "total_patches": len(patches),
            "applied_count": len(applied_patches),
            "conflict_count": len(conflict_patches),
            "applied": applied_patches,
            "conflicts": conflict_patches,
        }
        return eff
