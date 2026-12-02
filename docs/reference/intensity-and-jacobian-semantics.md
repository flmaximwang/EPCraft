# 几何拉直、像素灰度与 Jacobian 定量补偿语义

> **速查结论**：`03 - Transformation`、`04 - Figure`、`05 - Profiles` 以及 `fig.mw.json` 里的 `profile.gray` / `profile.ink` / `band.prominence` **都不对像素灰度乘面积比 $J$**；它们只做**几何重采样（位置变换）+ 保强度双线性插值**。定量所需的面积补偿在 `transform-to-profile` 阶段被预计算为 `profile.area_factor`，并只在实际执行 `epcraft densitometry measure` 时参与二维墨量积分（`fig.dens.json`）。因此，做定量时**不需要额外传入变换文件**，仍然只读 `fig.mw.json` 一个文件。

---

## 1. 为什么不把面积比 $J$ 直接乘进拉直图像素灰度

在做非刚性或梯形/非等距泳道拉直时，输出矩形微元面积 $dA_{\text{目标}} = dx'\,dy'$ 与原胶物理微元面积 $dA_{\text{源}} = \det\!\left(\frac{\partial S}{\partial (x',y')}\right) dx'\,dy'$ 不一定相等（比值即局部面积因子 $J$）。常见直觉是“把拉直后变宽或拉长的像素乘以 $J$ 以维持总墨量”，但在凝胶成像与电泳定量管线中这会导致四个严重问题：

1. **定量重复补偿（$J^2$ 失真）与语义混用**
   - 若图像像素已被乘以 $J$，下游积分就不能再按“真实局部染液强度 × $J$”做面积元替换，否则会变成 $J^2$；而一旦把像素改造成“面密度图”，图像本身的灰阶就不再代表光学透射/染液浓度。
2. **跨目标水平线 `target j` 的灰度台阶与假峰**
   - 在非等距目标行映射中，同一条 `target j` 上方与下方两片往往有明显不同的纵向拉伸比（例如上片压缩 $J = 1.3$、下片拉伸 $J = 0.7$）。
   - 如果直接缩放灰度或 `255 - gray`，整条 `target j`（包括凝胶空白背景）会在分界行上产生一条明显的**明暗阶跃接缝**；相邻斜度不同的泳道之间也会出现拼图块色差。
   - 下游 `marker-band-detect` / `sample-band-detect` 与 `Profiles` 曲线会把这条人造阶跃直接识别成**假条带峰**或干扰局部极小定位。
3. **8-bit 灰阶动态范围饱和截断（clipping）**
   - SDS-PAGE 深染条带接近 `0`（例如 `gray = 15`），若按 $J > 1$ 把墨量进一步压暗会直接截断到 `0`，强带与弱带之间的线性定量关系被破坏；若反向提亮背景则会在 `255` 处过曝截断。
4. **科研出图保真要求（`04 - Figure`）**
   - 实验电泳 Figure 展示的是局部染液强度分布，保持局部灰阶连续对应原胶、仅纠正几何形变而不局部改变对比度/亮度，符合科研图像合规性；同时在定量产物 `fig.dens.json` 中显式标记 `warped: true` 与 Jacobian 补偿说明以保证可追溯性。

---

## 2. 管线各阶段的变换与数值语义总表

| 阶段 / 产物 | 位置坐标（`y_cm`、带宽） | 像素灰度 / 峰高数值 | 面积因子 $J$ 的角色 | 代码真源 |
|---|---|---|---|---|
| `02 - Lanes`（`lanes` + `lane targets`） | 原胶物理坐标系（未拉直） | 原胶裁切图（未重采样） | 尚未计算 | [`src/epcraft/gel/lane_mapping.py`](../../src/epcraft/gel/lane_mapping.py) |
| `03 - Transformation`（`transformed gel`） | **已几何变换**（各片单应 + 边界修正对齐到 `target_y_cm`） | **未乘 $J$**（保强度双线性反采样，alpha 恒为 255） | 不改写像素 | [`src/epcraft/gel/warp.py`](../../src/epcraft/gel/warp.py) (`rectify_plan_rgb`) |
| `04 - Figure`（`gel seg *` + `fig.png`） | **已几何变换**（从 `transformed gel` 按泳道矩形裁切，不二次插值） | **未乘 $J$** | 不改写像素 | [`src/epcraft/figure/figure.py`](../../src/epcraft/figure/figure.py) |
| `05 - Profiles`（剖面线）& `fig.mw.json` | **已几何变换**（沿 `transformed gel` 直列采样，纵轴为目标 `y_cm`） | **`profile.gray` / `ink` / `band.prominence` 均未乘 $J$** | 在每条拉直泳道的 `profile.area_factor` 中**逐行预计算并保存** | [`src/epcraft/gel/profiles.py`](../../src/epcraft/gel/profiles.py) (`analyze`, `transformed_lane_profile`)<br>[`src/epcraft/gel/warp.py`](../../src/epcraft/gel/warp.py) (`plan_area_factors`) |
| `epcraft densitometry measure`（`fig.dens.json`） | 积分窗口 `[y0, y1]` **仍按未乘 $J$ 的平滑 `ink` 走到 `min_ink`**（保证 `min_ink` 的灰度门槛语义不变） | `area_global` / `area_flank` 按 $J$ 积分；`peak_ink_global` / `peak_ink_flank` 取窗口内 `ink × J` 最大值 | **实际生效处**：按行相乘后积分 $\int_{y_0}^{y_1} \text{ink}(y)\,J(y)\,dy$ | [`src/epcraft/densitometry/measure.py`](../../src/epcraft/densitometry/measure.py) (`_measure_lane`) |

---

## 3. 数学口径：二维墨量守恒如何通过 `area_factor` 实现

对于第 $i$ 条泳道（目标固定宽 $W_i = x_{i,1} - x_{i,0}$）、落在第 $k$ 片（目标纵跨度 $\Delta y_k = y_k - y_{k-1}$）内的任意输出像素行 $iy$（行中心 $y_{\text{cm}} = (iy + 0.5)/\text{ppc}_y$，归一化纵坐标 $v \in [0, 1]$）：

1. 反采样映射 $S(u, v) = (x_{\text{src}}, y_{\text{src}})$ 将目标微元 $[0,1]^2$ 映回原胶物理坐标（cm）。
2. 在该输出行包含的所有泳道像素列 `ix in [px0, px1)` 上，计算映射的解析雅可比行列式 $\det\!\left(\frac{\partial S}{\partial (u,v)}\right)$（纯单应退化时为 $\frac{|\det H_k|}{w^3}$，含 Coons 边界修正项时使用对应解析导数矩阵行列式）。
3. 将逐行均值归一化到目标切片面积 $W_i \cdot \Delta y_k$，得到无量纲逐行面积因子：
   $$J_i(y_{\text{cm}}) = \frac{\frac{1}{N_{\text{cols}}}\sum_{ix=\text{px0}}^{\text{px1}-1} \det\!\left(\frac{\partial S}{\partial (u, v)}\right)}{W_i \cdot \Delta y_k}$$
4. 对物理意义而言，目标行上的微元积分满足：
   $$\iint_{\text{源片}} \text{ink}_{\text{源}}\, dA_{\text{源}} \approx \int_{y_0}^{y_1} \underbrace{\overline{\text{ink}}(y)}_{\text{profile.ink}} \cdot \underbrace{J_i(y)}_{\text{area\_factor}} \, dy$$
   因此，`area_global` / `area_flank`（单位：灰度级 × 目标 cm，已等效还原成“标准宽度参考切片下的二维总墨量”）在任意分段弯曲或非等距拉伸下仍保持总墨量守恒（实测合成斜带守恒误差 $< 0.2\%$）。

---

## 4. `fig.mw.json` 自包含交接契约（使用注意）

- **`epcraft-quantify`（`epcraft densitometry ...`）不需要单独传变换参数或 `.vectorcraft`**：
  - 所有定量计算（`measure` / `curve` / `quantify` / `plot*`）都是纯离线流程，只读入 `fig.mw.json` 及其派生 JSON；
  - 只要 `fig.mw.json` 是在当前 `03 - Transformation` 上生成的，`profile.area_factor` 就已经随每条拉直泳道一并封存其中。
- **操作闭环约束**：
  - 在 `02 - Lanes` 上调整分隔线锚点、执行 `snap-anchors` / `add-target` 或拖动 `target` 水平线后，必须按顺序执行 `lanes-to-transform` →（需要的）检带 → `transform-to-profile` 刷新 `fig.mw.json`，后续定量才会拿到匹配新几何的 `profile.y_cm`、`profile.gray` 与 `profile.area_factor`。
  - 未拉直的纯矩形/平底平顶泳道走直采路径，不附带 `area_factor`（相当于 $J \equiv 1$），`fig.dens.json` 中标记 `warped: false`。
- **关键不变量**：
  - `len(profile.area_factor) == len(profile.y_cm)`（若手工改坏长度，`_measure_lane` 会立即报错拒绝）。
  - `epcraft densitometry plot-bands` 绘制的是 `profile.ink`（未乘 $J$，与积分窗行走阈值 `min_ink` 对齐），而定量面积与标准曲线使用已乘 $J$ 的 `area_global` / `area_flank`。
