# `--fit power` 统一 2 参数非线性最小二乘拟合（支持 `0 mg/mL` 空白标准道）

状态：规格已确认（`ep-sy4`） · 范围：`src/epcraft/densitometry`、`tests`、`docs`、`skills/epcraft-quantify` · 编写于 2026-12-03

---

## 1. 背景与目标

此前 `--fit power` 在 $\log_{10}(\text{area})\text{–}\log_{10}(\text{mass})$ 空间做线性 OLS，因此：
- 无法纳入质量为 `0` 的空白标准道（$\log_{10}(0)$ 无定义）；
- 导致空白道与最低正标准道之间的低浓度样品落出标曲范围。

本规格将幂律拟合拆清为两个定位明确的选项，共保留 3 个拟合模型：

- `--fit linear`：线性质量空间 OLS $C = a + b \cdot \text{area}$（支持 `0` 空白标准道）；
- `--fit power`：线性质量空间 2 参数非线性最小二乘（NLS）$C = k \cdot \text{area}^b$（`space: "nls"`，支持 `0` 空白标准道，$r^2$ 与残差散度与 `linear` 同口径）；
- `--fit log-log`：双对数空间 OLS（$\log_{10} C = c + b \log_{10} \text{area}$，`space: "log10"`，等相对误差加权，适合跨 10 倍以上动态范围且关注低浓度相对精度的标曲；要求所有标准点 `mass > 0` 且 `area > 0`，拒绝 `0` 空白道）。

这样 `--fit power` 自身仍是单一模型（不会按是否含 `0` 暗中切换口径），同时保留 `--fit log-log` 以应对大动态范围下无权 NLS 高浓度点压低低浓度点的问题。

---

## 2. 数学模型与拟合算法（`curve.py`）

### 2.1 输入校验与空白点处理
1. 有效标准点 `used`（经复孔合并与 `--drop` 后）至少包含 2 个点；其中 **正质量点（`mass > 0`）至少 2 个且至少有 2 个不同面积**（仅 1 个正点 + 1 个空白点时 $(k, b)$ 不可辨识，必须报错）。
2. 正质量标准点严格要求 `volume > 0`；否则报错 `curve：power 拟合要求正质量标准点面积 > 0（泳道 …）`。
3. 空白标准点（`mass == 0`，来自无检出条带的 `lane=0`）允许参与 `--fit power`：
   - `points[].volume` 仍客观记录实测面积；
   - 拟合与预测时将负噪声面积钳位为 $x_{\text{fit}} = \max(\text{volume}, 0)$，并在 $x_{\text{fit}} = 0$ 处定义 $f(0; k, b) = 0$（对 $b > 0$ 连续过原点）。
   - 空白点的相对残差 `rel_pct` 仍为 `null`（与 `--fit linear` 一致）。

### 2.2 优化目标与求解器（纯 Python 标准库）
- 目标函数（线性质量空间非加权最小二乘）：
  $$S(k, b) = \sum_{i=1}^{n} \bigl(y_i - f(x_i; k, b)\bigr)^2$$
- 内部参数化 $(u, b)$，令 $k = e^u > 0$，保证迭代全程 $k > 0$。
- 初值：对正质量点做 $\log_{10}\text{–}\log_{10}$ OLS 得到 $(k_0, b_0)$；若 $b_0 \le 0$，回退尝试正指数初值并在收敛后做单调性检查。
- 迭代求解：2D Levenberg-Marquardt（闭式 $2\times 2$ 线性求解，无第三方依赖），收敛条件 $\|\delta\|_\infty < 10^{-12}$ 或相对 SSE 改善 $< 10^{-15}$，最多 200 步。
- 单调性守卫：收敛后若 $b \le 0$ 或 $k \le 0$ 或非有限数，抛 `_not_monotonic("power", "指数", b)`。
- 线性空间 $r^2$：
  $$r^2 = 1 - \frac{\text{SS}_{\text{res}}}{\sum_i (y_i - \bar{y})^2}$$

### 2.3 参数协方差与 `fit_params` Schema
在收敛点 $(k, b)$ 处构造物理参数雅可比矩阵 $J \in \mathbb{R}^{n \times 2}$：
$$
J_i = \begin{cases}
\bigl[x_i^b,\; k x_i^b \ln x_i\bigr] & x_i > 0 \\
[0,\; 0] & x_i = 0
\end{cases}
$$

记有效观测点数 $n_{\text{eff}} = \#\{i : x_i > 0\}$（拟合面积为 0 的空白点恒满足 $f(0) \equiv 0$ 且 $J_i = [0, 0]$，不提供残差自由度）：

- 当 $n_{\text{eff}} > 2$ 且 $\det(J^T J) > 0$：
  - $s = \sqrt{\text{SS}_{\text{res}} / (n_{\text{eff}} - 2)}$（`residual_sd`，单位与 `curve["unit"]` 相同）
  - $\Sigma = s^2 (J^T J)^{-1}$：
    - `scale_sd` $= \sqrt{\Sigma_{00}}$
    - `exponent_sd` $= \sqrt{\Sigma_{11}}$
    - `cov_scale_exponent` $= \Sigma_{01}$
- 当 $n_{\text{eff}} \le 2$ 或 $J^T J$ 奇异：上述 4 个统计字段均为 `null`（避免 2 个正标样 + 1 个零面积空白道产生虚假的 `±0`）。
- `fit_params` 字段集合（`space: "nls"`）：
  - `scale`（4 位小数）、`exponent`（4 位小数）、`r2`（4 位小数）、`n`（整数）、`space: "nls"`
  - `scale_sd`、`exponent_sd`、`cov_scale_exponent`、`residual_sd`（6 位有效数字，避免极小/极大尺度下协方差舍入破坏半正定性；不可得时为 `null`）

### 2.4 范围判定
与 `--fit linear` 一致：`range.volume_min` 与 `range.volume_max` 取自全部 `used` 点的 `volume`（包含空白标准道），使 0 与最低正标准道之间的样品自然落入标曲范围，无需 `--accept-extrapolation`。

---

## 3. 定量与误差传播（`quantify.py`）

- `quantify` 仍严格不重拟合，直接使用已存储的 `fit_params`。
- 当 `fit == "power"` 且 `space == "nls"`：
  - 预测值：$\hat{y}(x) = k x^b$（`area < 0` 或 `area == 0 and b < 0` 仍报错）。
  - 梯度：$g(x) = [x^b,\; k x^b \ln x]$（$x = 0$ 时为 $[0, 0]$）。
  - 标曲共享线误差：$\text{line\_sd}(x) = \sqrt{\max\bigl(0,\; g_k^2 \sigma_k^2 + 2 g_k g_b \sigma_{kb} + g_b^2 \sigma_b^2\bigr)}$。
  - 单次预测误差：$\text{pred\_sd}(x) = \sqrt{s^2 + \text{line\_sd}(x)^2}$。
- **旧文件兼容**：若读取到旧版 `curve.json`（`fit == "power"` 且 `space == "log10"`，携带 `sxx` / `mean_x`），`quantify` 继续按原 log10 公式计算误差，不破坏既有文件。

---

## 4. 绘图与文档

- `plot-curve` 已按 `scale * (volume ** exponent) if volume > 0 else 0.0` 绘制幂律曲线，且已支持空白标准点（无残差点、`Standards` 分组显示 `(blank)`），无需改变绘图模型，只需补充空白标准点 + `--fit power` 的验收覆盖。
- 同步更新 `README.md`、`docs/specs/densitometry.md`、`skills/epcraft-quantify/SKILL.md`、`skills/epcraft-quantify/references/densitometry.md` 中关于 `--fit power` 拒绝空白标准道与 `log10` 空间的描述。

---

## 5. 验收标准

1. `--fit power` 带 `0 mg/mL` 空白标准道（正噪声面积与负噪声面积）均可成功拟合，`points` 保留原始面积，空白点 `rel_pct` 为 `null`，`range.volume_min` 包含空白点。
2. 无噪声幂律数据（含或不含空白点）精确还原 $(k, b)$ 且 $r^2 = 1.0$。
3. 含噪声数据时，NLS 得到的 $(k, b)$、$r^2$、$s$、$\sigma_k$、$\sigma_b$、$\sigma_{kb}$ 与独立 Gauss-Newton 参考实现一致。
4. 仅 1 个正标准点 + 1 个空白点时明确报错（不可辨识）；非单调数据时仍报 `标准点不单调`。
5. `quantify` 在 `space == "nls"` 下正确计算 `equiv`、`equiv_sd`、`common_pct`，且 0 与最低正标样之间的样品不再被判 `out_of_range`；同时保留旧 `space == "log10"` `curve.json` 兼容。
6. 全量测试套件通过。
