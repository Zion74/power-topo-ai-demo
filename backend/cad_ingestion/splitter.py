"""
Module 1: Multi-strategy CAD Sheet Splitter, Classifier, QA Checker & Renderer.

Handles heterogeneous real-world design institute CAD styles:
  1. Nested LWPOLYLINE frames without INSERT blocks (e.g., project-a)
  2. Mixed standard frames + frameless / exploded architecture diagrams + floor-line decoys (e.g., project-b)
  3. Multi-layered overlapping title blocks + batch-print plugin blocks (yct-*, _TSZ_PLOT_MARK) + catalog reconciliation (e.g., project-c)
"""

from __future__ import annotations

import json
import math
import os
import re
from collections import Counter, defaultdict, deque
from typing import Any, Dict, List, Optional, Tuple

import ezdxf
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.patches as patches
from ezdxf.addons.drawing import Frontend, RenderContext
from ezdxf.addons.drawing.matplotlib import MatplotlibBackend

plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "DejaVu Sans"]
plt.rcParams["axes.unicode_minus"] = False


# ---------------------------------------------------------------------------
# Geometry helpers
# ---------------------------------------------------------------------------

def box_iou(a: Tuple[float, float, float, float], b: Tuple[float, float, float, float]) -> float:
    ix0, iy0 = max(a[0], b[0]), max(a[1], b[1])
    ix1, iy1 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, ix1 - ix0) * max(0.0, iy1 - iy0)
    if inter <= 0:
        return 0.0
    aa = (a[2] - a[0]) * (a[3] - a[1])
    ba = (b[2] - b[0]) * (b[3] - b[1])
    return inter / max(1e-9, aa + ba - inter)


def box_containment(inner: Tuple[float, float, float, float], outer: Tuple[float, float, float, float]) -> float:
    ix0, iy0 = max(inner[0], outer[0]), max(inner[1], outer[1])
    ix1, iy1 = min(inner[2], outer[2]), min(inner[3], outer[3])
    inter = max(0.0, ix1 - ix0) * max(0.0, iy1 - iy0)
    ia = max(1e-9, (inner[2] - inner[0]) * (inner[3] - inner[1]))
    return inter / ia


def block_local_bbox(doc: ezdxf.document.Drawing, bname: str) -> Optional[Tuple[float, float, float, float]]:
    if bname not in doc.blocks:
        return None
    xs: List[float] = []
    ys: List[float] = []
    for e in doc.blocks[bname]:
        t = e.dxftype()
        try:
            if t == "LINE":
                xs.extend([e.dxf.start.x, e.dxf.end.x])
                ys.extend([e.dxf.start.y, e.dxf.end.y])
            elif t == "LWPOLYLINE":
                for p in e.get_points():
                    xs.append(p[0])
                    ys.append(p[1])
            elif t == "POLYLINE":
                for v in e.vertices:
                    xs.append(v.dxf.location.x)
                    ys.append(v.dxf.location.y)
        except Exception:
            pass
    if not xs:
        return None
    return (min(xs), min(ys), max(xs), max(ys))


# ---------------------------------------------------------------------------
# Text extraction & out-of-frame spatial clustering
# ---------------------------------------------------------------------------

def extract_all_texts(doc: ezdxf.document.Drawing) -> List[Dict[str, Any]]:
    msp = doc.modelspace()
    texts: List[Dict[str, Any]] = []
    for e in msp:
        t = e.dxftype()
        if t == "TEXT":
            val = (e.dxf.text or "").strip()
            if val:
                texts.append({
                    "text": val,
                    "x": round(float(e.dxf.insert.x), 1),
                    "y": round(float(e.dxf.insert.y), 1),
                    "height": round(float(e.dxf.get("height", 0.0)), 1),
                    "layer": e.dxf.layer,
                    "src": "TEXT",
                })
        elif t == "MTEXT":
            val = e.plain_text().strip().replace("\n", " | ")
            if val:
                texts.append({
                    "text": val,
                    "x": round(float(e.dxf.insert.x), 1),
                    "y": round(float(e.dxf.insert.y), 1),
                    "height": round(float(e.dxf.get("char_height", 0.0)), 1),
                    "layer": e.dxf.layer,
                    "src": "MTEXT",
                })
        elif t == "INSERT" and e.attribs:
            for a in e.attribs:
                val = (a.dxf.text or "").strip()
                if val:
                    texts.append({
                        "text": val,
                        "x": round(float(a.dxf.insert.x), 1),
                        "y": round(float(a.dxf.insert.y), 1),
                        "height": round(float(a.dxf.get("height", 0.0)), 1),
                        "layer": a.dxf.layer,
                        "src": f"ATTRIB:{e.dxf.name}:{a.dxf.tag}",
                    })
    return texts


def cluster_orphan_texts(
    orphans: List[Dict[str, Any]],
    cell_size: float = 12000.0,
    min_texts: int = 35,
    min_width: float = 18000.0,
    min_height: float = 12000.0,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Grid-based connected-component clustering to rescue frameless diagrams (e.g., project-b)."""
    if not orphans:
        return [], []
    grid: Dict[Tuple[int, int], List[int]] = defaultdict(list)
    for i, t in enumerate(orphans):
        gx = int(math.floor(t["x"] / cell_size))
        gy = int(math.floor(t["y"] / cell_size))
        grid[(gx, gy)].append(i)

    visited_cells = set()
    clusters = []
    remaining_annotations = []

    for cell in list(grid.keys()):
        if cell in visited_cells:
            continue
        q = deque([cell])
        visited_cells.add(cell)
        idxs = []
        while q:
            cx, cy = q.popleft()
            idxs.extend(grid[(cx, cy)])
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    nb = (cx + dx, cy + dy)
                    if nb in grid and nb not in visited_cells:
                        visited_cells.add(nb)
                        q.append(nb)
        pts = [orphans[i] for i in idxs]
        xs = [p["x"] for p in pts]
        ys = [p["y"] for p in pts]
        x0, x1 = min(xs) - 3500.0, max(xs) + 3500.0
        y0, y1 = min(ys) - 3500.0, max(ys) + 3500.0
        w, h = x1 - x0, y1 - y0
        if len(pts) >= min_texts and w >= min_width and h >= min_height:
            clusters.append({
                "bbox": (x0, y0, x1, y1),
                "source": "ORPHAN_CLUSTER",
                "detection_method": "orphan_cluster",
                "text_count": len(pts),
            })
        else:
            remaining_annotations.extend(pts)

    return clusters, remaining_annotations


# ---------------------------------------------------------------------------
# Frame detection + title/category extraction
# ---------------------------------------------------------------------------

RE_DOC_NO = re.compile(r"\b([A-Z]{2,5}[-_][A-Z0-9]{2,6}[-_][A-Z0-9]{2,5}[-_][0-9A-Z]{1,4}|\d{4,6}-\d{2,4}[A-Z]?-\d{2}-\d{2})\b")
RE_TITLE_WORDS = re.compile(r"(目录|设计说明|说明|材料表|设备表|电缆表|单线图|系统接线图|系统图|架构图|原理图|干线图|大样图|平面图|示意图|接线图|一次系统图|Cabinet)", re.I)


def infer_title_and_no(
    ftexts: List[Dict[str, Any]],
    bbox: Tuple[float, float, float, float],
    fallback_idx: int,
    project_id: str,
) -> Tuple[str, str, List[str]]:
    x0, y0, x1, y1 = bbox
    w, h = max(1.0, x1 - x0), max(1.0, y1 - y0)

    # Bottom-right title block region (standard Chinese/international CAD title block)
    br_texts = [t for t in ftexts if t["x"] >= x0 + 0.58 * w and t["y"] <= y0 + 0.26 * h]
    # Top title banner region (common on frameless architecture sheets)
    top_texts = [t for t in ftexts if t["y"] >= y1 - 0.20 * h]

    doc_no = ""
    for t in br_texts + ftexts:
        m = RE_DOC_NO.search(t["text"])
        if m:
            doc_no = m.group(1)
            break

    # Prioritize concise title-like strings in bottom-right title block first
    title = ""
    def pick_best(pool: List[Dict[str, Any]]) -> str:
        cands = []
        for t in pool:
            txt = t["text"].strip()
            if not txt or len(txt) > 38 or len(txt) < 3:
                continue
            if txt.startswith(("1.", "2.", "3.", "说明", "注：", "注:")):
                continue
            if RE_TITLE_WORDS.search(txt):
                score = 10
                if any(k in txt for k in ["目录", "设计说明", "系统图", "接线图", "单线图", "干线图", "架构图", "大样图", "电缆表", "材料表", "原理图", "示意图"]):
                    score += 10
                if t["height"] >= 350:
                    score += 4
                # Avoid picking a catalog table row as the title of a catalog sheet
                if "目录" in txt:
                    score += 15
                cands.append((score, -len(txt), txt))
        if cands:
            cands.sort(reverse=True)
            return cands[0][2]
        return ""

    # Special rule: if sheet clearly contains a catalog header in BR or top, it's a catalog sheet!
    all_joined_short = [t["text"] for t in ftexts if len(t["text"]) <= 25]
    if any("图纸目录" in s or "施工图目录" in s for s in all_joined_short):
        for s in [t["text"] for t in br_texts] + all_joined_short:
            if "图纸目录" in s and len(s) <= 25:
                title = s
                break
        if not title:
            title = "电源专业图纸目录"

    if not title:
        title = pick_best(br_texts)
    if not title:
        title = pick_best(top_texts)
    if not title:
        title = pick_best(ftexts)

    # Disambiguation hints for unlabeled LV/UPS detail sheets (project-a & project-c #27-#58)
    hints: List[str] = []
    if project_id == "project-a":
        # Extract room/PMD code like DC1-LVSBR201-PMD02
        pmd_hits = Counter()
        for t in ftexts:
            m = re.search(r"(DC1-LVSBR\d{3}-PMD\d{2}|LVSBR\d{3})", t["text"])
            if m:
                pmd_hits[m.group(1)] += 1
        top_pmd = pmd_hits.most_common(1)[0][0] if pmd_hits else f"Sheet-{fallback_idx:02d}"
        if not title or title == "AGCC-JKT-IPM Cabinet":
            title = f"{top_pmd} 低压配电与UPS一次系统图"
        else:
            title = f"{top_pmd} {title}"
        if not doc_no:
            doc_no = f"PA-{fallback_idx:02d}"
    elif not title:
        # Infer from dominant equipment keywords
        txt_all = " ".join(t["text"] for t in ftexts)
        if "600KVA" in txt_all.upper() or "UPS" in txt_all.upper():
            title = f"0.4kV 低压及 600kVA UPS 配电系统详图 #{fallback_idx:02d}"
            hints.append("missing_title_inferred_ups")
        elif "无功电度" in txt_all or "开关柜用途" in txt_all or "开 关 柜 用 途" in txt_all:
            title = f"0.4kV 低压开关柜系统详图 #{fallback_idx:02d}"
            hints.append("missing_title_inferred_lv")
        elif "铜带" in txt_all or "桥架" in txt_all or "接地" in txt_all:
            title = f"安装与接地大样图 #{fallback_idx:02d}"
            hints.append("missing_title_inferred_detail")
        else:
            title = f"未命名子图 #{fallback_idx:02d}"
            hints.append("missing_title")

    if not doc_no:
        doc_no = f"{project_id.upper()}-S{fallback_idx:02d}"
        hints.append("missing_doc_no")

    return doc_no, title, hints


def classify_sheet(title: str, ftexts: List[Dict[str, Any]]) -> Tuple[str, str, bool]:
    """Return (category_code, category_label_zh, selected_for_topology)."""
    joined_head = title + " " + " ".join(t["text"] for t in ftexts[:40])
    joined_all = title + " " + " ".join(t["text"] for t in ftexts)

    if any(k in title for k in ["目录"]):
        return "catalog", "图纸目录", False
    if any(k in title for k in ["设计说明", "图例"]):
        return "notes", "设计说明/图例", False
    if any(k in title for k in ["大样图", "桥架", "线槽", "支架"]):
        return "detail_install", "安装大样图", False
    if any(k in title for k in ["材料表", "设备表", "清单"]):
        return "material_table", "设备/材料表", False
    if any(k in title for k in ["平面图", "布置图"]):
        return "layout_plan", "机房平面图", False
    if any(k in title for k in ["电缆表"]):
        return "cable_schedule", "电缆/回路清册", True
    if any(k in title for k in ["系统图", "接线图", "单线图", "干线图", "架构图", "原理图", "示意图", "UPS", "巴拿马", "直流", "高压", "低压", "柴发", "列头柜", "辅助变"]):
        return "power_sld", "配电系统图", True
    # Fallback by content
    if sum(1 for k in ["UPS", "10kV", "0.4kV", "母联", "断路器", "进线", "变压器", "巴拿马", "列头柜"] if k in joined_all) >= 2:
        return "power_sld", "配电系统图", True
    return "other", "其他/待人工复核", False


# ---------------------------------------------------------------------------
# Overview & single-sheet PNG rendering
# ---------------------------------------------------------------------------

def render_overview_png(
    doc: ezdxf.document.Drawing,
    sheets: List[Dict[str, Any]],
    out_png: str,
    project_name: str,
) -> None:
    """Fast lightweight vector overview of all detected sheet boxes + entity scatter."""
    fig, ax = plt.subplots(figsize=(15, 9), dpi=130, facecolor="#F8FAFC")
    ax.set_facecolor("#FFFFFF")

    # Draw lightweight background lines sample so user sees real CAD geometry inside boxes
    msp = doc.modelspace()
    step = max(1, len(msp) // 6500)
    xs_all: List[float] = []
    ys_all: List[float] = []
    for idx, e in enumerate(msp):
        if idx % step != 0:
            continue
        t = e.dxftype()
        try:
            if t == "LINE":
                x0, y0 = e.dxf.start.x, e.dxf.start.y
                x1, y1 = e.dxf.end.x, e.dxf.end.y
                ax.plot([x0, x1], [y0, y1], color="#CBD5E1", linewidth=0.45, zorder=1)
                xs_all.extend([x0, x1]); ys_all.extend([y0, y1])
            elif t == "LWPOLYLINE":
                pts = list(e.get_points())
                if len(pts) >= 2:
                    px = [p[0] for p in pts]; py = [p[1] for p in pts]
                    ax.plot(px, py, color="#94A3B8", linewidth=0.45, zorder=1)
                    xs_all.extend(px); ys_all.extend(py)
        except Exception:
            pass

    color_map = {
        "power_sld": ("#1D4ED8", "#DBEAFE"),
        "cable_schedule": ("#059669", "#D1FAE5"),
        "catalog": ("#7C3AED", "#EDE9FE"),
        "notes": ("#64748B", "#F1F5F9"),
        "detail_install": ("#94A3B8", "#F1F5F9"),
        "material_table": ("#64748B", "#F1F5F9"),
        "other": ("#D97706", "#FEF3C7"),
    }

    for sh in sheets:
        x0, y0, x1, y1 = sh["bbox_cad"]
        ec, fc = color_map.get(sh["category"], ("#475569", "#F1F5F9"))
        ls = "--" if sh["detection_method"] == "orphan_cluster" else "-"
        if sh["detection_method"] == "orphan_cluster":
            ec, fc = ("#D97706", "#FEF3C7")
        rect = patches.Rectangle(
            (x0, y0), x1 - x0, y1 - y0,
            linewidth=1.8 if sh["selected_for_topology"] else 1.2,
            linestyle=ls, edgecolor=ec, facecolor=fc, alpha=0.35, zorder=3
        )
        ax.add_patch(rect)
        ax.text(
            x0 + (x1 - x0) * 0.5, y0 + (y1 - y0) * 0.5,
            f"#{sh['index']:02d}",
            ha="center", va="center", fontsize=8.5, fontweight="bold", color=ec,
            bbox=dict(boxstyle="round,pad=0.18", facecolor="white", edgecolor=ec, alpha=0.92, lw=0.8),
            zorder=5
        )
        xs_all.extend([x0, x1]); ys_all.extend([y0, y1])

    if xs_all and ys_all:
        pad_x = (max(xs_all) - min(xs_all)) * 0.03
        pad_y = (max(ys_all) - min(ys_all)) * 0.04
        ax.set_xlim(min(xs_all) - pad_x, max(xs_all) + pad_x)
        ax.set_ylim(min(ys_all) - pad_y, max(ys_all) + pad_y)
    ax.set_aspect("equal", adjustable="datalim")
    ax.set_title(
        f"{project_name} — 自动拆分总览（共 {len(sheets)} 张子图 | 蓝色=配电系统图 | 虚线橙=无框聚类挽救 | 灰/紫=目录说明大样）",
        fontsize=12, fontweight="bold", color="#0F172A", pad=12
    )
    ax.tick_params(labelsize=7, colors="#64748B")
    for spine in ax.spines.values():
        spine.set_edgecolor("#CBD5E1")
    plt.tight_layout()
    fig.savefig(out_png, dpi=130, facecolor="#F8FAFC")
    plt.close(fig)


def _entity_near_bbox(e, x0: float, y0: float, x1: float, y1: float, pad: float = 600.0) -> bool:
    """Fast spatial pre-filter so rendering 1 sheet out of an 84k-entity CAD file only draws ~1-2% of entities."""
    t = e.dxftype()
    try:
        if t == "LINE":
            sx, sy = e.dxf.start.x, e.dxf.start.y
            ex, ey = e.dxf.end.x, e.dxf.end.y
            return (max(sx, ex) >= x0 - pad and min(sx, ex) <= x1 + pad and
                    max(sy, ey) >= y0 - pad and min(sy, ey) <= y1 + pad)
        if t in ("TEXT", "MTEXT", "INSERT", "ACAD_TABLE"):
            pt = e.dxf.insert
            return (x0 - pad <= pt.x <= x1 + pad) and (y0 - pad <= pt.y <= y1 + pad)
        if t in ("CIRCLE", "ARC", "ELLIPSE"):
            pt = e.dxf.center
            return (x0 - pad <= pt.x <= x1 + pad) and (y0 - pad <= pt.y <= y1 + pad)
        if t == "POINT":
            pt = e.dxf.location
            return (x0 - pad <= pt.x <= x1 + pad) and (y0 - pad <= pt.y <= y1 + pad)
        if t == "LWPOLYLINE":
            pts = list(e.get_points())
            if not pts:
                return False
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            return (max(xs) >= x0 - pad and min(xs) <= x1 + pad and
                    max(ys) >= y0 - pad and min(ys) <= y1 + pad)
        if t == "SPLINE":
            pts = list(e.control_points)
            if not pts:
                return False
            return (x0 - pad <= pts[0][0] <= x1 + pad) and (y0 - pad <= pts[0][1] <= y1 + pad)
        if t in ("HATCH", "SOLID", "3DFACE", "WIPEOUT"):
            return False
    except Exception:
        return False
    return False


def render_single_sheet_png(
    doc: ezdxf.document.Drawing,
    bbox: Tuple[float, float, float, float],
    out_png: str,
    dpi: int = 140,
) -> None:
    """Render a crisp, full-bleed, zero-crosstalk single-sheet PNG cropped strictly to bbox."""
    from PIL import Image, ImageChops

    x0, y0, x1, y1 = bbox
    w, h = max(1.0, x1 - x0), max(1.0, y1 - y0)
    aspect = max(0.55, min(2.6, w / h))
    fig_w = 14.0
    fig_h = fig_w / aspect

    fig = plt.figure(figsize=(fig_w, fig_h), dpi=dpi, facecolor="#0B1220")
    ax = fig.add_axes([0, 0, 1, 1], facecolor="#0B1220")
    ctx = RenderContext(doc)
    out = MatplotlibBackend(ax)
    frontend = Frontend(ctx, out)
    subset = [e for e in doc.modelspace() if _entity_near_bbox(e, x0, y0, x1, y1, pad=600.0)]
    frontend.draw_entities(subset)
    out.finalize()
    ax.set_xlim(x0 - w * 0.005, x1 + w * 0.005)
    ax.set_ylim(y0 - h * 0.005, y1 + h * 0.005)
    ax.axis("off")
    fig.savefig(out_png, dpi=dpi, facecolor="#0B1220")
    plt.close(fig)

    # Auto-trim any residual uniform dark border so the sheet fills 100% edge-to-edge
    im = Image.open(out_png).convert("RGB")
    bg = Image.new("RGB", im.size, (11, 18, 32))
    diff = ImageChops.difference(im, bg)
    crop_box = diff.getbbox()
    if crop_box:
        cx0 = max(0, crop_box[0] - 12)
        cy0 = max(0, crop_box[1] - 12)
        cx1 = min(im.width, crop_box[2] + 12)
        cy1 = min(im.height, crop_box[3] + 12)
        im.crop((cx0, cy0, cx1, cy1)).save(out_png)


# ---------------------------------------------------------------------------
# Main Project Ingestion Pipeline
# ---------------------------------------------------------------------------

def ingest_project(
    project_id: str,
    project_label: str,
    dxf_path: str,
    out_manifest_dir: str,
    out_render_dir: str,
    render_sheet_indices: Optional[List[int]] = None,
    render_first_n_sld: int = 4,
    text_index_path: Optional[str] = None,
) -> Dict[str, Any]:
    os.makedirs(out_manifest_dir, exist_ok=True)
    proj_render_dir = os.path.join(out_render_dir, project_id)
    os.makedirs(proj_render_dir, exist_ok=True)

    doc = ezdxf.readfile(dxf_path)
    msp = doc.modelspace()
    texts = extract_all_texts(doc)

    # Step 1: Collect candidate frames (INSERT + LWPOLYLINE)
    raw_candidates = []
    bcache: Dict[str, Optional[Tuple[float, float, float, float]]] = {}
    ignored_decoy_frames = 0

    for e in msp:
        t = e.dxftype()
        if t == "INSERT":
            bn = e.dxf.name
            if bn not in bcache:
                bcache[bn] = block_local_bbox(doc, bn)
            bb = bcache[bn]
            if not bb:
                continue
            sx = float(e.dxf.get("xscale", 1.0))
            sy = float(e.dxf.get("yscale", 1.0))
            ix, iy = float(e.dxf.insert.x), float(e.dxf.insert.y)
            x0, x1 = min(ix + bb[0] * sx, ix + bb[2] * sx), max(ix + bb[0] * sx, ix + bb[2] * sx)
            y0, y1 = min(iy + bb[1] * sy, iy + bb[3] * sy), max(iy + bb[1] * sy, iy + bb[3] * sy)
            w, h = x1 - x0, y1 - y0
            aspect = w / max(1.0, h)
            if w >= 35000 and h >= 25000 and 0.6 <= aspect <= 3.0:
                if "yct-" in bn.lower():
                    prio = 2
                elif any(k in bn for k in ["图框", "A1", "A0", "A2"]):
                    prio = 4
                else:
                    prio = 3
                raw_candidates.append((x0, y0, x1, y1, prio, f"INSERT:{bn}@{e.dxf.layer}", "insert_block"))
        elif t == "LWPOLYLINE":
            pts = list(e.get_points())
            if 4 <= len(pts) <= 6:
                xs = [p[0] for p in pts]
                ys = [p[1] for p in pts]
                x0, x1 = min(xs), max(xs)
                y0, y1 = min(ys), max(ys)
                w, h = x1 - x0, y1 - y0
                aspect = w / max(1.0, h)
                lyr = e.dxf.layer
                if w >= 35000 and h >= 25000 and 0.6 <= aspect <= 3.0:
                    if "楼层" in lyr:
                        ignored_decoy_frames += 1
                        continue
                    prio = 3 if lyr in ("TEL_TITLE", "细实线", "BORDER", "_TSZ_PLOT_MARK") else 1
                    raw_candidates.append((x0, y0, x1, y1, prio, f"POLY@{lyr}", "lwpolyline_rect"))

    # Step 2: Spatial IoU & containment deduplication
    raw_candidates.sort(key=lambda r: (-r[4], -((r[2] - r[0]) * (r[3] - r[1]))))
    kept_frames = []
    deduped_count = 0
    for cand in raw_candidates:
        box_c = cand[:4]
        is_dup = False
        for k in kept_frames:
            box_k = k[:4]
            if box_iou(box_c, box_k) > 0.62 or box_containment(box_c, box_k) > 0.82:
                is_dup = True
                break
        if is_dup:
            deduped_count += 1
        else:
            kept_frames.append(cand)

    # Step 3: Check orphan texts outside all detected frames -> spatial cluster fallback!
    orphans = [
        t for t in texts
        if not any(f[0] - 500 <= t["x"] <= f[2] + 500 and f[1] - 500 <= t["y"] <= f[3] + 500 for f in kept_frames)
    ]
    rescued_clusters, stray_annotations = cluster_orphan_texts(orphans)
    for cl in rescued_clusters:
        x0, y0, x1, y1 = cl["bbox"]
        kept_frames.append((x0, y0, x1, y1, 0, cl["source"], "orphan_cluster"))

    # Step 3b: Adaptive-scale fallback for unfamiliar drawing units (e.g., 1:1 mm, meters, or single-sheet DXF)
    adaptive_fallback_used = False
    if not kept_frames:
        xs_fb = [t["x"] for t in texts]
        ys_fb = [t["y"] for t in texts]
        if not xs_fb:
            for e in msp:
                if e.dxftype() == "LINE":
                    xs_fb.extend([e.dxf.start.x, e.dxf.end.x])
                    ys_fb.extend([e.dxf.start.y, e.dxf.end.y])
        if xs_fb and ys_fb:
            span_x = max(10.0, max(xs_fb) - min(xs_fb))
            span_y = max(10.0, max(ys_fb) - min(ys_fb))
            # Retry adaptive clustering first if there are multiple dispersed diagrams in non-mm units
            ad_clusters, ad_stray = cluster_orphan_texts(
                texts,
                cell_size=max(50.0, max(span_x, span_y) * 0.08),
                min_texts=min(15, max(3, len(texts) // 4)),
                min_width=max(20.0, span_x * 0.06),
                min_height=max(20.0, span_y * 0.06),
            )
            if ad_clusters:
                for cl in ad_clusters:
                    x0, y0, x1, y1 = cl["bbox"]
                    kept_frames.append((x0, y0, x1, y1, 0, "ADAPTIVE_CLUSTER", "orphan_cluster"))
                stray_annotations = ad_stray
                rescued_clusters = ad_clusters
                adaptive_fallback_used = True
            else:
                pad_x = max(5.0, span_x * 0.04)
                pad_y = max(5.0, span_y * 0.04)
                kept_frames.append((min(xs_fb) - pad_x, min(ys_fb) - pad_y, max(xs_fb) + pad_x, max(ys_fb) + pad_y, 0, "FULL_EXTENTS", "orphan_cluster"))
                stray_annotations = []
                adaptive_fallback_used = True

    # Reading-order sort: top-to-bottom row bands, left-to-right
    kept_frames.sort(key=lambda r: (-round(r[1] / 30000.0), r[0]))

    # Step 4: Build per-sheet metadata, classify, detect duplicates
    sheets: List[Dict[str, Any]] = []
    title_seen = Counter()
    catalog_listed_numbers = set()

    for idx, f in enumerate(kept_frames, start=1):
        x0, y0, x1, y1, prio, src, method = f
        ftexts = [t for t in texts if x0 - 400 <= t["x"] <= x1 + 400 and y0 - 400 <= t["y"] <= y1 + 400]
        doc_no, title, hints = infer_title_and_no(ftexts, (x0, y0, x1, y1), idx, project_id)
        cat_code, cat_zh, sel = classify_sheet(title, ftexts)

        # If catalog sheet, parse listed sheet drawing numbers to cross-check completeness!
        if cat_code == "catalog":
            for t in ftexts:
                m = RE_DOC_NO.search(t["text"])
                if m:
                    catalog_listed_numbers.add(m.group(1))

        qa_flags = list(hints)
        if method == "orphan_cluster":
            qa_flags.append("frameless_cluster_review")
        if len(ftexts) < 15:
            qa_flags.append("low_text_density")

        title_seen[title] += 1
        sheets.append({
            "sheet_id": f"{project_id}-S{idx:02d}",
            "index": idx,
            "doc_no": doc_no,
            "title": title,
            "category": cat_code,
            "category_label": cat_zh,
            "selected_for_topology": sel,
            "human_review_status": "needs_review" if qa_flags else "auto_approved",
            "detection_method": method,
            "frame_source": src,
            "bbox_cad": [round(x0, 1), round(y0, 1), round(x1, 1), round(y1, 1)],
            "size_cad": [round(x1 - x0), round(y1 - y0)],
            "text_count": len(ftexts),
            "qa_flags": qa_flags,
            "preview_png": None,
        })

    # Disambiguate duplicate titles and flag them
    title_counter_run = Counter()
    for sh in sheets:
        if title_seen[sh["title"]] > 1:
            title_counter_run[sh["title"]] += 1
            sh["qa_flags"].append("duplicate_title")
            sh["title"] = f"{sh['title']} (副本{title_counter_run[sh['title']]})"
            sh["human_review_status"] = "needs_review"

    # Step 5: Project-level QA summary
    project_qa: List[Dict[str, Any]] = []
    if deduped_count > 0:
        project_qa.append({
            "severity": "info",
            "code": "OVERLAPPING_FRAMES_DEDUPED",
            "message": f"自动识别并去重了 {deduped_count} 个重叠图框（含双层内外框或批量打印插件 yct 框），防止同一子图重复拆分。",
        })
    if ignored_decoy_frames > 0:
        project_qa.append({
            "severity": "info",
            "code": "DECOY_FRAMES_FILTERED",
            "message": f"已自动过滤 {ignored_decoy_frames} 个建筑“楼层线”干扰矩形框。",
        })
    if rescued_clusters:
        project_qa.append({
            "severity": "warning",
            "code": "FRAMELESS_SHEETS_RESCUED",
            "message": f"检测到 {len(rescued_clusters)} 处标准图框之外的高密度无框/炸开图纸（共含 {sum(c['text_count'] for c in rescued_clusters)} 条文本），已通过空间聚类自动挽救，请人工核对切图边界后放行。",
        })
    if stray_annotations:
        sample_stray = list(dict.fromkeys(a["text"] for a in stray_annotations))[:4]
        project_qa.append({
            "severity": "warning",
            "code": "ORPHAN_ANNOTATIONS_OUTSIDE_FRAMES",
            "message": f"发现 {len(stray_annotations)} 条图框外游离批注（如 {sample_stray}），已隔离防止污染配电系统图解析。",
        })
    if catalog_listed_numbers and len(catalog_listed_numbers) != len(sheets):
        project_qa.append({
            "severity": "warning",
            "code": "CATALOG_COUNT_MISMATCH",
            "message": f"图纸目录页共列出 {len(catalog_listed_numbers)} 个图号，当前 CAD 文件实拆 {len(sheets)} 张子图（可能存在分册未放入或目录未更新），建议人工核对缺失图纸。",
        })
    if adaptive_fallback_used:
        project_qa.append({
            "severity": "warning",
            "code": "ADAPTIVE_UNIT_FALLBACK",
            "message": "该图纸未采用常见 1:100 毫米标准图框比例，系统已自动启用自适应比例聚类/全图兜底拆分，请人工确认切图边界。",
        })

    # Step 6: Render Overview PNG + Selected Single-Sheet High-Res PNGs
    overview_rel = f"renders/{project_id}/overview.png"
    render_overview_png(doc, sheets, os.path.join(out_render_dir, project_id, "overview.png"), project_label)

    # Determine which sheets to render at high resolution
    to_render = set(render_sheet_indices or [])
    if not to_render:
        sld_count = 0
        for sh in sheets:
            if sh["selected_for_topology"] and sld_count < render_first_n_sld:
                to_render.add(sh["index"])
                sld_count += 1
            elif sh["detection_method"] == "orphan_cluster" and len(to_render) < render_first_n_sld + 2:
                to_render.add(sh["index"])

    for sh in sheets:
        if sh["index"] in to_render:
            fname = f"sheet_{sh['index']:02d}.png"
            render_single_sheet_png(doc, tuple(sh["bbox_cad"]), os.path.join(proj_render_dir, fname))
            sh["preview_png"] = f"renders/{project_id}/{fname}"

    cat_counts = Counter(sh["category_label"] for sh in sheets)
    manifest = {
        "project_id": project_id,
        "project_label": project_label,
        "source_file": os.path.basename(dxf_path),
        "stats": {
            "total_entities": len(msp),
            "total_texts": len(texts),
            "total_sheets": len(sheets),
            "power_sld_count": sum(1 for s in sheets if s["selected_for_topology"]),
            "filtered_out_count": sum(1 for s in sheets if not s["selected_for_topology"]),
            "deduped_frames": deduped_count,
            "rescued_frameless_sheets": len(rescued_clusters),
            "orphan_annotations": len(stray_annotations),
            "category_breakdown": dict(cat_counts),
        },
        "overview_png": overview_rel,
        "project_qa": project_qa,
        "sheets": sheets,
    }

    out_json = os.path.join(out_manifest_dir, f"{project_id}.json")
    with open(out_json, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)

    # Optionally sync vector text index so Agent Harness can immediately search newly imported projects
    if text_index_path:
        try:
            idx_data: Dict[str, Any] = {}
            if os.path.exists(text_index_path):
                with open(text_index_path, "r", encoding="utf-8") as tf:
                    idx_data = json.load(tf)
            proj_buckets: Dict[str, Any] = {}
            for sh in sheets:
                x0, y0, x1, y1 = sh["bbox_cad"]
                ft = [t["text"] for t in texts if x0 - 400 <= t["x"] <= x1 + 400 and y0 - 400 <= t["y"] <= y1 + 400]
                proj_buckets[sh["sheet_id"]] = {
                    "title": sh["title"],
                    "doc_no": sh["doc_no"],
                    "category": sh["category_label"],
                    "unique_texts": list(dict.fromkeys(ft))[:260],
                }
            if stray_annotations:
                proj_buckets["_ORPHAN_ANNOTATIONS"] = {
                    "title": "图框外游离批注/审图修改说明",
                    "doc_no": "ORPHAN",
                    "category": "框外批注",
                    "unique_texts": list(dict.fromkeys(a["text"] for a in stray_annotations))[:120],
                }
            idx_data[project_id] = proj_buckets
            with open(text_index_path, "w", encoding="utf-8") as tf:
                json.dump(idx_data, tf, ensure_ascii=False)
        except Exception:
            pass

    return manifest


if __name__ == "__main__":
    ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    MANIFEST_DIR = os.path.join(ROOT, "data", "manifests")
    RENDER_DIR = os.path.join(ROOT, "data", "renders")

    projects = [
        ("project-a", "Project A：海外印尼雅加达 IPM 低压与 UPS 系统图", r"D:\OneDrive\研究生\实习\简历\面试纪要\釜固\产品经理岗位考核作业\samples\project-a.dxf", [1, 3]),
        ("project-b", "Project B：巴拿马 270V 全直流与 10kV/辅助变系统图", r"C:\Users\ikun\.gemini\antigravity\brain\88974532-9950-4aec-899c-eb328b9f82f6\scratch\pm_cad\project-b.dxf", [17, 30, 31]),
        ("project-c", "Project C：大型数据中心 10kV→0.4kV→UPS→列头柜全套施工图", r"C:\Users\ikun\.gemini\antigravity\brain\88974532-9950-4aec-899c-eb328b9f82f6\scratch\pm_cad\project-c.dxf", [11, 15, 17, 19, 20]),
    ]

    for pid, plabel, path, r_idx in projects:
        print(f"Running Module 1 ingestion on {pid}...")
        m = ingest_project(pid, plabel, path, MANIFEST_DIR, RENDER_DIR, render_sheet_indices=r_idx)
        print("  stats:", m["stats"])
        for qa in m["project_qa"]:
            print(f"  QA [{qa['severity']}]: {qa['message']}")
    print("ALL_3_PROJECTS_INGESTED_OK")
