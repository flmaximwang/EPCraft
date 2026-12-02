# `lanes lane-position` 锚点重设与 `02 - Lanes` 参考水平线同步 Spec

## 1. 背景与问题

在五画板目标行映射（`ep-7mo`，见 `docs/specs/nonuniform-lane-rectification.md`）上线后，实测发现 `epcraft lanes lane-position` 及相关入口存在以下缺陷：

1. **`lane-position` 不支持重新设置锚点数量**：`src/epcraft/cli/canvas.py` 中 `lanes lane-position` 未提供 `--anchor-count K`；`src/epcraft/workflow/pipeline.py` 的 `_ENTRY_FLAGS` 也将 `--anchor-count` 锁死在 `entry == "crop-to-lanes"`（甚至会拒绝 `--entry=init-canvas` 与 `--entry=lane-position`）。
2. **不会在 `02 - Lanes` 自动生成 / 更新参考水平线**：
   - `cmd_lane_position` 与 `_migrate_lane_mapping`（`crop-to-lanes --rebuild-lane-anchors`）均未同步 `02 - Lanes` 上的 `lane targets`（`target 1…K`）与 `lane target labels`（`label 1…K`），也未调用 `install_targets` / `install_labels` 将其转为 guide。
   - **所有水平参考线必须画在 `02 - Lanes` 画板上**（以 `02 - Lanes` 的胶面图原点 `(gx, gy)` 与胶面全宽 `W` 为准），绝不画在 `03 - Transformation` 上。
3. **`lane-position --mode manual --move` 误拉直弯边**：`src/epcraft/workflow/workbench.py:780` 在 `want_straight == False` 时仍将 `seps` 覆盖为 `straight`，把用户已拖弯的中间锚点拉直。
4. **K 缩小与拖动标签刷新缺陷**：
   - `lane_targets.standardize_ops` 与 `lane_targets.label_ops` 未清理编号 `> K` 的残留 `target j` / `label j`（含 `label j.m` 轮廓子路径）。
   - `cmd_lanes_to_transform` 将已更新后的 `render_model` 传给 `lane_targets.label_ops`，导致 `stale` 恒为 `False`，用户拖动目标线后 guide 标签文本与位置不刷新；且 `Lanes` 画板高度未随超胶底目标行延伸并重排。

## 2. 需求与契约

### 2.1 `lane_targets` 同步与清理（`src/epcraft/workflow/lane_targets.py`）

- 新增 `sync_target_ops(document, model, rows, *, gx=None, gy=None) -> List[Dict]`：
  - 面向 `02 - Lanes` 的 `lane targets` 图层（坐标原点为 `02 - Lanes` 胶面图 `(gx, gy)`，全宽 `gx .. gx + W*PT`，水平 `y = gy + row * PT`）。
  - 图层缺失时先补 `layer_op(document, TARGET_LAYER)`。
  - 删除编号 `< 1` 或 `> len(rows)` 的多余 `target j`；同一编号重复或非 2 锚点开放路径时删旧重建；几何未变时为 0-op 幂等。
- `standardize_ops` 同样清理编号 `< 1` 或 `> draft.anchor_count` 的多余 `target j`。
- `label_ops(document, model, *, rows=None, prev_rows=None)`：
  - 支持可选 `prev_rows`（缺省回退 `target_rows(model)`），用于准确判断已 guide 化的标签是否过期：`stale = j > len(committed) or float(rows[j - 1]) != float(committed[j - 1])`。
  - 清理编号 `< 1` 或 `> len(rows)` 的残留标签节点（同时识别 `label N` 与 `label N.m`）。
  - 普通 `text` 标签位置 `y` 或文本变化时同步更新（重建以同步 `y` 与文本）。
- 导出 `sync_target_ops` 于 `__all__`。

### 2.2 CLI 与 Pipeline 参数（`src/epcraft/cli/canvas.py`, `src/epcraft/workflow/pipeline.py`）

- `epcraft lanes lane-position DOC` 新增可选参数 `--anchor-count K`（`int`，`≥ 2`）。
- 修正 `canvas.py` 顶部 docstring，补上 `targets-watch`。
- `pipeline.py` 的 `_ENTRY_FLAGS` 允许 `--anchor-count` 在 `crop-to-lanes` 与 `lane-position`（以及其上游入口如 `init-canvas`）生效；从 `lane-position` 下游（如 `--entry=sample-band-detect`）传入时仍拒绝并提示 `"只在 … 阶段生效"`。`--rebuild-lane-anchors` 仍仅在 `crop-to-lanes` 及上游生效，`--target-heights-cm` 仍仅在 `lanes-to-transform` 及上游生效。

### 2.3 `cmd_lane_position`、`_migrate_lane_mapping` 与 `cmd_lanes_to_transform`（`src/epcraft/workflow/workbench.py`）

- `cmd_lane_position`：
  - 显式给出 `--anchor-count K` 时先校验 `K ≥ 2`，并以 `check_mapping=False` 读入活文档（允许修复当前锚点数不一致或损坏的 `lane_mapping`）。
  - `--mode manual`：仅在给了 `--positions` 或 `--line`（`want_straight=True`）时把分隔线重建为直线；未给时保留现有折线弯曲形状，若锚点数与目标 `K` 不符则沿源折线按 `y` 等距重采样（先过 `check_anchor_capacity`），再执行 `--move` 平移全部锚点。
  - `--mode auto`：重算边界后，有 `K` 则建 `K` 锚点直线，旧工程无 `K` 保持 2 锚点直线。
  - 只要文档已有 `lane_mapping` 或显式给了 `--anchor-count K`：
    - 若 `K` 未变且原 `lane_mapping` 合法，保留原有 `target_y_cm`（经 `_kept_mapping` 校验）；若 `K` 改变或原为旧工程，按新分隔线首/末锚点 `y` 中位数等距起种子（`_mapping_from_seps`）。
    - 在 `02 - Lanes` 上同步生成 / 更新 / 修剪 `lane targets`（`sync_target_ops`）、必要时延伸 `Lanes` 画板并重排（`reflow_ops`）、同步 `lane target labels`（传 `prev_rows`），并执行 `install_targets` 与 `install_labels` 转为 guide。
    - 全部一致时打印 `0 个改动` 且不触盘（字节级幂等）。
  - 纯旧工程且未传 `--anchor-count` 时保持原有 2 锚点行为，不悄悄启用 `lane_mapping`。
- `_migrate_lane_mapping`（`crop-to-lanes --rebuild-lane-anchors`）：
  - 在重采样分隔线与写入 `ep-meta.lane_mapping` 的同时，同步 `02 - Lanes` 的 `lane targets`、画板重排、`lane target labels` 及 guide 化；全部一致时 0 个改动。
- `cmd_lanes_to_transform`：
  - 当 `rows` 不为空时将 `Lanes` 画板目标高度纳入 `sizes["Lanes"]` 参与 `reflow_ops`。
  - 调用 `lane_targets.label_ops` 时传入 `prev_rows=lane_targets.target_rows(model)`（提交前旧行），确保拖动后 guide 标签正确刷新。

## 3. 验收标准

1. `epcraft lanes lane-position DOC --mode manual --anchor-count 5`：所有分隔线重采样为 5 锚点，`02 - Lanes` 上出现 5 条全宽 guide 水平线 `target 1..5` 与 5 个 guide 标签 `label 1..5`（均位于 `02 - Lanes` 胶面坐标，不在 `03 - Transformation`）。
2. `epcraft lanes lane-position DOC --mode auto --anchor-count 2`：缩回 2 锚点并清理 `target 3..5` 与 `label 3..5`；同参数重跑返回 `0 个改动` 且文档逐字节不变。
3. `epcraft lanes lane-position DOC --mode manual --move 2=+0.05`：保留弯曲分隔线的中间锚点形状（整体平移 `+0.05 cm`），不拉直。
4. 旧工程（无 `lane_mapping`）执行 `lane-position --mode manual --anchor-count 4` 或 `crop-to-lanes --rebuild-lane-anchors --anchor-count 4`：启用 `lane_mapping` 并在 `02 - Lanes` 自动生成 4 条水平参考线与标签；不给 `--anchor-count` 时旧工程保持原样。
5. `lanes-to-transform` 在拖动 `target j` 后刷新对应的 `label j` guide 标签；若 `target K` 超过胶面高度则延伸 `02 - Lanes` 画板并无重叠重排。
6. 全量测试套件（含可选绘图测试 `matplotlib`）全部通过。
