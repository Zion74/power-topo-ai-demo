"""
Unit tests for PowerTopo Multi-Provider Agent Harness & Sandboxed Local Tools.
Verifies real CAD vector text retrieval, deterministic electrical audit tool,
image inspection, offline replay, and strict human-approval-only mutation safety boundary.
"""

import os
import shutil
import tempfile
import unittest

from backend.agent_harness.harness import PROVIDER_PRESETS, PowerTopoAgentHarness
from backend.state_store.store import DualLayerTopologyStore


ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DATA_DIR = os.path.join(ROOT_DIR, "data")
TOPO_DIR = os.path.join(DATA_DIR, "topology")


class TestPowerTopoAgentHarness(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_patch_dir = tempfile.mkdtemp(prefix="pt_harness_test_")
        self.store = DualLayerTopologyStore(TOPO_DIR, self.tmp_patch_dir)
        self.harness = PowerTopoAgentHarness(DATA_DIR, self.store)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_patch_dir, ignore_errors=True)

    def test_01_list_project_sheets_all_three_samples(self) -> None:
        for pid, expected_total in (("project-a", 19), ("project-b", 34), ("project-c", 63)):
            res, img = self.harness.execute_tool("list_project_sheets", {"project_id": pid}, [])
            self.assertIsNone(img)
            self.assertEqual(res["stats"]["total_sheets"], expected_total)

    def test_02_search_real_cad_vector_texts_and_orphans(self) -> None:
        # Project C real typo in S20
        r_typo, _ = self.harness.execute_tool("search_cad_texts", {"project_id": "project-c", "keyword": "接至接至1AH12A"}, [])
        self.assertGreaterEqual(r_typo["hit_sheet_count"], 1)
        self.assertTrue(any(h["sheet_id"] == "project-c-S20" for h in r_typo["hits"]))

        # Project C orphan revision note outside frames
        r_liq, _ = self.harness.execute_tool("search_cad_texts", {"project_id": "project-c", "keyword": "0105"}, [])
        self.assertTrue(any(h["sheet_id"] == "_ORPHAN_ANNOTATIONS" for h in r_liq["hits"]))

        # Project B Panama HVDC architecture texts
        r_b, _ = self.harness.execute_tool("search_cad_texts", {"project_id": "project-b", "keyword": "巴拿马"}, [])
        self.assertGreaterEqual(r_b["hit_sheet_count"], 1)

    def test_03_inspect_sheet_image_returns_png_for_hd_sheet(self) -> None:
        res, img = self.harness.execute_tool("inspect_sheet_image", {"project_id": "project-c", "sheet_id": "project-c-S11"}, [])
        self.assertTrue(res["has_image"])
        self.assertIsNotNone(img)
        assert img is not None
        self.assertEqual(img["mime_type"], "image/png")
        self.assertGreater(len(img["data_b64"]), 1000)

    def test_04_electrical_audit_and_fault_simulation(self) -> None:
        res, _ = self.harness.execute_tool("run_electrical_audit", {"failed_node_anchor": "C-S15::1TR-01A"}, [])
        self.assertGreater(res["consistency_summary"]["total_issues"], 0)
        self.assertIn("fault_simulation", res)
        # Before human patch, LOAD-LIQUID-05 suffers full outage when 1TR-01A fails
        outage_ids = {x["anchor_id"] for x in res["fault_simulation"]["full_outage"]}
        self.assertIn("C-S11::LOAD-LIQUID-05", outage_ids)

    def test_05_safety_boundary_propose_patch_never_mutates_store(self) -> None:
        proposals = []
        before_patches = self.store.load_patches("project-c")
        self.assertEqual(len(before_patches), 0)

        res, _ = self.harness.execute_tool(
            "propose_topology_patch",
            {
                "op": "delete_edge",
                "target_anchor": "E-36-MISWIRED-B",
                "payload": {},
                "rationale": "测试安全边界：仅生成候选建议，绝不直接写入补丁库。",
            },
            proposals,
        )
        self.assertTrue(res["accepted_as_proposal"])
        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0]["status"], "pending_human_approval")
        # Confirm store was untouched
        after_patches = self.store.load_patches("project-c")
        self.assertEqual(len(after_patches), 0)

    def test_06_offline_replay_executes_real_tools_and_proposes_fixes(self) -> None:
        rep = self.harness.run_offline_replay()
        self.assertEqual(rep["mode"], "offline_replay")
        self.assertEqual(rep["usage"]["total_tokens"], 0)
        self.assertGreaterEqual(len(rep["trace"]), 8)
        self.assertEqual(len(rep["proposals"]), 4)
        self.assertIn("gemini-4-hydrogen", PROVIDER_PRESETS["gemini"]["default_model"])

    def test_07_live_run_rejects_empty_key_cleanly(self) -> None:
        old = os.environ.pop("GEMINI_API_KEY", None)
        try:
            with self.assertRaises(ValueError) as ctx:
                self.harness.run_live("请排查 project-c", provider="gemini", model="gemini-4-hydrogen", api_key="")
            self.assertIn("API Key", str(ctx.exception))
        finally:
            if old is not None:
                os.environ["GEMINI_API_KEY"] = old


if __name__ == "__main__":
    unittest.main()
