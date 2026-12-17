# PowerTopo — 数据中心配电系统图解析与拓扑追踪原型

基于三套真实 CAD 样本（`project-a.dxf`、`project-b.dwg`、`project-c.dwg`）开发的配电图纸整理、拓扑追踪、停电模拟与人工校对原型。

---

## 一、快速启动（无需配置任何外部 API Key）

Web 工作台后端仅用 Python 3.10+ 标准库，不装额外依赖也能直接跑通全部预置演示：

```bash
python app.py
```

默认打开 `http://127.0.0.1:8765`（如需指定端口：`python app.py --port 8765 --no-browser`）。

运行 12 项核心单元测试（涵盖图引擎防反送电、停电/失冗余判定、重跑保留人工补丁、Agent 安全边界）：

```bash
python -m unittest discover -s tests -v
```

如果需要在网页上**现场上传新的 `.dxf`/`.dwg` 图纸**，或者重跑模块 1 拆图脚本、实连 Gemini API，再按需安装可选依赖：

```bash
pip install -r requirements.txt
```

> 说明：上传 `.dwg` 文件需要本机有开源 LibreDWG（`dwg2dxf`）；没有安装时可直接上传 `.dxf` 文件。

---

## 二、页面怎么逛（按顶部 4 个 Tab 顺着看）

1. **导入与拆图（默认首页）**
   - 可直接拖入新的 `.dxf`/`.dwg` 文件现场拆图；
   - 也可切换预置的 `project-c`、`project-b`、`project-a` 三套真图，看自动拆分总览、质检提醒（如 75 重叠框去重、B 项 17 张无框图聚类捞回、C 项目录 107 vs 63 缺页告警），支持按关键词搜图、筛「已出高清图」，以及人工放行或排除解析。

2. **供电溯源与试停电（画布三模式直接操作）**
   - **查电溯源**：点任意设备，蓝色流动路径直接追到顶部电源，右侧同步显示原图橙框定位；
   - **试停电实验**：直接在供电图上点选任意多个开关（拉开常闭 / 合上常开）或设备（模拟故障），想叠几个叠几个，右侧实时区分彻底断电（红）和失去冗余（橙），也提供 3 组快捷演练；
   - **图上直接改**：点设备直接改名称/类型/开关常态/容量，或点「从这里拉一条新连线 →」两点可视化连线；直接点任意连线可删除或确认跨页拼接，改动自动写进永久补丁层。

3. **检查隐患与修正**
   - 自动跑 5 类一致性检查，初始会报出 3 个真实隐患（`S20` 原图跨页笔误 `接至接至1AH12A`、`S11` 液冷集群伪双路共源、备用柜 `2AH11B`）；
   - 逐条修完后隐患清零，回 Tab 2 再停 1# 变压器，液冷集群已不会断电；
   - 点右上角 **「重新解析底层图纸（验证修改还在）」**，底图快照刷新，人工补丁自动按稳定 `anchor_id` 重放保留。

4. **AI 探索助手（BYOK 多模型 + 零 Key 离线回放）**
   - 没填 Key 也能直接点 **「无 Key 离线回放演示」**，后台实时调用 5 个本地工具展示取证轨迹，右侧点「采纳」即可写入补丁层（AI 只有建议权，不能直接改库）；
   - 有 API Key 时可选 Google Gemini（默认 `gemini-4-hydrogen`）、OpenAI、DeepSeek 或自定义兼容接口实跑。

---

## 三、运行截图预览

| 1. 导入与拆图（现场上传 + 3 套真图质检） | 2. 查电溯源与原图橙框定位 |
| :---: | :---: |
| ![导入与拆图](docs/screenshots/01_tab1_import_split.png) | ![查电溯源](docs/screenshots/02_tab2_trace_loupe.png) |

| 3. 试停电实验（图上直点多开关叠加） | 4. 图上直接改（点设备/连线直接编辑） |
| :---: | :---: |
| ![试停电实验](docs/screenshots/03_tab2_experiment_mode.png) | ![图上直接改](docs/screenshots/04_tab2_visual_edit_mode.png) |

| 5. 隐患检查与重跑保留人工补丁 | 6. AI 探索助手（透明工具轨迹 + 人工审批） |
| :---: | :---: |
| ![检查隐患与修正](docs/screenshots/05_tab3_review_issues.png) | ![AI 探索助手](docs/screenshots/06_tab4_agent_harness.png) |

---

## 四、相关文档与目录结构

- 设计与复盘文档：[docs/DESIGN_AND_RETROSPECTIVE.md](docs/DESIGN_AND_RETROSPECTIVE.md)
- AI 使用过程、模型与成本说明：[docs/AI_COLLABORATION_AND_THINKING_LOG.md](docs/AI_COLLABORATION_AND_THINKING_LOG.md)
- 需求与架构规划：[docs/PRD.md](docs/PRD.md)

```text
power-topo-demo/
├── app.py                                      # 启动入口
├── requirements.txt                            # 可选依赖（演示与离线回放零依赖）
├── README.md
├── docs/
│   ├── DESIGN_AND_RETROSPECTIVE.md             # 设计与复盘
│   ├── AI_COLLABORATION_AND_THINKING_LOG.md    # AI 使用过程与成本兜底说明
│   ├── PRD.md                                  # 需求与模块规划
│   └── screenshots/                            # 6 张运行截图
├── backend/
│   ├── cad_ingestion/splitter.py               # 模块 1：多策略拆图、无框聚类、分类与渲染
│   ├── topology_extractor/extractor.py         # 模块 2：Project C 五张核心图拓扑与跨页拼接
│   ├── state_store/store.py                    # 模块 4：Raw + HumanPatch 双层存储
│   ├── power_engine/engine.py                  # 模块 3：有向溯源、停电模拟与 5 类校验
│   ├── agent_harness/harness.py                # 轻量多模型 Agent Harness（5 个本地工具 + 离线回放）
│   └── api/server.py                           # HTTP API 与静态文件服务
├── frontend/
│   └── index.html                              # 交互工作台前端
├── data/
│   ├── cad_text_index.json                     # 三套真图矢量文字与框外批注索引
│   ├── manifests/                              # A/B/C 拆图结果清单
│   ├── renders/                                # 总览图与高清切片 PNG
│   ├── topology/                               # Project C 原始解析拓扑
│   └── patches/                                # 人工补丁存储
└── tests/
    ├── test_power_engine_and_patches.py        # 图引擎与重跑保留单测
    └── test_agent_harness.py                   # Agent 工具与安全边界单测
```
