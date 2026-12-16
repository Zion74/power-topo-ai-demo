"""
Module 3: Electrical Power Topology Analysis, Fault/Redundancy Simulator & Consistency Checker.

Physical rules strictly enforced:
  1. Normally-Open (NO) switches block current unless explicitly closed in a simulation override.
  2. Directed edges (transformers, UPS, ATS/STS, rectifiers, feeders) never conduct backwards (no false back-feed).
  3. Bidirectional edges (e.g., busbar tie coupler segments) conduct in both directions ONLY when the tie switch is closed (NC).
  4. Unconfirmed ambiguous cross-sheet edges (ambiguous_pending) and rejected edges (human_rejected) do not conduct active power.
  5. Redundancy loss vs full outage is evaluated strictly by independent energized root source sets (utility vs backup), NOT naive in-degree.
"""

from __future__ import annotations

from collections import defaultdict, deque
from typing import Any, Dict, List, Optional, Set, Tuple

SOURCE_TYPES = {"utility_source", "generator"}
SWITCH_TYPES = {"breaker", "isolator", "fuse", "tie_breaker"}
LOAD_CHECK_TYPES = {"load", "panel", "ups", "ats_sts", "dc_rectifier"}


def _build_conducting_adjacency(
    graph: Dict[str, Any],
    open_switches: Optional[Set[str]] = None,
    closed_switches: Optional[Set[str]] = None,
    failed_nodes: Optional[Set[str]] = None,
    include_ambiguous: bool = False,
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, List[Tuple[str, Dict[str, Any]]]], Dict[str, List[Tuple[str, Dict[str, Any]]]]]:
    """
    Build forward (u -> v) and reverse (v -> u) conducting adjacency lists respecting switch states and edge directionality.
    """
    open_sw = set(open_switches or set())
    closed_sw = set(closed_switches or set())
    failed = set(failed_nodes or set())

    nodes = {n["anchor_id"]: n for n in graph.get("nodes", [])}

    def is_node_conducting(nid: str) -> bool:
        if nid not in nodes or nid in failed:
            return False
        n = nodes[nid]
        if n["node_type"] in SWITCH_TYPES:
            if nid in open_sw:
                return False
            if nid in closed_sw:
                return True
            return n.get("switch_state", "NC") == "NC"
        return True

    fwd: Dict[str, List[Tuple[str, Dict[str, Any]]]] = defaultdict(list)
    rev: Dict[str, List[Tuple[str, Dict[str, Any]]]] = defaultdict(list)

    for e in graph.get("edges", []):
        st = e.get("stitch_status", "auto_matched")
        if st == "human_rejected":
            continue
        if st == "ambiguous_pending" and not include_ambiguous:
            continue
        u, v = e["from_anchor"], e["to_anchor"]
        if not (is_node_conducting(u) and is_node_conducting(v)):
            continue
        fwd[u].append((v, e))
        rev[v].append((u, e))
        if e.get("directionality") == "bidirectional":
            fwd[v].append((u, e))
            rev[u].append((v, e))

    return nodes, fwd, rev


def compute_node_energization(
    graph: Dict[str, Any],
    open_switches: Optional[Set[str]] = None,
    closed_switches: Optional[Set[str]] = None,
    failed_nodes: Optional[Set[str]] = None,
) -> Dict[str, Dict[str, Any]]:
    """
    For every node in the graph, compute which independent root sources (primary utility vs backup generator)
    can reach it under current switch & fault states.
    """
    failed = set(failed_nodes or set())
    nodes, fwd, _ = _build_conducting_adjacency(graph, open_switches, closed_switches, failed)

    # Track reachable sources per node
    node_sources: Dict[str, Set[str]] = {nid: set() for nid in nodes}
    active_roots = [
        nid for nid, n in nodes.items()
        if n["node_type"] in SOURCE_TYPES and nid not in failed
    ]

    for root in active_roots:
        visited = {root}
        q = deque([root])
        node_sources[root].add(root)
        while q:
            cur = q.popleft()
            for nxt, _edge in fwd.get(cur, []):
                if nxt not in visited:
                    visited.add(nxt)
                    node_sources[nxt].add(root)
                    q.append(nxt)

    result: Dict[str, Dict[str, Any]] = {}
    for nid, n in nodes.items():
        srcs = sorted(node_sources[nid])
        primary = [s for s in srcs if not nodes[s].get("is_backup_source", False)]
        backup = [s for s in srcs if nodes[s].get("is_backup_source", False)]
        if len(primary) >= 2:
            status = "dual_redundant"
        elif len(primary) == 1:
            status = "single_primary"
        elif len(backup) >= 1:
            status = "backup_only"
        else:
            status = "unpowered"
        result[nid] = {
            "anchor_id": nid,
            "name": n["name"],
            "node_type": n["node_type"],
            "sources": srcs,
            "primary_sources": primary,
            "backup_sources": backup,
            "status": status,
        }
    return result


def trace_upstream(
    graph: Dict[str, Any],
    target_anchor: str,
    open_switches: Optional[Set[str]] = None,
    closed_switches: Optional[Set[str]] = None,
    failed_nodes: Optional[Set[str]] = None,
    max_paths: int = 12,
) -> Dict[str, Any]:
    """
    Trace all valid active upstream paths from energizing root sources to target_anchor.
    """
    failed = set(failed_nodes or set())
    nodes, _fwd, rev = _build_conducting_adjacency(graph, open_switches, closed_switches, failed)
    if target_anchor not in nodes:
        raise KeyError(f"Unknown anchor_id: {target_anchor}")

    paths: List[List[str]] = []
    # DFS backwards from target to root sources (simple paths only)
    stack: List[Tuple[str, List[str]]] = [(target_anchor, [target_anchor])]
    while stack and len(paths) < max_paths:
        cur, rev_path = stack.pop()
        if nodes[cur]["node_type"] in SOURCE_TYPES and cur not in failed:
            paths.append(list(reversed(rev_path)))
            continue
        for prev, _edge in rev.get(cur, []):
            if prev not in rev_path:
                stack.append((prev, rev_path + [prev]))

    energization = compute_node_energization(graph, open_switches, closed_switches, failed)
    t_info = energization[target_anchor]
    involved_nodes = sorted({nid for p in paths for nid in p})
    involved_sheets = sorted({
        nodes[nid].get("provenance", {}).get("sheet_id", "")
        for nid in involved_nodes
        if nodes[nid].get("provenance", {}).get("sheet_id")
    })

    # Collect active edges along these paths
    path_edge_pairs = set()
    for p in paths:
        for i in range(len(p) - 1):
            path_edge_pairs.add((p[i], p[i + 1]))
            path_edge_pairs.add((p[i + 1], p[i]))
    involved_edges = [
        e["edge_id"] for e in graph.get("edges", [])
        if (e["from_anchor"], e["to_anchor"]) in path_edge_pairs and e.get("stitch_status") not in ("human_rejected", "ambiguous_pending")
    ]

    return {
        "target_anchor": target_anchor,
        "target_name": nodes[target_anchor]["name"],
        "status": t_info["status"],
        "primary_sources": [{"anchor_id": s, "name": nodes[s]["name"]} for s in t_info["primary_sources"]],
        "backup_sources": [{"anchor_id": s, "name": nodes[s]["name"]} for s in t_info["backup_sources"]],
        "path_count": len(paths),
        "paths": [
            [{"anchor_id": nid, "name": nodes[nid]["name"], "node_type": nodes[nid]["node_type"], "sheet_id": nodes[nid].get("provenance", {}).get("sheet_id", "")} for nid in p]
            for p in paths
        ],
        "highlighted_nodes": involved_nodes,
        "highlighted_edges": involved_edges,
        "involved_sheets": involved_sheets,
    }


def simulate_fault(
    graph: Dict[str, Any],
    open_switches: Optional[List[str]] = None,
    failed_nodes: Optional[List[str]] = None,
    closed_switches: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    Compare Baseline normal state vs Simulated fault/maintenance state.
    Cleanly distinguishes:
      - full_outage: lost all energized sources (0 sources remaining)
      - redundancy_lost: still energized, but degraded (dual_primary -> single_primary, OR primary -> backup_only)
      - restored_or_unaffected: healthy / unchanged
    """
    open_set = set(open_switches or [])
    fail_set = set(failed_nodes or [])
    close_set = set(closed_switches or [])

    base = compute_node_energization(graph)
    sim = compute_node_energization(graph, open_switches=open_set, closed_switches=close_set, failed_nodes=fail_set)
    nodes = {n["anchor_id"]: n for n in graph.get("nodes", [])}

    full_outage: List[Dict[str, Any]] = []
    redundancy_lost: List[Dict[str, Any]] = []
    unaffected: List[str] = []

    for nid, b in base.items():
        if nid in fail_set or nid in open_set:
            continue
        s = sim[nid]
        base_had_power = len(b["sources"]) > 0
        sim_has_power = len(s["sources"]) > 0

        if base_had_power and not sim_has_power:
            full_outage.append({
                "anchor_id": nid,
                "name": b["name"],
                "node_type": b["node_type"],
                "sheet_id": nodes[nid].get("provenance", {}).get("sheet_id", ""),
                "before_sources": [nodes[x]["name"] for x in b["sources"]],
                "after_sources": [],
                "reason": "失去全部有效供电来源（完全停电）",
            })
        elif base_had_power and sim_has_power:
            degraded = False
            reason = ""
            if len(b["primary_sources"]) >= 2 and len(s["primary_sources"]) == 1:
                degraded = True
                reason = f"双路主电源降为单路供电（仅剩 {nodes[s['primary_sources'][0]]['name']}，失去冗余）"
            elif len(b["primary_sources"]) >= 1 and len(s["primary_sources"]) == 0 and len(s["backup_sources"]) >= 1:
                degraded = True
                reason = f"主用市电中断，仅靠后备电源维持（{', '.join(nodes[x]['name'] for x in s['backup_sources'])}）"
            elif len(b["sources"]) >= 2 and len(s["sources"]) < len(b["sources"]):
                degraded = True
                reason = f"有效供电路径由 {len(b['sources'])} 路降至 {len(s['sources'])} 路"

            if degraded:
                redundancy_lost.append({
                    "anchor_id": nid,
                    "name": b["name"],
                    "node_type": b["node_type"],
                    "sheet_id": nodes[nid].get("provenance", {}).get("sheet_id", ""),
                    "before_sources": [nodes[x]["name"] for x in b["sources"]],
                    "after_sources": [nodes[x]["name"] for x in s["sources"]],
                    "reason": reason,
                })
            else:
                unaffected.append(nid)
        else:
            unaffected.append(nid)

    return {
        "scenario": {
            "open_switches": sorted(open_set),
            "failed_nodes": sorted(fail_set),
            "closed_switches": sorted(close_set),
        },
        "summary": {
            "full_outage_count": len(full_outage),
            "redundancy_lost_count": len(redundancy_lost),
            "unaffected_count": len(unaffected),
        },
        "full_outage": full_outage,
        "redundancy_lost": redundancy_lost,
        "full_outage_ids": [x["anchor_id"] for x in full_outage],
        "redundancy_lost_ids": [x["anchor_id"] for x in redundancy_lost],
    }


def run_consistency_checks(graph: Dict[str, Any]) -> Dict[str, Any]:
    """
    Run all 5 required automated electrical topology consistency checks:
      1. UNPOWERED_LOAD: loads/panels/UPS unreachable from any energized root source
      2. UNRESOLVED_XREF: ambiguous pending cross-sheet links or dangling endpoints
      3. ISOLATED_OR_SWITCH_ANOMALY: isolated devices (deg=0) or switches with <2 connections
      4. ACTIVE_LOOP_WITHOUT_NO: active conducting cycle without a normally-open switch breaking it
      5. PSEUDO_DUAL_REDUNDANCY: nominally dual-fed load whose multiple feeds trace to the SAME root source
    """
    nodes = {n["anchor_id"]: n for n in graph.get("nodes", [])}
    edges = [e for e in graph.get("edges", []) if e.get("stitch_status") != "human_rejected"]
    whitelisted = set(graph.get("whitelisted_issues", []))

    issues: List[Dict[str, Any]] = []
    energization = compute_node_energization(graph)

    # Check 1: Unpowered loads / downstream equipment
    for nid, n in nodes.items():
        if n["node_type"] in LOAD_CHECK_TYPES and energization[nid]["status"] == "unpowered":
            iid = f"UNPOWERED::{nid}"
            issues.append({
                "issue_id": iid,
                "severity": "critical",
                "category": "UNPOWERED_LOAD",
                "category_label": "无源负载/失电设备",
                "target_anchor": nid,
                "sheet_id": n.get("provenance", {}).get("sheet_id", ""),
                "message": f"设备 [{n['name']}] 在常态开关下无法追溯到任何有效电源，请检查上游断路器常态或缺失连线。",
                "suggested_action": "检查上游开关是否误标为常开（NO），或补全跨页进线连接。",
                "whitelisted": iid in whitelisted,
            })

    # Check 2: Ambiguous cross-sheet references & dangling endpoints
    for e in edges:
        if e.get("stitch_status") == "ambiguous_pending":
            iid = f"XREF::{e['edge_id']}"
            u_name = nodes.get(e["from_anchor"], {}).get("name", e["from_anchor"])
            v_name = nodes.get(e["to_anchor"], {}).get("name", e["to_anchor"])
            issues.append({
                "issue_id": iid,
                "severity": "warning",
                "category": "UNRESOLVED_XREF",
                "category_label": "待确认跨图拼接",
                "target_anchor": e["edge_id"],
                "from_anchor": e["from_anchor"],
                "to_anchor": e["to_anchor"],
                "sheet_id": nodes.get(e["from_anchor"], {}).get("provenance", {}).get("sheet_id", ""),
                "message": f"跨页引用 [{e.get('raw_ref_text', '')}] 存在文本笔误或歧义：候选连线 [{u_name}] → [{v_name}]（置信度 {int(e.get('confidence', 0)*100)}%），需人工确认或拒绝。",
                "suggested_action": "对照源图核实后点击“确认拼接”或“拒绝该连线”。",
                "whitelisted": iid in whitelisted,
            })
    for nid, n in nodes.items():
        if n.get("is_dangling_ref"):
            iid = f"DANGLING::{nid}"
            issues.append({
                "issue_id": iid,
                "severity": "warning",
                "category": "UNRESOLVED_XREF",
                "category_label": "悬空未接完端点",
                "target_anchor": nid,
                "sheet_id": n.get("provenance", {}).get("sheet_id", ""),
                "message": f"端点 [{n['name']}] 标注了出线/进线去向但未成功配对到下游或上游对象。",
                "suggested_action": "在人工校对面板中新增连接边完成配对。",
                "whitelisted": iid in whitelisted,
            })

    # Check 3: Isolated devices or switch connection anomalies
    deg = defaultdict(int)
    for e in edges:
        if e.get("stitch_status") != "human_rejected":
            deg[e["from_anchor"]] += 1
            deg[e["to_anchor"]] += 1
    for nid, n in nodes.items():
        if deg[nid] == 0:
            iid = f"ISOLATED::{nid}"
            issues.append({
                "issue_id": iid,
                "severity": "warning",
                "category": "ISOLATED_OR_SWITCH_ANOMALY",
                "category_label": "孤立设备",
                "target_anchor": nid,
                "sheet_id": n.get("provenance", {}).get("sheet_id", ""),
                "message": f"设备 [{n['name']}]（{n['node_type']}）没有任何有效连接关系，处于孤立状态。",
                "suggested_action": "核对原图是否为遗漏连线，或将其作为非主链路辅助设备删除。",
                "whitelisted": iid in whitelisted,
            })
        elif n["node_type"] in SWITCH_TYPES and deg[nid] < 2:
            iid = f"SW_ANOMALY::{nid}"
            issues.append({
                "issue_id": iid,
                "severity": "warning",
                "category": "ISOLATED_OR_SWITCH_ANOMALY",
                "category_label": "开关连接异常",
                "target_anchor": nid,
                "sheet_id": n.get("provenance", {}).get("sheet_id", ""),
                "message": f"开关 [{n['name']}] 仅连接了 {deg[nid]} 侧（正常断路器/隔离开关应连接上下游两侧）。",
                "suggested_action": "若为真实备用空开请忽略/加白名单；否则补齐缺失侧连线。",
                "whitelisted": iid in whitelisted,
            })

    # Check 4: Active conducting loop without a normally-open switch breaking it
    # Check both directed cycles and undirected bus-tie parallel loops on active conducting edges
    _, fwd, _ = _build_conducting_adjacency(graph)
    color = {nid: 0 for nid in nodes}  # 0=unvisited, 1=visiting, 2=done
    parent_map: Dict[str, Optional[str]] = {}
    found_loops: Set[Tuple[str, ...]] = set()

    def dfs_cycle(u: str, prev_u: Optional[str]) -> None:
        color[u] = 1
        for v, e in fwd.get(u, []):
            # Skip immediate trivial back-step on a single bidirectional edge
            if v == prev_u and e.get("directionality") == "bidirectional":
                continue
            if color[v] == 1:
                # Reconstruct cycle
                cyc = [v, u]
                cur = u
                while cur != v and cur in parent_map and parent_map[cur] is not None:
                    cur = parent_map[cur]
                    cyc.append(cur)
                sig = tuple(sorted(set(cyc)))
                if len(sig) >= 3:
                    found_loops.add(sig)
            elif color[v] == 0:
                parent_map[v] = u
                dfs_cycle(v, u)
        color[u] = 2

    for nid in nodes:
        if color[nid] == 0:
            parent_map[nid] = None
            dfs_cycle(nid, None)

    for sig in sorted(found_loops):
        iid = f"LOOP::{'-'.join(sig[:3])}"
        names = [nodes[x]["name"] for x in sig[:5]]
        issues.append({
            "issue_id": iid,
            "severity": "critical",
            "category": "ACTIVE_LOOP_WITHOUT_NO",
            "category_label": "异常供电环路（缺常开隔离）",
            "target_anchor": sig[0],
            "involved_nodes": list(sig),
            "sheet_id": nodes[sig[0]].get("provenance", {}).get("sheet_id", ""),
            "message": f"检测到不经常开开关隔离的活动供电环路：涉及 {' ↔ '.join(names)}。请检查母联或维修旁路开关常态是否误设为常闭（NC）。",
            "suggested_action": "将环路中的母联开关或维修旁路开关常态修正为常开（NO）。",
            "whitelisted": iid in whitelisted,
        })

    # Also detect active dual-source parallel tie closure (two distinct utility sources connected via closed tie switch!)
    # If a busbar or tie_breaker is energized by >=2 distinct primary sources AND is a busbar/tie_breaker (not ATS/UPS load), flag parallel tie loop!
    for nid, n in nodes.items():
        if n["node_type"] == "tie_breaker" and n.get("switch_state", "NC") == "NC":
            if len(energization[nid]["primary_sources"]) >= 2:
                iid = f"TIE_LOOP::{nid}"
                srcs = [nodes[s]["name"] for s in energization[nid]["primary_sources"]]
                issues.append({
                    "issue_id": iid,
                    "severity": "critical",
                    "category": "ACTIVE_LOOP_WITHOUT_NO",
                    "category_label": "母联常闭并列环路冲突",
                    "target_anchor": nid,
                    "sheet_id": n.get("provenance", {}).get("sheet_id", ""),
                    "message": f"母联开关 [{n['name']}] 当前处于常闭（NC）且两侧同时带主电源（{' + '.join(srcs)}），违反“三合二”电气连锁，形成异常并列供电环路。",
                    "suggested_action": "将母联开关常态修正为常开（NO）。",
                    "whitelisted": iid in whitelisted,
                })

    # Check 5: Pseudo-dual redundancy (nominally dual-fed load tracing to the SAME single root source!)
    for rg in graph.get("redundancy_groups", []):
        tgt = rg["target_anchor"]
        if tgt not in nodes:
            continue
        expected_n = rg.get("expected_independent_sources", 2)
        feed_anchors = rg.get("feed_anchors", [])
        # Trace each feed branch separately
        feed_roots = {}
        all_roots: Set[str] = set()
        for fa in feed_anchors:
            if fa in energization:
                pr = energization[fa]["primary_sources"]
                feed_roots[fa] = pr
                all_roots.update(pr)

        if len(feed_anchors) >= expected_n and all(len(feed_roots.get(fa, [])) >= 1 for fa in feed_anchors):
            if len(all_roots) < expected_n:
                iid = f"PSEUDO_DUAL::{tgt}"
                shared_names = [nodes[s]["name"] for s in sorted(all_roots)]
                issues.append({
                    "issue_id": iid,
                    "severity": "critical",
                    "category": "PSEUDO_DUAL_REDUNDANCY",
                    "category_label": "伪双路共源冲突",
                    "target_anchor": tgt,
                    "sheet_id": nodes[tgt].get("provenance", {}).get("sheet_id", ""),
                    "message": f"设备 [{nodes[tgt]['name']}] 设计要求 {expected_n} 路独立冗余电源，但当前两路进线均追溯至同一根电源（{', '.join(shared_names)}），存在共源单点风险！",
                    "suggested_action": "核对原图 B 路进线是否错接到 A 段母线，并在人工校对中将 B 路改接至独立 B 段电源。",
                    "whitelisted": iid in whitelisted,
                })

    active_issues = [x for x in issues if not x["whitelisted"]]
    return {
        "total_issues": len(active_issues),
        "critical_count": sum(1 for x in active_issues if x["severity"] == "critical"),
        "warning_count": sum(1 for x in active_issues if x["severity"] == "warning"),
        "whitelisted_count": len(issues) - len(active_issues),
        "issues": issues,
    }
