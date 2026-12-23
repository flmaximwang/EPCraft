# 照片标注：配置、文档结构、分析、sync

本文只覆盖**标注**（出图 + `fig.mw.json`）。蛋白质质量定量是姊妹 skill `epcraft-quantify`，它的输入合同就是本文 §7 的 report v2；本文不再包含 densitometry 章节。

权威设计在 `docs/specs/ep-craft-vectorcraft.md`；VectorCraft 文件格式与控制口命令（实测）在 `references/vectorcraft.md`。
本文写的是**现在代码实际怎么做**，历史任务收尾数字已归档至 beads（`ep-50e`）。

## 1. 两个 JSON —— 字段表

`src/epcraft/templates/` 里有整套示例。下面没列的键（`size` / `color` / `gap` / `font` / `align`、`y_px` / `snap` / `y_frac` /
`x_frac` / `marker_lane_x` / `lane_width` / `lane_edge`）**已不再读取**：字号、字体、颜色在 VectorCraft 里改；
泳道几何在 `02 - Lanes` 上拖线改，条带位置在 `03 - Transformation` 上拖线改（§5、§9）。

### markers.json（或 `src/epcraft/data/markers.json` 预设库 + `--preset`）

| 键 | 含义 |
|---|---|
| `labels` | **从上到下**，每项一条标签：字符串，或 `{"text", "rows", "color", "angle"}`。`text` 里必须有分子量数字（`250 kD`、`21/20 kD`），它变成 `03 - Transformation` 上的 `band <MW>` 线名。`rows: 2` = 这条标签盖两条带（两条 band 线、一个标签，见 special-cases §1）。`color` = 这条 marker 标签在 Figure 上的初始颜色（之后归用户）。`angle` = 这条标签的角度（度，逆时针，见 §8；省略用 `--marker-label-angle`） |
| `marker_lane` | 可选：梯子所在泳道（1 起）。追加到 `lanes.json` `marker_lanes` 候选的**末尾** |
| `_preset` / `_source` / `_说明` | 预设库里用来挑预设（`--preset` 的关键词在 `_preset` 里匹配，须恰好命中 1 个）与留出处 |

条带数之和（`rows` 求和）= **MW 槽位数 N**：标签按从上到下的顺序展开成 MW 序列（每条标签占 `max(1, rows)` 个槽，
`250 kD` / `21/20 kD` 这类文字里的分子量数字按序填槽；`rows: 2` 但只写了一个数字时尾部那个槽不出线，记一条提示）。
render 在梯子道的剖面上取显著度**前 N 名**的局部极小（梯子道不看噪声门槛 —— 那里的噪声量的是条带自己，见 §7），
**第 k 条检出带直接拿第 k 个 MW 挂上去，落在检出位置上** —— 检出即标定，没有配对步骤，也不要求条数正好等于 N：
叫出 k 条就放 k 条线，k < N 时只挂前 k 个 MW，并把这条记进置信信息（§7「marker 道」、§10a）。
取出来的 N 名还要过两道置信闸门（断崖、下限，§7）：一条道过了就赢；全不过 → 用断崖比值最好的那条道，
照样出文档和 MW，只把整体标成**低置信**（§10a），消息里列出取出的 y 与没过的那道闸门。

### lanes.json

| 键 | 含义 |
|---|---|
| `labels` | **从左到右**，每条泳道一项：**字符串**，或 `{"text", "angle"}`（名字成为 Figure 上 `label lane n` 的初始文字；`angle` 只改这一条的角度，省略用 `--label-angle`，默认 **90°** 逆时针）。`""` = 空白泳道：不画标签、MW 终端表不列。没列到的泳道（`labels` 比泳道少）也当 `""`。**Marker 泳道默认填 `""`**：梯子道默认不标泳道名，未命名也不会出 `?`、不会触发「还没有名字」的提示；要 `M` 就把那条写成 `"M"`（或 `{"text": "M"}`） |
| `marker_lanes` | **候选梯子泳道**（1 起，按优先顺序，如 `[1, 2, 3]`）。第一次 `transform marker-band-detect`（`03 - Transformation` 上还没有 band 线时）依次试：第一条的剖面过了置信闸门就赢（闸门不过，例如胶边损坏、道里只有纹理，就换下一条）；全不过则取断崖比值最好的那条道，照常出结果、整体标低置信（§10a）。候选串记进 `ep-meta.marker_lanes`；检出过之后的重检只认 `ep-meta.marker_lane`，不再猜道（换道用 `--lane N`）。**标定只用那一条**（不是多管加权） |

## 2. 胶体预设与成品尺寸

`src/epcraft/data/gel_size.json` **必给**、**没有默认**。没有 `--gel-size` 时 `probe` / `render` 一律以
`gel preset required (--gel-size FILE)` 退出。

| 键 | 必给 | 作用 |
|---|---|---|
| `name` | ✓ | 预设名，日志与 `ep-meta` 里都记 |
| `width_cm` | ✓ | **定标**：胶面在每块画板上都是 `width_cm` 宽（pt = cm × 72/2.54），`fig.png` 里横跨 `width_cm/2.54 × dpi` 像素 |
| `height_cm` | ✓ | **定形**：胶面高 = `height_cm − trim_top_cm − trim_bottom_cm`，按 `anchor` 贴探测框。口径 = **孔底到胶下缘**（不含孔间的齿；`mini-gel` = 6.25）。`free_crop` 预设可省 / `null`（取探测框实际高度） |
| `lane_count` | ✓ | **整块胶**的泳道数 = 种子梳子的齿数（裁过的照片用 `--gel-lanes N` 改） |
| `lane_pitch_cm` | ✓ | 孔距**先验**：well_grid 在它 ±20% 里搜间距；render 拿实测孔距与它核对（差 >10% 打 `[!] scale`）。`mini-gel` = **0.52**（2026-10-22 由 0.565 改来，见 special-cases §4） |
| `trim_top_cm` / `trim_bottom_cm` | | 从胶面上/下缘再裁掉的长度，默认 0；命令行 `--trim-top-cm` / `--trim-bottom-cm` 覆盖。别裁到孔（§6） |
| `anchor` | | `bottom`（默认）/ `top` / `center` |
| `_source` / `_说明` | | 这组数的来历 |

**不变式**：加载时校验 `lane_count × lane_pitch_cm ≈ width_cm`（容差 10%），不成立直接报错。
`mini-gel`：15 × 0.52 = 7.8 cm vs 8.6 cm（差 9.3%，在容差内 —— 15 个孔只占约 7.8 cm，两侧各有 0.4–0.6 cm 没有孔）。

**自由尺寸预设（`free_crop: true`）**：不查 10% 不变式；`height_cm` 可省或 `null`（= 由 Crop 框实际高度决定）；
`width_cm` / `lane_pitch_cm` 至少给一个，缺的那个按 `lane_count` 推导（`width/lane_count` 或 `lane_count × pitch`，取 4 位小数）。
内置 `custom`（`src/epcraft/data/gel_size_custom.json`：8.6 cm 宽、自由高、15 道、0.52 cm）。`--gel-size custom` /
`--gel-size mini-gel` 是内置快捷名，解析到 `epcraft.data_dir()` 下的 JSON，等价于写文件路径。

`--gel-cm WxH` 只覆盖**已加载预设**里的宽高，不能单独用（自由预设给了高就回到「按预设高定形」）。

**照片裁过（只含 N 条泳道）→ `--gel-lanes N`**：定标改用 `N × lane_pitch_cm`，梳子也只有 N 齿。
不声明就会拿裁后的画面当整块 8.6 cm 胶，尺寸整体错。

**字号是 pt，与 dpi 无关**：Figure 上的文字按名义字号创建（默认 Arial 8 pt），`--dpi` 只改 `fig.png` 的像素数，
不改物理尺寸。用户在 VectorCraft 里改字号就是改 pt。

## 3. stage 1：胶面（老管线里唯一还在用的一级）

认胶：

- `dark`（默认）：拟合灯箱背景。取样取四边 8%–14% 的**环带**（跳过最外圈相框），两轮最小二乘拟一个平面，
  再判 `像素 < 平面 − max(6, 平面//20)`（`--ink-thr` 改阈值）。中性/银染的胶也成立。
- `chroma`：判 `B−R > 22`。蓝光灯箱下整块屏幕都蓝，所以是备选（`--cue chroma|union`）。
- 掩膜去毛刺，取最大且**不贴画面边**的连通域；裁过的照片找不到时退回「允许贴边取最大块」并打 `[i] 胶面贴着画面边`。
- 倾角 = 左右竖边在中段 20%–80% 行上的最小二乘拟合（`--angle` 强制、`--no-rotate` 不转）。

按预设定形（`gel_area.py`）：

1. 探测框与倾角（`--rect x0,y0,x1,y1` 跳过自动找胶，原图像素）。框上缘 = 第一条覆盖率 ≥90% 的行 = 孔底；
   左/右/下缘按 50% 覆盖率。
2. 定标：`px_per_cm = 探测宽度 / width_cm`（裁过的照片：`/ (N × lane_pitch_cm)`）。
3. 定形：高按预设，贴 `anchor` 那条边。
4. 核对：预设高 vs 探测框推出的高，差 >5% 打 `[!] height`（只警告、不改图）。

产物是一张**胶面图**（PNG，`--dpi`，宽 = `width_cm`），用 magick 旋转、裁切、缩放（`+profile "*"`，不用 `-strip`）。
**旋转后先 `+repage` 再 `-crop`**（2026-10-23 修）：之前没有，IM7 转完留下的虚拟画布偏移让实际裁到的地方比探测框
往右下错了 `((W1−W0)/2, (H1−H0)/2)` 原图 px（1° / 4032×3024 约 1 mm）。修之后转过的照片 render 出来比以前往左上挪这么多，
正好落在框上；之前 render 的文档内嵌图不变，直到用户挪了 Crop 框。
它以内嵌方式进 `fig.vectorcraft`，之后的泳道、条带、剖面全部只读这张图，不再读照片。

**这一级的框可以事后调**：render 把裁切框画在 `Crop` 画板的照片预览上（§4）。用户挪 / 转 / 按 Shift 等比缩放这个框，
sync 就从 `ep-meta.photo` 的**原图**按新框重裁胶面图、原地换像素（§9a）；`02 - Lanes` 的线按胶面 cm 不动。
框的宽定标（px/cm），高按预设比例（`width_cm : height_cm − trims`），不读画出来的高。亮度/对比度、透视矫正仍不管。

**自由尺寸预设（`free_crop`，如 `custom`）**：宽、高可以**分别拖**（任意长宽比，不必按 Shift）。`crop detect` 按框的
实际宽高定形；`crop-to-lanes` 按框推算 `height_cm = width_cm × 框高宽比` 并重裁胶面图、同步改写 `ep-meta.gel.height_cm`，
二次运行 0 改动；`export/import --canvas crop` 也接受任意比例。`sync` 仍以文档里已有胶面图的像素尺寸为准。

## 4. 文档结构（`fig.vectorcraft`）

单位 pt，原点左上、y 向下；1 cm = 72/2.54 pt。五块画板（按 `layout.BOARDS` 顺序，前四块自上而下排在左侧 `x = 0`、`BOARD_GAP = 36 pt`，`Profiles` 排在右侧 `x = max(左侧画板宽) + 36 pt, y = 0`）：

| 画板 | 内容 | 导出 |
|---|---|---|
| `Crop` | 原照片预览 + 裁切框 | `--canvas crop` |
| `Lanes` | 整块胶面、所有泳道分隔折线、`trimmed`、`tag n` / `edge n.*` | `--canvas lanes` |
| `Transformation` | 分段 3×3 单应拉直后的 `"transformed gel"`、`t-tag n`、`marker bands`、`sample bands` | `--canvas transform` |
| `Figure` | 从 `"transformed gel"` 简单矩形剪切出的 `gel seg k` + 泳道名 + marker 标签，页边距按页面规则 | → `fig.png`（`--canvas figure`） |
| `Profiles` | 每道一条 `ink` 曲线（在拉直胶上采样，带逐行 Jacobian 补偿） | `--canvas profile` |

Crop 的比例：pt / 原图像素 `s = width_cm·PT / 框宽px`，所以框画出来正好和 `Lanes` 上的胶面一样宽；画板 = 预览图外扩 0.3 cm。
非打印图层也会被 `document.export` 画出来，所以 `Figure` 画板上只放可打印的东西。

### 图层与对象名（名字 / 图层就是文档与分析之间的绑定）

| 图层 | 画板 | 锁 / 打印 | 对象 | 用户可改 |
|---|---|---|---|---|
| `gel` | `Lanes` / `Figure` | 锁定、打印 | `Lanes`：一张图 `gel`；`Figure`：每个保留段一个简单矩形剪切组 `gel seg k`（裁自 `transformed gel`） | 否 |
| `transformed` | `Transformation` | 锁定、打印 | 一张完整拉直后的图 `transformed gel`（保留顶孔 `[0, Y_top]`，无白角/锯齿） | 否 |
| `analysis` | `Lanes` / `Transformation` | 锁定、不打印 | `Lanes`：`tag n`（灰）+ `edge n.k`（浅蓝锚点参考线，每道每个锚点一条）；`Transformation`：`t-tag n`（灰） | 否（每次重建） |
| `sample bands` | `Transformation` | 不锁、不打印 | 样品带的短刻度 `peak n.k`（绿，k = 道内自上而下的序号）；中点落在哪道就是哪道 | **拖、加、删**（= 该道的 override） |
| `lanes` | `Lanes` | 不锁、不打印 | 开放折线 `lane`（青，**无 `live`**）；是**分隔线**：相邻泳道共用一条，n 道 = n+1 条，任意锚点数（两点 = 直边，三点以上 = 曲边） | **拖、加锚点、加、删** |
| `lane targets` | `Lanes` | 不锁、不打印 | 横跨胶面全宽的水平参考线 `target j`（j = 1…K，起点 `(gx, gy)`，`y = gy + s·y_j`）——它们就是拉直的目标行，只在 `02 - Lanes` | **拖**（改目标高度）；`add-target` 加行 |
| `lane target labels` | `Lanes` | 不锁、不打印 | 每行一个序号标签 `label j`（guide），跟着 `target j` 的 y | 位置归 `label-targets` |
| `trimmed` | `Lanes` | 不锁、不打印 | trim 标记：胶顶上方横跨泳道的灰色短线 `trim`，中点落在哪道就拿掉哪道 | **画、删** |
| `marker bands` | `Transformation` | 不锁、不打印 | 横线 `band <MW>`（品红），伸出 marker 泳道 0.15 cm | **拖、删、改名** |
| `labels` | `Figure` | 不锁、打印 | `label lane n`、`label band <MW>`（并带：`label band 21/20`）、用户自加的任意文字 | **文字与样式**；位置归 agent |
| `profiles` | `Profiles` | 锁定、打印 | 曲线、坐标、刻度、泳道说明 | 否（每次重建） |
| `photo` | `Crop` | 锁定、不打印 | 一张图 `photo`：内嵌 JPEG 预览（长边 ≤ 2000 px，`xf = [s·k,0,0,s·k,X,Y]`，k = 原图px / 预览px） | 否 |
| `crop` | `Crop` | 不锁、不打印 | 矩形 `crop`（4 锚点闭合路径，`live.shape:"rectangle"`），绿 `(0, 0.75, 0.25)`、0.75 pt、无填充；锚点顺序 = 胶面的 TL TR BR BL | **挪、转、按 Shift 缩放** |
| `ep-meta` | 画板外 | 隐藏、锁定、不打印 | 一个文字对象 `ep-meta`：运行元数据 JSON（含 `transform` 块记录 `ref_span_cm` / `lane_widths_cm` / `out_size_cm` / `warped_lanes` / `blob_key`；新模式还有 `lane_mapping` 记录 `mode` / `anchor_count` / `target_y_cm`） | 否 |

线宽 0.5 pt。`ep-meta` 里存：skill 版本、照片路径、胶体预设、marker 预设、dpi、Profiles 版式、render 时的泳道名、
marker 标签表、**上一次的泳道中心**（给标签匹配用）、上一次的 band 线（给 sync 的改动摘要用）、种子信息、
`marker_confidence`（自动检出 marker 的置信信息，完整字段见 §10a）、"marker_lane"（最近一次被判定为 marker 的那条泳道号，`band` 线一条不剩时 sync 靠它来回读 `marker_lane`）、
`label_angle`（新建标签的默认角：`{"lane", "marker"}`，缺省分别是 **90°** 与 **0°**）、`lane_angles`（每条泳道的标签角度，按泳道顺序；`null`/缺席 = 跟全局 `label_angle.lane`）。
两道口径：**显式 0 是合法角度**，读到 `label_angle.lane = 0` 或 `lane_angles[i] = 0` 就是水平，不许当「没设」回落到 90；`label_angle` 与 `lane_angles` 里的键只在**真的偏离默认**时写（全道都跟默认 90° 时不写 `lane_angles`），旧文档 sync 后逐字节不变。还有 `crop`（Crop 画板对应的裁切）：

```json
"crop": {"photo_size": [4032, 3024],                 // 自动定向后的原图像素
         "photo_sha1": "3f2a…",                       // 照片文件 sha1 的前 12 位十六进制
         "frame_px": [[x,y],[x,y],[x,y],[x,y]],       // TL TR BR BL，原图像素（自动定向后）
         "stage1": {"cue": "dark", "rect": null, "angle": null, "no_rotate": false,
                    "longest": 700, "ink_thr": null, "gel_lanes": null,
                    "trim_top_cm": 0.0, "trim_bottom_cm": 0.0}}  // render 时的参数，只作记录
```

不放进自定义 JSON 键（存盘就丢）也不放 `file.info`（会写进导出的 PNG），见 vectorcraft.md §4。

### 所有权（sync 的硬规则）

| 对象 | agent 写 | agent 从不改 |
|---|---|---|
| `label lane n` | 按**墨迹框**落位：框的底边离胶顶 4 pt、框的中线对准泳道中心（默认角度 90° 时字就竖在泳道上方，框宽 = 大写字高）；新样品泳道新建（文字 `?`，角度取 `lane_angles`/`label_angle`）；**未命名的 marker 道不建**（`lane_names[ml-1]` 是 `null`/`""` 且没有现成标签对象时，Figure 上没有 `label lane <ml>`，连 `?` 都不出）；泳道没了就删；泳道增删时按**从左往右的序号**搬名字（第 i 格 ↔ 第 i 格，不看位置） | 文字、字体、字号、颜色、对齐、**角度**（sync 读到什么就用什么，从不改写） |
| `label band <MW>` | 框的竖直中心对准它的 band 线（挤的时候上下让开），内侧竖边离胶 4 pt；band 线删了就删 | 文字、字体、字号、颜色、**角度** |
| `labels` 里其它名字的文字 | — | 一切 |
| `gel seg k`、Figure / Profiles 画板大小 | 一切（由泳道线 + 保留泳道算） | — |
| `analysis`、`profiles` 层 | 一切 | — |
| `02 - Lanes` 的线 | 只改颜色：`trimmed` 里的变灰、`lanes` 里的变青 | 位置、名字、条数 |
| `crop` 框 | 旧文档补画板时新建 | 位置、角度、大小（归用户） |
| `photo` 预览、`gel` 图的像素 | 框变了就重裁、原地换像素（`xf`、`id` 不变） | — |
| `ep-meta` | 每次改写 | — |

推论：用户拖了标签的位置，下一次 sync 会拉回锚点；**删掉** `label lane n` 对象，下一次 sync 会用旧名字重建它 ——
要让某道不显示名字，把它的文字清空，别删对象。

## 5. `02 - Lanes` 的读法与校验

`sync` 读活文档（`document.json`，不需要先存盘），按**图层**绑定，不靠对象名（用户新画的线没名字也算）：

- `lanes` 层的折线按**首锚点的 x** 排序，**相邻两条之间就是一条泳道**（相邻泳道共用中间那条线），从左到右编号 1…n；
  要劈开一条泳道就在中间加一条线，要合并两条就删掉中间那条。分隔线是**纯锚点折线**：两点就是直边，
  用钢笔 / 加锚点工具往线上加点就折弯，锚点的 y 必须自上而下严格递增。一条泳道的**每个锚点都有一条
  参考线**：两侧锚点数相同时逐对连接（`analysis` 层的 `edge n.k` 把它们连起来给你看；2 个锚点就是首 /
  末锚点那一对，即旧的 `edge n.1` / `edge n.2`），锚点数不同时按归一化纵向站位并集补点，任何锚点都不
  落单。所以上下边可以斜、两侧锚点数也可以不一样；两条分隔线之间的区域就是这条泳道，剖面每行按那一
  行的 L(y)..R(y) 积分。
  两条分隔线在胶面内相交 → 报错点名是哪一对，什么都不改。
- `lane targets` 层的 `target j` 是**目标行**（`02 - Lanes` 上的全宽水平线，j = 1…K），`lane target labels` 层的 `label j` 是它的序号标签。`lanes label-targets` 把拖斜 / 偏置的目标线规整回胶面全宽并同步标签（不碰分隔线、不碰 `03 - Transformation`）；`lanes snap-anchors --targets 2,4` 只把指定编号的源锚点沿现有折线吸到对应目标行，其它锚点一个不动；`lanes add-target --y Y[,Y2…]`（省略 `--y` 时读用户新画的水平线）只在中间插入新目标行，同样不动既有源锚点。三者的目标高度也可以直接由 `--target-heights-cm Y1,…,YK` 一次给全。
- `trimmed` 层里每条线的中点 x 落在哪条泳道里，那条泳道就不进 Figure；同一道放几条都算一次。删掉标记 = 恢复。
- `marker bands` 层的横线名字必须是 `band <MW>`（数字可带小数）。
- marker 泳道 = **[L, R] 包含全部 band 线中点**的那一条（不存序号，增删泳道后照样找得到）。
- 线不必横平竖直：折线的**每一个锚点都保留**，不再压成两点。旧文档如果还留着 `window` 层（两条橙色横线），
  第一次 sync / 导入 Lanes JSON 会删掉那两条线、把图层改名 `window（旧，已废弃）` 并隐藏；不要再往它上面画东西。
- 位置换算靠 `02 - Lanes` 那张 `gel` 图的 `xf`；它被非等比缩放过 / 找不到 → 只能重新 render（`gel` 层本来是锁的）。

读不通时**什么都不改**，一次列出全部要改的地方（`Workbench 有 N 处要改（什么都没动）`）：

| 报错（大意） | 意思 / 怎么改 |
|---|---|
| `lanes` 图层里只有 0 / 1 条竖线 | 至少两条才夹得出一条泳道 |
| `lanes` 图层里有横线 —— 泳道分隔线应是竖线 | 横线画错层了 |
| `trimmed` 图层里有竖线 | 按旧习惯把泳道线挪进了 `trimmed`；挪回 `lanes`，改在 `trimmed` 里画一条短横线落在那条泳道里 |
| `trimmed` 图层里的线中点不在任何泳道里 | trim 标记落在最外两条分隔线之外（或正好压在分隔线上）；拖进要拿掉的那条泳道 |
| 泳道 i 的胶顶 / 胶底边几乎重合 | 两条分隔线在那一端几乎并到一起（夹成零宽）；拉开那一端 |
| 泳道 i 的两条边线在胶面内相交 / 第 i 与第 j 条分隔线在胶面内相交 | 两条分隔线交叉了（泳道交错）；拖直或删掉多出来的那条 |
| 泳道 i 与泳道 j 的胶顶 / 胶底边界不连续 | 相邻两道共用的那条线在某一端被拖开了；让两道的端点对齐 |
| 泳道 i 的两条边线几乎重合 / 整个在胶面外 | 两条分隔线叠在一起（多复制了一条）；删掉多的那条 |
| 一条线名叫 'xxx' —— 改名为「band <分子量>」 | band 线名不是 `band 35` 这种格式（含复制出来的无名线） |
| marker bands 图层里有竖线 | 竖线画错层 |
| 条带线的中点不在任何泳道里 | band 线被拖到了最外两条分隔线之外 |
| marker 条带线横跨了泳道 … | band 线分散在几条泳道里，应全在一条里 |
| marker 条带线只剩 k 条（k = 0/1/2） | **不报错**：照常 sync，标定点如实记 0 条=空、1 条=单点、2 条=两点。0 / 1 条时样品 MW 一律估计不出（`mw_kda: null`，注「标定点不足 2 条…样品分子量无法估计」）；2 条时照常在这两点之间插值。文档 / Figure / band 表照出（低置信标记保持原样，sync 不新增也不清除，§10a）。若要补，把漏掉的 `band <MW>` 线画回去（命名带分子量） |
| band A 在 band B 下面，但分子量不更小 | 名字或位置弄反了（MW 必须随 y 向下单调减小） |
| 所有泳道都在 trimmed 里 | Figure 至少要留一条 |

只提示、不报错：图层里有非直线对象（忽略）；`ep-meta` 缺失或不是 JSON（标签匹配退回按顺序）。

**Crop 画板**（`crop.read_frame`）的报错并进同一张单子（表头不变，条目以 `Crop：` 开头），同样什么都不改。
框的四角取路径锚点，经 `photo` 图的 `xf` 换回预览像素，再按 `photo_size` 换回原图像素：

| 报错（大意） | 意思 / 怎么改 |
|---|---|
| `crop` 图层应当恰好一个 4 角闭合形状（找到 N 个） | 删掉多的 / 撤销删除 |
| 框不是矩形（某角偏 >0.5°，或对边差 >0.5%） | 撤销变形；只能挪、转、缩放 |
| 框的长宽比 `h/w` 与预设差 >1%（`… vs …`） | 按住 Shift 等比缩放（`free_crop` 预设没有这条） |
| `photo` 图不见了，或被非等比缩放 | 只能重新 render |

框有一部分出了照片**不算错**：`crop_face` 和 render 一样夹到画布里，打同样的 `[!] clipped` 警告
（所以 render 时探测框本来就贴边的文档，sync 照样是 0 个改动）。

## 6. 泳道种子：按加样孔定相的等距梳子（`well_grid.py`，V8）

为什么不用条带/墨量猜泳道：样品道常常是空的或极淡（DGC 照片上样品带只深 3–4 灰度级，梯子约 24），
老 stage 2 的列墨量拟合没东西可锁，在 IMG_1496 上整体偏了一道（梯子落进泳道 2）。加样孔则**每道都有**、不管上没上样。

- 胶面最上面 **0.12 cm** 一条里，每列的「深度」= 顶条中位灰度 − 该列最暗值（孔底是一道细的深色 U）。
- 梳子 `centre_k = c0 + k·pitch`（k = 0…lane_count−1），间距在预设 **±20%** 内以 0.002 cm 步长穷举、相位以 1 px 步长穷举。
  打分 = 各孔窗口（宽 **0.75·pitch**）内平均深度 − 窗口外平均深度（窗外含两侧没有孔的边距，所以整排错一道会被罚）。
- 种子泳道宽 = **0.7·pitch**（用户在 IMG_1499 上手放的宽/距 = 0.71）。
- 最优分（孔深）< **20 灰度级** = 看不见孔 → 退回「预设间距、整排居中」的等距梳子，日志写 `看不清孔，预设间距居中`。
- 实测（5 张 DGC 照片 IMG_1496–1500）：间距 0.510–0.522 cm，孔深 41–87 灰度级（无孔处 0.9–9.9）；
  与用户在 IMG_1499 上手放的 15 道相比，中心平均差 **0.015 cm**、最大 **0.042 cm**（手放本身抖 ±0.03 cm）。
- render 打印 `[i] 泳道种子：按加样孔定相，15 道，孔距 0.516 cm，首道中心 … cm（孔深 … 灰度级）`，并拿孔距与预设核对。

**marker 线**：在 marker 泳道的剖面上取**显著度前 N 名**的局部极小（N = 标签展开后的 MW 槽位数，spec ep-9ji），
它们的 y 就是 `band <MW>` 线，**第 k 条带按序拿第 k 个 MW** —— 检出即标定，不配对数。老 stage 3 的行在 5 张照片上一律偏下 0.13–0.5 mm，已不用。
**不用噪声门槛**：梯子道的噪声量的是条带自己（IMG_1586 第 3 道 σ = 17.2、门槛 4σ = 68.9，11 条带只过 1 条；
其余道 σ = 0.4–2.2），而按显著度排的前 N 名在这张胶上恰好就是 11 条带（第 11 名 7.4，第 12 名 1.01，断崖 7.3×）。
取到的 N 名要过两道**置信**闸门（§7）：第 N 名 ≥ 2 × 第 N+1 名、第 N 名 ≥ 1.5 灰度级。过闸门的第一条候选道赢；
全不过 → 取断崖比值最好的那条、整体标低置信（§10a），消息例如 `marker 泳道 1 未过标准：第 11 名显著度 0.26 < 下限 1.50 灰度级`，
并列出取出的 y。叫出的条数少于 N 也只是低置信，不是错误（`picked < need`）。
`probe --markers ...` 会把每条候选道的前 N 名与闸门打出来，低置信时想知道为什么可以跑它。

**默认积分窗**：top = **0.15 cm**（让开孔底 U 形，否则每条剖面开头一根大尖峰），bottom = 胶面高 × **0.97**（让开胶底渐变）。

## 7. 剖面、条带、标定（`profiles.py`；render 与 sync 同一份代码）

1. **剖面**：积分窗内每一像素行，取 x ∈ [L, R] 的平均灰度（像素中心落在区间里的列）→ `gray`。
   基线 = 半窗 **0.30 cm** 的滑动均值（top-hat），`ink = baseline − gray`（越暗越大）。参数一律用 cm，与分辨率无关。
2. **叫带**：在**轻平滑（半窗 0.03 cm）后的原始灰度**上找局部变暗。
   - **局部显著度** = 比两侧 **0.15 cm** 内各自最浅点中**较深**的那个还深多少。
   - 门槛 = **4 × 该道背景噪声**；噪声 = 平滑 ink 的 MAD × 1.4826，**迭代剔除**偏离中位数 3σ 的行（条带本身和它两旁的负瓣）最多 5 轮，下限 0.15 灰度级。
   - **没有绝对墨量下限**（老 `min_loose_ink=6` 会把只深 3–4 级的淡道整条丢掉）。
   - 两峰最小间隔 0.05 cm（并带 21/20 kD 约隔 0.12 cm）；剖面两端各留一段不取峰（基线在端点被截断）：默认**顶 0.15 cm、底 0.05 cm**（`PEAK_TOP_MARGIN_CM` / `PEAK_BOTTOM_MARGIN_CM`）。两个检带命令与 `pipeline` 用 `--top-margin CM` / `--bottom-margin CM` 改（有限且 ≥ 0；`0` = 一路搜到边，但两端各至少留 1 px）；像素换算后若两端禁区吃光整条剖面，返回空峰列而不报错。底边距从旧的 0.30 cm 收紧到 0.05 cm，就是为贴底的 10 kD 等低分子量带。
   - 每条带报 `y_cm`、`prominence`、`snr`、`width_cm`（半高宽）、`strongest`（该道显著度最大的那条）。
   - **以上是样品道**。marker 道不走这个门槛，见下面的「marker 道」一条。
   - 为什么不在 `ink` 上叫：滑动均值基线在浓带处下陷，浓带两旁成负瓣、两条浓带之间的平背景反成「鼓包」（合成 4 带梯子在 ink 上叫出 7 条，在原始灰度上正好 4 条）；
     浓带旁的淡带在 ink 上甚至是负的。闭运算基线试过也否了（平坦道上叫出假带）。
   - 为什么噪声要迭代剔除：相邻行差分法几乎处处掉到下限，把 1–2 级的纹理全当带；一次性 MAD 在密梯子上被条带撑大，11 条只叫出 8 条。
   - 实测：IMG_1496 梯子 11/11，淡样品带（泳道 5/6/13/14，SNR 5–11）叫得出，空道基本叫不出东西。
   - **marker 道（`profiles.pick_marker`，spec ep-9ji）**：带数由标签给（N = 标签展开后的 MW 槽位数），取显著度**前 N 名**，
     不用噪声门槛 —— 梯子道上噪声量的是条带本身（IMG_1586 第 3 道 σ 17.2、其余道 0.4–2.2；按 4σ 只会叫出 1 条，
     2σ 叫出 8 条、1σ 10 条，20 kD 显著度只有 7.4 永远过不了）。两条**置信**闸门代替它：第 N 名 ≥ **2 ×** 第 N+1 名
     （真梯子：IMG_1586 修好裁切框后 2.7×、旧裁剪 7.3×、合成 IMG_1496 3.8×；非梯子道 ≤ 1.7×）、
     第 N 名 ≥ **1.5 灰度级**（空道 0.14–0.54）。
     闸门只决定**置信度**：过了就用这条道；全不过就用断崖比值最好的那条道，照样出线、出 MW，并把整体标成
     **低置信**（`marker_confidence.ok = false`，`fig.mw.json` 的 `calibration.low_confidence: true`，§10a）。
     检出的第 k 条带（按 y 升序）按序拿第 k 个 MW，**落线即完成**；k < N 时只挂前 k 个（`picked < need`，照样低置信）。
3. **标定（只有一种做法：两点间插值）**：`band <MW>` 线的 y ↔ MW。相邻两条 marker 带夹住的区间内，按 `log10(MW)`
   在**这两点之间**线性插值 —— marker 点上的值严格等于标签值，两点之间按这条胶自己的局部斜率走。**禁止全局拟合**：
   `log10(MW) = a + b·y` 最小二乘在 Tris-Tricine 胶上不成立（残差是系统的：250 kD 被压低约四成、10 kD 抬高约三成，
   R² 只有 0.95），而且这条直线在标记点之间也不经过真实值。标定里不存拟合系数、也不报 R²。
   **标定点少于 2 条也照样出报告**：0 条 → `calibration.points: []`；1 条 → 单点写进 `points`，但**不拿它做任何估计**
   （哪怕某条样品带恰好落在这一点的 y 上也不给 MW —— 一个点定不出斜率）。0 / 1 条时样品带 `mw_kda` 一律 `null`，
   报告 `notes` 写「标定点不足 2 条（k 条 band 线）：样品分子量无法估计」；文档里的低置信标记照旧（sync 不因此新加、
   也不会清掉，§10a）。2 条 → 正常按这两点之间插值（两点之外仍不外推，同下）。
4. **MW**：样品道每条叫出的带按标定换算；超出 marker 范围的记 `mw_kda: null` + `extrapolated: true`（终端表里写「超出 marker 范围」，不给外推数字）；标定点不足 2 条时同样 `mw_kda: null`，终端表里也不给数字，原因看报告注「标定点不足 2 条…」。
5. **marker 道（sync 不叫峰，spec ep-9ji D4）**：文档里 marker 道的带 = `band <MW>` 线本身，剖面只用来
   **吸附** —— 线 ±**0.06 cm** 内有局部极小就吸过去补 `prominence` / `width_cm`，`y_cm` = 极小位置、
   `line_y_cm` = 线、`snapped: true`；吸不上（线在平地上、或两条线抢同一个极小）→ 按线的位置量、`snapped: false`、
   报告 `notes` 里写一句。**线不动**：标定用线的 y，sync 不会为了吸附去挪线。每条带的 lane 上有
   `band_source: "lines"`（样品道是 `"called"`）。marker 道的 `noise` 照旧算、照旧写，但不参与任何判定。
   `snap_lines` 只量测，不参与**置信**判断 —— 低置信标记来自 render 时的自动检出（`ep-meta.marker_confidence`），
   拖线不算「认证」：线是用户（或 render）放的，剖面吸附不产生也不消除低置信标记。

终端表：标定一行；每条**有名字、不是 marker、没被 trim** 的泳道一行，`[主]` = 显著度最大的带。
「浓」= 局部显著度（灰度级），不是积分量；预染 marker 的表观分子量与样品有系统偏差，汇报时别说成真实分子量。

### `fig.mw.json` v2

```json
{"version": 2,
 "units": {"x": "cm from gel-face left", "y": "cm from gel-face top",
           "gray": "0-255 (lower = darker)", "ink": "baseline - gray (higher = more stain)"},
 "gel": {"width_cm": 8.6, "height_cm": 6.25, "px_per_cm": 118.11},
 "window": {"top_cm": 0.15, "bottom_cm": 6.06},
 "calibration": {"method": "interp", "marker_lane": 1, "points": [[0.42, 250], ...]},
 "params": {"base_half_cm": 0.3, "smooth_cm": 0.03, "min_sep_cm": 0.05, "k_noise": 4.0, "snap_cm": 0.06},
 "lanes": [{"lane": 1, "label": "M", "marker": true, "trimmed": false, "band_source": "lines",
            "left_cm": 0.31, "right_cm": 0.67, "noise": 0.8,
            "profile": {"y_cm": [...], "gray": [...], "baseline": [...], "ink": [...]},
            "bands": [{"y_cm": 2.1, "prominence": 4.1, "width_cm": 0.06, "mw_kda": 250.0,
                       "extrapolated": false, "line_y_cm": 2.11, "snapped": true, "strongest": true}]},
           {"lane": 2, "label": "S1", "marker": false, "band_source": "called", ...,
            "bands": [{"y_cm": 2.4, "prominence": 4.1, "snr": 5.2, "width_cm": 0.06,
                       "mw_kda": 23.5, "extrapolated": false, "strongest": true}]}],
 "notes": ["泳道 16 还没有名字"]}
```

- 坐标一律是胶面 cm（原点 = 胶面左上角），**没有照片像素**。剖面每个胶面图像素行一个样本（300 dpi 下 15 道约 300 KB）。
- `label` = 文档里当前的标签文字（sync 后就是用户改过的名字）；`null` = 还没名字（`?`）；`""` = 空白道。
- trimmed 泳道照样有剖面和条带（`"trimmed": true`）。

## 8. Figure 与 Profiles 版式（`figure.py`）

**Figure**：

- **保留段**：没 trim 的泳道里，连续的成一段，泳道外的胶（第 1 道左边、第 n 道右边，以及任何一道自己的边界之外）**被丢弃**。
  相邻且都保留的两段**对接**（无白缝、无拼缝线）；被 trim 的泳道隔开的段边界仍留 `SPLICE_GAP_CM = 0.15 cm` 的白缝
  （拼缝披露；没有额外的线），拼缝规则本身不变。输出宽度 = 各保留段宽度之和 + （段数 − 1）× 0.15 cm。
- **全部泳道统一从 `03 - Transformation` 剪切**：`lanes-to-transform` 先按分隔线锚点并集把每条泳道切成多个小四边形，
  每格做精确 3×3 透视单应变换（`Y_top = median(S_k[0].y)`、`Y_bot = median(S_k[-1].y)`，顶孔 `[0, Y_top]` 补一块顶盖四边形保留不裁剪，
  底部不外推、整张拉直图完全不透明）合成一张矩形 `"transformed gel"`；`04 - Figure` 的每个 `gel seg k` 都只是对 `"transformed gel"` 做简单矩形 `clip` 剪切，边界平齐、条带扶正、没有底边锯齿。详见 spec `five-canvas-quad-rectification.md`。
  不拉伸、不上下位移、不调色（重采样只做几何，不做灰度变换）。
- **泳道名**：`label lane n` 用**原泳道号**（留下的第 8 道还是 `label lane 8`），Arial 8 pt；
  **按墨迹框摆**：框的底边在胶顶上方 4 pt、框的中线对准泳道中心。默认角度 90°：框宽 = 大写字高，
  字从胶顶上方 4 pt 起往上竖排；显式 0° 时就是「水平居中、基线离胶顶 4 pt」（与旧版一致）。
- **marker 标签**：Arial 8 pt；**按墨迹框摆**：框的竖直中心对准 band 线，框的内侧竖边离胶边 4 pt（marker 泳道中心在
  Figure 胶面左半 → 标签在胶左侧、右对齐，否则在右侧、左对齐）。角度 0° 时与旧版逐点一致。
  挨得近的（250/150/100、40/35）用一维最小位移排字**上下让开、保持顺序**，不叠字（让开量按框高算，竖排时框高 = 字长）。
  marker 泳道被 trim 时不画 marker 标签（只标定）。
- **角度**：度，逆时针；90 = 从下往上读，−90 = 从上往下读（与 matplotlib 的 `rotation` 同向）。泳道名默认 **90°**，
  marker 标签默认 **0°**；显式写 0 就是水平，不会被当成「没设」。角度写在点文字的
  `xf` 矩阵里（绕锚点转，见 vectorcraft.md §1），框用同一个矩阵算，所以任意角度都能正确落位、量页边。
- **页面规则**：每边留白 = `max(0.43 cm, 文字框越界 + 0.17 cm)`，按**当前**标签的文字、字号与角度量
  （名字改长或转成竖排，页就跟着变宽/变高）。

**Profiles**（`canvas crop-to-lanes` / `lanes lane-position` 记下的 `--profiles stack|strips`，默认 `stack`；版式记在 `ep-meta`，后续阶段沿用）：

- `stack`：每道一行横向曲线，横轴 = 积分窗内的 y，上方标 MW 刻度；每行右侧注满幅灰度级。
- `strips`：每道一条竖向曲线，纵轴与胶同比例（1 cm = 1 cm），按泳道顺序并排，左边一列 MW 刻度。
- 曲线画 `ink`；满幅 = max(曲线最高点, 本胶最强样品道的 1/4, 10 × 该道噪声)（空道不会被放大成像有带）；marker 道按自己的最高点画。
- 曲边 / 斜边泳道的曲线：每一行按该行的 L(y)..R(y) 取平均灰，并乘上该行的 Jacobian 面积因子
  `area_factor`（`A_src / (W_out · dy)`），`fig.mw.json` 的该道多带 `warped: true` 与 `left_points` / `right_points`，
  `notes` 里多一句「泳道 n 经过 2D 非刚性拉直重采样，峰面积已按逐行 Jacobian 面积因子补偿」。为什么拉直图不预乘 J、而把 `area_factor` 留到定量阶段，见 [`docs/reference/intensity-and-jacobian-semantics.md`](../../../docs/reference/intensity-and-jacobian-semantics.md)。
  叫出的带有标记，marker 道带标定点。

## 9. 阶段命令（原来的一次性 sync）

一次性的 `sync` 已经拆成按画板分工的阶段命令：每个阶段只动自己那几层，所以「用户改到哪就重跑哪」是安全的。恢复用 `pipeline --entry=<stage>`，单跑一个阶段用同名的 `epcraft canvas` / `epcraft crop` / `epcraft lanes` / `epcraft transform` 命令：

```bash
epcraft pipeline fig.vectorcraft --entry=crop-to-lanes        # Crop 框挪过：重裁胶面、重种子 02 - Lanes
epcraft pipeline fig.vectorcraft --entry=lane-position        # 分隔线由外部坐标重放
epcraft pipeline fig.vectorcraft --entry=lane-label           # 分隔线定稿：只重做泳道号 / 名字 / trim
epcraft pipeline fig.vectorcraft --entry=lanes-to-transform   # 分隔线拖弯过：分段单应拉直 → 03 - Transformation
epcraft pipeline fig.vectorcraft --entry=marker-band-detect   # 梯子整体偏了：重建 band <MW> 线
epcraft pipeline fig.vectorcraft --entry=sample-band-detect   # 样品刻度：丢掉手改、按纯自动重叫
epcraft pipeline fig.vectorcraft --entry=transform-to-figure  # 派生 Figure + fig.png
epcraft pipeline fig.vectorcraft --entry=transform-to-profile # 派生 Profiles + fig.mw.json
epcraft pipeline fig.vectorcraft --entry=export               # 只重导 PNG

epcraft canvas crop-to-lanes fig.vectorcraft [--dpi 300] [--port 7797]
epcraft lanes lane-label fig.vectorcraft [--lanes lanes.json] [--trim-lanes 1,14-15] [--label-angle 90] [--port 7797]
epcraft canvas lanes-to-transform fig.vectorcraft [--port 7797]
epcraft transform marker-band-detect fig.vectorcraft [--markers src/epcraft/data/markers.json --preset 3] [--lane N] [--top-margin CM] [--bottom-margin CM] [--port 7797]
epcraft transform sample-band-detect fig.vectorcraft [--reset-peaks [N ...]] [--top-margin CM] [--bottom-margin CM] [--port 7797]
```

看门狗规则（`pipeline` 与单阶段命令一样）：每个阶段只写自己那一组对象，别的层一律不动；已经是最新时是 0 个改动（`[i]` 一行，算成功）。`--dpi` 只在 `ep-meta` 没记 dpi 时用。

### 9a. `canvas crop-to-lanes` / `lanes lane-*` 做什么

1. 连上控制口上的 VectorCraft（没在监听就先 `epcraft launch`；`pipeline` 自己**从不**启动 app）。文档没开就打开、激活它；`canvas img-to-crop` 是例外，它要求文档**已经在标签页里打开**。
2. 读 `document.json` → `02 - Lanes` 模型（§5）和 Crop 框（`crop.read_frame`）。读不通 → 打印全部要改的地方，**什么都不动**。
3. **框变了**（`frame_delta` 不是 `None`：有角挪了 >0.5 原图像素）：`ep-meta.photo` 必须还在、`photo_sha1` 对得上，
   否则报 `照片 <path> 找不到 / 换过了 —— 把原照片放回去，或新建文档`（什么都不动）。用 `crop_face` 按 meta 的 dpi
   从原图重裁 → 后面分析的就是这张新胶面图（像素尺寸不变：width_cm、height_cm、dpi 都没变）。这是 `crop-to-lanes` 的活。
4. 在胶面图上重算剖面、条带、标定（§7）→ `plan_sync` 算出最少的操作。重裁过就在最前面加一个 `relink` 操作
   （`02 - Lanes` 的 `gel` 图 + 每个 Figure `gel seg k` 里的图）：写临时 PNG → `links.relink {ids, path, preserve:"transforms"}`
   → `links.embed {ids}`，临时文件在撤销组结束后删掉；`ep-meta.crop.frame_px` 改成新框。
5. 全部操作在**一个**撤销组里执行（⌘Z 一次撤回这一阶段，含重裁；中途出错整组回滚）。
6. 存盘（轮询到文件比请求新且能解析）；`transform-to-figure` / `transform-to-profile` 按 `ep-meta` 里的 dpi 重新导出 `fig.png`，但只有 `transform-to-profile` 重算剖面并重写 `fig.mw.json`（泳道名取当前标签文字），`transform-to-figure` 只裁剪矩形、不写报告。
7. 打印改动摘要，例如 `泳道移动：3 +0.15 cm`、`trimmed（不进 Figure）：[14]`、`marker 线：band 35 删除`、
   `裁切框：转 +0.40°，移 +0.05/−0.10 cm，宽 ×1.020（重新裁了胶面图）`（cm = 旧比例下的胶面 cm；框没动就没有这行），
   以及 `已更新：artboard 1, delete …, create …, move …`；有 `?` 泳道时打 `[?] 泳道 [n] 还没有名字`。

**`transform marker-band-detect`：把整把梯子重叫一遍。** band 线是 `marker-band-detect` 在 `03 - Transformation` 上落下的，后面的阶段只在 ±0.06 cm 内吸附（§7），所以用户挪了 Crop 框或
改了泳道几何之后，整排线的 y 都会偏、越界的根本吸不上。`transform marker-band-detect DOC [--lane N]` 不等这一点：按**当前**胶面图和**当前**泳道几何
（`profiles.sample_lane`，斜泳道按行取 L(y)…R(y)）在 marker 道重跑 `pick_marker`，取显著度前 N 名（N = `ep-meta.marker_labels`
展开出的 MW 槽数），然后直接重建 `band <MW>` 线（名字照旧按标签序列挂，语义同 §5「出生即 MW」）。打印每条的旧/新 y 对照和闸门诊断
（`picked N/M`、断崖比值、第 N 名显著度），`ep-meta.marker_confidence` 按这次重检重写；不过闸门照现有语义标低置信（§7、§11），
**不拒绝执行**。`--top-margin CM` / `--bottom-margin CM` 改的是检峰剖面两端的禁区（默认顶 0.15 / 底 0.05 cm）：最低一条梯子带若贴着胶面下缘、被 0.05 cm 底边距切掉（`picked < need`），先用 `--bottom-margin 0.02`（或 `0`）重检；显式给过的值随本次重检记进 `ep-meta.peak_margins`（`{"top_cm": …, "bottom_cm": …}`，原样存 float、不四舍五入；贴底带如 10 kD 距底 0.085 cm，4 位小数就足以改变它在不在窗口里），后面的 `transform-to-profile`、`export` 重算 `fig.mw.json` 沿用同一组；没给就不改写这个键（只读已存值，没有才用默认常量；本次重检对 band 线 / 置信度的改动照常）。`--lane N` 用第 N 条道重检，并把它写成新的 `ep-meta.marker_lane`；不给就用当前 `ep-meta.marker_lane`
（候选只有这一条；万一将来有多条候选，全不过闸门时按断崖比值挑一条、仍标低置信）。band 线的 delete/create/reshape 落在**一个**撤销组里，
⌘Z 一次全撤；随后用 `--entry=transform-to-figure` 刷新标签、Profiles、`fig.png`、`fig.mw.json`。重检结果与现有线一致 → 0 个改动
（只重写 `marker_confidence`）。

**`transform sample-band-detect`：样品刻度重叫。** `--reset-peaks` 清掉命名泳道的样品带 override（不给道号 = 全部），按纯自动重叫、重写 `peak_auto` / `peak_overrides`；它不动 `lanes` 和 `marker bands`，也不动 ladder。之后同样用 `--entry=transform-to-figure` 刷新派生画板。

### 9b. 会变什么、永远不变什么

- 会变：泳道标签的位置（跟泳道中心）、marker 标签的位置（跟 band 线）、新泳道的 `?` 标签、消失的泳道/带的标签被删、
  Figure 的胶段与拼缝、Figure 与 Profiles 画板大小、`analysis` 与 `profiles` 层、trimmed 线的颜色、`ep-meta`、`fig.png`、`fig.mw.json`。
  这是 `transform-to-figure` / `transform-to-profile` 两个派生阶段的合并行为；`lane-position`、`lane-label`、`marker-band-detect`、
  `sample-band-detect` 各自只动上表（§9a）列出的那一组。
- 永远不变：标签的文字、字体、字号、颜色、**角度**（用户在 app 里转过的，派生阶段读到后照它重新落位，只把角度记进 `ep-meta`）；
  `labels` 层里用户自加的文字；`02 - Lanes` / `03 - Transformation` 线的位置与名字（重裁只换线下面的像素，胶面 cm 尺寸不变，线不会掉出胶面）；
  `gel` 图的位置与 `xf`（框没动时像素也不动）；`crop` 框。
- **幂等**：`02 - Lanes` 与框都没改、标签已在位时，再跑一次是 0 个操作（`文档已经是最新的（0 个改动）`），只重新存盘和导出。
  重裁过之后再跑一次也是 0 个（框 = meta 里的 `frame_px`）。
- **旧文档（没有 Crop 画板）第一次跑派生阶段**：`ep-meta.photo` 不在了 → `[i] 旧文档没有 Crop 画板（照片 <path> 不在了）；要调裁切就新建文档`，
  其余照常。照片在 → 用默认参数重跑 stage 1、框挪 `crop.legacy_page_shift`（旧文档的图是修错位之前裁的，§3）、按 meta dpi 裁出来，与内嵌胶面图比（像素尺寸相同且平均 |Δ灰度| ≤ 2.0 级）：
  对不上 → 同一条提示加 `（当时的裁切参数没记下来）`，照常；对上 → 同一个撤销组里补上 Crop 画板、`photo` / `crop` 图层、预览与框，
  写 `ep-meta.crop`，摘要 `已补上 Crop 画板`。之后再跑是 0 个操作。
  这些阶段没有 `--gel-size`：重跑用的预设由胶面 cm（取到 0.01）拼出来，trim 为 0、anchor = bottom。所以当时用了 trim、
  `anchor top/center` 或 `--rect` / `--angle` / `--cue` 的旧文档一般对不上，只会得到那条提示（宁可不补，也不补一个错的框）。
- **旧文档第一次跑（V9 起）**：页顶留白改按**大写字高**算（旧版按字号），整张 Figure 会上移约 2.3 pt（0.08 cm）、
  页高相应变短；标签相对胶面的位置不变。一次之后稳定，再跑还是 0 个操作。
- **泳道增删**：名字**按序号搬** —— 第 i 格（从左往右数）永远用上一次第 i 格的名字，不看中心位置、不做容差配对。
  所以拖线、调宽窄、把最外侧线拖到胶边都不改名；删掉一条分隔线时它右边的名字整体前移一格，多出来的最后一格是 `?`。
  （旧版按「半个孔距容差就近配」，拖边这种半个孔距的常见编辑会被判成新泳道 —— Issue #1，已弃用。）
- **band 线**：删掉 = 去掉这个标定点、它的 Figure 标签也删；新增一条 `band <MW>` = 多一个标定点（但没有对应的 Figure 标签）；
  改名 = 改标定值：旧 MW 的 Figure 标签随之删掉，新值自动得到一条默认标签 `"<MW> kD"`（名字 `label band <MW>`，文字可以再改）；新画的 `band <MW>` 线同样。
- 实测（V7，IMG_1496）：拖泳道 3、把泳道 14 挪进 `trimmed`、删 `band 35`、泳道 2 改名 WT 并染红 → 一次派生阶段约 9 s、一个撤销步；
  WT 保持文字和红色，标签 3 重新居中，泳道 14 和 35 kD 的标签被删，Figure 拆成两段；再跑一次 0 个改动。

### 9c. 只改文字：经控制口改标签（然后刷新 Figure）

改泳道名之类的请求**不需要新建文档**。最省事是请用户在 Figure 上直接改字；要 agent 来改，**用 `lanes lane-label`**（§9d），
下面的手写脚本只是它做的事的记录。控制口的 `text.setText`
（对象按**完整名字**找；`document.find` 是子串匹配，`label lane 1` 会命中 `label lane 10`–`15`，别用）：

```bash
PYTHONPATH=src python3 - fig.vectorcraft "label lane 2" "WT" <<'EOF'
import os, sys
from epcraft import vc_control, vc_file
doc, name, text = os.path.abspath(sys.argv[1]), sys.argv[2], sys.argv[3]
c, _ = vc_control.connect(7797, launch=False)
docs = c.call("ui.inspect").get("documents") or []
c.execute("document.activate", {"index": next(i for i, d in enumerate(docs) if d.get("title") == os.path.basename(doc))})
lab = vc_file.layer_by_name(c.document_json(), "labels")
node = next((n for n in vc_file.lay_children(lab) if n.get("name") == name), None)
if node:
    c.execute("text.setText", {"id": node["id"], "text": text})
else:   # 空白道（lanes.json 里是 ""）没有标签对象：在 labels 层新建一个并命名，`transform-to-figure` 会把它放到位
    c.execute("layer.setCurrent", {"id": lab["id"]})
    c.execute("select.set", {"ids": []})
    r = c.execute("text.create", {"x": 0, "y": 0, "text": text, "size": 8, "font": "Arial", "justify": "center"})
    c.execute("object.setProps", {"id": r["id"], "name": name})
EOF
epcraft pipeline fig.vectorcraft --entry=transform-to-figure
```

`text.setText` 保留第一段文字的样式（字体、字号、颜色不变）。要改样式也请用户在 app 里改，派生阶段不会覆盖。

**旋转**一条标签同样不用新建文档：控制口 `object.rotate {ids, angle, origin}`（`angle` 逆时针、**相对**转；`origin` 给锚点，
点文字的锚点就是 `xf[4..5]`）。转完跑 `pipeline --entry=transform-to-figure`：读到新角度 → 按墨迹框重新落位、只 `move`，角度记进 `ep-meta`。

```bash
PYTHONPATH=src python3 - fig.vectorcraft "label lane 3" 90 <<'EOF'
import os, sys
from epcraft import vc_control, vc_file
c, _ = vc_control.connect(7797, launch=False)
docs = c.call("ui.inspect").get("documents") or []
c.execute("document.activate", {"index": next(i for i, d in enumerate(docs)
                                             if d.get("title") == os.path.basename(sys.argv[1]))})
n = next(x for x in vc_file.lay_children(vc_file.layer_by_name(c.document_json(), "labels"))
         if x.get("name") == sys.argv[2])
c.execute("object.rotate", {"ids": [n["id"]], "angle": float(sys.argv[3]),
                            "origin": [n["kind"]["xf"][4], n["kind"]["xf"][5]]})
EOF
epcraft pipeline fig.vectorcraft --entry=transform-to-figure
```

别用 `absolute:true` 去「设成 0°」：0.14 实测 `object.rotate {angle: 0, absolute: true}` 对已经是 90° 的文字是空操作；
要把转过的标签转回水平，就相对转 −90。

### 9d. agent 替用户改：`lane-label` / `marker-band-detect`

`lane-label` 管名字与 trim，`marker-band-detect` 管换梯子：

```bash
epcraft lanes lane-label fig.vectorcraft [--lanes lanes.json] [--trim-lanes 1,8-15] \
        [--shift-labels K] [--label N=TEXT …] [--label-angle 90] [--port 7797]
epcraft transform marker-band-detect fig.vectorcraft [--markers … --preset …] [--lane N] [--port 7797]
```

`lane-label` 读活文档（`workbench.from_document`，泳道号 = `02 - Lanes` 上现在的泳道），生成与 `plan_sync` 同一套 op，
落在一个撤销组里，只动 `analysis`（泳道号）、`trimmed`（trim 标记）与 `ep-meta`，**从不挪分隔线**。`marker-band-detect --lane N`
把 `03 - Transformation` `marker bands` 层的每条线 `reshape` 到泳道 N 并重写 `ep-meta.marker_lane`。两者完成后都用
`--entry=transform-to-figure`（需要曲线时再加 `--entry=transform-to-profile`）刷新派生画板。

| 选项 | 做的事 |
|---|---|
| `--trim-lanes`（`--keep` / `--trim` 已移除） | 清空 `trimmed` 层，每条要拿掉的泳道画一条 trim 短线（位置样式同 crop-to-lanes）；集合没变 = 0 个操作 |
| `marker-band-detect --lane N`（旧的 `--marker-lane N` 已移除） | `marker bands` 层每条线 `reshape` 到泳道 N（两端 = 泳道边 ± 0.15 cm，y = 原中点 y）：标定换到这条梯子 |
| `--shift-labels K` | 现在每道的名字整体右移 K 格（负 = 左移），先于下面两项 |
| `--lanes` / `--label N=TEXT` | 有 `label lane n` 对象的 `text.setText`（样式与角度不动）；没有的写进 ep-meta `lane_names`，随后的派生阶段按 `lane_angles`（缺省 `label_angle.lane` = 90°）新建 —— 新标签与其它标签同角度。marker 道不写名字时不会建标签，也不会出 `?` |

标签对象的号是上一次派生的泳道号：按 `prev_centres_cm` 用 `match_lanes` 对到现在的泳道（与 plan_sync 一样）；
上次派生之后才新加的泳道没有对应 → 报「泳道 n 是上次 sync 之后新加的 —— 先 sync 一次再改它的名字」。越界、全部 trim → 报错，什么都不改。

## 10. 命令

公开入口是安装好的 `epcraft` 控制台命令；不安装时从 repo 根用 `PYTHONPATH=src python3 -m epcraft …`。没有 `scripts/` 目录，`skills/epcraft-label/` 里只有文档。下面命令里的 `src/epcraft/data/...` 相对 **repository 根**（在 repo 根目录执行）。

```bash
epcraft doctor                             # python / magick / 字体 / VectorCraft 版本与控制口 / 数据文件
epcraft selftest                           # 离线冒烟检查：胶体预设、文档模板和定量计算

# 只探测（不写文件、不开 app）：胶面、孔距/首道/孔深、每道叫出的带 y；给了 --markers 还打 marker 候选道的前 N 名与闸门
epcraft crop probe photo.jpeg --gel-size src/epcraft/data/gel_size.json [--gel-lanes N] [--rect x0,y0,x1,y1] \
        [--markers src/epcraft/data/markers.json --preset 3 --lanes lanes.json]

# 一条命令跑到尾：文档 + fig.png + fig.mw.json（默认 epcraft launch：已有受控实例就复用该控制口，不再开新实例；
# 没有受控实例——包括只有一个没带 --control 的普通窗口——就在 7797 自动新开一个受控实例，不动原窗口；pipeline 自己不启动 app）
epcraft launch
export EPCRAFT_PORT=<PORT>                 # 只在 launch 打印了非默认端口（复用其它控制口或本次新开）时需要；或每条命令加 --port <PORT>
epcraft pipeline photo.jpeg --out fig.vectorcraft \
        --markers src/epcraft/data/markers.json --preset 3 --lanes lanes.json \
        --gel-size src/epcraft/data/gel_size.json [--trim-lanes 1,2,14-15] [--dpi 300] [--profiles stack|strips] \
        [--label-angle 90] [--marker-label-angle 0] [--port <PORT>]

# 单阶段（与 pipeline 的阶段同名）：画板创建（离线）→ 打开文档 → 照片进 Crop → 自动放框 → 裁胶种 Lanes → 拉直进 Transformation
epcraft canvas init-canvas fig.vectorcraft
epcraft launch fig.vectorcraft              # 复用已有控制口；没有就新开一个
epcraft canvas img-to-crop photo.jpeg --doc fig.vectorcraft --gel-size src/epcraft/data/gel_size.json
epcraft crop detect fig.vectorcraft
epcraft canvas crop-to-lanes fig.vectorcraft --markers src/epcraft/data/markers.json --preset 3 --lanes lanes.json
epcraft lanes lane-position fig.vectorcraft --mode auto
epcraft lanes lane-label fig.vectorcraft
epcraft canvas lanes-to-transform fig.vectorcraft
epcraft transform marker-band-detect fig.vectorcraft
epcraft transform sample-band-detect fig.vectorcraft

# 用户在 VectorCraft 里改完之后：从「改动归属的那一阶段」续跑
epcraft pipeline fig.vectorcraft --entry=crop-to-lanes        # 挪了 Crop 框
epcraft pipeline fig.vectorcraft --entry=lane-label           # 拖了分隔线，只重做号 / 名字 / trim
epcraft pipeline fig.vectorcraft --entry=lanes-to-transform   # 分隔线改过，重拉直进 Transformation
epcraft pipeline fig.vectorcraft --entry=marker-band-detect   # 整把梯子偏了
epcraft pipeline fig.vectorcraft --entry=transform-to-figure  # 派生 Figure + fig.png
epcraft pipeline fig.vectorcraft --entry=transform-to-profile # 派生 Profiles + fig.mw.json

# agent 替用户改 trim / 泳道名 / marker 泳道（§9d）
epcraft lanes lane-label fig.vectorcraft --trim-lanes 1,8-15 --shift-labels 1 --label 9=M
epcraft transform marker-band-detect fig.vectorcraft --lane 2

# 控制口 / 按画板导出 / 画板 JSON 交换（§13）
epcraft launch [fig.vectorcraft] [--port 7797] [--new]   # 默认复用已有受控控制口；没有就新开一个
epcraft launch --port 7798                               # 指定不同控制口：另一个受控端口（没监听就新开）
epcraft launch --new                                     # 另开一个独立实例（自动挑空闲端口；打印 export EPCRAFT_PORT=<PORT>）
epcraft export fig.vectorcraft --canvas figure [--out fig.png] [--dpi 300] [--background white] [--port 7797]
epcraft export fig.vectorcraft --canvas lanes --format json [--out lanes.json]   # 省略 --out = <stem>.lanes.json
epcraft import fig.vectorcraft --canvas lanes --input lanes.json [--port 7797]

```

## 10a. marker 检出：按序直挂 + 置信标记（取代旧的补位流程）

第一次 `transform marker-band-detect`（`03 - Transformation` 上还没有 band 线）的 marker 道检出**从不拒绝**：按候选道
（`lanes.json` 的 `marker_lanes` + marker 配置的 `marker_lane`，记在 `ep-meta.marker_lanes`）逐条试，第一条过闸门的赢；
全不过 → 取断崖比值最好的那条道，
**照样出文档、照样出 band 线与 MW**，只是整体标成 **低置信**。检出与标定是一步：第 k 条检出带（y 升序）
直接拿标签展开后的第 k 个 MW，落在检出位置上；叫出 k 条就放 k 条线（k < N 时只挂前 k 个）。
没有配对、没有凑数（不再并线 / 插线凑够 N 条）、也不再有「等用户拖线」这一步。

- 终端：`[!] 低置信`（原因与 `picked/need` 一并打印），例如 `marker 泳道 1 未过标准：第 11 名显著度 0.26 < 下限 1.50 灰度级`。
- `ep-meta.marker_confidence = {"ok": bool, "picked": int, "need": int, "gate": null|"原因", "ratio": float|null, "nth": float|null, "next": float|null, "notes": []}`
  （替代旧版本里拆成两个键的标定标记与闸门信息）。`ok = false` 有三种来源：闸门没过、`picked < need`（条数少于 MW 槽位）、
  或 `notes` 里有劈峰提示；`gate` 记第一条原因（闸门原因 / 「条数与 MW 槽不符…」/ 劈峰提示原文），没有则 `null`。
  `ratio` / `nth` / `next` 是断崖诊断值（第 N 名与第 N+1 名的显著度及其比值）：终端打印用，也是候选道全不过闸门时
  「按断崖比值挑一条道」的依据 —— 它们不改变闸门本身的判定，但确实决定选哪条道。
- `fig.mw.json`：`calibration.low_confidence: true`（字段更名，语义不变），报告的**第一条注**写明「低置信：
  marker 道未过标准」之类的措辞 —— MW 照常给，只是不背书。
- **拖线纯是可选纠错**：用户在 `03 - Transformation` 上把 `band <MW>` 线拖 / 删 / 改名，然后跑 `--entry=transform-to-figure`（或 `marker-band-detect`），标定与 Figure 标签跟着更新。
  这不叫「认证」：派生阶段不清除也不新增低置信标记（它只沿用 `marker-band-detect` 时记下的 `marker_confidence`）。
  检出过之后重跑 `marker-band-detect` 只认 `ep-meta.marker_lane` 这一条道，不再在候选道里猜；要换道用 `--lane N`。
- **停在一两口带也照样交付**：`band <MW>` 线只剩 0 / 1 / 2 条时派生阶段不拒绝（旧规则「至少 3 条」已废）。标定点如实写：
  0 条 → `calibration.points: []`；1 条 → 单点（只是记下来，不拿它估任何 MW）；2 条 → 正常在这两点之间插值。0/1 条插不出值，
  样品带 `mw_kda: null`（终端表里不给数字）、报告注原话「标定点不足 2 条（k 条 band 线）：样品分子量无法估计」。
  文档里的低置信标记保持不变（派生阶段不新增也不清除）：检出时条数本来就不够（`picked < need`）的，`fig.mw.json` 里
  这条「无法估计」的注会排在低置信首注之后；原本正常的文档，删线只多出这条「无法估计」的注，不会忽然多一个
  低置信标记 —— 别把它说成新警告。交付时照实说「MW 估计不出」。
  给不出数就说给不出，**不补造标定、不插假线**。
- **线一条不剩也能读回 marker 道**：`marker_lane` 记在 `ep-meta` 里；`marker bands` 图层 0 条线时派生阶段用它，
  不会因为「量不到线」就失败（`ep-meta` 里也没有才报错，提示补 `marker_lane`）。
- **劈峰只提示不代劳**（Q17，将错就错）：检出 ≥ 3 条时，若最小相邻间距 < 0.4 × 相邻间距中位数，
  `notes` 加一条 `识别条带偏多：y≈a 与 y≈b 疑似同一带劈成双峰，请微调`。不并峰、不拦截、不替用户改线；
  把这条提示原样转告用户即可。

`crop detect` / `crop probe`（`canvas img-to-crop` 与 `pipeline` 也收）的其它开关（全是 stage 1；出图后也可以在 Crop 画板上调框再 `--entry=crop-to-lanes`）：`--gel-cm`、`--gel-lanes`、`--trim-top-cm` / `--trim-bottom-cm`、`--angle` / `--no-rotate`、
`--longest`（分析缩略图长边，默认 700）、`--cue dark|chroma|union`、`--ink-thr`、`--rect`。显式给过的开关记进 `ep-meta.crop.stage1`，之后省略就沿用。
标签角度：`--label-angle`（泳道名默认值 **90°**，从下往上读）、`--marker-label-angle`（marker 标签默认值 **0°**），
或 `lanes.json` / `markers.json` 里每项的 `angle`（度，逆时针；90 = 从下往上读；显式 0 = 水平，不会被当成缺省）。
派生阶段不需要角度参数：它从文档读。
已有同名 `fig.vectorcraft` 时 `canvas init-canvas` 拒绝覆盖（不建 `.bak`）；`canvas img-to-crop` 要求文档已在标签页里打开，
会先把标签页里的未存改动存盘再写入。各阶段发现没有实质变化时不写盘（重复跑同一个阶段是 0 个改动）。

## 11. 已移除 → 用什么代替

命令行上的旧子命令/开关都会报 `… 已经去掉了：…` 并给出替代，不会被静默忽略；配置文件里的旧键（`y_px` 等，§1）则只是不再读取。

| 已移除 | 代替 |
|---|---|
| 老扁平 `export` 子命令、`fig.html` 编辑器、`fig.scene.json`、`fig.gel.png` | VectorCraft 里改；`epcraft pipeline DOC --entry=transform-to-figure` 重新导出 `fig.png`。要单独导出一个画板用 `epcraft export DOC --canvas {figure,crop,lanes,transform,profile,all}` |
| `epcraft workflow …` 整组、老扁平 `render` / `sync` / `edit`、`workbench export` / `import`、`epcraft workbench …` | `epcraft canvas …` 的过渡、按画板分工的 `epcraft crop` / `epcraft lanes` / `epcraft transform` 阶段命令，或 `epcraft pipeline --entry=<stage>`；画板数据用 `epcraft export` / `import --canvas …`（见 `docs/specs/five-canvas-quad-rectification.md`） |
| `--svg` | `fig.vectorcraft` 本身是矢量文档；要 SVG 在 VectorCraft 里 File → Export |
| `--no-editor` | 不再写 HTML 编辑器 |
| `--debug` 覆盖图 | `02 - Lanes` / `03 - Transformation` 画板（`lanes` / `marker bands` / `analysis` 图层） |
| `--record` JSON | `02 - Lanes` / `03 - Transformation` 上的线 + `ep-meta`；数值在 `fig.mw.json` |
| `--keep-lanes` | `--trim-lanes`（写要拿掉的），或在 `trimmed` 里给那条泳道画一条 trim 标记 |
| `--marker-policy` | 固定行为：marker 泳道被 trim 时只标定、不画标签 |
| `--pair-force`、`y_px` 手动标定、`--no-draft` | 配对与凑数都没有了：marker 带检出即挂 MW（按序），条数不符只降置信度（低置信标记见 §10a）。要纠正标定就在 `03 - Transformation` 上拖 / 删 / 改名 `band <MW>` 线，然后跑 `--entry=transform-to-figure`（纯可选） |
| `--mw-method interp` | 没有可选方法：MW 一律在相邻两条 marker 带之间插值，全局拟合被禁止 |
| `--margin-frac`、`--splice-gap-cm` | 页面规则自动推导；拼缝固定 0.15 cm |
| `--font`、`--outline` / `--no-outline` | 字体与样式在 VectorCraft 里改（默认 Arial） |

## 12. 脚本模块

运行时代码全在 repo 根的 `src/epcraft/` 里（模块内用相对 import）；`skills/epcraft-label/` 里只有文档，没有 `scripts/`。入口是安装后的 `epcraft` 控制台命令（`pyproject.toml` 里 `epcraft = epcraft.cli:main`），或 `PYTHONPATH=src python3 -m epcraft`。纯 stdlib，不需要第三方包：

| 模块 | 承担 |
|---|---|
| `src/epcraft/gfx/magick.py` | magick 外呼、PPM 读取 |
| `src/epcraft/gel/detect.py` | 认胶面：背景平面、暗度/蓝度判据、连通域、竖边倾角 |
| `src/epcraft/gel/area.py` | stage 1：按预设定标定形、高度核对 |
| `src/epcraft/gfx/geometry.py` | 旋转几何 |
| `src/epcraft/gel/crop.py` | Crop 画板：stage 1 框 ↔ 四角、预览 JPEG 与版式、读回框（`read_frame`）、`frame_delta`、按框重裁（`crop_face`） |
| `src/epcraft/config.py` | markers / lanes / 胶体预设的读取与校验 |
| `src/epcraft/gel/lanes.py` | `--trim-lanes` 语法、保留段与拼缝版式 |
| `src/epcraft/gfx/text_layout.py` | 字体、文字量宽、标签的角度与墨迹框（`box_offsets` / `anchor_for`，页边距与落位都用它） |
| `src/epcraft/gel/wells.py` | 泳道种子：按加样孔定相的等距梳子（§6） |
| `src/epcraft/gel/profiles.py` | 剖面、叫带、标定、报告 v2（§7） |
| `src/epcraft/gel/mw.py` | MW 数学、标签 → MW 槽位展开、终端表与写盘 |
| `src/epcraft/figure/workbench.py` | `02 - Lanes` 模型：建（`from_image`）、画、读回（`from_document`）、校验、泳道名匹配（异常类仍名 `WorkbenchError`） |
| `src/epcraft/figure/figure.py` | Figure / Profiles 画板、整份文档（`build_document`）、增量计划（`plan_sync`） |
| `src/epcraft/vc/doc_edit.py` | `lanes lane-label` / `transform marker-band-detect` 的改动计划（`plan_edit`：trim、marker 泳道、泳道名），出与 `plan_sync` 同一套 op |
| `src/epcraft/vc/file.py` | `.vectorcraft` 读写（内联 / blobs / gzip 三种编码；对象从 `src/epcraft/templates/kinds.vectorcraft` 深拷贝） |
| `src/epcraft/vc/control.py` | 控制口客户端：连接/启动、对话框、存盘轮询、导出核对、撤销组 |
| `src/epcraft/vc/sync.py` | 把 `plan_sync` 的操作落到活文档上（阶段共用） |
| `src/epcraft/cli/doctor.py` | `doctor` |
| `src/epcraft/cli/canvas.py` | 公开命令树：`launch`、`pipeline`、`canvas` / `crop` / `lanes` / `transform` 各阶段、`export` / `import` 的参数、路径保护与错误边界（spec `five-canvas-quad-rectification.md` §3） |
| `src/epcraft/cli/stages.py` | 各阶段命令的处理函数接线（`canvas` 过渡、`crop` / `lanes` / `transform` 阶段、`export` / `import`、`pipeline`） |
| `src/epcraft/workflow/layout.py` | 五画板布局计算（`BOARDS` 顺序、36 pt 间距、按画板名对齐 reflow） |
| `src/epcraft/gel/warp.py` | 分段四边形 3×3 透视单应矩阵拉直、顶孔保留与逐行 Jacobian 面积因子（spec `five-canvas-quad-rectification.md` §2） |
| `src/epcraft/figure/workbench_io.py` | Lanes/Transformation JSON 的导出 / 导入与整份校验（§13） |
| `tests/` | 仓库回归测试，从仓库根运行 `PYTHONPATH=src python3 -m tests`。覆盖假控制口上的阶段命令、裁切框几何与读回、CLI 分发、五画板布局、单应拉直以及 Lanes JSON 往返与校验。 |

## 13. Lanes / Transformation 数据交换（`src/epcraft/figure/workbench_io.py`）

两个公开命令（顶层 `export` / `import` 的 `--canvas lanes` 形式），读写的是**泳道数据**，不是检出配置（`lanes.json` / `markers.json`，§1），也不是 MW 报告（`fig.mw.json`，§7）：

```bash
epcraft export fig.vectorcraft --canvas lanes --format json [--out lanes.json]   # 省略 --out = <stem>.lanes.json
epcraft import fig.vectorcraft --canvas lanes --input lanes.json [--port 7797]
```

导出连控制口读**活文档**（没开就打开），未存盘的泳道名也会带上；所有几何量都是胶面 cm（原点 = 胶面左上角，与 §4/§5 同一口径）。导入先整份校验，再改活文档，全部操作落在**一个**撤销组里，然后存盘；它**不跑下游阶段**，消息会告诉你接下来该跑哪条 `epcraft canvas …` 或 `pipeline --entry=…`（通常是 `--entry=lanes-to-transform` 来刷新 `Transformation` / `Figure` / `Profiles` / `fig.png` / `fig.mw.json`）。

### 13a. JSON 格式（`version: 2`）

```json
{
  "schema": "ep-craft-workbench-lanes",
  "version": 2,
  "doc": "/tmp/fig.vectorcraft",
  "gel": {"width_cm": 5.0, "height_cm": 3.5},
  "marker_lane": 1,
  "low_confidence": true,
  "lanes": [
    {"left_points": [[0.1, 0.15], [0.1, 3.35]],
     "right_points": [[0.5, 0.15], [0.5, 3.35]], "trimmed": false, "name": "M"},
    {"left_points": [[0.5, 0.15], [0.52, 1.5], [0.55, 3.35]],
     "right_points": [[0.9, 0.15], [0.95, 3.35]], "trimmed": false, "name": "WT"}
  ],
  "bands": [
    {"mw": 100, "y_cm": 0.8},
    {"mw": 50, "y_cm": 1.4},
    {"mw": 20, "y_cm": 2.2}
  ],
  "sample_bands": [{"lane": 2, "y_cm": 1.6}]
}
```

| 键 | 含义 |
|---|---|
| `schema` / `version` | 固定 `"ep-craft-workbench-lanes"` / `2`（只接受 v2；v1 报错并点名 v2）。 |
| `doc` | 导出时那份文档的绝对路径；只作信息，导入**忽略**它（允许从别的胶/别的目录导入）。 |
| `gel.width_cm` / `gel.height_cm` | 胶面尺寸；导入时要与目标文档的胶面尺寸相差 ≤ 0.01 cm，否则报「export was taken from a different gel」。 |
| `marker_lane` | 1 起，`1 … len(lanes)`。 |
| `low_confidence` | 低置信标记。导出带来源值；导入只在来源为 `true` 时把目标标为低置信，来源为 `false` **不会清掉**目标已有的标记——导入永远不「认证」标定。 |
| `lanes[]` | 从左到右；`left_points` / `right_points` 是这条泳道两侧分隔线的**全部锚点**（`[[x_cm, y_cm], …]`，y 严格递增、≥ 2 个点，两侧点数可以不同；锚点数一变，剖面的 L(y)..R(y) 就跟着变，曲边泳道就是这么表达的）。`trimmed` 必填布尔；`name` 可省略（省略 = 保留目标文档该道现有的名字），`null` = 占位的 `?`，`""` = 空白道。没有 `left_cm` / `right_cm`、没有梯形四个端点键。 |
| `bands[]` | marker 带线，自上而下；`mw > 0`，`y_cm` 严格递增、`mw` 严格递减，不能有重复 y。`mw` 就是 `band <MW>` 线上的数字（§5）。**0 / 1 / 2 条也合法**：标定点少时样品 MW 估计不出（0/1 条）或按两点插值（2 条），照常往返（§10a）。 |
| `sample_bands[]` | **可选**；导出只在文档有 `sample bands` 图层时出现。每条 `{lane, y_cm}`，`lane` 是 1 起的非 marker 泳道，重复的 y 会去重。省略 = 导入不动刻度；给了就按它重建刻度。 |

**不导出、导入时原样保留**：胶面图与它的 key、Crop 框、各画板、Figure / Profiles / 标签的几何、`ep-meta` 里的照片 / dpi / 预设等其它键。`peak_auto` 不导出；导入会按 `sample_bands` 相对文档的 `peak_auto` 重算 `peak_overrides`，让随后默认的 `sync` 复现导入的刻度。泳道名导出的是标签的当前文字（与 `ep-meta.lane_names`、`label lane n` 的 text 同一份）。

### 13b. 导入的校验与语义

校验在任何改动之前一次做完，任何一条不过就什么都不写（`RuntimeError` / `ValueError`，退出 2）：

- 顶层必须是 JSON 对象；`schema` / `version` 精确匹配 v2；必须有 `schema`、`version`、`gel`、`lanes`、`bands`、`marker_lane`。未知键忽略。
- 所有数字必须是有限的 JSON number（布尔、NaN、Infinity 都拒绝）。
- `gel` 尺寸 > 0，且与目标文档相差 ≤ 0.01 cm；`lanes` 非空、每道两侧锚点都 ≥ 2 个且 y 严格递增、每道宽 ≥ 0.02 cm、相邻泳道共用同一条分隔线（逐锚点连续，容差 1e-4）、至少一条保留；任何两条分隔线在胶面内相交都拒绝（在产生任何 op 之前）；`marker_lane` 在范围内；`bands` 见上（0/1/2 条也接受）；`sample_bands` 的泳道在范围内且不是 marker 道。
- 活文档本身必须读得通（`workbench.from_document`）；读不通就拒绝，绝不在坏文档上「半修」。

通过后：来源 `low_confidence: true` 时把目标也标成低置信；按导入的几何生成与 `plan_sync` 同一套 op（分隔线写回纯锚点折线，锚点数原样保留；旧文档里 `live` 形状的竖线会被整条重建）；重写 `ep-meta.prev_centres_cm` / `lane_names`，使随后默认的 `sync` 不会把导入的泳道名改回去；把导入的 `sample_bands` 相对当前 `peak_auto` 换算成 `peak_overrides`，让默认 `sync` 复现这些刻度；然后按上面的撤销组落盘 / sync。导入一份未改过的导出是 0 个改动（`test_workbench_io` 覆盖）。

### 13c. 与其它文件的关系

- 泳道名 = 标签文字；改名字请改这里的 `name` 再导入，或走 `lanes lane-label --label n=…`（§9d），不要新建文档。
- `bands[].mw` 必须与 `band <MW>` 线名里的数字同一套（§5）；MW 报告和 Figure 是导入 + sync 之后**派生**出来的，不写回这个文件。
- 泳道号是**保留 + trimmed 一起**从左往右数；`sample_bands` 不落在 marker 道。
- 它替代不了 `lanes.json` / `markers.json`：那两个是检出（`crop-to-lanes`）的种子配置；这份 JSON 只记录 `02 - Lanes` / `03 - Transformation` 当前长什么样。
