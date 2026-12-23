# 区间连续积分与多峰自动合并（ROI / MW 窗口 AUC + 诊断对比）设计规格

> 状态：规格已确认，待实现（Epic `ep-3jv`，子任务 `ep-3jv.1`）。
> 范围：`src/epcraft/densitometry/`、`src/epcraft/plotting/`、`src/epcraft/cli/densitometry.py`、`tests/`、`docs/`、`skills/epcraft-quantify/`。
> 继承并扩展 [光密度定量规格](densitometry.md)（`ep-30o` 单一 flank 基线、`ep-adl` 重叠峰簇、`ep-sy4` 幂律 NLS、`ep-ylp` 显式外推）与 [无 marker 剖面规格](no-marker-profile.md)。编写于 2026-12-08。

---

## 1. 背景与目标

### 1.1 现状

当前 EPCraft 光密度定量是「**检峰 → 手工拼峰**」：

```
measure ──► dens.json ──► curve --std "lane:1+2+3=conc" ──► curve.json ──► quantify ──► quant.json
```

- `measure` 对每条泳道逐带独立积分（重叠带自动成簇、外侧共用 flank 基线，`ep-adl`）；
- 需要把一条泳道里的多条带（例如 BSA 单体 + 二聚体 + 三聚体，或拖尾主带 + 弱次带）合并成一个标准点时，用户只能写 `--std "3:1+2=20"`、`--sample "A=9:1+2+3"`，用 1 基带序号手工挑带。

### 1.2 三个结构性缺陷

1. **交互脆弱（易错、不可复用）**：同一蛋白系列的不同浓度因信噪比不同而检出条带数不同——低浓度道检出 1–2 条，高浓度道检出 1–6 条（拖尾被切成多峰、弱带时有时无）。`--std "3:1+2+3=20,4:1+2=10"` 这样的手工序号在任何一道检峰结果变化后即失效，写全 `:1+2+…` 极易在低/高浓度道之间错位挑带，且换一次参数就得重编一遍。
2. **「检出峰再求和」的系统性偏差**：
   - **低浓度负偏**：低于 `--min-ink`（默认 0.5 灰度）的弱带、各部分在 `min_ink` 附近被截断的拖尾/肩峰不进入检出列表，求和漏掉这部分信号 → 低浓度的 `area_flank` 系统偏低，低端标准点相对线性拟合呈负残差（标曲在原点附近向上弯）；
   - **高浓度依赖边界与局部基线**：相邻/重叠峰在高浓度时彼此挤压，求和结果取决于每峰窗口边界（中点钳制、谷底分割或 `--split gaussian` 拟合）以及各自局部 flank 斜坡的切法，同一总墨量随浓度变化会有不同的切法 → 高浓度的合并面积对局部决策敏感。
3. **缺少按分子量 / 迁移位置的连续区间积分原语**：
   - 无法直接回答「这张胶上 >40 kDa 的全部染色信号（扣基线后）是多少」——`--sample-band LO,HI` 只在窗口内**选**单条带，不是积分区间；
   - 连续区间的总墨量**与阈值无关**（不需要 `min_ink`、不需要检出条带），低/高浓度口径一致，可以复用给寡聚体、交联拖尾（smear）、降解产物等「没有明确单峰形状」的区间。

### 1.3 交付物

1. **原生 ROI 连续积分**：三条互斥位置旗标 `--mw-range` / `--y-range` / `--rf-range`，在 `measure` / `curve` / `quantify` / `plot-bands` 全部可用；`fig.bands.png` 上以半透明**区间底色 + 边界虚线 + 信号填充**标出 ROI，区间外邻近带与染料前沿仍可见以便视觉 QC。
2. **离散多峰自动合并 + 诊断对比**：`curve` / `quantify` 的 `--mode peaks` 按同一区间窗口自动合并全部检出带；同时在终端、`curve.json` / `quant.json`、Markdown 报告和图上输出「连续 ROI 积分 vs 检出峰之和」对比（`diff_area`、`diff_pct`，`|diff_pct| ≥ 15%` 自动给中文漏峰/底噪警示）。

---

## 2. 统一区间文法与解析（`src/epcraft/densitometry/roi.py`）

新模块 `roi.py`（纯函数、无 I/O、无 Matplotlib），所有区间解析与积分数学集中于此，`contracts.py` 只增加常量。

### 2.1 三条互斥旗标

`measure` / `curve` / `quantify` / `plot-bands` 四个子命令均新增三条**互斥**位置旗标（argparse `add_mutually_exclusive_group()`，CLI 层拒绝同时给多条）：

| 旗标 | 单位 | 语法 | 示例 |
|---|---|---|---|
| `--mw-range LO:HI` | kDa | `LO` 为非负有限数（或空，表示剖面底端 `y[-1]`）；`HI` 为正有限数或 `inf` / 空（表示剖面顶端 `y[0]`），大小写不敏感 | `40:inf`（≥40 kDa）、`20:80`、`:40`、`0:40` |
| `--y-range Y0:Y1` | cm（自胶面顶端） | `0 ≤ Y0 < Y1` | `:3.5`（顶端到 3.5 cm）、`0.5:inf`、`1.2:3.4` |
| `--rf-range R0:R1` | 相对迁移率 | `0 ≤ R0 < R1 ≤ 1` | `0.2:0.8` |

**开放端与拒绝规则**（每个旗标各自独立校验，统一报单行中文 `RuntimeError`）：

- 只允许**一端的开放**（`LO` 或 `HI` 为空/`inf`/`:` 的一侧）；两端同时开放（`0:inf`、`:`、`:inf`、`0:`、`-inf:inf` 等）一律拒绝：整胶区间请用 `--rf-range 0:1` 或 `:*`（整道合计）；`--mw-range` 不接受 `:*`。
- 语法必须是 `A:B` 恰好一个冒号；冒号内外空白容忍；任一数值非法、`NaN`、负数（`LO` 或 `Y0`/`R0` 为负）、`HI <= LO`、`R1 > 1`、`R0 < 0`、`HI` 含除 `inf`（及 `INF`/`Inf`）外字母等 → 拒绝。
- `--mw-range`：`LO` 为空或 `0` 均表示「底端无下界」；`HI` 为空/`inf` 表示「顶端无上界」。**至少一端必须是有限数值**（`0:inf`、`:inf`、`0:` 都拒绝），且 `LO < HI`（两端有限时）。拒绝文案给出例子：`--mw-range 40:inf`。
- `--y-range`：`Y0` 为空或 `0` 表示胶面顶端；`Y1` 为空/`inf` 表示底端；至少一端有限；有限边界必须**与剖面区间 `[y[0], y[-1]]` 有非空重叠**，否则拒绝并给出剖面行范围。有限边界可略超出剖面（例如 `:3.5` 当 `y[-1]=3.0` 时自然截到 `y[-1]`），但完全落在剖面外或倒置（`Y0 >= y[-1]` 或 `Y1 <= y[0]` 且无交集）拒绝；`Y0 == Y1` 拒绝。
- `--rf-range`：`0 ≤ R0 < R1 ≤ 1`，两端都必须有限（不开放），两端都在 `[0,1]` 内后映射到 y：`y = top_cm + rf * (bottom_cm - top_cm)`，其中 `(top_cm, bottom_cm)` 取 `source.window` 的 `top_cm` / `bottom_cm`（`dens.json` 顶层 `source.window`）；该键缺失或非数字时**回退**到 `[y[0], y[-1]]`（全剖面等价于 `[0, 1]`，即 `v = (rf - 0) / 1`）。
- `measure` 的 `source.window` 来自报告 v2 的 `window` 对象（`load_report` 的校验要求 `window` 为对象）；`curve` / `quantify` 读取 `dens["source"]["window"]`。

**解析入口**（`roi.py` 公开）：

```python
MW_RANGE_FLAG = "--mw-range"; Y_RANGE_FLAG = "--y-range"; RF_RANGE_FLAG = "--rf-range"
ROI_FLAGS = (MW_RANGE_FLAG, Y_RANGE_FLAG, RF_RANGE_FLAG)
ROI_KINDS = ("mw", "y", "rf")

def parse_range(kind, text) -> dict        # 见 §2.5 规范区间 dict；解析失败单行中文 RuntimeError
def parse_roi_flag(mw_range=None, y_range=None, rf_range=None) -> dict | None
                                            # 三条互斥校验：>1 条非空 → RuntimeError；全空 → None；否则 parse_range
```

`parse_roi_flag` 是 CLI 与库共用的入口：库函数（`build_curve`、`quantify`、`plot_bands`）接受已解析好的区间 dict 或原始字符串；建议接受统一的关键字参数 `region=`/`roi=`，由 CLI 先 `parse_roi_flag` 得到 dict 再传入（见 §4/§5），下表为接口约定。

### 2.2 分子量 → y 的精确反演 `y_of_mw`

- 输入：`calibration.points`（报告 v2，排序规则为 `[[y_cm, mw_kda], ...]`，`y_cm` 升序、`mw_kda` 降序）。`measure` 将其**持久化**到 `dens["source"]["calibration"]`（仅当报告带上 `calibration` 时，见 §4.1），因此 `curve`/`quantify` 之后可以直接反演而无需再读报告。
- 数学：在相邻两条 marker 点之间对 `log10(MW)` 关于 `y_cm` **分段线性插值**——恰好是 `src/epcraft/gel/mw.py::_log_at` 的严格逆函数：

  ```
  给定 mw（kDa），找相邻标定点 (y0, m0), (y1, m1) 使 m1 <= mw <= m0（m0 在上、m1 在下）：
      t = (log10(mw) − log10(m0)) / (log10(m1) − log10(m0))
      y = y0 + t * (y1 − y0)
  ```

  标记点本身返回该点 `y`（容差 `FUZZ`）。不做全局拟合（`mw.py` 的既有约定）。
- **严格不外推**：有限 MW 边界若落在 `[min_mw, max_mw]`（标定点 `mw_kda` 的最小/最大值）之外 → 单行中文 `RuntimeError`，点名标定范围并建议改用 `inf`（例如要取上尾部则写 `40:inf` 而不是 `40:200` 当 200 大于最大标定 MW）：
  `--mw-range 的上界 200 超出 marker 标定范围 10–250 kDa（不外推）；要含顶端写 40:inf`
- **标定点不足**：`calibration.points` 少于 2 点（含无 marker 模式 `no_marker: true`）时，`--mw-range` 一律拒绝，单行中文 `RuntimeError` 提示改用 `--y-range` 或 `--rf-range`：`没有 marker 标定（calibration.points < 2），--mw-range 无法换算；请用 --y-range 或 --rf-range`
- 仅依赖 `math.log10`，与 `mw.py::_log_at` 互逆：`_log_at(build_cal(pairs), y_of_mw(cal, mw)) == log10(mw)`（在 `FUZZ` 内）。

### 2.3 区间解析后的几何语义

每条命令把区间解析为**胶级**的 `y` 窗口 `[y0, y1]`（cm，不依赖单道剖面），各泳道再夹到自己的剖面：

| kind | 解析 | 规范 dict 的 `window_cm` |
|---|---|---|
| `mw` | `LO` 有限 → `y(LO)`；`LO` 空/0 → `y[-1]`（底端）。`HI` 有限 → `y(HI)`；`HI` 空/`inf` → `y[0]`（顶端） | 写出：`[y(HI), y(LO)]`（开放端用 `y[0]` / `y[-1]`；按 §2.2 反演，标定不足已被拒绝） |
| `y` | `Y0` 空 → `y[0]`；`Y1` 空/`inf` → `y[-1]`；有限值按给定保留（可超出剖面，使用时夹到 `[y[0], y[-1]]`） | `[max(y[0], Y0), min(y[-1], Y1)]` |
| `rf` | `y = top_cm + rf * (bottom_cm − top_cm)` | `[y(R0), y(R1)]` |

- `--mw-range` 在 `measure` 里换算时使用报告的 `calibration.points` 和该道自己的 `y` 剖面包络：若某道的剖面 `[y[0], y[-1]]` 与胶级 `[y0, y1]` 不相交（例如 `40:inf` 的 `y(40)` 在短剖面底端之下）→ 该道为「区间内无行」，面积 `0.0`、`bands_in_roi: []`、`notes` 记一句中文说明（不报错）。
- 有限 MW 边界仍须在标定范围内（§2.2），否则拒绝；这意味着 `40:inf` 的唯一边界 `y(40)` 一定可求。

### 2.4 规范区间描述（JSON 可序列化、纯函数）

```python
{
  "kind": "mw" | "y" | "rf",
  "spec": "40:inf",          # 规范化后的用户原文（小写 inf、保留数值原文；用于展示与回显）
  "lo": 40.0,                # 数值或 null（无下界时）
  "hi": null,                # 数值或 null（无上界；绝不出现 Infinity）
  "label": "MW >=40 kDa"     # ASCII 英文标签，供终端/图/Markdown 使用
}
```

- **永不在 JSON 写 `Infinity` / `NaN`**：开放端用 `null`，人类可读字符串放 `spec`（`"40:inf"`）。`write_json` 之后检查整份文件无 `Infinity`/`NaN`（沿用 `test_densitometry._finite` 风格断言）。
- `label` 规则（全部 ASCII，图里直接用）：
  - `mw`：两端有限 → `MW 20–80 kDa`；上开放 → `MW >=40 kDa`；下开放 → `MW <=40 kDa`（底部 `LO=0` 不开放，写 `<=`）。
  - `y`：两端 cm，如 `3.0–4.5 cm`、`<=3.5 cm`、`>=0.5 cm`。
  - `rf`：`Rf 0.20–0.80`。
- 数值字段一律 `_num(value, 4)`（`values.py` 的舍入约定），`None` 原样保留。

### 2.5 与 `dens.json` 的落盘约定（`dens["roi"]`）

`measure` 提供任一区间旗标时，写入顶层：

```json
"roi": {"kind": "mw", "spec": "40:inf", "lo": 40.0, "hi": null, "label": "MW >=40 kDa",
        "window_cm": [0.15, 2.85]}
```

- `window_cm`：只要 `measure` 能解析出胶级 `[y0, y1]` 就写入（`y` / `rf` 恒可解析；`mw` 在 `calibration.points ≥ 2` 时按 §2.2 反演后写出，标定不足时 `--mw-range` 已被 §2.2 拒绝，故必写）。`curve` / `quantify` 继承的 `region.window_cm` 同此约定。

---

## 3. 连续 ROI 积分与峰和诊断数学（`roi.py`）

### 3.1 `measure_roi_lane`

```python
def measure_roi_lane(lane, y0, y1, flank_cm, *, warped_af=None, ramp=None) -> dict
```

**纯函数**，输入为 `measure` 内部已规划的 lane（`profile.y_cm/gray/baseline_global/area_factor` + 该道 `bands` 列表），输出该道在 `[y0, y1]` 的 ROI 积分结果 dict（未舍入；舍入由调用方按 `_num` 统一处理——沿用 ruling R2）：

1. **校验**：`y0 < y1`（否则 `ValueError`）；`[y0, y1]` 内至少有 2 个剖面行（否则该道记 `notes` 并返回 `area_flank: 0.0` 的结果或由调用方按 §2.3 记「区间内无行」；函数仍返回零样本结果，不抛异常）。
2. **基线（复用既有 flank 斜坡契约）**：调用 `bands._flank_levels(y, gray, y0, y1, y[0], y[-1], flank_cm, base)`，再 `bands._ramp_dict(left, right)`。与单峰同口径：
   - 左侧 flank = 行 `[max(y[0], y0 − fw·dy), y0)`，右侧 flank = 行 `(y1, min(y[-1], y1 + fw·dy)]`，`fw = max(2, round(flank_cm / dy))`；左右各取中位数 gray，连成直线斜坡；
   - 任一侧不足 2 行 → 取该侧窗边缘行（`y0` / `y1`）的 `baseline_global` 作为端点（`left[2]` / `right[2]` 为 `False`），`source: "global"`；`y0 == y[0]`（例如 `40:inf` 的顶端开放端、或胶面顶端）时左 flank 天然不足 → `flank_fallback_left` tag + 中文 note（同 `measure` 既有文案风格）；右 flank 用 `(y1, min(y[-1], y1 + flank_cm)]` 的中位数。
3. **斜坡信号**：`ink_roi[k] = ramp_at(ramp, y[k]) − gray[k]`（`_ramp_at` 线性夹紧）。
4. **面积因子（warped 2D 非刚性泳道）**：`af = warped_af or profile.area_factor`；`w_ink[k] = ink_roi[k] * af[k]`（无 `af` 时恒等）。积分用 `w_ink`，保证二维染色量守恒，与 `measure` 逐带积分完全一致（`warped` tag 照旧）。
5. **面积**：`area_flank = area_of(y, w_ink, y0, y1)`（梯形规则，单位 `gray·cm`）。
6. **饱和标记**：`clipped, flat_top = _saturation(gray, y, y0, y1, min_ink)`（与 `measure` 同规则：窗内 `gray <= 8`；≥3 行在最小值 +1 灰度内）。
7. **窗内离散带**（自动包含高 MW 寡聚体）：`bands_in_roi` = 所有 `lane["bands"]` 中满足 `y0 − FUZZ <= band["y_cm"] <= y1 + FUZZ` 的 **1 基** `index`，升序列表（如 `[1, 2, 3, 4]`）；显式包含 `mw_kda: null` 的带（`--mw-range 40:inf` 时顶端无标定 MW 的寡聚体也计入，因为它们在窗内）。`peaks_band` = `"+".join(str(i) for i in bands_in_roi)` 或 `None`（`bands_in_roi == []`）。**注意**：这里只按 y 窗筛带，与 `--mode peaks` 的自动合并一致；有空窗时 `peaks_band = None`、`peaks_area = 0.0`。

### 3.2 诊断对比

```python
ROI_DIFF_WARN_PCT = 15.0   # contracts.py
```

- `peaks_area` = 窗内各带 `area_flank` 之和（`0.0` 若无带）。
- `diff_area = area_flank − peaks_area`（单位 `gray·cm`，可正可负）。
- `diff_pct = (diff_area / area_flank * 100.0)` 当 `abs(area_flank) > FUZZ`，否则 `None`（`abs` 覆盖负噪声面积，避免除零）。
- **自动警示**（`notes`，中文，单行）：当 `diff_pct is not None and abs(diff_pct) >= ROI_DIFF_WARN_PCT and area_flank > 0`：
  - 正值（连续性面积大于峰和）→ 提示**漏峰 / 拖尾 / 肩峰**：`泳道 %d 的 ROI 面积比窗内检出峰之和多 %.1f%%（+%.2f gray·cm）：窗内有低于 min_ink 的弱带、拖尾或检出漏掉的肩峰，峰和偏低`
  - 负值（峰和大于连续性面积）→ 提示**窗口/基线不匹配**：`泳道 %d 的峰和比 ROI 面积多 %.1f%%（%.2f gray·cm）：窗内检出峰的积分窗口或 flank 基线跨出 ROI，窗内外带可能被多算，请核对 --mw-range/--y-range 边界`
  - 这两种 note 与 `format_*` 的 `[i]`/`注：` 打印同约定；判据只用 `abs(diff_pct) >= 15.0`。

### 3.3 返回结果与落盘字段

`lane["roi"]`（`dens.json`）及同结构的 `peaks` 诊断（`curve.json` / `quant.json`）：

```json
{"window_flank": [0.15, 2.85], "area_flank": 123.4, "ramp": {"left": [0.15, 201.3], "right": [2.93, 198.7], "source": "global"},
 "clipped": false, "flat_top": false,
 "bands_in_roi": [1, 2, 3], "peaks_band": "1+2+3", "peaks_area": 101.2,
 "diff_area": 22.2, "diff_pct": 18.0, "notes": ["..."]}
```

- 字段舍入：`area_flank` / `peaks_area` / `diff_area` 3 位；`diff_pct` 2 位；`window_flank` / `ramp` 4 位 / 2 位（同 `measure` 既有 `_num`）。
- `curve.json` / `quant.json` 的 `diagnostic` 只保留上游需要的子集（`window_cm`, `roi_area`, `peaks_area`, `bands_in_roi`, `diff_area`, `diff_pct`），见 §4.2/§4.3。

---

## 4. 流水线集成与向后兼容

### 4.1 `measure`（`dens.json`）

**新参数**：`measure(report, ..., *, mw_range=None, y_range=None, rf_range=None)`（或 `roi=` 关键字；CLI 三条旗标互斥，库层也检查至多一条）。

- **始终**在 `dens["source"]` 中保留 `calibration`（**仅当报告的 `calibration.points` 非空时**）：`{"method": ..., "marker_lane": ..., "points": [[y_cm, mw_kda], ...]}`（有 marker 的 v2 报告必有，以便 `curve`/`quantify` 直接做 MW 反演；无 marker 或 `points: []` 时不写该键，与既有 `dens["source"]` 键集合完全向后兼容）。当泳道经过 2D 非刚性拉直（`warped: true`）且报告 `profile` 含 `area_factor` 时，将其原样保留在 `dens["lanes"][].profile["area_factor"]` 中以便下游实时 ROI 积分保持二维墨量守恒；未拉直泳道的 `profile` 不新增键。
- **不传区间旗标**：不写 `dens["roi"]`，也不写任何 `lane["roi"]` → 与既有 `dens.json` 逐字节兼容（`measure` 幂等性测试不变）。
- **传了区间旗标**：
  - 写顶层 `dens["roi"]`（`kind`, `spec`, `lo`, `hi`, `label`, `window_cm` 按 §2.5）。
  - 对每条已测泳道调用 `measure_roi_lane`，写 `lane["roi"]`（§3.3）；`notes` 追加到 `lane["roi"]["notes"]` 及顶层 `dens["notes"]`（同 `measure` 现有 note 风格）。
  - `cmd_measure` 每条泳道打印一行 ROI 与峰和对比，如 `泳道 9 S1：ROI 24.1 gray·cm，窗内 2 带（峰和 18.2，Δ +5.9 / +24.5%）`；≥15% 时追加 `[!] 峰和偏低，可能漏峰/拖尾` 或 `[!] 峰和偏高，核对边界/基线`；并在 stdout 开头打印 `[i] ROI: MW >=40 kDa（y 0.15–2.85 cm）`。
  - **`bands_in_roi` 为空**的 lane 照常写 `roi`（`peaks_area: 0.0`；`diff_pct: null` 当 `area_flank ≈ 0`，否则 100% 且 note 提示）。

### 4.2 `curve`（`curve.json`）

**新参数**：`build_curve(..., mode="auto", region=None)`，其中 `region` 是 `parse_roi_flag(...)` 的结果或 `None`。CLI 新增互斥位置旗标（同 §2.1）与 `--mode auto|roi|peaks|band`（默认 `auto`）。

**区间解析优先级**：

1. `curve` 命令行显式给了区间旗标 → 该旗标**覆盖** `dens["roi"]`（`dens["roi"]` 只作缺省继承）。
2. 未给旗标 → 用 `dens.get("roi")`（若有）。
3. 有效区间 = 上面得到的区间；`mode` 解析：
   - `mode == "auto"`：有有效区间 → `"roi"`；否则 `"band"`；
   - `mode == "roi"` 或 `"peaks"` 但没有任何有效区间（既无旗标也无 `dens["roi"]`）→ 单行中文 `RuntimeError`：`--mode roi 需要区间（--mw-range / --y-range / --rf-range，或 dens.json 由 measure 带区间生成）`；
   - `mode == "band"` 显式忽略 `dens["roi"]`，用经典离散带选择。
4. `mode` 落盘：`region.mode`（`"roi"` 或 `"peaks"`）随 `region` 一起写出；使用 `band` 模式（含 `auto` 解析为 `band`）时不写 `region` / `diagnostics` / `mode` 字段，保持经典 `curve.json` 逐字节兼容。

**`--std` 条目解析**：

- 显式 `:BAND` 选择器（`:2`、`:2+3`、`:*`）行为不变；此外若存在有效区间，`:` 后可写 `:roi`（该道按 ROI 连续积分）与 `:peaks`（该道窗内峰自动合并）作为显式 token（多带和写法 `2+3` 不与之混用）。`_parse_band_spec` 扩展识别 `roi` / `peaks`（仅当区间有效才接受，否则拒绝）。
- 省略 `:BAND` 时（如 `1=2.0,2=1.0,3=0.5`）：
  - `mode == "roi"`：该标准道用 ROI 连续积分，`entries` 记 `[lane, "roi"]`。**空带道也照常工作**（`bands == []`，包括空白标准道 `mass == 0`）：对自身剖面在**同一 ROI `[y0, y1]`** 上积分（不再沿用「平均单带窗口」的老规则；正是为了同一口径）。仍拒绝 `mass == 0` 但有带道（`bands_in_roi` 非空），报错同既有 `标准道 质量是 0，但这条泳道检出了 N 条带`；`mass == 0` 且 `bands_in_roi == []` 允许（空白标准道，在 ROI 内无带即可）。
  - `mode == "peaks"`：自动合并窗内检出的全部带（`bands_in_roi`），`entries` 记 `[lane, "1+2+3"]`（规范 `'+'` 连接，升序）；只有 1 条带时记 `[lane, "1"]`（或该带 `index` 的 int 形式，与 `curve` 既有约定一致——统一取 `int`）；空带道：`mass > 0` 时报错提示改用 `--mode roi`（`泳道 %d 的区间内没有检出条带，--mode peaks 无法合并；请改 --mode roi 做连续积分`）；`mass == 0` 的空白标准道走其 `bands_in_roi == []` 的特殊路径（返回 `None` 并同 `roi` 模式在 ROI 窗口积分）。
  - `mode == "band"`：不变（经典 `strongest` / `:*` / `_blank_window`）。
- 显式 `:BAND` token 在 `mode == roi` 下仍按经典单带/多带和计算（用户显式要求单带时尊重之），并在 `entries` 中如常记录；只有当省略时走自动。

**Schema 新增（仅在 `roi` 或 `peaks` 模式生效时写出，经典 `curve.json` 逐字节兼容）**：

- 顶层 `"region": {"mode": "roi"|"peaks", "kind": "mw"|"y"|"rf", "spec": "...", "lo": ..., "hi": ..., "label": "...", "window_cm": [y0, y1]}`。
- 顶层 `"diagnostics"`：每个标准道一项（仅 `mode` 为 `roi` 或 `peaks` 时写；每道一次，包含 `lane` 号、质量、是否 `used`、窗口、ROI 面积、峰和、窗内带、差值与百分比）：

```json
"diagnostics": [{"lane": 2, "mass": 20.0, "used": true, "window_cm": [0.15, 2.85],
                 "roi_area": 123.4, "peaks_area": 101.2, "bands_in_roi": [1, 2, 3],
                 "diff_area": 22.2, "diff_pct": 18.0}]
```

- `format_curve`：在有 `region` 时首行后打印一行区间头（`区间：MW >=40 kDa（ROI 连续积分）· 窗 0.15–2.85 cm`），并在表格后打印每条标准道的 ROI vs 峰和诊断汇总行（`诊断 泳道 2：ROI 123.4 vs 峰和 101.2 [3带]，Δ +22.2 / +18.0%`），`|diff_pct| ≥ 15%` 时附加 `[!] 漏峰/拖尾` 或 `[!] 核对边界/基线` 备注。点/残差/注的既有行不变。

### 4.3 `quantify`（`quant.json` + `.report.md`）

**新参数**：`quantify(..., mode="auto", region=None)`。CLI：三条互斥位置旗标（`--mw-range`/`--y-range`/`--rf-range`）与 `--mode auto|roi|peaks|band`（默认 `auto`）。

**继承与安全（与 `curve` 共享同一积分口径）**：

1. 若 `curve` 带 `"region"` → `quantify` 自动继承 `region` 与其中的 `mode`。标准道与样品道永远共享同一区间与模式。
2. 若用户**显式**给了区间旗标或 `--mode`，且与 `curve["region"]` 不一致 → 单行中文 `RuntimeError` 拒绝：`curve 已用区间 MW >=40 kDa / 模式 roi；标准道与样品道必须用同一区间和模式（去掉 --mw-range/--mode，或重新 curve）`。只给区间但 mode 相同 → 仍是冲突（区间必须一致）；只给 `--mode` 但不同 → 冲突。给 `--mode auto` 视为未指定。
3. 若 `curve` **没有** `"region"`（经典 band 曲线）：
   - 未给旗标且 `mode` 为 `auto` → 经典行为（不变）；
   - 给了旗标 + `--mode peaks` → 允许：样品道按窗内检出峰自动合并（相对 band 曲线没问题的离散求和）；
   - `--mode roi` 且曲线没有 `region` → 允许但打印**明确中文警告**（单行，顶层 `notes` 记一句）：`标曲是单带模式而样品按 ROI 连续积分：标准与样品口径不同，仅作参考；建议用同一区间重新 curve`。`--mode peaks` 而无区间旗标 → 同 `curve` 的 `RuntimeError`（无有效区间）。
   - 给了 `--sample-band LO,HI` 时 100% 保留既有语义：按 kDa 窗口**选**带（不是积分区间），`>1` 条带且无 `--mode peaks` 依然拒绝；**不能**与 `--mw-range`/`--y-range`/`--rf-range` 同时使用（互斥冲突 → `RuntimeError`，同 `curve` 的语义）。
4. 启用 `roi` / `peaks` 时记录顶层 `quant["region"]`（同 `curve["region"]` 形状，加 `"diagnostic"` 的字段，见下）。

**样品成员解析**：

- 成员无显式 `:BAND` 时：
  - `mode == roi`：该道在 ROI `[y0, y1]` 上连续积分 → `band: "roi"`、`y_cm: null`、`mw_kda: null`、`area: roi_area`（即使该道 0 检出峰也照常工作——低浓度弱带/拖尾的诉求）；显式 `:BAND` 仍按经典单带/多带和。
  - `mode == peaks`：自动合并 `bands_in_roi` → `band: "1+2+3"`（单带时为 `int`；空带道 `RuntimeError` 提示用 `--mode roi`）。
  - `mode == band`：经典行为不变。
- 每个成员在 `roi`/`peaks` 模式下带 `"diagnostic": {"window_cm": [y0, y1], "roi_area": ..., "peaks_area": ..., "bands_in_roi": [...], "diff_area": ..., "diff_pct": ...}`。
- `format_quant`：在有 `region` 时打印区域头，每成员行后跟诊断：`ROI 24.1 vs 峰和 18.2 [2带], Δ +5.9/+24.5%`；`|diff_pct| ≥ 15%` 时附加 `[!] 可能漏峰/拖尾` / `[!] 核对边界/基线`。无 `region` 时输出逐字不变。
- `format_quant_report`（`.report.md`）：在误差来源说明之后、备注之前新增章节 **「## 5. 区间连续积分 vs 检出峰之和诊断」**（若存在备注则备注自动顺延为 `## 6. 备注`；若 `curve` 带 `diagnostics`，先列标准道表，再列样品表；无区间时整节省略且备注仍为 `## 5. 备注`），表格列：`泳道 / 质量或样品 / ROI 面积 / 峰和 / 带数 / Δ 面积 / Δ% / 状态`；状态列按 15% 阈值标 `OK` / `峰和偏低（漏峰/拖尾）` / `峰和偏高（核对边界）`。低浓度峰丢失 / 拖尾泄漏一眼可见。

**`quant.json` 顶层新增**（仅在有 `region` 时）：`"region"`（含 `mode/kind/spec/lo/hi/label/window_cm`）。经典输出键集合不变。

---

## 5. 可视化（`plotting/bands.py`、`plotting/curve.py`、`cli/densitometry.py`）

### 5.1 `plotting/bands.py::plot_bands`

- **新关键字参数** `roi=None`（keyword-only，**可选**）：`plot_bands(dens, out, baseline="flank", lanes=None, cols=2, width=1120, *, groups=None, roi=None)`。
  - `roi is None` 且 `dens.get("roi")` 存在 → 自动取 `dens["roi"]`（无需 `plot-bands` 手传）；
  - **`roi=False`** 或 special sentinel：显式禁用（`--no-roi` 用），即使 `dens["roi"]` 存在也画经典逐峰视图；
  - CLI `plot-bands` 新增 `--mw-range`/`--y-range`/`--rf-range`（互斥，覆盖 `dens["roi"]`）与 `--no-roi`（强制经典离散视图）。`--no-roi` 与区间旗标互斥。

### 5.2 ROI 视觉设计（`fig.bands.png`）

- 面板 x 轴范围：`[y0 − ctx, y1 + ctx]`（`ctx = max(0.20, min(0.45, 0.25 * (y1 − y0)))`，夹到剖面 `[y[0], y[-1]]`），让区间外相邻带与染料前沿仍可见，便于 QC 看「带是否跨出区间」。
- **单道 tile（lane 视图 / 未分组）**：画该道 `ink_roi = roi_ramp − gray` 在面板 x 范围内的连续曲线；
  - 画全程半透明竖向底纹 `axvspan(y0, y1, color=..., alpha=0.08)`，并在 `[y0, y1]` 内画 0 轴到 `ink_roi` 的填充（正值 `alpha=0.26`，负值 `alpha=0.12`）；
  - 在 `y0`、`y1` 画竖向虚线边界并标注 ASCII 英文（`40 kDa` 或 `2.85 cm`，用 `_safe_ascii`）；
  - 区间内检出峰画成实心点（区间外的峰画空心/灰化标记，若在视野内），让被漏掉的拖尾/肩峰一眼可见；
  - 图例行显示 ROI 面积、峰和、`Δ%` 与 flags。
- **分组叠加 tile（`Standards` 与 `--group`）**：整组只画一次 `axvspan(y0, y1)` 底纹与边界竖虚线；每个成员的连续 `ink_roi` 轨迹叠加（按 `@conc` 用 coolwarm 着色，底色深色描边保证中灰可见，同既有 group 折线规则）；图例表格列：`lane`, `label`, `conc`, `ROI area`, `peaks (Δ%)`, `flags`（全部英文 ASCII，matplotlib 内零 CJK）。
- `plot` 自动把 `curve.get("region")`（或 `dens.get("roi")`）传给 `plot_bands`；`_standards_members` 能处理 `[lane, "roi"]` 条目；`_selected_bands` 在 ROI 模式给 `(lane, "roi")`，在 peaks 模式给规范 `(lane, "1+2+3")`。

### 5.3 `plotting/curve.py`

- `_band_key` 接受 `"roi"`（与 `None`、`int`、`"2+3"` 并列）。
- 当 `curve.get("region")` 存在时，在注释/副标题（英文 ASCII）注明活动区间，例如 `ROI: MW >=40 kDa` 或 `Peaks: MW >=40 kDa`。

---

## 6. 测试与验收标准（子任务 `ep-3jv.5`）

显式测试矩阵覆盖（新文件 `tests/densitometry/test_roi*.py` + 扩展既有用例，全部合成报告 v2，无用户文件）：

1. **区间解析**：三条旗标正常解析（`40:inf`、`20:80`、`:40`、`0:40`、`:3.5`、`0.5:inf`、`0.2:0.8`），开放端正确映射；`0:inf`、`:`、`:inf` 拒绝；`LO ≥ HI` 拒绝；负数/`NaN`/非法 token 拒绝；`inf` 大小写（`INF`、`Inf`）等价；`--rf-range` 用 `source.window`、缺失时回落 `[y[0], y[-1]]`；互斥旗标同给拒绝；单行中文 `RuntimeError`。
2. **`y_of_mw`**：与 `gel.mw._log_at` 精确互逆（`FUZZ` 内）；标记点自身边界值；有限边界超 `[min_mw, max_mw]` 拒绝（含建议 `inf` 的一行中文）；`calibration.points < 2` / 无 marker 模式拒绝并建议 `--y-range`/`--rf-range`。
3. **ROI 连续积分精度**：平坦与斜坡背景（40 灰度/剖面）下 `measure_roi_lane` 面积与解析值一致（梯形误差 < 1%）；与同窗内多带 `area_flank` 之和加阙值以下信号之和一致；warped `area_factor` Jacobian 守恒（`w_ink = ink·af`）；`clipped`/`flat_top` 标记；端点贴到剖面端（`40:inf` 左 flank fallback 标注 `flank_fallback_left` + note）。
4. **离散 `peaks` 自动合并**：窗内含总带；含 `mw_kda: null` 的高 MW 寡聚体（`40:inf` 顶端）；单带 `int` 记录；`entries` 规范 `"1+2+3"`。
5. **诊断 `diff_area`/`diff_pct` 与 15% 警示**：构造「窗内有一个低于 `min_ink` 的弱带」使 `diff_pct > 15` → note 出现漏峰/拖尾；构造窗内带窗口越界使 `diff_pct < -15` → note 出现核对边界/基线；`area_flank == 0` → `diff_pct: null`。
6. **空白道（`mass == 0`）**：`roi` 模式下空带标准道/低浓度道按 ROI 连续积分，不再需要非空单带标准道提供窗口；`mass == 0` 且有带仍拒绝；`peaks` 模式下空带 `mass > 0` 报错指引 `--mode roi`。
7. **`curve` → `quantify` 区间继承与冲突拒绝**：`curve` 带 `region` → `quantify` 自动继承；用户给冲突旗标/`--mode` → 中文 `RuntimeError`；经典 band 曲线 + `--mode peaks` + 区间旗标可用；经典 band 曲线 + `--mode roi` → 允许并警告；`--sample-band` 与三条区间旗标互斥保留。
8. **报告**：`format_quant_report` 输出「区间连续积分 vs 检出峰之和诊断」节并标出低浓度峰丢失/拖尾泄漏（OK vs 状态列）。
9. **`plot-bands` 像素检查**：ROI 模式渲染后采样 `[y0, y1]` 内面板像素出现底纹/填充色、区间外为白/背景；分组叠加 tile 上 ROI 底纹只画一次且成员轨迹可见；`--no-roi` 回退经典视图。
10. **`plot` 端到端**：`plot --dens --curve --quant` 在 ROI 曲线 + ROI 定量下成功（`_standards_members` 处理 `"roi"`、`_selected_bands` 返回 `(lane, "roi")`），`plot-curve` 注释出现 `ROI: …`。
11. **验收场景**：合成 BSA 多寡聚体（单体 + 二聚体 + 三聚体 + 拖尾）浓度系列：低浓度时离散峰模式下部分寡聚体/拖尾落入 `min_ink` 以下导致负残差；连续 ROI 模式下低端负残差显著收窄（偏差随浓度变化消失），而 ROI-vs-peaks 诊断在低浓度道自动 `|diff_pct| ≥ 15%` 标出离散峰低偏/漏峰拖尾。
12. 全量测试套件通过（含可选 `matplotlib` 绘图测试）；不传新区间旗标时既有 `dens.json`/`curve.json`/`quant.json` 字节不变。

---

## 7. 文档与 Skill 同步清单（子任务 `ep-3jv.4`）

- `skills/epcraft-quantify/SKILL.md`：新增"连续 ROI 积分 / 多峰自动合并"小节与命令表列、ROI 模式与 `peaks` 模式的优先顺序、诊断 `Δ% ≥ 15%` 的阅读规则。
- `skills/epcraft-quantify/references/densitometry.md`：区间旗标文法、`y_of_mw` 反演与不外推、`measure_roi_lane` 契约、`dens/curve/quant` 新字段与诊断表。
- `skills/epcraft-quantify/test-prompts.json`：ROI / MW 窗口积分 / 拖尾漏峰触发提示用例。
- `docs/specs/densitometry.md`：追加勘误/扩展指针（指向本规格），说明单一 flank 基线扩展到连续 ROI 区间积分与 `--mode` 的语义。
- `README.md`：命令表新增 `--mw-range` / `--y-range` / `--rf-range` / `--mode` 与三文件说明。

---

## 8. 约束

- 本任务**只**新建 `docs/specs/roi-quantification.md`；不改任何源码、测试、其它文档或 beads 状态。
- 遵守既有规格风格与约定：用户可见文案中文、matplotlib 英文 ASCII；纯函数无 I/O；舍入只发生在返回 dict 的构建处（ruling R2）；单行 `RuntimeError` 用户错误、exit 2；不静默降级、不伪造数字。
