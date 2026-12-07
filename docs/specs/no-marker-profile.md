# 无 marker 模式出 profile（`--no-marker`）

> 状态：已实现（Epic `ep-y8u`）。
> 关联阶段：`canvas crop-to-lanes`、`transform marker-band-detect`、`transform sample-band-detect`、`canvas transform-to-figure`、`canvas transform-to-profile`、`export`、`import`、`pipeline`。

---

## 1. 背景与目标

部分电泳胶图（如纯 BSA 标准曲线/定量胶、仅含样品泳道的局部裁切胶、或未上样分子量梯子的胶）不含 marker 泳道，但用户仍需要完整的五画板拉直流程、泳道剖面（`05 - Profiles`）、条带位置（`sample bands`）以及供 `epcraft densitometry` 消费的 `<stem>.mw.json`（含逐道 `profile.y_cm / gray / baseline / ink / area_factor` 与 `bands`）。

当前流程对 marker 有多处硬依赖：
- `canvas crop-to-lanes` 强制调用 `wconfig.marker_config`，无 `--markers` 直接报错；
- `figure/workbench.py` 的 `from_document` / `validate` / `build` 假定 `marker_lane` 必为 `1..N` 整数；
- `figure/figure.py` 渲染 `04 - Figure` 时直接索引 `lanes[ml - 1]`，对 `marker_lane=None` 崩溃；
- `figure/workbench_io.py` 导出/校验/导入要求 `marker_lane` 非空；
- `gel/mw.py` 的 `format_report_v2` 用 `%d` 格式化 `calibration.marker_lane`；
- `workflow/transitions.py`、`workflow/export.py` 与 `workflow/workbench.py` 在 `no_marker` 文档上会误报 `marker band 线不是在当前映射上检的` 警告；
- `epcraft pipeline` 会无条件执行 `marker-band-detect` 导致中断。

本特性引入显式 **无 marker 模式**（`--no-marker` / `ep-meta.no_marker: true`），使无 marker 胶面可顺畅走完从 `crop-to-lanes` 到 `transform-to-profile` / `transform-to-figure` / `export` / `pipeline` 的全链路，同时 100% 保持有 marker 工程的既有行为与向后兼容。

---

## 2. 触发方式与 `ep-meta` 契约

### 2.1 CLI 参数

以下命令新增布尔开关 `--no-marker`（`action="store_true"`，默认 `False`）：

1. `epcraft canvas crop-to-lanes DOC ... [--no-marker]`
2. `epcraft pipeline TARGET ... [--no-marker]`

### 2.2 互斥与模式切换规则

1. **互斥校验**：同一命令中 `--no-marker` 与 `--markers` / `--preset` / `--lane` 任一同时出现时，立即报 `RuntimeError`（早于连接 VectorCraft 或写盘）：
   `--no-marker 不能与 --markers / --preset / --lane 同时使用`
2. **模式记忆（`workflow/config.is_no_marker(args, meta)`）**：
   - 命令行显式传 `--no-marker` → `True`；
   - 命令行显式传 `--markers` 或 `--preset` → `False`（允许从无 marker 文档切回有 marker 模式）；
   - 两者均未传 → 沿用 `bool((meta or {}).get("no_marker"))`。
3. **未传 `--markers` 且非无 marker 文档**：
   - 保持既有报错（不静默降级为无 marker），并在提示末尾补充 `（无 marker 胶面请加 --no-marker）`，避免遗漏参数时误入无 marker 模式。

### 2.3 `ep-meta` 字段

- **无 marker 模式**：
  - `ep-meta["no_marker"] = True`
  - `ep-meta["marker_lane"] = None`
  - `ep-meta["marker_labels"] = []`
  - 清除（不保留）`marker_config`、`marker_lanes`、`marker_confidence`、`marker_mapping_version`。
- **正常（有 marker）模式**：
  - 不写 `no_marker` 键（切回有 marker 模式时删除 `no_marker` 键），既有工程的 `ep-meta` 保持逐字节兼容。

---

## 3. 各层行为规范

### 3.1 模型与 Workbench（`figure/workbench.py`、`figure/workbench_io.py`）

- `workbench.from_document`：
  - 若 `marker bands` 图层无任何 `band` 线且 `meta.get("no_marker")` 为真：`model["marker_lane"] = None` 合法，不报错。
  - 若用户在无 marker 文档上手动画了 `band <MW>` 线，仍按线所在泳道推断 `marker_lane`（不静默丢弃手动画的标定线）。
- `workbench.validate`：
  - 当 `ml is None` 且 `meta.get("no_marker")` 为真且 `bands` 为空时通过；其余 `ml is None` 或越界情形继续报 `找不到 marker 泳道`。
- `workbench.build`：
  - 仅在 `model["bands"]` 非空且 `model["marker_lane"] is not None` 时渲染 `marker bands` 图层；`sample bands` 过滤条件 `int(lane) != model["marker_lane"]` 在 `None` 下自然对所有泳道生效。
- `workbench_io`（`build_export` / `validate_export` / `plan_import`）：
  - `build_export`：`marker_lane` 为 `None` 时输出 `null`（而非 `int(None)` 崩溃）。
  - `validate_export`：允许 `marker_lane: null`，但约束此时 `bands` 必须为空（否则报 `marker_lane 为 null 时 bands 必须为空`）。
  - `plan_import`：`marker_lane` 为 `None` 时跳过 `_band_specs`（清空 `marker bands` 层），并在 `ep-meta` 写入 `no_marker: True, marker_lane: None`；若导入了非空 `marker_lane`，则写入 `int(marker_lane)` 并清除 `no_marker`。

### 3.2 剖面分析与报告（`gel/profiles.py`、`gel/mw.py`）

- `profiles.analyze`：
  - `model["marker_lane"] = None`、`model["bands"] = []` 时：
    - `calibration = {"method": "interp", "marker_lane": None, "points": []}`；
    - 全部泳道 `marker = False`、`band_source = "called"`，正常计算 `profile`（`y_cm / gray / baseline / ink` 及 `area_factor`）与 `bands`（`mw_kda: None`）；
    - `notes` 记入 `"无 marker 模式：不做分子量标定（样品带 mw_kda 为 null）"`（替代「标定点不足 2 条」）。
- `mw.format_report_v2`：
  - 当 `calibration["marker_lane"] is None` 时：
    - 首行输出 `[MW] 无 marker 模式：不做分子量标定（仅输出泳道剖面与条带位置）`；
    - 无 `mw_kda` 的条带显示 `y=%.2f cm`，而非误导性的 `超出 marker 范围`。

### 3.3 渲染（`figure/figure.py`）

- `04 - Figure`：
  - `ml is None` 时跳过 `marker_items` 生成（不索引 `lanes[ml - 1]`）；所有未 trim 泳道正常绘制胶段与泳道名标签。
- `05 - Profiles`：
  - `stack` 与 `strips` 两种版式均复用既有空 `calibration.points` 路径：不画 MW 刻度线/字，所有未 trim 泳道按样品蓝色（trimmed 为灰色）绘制曲线、满幅与条带标记（`-`）。

### 3.4 工作流阶段与 `pipeline`

- `canvas crop-to-lanes --no-marker`：
  - 不读取 `--markers` / `marker_config`；在新建、迁移（`--rebuild-lane-anchors`）与无变更仅更新配置（`up_to_date`）三条分支均正确写入 `no_marker: True, marker_lane: None, marker_labels: []` 并清理旧 marker 配置键。
- `transform marker-band-detect`：
  - 若文档处于无 marker 模式且未显式给 `--markers` / `--preset`，明确报错并指引直接运行 `transform sample-band-detect` 或 `canvas transform-to-profile`（或显式传 `--markers` 切回有 marker 模式）。
  - 若显式给了 `--markers`，从 `ep-meta` 清除 `no_marker` 并正常检出 marker 带。
- `transform sample-band-detect`、`canvas transform-to-figure`、`canvas transform-to-profile`、`export`：
  - `no_marker` 文档不打印 `marker band 线不是在当前映射上检的` 误报警；
  - `versions.board_stamp` / `_check_stamp` 中 `marker_version` 均为 `None`，画板新鲜度校验自然通过；
  - 支持直接从 `lanes-to-transform` → `transform-to-profile` → `export --canvas profile`（可跳过 `marker-band-detect` 与 `transform-to-figure`），也支持完整路径导出 `04 - Figure` + `05 - Profiles` + `<stem>.mw.json`。
- `epcraft pipeline`：
  - 入口前即校验 `--no-marker` 与 `--markers` / `--preset` / `--lane` 互斥；
  - 当命令行带 `--no-marker`，或从中间 `--entry` 续跑且文档 `ep-meta.no_marker` 为真（且未显式给 `--markers` / `--preset`）时，自动跳过 `marker-band-detect` 阶段并打印 `[i] 无 marker 模式：跳过 marker-band-detect`，继续执行 `sample-band-detect` → `transform-to-figure` → `transform-to-profile` → `export`。

---

## 4. 验证与验收标准

1. **核心层单测**：
   - `workbench.from_document` / `validate` / `build` 在 `no_marker=True, marker_lane=None, bands=[]` 下通过；非 `no_marker` 下 `marker_lane=None` 仍报错。
   - `profiles.analyze`、`mw.format_report_v2`、`figure.plan_sync`（`stack` 与 `strips`）在无 marker 模型下正常产出报告与规格。
   - `workbench_io` 导出 → 校验 → 导入全链路支持 `marker_lane: null` + `bands: []`，且拒绝 `marker_lane: null` + 非空 `bands`。
   - 生成的无 marker `.mw.json` 可直接被 `epcraft.densitometry.measure` 消费。
2. **CLI 与工作流测试**：
   - `crop-to-lanes --no-marker`、`sample-band-detect`、`transform-to-figure`、`transform-to-profile`、`export --canvas profile|figure|all` 端到端跑通，无误报警。
   - `marker-band-detect` 在无 marker 文档上无 `--markers` 时报错并给出指引；给 `--markers` 时切回有 marker 模式。
   - `pipeline --no-marker` 自动跳过 `marker-band-detect` 跑通全链路；`--no-marker` 与 `--markers`/`--preset`/`--lane` 互斥报错；从下游 `--entry` 续跑无 marker 文档同样跳过 `marker-band-detect`。
3. **回归**：全量 `PYTHONPATH=src pytest` 通过，既有有 marker 测试零回归。
