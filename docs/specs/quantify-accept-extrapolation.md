# 定量显式外推开关（`quantify --accept-extrapolation`）

> 状态：规格已确认，待实现。本文扩展 [光密度定量规格](densitometry.md) 与样品系列定量口径（`ep-srz`）。

---

## 1. 背景与目标

`epcraft dens quantify` 默认遵循严格不外推原则：凡面积落在标曲有效区间 `[range.volume_min, range.volume_max]`（容差 `FUZZ`）之外的条带，均记 `out_of_range: true`、`equiv: null`、`conc: null`，并阻断所属样品系列的合并浓度输出。

在实际实验场景中（例如某样品略低于最低正标样、或略高于最高标样，用户已通过 `fig.curve.png` 虚线延长段确认趋势合理并明确愿意承担外推风险），需要提供一个**显式、可选、默认关闭**的 CLI 开关 `--accept-extrapolation`，允许在用户明确授权时放行外推计算与系列合并，同时在 JSON、终端输出、Markdown 报告与两张定量图上全程保留“该结果包含外推”的可审计标记，避免被误读为标曲范围内测量值。

---

## 2. CLI 与库接口

### 2.1 CLI 参数（`src/epcraft/cli/densitometry.py`）

在 `epcraft densitometry quantify`（别名 `epcraft dens quantify`）新增布尔参数：

- `--accept-extrapolation`（`action="store_true"`, 默认 `False`）
  - 帮助文案：`allow extrapolating sample bands outside the standard curve range (default: refuse)`
  - 透传至 `densitometry.quantify(..., accept_extrapolation=args.accept_extrapolation)`。

### 2.2 库函数签名（`src/epcraft/densitometry/quantify.py`）

```python
def quantify(
    dens,
    curve,
    samples,
    *,
    drop_sample=(),
    sample_band=None,
    load_cv=None,
    accept_extrapolation=False,
    dens_path="",
    curve_path="",
)
```

默认 `accept_extrapolation=False` 时，所有行为与既有实现完全一致。

### 2.3 边界守卫（放行与不放行）

开启 `--accept-extrapolation` 后：
- **两侧均放行**：低于 `volume_min - FUZZ` 与高于 `volume_max + FUZZ` 的条带均允许用存储的 `fit_params` 正向求值（不做单侧限制，不设外推距离硬上限）。
- **硬守卫 1（非正拒绝保留）**：若存储拟合公式算得的当量浓度 `val <= 0.0`（例如线性标曲负截距在极低面积处产生零或负值），**仍然拒绝**——该成员记 `equiv: null`、`equiv_sd: null`、`conc: null`、`conc_sd: null`；若该成员未被 `--drop-sample` 剔除，所属系列仍不给合并浓度，提示拟合值不为正。
- **硬守卫 2（幂律非法面积拒绝保留）**：`--fit power` 下若 `area < 0.0` 或 `(area == 0.0 and exponent < 0.0)`，仍按既有 `_equiv_from_area` 逻辑抛出 `RuntimeError`。

---

## 3. 数学口径与误差传播

1. **禁止重新拟合**：外推成员仍通过 `_equiv_from_area(area, curve, fit_params)` 沿用 `curve.json` 已存储的 `fit_params` 正向求值。
2. **误差传播沿用既有 OLS 预测公式**：
   - `equiv_sd = _prediction_sd(area, equiv, fit, stats)`（线性含 `(x - mx)² / sxx`，幂律含 `(log10(x) - mx)² / sxx`，外推越远杠杆项越大，误差棒自然加宽）；
   - `conc = equiv / ratio`，`conc_sd = equiv_sd / ratio`；
   - `common_pct` 同样通过 `_line_sd` 将外推成员纳入计算。
3. **系列合并一视同仁**：
   - 所有未剔除（`used: true`）且有效（`val > 0`）的外推成员与范围内成员按同一规则参与 `single` / `mean`（逆方差加权平均）/ `ratio`（过原点 WLS 回归及 `n_used >= 3` 自由截距非线性检验）；
   - 被 `--drop-sample` 剔除（`used: false`）的外推成员仍计算其单道 `equiv / equiv_sd / conc / conc_sd`（供绘图与审阅），但不参与系列合并，也不触发该系列的 `est.extrapolated` 标记。

---

## 4. `quant.json` Schema 契约与审计记录

1. **顶层字段**：新增 `"accept_extrapolation": bool`（与 `load_cv_pct` 同级）。
2. **成员字段（`samples[].members[]`）**：
   - `"out_of_range": bool` **始终记录客观事实**（`area < vmin - FUZZ or area > vmax + FUZZ`），开启外推后**不会**改为 `false`；
   - 开启外推且 `val > 0` 时，`equiv`、`equiv_sd`、`conc`、`conc_sd` 填入计算值。
3. **系列汇总字段（`samples[].est`）**：
   - 新增 `"extrapolated": bool`；
   - 当且仅当 `accept_extrapolation=True`、系列成功给出合并结果（`est["conc"] is not None`）且至少有 1 条 `used: true` 成员满足 `out_of_range: true` 时为 `true`，否则为 `false`。
4. **审计警示（`est["notes"]` 与顶层 `quant["notes"]`）**：
   - 当系列存在实际参与合并的外推成员时，同时向 `est["notes"]` 与顶层 `quant["notes"]` 写入明确警示，点名泳道号与方向（低于 / 高于标曲范围 `vmin–vmax`，3 位有效数字），例如：
     - 仅低于：`泳道 12 低于标曲范围（10.2–79.7），结果含外推`
     - 仅高于：`泳道 12 高于标曲范围（10.2–79.7），结果含外推`
     - 两侧均有：分别列出低于与高于的泳道号。

---

## 5. 终端输出与 Markdown 报告

### 5.1 终端输出（`format_quant`）

- **系列汇总行**：当 `est.get("extrapolated")` 为 `True` 时，在汇总文本末尾追加 ` [含外推]`。
- **成员明细行**：
  - 未开启外推（默认）且 `out_of_range: true`：保持原样显示 `超标曲范围`。
  - 开启外推且 `out_of_range: true`：
    - 若 `conc is not None`：照常显示数值与 `± conc_sd`，末尾追加 ` [外推]`（若同时被剔除，则同时带 `[已剔除]`）；
    - 若 `conc is None`（命中非正硬守卫）：显示 `拟合值非正（超标曲范围）`。
- **底部 `[i]` 备注**：自动输出顶层 `notes` 中的外推警示。

### 5.2 Markdown 报告（`format_quant_report`）

- **§1 标准曲线与口径**：增加一行注明外推口径（开启时为 `允许外推（--accept-extrapolation，超范围数值仅供参考）`，关闭时为 `默认拒绝外推`）。
- **§2 样品系列汇总表**：`est.extrapolated == True` 的系列在口径列或浓度旁标出 `（含外推）`。
- **§3 各系列成员明细表状态列**：
  - `not used` → `剔除`
  - `out_of_range and conc is not None` → `外推（超范围）`
  - `out_of_range and conc is None` → `超范围`（开启外推且非正时可为 `超范围/非正`）
  - `conc is None` → `非正`
  - 其余 → `有效`
- **§5 备注**：包含顶层 `notes` 中的外推警示。

---

## 6. 下游绘图（`plot-curve` 与 `plot-quant`）

### 6.1 `plot-curve`（`src/epcraft/plotting/curve.py`）

- 超范围样品点继续以**空心红框**（`OOR_RGB`）绘制在虚线延长线上，图例保持 `extrapolated sample`，不与范围内实心蓝框混同。
- 更新 `_sample_bar`：当超范围样品携带有限正值 `mass_sd`（来自 `quantify --accept-extrapolation`）时，同样为其绘制带端帽的垂直 `±1 SD` 误差棒（中心落在其曲线预测值上，并裁切至主坐标轴内）；旧的无 `mass_sd` 外推点仍不画误差棒。

### 6.2 `plot-quant`（`src/epcraft/plotting/quant.py`）

- 在 `ratio` 与 `replicate` 两种模式下：
  - 被 `--drop-sample` 剔除的成员绘制为同绿色系叉号（`DROP_SAMPLE_RGB`），图例 `dropped sample`；
  - 未剔除且 `out_of_range: true` 且有数值的外推成员绘制为空心红框（`markerfacecolor="white"`, `markeredgecolor=OOR_RGB`, `markeredgewidth=1.8`，标签同色 `OOR_RGB`），图例新增 `extrapolated sample`；
  - 范围内有效成员维持实心蓝框（`SAMPLE_RGB`），图例 `sample`。
- 面板页脚汇总行：当 `est.get("extrapolated")` 为 `True` 时，在最终浓度行末尾追加 ` · extrapolated`。

---

## 7. 文档与 `epcraft-quantify` Skill 约束

更新以下文档：
- `docs/specs/densitometry.md`
- `README.md`
- `skills/epcraft-quantify/SKILL.md`
- `skills/epcraft-quantify/references/densitometry.md`
- `skills/epcraft-quantify/test-prompts.json`

Skill 硬规则明确写明：
1. 默认行为仍是严格拒绝外推；
2. **Agent 不得自行开启 `--accept-extrapolation`**——仅当用户明确要求接受外推时才可附加该参数；
3. 汇报外推结果时必须显式说明哪些泳道超出标曲范围（低于还是高于 `volume_min–volume_max`）及外推风险。

---

## 8. 验收标准

1. **默认行为零回归**：不传 `--accept-extrapolation` 时，超范围成员仍为 `equiv/conc: null`、阻断合并，`accept_extrapolation: false`，`est.extrapolated: false`，既有全部测试通过。
2. **外推核心逻辑**：
   - 低端与高端超范围样品在 `accept_extrapolation=True` 下正确算得 `equiv/equiv_sd/conc/conc_sd`，且 `out_of_range` 保持 `true`；
   - 正确参与 `single` / `mean` / `ratio` 合并，`est.extrapolated == True`，`est.notes` 与顶层 `notes` 包含方向与泳道警示；
   - `--drop-sample` 剔除超范围成员后，`est.extrapolated == False` 且合并只使用剩余有效成员；
   - 线性标曲负截距致 `val <= 0` 仍被非正硬守卫拒绝；幂律负面积仍抛 `RuntimeError`。
3. **CLI 与报告**：`epcraft dens quantify --accept-extrapolation --report` 正确落盘 `quant.json` 与 `.report.md`，终端与报告均显式标注外推状态。
4. **绘图**：
   - `plot-curve` 为带 `equiv_sd` 的外推点画出 `±1 SD` 误差棒且保持空心红框与 `extrapolated sample` 图例；
   - `plot-quant` 在 `ratio` 与 `replicate` 模式下将外推有效点画为空心红框 + `extrapolated sample` 图例，页脚含 `· extrapolated`。
5. **文档与 Skill**：上述 5 处文档同步更新并与实现一致。
