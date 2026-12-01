# 条带检出上下边距可配（`--top-margin` / `--bottom-margin`）

> 状态：已实现（ep-8ac.3）。边界校验、`ep-meta` 持久化、导出复用的最终口径见 §2–§4。
> 触发案例：`Purification-022_BSA_15lanesB.vectorcraft`（15 道 SDS-PAGE，第 1 道 11 条 marker，10 kD 强峰位于 `y = 5.153 cm`，距 `Y_bot = 5.238 cm` 仅 `0.085 cm`，被旧的 `0.30 cm` 底部留白切掉，导致第 11 名落到 `y = 3.231 cm` 的 `0.32` 噪声上、断崖比跌至 `1.13×` 且 21/20/14/10 kD 全部错位）。

---

## 1. 背景与根因

`src/epcraft/gel/profiles.py` 的 `_peaks(gs, px_per_cm)` 目前硬编码两端禁区：

```python
win = max(3, int(round(BASE_HALF_CM * px_per_cm)))   # BASE_HALF_CM = 0.30 cm
a_margin, b_margin = max(2, int(0.5 * win)), win     # 顶 0.15 cm，底 0.30 cm
```

`_peaks` 实际在平滑后的原始灰度 `dark` 上用局部显著度 `_prominence(dark, i, fw)` 检峰，并不依赖 top-hat 基线窗；在五画板流程下，用户已在 `02 - Lanes` 显式把每条分隔线的首末锚点放到泳道有效起止位置（`Y_top` / `Y_bot`），底部强带（如 10 kD）常落在距 `Y_bot` 仅 `0.06–0.15 cm` 处。固定砍掉底部 `0.30 cm` 会直接漏掉低分子量条带，且用户无法通过 CLI 调整。

实测验证：
- **Purification-022（第 1 道，need=11）**：底边距 `0.30 cm` 时 `nth = 0.32, ratio = 1.13×`（漏 10 kD、整列错位）；底边距 `0.05 cm` 时 11 条全中，`nth = 7.07, next = 0.32, ratio = 22.23×`，10 kD 精准落在 `y = 5.153 cm`。
- **IMG_1586 回归基线（`tests/fixtures/marker-lane-img1586.json`）**：`top = 0.15 cm, bottom = 0.05 cm` 与旧值结果一致，marker 道 `ok = True, nth = 7.38, next = 1.01, ratio = 7.33×`，非 marker 道（1/4/14）全部 `ok = False`（`ratio = 1.06 / 1.02 / 1.22`）。

### 1.1 真实工程验收的判读（Purification-022，默认边距）

默认 `top = 0.15 / bottom = 0.05` 在这个工程上：11 条 marker 带全部落位，10 kD 在 `y = 5.1534 cm`，`profiles.pick_marker` 的**原始闸门**通过（`nth = 7.07`，`next = 0.32`，`ratio = 22.23×`）。但文档与报告里的 `marker_confidence.ok` **仍然可能是 `false`**，原因不在边距：

- `ok` 是**复合置信**，见 `src/epcraft/figure/workbench.py` 的 `confidence` 计算：`pick_marker` 闸门通过 ∧ 每个 MW 槽都落了线 ∧ **没有劈峰提示**，三者同时成立才为 `true`。
- 本工程的 `split_peak_note`（`src/epcraft/gel/mw.py`，`SPLIT_GAP_RATIO = 0.4`）在 `y ≈ 1.32 / 1.46 cm` 判出相邻间距明显小于中位数，给出「识别条带偏多：… 疑似同一带劈成双峰，请微调」，于是 `ok` 保持 `false`。这条启发式**只提示、不并峰、不拒绝**，与边距无关。

所以验收要分开断言：① 边距相关的结论 = `pick_marker` 原始闸门通过、11 条带位（尤其贴底的 10 kD）正确、MW 顺序正确；② `confidence.ok` 是否为 `true` 还取决于劈峰提示，**不要用边距修复去要求它变 `true`**；劈峰提示按原样转达给用户（提示里点名了可疑的那一对 y）。

---

## 2. 设计目标与常量

在 `src/epcraft/gel/profiles.py` 新增两个显式常量（单位 cm）：

| 常量 | 默认值 | 说明 |
| --- | --- | --- |
| `PEAK_TOP_MARGIN_CM` | `0.15` | 剖面顶部禁区（沿用原 `0.5 * BASE_HALF_CM`，避开加样孔底边缘） |
| `PEAK_BOTTOM_MARGIN_CM` | `0.05` | 剖面底部禁区（由 `0.30` 收紧至 `0.05`；约 5–6 px，保留平滑边界安全余量同时不截断贴底的 10 kD 等低分子量条带） |

### 合法性约束

- 两个值都必须是**有限数字**（`NaN` / `±inf` 报错），且 `top_margin_cm >= 0.0`、`bottom_margin_cm >= 0.0`（允许 `0.0`，负数报 `ValueError` / CLI 参数错误）。
- 校验落在两处：`profiles._peak_margins`（库层，任何路径都拦得住）和 `workflow/config.check_peak_margin`（CLI 层，报出是哪一侧的哪个 flag）。
- 像素换算：`a_margin = max(1, int(round(top_margin_cm * px_per_cm)))`（若 `top_margin_cm == 0.0` 则至少留 `1` 像素以保证 `dark[i-1]` / `dark[i+1]` 邻域有效）；`b_margin` 同理 `max(1, int(round(bottom_margin_cm * px_per_cm)))`。
- 若 `a_margin + b_margin >= n - 1`（边距之和吃光剖面），`_peaks` 返回 `(dark, [])`，不崩溃。

---

## 3. 核心算法接口变更

所有检峰入口增加两个带默认值的关键字参数（`None` 表示取对应模块常量，保持向后兼容）：

1. **`src/epcraft/gel/profiles.py`**
   - `_peaks(gs, px_per_cm, top_margin_cm=None, bottom_margin_cm=None)`
   - `pick_marker(ys, gs, px_per_cm, need, gap_ratio=GAP_RATIO, min_prom=MARKER_MIN_PROM, top_margin_cm=None, bottom_margin_cm=None)`
   - `snap_lines(lines, ys, gs, px_per_cm, snap_cm=SNAP_CM, top_margin_cm=None, bottom_margin_cm=None)`
   - `call_bands(ys, gs, sm, px_per_cm, k=K_NOISE, top_margin_cm=None, bottom_margin_cm=None)`
   - `analyze(model, png, lane_names, overrides=None, raw=None, transformed_png=None, top_margin_cm=None, bottom_margin_cm=None)`
     - 内部将 `top_margin_cm` / `bottom_margin_cm` 透传给 `snap_lines` 与 `call_bands`。
     - 若调用方未显式传入（`None`），`analyze` 回退到 `PEAK_TOP_MARGIN_CM` / `PEAK_BOTTOM_MARGIN_CM`；`model["meta"].get("peak_margins")` 的解析**不在 `analyze` 里做**，而由调用方 `workflow/config.peak_margins(args, meta)` 完成（见 §4.2），保证「命令行 > ep-meta > 常量」只有一处实现。

2. **`src/epcraft/gel/marker_redetect.py`**
   - `_lane_scores(model, png, lane, need, transformed_png=None, top_margin_cm=None, bottom_margin_cm=None)`
   - `_lane_scores_many(..., top_margin_cm=None, bottom_margin_cm=None)`
   - `plan(model, png, lane=None, document=None, transformed_png=None, top_margin_cm=None, bottom_margin_cm=None)`
     - 将边距透传给 `profiles.pick_marker`。

---

## 4. CLI 暴露与 `ep-meta` 持久化

### 4.1 CLI 参数

以下命令共用两个参数：

- `--top-margin CM`（`type=float`, `default=None`）：检峰时距泳道顶端的排除距离（cm，默认 `0.15`，不传则沿用 `ep-meta.peak_margins` 或默认值）
- `--bottom-margin CM`（`type=float`, `default=None`）：检峰时距泳道底端的排除距离（cm，默认 `0.05`，不传则沿用 `ep-meta.peak_margins` 或默认值）

涉及命令（`src/epcraft/cli/canvas.py`）：
1. `epcraft transform marker-band-detect DOC ... [--top-margin CM] [--bottom-margin CM]`
2. `epcraft transform sample-band-detect DOC ... [--top-margin CM] [--bottom-margin CM]`
3. `epcraft canvas transform-to-figure DOC [--top-margin CM] [--bottom-margin CM]`（保存显式设置，供后续分析使用）
4. `epcraft canvas transform-to-profile DOC [--top-margin CM] [--bottom-margin CM]`（显式值用于本次分析）
5. `epcraft pipeline ... [--top-margin CM] [--bottom-margin CM]`（透传到上述阶段及导出）

### 4.2 解析优先级与持久化（`ep-meta.peak_margins`）

为保证 `marker-band-detect` → `sample-band-detect` → `transform-to-profile` 三步口径一致（避免用户在检带时调小 `--bottom-margin`，下游 `transform-to-profile` 重跑 `profiles.analyze` 时又丢掉底部条带）：

1. **解析顺序**（在 `src/epcraft/workflow/config.py` 新增辅助函数 `peak_margins(args, meta) -> (top_cm, bottom_cm)`）：
   - 命令行显式传入的值（`args.top_margin` / `args.bottom_margin` 非 `None`）优先；
   - 其次读 `meta.get("peak_margins")` 中的 `top_cm` / `bottom_cm`；
   - 最后回退到 `profiles.PEAK_TOP_MARGIN_CM`（`0.15`）/ `profiles.PEAK_BOTTOM_MARGIN_CM`（`0.05`）。
   - 若任一值不是有限数字或 `< 0`，抛 `ValueError` 给出中文提示（`config.check_peak_margin` 负责把 `--top-margin` / `--bottom-margin` 的名字带进消息）。
2. **写回 `ep-meta`**：
   - `marker-band-detect`、`sample-band-detect` 和 `transform-to-figure` 在用户显式传入 `--top-margin` 或 `--bottom-margin` 时，将合并后的 `{"top_cm": float(top), "bottom_cm": float(bot)}` **原样**写入 `ep-meta.peak_margins`（不四舍五入：同一组值会被后续 standalone 重跑 `transform-to-profile` / `export` 重新解析，必须与这次传给 `profiles.analyze` 的完全一致；贴底带如 10 kD 距底 `0.085 cm` 时，4 位小数足以改变这一条带在不在窗口里）；两个都没给时不写键，效果等同「先沿用已存的 `ep-meta.peak_margins`、没有才用常量」，以后改常量仍能生效。
   - 未显式传入时命令**只读**已存值（`peak_margins(args, meta)` 的顺序同上），不改写 `ep-meta.peak_margins` 这个键（其它阶段的正常改动照常发生）；因此不给 flag 的重跑永远复用上次落盘的确切值。
   - `transitions._common`（`transform-to-profile`）与 `workflow/export._report`（Figure 导出 / `fig.mw.json` 重算）都经 `peak_margins(args, meta)` 解析后传给 `profiles.analyze`，所以 `marker-band-detect` 时调小的底边距不会在派生阶段被丢掉。`export` 因此与 Profiles 同口径，写出同一条带表。
   - `pipeline` 把两个 flag 透传给每个阶段（`pipeline._stage_args` 的默认字段表）；从 `transform-to-profile` 或 `export` 起步时，边距只在本次运行中使用。经过检带阶段或 `transform-to-figure` 时，显式边距会落盘。显式传入的值在 `cmd_pipeline` 里先过 `check_peak_margin`（早于 `wdoc.connect_existing` 和任何 stage 写入），非法值 exit 2 且文档字节不变；未传的一侧照旧留给运行期按 ep-meta / 常量解析。
3. **终端提示**：
   - 若实际使用的边距不同于默认值，在 `marker-band-detect` / `sample-band-detect` 输出中打印一行 `[i] 检峰边距：顶 %.2f cm，底 %.2f cm`，方便复现与排查。

---

## 5. 文档与测试要求

1. **单元测试与回归测试**
   - `tests/core/test_core.py`：
     - 验证 `_peaks` / `pick_marker` / `call_bands` 接受 `top_margin_cm` / `bottom_margin_cm`；
     - 验证贴底条带（距底 `0.08 cm`）在默认底边距 `0.05 cm` 下可检出，调大至 `--bottom-margin 0.30` 后被排除；
     - 验证负数边距抛出 `ValueError`，超大边距（吃光剖面）安全返回空列表；
     - 验证 `IMG_1586` 回归基线在默认边距下全部通过。
   - `tests/cli/test_cli.py`：
     - 验证 `transform marker-band-detect`、`transform sample-band-detect`、`pipeline` 均正确解析 `--top-margin` 与 `--bottom-margin`，缺省值为 `None`。
   - `tests/gel/test_marker_redetect.py`：
     - 验证 `marker_redetect.plan` 透传边距参数，且 `cmd_marker_band_detect` / `cmd_sample_band_detect` 将显式边距写入 `ep-meta.peak_margins` 并被 `transform-to-profile` 复用；同一组值也要被 `export` 重算报告沿用（`tests/cli/test_workflow.py`），`pipeline` 的直传与落盘分别覆盖。
2. **文档更新**
   - 更新 `skills/epcraft-label/references/photo-labeling-conventions.md` 与 `skills/epcraft-label/SKILL.md` / `README.md`，说明 `--top-margin` / `--bottom-margin` 参数及默认值。
