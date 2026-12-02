# `epcraft lanes snap-anchors` 与 `epcraft lanes add-target`：局部锚点对齐与无损增线 Spec

## 1. 背景

在 `02 - Lanes` 手工调整非等距目标行映射（`ep-meta.lane_mapping`）时，已有工具链缺少两项精细编辑能力：

1. 用户调整了某几条参考水平线（`target j`）后，希望**仅把对应的第 `j` 个源锚点**贴合到目标线上，而其它行上已经手工弯好的源锚点完全不动。
2. 用户发现某处区段需要加密切片（或顶/底再补一条边界）时，希望在**保证所有已有源锚点原封不动**的前提下插入新水平线，而不是用 `lane-position --anchor-count` 把全部锚点重新等距重采样并重置 `target_y_cm`。

## 2. 命令 1：`epcraft lanes snap-anchors`

### 2.1 CLI 语法

```
epcraft lanes snap-anchors DOC --targets SPEC [--target-heights-cm Y1,…,YK] [--port PORT]
```

- `--targets SPEC`（**必填**）：1 起目标行序号，支持逗号与闭区间，如 `2`、`2,4`、`2-4,6`。由 `lane_mapping.parse_target_ordinals(spec, k)` 解析并去重升序；空串、非整数、`a > b`、`< 1` 或 `> K` 一律整组拒绝（`什么都没动`）。
- `--target-heights-cm Y1,…,YK`（可选）：显式传入完整 `K` 个目标高度（cm），行为与 `label-targets` 一致；缺省从 `02 - Lanes` 的 `lane targets` 图层读取 `target 1…K` 当前高度。

### 2.2 几何规则与前置校验

1. 要求文档已启用 `ep-meta.lane_mapping`（否则报错提示先用 `crop-to-lanes --anchor-count K --rebuild-lane-anchors` 或 `lanes lane-position --anchor-count K` 启用）。
2. 通过 `lane_targets.read_explicit_rows` 或 `lane_targets.read_rows` 读取 `K` 个目标行 `rows`，并校验 `check_targets(rows, k)` 与 `check_output_grid(rows, ppc)`。
3. 调用 `lane_mapping.snap_separators_to_targets(seps, rows, targets, width_cm=W, height_cm=H)`：
   - 对每条源分隔线 `sep`（始终基于修改前的原折线）：
     - 对 `j in targets`：令 `y = _clamp_boundary(rows[j - 1], H)`（允许 `BOUNDARY_TOL_CM = 1e-4 cm` 胶底舍入贴边）；
     - 若 `sep[0][1] <= y <= sep[-1][1]`，沿 `sep` 分段线性插值求 `x`；
     - 若 `y < sep[0][1]`，沿首段 `sep[0] -> sep[1]` 直线外推求 `x` 并钳位至 `[0.0, W]`；
     - 若 `y > sep[-1][1]`，沿末段 `sep[-2] -> sep[-1]` 直线外推求 `x` 并钳位至 `[0.0, W]`；
     - 仅替换 `out_sep[j - 1] = (x, y)`，**所有 `m not in targets` 的源锚点 `(x, y)` 原样保留**。
4. 调用 `workbench._validate_seps(new_seps, model, anchor_count=k)` 校验严格 `y` 递增、胶面边界 `[0, W] × [0, H]`、最小片宽、无相交及投影四边形非退化；任一项失败立即中止（`什么都没动`）。

### 2.3 落盘与作用域

- 仅修改 `02 - Lanes`（`lanes` 分隔线、`lane targets` 规整、`lane target labels` 刷新与 guide 化、必要时 `reflow`）与 `ep-meta`（`prev_centres_cm`、`lane_geometry` 及有变化时的 `lane_mapping.target_y_cm`）。
- 绝不重初始化 `02 - Lanes`，绝不触碰 `03 - Transformation`、`ep-meta.transform`、`04 - Figure`、`05 - Profiles`。
- 单撤销步名：`"epcraft snap-anchors"`；状态未变时输出 `0 个改动` 且字节级幂等。

## 3. 命令 2：`epcraft lanes add-target`

### 3.1 CLI 语法

```
epcraft lanes add-target DOC [--y Y[,Y2…]] [--port PORT]
```

- `--y` 可重复或逗号分隔（如 `--y 1.85`、`--y 1.85 --y 3.40` 或 `--y 1.85,3.40`）。
- 支持两种输入方式，互斥防歧义：
  1. **传 `--y`**：从 `lane targets` 经 `lane_targets.read_rows` 读取现行 `target 1…K` 高度；若 `lane targets` 图层里存在未编号/多余（`> K` 或重复）水平线，整组拒绝并提示不要与 `--y` 混用。
  2. **不传 `--y`**：调用 `lane_targets.read_rows_with_additions(document, model)` 扫描 `lane targets` 图层全部子对象：
     - 每个子对象都必须是 2 锚点水平开放路径（倾斜超过 `SLANT_TOL_PT` 或非 2 锚点整组拒绝）；
     - 编号 `1…K` 必须各自至少存在一条线；若某个 `target j` 被用户在 VectorCraft 里直接复制（出现多条同名 `target j`），选最接近 `ep-meta.lane_mapping.target_y_cm[j - 1]` 的一条保留为原 `target j`，其余同编号副本及未编号路径（如 `Path 1`）/ `> K` 路径均识别为新增水平线；
     - 若没有任何新增水平线，报错拒绝并提示画线或传 `--y`。

### 3.2 插入与校验规则

1. 要求文档已启用 `ep-meta.lane_mapping`（当前 `K` 个锚点，现行 `base_rows` 为读取到的 `1…K` 目标高度）。
2. 将 `new_ys`（`M ≥ 1` 条）按 `BOUNDARY_TOL_CM` 对胶底 `H` 贴边后，与 `base_rows` 合并按 `y` 升序排序得到 `next_rows`（长度 `K + M`）：
   - 校验 `check_targets(next_rows, K + M)`（禁止负值、重复/重合高度）与 `check_output_grid(next_rows, ppc)`。
3. 调用 `lane_mapping.insert_targets_into_separators(seps, base_rows, new_ys, width_cm=W, height_cm=H)`：
   - 对每条分隔线 `sep` 按合并排序序号构造长度为 `K + M` 的新折线：
     - 原有的 `K` 个锚点按顺序原样保留（精确 `(x, y)` **一动不动**）；
     - 每个新增高度 `y_new` 基于原折线 `sep` 插值（首末外沿首/末段外推并钳位 `[0.0, W]`）得到 `(x_new, y_new)` 插入对应序号位置。
4. 调用 `workbench._validate_seps(new_seps, model, anchor_count=K + M)`：
   - 若 `y_new` 超出 `[0, H]`，或落在某条曾手工拖偏的分隔线已有相邻锚点顺序之外（导致 `y` 不再严格递增），或引发窄片/退化四边形/相交，**整组拒绝并点名报错，什么都不写**。

### 3.3 落盘与作用域

- 在单撤销步 `"epcraft add-target"` 内完成：
  - `lanes` 分隔线平滑插入新锚点；
  - `lane targets` 清理未编号/副本线并按新顺序同步为 `target 1…K+M`（全宽水平线）；
  - `Lanes` 必要时延伸与五画板无重叠 `reflow`；
  - `ep-meta` 更新 `lane_mapping`（`anchor_count = K + M`，`target_y_cm = next_rows`）、`prev_centres_cm`、`lane_geometry`。
- 随后调用 `_sync_target_labels_and_guides` 刷新 `1…K+M` 序号标签并把新增线/标签转为 `guide` 路径。
- 同样绝不重初始化 `02 - Lanes` 其他层，绝不触碰 `03 - Transformation` 与 `ep-meta.transform`。

## 4. 版本发布与收尾

完成实现、测试与独立验收后：

1. 将 `pyproject.toml` 与 `src/epcraft/__init__.py` 版本号从 `0.1.0` 升至 `0.2.0`，更新并同步 editable `uv tool` 安装。
2. 打 tag `v0.2.0` 并推送到 `origin`（与 `github` 同步），创建或校验 GitHub release / tag 完整可用。
3. 检查并清理冗余 worktree 与已合并分支，保证仓库工作树 clean。
