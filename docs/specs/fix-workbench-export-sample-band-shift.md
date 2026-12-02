# 修复 `workbench export` 导出 `sample_bands` 坐标系错位（整体左移 1 道）

## 1. 实测根因

在真实工程 `Purification-022_BSA_15lanesC.vectorcraft` 中出现以下现象：
- `fig.mw.json` 里 L15 剖面存在清晰强峰（`y ≈ 3.64 cm`），但报告给 L15 分配了 0 条带；
- L14 剖面近乎平坦，却拿到 `16.3 kDa, y = 3.64, prominence = 4.8` 的带；
- L11 出现 `17.5 kDa, prominence = 0.0` 的幽灵带，而 `17.5 kDa` 真带实际在 L12。

逐道核查 `ep-meta` 与代码后定位到单一根因：

1. **检峰本身无误**：`ep-meta.peak_auto` 仍完好记录了每道真实自动检出峰（例如 `'15': [2.4179, 2.6974, 3.6375]`、`'12': [1.7235, 2.4094, 2.6635, 3.5443]`）。
2. **`workbench_io.build_export()` 漏传 `transformed`（`src/epcraft/figure/workbench_io.py:137`）**：
   - `workbench.sample_ticks(document)` 在文档存在 `03 - Transformation` 的 `transformed gel` 时，返回相对 `transformed gel` 左上角的 `(x, y)` 坐标（去除了左侧胶边留白，L1 从 `x = 0.0 cm` 起算）。
   - 全仓库其余 3 处 `workbench.lane_at()` 调用（`workbench_io.py:527`、`figure.py:804`、`gel/session.py:332`）均显式传入了 `transformed=...`，唯独 `workbench_io.build_export()` 写了 `workbench.lane_at(model, x, y)`，落入默认 `transformed=False`。
   - `lane_at(..., transformed=False)` 用 `03 - Transformation` 的 `x` 去查 `02 - Lanes` 折线（L1 从 `x ≈ 0.48 cm` 起算），导致所有 `sample_bands` 导出时**整体左移 1 道**（L15→L14、L14→L13、…、L12→L11、L2 掉进 marker 道 L1 被丢弃）。
3. **导入放大为 `peak_overrides` 污染**：将上述导出 JSON 再执行 `workbench import`（即便只修改了泳道名称、未触碰 `sample_bands`），`import` 将左移后的 `sample_bands` 视为用户手工编辑，重写 `sample bands` 图层并生成整套错位的 `ep-meta.peak_overrides`（suppress 真峰 + 把右侧邻道峰 `add` 为 `manual=True`，产生 `prominence=0` 的幽灵带）。用 `lane_at(..., transformed=False)` 在该工程的 `peak_auto` 上复算，与文件内现存 `peak_overrides`（L2–L15 全部泳道）小数点后 4 位逐一吻合。

## 2. 修改方案

### 2.1 `workbench.lane_at()` 强制显式传入坐标系（`src/epcraft/figure/workbench.py`）
- 将 `lane_at(model, x_cm, y_cm=None, *, transformed)` 的 `transformed` 改为 **keyword-only 必填参数**（取消默认 `False`）。
- 目的：调用方必须明确声明坐标来自 `03 - Transformation`（`transformed=True`）还是 `02 - Lanes`（`transformed=False`），杜绝静默错位复发。
- 检查全仓库所有调用点（`src/epcraft/gel/session.py:332`、`src/epcraft/figure/figure.py:804`、`src/epcraft/figure/workbench_io.py`），确保均按关键字显式传参。

### 2.2 `workbench_io.build_export()` 复用 `_valid_ticks()`（`src/epcraft/figure/workbench_io.py`）
- `build_export()` 在构造 `data["sample_bands"]` 时直接复用 `_valid_ticks(document, model)`（该函数已按 `vc_file.transformed_gel_node(document) is not None` 判定坐标系并调用 `workbench.lane_at(model, x, y, transformed=transformed)`，同时过滤 `None` 与 `marker_lane`），消除两处重复实现。
- 保持 `workbench import` 的现有语义不变（信任导入 JSON 中的 `sample_bands`，不引入启发式拦截）。

### 2.3 回归测试（`tests/vc/test_workbench_io.py`）
1. **拉直文档 `export` 归道测试**：构造带 `transformed gel`、非零左侧胶边留白（如 L1 左边界 `x >= 0.5 cm`）与斜边/梯形泳道的文档，验证 `build_export()` 导出的 `sample_bands` 泳道号与真实泳道一一对应（不左移、L2 不掉入 marker 道 L1、L15 不丢失）。
2. **`export → import` 往返幂等测试**：在同一拉直文档上执行 `build_export()` → `plan_import()`，验证 0 ops（无变更）、`peak_overrides` 不被改写；只改泳道名再 `plan_import()` 时，仅生成 `set_text` / `ep-meta` 更新，`sample bands` 与 `peak_overrides` 保持零变更。
3. **`lane_at` 接口约束测试**：验证省略 `transformed` 参数调用 `workbench.lane_at(model, x, y)` 会抛出 `TypeError`。

### 2.4 受损原文件处置与副本验证
- **不修改**用户实验室目录下的原文件 `Purification-022_BSA_15lanesC.vectorcraft`。
- 在临时副本上验证：
  1. 修复后的 `build_export()` 对当前刻度归道与 `03 - Transformation` 一致；
  2. 清理错位 `peak_overrides` 并重检（`--reset-peaks` 语义）后，L15 恢复 3 条带、L12 恢复 4 条带、L11/L14 幽灵带消失，再做 `export → import` 往返完全幂等。

## 3. 验收标准

1. `workbench.lane_at(model, x, y)` 省略 `transformed` 时抛 `TypeError`。
2. `workbench_io.build_export()` 对带 `transformed gel` + 左侧留白 + 斜边泳道的文档导出 `sample_bands` 泳道号 100% 准确，与 `_valid_ticks()` 共用同一实现。
3. `tests/vc/test_workbench_io.py` 新增回归测试全部通过，全量测试套件通过。
4. 临时副本验证通过，实验室原文件逐字节未修改，并向用户提供原文件恢复命令。
