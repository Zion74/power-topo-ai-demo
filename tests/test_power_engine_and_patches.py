"""
Automated unit tests for Module 3 (Power Engine) & Module 4 (Dual-Layer Human Patch Store).
Verifies:
  1. NO switch blocking & zero false back-feed across directed equipment
  2. Outage vs Redundancy Lost (dual->single & primary->backup) discrimination
  3. All 5 automated consistency checks (unpowered, unresolved xref, isolated/switch anomaly, active loop, pseudo-dual)
  4. Anchor-keyed Human Patch persistence across destructive Raw CAD re-parse
"""

import os
import sys
import tempfile
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.power_engine.engine import (
    compute_node_energization,
    run_consistency_checks,
    simulate_fault,
    trace_upstream,
)
from backend.state_store.store import DualLayerTopologyStore


def make_test_graph():
    nodes = [
        {"anchor_id": "SRC-1A", "name": "10kV 市电 1A", "node_type": "utility_source", "is_backup_source": False, "provenance": {"sheet_id": "S1"}},
        {"anchor_id": "SRC-2B", "name": "10kV 市电 2B", "node_type": "utility_source", "is_backup_source": False, "provenance": {"sheet_id": "S2"}},
        {"anchor_id": "GEN-1", "name": "10kV 柴发 1#", "node_type": "generator", "is_backup_source": True, "provenance": {"sheet_id": "S1"}},
        {"anchor_id": "SW-1A", "name": "1AH02A 市电进线", "node_type": "breaker", "switch_state": "NC", "provenance": {"sheet_id": "S1"}},
        {"anchor_id": "SW-2B", "name": "2AH02B 市电进线", "node_type": "breaker", "switch_state": "NC", "provenance": {"sheet_id": "S2"}},
        {"anchor_id": "SW-GEN1", "name": "1AH04A 柴发进线", "node_type": "breaker", "switch_state": "NO", "provenance": {"sheet_id": "S1"}},
        {"anchor_id": "BUS-1A", "name": "10kV I段母线", "node_type": "busbar", "provenance": {"sheet_id": "S1"}},
        {"anchor_id": "BUS-2B", "name": "10kV II段母线", "node_type": "busbar", "provenance": {"sheet_id": "S2"}},
        {"anchor_id": "TIE-12", "name": "1AH12A 母联(常开)", "node_type": "tie_breaker", "switch_state": "NO", "provenance": {"sheet_id": "S1"}},
        {"anchor_id": "TR-1", "name": "1# 变压器 2500kVA", "node_type": "transformer", "provenance": {"sheet_id": "S1"}},
        {"anchor_id": "TR-2", "name": "2# 变压器 2500kVA", "node_type": "transformer", "provenance": {"sheet_id": "S2"}},
        {"anchor_id": "UPS-A", "name": "UPS-A 600kVA", "node_type": "ups", "provenance": {"sheet_id": "S3"}},
        {"anchor_id": "UPS-B", "name": "UPS-B 600kVA", "node_type": "ups", "provenance": {"sheet_id": "S3"}},
        {"anchor_id": "LOAD-SINGLE", "name": "单路空调负载", "node_type": "load", "provenance": {"sheet_id": "S3"}},
        {"anchor_id": "LOAD-DUAL", "name": "双路核心IT列头柜", "node_type": "load", "provenance": {"sheet_id": "S4"}},
    ]
    edges = [
        {"edge_id": "E1", "from_anchor": "SRC-1A", "to_anchor": "SW-1A", "directionality": "directed", "stitch_status": "auto_matched"},
        {"edge_id": "E2", "from_anchor": "SW-1A", "to_anchor": "BUS-1A", "directionality": "directed", "stitch_status": "auto_matched"},
        {"edge_id": "E3", "from_anchor": "GEN-1", "to_anchor": "SW-GEN1", "directionality": "directed", "stitch_status": "auto_matched"},
        {"edge_id": "E4", "from_anchor": "SW-GEN1", "to_anchor": "BUS-1A", "directionality": "directed", "stitch_status": "auto_matched"},
        {"edge_id": "E5", "from_anchor": "SRC-2B", "to_anchor": "SW-2B", "directionality": "directed", "stitch_status": "auto_matched"},
        {"edge_id": "E6", "from_anchor": "SW-2B", "to_anchor": "BUS-2B", "directionality": "directed", "stitch_status": "auto_matched"},
        # Bidirectional tie across NO tie_breaker
        {"edge_id": "E7", "from_anchor": "BUS-1A", "to_anchor": "TIE-12", "directionality": "bidirectional", "stitch_status": "auto_matched"},
        {"edge_id": "E8", "from_anchor": "TIE-12", "to_anchor": "BUS-2B", "directionality": "bidirectional", "stitch_status": "auto_matched"},
        # Transformers & UPS (strictly directed -> no back-feed)
        {"edge_id": "E9", "from_anchor": "BUS-1A", "to_anchor": "TR-1", "directionality": "directed", "stitch_status": "auto_matched"},
        {"edge_id": "E10", "from_anchor": "BUS-2B", "to_anchor": "TR-2", "directionality": "directed", "stitch_status": "auto_matched"},
        {"edge_id": "E11", "from_anchor": "TR-1", "to_anchor": "UPS-A", "directionality": "directed", "stitch_status": "auto_matched"},
        {"edge_id": "E12", "from_anchor": "TR-2", "to_anchor": "UPS-B", "directionality": "directed", "stitch_status": "auto_matched"},
        {"edge_id": "E13", "from_anchor": "TR-1", "to_anchor": "LOAD-SINGLE", "directionality": "directed", "stitch_status": "auto_matched"},
        {"edge_id": "E14", "from_anchor": "UPS-A", "to_anchor": "LOAD-DUAL", "directionality": "directed", "stitch_status": "auto_matched"},
        {"edge_id": "E15", "from_anchor": "UPS-B", "to_anchor": "LOAD-DUAL", "directionality": "directed", "stitch_status": "auto_matched"},
    ]
    redundancy_groups = [
        {"target_anchor": "LOAD-DUAL", "expected_independent_sources": 2, "feed_anchors": ["UPS-A", "UPS-B"]}
    ]
    return {"nodes": nodes, "edges": edges, "redundancy_groups": redundancy_groups}


class TestPowerEngineAndPatches(unittest.TestCase):
    def test_no_switch_blocks_and_no_backfeed(self):
        g = make_test_graph()
        e = compute_node_energization(g)
        # BUS-1A only gets SRC-1A (NOT SRC-2B across NO tie, NOT GEN-1 across NO gen breaker)
        self.assertEqual(e["BUS-1A"]["sources"], ["SRC-1A"])
        self.assertEqual(e["BUS-2B"]["sources"], ["SRC-2B"])
        self.assertEqual(e["LOAD-DUAL"]["status"], "dual_redundant")
        self.assertEqual(e["LOAD-DUAL"]["primary_sources"], ["SRC-1A", "SRC-2B"])

    def test_outage_vs_redundancy_lost(self):
        g = make_test_graph()
        # Fault TR-1: LOAD-SINGLE must be full_outage; LOAD-DUAL must be redundancy_lost (NOT full_outage!)
        res = simulate_fault(g, failed_nodes=["TR-1"])
        self.assertIn("LOAD-SINGLE", res["full_outage_ids"])
        self.assertIn("UPS-A", res["full_outage_ids"])
        self.assertIn("LOAD-DUAL", res["redundancy_lost_ids"])
        self.assertNotIn("LOAD-DUAL", res["full_outage_ids"])
        # No back-feed: UPS-B and TR-2 must NOT be affected
        self.assertNotIn("UPS-B", res["full_outage_ids"])
        self.assertNotIn("TR-2", res["full_outage_ids"])

    def test_tie_breaker_restoration_and_backup_only(self):
        g = make_test_graph()
        # Lose SRC-1A + close GEN-1 breaker -> BUS-1A & LOAD-SINGLE become backup_only (redundancy_lost!)
        res_gen = simulate_fault(g, failed_nodes=["SRC-1A"], closed_switches=["SW-GEN1"])
        self.assertNotIn("LOAD-SINGLE", res_gen["full_outage_ids"])
        self.assertIn("LOAD-SINGLE", res_gen["redundancy_lost_ids"])
        # Lose SRC-1A + open SW-1A + close TIE-12 -> BUS-1A restored from SRC-2B, LOAD-DUAL drops to single primary (redundancy_lost)
        res_tie = simulate_fault(g, failed_nodes=["SRC-1A"], open_switches=["SW-1A"], closed_switches=["TIE-12"])
        self.assertNotIn("LOAD-SINGLE", res_tie["full_outage_ids"])
        self.assertIn("LOAD-DUAL", res_tie["redundancy_lost_ids"])

    def test_all_five_consistency_checks(self):
        g = make_test_graph()
        # Inject all 5 defect types:
        # 1) Unpowered load + 2) Ambiguous xref + 3) Isolated node + 4) Closed tie loop + 5) Pseudo-dual load
        g["nodes"].append({"anchor_id": "LOAD-DEAD", "name": "无源末端箱", "node_type": "load", "provenance": {"sheet_id": "S4"}})
        g["nodes"].append({"anchor_id": "ISO-1", "name": "孤立电表柜", "node_type": "panel", "provenance": {"sheet_id": "S3"}})
        g["nodes"].append({"anchor_id": "SW-BAD", "name": "单侧悬空开关", "node_type": "breaker", "switch_state": "NC", "provenance": {"sheet_id": "S3"}})
        g["edges"].append({"edge_id": "E-SWBAD", "from_anchor": "TR-1", "to_anchor": "SW-BAD", "directionality": "directed", "stitch_status": "auto_matched"})
        g["edges"].append({"edge_id": "E-AMBIG", "from_anchor": "UPS-A", "to_anchor": "LOAD-DEAD", "directionality": "directed", "stitch_status": "ambiguous_pending", "confidence": 0.65, "raw_ref_text": "接至接至LOAD-DEAD"})
        # Close TIE-12 -> parallel loop conflict!
        for n in g["nodes"]:
            if n["anchor_id"] == "TIE-12":
                n["switch_state"] = "NC"
        # Pseudo-dual load fed by both TR-1 and UPS-A (same root SRC-1A if tie open, let's test separately too)
        g["nodes"].append({"anchor_id": "LOAD-PSEUDO", "name": "伪双路配电箱", "node_type": "ats_sts", "provenance": {"sheet_id": "S4"}})
        g["edges"].append({"edge_id": "E-P1", "from_anchor": "TR-1", "to_anchor": "LOAD-PSEUDO", "directionality": "directed", "stitch_status": "auto_matched"})
        g["edges"].append({"edge_id": "E-P2", "from_anchor": "UPS-A", "to_anchor": "LOAD-PSEUDO", "directionality": "directed", "stitch_status": "auto_matched"})
        g["redundancy_groups"].append({"target_anchor": "LOAD-PSEUDO", "expected_independent_sources": 2, "feed_anchors": ["TR-1", "UPS-A"]})

        chk = run_consistency_checks(g)
        cats = {i["category"] for i in chk["issues"]}
        self.assertIn("UNPOWERED_LOAD", cats)
        self.assertIn("UNRESOLVED_XREF", cats)
        self.assertIn("ISOLATED_OR_SWITCH_ANOMALY", cats)
        self.assertIn("ACTIVE_LOOP_WITHOUT_NO", cats)

        # Open TIE-12 so SRC-1A & SRC-2B separate -> PSEUDO_DUAL_REDUNDANCY must trigger on LOAD-PSEUDO!
        for n in g["nodes"]:
            if n["anchor_id"] == "TIE-12":
                n["switch_state"] = "NO"
        chk2 = run_consistency_checks(g)
        cats2 = {i["category"] for i in chk2["issues"]}
        self.assertIn("PSEUDO_DUAL_REDUNDANCY", cats2)

    def test_patch_persistence_across_reparse(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = DualLayerTopologyStore(os.path.join(tmp, "topo"), os.path.join(tmp, "patches"))
            raw = make_test_graph()
            # Introduce an ambiguous cross-sheet edge + wrong NO tie switch set to NC
            raw["nodes"].append({"anchor_id": "LOAD-X", "name": "跨页负载", "node_type": "load", "provenance": {"sheet_id": "S4"}})
            raw["edges"].append({"edge_id": "E-XREF", "from_anchor": "UPS-A", "to_anchor": "LOAD-X", "directionality": "directed", "stitch_status": "ambiguous_pending", "confidence": 0.7})
            for n in raw["nodes"]:
                if n["anchor_id"] == "TIE-12":
                    n["switch_state"] = "NC"
            store.save_raw("demo", raw)

            # Before human patches: 2+ issues
            eff0 = store.get_effective_topology("demo")
            self.assertGreaterEqual(run_consistency_checks(eff0)["total_issues"], 2)

            # Human fixes both via patch layer
            store.add_patch("demo", "confirm_stitch", "E-XREF", {}, note="核对原图确认连接")
            store.add_patch("demo", "set_switch_state", "TIE-12", {"switch_state": "NO"}, note="母联应为常开")

            eff1 = store.get_effective_topology("demo")
            self.assertEqual(run_consistency_checks(eff1)["total_issues"], 0)
            tr1 = trace_upstream(eff1, "LOAD-X")
            self.assertEqual(tr1["status"], "single_primary")

            # Simulate full destructive raw re-parse with REVERSED node order!
            raw_reparsed = make_test_graph()
            raw_reparsed["nodes"].append({"anchor_id": "LOAD-X", "name": "跨页负载", "node_type": "load", "provenance": {"sheet_id": "S4"}})
            raw_reparsed["nodes"].reverse()
            raw_reparsed["edges"].append({"edge_id": "E-XREF", "from_anchor": "UPS-A", "to_anchor": "LOAD-X", "directionality": "directed", "stitch_status": "ambiguous_pending", "confidence": 0.7})
            for n in raw_reparsed["nodes"]:
                if n["anchor_id"] == "TIE-12":
                    n["switch_state"] = "NC"
            store.save_raw("demo", raw_reparsed)

            # Patches MUST still apply cleanly with 0 conflicts and 0 issues!
            eff2 = store.get_effective_topology("demo")
            self.assertEqual(eff2["patch_summary"]["applied_count"], 2)
            self.assertEqual(eff2["patch_summary"]["conflict_count"], 0)
            self.assertEqual(run_consistency_checks(eff2)["total_issues"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
