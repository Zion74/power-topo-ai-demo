# PowerTopo AI — 数据中心配电系统图智能解析与拓扑追踪原型

> 产品经理岗位考核作业交付项目（含完整源码、3 套真实 CAD 样本预跑拆分结果、Project C 五张关联系统图全链路拓扑、自动化测试与设计与复盘文档）

## 一、项目亮点与覆盖范围

本原型系统围绕数据中心供配电拓扑落地中的四个真实痛点构建端到端闭环：

1. **模块 1 · 多风格 CAD 通用拆图、分类与质检（全量覆盖 `project-a` / `project-b` / `project-c` 3 套真图）**
   - 同时适配无图框块的双层嵌套矩形框（`project-a`，19 张）、53% 文本位于图框外的无框/炸开架构图与 `楼层线` 干扰框（`project-b`，空间聚类挽救 17 张无框图，共 34 张）、以及重叠批量打印插件 `yct-*` 框与目录缺页对账（`project-c`，去重 75 个重叠框得 63 张，自动发现目录 107 项与实拆 63 张不一致、隔离 8 条框外批注）。
   - 支持界面一键人工勾选“纳入解析 / 忽略过滤 / 确认放行”。
2. **模块 2 · 配电拓扑解析、表格回路提取与跨页拼接（精做 `project-c` 5 张强关联核心系统图）**
   - 贯通 **10kV 市电/柴发并机柜 (`S15`) → 10kV 市电一段 (`S19`) & 二段 (`S20`) 五断路器三合二连锁 → 2500kVA 变压器 → 0.4kV 2N 低压母联与 600kVA UPS/维修旁路 (`S17`) → 表格化列头柜干线表 (`S11`)** 五级完整链路。
   - 自动清洗原图跨页笔误（如 `接至接至1AH12A`）并标注为低置信度待人工确认项；每个节点保留源图号与归一化坐标锚点，支持点击拓扑直接高亮原图位置。
3. **模块 3 · 电气物理合规的上游溯源、停电/去冗余仿真与 5 类一致性校验**
   - 严格执行常开开关（`NO`）阻断、单向馈电防反送电（变压器/UPS/ATS）及独立根电源集合判定；准确区分**完全停电**与**失去冗余（双路变单路 / 仅柴发后备维持）**。
   - 自动扫描 5 类缺陷：无源负载、待确认跨图引用/悬空端点、孤立设备/开关单侧异常、不经常开隔离的异常环路、伪双路共源冲突（真实检出液冷列头柜 `LOAD-LIQUID-05` 共源缺陷）。
4. **模块 4 · 原图对照 Web 工作台与“原始层 + 人工补丁层”增量保留闭环**
   - 采用双层数据架构（`raw_topology.json` + 按稳定业务锚点 `anchor_id` 持久化的 `human_patches.json`）。
   - 支持界面修改节点/开关常态、增删边、确认/拒绝跨图拼接、加白名单，并提供**“重新解析底层图纸”**按钮，实时验证重跑解析后所有人工修正 100% 自动重放保留。
5. **扩展亮点 · 透明可控的多模型 BYOK Agent Harness（「AI 探索助手」）**
   - 摒弃黑盒多智能体框架，自研轻量透明 Agent Harness：用户可自由选择厂商（**Google Gemini 4** / OpenAI / DeepSeek / OpenRouter 或自定义兼容接口）与任意模型（默认 `gemini-4-hydrogen`，通过官方 `google-genai` Interactions API 调用，其余厂商走标准 OpenAI 兼容 Tool-Use）。
   - 开放 **5 个本地受控确定性工具**：`list_project_sheets`（查拆图清单）、`search_cad_texts`（检索 3 套真图矢量文字与框外批注）、`inspect_sheet_image`（多模态看高清 CAD 切片）、`run_electrical_audit`（调模块 3 物理引擎校验与仿真）、`propose_topology_patch`（**仅限提交候选补丁建议，绝不越权改库**）。
   - 内置**零 Key 离线回放模式**（实时调用真实本地工具，0 费用即可审阅完整轨迹与一键采纳闭环）、**Token 与预估人民币费用遥测**、以及严格 **BYOK 隐私保护**（Key 仅存浏览器当前会话 `sessionStorage`，不落盘、不入库）。

---

## 二、快速启动（零外部 API 依赖，10 秒运行）

Web 工作台后端仅使用 Python 3.10+ 标准库，**无需安装额外前端框架、无需配置任何大模型 API Key 即可直接运行预置的 3 套真图演示结果**：

```bash
# 1. 启动本地交互工作台（默认自动打开浏览器 http://127.0.0.1:8765）
python app.py

# 如需指定端口或不自动打开浏览器：
python app.py --port 8765 --no-browser
```

### 运行核心算法、补丁保留与 Agent 安全边界单元测试

```bash
python -m unittest discover -s tests -v
```

### （可选）重新运行模块 1 真实 CAD 拆图脚本

如需从原始 `.dxf` 重新执行拆分与渲染，安装解析依赖即可：

```bash
pip install -r requirements.txt
python backend/cad_ingestion/splitter.py
```

> 注：`.dwg` 转 `.dxf` 依赖开源 GNU LibreDWG (`dwg2dxf`) 或 ODA File Converter。

---

## 三、推荐验收演示路径（按自然使用顺序，4 分钟完整体验）

1. **Tab 1（导入与拆图 · 默认首页）**：
   - 支持直接**拖入新的 `.dxf` / `.dwg` 图纸文件**（后台实时调用多策略拆图与自适应比例聚类，生成总览图、质检告警与高清切片，并自动同步进 AI 检索索引）；
   - 也可直接切换预置的 3 套真实工程图纸（`Project C / B / A`），查看自动拆分总览与质检提醒，点 **「已出高清图」** 筛选直接浏览预渲染的高清核心切片，并体验人工放行开关。
2. **Tab 2（供电溯源与试停电 · 三模式直接操控画布）**：
   - **「查电溯源」模式**：点任意设备，观察流动蓝线路径与右侧磨砂面板的人话解读、原图橙框定位；
   - **「试停电实验」模式**：直接在图上点选**任意多个**开关（常闭点一下「模拟拉开」、常开点一下「模拟合上」）或设备（「模拟故障」），支持无限叠加并实时查看红（彻底断电）/ 橙（失去冗余）影响清单，也提供 3 组快捷演练预设；
   - **「图上直接改」模式**：直接点任意设备改名称/类型/开关常态/容量、或点「从这里拉一条新连线 →」两点可视化连线；直接点任意连线可删除错误线或确认橙色虚线跨页拼接，所有修改自动写入永久补丁层。
3. **Tab 3（检查隐患与修正）**：
   - 依次确认修复 3 处隐患 → 隐患清零为 `0 处`；回到 Tab 2 重跑停 1# 变压器，验证液冷集群恢复不断电；
   - 点击 **「重新解析底层图纸（验证修改还在）」** → 验证人工修正 100% 自动重放保留。
4. **Tab 4（AI 探索助手 · BYOK Agent Harness）**：
   - 无需填 Key，直接点击 **「无 Key 离线回放演示」**，查看 AI 依次调用本地 5 个工具查找 `接至接至1AH12A`、`0105 液冷改线批注` 与 `S11` 高清切片的透明轨迹，并体验右侧**「采纳并写入永久补丁层」**人工审批闭环；
   - 如手头有 Gemini / OpenAI / DeepSeek API Key，选择厂商与模型（默认 `gemini-4-hydrogen`）填入 Key 即可进行真实多轮自主探索。

---

## 四、运行效果预览（零外部额度直接检视）

| 1. 导入与拆图（支持现场拖入 `.dxf`/`.dwg` + 3 套真图质检） | 2. 供电溯源与原图橙框定位 |
| :---: | :---: |
| ![Tab 1 导入与拆图](docs/screenshots/01_tab1_import_split.png) | ![Tab 2 查电溯源](docs/screenshots/02_tab2_trace_loupe.png) |

| 3. 试停电实验（支持图上无限多开关/故障叠加） | 4. 图上直接改（点设备编辑/拉线、点连线删除/确认） |
| :---: | :---: |
| ![Tab 2 试停电实验](docs/screenshots/03_tab2_experiment_mode.png) | ![Tab 2 图上直接改](docs/screenshots/04_tab2_visual_edit_mode.png) |

| 5. 检查隐患与修正（5 类体检 + 重跑保人工补丁） | 6. AI 探索助手（BYOK 多模型 + 零 Key 离线回放） |
| :---: | :---: |
| ![Tab 3 检查隐患与修正](docs/screenshots/05_tab3_review_issues.png) | ![Tab 4 AI 探索助手](docs/screenshots/06_tab4_agent_harness.png) |

---

## 五、核心文档与目录结构

- **设计与复盘文档**：[docs/DESIGN_AND_RETROSPECTIVE.md](docs/DESIGN_AND_RETROSPECTIVE.md)（数据建模、技术选型与权衡、3 套真图踩坑与周末取舍、100 套图纸生产级演进）
- **AI 协同研发心路历程与大模型成本/兜底说明**：[docs/AI_COLLABORATION_AND_THINKING_LOG.md](docs/AI_COLLABORATION_AND_THINKING_LOG.md)
- **完整 PRD 与架构规划**：[docs/PRD.md](docs/PRD.md)

```text
power-topo-demo/
├── app.py                                      # 一键启动入口
├── requirements.txt                            # 可选依赖（Web 演示与离线回放零外部依赖）
├── README.md                                   # 本说明文档
├── docs/
│   ├── DESIGN_AND_RETROSPECTIVE.md             # 核心设计与复盘文档
│   ├── AI_COLLABORATION_AND_THINKING_LOG.md    # AI 协同过程、模型成本与兜底说明
│   ├── PRD.md                                  # 产品需求与系统解耦规划
│   └── screenshots/                            # 6 张全功能干净运行截图
├── backend/
│   ├── cad_ingestion/splitter.py               # 模块 1：多策略图框拆分、聚类挽救、自适应兜底、分类与渲染
│   ├── topology_extractor/extractor.py         # 模块 2：5张核心关联图开关/表格解析与跨图拼接
│   ├── state_store/store.py                    # 模块 4：Raw + Anchor-Keyed HumanPatch 双层存储与重放器
│   ├── power_engine/engine.py                  # 模块 3：有向电气溯源、停电/去冗余仿真与 5 类校验内核
│   ├── agent_harness/harness.py                # 多模型 BYOK Agent Harness（Gemini 4 Interactions API + 5 受控工具 + 离线回放）
│   └── api/server.py                           # 轻量 HTTP REST API（含现场 .dxf/.dwg 导入）与静态服务
├── frontend/
│   └── index.html                              # Apple 设计语言交互工作台（4 步自然流 + 三模式直接操控画布）
├── data/
│   ├── cad_text_index.json                     # 3 套真实 CAD 项目的全量矢量文本与框外批注检索索引
│   ├── manifests/                              # 3 套真图（A/B/C）预跑拆分清单与质检结果 JSON
│   ├── renders/                                # 3 套真图自动拆分总览图 + 关键单张高清 CAD 切片 PNG
│   ├── topology/                               # Project C 原始解析拓扑快照（raw.json）
│   └── patches/                                # 持久化人工修正补丁文件（patches.json）
└── tests/
    ├── test_power_engine_and_patches.py        # 核心图引擎与重跑保补丁单元测试
    └── test_agent_harness.py                   # Agent 工具、安全边界与离线回放单元测试
```
