# 修复 `crop-to-lanes` / `lane-position` 边界容差、锁定层 `object.move` 与 `pipeline` 误重种子

## 1. 实测根因

在真实工程 `Purification-022_BSA_15lanesB.vectorcraft` 实跑以下两条命令时暴露三个直接缺陷：

1. **4 位小数舍入撞上 `1e-6 cm` 严格胶底边界（`src/epcraft/gel/lane_mapping.py:272-277`）**
   - `exact_geometry["height_cm"] = h_px * W / w_px = 6.246850393700787 cm`，而 `model["gel"]["height_cm"]` 与导入的分隔线末锚点四舍五入为 4 位小数 `6.2469 cm`，差值 `4.96e-5 cm`（仅 `0.006 px`）。
   - `lane_mapping._source_errors` 使用 `-1e-6 <= y <= h + 1e-6`（`x` 甚至用 `1e-9`），导致全部 16 条分隔线均报错：`第 i 条分隔线的第 10 个锚点 y = 6.2469 cm 出了胶面（0–6.247 cm）`。
2. **`vc/sync.py` 只为 `create` 解锁图层，未为 `move` 等变更 op 解锁（`src/epcraft/vc/sync.py:87`）**
   - `opened = _open_layers(client, layers, {op["layer"] for op in ops if op["op"] == "create"})`。
   - 当 `lane-position` / `crop-to-lanes` 触发五画板 `reflow_ops` 时，会向锁定层 `gel` 里的 `gel seg 1`（以及 `transformed`、`ep-meta` 等锁定层对象）发 `object.move`。
   - VectorCraft 0.25.1 对锁定层对象执行 `object.move` 报错：`invalid parameters for 'object.move': no such object id 1204`。
3. **`pipeline` 把 `--mode label` 透传给 `lane-position` 落入 `else:` 自动重种子分支（`src/epcraft/workflow/pipeline.py:100-118`）**
   - `pipeline` 自身 `--mode` 默认为 `"label"`；`_stage_args` 原样透传给 `cmd_lane_position`。
   - `cmd_lane_position` 只把 `mode == "manual"` 视为保留现行折线，其它值（包括 `"label"`）一律走 `else:`（`auto` 重种子），导致 `pipeline --entry=crop-to-lanes --anchor-count 10 --rebuild-lane-anchors` 刚把用户弯边重采样为 10 锚点，紧接着就在 `lane-position` 阶段被 `auto` 覆盖成直边！

## 2. 修改方案

### 2.1 边界容差与端点贴边（`src/epcraft/gel/lane_mapping.py`）
- 新增常量 `BOUNDARY_TOL_CM = 1e-4`（覆盖 4 位小数舍入最大半步 `5e-5 cm`，在 300 dpi 下约 `0.012 px`，远低于亚像素阈值）。
- `_source_errors` 中 `x` 与 `y` 均采用 `[-BOUNDARY_TOL_CM, W + BOUNDARY_TOL_CM]` / `[-BOUNDARY_TOL_CM, H + BOUNDARY_TOL_CM]`，真正越出胶面（如 `> H + 1e-4` 或 `< -1e-4`）依然报错拒绝。
- `resample_separators(seps, anchor_count, *, width_cm=None, height_cm=None)`（以及 `clamp_separators(seps, width_cm=None, height_cm=None)` 或在重采样输出端点时）支持把处于 `[-BOUNDARY_TOL_CM, 0)` 的值贴齐到 `0.0`，把 `(H, H + BOUNDARY_TOL_CM]` 的值贴齐到 `H`（`x` 同理贴齐到 `[0, W]`），同时保持严格递增；在 `workbench._target_mapping` / `workbench.cmd_lane_position` 重采样时传入 `width_cm, height_cm` 确保落盘锚点严格落在 `[0, W] × [0, H]` 内。

### 2.2 `vc/sync.py` 锁定层解锁范围扩展（`src/epcraft/vc/sync.py`）
- 在 `apply_live` 中根据 `document["layers"]` 建立 `id -> layer_name` 映射（包含图层直接子对象；若存在嵌套子对象也归属其顶层所在图层）。
- `_open_layers` 需要解锁的图层集合 = `{op["layer"] for op in ops if op["op"] == "create"}` **并集** `{id_to_layer[op["id"]] for op in ops if op["op"] in ("delete", "move", "rename", "set_text", "stroke", "reshape", "anchors") and op.get("id") in id_to_layer}`。
- `_close_layers(client, opened)` 保持不变，保证所有临时解锁的图层在退出或异常时可靠锁回。

### 2.3 `pipeline` 透传 `lane-position` 模式修复（`src/epcraft/workflow/pipeline.py`）
- `_stage_args` 中当 `stage == "lane-position"` 且 `getattr(ns, "mode", None) not in ("auto", "manual")` 时，将 `ns.mode = "manual"`：
  - `init-canvas` 全流程中 `crop-to-lanes` 已经自动播种过泳道，后续 `lane-position` 保持 0-op 幂等；
  - `--entry=crop-to-lanes --anchor-count K --rebuild-lane-anchors` 迁移/重采样后，`lane-position` 保留已重采样的弯曲分隔线（不再误走 `auto` 覆盖）。

## 3. 验收标准

1. `lane_mapping` 单测覆盖：`y = height_cm + 4.96e-5`（4 位小数舍入误差）校验通过且重采样末锚点 clamp 到 `height_cm`；`y = height_cm + 5e-3` 仍然报错拒绝。
2. `test_sync` 单测覆盖：锁定层（如 `gel`）里的对象执行 `move` 时，先 `layer.setProps locked=False` 再 `object.move`，结束后锁回 `locked=True`。
3. `test_pipeline` / `test_lane_mapping_workflow` 单测覆盖：`pipeline --entry=crop-to-lanes --anchor-count 5 --rebuild-lane-anchors` 保留弯边形状（不被 `lane-position` 的 `auto` 分支拉直），并在 `02 - Lanes` 生成 5 条参考水平线。
4. 全量测试套件（含 `matplotlib`）全部通过。
5. 在真实工程 `Purification-022_BSA_15lanesB.vectorcraft` 的**临时副本**上执行用户完整命令，验证零报错、`lane_mapping` K=10 写入、`02 - Lanes` 生成 10 条参考水平线，且原文件 SHA-256 逐字节不变。
