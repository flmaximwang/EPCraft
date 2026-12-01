# EPCraft Canvas Pipeline — 完成记录

`ep-yzt` 与 `ep-xg8.1`–`ep-xg8.14` 已完成并验收；`ep-ovn`（重标 lane 后级联重检）仍是独立工单，未并入本次改动。
设计权威是 [`docs/specs/canvas-pipeline.md`](docs/specs/canvas-pipeline.md)（accepted，§5 入口与标签页、§6 阶段读写集、§7 Figure 泳道内部、§8 顶层 I/O、§10 九项验收）。

## 怎么验

```bash
git status --short                     # 改动都在工作区，未提交
PYTHONPATH=src python3 -m pytest tests -q          # 41 passed
PYTHONPATH=src python3 -m tests                   # 聚合入口，退出 0
PYTHONPATH=src python3 -m epcraft selftest        # 离线冒烟，退出 0
PYTHONPATH=src python3 -m epcraft doctor          # 环境 + 当前控制口连接
PYTHONPATH=src:. python3 -m tests.vectorcraft_native   # 可选：在真实 VectorCraft 上跑完整管线
git diff --check && git diff --cached --check
```

`tests.vectorcraft_native` 会自带一个隔离实例（临时 profile、随机端口与 token、限定读写根目录），不碰用户开着的 VectorCraft；覆盖完整 11 阶段、重复执行 0 改动、四画板导出、手工改泳道/挪 Crop 框后的续跑、同名标签页隔离、Workbench 快照导出再导入。升级 VectorCraft 或改 `src/epcraft/vc/` 后应跑一次。

## 落盘内容

- **命令树**（`src/epcraft/cli/canvas.py`，接线 `src/epcraft/cli/stages.py`）：`launch`、`pipeline TARGET [--out] [--mode] [--entry]`、`canvas {init-canvas,img-to-crop,crop-to-workbench,workbench-to-profile,workbench-to-figure}`、`crop {detect,probe}`、`workbench {lane-position,lane-label,marker-band-detect,sample-band-detect}`、`export`、`import`、`profile` / `figure` 空组。旧扁平 `render` / `sync` / `edit` / `export` 与 `workflow` 组已删除；被移除的参数仍以 `[!] --xxx 已经去掉了：…` 退 2。
- **实现**（`src/epcraft/workflow/`）：`document.py`（文档/`ep-meta`/标签页；`prepare_write` 只保存目标标签页，`commit_document` 校验后原子替换并只重开目标标签页）、`config.py`（`ep-meta` 配置记忆与缺项报错指名阶段）、`canvases.py`（离线建板；照片按自动定向后的原图尺寸与 sha1 记账，重复放置 no-op）、`detect.py`（活文档放框，同框 no-op，照片变了就拒）、`workbench.py`（裁胶种板、`workbench_seed` 快照、泳道位置/标签、marker 与 sample 检测、`--reset-peaks`）、`transitions.py`（只落目标画板的增量计划、真实四边形剪切、拼缝披露行）、`export.py`（四画板 PNG/JSON、一次性输出预检、Crop/Workbench 导入）、`pipeline.py`（阶段串联、控制口前置、标签页规则）。
- **VectorCraft 0.25.1**（`src/epcraft/vc/control.py`）：每个连接先发 `auth`；`launch` 为它启动的实例生成并缓存 0600 token（`VECTORCRAFT_CONTROL_TOKEN`），独立启动的实例用同一 `VECTORCRAFT_CONTROL_TOKEN_FILE` / `VECTORCRAFT_CONTROL_TOKEN`；桌面文件操作走 `app.open` / `app.save` / `app.export`，0.14 仍走 `file.open` / `document.save` / `document.export`。`doctor` 会实际握手。
- **回归**：`tests/cli/test_pipeline.py`（离线前置、完整链路与重复执行、人工修改后续跑、配置记忆）、`tests/cli/test_workflow.py`（导出预检与导入）、`tests/gel/test_marker_redetect.py`（阶段隔离、梯形单条移动、`--reset-peaks`、候选梯子道、Crop 重建 no-op）、`tests/gel/test_lane_quad_acceptance.py`（§10.6 十五道裁切与内部拼缝）、`tests/vc/test_control_auth.py`（认证与旧版回退）、`tests/vectorcraft_native.py`（真实 app）。

## 行为要点（易回归处）

- `pipeline` 绝不启动 VectorCraft：控制口没在听就退 2 并提示 `先跑 epcraft launch`。`canvas init-canvas` 离线且拒绝覆盖。
- `--entry=img-to-crop` 要求文档已在标签页（否则退 2 并点名文件）；`crop` 及以后复用或打开并激活目标文档；只写目标标签页。
- 无实质变化的阶段是**字节级 no-op**（不存盘，mtime 也不动）：重复跑完整管线第二次是 11 个 `0 个改动`；导出 PNG 与 `fig.mw.json` 也在内容不变时不替换。
- `crop-to-workbench` 用 `ep-meta.workbench_seed` 判断「当前 Workbench 图是用哪份输入烘出来的」：框与几何不变时保留手工泳道，只有配置变化才写回 `ep-meta`。
- `marker-band-detect` 第一次（还没有 band 线）按 `lanes.json` `marker_lanes` + marker 预设 `marker_lane` 的顺序逐条试，第一条过闸门的赢；全不过取断崖比值最好的那条并标低置信。检出过之后只认 `ep-meta.marker_lane`，换道用 `--lane N`。
- Figure 只保留泳道内部（真实边界，梯形用胶顶/胶底两行）；不相邻保留道之间留 0.15 cm 白缝，并在终端打印图注披露提示。
- `ep-meta` 的配置一次写入、后续省略沿用；命令行显式值覆盖并回写。缺一个两边都没有的值时，报错点名本该写它的阶段。

## 未覆盖 / 后续

- `ep-ovn`：重标 lane 之后**自动**级联重检 marker peak 与 sample band（本次只提供了可单独调用的 `marker-band-detect` / `sample-band-detect`，pipeline 顺序执行它们，但没有「改了 lane 就自动重检」的触发）。
- 规格 §11 明确不做的：透视校正、非预设比例的 Crop 框、中途换 `--gel-lanes` / 胶体预设（仍要重新 `init-canvas` + `img-to-crop`）、`--mode=dens`。
- 旧的上下文工具曾多次报 `stale-ref` / `FOLD BASE GENERATION MISMATCH`；以工作区、规格与上面的验证命令为准。
