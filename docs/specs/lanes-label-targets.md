# `epcraft lanes label-targets`：`02 - Lanes` 参考线与序号标签轻量同步 Spec

## 1. 背景

用户在 `02 - Lanes` 调整泳道与拖动参考水平线（`target 1…K`）的过程中，希望让 agent 帮自己把参考线规整对齐并把序号标签（`1`、`2`、`3`…）更新到拖动后的新位置，**但不想提前进入下一步 `lanes-to-transform`**（不想重算 `03 - Transformation` 拉直图，也不动泳道分隔线）。

## 2. 命令与行为

新增子命令：`epcraft lanes label-targets DOC [--target-heights-cm Y1,…,YK] [--port PORT]`

1. **前置检查**：
   - `live(path, port)` 读入活文档与模型；
   - 文档必须已启用 `lane_mapping`（否则报错提示先用 `crop-to-lanes --anchor-count K --rebuild-lane-anchors` 或 `lanes lane-position --anchor-count K` 启用）。
2. **读取目标行**：
   - 未传 `--target-heights-cm`：调用 `lane_targets.read_rows(document, model)` 从 `02 - Lanes` 读取用户拖动后的 `target 1…K`（校验严格递增、水平倾斜容差，忽略水平左右偏置）。
   - 传了 `--target-heights-cm`：用 `lane_targets.parse_target_heights` + `lane_targets.read_explicit_rows(document, model, explicit)` 校验并构造草稿。
   - 用 `lane_mapping.check_targets` 校验输出网格合法性（不合法报错，0 改动）。
3. **只更新 `02 - Lanes`（绝不触碰 `03 - Transformation` 与 `lanes` 分隔线）**：
   - 生成 `ops`：
     - `_lanes_reflow_ops(document, model, rows)`（若最底参考线超过胶底则延伸 `02 - Lanes` 画板并无重叠重排）；
     - `lane_targets.standardize_ops(document, next_model, draft)`（把拖斜/偏置的参考线规整回 `02 - Lanes` 胶面全宽水平线，并清理多余编号）；
     - 若 `rows != list(mapping["target_y_cm"])`，写入 `meta_patch(ctx, {"lane_mapping": dict(mapping, target_y_cm=rows)})`（**不修改** `ep-meta.transform`）。
   - 若 `ops` 非空，单撤销步 `"epcraft label-targets"` 提交。
   - 调用 `_sync_target_labels_and_guides(ctx, path, next_model, rows, prev_rows, did_commit)`：刷新拖动过或缺失的序号标签 `1、2、3…` 并确保参考线与标签均为 guide。
   - 全程无改动时输出 `0 个改动`（字节级幂等）。
   - 打印更新后的目标高度列表，提示调整完毕后再跑 `epcraft canvas lanes-to-transform DOC`。

## 3. 涉及文件与验收

- `src/epcraft/cli/canvas.py`：`lanes` 子命令组新增 `label-targets`（同步更新顶部 docstring）。
- `src/epcraft/cli/stages.py`：注册 `("lanes", "label-targets"): workbench.cmd_label_targets`。
- `src/epcraft/workflow/workbench.py`：实现 `cmd_label_targets(args)`。
- `tests/cli/test_lane_mapping_workflow.py` + `tests/cli/test_cli.py`：
  1. 拖动 `target 2` 后跑 `epcraft lanes label-targets DOC`：参考线水平规整、标签 `2` 移到新 `y` 并保持 guide、`ep-meta.lane_mapping.target_y_cm` 更新、`lanes` 分隔线与 `03 - Transformation`（含 `ep-meta.transform`）完全未动；
  2. 原样重跑 `label-targets` 为 `0 个改动`、文档逐字节不变；
  3. 传 `--target-heights-cm` 可命令行数值调整并同步标签；
  4. 未启用 `lane_mapping` 的旧工程报错拒绝且 0 改动。
