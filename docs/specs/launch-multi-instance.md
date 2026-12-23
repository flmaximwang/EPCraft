# `epcraft launch` 多实例与控制口选择行为（`vc_control.connect`）

> 状态：已确认，待实现（Epic `ep-9gf`）。本文是 `launch` / `vc_control.connect` 多实例与控制口选择行为的正式规格，
> 取代 `docs/specs/vectorcraft.md` §6 中「已有未带 `--control` 的实例时请用户存盘退出」的旧口径，以及
> `skills/epcraft-label/SKILL.md` 中「默认 `launch --new`」的旧建议。

---

## 1. 背景与实测根因

用户机器上已有一个**从 Finder 打开的普通 VectorCraft 实例**（没有 `--control`）时，`epcraft launch --new`、
`epcraft launch`、`epcraft launch --port <P>` 全部直接报错退出，而不是启动新的受控实例：

```
[!] VectorCraft 在运行，但端口 7797 上没有控制口（它不是用 --control 启动的）。
请在 VectorCraft 里存盘并退出，再重跑本命令；本 skill 会用 --control 7797 重新打开。
```

用户被迫用 `open -na` 手动绕开，体验与「多 agent / 多实例互不干扰」的目标相反。逐项核查当前代码
（`src/epcraft/vc/control.py`、`src/epcraft/cli/canvas.py`、`src/epcraft/cli/doctor.py`）与既有测试后定位到以下根因：

1. **`vc_control.connect()` 无条件拒绝有未受控实例时的启动**（`src/epcraft/vc/control.py:191-203`）。
   `connect()` 在端口没人监听后直接调用 `uncontrolled_app_running()`，为 `True` 就抛
   `VCError("VectorCraft 在运行，但端口 %d 上没有控制口（它不是用 --control 启动的）。\n请在 VectorCraft 里存盘并退出…")`。
   它没有任何 `require_new` / 既有受控实例感知，于是 `epcraft launch`、`epcraft launch --port P`、
   `epcraft launch --new` 三条路径只要碰上任何未受控窗口就全部失败。
2. **`cmd_launch()` 不会发现已在别的端口监听的受控实例**（`src/epcraft/cli/canvas.py:34-59`）。
   无显式 `--port`、且无 `EPCRAFT_PORT` / `VECTORCRAFT_CONTROL_PORT` / `--new` 时，`launch` 只检查默认 7797；
   即使用户已经用 `epcraft launch --new` 起了 7798 这个受控实例，第二次裸跑 `epcraft launch` 仍尝试连 7797 并报错/另开，
   没有「默认复用已有控制口」的行为。
3. **`epcraft launch --new --port P` 的提示与真实行为相反**（`src/epcraft/cli/canvas.py:47-49`）。
   显式 `--port P` 与 `--new` 同时给出时先打印 `[i] --new 与显式 --port %d 同时给出：按显式端口启动独立实例`，
   随后 `connect(P)` 若发现 `P` 已在监听就静默复用 `(Client(P), False)` —— 用户以为起了新实例，实际连中已有实例。
   在 `locks.port_lock(P)` 内对「`--new` 要求新端口」的校验缺失。
4. **`uncontrolled_app_running()` 只认裸 `--control` 参数**（`src/epcraft/vc/control.py:158-180`）。
   判定写的是 `if "--control" not in args: return True`；`VectorCraft --control=7798` 这种 `=` 写法
   `args` 里没有独立的 `"--control"` 元素，会被误判为未受控实例。于是即便用户机器上已经有 `--control=7798`
   受控实例，只要再开一个未受控或 `=` 写法的进程，检测与报错就不可靠（多实例场景下还会误拦新实例）。
5. **环境变量端口没有统一解析函数，且 `doctor` / Skill 文档口径过期**。
   `canvas.py` 直接以 `default_port()` 作 argparse 缺省，没有 `env_port()` 这个可识别「是否显式给了端口」的入口；
   `doctor.py:49-50` 仍输出「但 VectorCraft 在跑（没带 `--control`）。请存盘退出，再运行 epcraft launch」；
   `skills/epcraft-label/SKILL.md` §56/§82/§155/§210 仍要求「默认 `--new`」与「请存盘退出」，
   `skills/epcraft-label/references/special-cases-and-pitfalls.md:105`、`references/photo-labeling-conventions.md:518-551`
   与 `docs/specs/vectorcraft.md:139` 同样还是旧口径。

本机实测（macOS，VectorCraft 0.27.0，`/Applications/VectorCraft.app`）确认：在已有一个未受控窗口运行时，
直接执行 `control.connect(free_port, launch=True)` 会落入上述 `VCError`；而在同一状态下手工以
`[VectorCraft --control <free_port>]`（`start_new_session=True`，非 0.14 版本带 `VECTORCRAFT_CONTROL_TOKEN`
token）启动，则**能**在 0.5–1 s 内监听新端口、`ui.inspect` 正常，且不影响正在运行的其它受控实例。

## 2. 规则（必须同时满足）

1. **已有控制口时默认不另开，但可以指定不同的控制口实现另开。**
   - 若某个端口上已有受控 VectorCraft 实例在监听，默认的 `epcraft launch`（无 `--port` / 无环境端口 / 无 `--new`）
     不新开实例，而是复用它；用户显式给出不同的 `--port <P>`、`EPCRAFT_PORT=<P>`、`VECTORCRAFT_CONTROL_PORT=<P>`，
     或使用 `--new`，才在目标端口/空闲端口上另开独立实例。
2. **已有实例没有控制口时，默认新开。**
   - 若只有未带 `--control` 的普通 VectorCraft 在运行，默认 `epcraft launch`（以及 `vc_control.connect(..., launch=True)`）
     直接在目标端口上启动一个带 `--control` 的新受控实例，不再报「请存盘退出」，也不再要求用户手动关掉原窗口。

## 3. 行为规范（完整矩阵）

下述「显式端口」指命令行 `--port P` 或环境变量 `EPCRAFT_PORT` / `VECTORCRAFT_CONTROL_PORT` 给出的端口（优先级
`EPCRAFT_PORT` > `VECTORCRAFT_CONTROL_PORT`，见 `default_port()`）；「默认端口」= 未显式给端口时的 `DEFAULT_PORT`（7797）。
所有判定查询都用 `listening(port)` 与 `controlled_app_ports()`（见 §4.1）。

### 3.1 `epcraft launch [DOC]` —— 无 `--new`、无显式端口、无环境端口

| 序号 | 运行状态 | 行为 | 打印 |
|---|---|---|---|
| 1 | 端口 7797 在监听（受控实例） | 直接复用 `7797`：`connect(7797)` → `(Client(7797), launched=False)`；给了 `DOC` 就 `_ensure_open` | `[i] VectorCraft 控制口 7797 已就绪（复用已有实例）…` |
| 2 | 7797 未监听，但 `controlled_app_ports()` 发现其它受控实例（按端口升序） | 复用**最小端口**的受控实例：`connect(该端口)` → `launched=False`；打印复用的端口与 `export EPCRAFT_PORT=<port>` 提示；检测到 >1 个受控端口时一并列出其它端口；提示可用 `--port <P>` / `--new` 另开独立实例 | `[i] VectorCraft 控制口 7798 已就绪（复用已有实例）…`、`[i] 其他 agent 用同一实例：export EPCRAFT_PORT=7798（或每条命令加 --port 7798）`、`[i] 另检测到控制口 7799（用 --port 7799 指定已有实例，或用 epcraft launch --new 另开独立实例）` |
| 3 | 没有受控实例在监听，但存在未受控 VectorCraft 进程 | 在 7797 上**新开**带 `--control 7797` 的受控实例：`connect(7797, launch=True)` → `launched=True`；原未受控窗口保留不动 | `[i] VectorCraft 控制口 7797 已就绪（本次启动）…` |
| 4 | 没有任何 VectorCraft 在运行 | 同 3：在 7797 上新开受控实例 → `launched=True` | 同 3 |

> 说明：7797 自身在监听时即视为受控实例（`connect` 已在 `port_lock` 中检测监听）。`controlled_app_ports()` 只把
> 「确实在监听控制口」的端口算作受控实例，不把普通窗口算进去；普通窗口由规则 3 落到「默认新开」。

### 3.2 `epcraft launch [DOC] --port P` / `EPCRAFT_PORT=P` / `VECTORCRAFT_CONTROL_PORT=P`（无 `--new`）

| 序号 | `P` 的状态 | 行为 | `launched` |
|---|---|---|---|
| 1 | `P` 正在监听 | 复用 `P`（`connect(P)` → `Client(P)`） | `False` |
| 2 | `P` 未监听，不论是否有其它受控实例或未受控实例在跑 | 在 `P` 上**新开**受控实例（`connect(P, launch=True)`）；不检查、不拒绝未受控实例 | `True` |

打印：沿用 `[i] VectorCraft 控制口 <P> 已就绪（复用已有实例 / 本次启动）…`，并在 `DOC` 给出时打印已打开路径。

### 3.3 `epcraft launch [DOC] --new`（无显式 `--port`）

- 调 `pick_free_port()` 选一个**空闲端口**（跳过任何 `listening` 端口以及 `bind` 失败的端口，见 `control.pick_free_port()`），
  然后 `connect(port, require_new=True)` 在该端口上拉起**新**的受控实例（`launched=True`）；无论当前是否有受控
  实例、是否有未受控实例在跑，都新开。
- 打印 `[i] VectorCraft 控制口 <port> 已就绪（本次启动）…` 与 `[i] 其他 agent 用同一实例：export EPCRAFT_PORT=<port>（或每条命令加 --port <port>）`。
- `pick_free_port()` 与真正启动之间由 `port_lock` 原子保护：`require_new=True` 发现被抢先在监听 → 抛 `VCError`（见 §3.5）。

### 3.4 `epcraft launch [DOC] --new --port P`（显式 `--port P`）

- 在 `locks.port_lock(P)` 内由 `connect(P, require_new=True)` **原子校验**：如果 `P` 正在监听，抛 `VCError`（退出码 2），
  消息说明端口 `P` 已被占用、`--new` 需要未使用的端口，并建议换一个 `--port` 或不带 `--new` 复用 `P`，例如：
  ```
  [!] 端口 7798 上已有 VectorCraft 控制口在监听；--new 需要未使用的端口
      换一个 --port，或去掉 --new 复用 7798
  ```
  不再打印旧的 `按显式端口启动独立实例` 误导提示。
- 如果 `P` 未监听，则在 `P` 上**新开**受控实例（`launched=True`），无论是否还有其它受控/未受控实例。
- 校验的原子性：同一端口两个 `--new --port P` 并发时，只有一个能启动；另一个在获得锁后看到 `listening(P)` → 抛上述 `VCError`，
  不会双开或覆写 `control-<P>.token`。

### 3.5 `vc_control.connect(port=None, path=None, launch=True, wait=30.0, app=APP, require_new=False, ...)`

签名（`src/epcraft/vc/control.py`）：

```python
def connect(port=None, path=None, launch=True, wait=30.0, app=APP,
            require_new=False, _running=None, _popen=subprocess.Popen):
```

在 `locks.port_lock(port)` 内（`port = default_port() if port is None else int(port)`）：

1. `if listening(port)`:
   - `require_new=True` → 抛 `VCError`（端口已被占用、`--new` 需要未使用的端口，建议换 `--port` 或去掉 `--new` 复用）；
   - 否则返回 `(Client(port), False)` —— 复用。
2. `if not launch` → 抛 `VCError("端口 %d 上没有 VectorCraft 控制口；先运行：\n  %s --control %d <文件>")`
   —— 保持 `pipeline` 与离线调用方的「永不启动 app」不变式，不因规则 2 松动。
3. 否则（`launch=True`）：**不再调用 `uncontrolled_app_running()` 拒绝启动**。新开受控实例：
   `[app_exe(app), "--control", str(port)] + ([os.path.abspath(path)] if path else [])`。
   - 版本为非 0.14 时（`app_version(app)` 不是 `0.14.` 开头），若 `VECTORCRAFT_CONTROL_TOKEN` 与
     `VECTORCRAFT_CONTROL_TOKEN_FILE` 都未设置，则写 `control-<port>.token`（0600，`_launch_token(port)`）并用
     `env=dict(os.environ, VECTORCRAFT_CONTROL_TOKEN=_launch_token(port))` 传给子进程；
   - `_popen(cmd, stdout=DEVNULL, stderr=DEVNULL, start_new_session=True, [env=...])`；
   - 轮询 `listening(port)` 至 `wait` 秒，成功返回 `(Client(port), True)`；超时抛 `VCError("启动了 VectorCraft，但 … 秒内端口 … 没有开始监听")`。
   - 未受控窗口、其它端口受控实例、`--control=<port>` 写法都**不构成**启动条件或拒绝条件。
4. 保留可测性：`_running` / `_popen` 仍是测试注入点（`_running` 参数保留兼容，旧测试可不再依赖其拒绝语义，见 §5）。

**关于 macOS 启动机制**：当前实测见 §1 与 §6，`subprocess.Popen([exe, "--control", str(port), ...], start_new_session=True)` 在
已有未受控实例运行时可直接拉起第二个受控实例（0.27.0 实测成功）。如果后续 macOS VectorCraft 版本在「已有窗口」时拒绝
第二个直接进程或需要排队，回退设计为优先 `open -na <app> --args --control <port> [path]`（同时带 token 环境变量需要
`env` 传递，可能只能走 launch 的 `--control-token-file <path>` 参数）；实现时在 `_launch_cmd()` 中做版本探测，
测试同时覆盖直接 `Popen` 与回退命令构造（`--new-instance` 仅 Windows/Linux 相关，不作 macOS 主路径）。

## 4. 模块与接口改动设计

### 4.1 `src/epcraft/vc/control.py`

| 符号 | 现状 | 改为 |
|---|---|---|
| `env_port()` | **新增**：读 `EPCRAFT_PORT` > `VECTORCRAFT_CONTROL_PORT`，返回 `int` 或 `None`；空串/缺省 → `None`；非整数或越界 → 抛出与现 `default_port()` 相同的 `VCError`（含变量名与值）。`default_port()` 改为 `env_port() or DEFAULT_PORT`（保持 7797 与报错文案不变） | 供 `canvas.py` 判定「是否有环境端口」 |
| `controlled_app_ports(verify_listening=True)` | **新增**：枚举正在监听的受控 VectorCraft 控制端口（升序 `list[int]`）。做法：解析 `ps -ax -o args=`（与 `uncontrolled_app_running` 同源），识别出带 `--control <port>` 或 `--control=<port>` 的 `VectorCraft` 进程参数；`verify_listening=True` 时用 `listening(port)` 过滤（防残留/僵尸参数），`False` 时仅按进程参数返回。`ps` 不可用或失败 → 返回 `[]`（不报错，由上层按无受控实例处理） | `doctor` / `launch` / `connect` 共用 |
| `uncontrolled_app_running()` | 只认 `"--control" not in args`，漏 `--control=<port>` | 识别两种写法：`"--control"` 独立参数（后随端口值）或 `arg.startswith("--control=")` 都算带控制口；其余 `VectorCraft` 进程才算未受控。`ps` 不可用时仍保守回退 `app_running()`。同时提供内部 helper 解析 `--control` 端口供 `controlled_app_ports` 复用（如 `_control_port_of(args)`） |
| `connect(...)` | `uncontrolled_app_running()` 为真即抛 `VCError`；无 `require_new` | 去掉 `uncontrolled_app_running` 拒绝分支；新增 `require_new=False`；在 `port_lock` 内：`listening(port)` 时 `require_new` → 抛 `VCError`，否则复用；`not launch` → 抛 `VCError`；否则照常启动。保留 `_running` 形参兼容旧调用点，但不再作为拒绝依据（可注释废弃或从内部逻辑摘除） |
| `pick_free_port()` | 已存在 | 复用，不改语义（跳过监听/bind 失败端口） |
| `default_port()` | 用环境变量或 7797 | 改为经 `env_port()`，行为与报错文案保持完全一致 |

### 4.2 `src/epcraft/cli/canvas.py`

- **`cmd_launch(args)` 重写端口选择与提示逻辑**，按 §3 矩阵实现：
  - `path = os.path.abspath(args.doc) if args.doc else None`（先校验存在）。
  - `fresh = bool(getattr(args, "new", False))`；`port_explicit = getattr(args, "port_explicit", False)`；
    `env = vc_control.env_port()`（若 `env_port()` 抛 `VCError`，由 `main` 收成 `[!] …` 行 + 退出 2）。
  - 端口选择分支：
    1. `fresh` 为真且 `not port_explicit`（`epcraft launch --new`，即使 shell 里已设 `EPCRAFT_PORT` 也要另挑新端口）：
       `port = vc_control.pick_free_port()`，`require_new = True`；
    2. `fresh` 为真且 `port_explicit`（`epcraft launch --new --port P`）：
       `port = int(args.port)`，`require_new = True`（在 `locks.port_lock(P)` 内校验 `P` 未监听）；
    3. `not fresh` 且 `port_explicit`（显式 `--port P` 优先于环境变量）：
       `port = int(args.port)`，`require_new = False`；
    4. `not fresh` 且 `env is not None`（`EPCRAFT_PORT` / `VECTORCRAFT_CONTROL_PORT`）：
       `port = env`，`require_new = False`；
    5. `not fresh` 且无 `--port`、无环境端口：
       - `vc_control.listening(vc_control.DEFAULT_PORT)` → `port = DEFAULT_PORT`（复用 7797）；
       - 否则 `ports = vc_control.controlled_app_ports()`：非空 → `port = ports[0]`，记录 `reuse_ports = ports`（复用已有控制口，不另开）；为空 → `port = DEFAULT_PORT`（无受控实例时默认新开，即使存在未受控窗口）。
       `require_new = False`。
  - 最后统一 `client, launched = vc_control.connect(port, path=path, launch=True, require_new=require_new)`；
    `path` 给出则 `_ensure_open(client, path)`，否则 `client.call("ui.inspect")`。
  - **打印**：
    - 先打现有 `[i] VectorCraft 控制口 %d 已就绪（复用已有实例|本次启动）%s`；
    - 复用且来自 `controlled_app_ports()` 非默认端口时，追加 `[i] 其他 agent 用同一实例：export EPCRAFT_PORT=%d（或每条命令加 --port %d）`；
      若 `len(reuse_ports) > 1`，追加 `[i] 另检测到控制口 7799、7800（可用 --port <P> 指定，或 --new 另开独立实例）`；
    - `fresh` 时打印 `export EPCRAFT_PORT=<port>` 提示；
    - `fresh and explicit` 且端口被占用的报错由 `connect` 抛出（含 `--new`、端口号、换 `--port` 或去掉 `--new` 复用）。
- **argparse 帮助文本**：
  - `_port(a)`：`--port` 默认仍用 `vc_control.default_port()`（即环境变量优先），动作保持 `_PortAction` 记 `port_explicit`。
  - `--new` help：`自动挑一个空闲端口，拉起独立的 VectorCraft 实例（未给 --port 时）；给了 --port 且端口已在监听会报错`。
  - `launch` 顶层 help / 模块 docstring 同步描述规则（已有控制口默认复用，指定不同控制口或 `--new` 另开；无控制口默认新开）。

### 4.3 `src/epcraft/cli/doctor.py`

- 去掉「请存盘退出，再运行 epcraft launch」的旧提示（`doctor.py:49-50`）。
- 在当前逻辑上补充：
  - 默认端口在监听并握手成功 → 现有 `控制口 7797：在听，连接正常`；
  - 默认端口不在监听时：如果 `controlled_app_ports()` 非空 → 打印
    `控制口 7797：没人听；检测到受控实例 7798（epcraft launch 会默认复用；要另开用 --new）`（列出全部端口）；
  - 否则如果 `uncontrolled_app_running()` → 打印
    `控制口 7797：没人听；检测到未带 --control 的 VectorCraft（epcraft launch 会默认新开带控制口的实例，不影响原窗口）`；
  - 否则保持 `控制口 7797：没人听（用 epcraft launch 启动）`。
- `doctor` 仍返回 0（缺 VectorCraft 等硬缺项除外），不启动任何进程，不报错。

### 4.4 文档与 Skill 同步清单（配合 `ep-9gf.4`）

| 文件 | 陈旧内容 | 改为 |
|---|---|---|
| `skills/epcraft-label/SKILL.md` | §56/§82/§155 要求「默认 `--new`」；§151/§210 说「请存盘退出」「只有用户明确要 7797 才退出」；§91/§97/§100/§127 以 `launch --new` 为默认流程 | 默认 `epcraft launch`（有控制口自动复用；无控制口自动新开）；需要独立实例时用 `--new` 或指定不同 `--port`/`EPCRAFT_PORT`；删去「请存盘退出」检查点 |
| `skills/epcraft-label/references/photo-labeling-conventions.md` | §518-551 写「默认用 epcraft launch --new 开独立实例」「`epcraft launch [fig.vectorcraft] [--new] [--port 7797]`」 | 改为默认 `epcraft launch` 的自动复用/自动新开语义；`--new` / 显式 `--port` 才是另开 |
| `skills/epcraft-label/references/vectorcraft.md` | §2「A running instance without `--control` can't be reached. Launch with …」 | 说明未受控实例可用 `epcraft launch`（默认在目标端口新开受控实例）与之并存；`--control=<port>` 等价写法 |
| `skills/epcraft-label/references/special-cases-and-pitfalls.md` | §105「没带 --control 启动的 VectorCraft 连不上，只能请用户存盘退出…」 | 改为默认新开，不替用户关原窗口、不丢未存改动 |
| `docs/specs/vectorcraft.md` | §6 `Control port` 第 1 条「A running instance without `--control` can't be reached: tell the user to save, quit…」；§6 第 5 条多实例说明 | 按本 spec §3 更新；`--new`/显式端口/自动复用/无控制口默认新开；保留端口优先级与 `port_lock` |
| `README.md` | Commands 表 `epcraft launch [DOC] [--port 7797]`（缺 `--new` 与语义）；Install 段「On 0.25.1, `epcraft launch` manages the control token」 | 更新命令行用法与默认复用/新开口径 |
| `skills/epcraft-label/test-prompts.json` | `should-trigger-11` / `edge-case-27` 仍描述「请用户存盘退出，skill 会带 --control 7797 重启它」 | 改为 `epcraft launch` 自动新开（保留未受控窗口）或默认复用已有控制口 |

## 5. 测试与验收标准

### 5.1 单元测试（`tests/vc/test_concurrency_locks.py`，离线、假 `_popen` / 假 `ps`）

1. **`connect` 新语义**：
   - 目标端口监听、`require_new=False` → `(Client, False)`（复用），不调 `_popen`；
   - 目标端口监听、`require_new=True` → 抛 `VCError`，消息含端口号与 `--new`，不调 `_popen`；
   - 端口未监听、`launch=False` → 抛 `VCError`（消息含 `--control <port>`），不调 `_popen`；
   - 端口未监听、`launch=True` 且未受控实例在跑 → **不再报错**，`_popen` 被调一次且命令为 `[exe, "--control", "<port>"]`，返回 `launched=True`；
   - 端口未监听、`launch=True` 且有其它受控实例（`_running=lambda: True` 不再拒绝）→ 同样新开。
2. **`uncontrolled_app_running()`**：
   - `VectorCraft --control 7797` → False；
   - `VectorCraft --control=7798` → False；
   - `VectorCraft /tmp/a.vectorcraft`（无参数）→ True；
   - `ps` 不可用 / 失败 → 回退 `app_running()`（保留现有断言）；
   - 混合（`--control=7798` 与普通窗口）：未受控进程存在 → True。
3. **`controlled_app_ports()`**：
   - 假 `ps` 含 `--control 7797`、`--control=7798`、普通实例 → 返回 `[7797, 7798]`（升序）且 `verify_listening=True` 时剔除未监听端口；
   - `verify_listening=False` → 含端口参数的全部端口；
   - `ps` 失败 → `[]`。
4. **`env_port()` / `default_port()`**：无环境变量 → None / 7797；`VECTORCRAFT_CONTROL_PORT=7801` → 7801；
   `EPCRAFT_PORT=7802` 优先 → 7802；`EPCRAFT_PORT=abc` 与 `70000` → `VCError` 含变量名（保留现有断言）。
5. **`pick_free_port`**：跳过监听端口（保留现有测试）。
6. **CLI `cmd_launch` 矩阵**（monkeypatch `vc_control.connect` / `listening` / `controlled_app_ports` / `env_port`）：
   - 无 `--port`/无环境/无 `--new`：7797 监听 → `connect(7797)` 复用；
   - 7797 未听但 `controlled_app_ports()=[7799, 7800]` → `connect(7799)`，stdout 含 `export EPCRAFT_PORT=7799`、`7800` 提示与 `--new`/`--port` 另开提示；
   - 只有未受控实例（`controlled_app_ports()=[]`、`listening(7797)=False`）→ `connect(7797)` 且 `launched` 打印「本次启动」（不抛存盘退出错误）；
   - `--port 7810` 且未在监听 → `connect(7810)` 新开（即使有未受控实例）；`--port 7810` 已监听 → 复用；
   - `EPCRAFT_PORT=7811` 等价于显式端口（`connect(7811)` 走复用/新开判定）；
   - `--new` 无 `--port` → `pick_free_port()` 返回值传给 `connect(port, require_new=True)`，stdout 含 `export EPCRAFT_PORT=<port>`；
   - `--new --port 7810` 且 7810 已监听 → 退出码 2、stderr 单行 `[!] …` 含 `7810` 与 `--new`（不再出现「按显式端口启动独立实例」）；
   - `--new --port 7810` 未监听 → `connect(7810, require_new=True)` 新开；
   - 给了 `DOC` 不存在 → 退出 2，不调用 `connect`（保留）。
7. **`doctor`**：
   - 默认端口监听且握手成功 → `控制口 7797：在听，连接正常`；
   - 默认端口未听、`controlled_app_ports()=[7798]` → 输出含 `检测到受控实例 7798` 且含「默认复用/--new」提示，不含「存盘退出」；
   - 默认端口未听、`uncontrolled_app_running()=True` → 输出含「默认新开」语义（不再要求用户退出），不含「存盘退出」；
   - 默认端口未听、无实例 → 「没人听（用 epcraft launch 启动）」；
   - `EPCRAFT_PORT=abc` 的 `doctor` 仍是单行 `[!]` 退出 2（保留现有）。
8. **保留并更新既有测试**：`tests/core/test_core.py` 中「没带 `--control` 的实例没报错」旧断言（约 L758-768）改为断言**新开**（`launched=True`）并仍验证 `launch=False` 报错与 `--control <port>` 启动命令；`tests/cli/test_cli.py::test_launch` 的 `connect` stub 需接受 `require_new` 形参并断言传入值；`tests/vc/test_concurrency_locks.py` 中 `test_connect_refuses_control_less_instance` 改为「未受控实例存在时仍启动新受控实例」；解析测试补 `--new --port P` 的 `port_explicit=True` 与 `port_explicit=False`（无 `--port`）两种。

### 5.2 真实 macOS 验收（VectorCraft `/Applications/VectorCraft.app`，本机 0.27.0）

在隔离 profile/临时目录（`VECTORCRAFT_CONFIG_DIR=<tmp>`）下、不碰用户正在使用的实例：

1. 启动一个**未带 `--control`** 的 `VectorCraft`（隔离 `VECTORCRAFT_CONFIG_DIR`），确认 `uncontrolled_app_running() is True`；
2. 运行 `epcraft launch`（隔离 env）→ 退出 0，打印「本次启动」，新进程命令行含 `--control 7797`，`listening(7797)` 与 `Client(7797).call("ui.inspect")` 成功；**原未受控窗口的 PID 仍存活**；
3. 再次运行 `epcraft launch` → 复用 7797（`复用已有实例`），无新进程；
4. `epcraft launch --new` → 新开另一个端口（跳过 7797 与占用端口），打印 `export EPCRAFT_PORT=<P2>`；`controlled_app_ports()` 同时包含 7797 与 P2；
5. `epcraft launch --new --port P2`（P2 已监听）→ 退出 2、单行 `[!]` 报 `--new` 需未用端口，无新进程；
6. 退出隔离实例并清理临时目录。可选扩展：`tests/vectorcraft_native.py` 增加同类隔离用例，作为 `python3 -m tests.vectorcraft_native` 的一部分。

### 5.3 全量回归命令

```bash
PYTHONPATH=src python3 -m pytest tests -q            # 全量 pytest（含新增用例）通过
PYTHONPATH=src python3 -m tests                      # 聚合回归入口退出 0
PYTHONPATH=src python3 -m epcraft selftest           # 离线冒烟退出 0
git diff --check                                     # 无空白错误
```

## 6. 范围外 / 保持的不变式

- `pipeline` 仍**绝不**启动 VectorCraft（控制口没在听就退 2 并提示「先跑 epcraft launch」）—— `connect(..., launch=False)` 语义不变。
- 不替用户关闭/重启未受控的 VectorCraft 窗口（不丢未存改动）；规则 2 是**并存新开**，不是接管原窗口。
- 不改变端口优先级（显式 `--port` > `EPCRAFT_PORT` > `VECTORCRAFT_CONTROL_PORT` > 7797）、`port_lock` 加锁顺序与 `control-<port>.token` 文件权限（0600）。
- 不引入对 0.14 以外版本的新认证假设：非 0.14 仍在未显式提供 token 环境时生成并传递 `VECTORCRAFT_CONTROL_TOKEN`。
