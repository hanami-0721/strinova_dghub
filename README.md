# 卡拉彼丘 × DGHub 实时电击惩罚

通过屏幕视觉实时读取《卡拉彼丘 / Strinova》角色血条，检测到扣血后通过本地 HTTP 桥接器驱动电击器给出对应强度的电击；可选在回血时降低强度。

本项目支持两种 DGHub 后端：

- **`native`（默认）**：dghub.top 的原生 DGHub 2.x，使用“插件会话 token + WebSocket trigger”，**不需要 clientId**；
- **`gamehub`**：hyperzlib 的 [DG-Lab Coyote Game Hub](https://github.com/hyperzlib/DG-Lab-Coyote-Game-Hub)，使用 `/api/v2/game/{clientId}` 接口。

> **安全警告**
> 本项目会驱动电击设备。请务必先用 `--dry-run` 验证识别与换算，再从低强度开始测试；遵守设备与 DGHub 的强度上限，设置好紧急停止方式。出现疼痛、不适或任何异常时立即停止使用。不要用于医疗用途，不要在驾驶或操作机械时使用，未成年人、孕期或有心脏疾病等情况请勿使用。

## 工作原理

```
┌────────────────────────────┐
│ vision.py                  │
│ 截屏 → HSV 颜色掩码 → 列填充率 │
│ 中值滤波 → 状态机 → 节流      │
└─────────────┬──────────────┘
              │ POST http://127.0.0.1:8891/events
              ▼
┌────────────────────────────┐
│ dghub.py（本地事件桥接器）     │
│ 校验 → 去重 → 限流 → 安全上限   │
└─────────────┬──────────────┘
              │ native: WebSocket trigger
              │ gamehub: v2 HTTP API
              ▼
┌────────────────────────────┐
│ DGHub 原生 8000/8001 / GameHub 8920│
└─────────────┬──────────────┘
              ▼
          DG-Lab 电击器
```

- `vision.py` 只做屏幕截图和图像识别，不读取游戏内存，也不向游戏注入代码。
- `dghub.py` 是事件桥接层，负责把“扣血百分比”换算成强度，并执行安全限制。
- `calibrate.py` 用于框选血条、采样血条填充色并写回 `config.json`。

## 目录结构

| 文件 | 作用 |
| --- | --- |
| [`config.json`](config.json) | 项目配置；**首次使用必须标定血条区域和颜色** |
| [`config.py`](config.py) | 默认配置、JSON 校验、日志初始化 |
| [`hpdetect.py`](hpdetect.py) | HSV 掩码、血条比例计算、血量变化状态机 |
| [`vision.py`](vision.py) | 截屏主循环、前台窗口检测、事件发送 |
| [`dghub.py`](dghub.py) | 本地 HTTP 桥接器、安全控制，按 `backend` 选择后端 |
| [`dghub_native.py`](dghub_native.py) | 原生 DGHub 的远程插件客户端（token + WebSocket trigger） |
| [`calibrate.py`](calibrate.py) | 交互式标定工具 |
| [`winutil.py`](winutil.py) | Windows DPI 感知、前台窗口读取 |
| [`requirements.txt`](requirements.txt) | Python 依赖 |
| `tests/` | 单元测试与 HTTP 集成测试 |

## 环境要求

- Windows 10/11（截屏和前台窗口检测使用 Windows API）
- Python 3.10 及以上
- DGHub 已启动（原生 DGHub API 端口为 8000 或 8001，桥接器会自动探测；Game Hub 默认端口 8920），郊狼主机已连接
- 原生 DGHub 不需要 `clientId`；项目桥接器会以远程插件身份自动接入
- 《卡拉彼丘》以**无边框窗口或窗口模式**运行，HUD 血条不能被其他窗口遮挡
- 运行 `calibrate.py` 时需要桌面会话（OpenCV 预览窗口）

> 独占全屏模式下截屏可能得到黑屏或错误画面，请使用无边框窗口。

## 安装

如果裸 `python` 命令指向 Microsoft Store 占位程序（`python --version` 没反应或报 9009），请直接使用项目 `.venv` 里的解释器，不要继续用裸 `python`。

如果 `.venv` 还不存在，先用实际 Python 解释器创建：

```powershell
cd D:\strinova_dghub
& "C:\Users\<你的用户名>\AppData\Local\Python\pythoncore-3.14-64\python.exe" -m venv .venv
```

安装依赖（本项目的 `.venv` 已存在时可以直接执行）：

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

也可以激活虚拟环境：

```powershell
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

如果 PowerShell 的执行策略阻止了 `Activate.ps1`，就不要激活，直接使用上面的 `.\.venv\Scripts\python.exe` 完整路径。若 `.venv` 已经创建好，不需要重复执行 `python -m venv .venv`。

> 注意：本文中的 `.\.venv\Scripts\python.exe` 是 Windows PowerShell 路径写法；在 Git Bash / WSL 中才可能写成 `/d/...`，两者不要混用。命令里的 `-m pip` 也不能写成 `-m python -m pip`。

## 第一步：准备 DGHub

本项目**不直接通过蓝牙连接电击器**，而是先让 DGHub 连接郊狼主机，再由 `dghub.py` 控制 DGHub。

### 两种后端

| `dghub.backend` | DGHub 类型 | 默认 `base_url` | 身份/鉴权 |
| --- | --- | --- | --- |
| `native`（默认） | dghub.top 原生 DGHub 2.x | `http://127.0.0.1:8000`（8000/8001 自动探测） | 远程插件 `plugin_id` + 会话 token，**没有 clientId** |
| `gamehub` | hyperzlib 的 DG-Lab Coyote Game Hub | `http://127.0.0.1:8920` | `/api/v2/game/{clientId}`，需要 `client_id` |

### A. 使用原生 DGHub（默认，本项目当前配置）

原生 DGHub 没有 `clientId`。它的第三方接入方式是“插件模式”：
`dghub.py` 启动后会探测原生 DGHub 的实际 API 端口（8000 或 8001），
从 `/api/plugins/_session_token` 取得一次性会话 token，然后以远程插件身份连接
`ws://127.0.0.1:<实际端口>/ws/plugin`，通过 `trigger` 消息触发强度与波形。
插件 ID 和 preset 在 `config.json` 的 `dghub.native` 中配置。

1. 启动原生 DGHub（dghub.top 的 DGHub 2.x），确认郊狼主机在 DGHub 中显示已连接。
   - Windows 原生版通常把程序装在 `%LOCALAPPDATA%\Programs\DGHub`，数据/缓存在 `%LOCALAPPDATA%\DGHub`。
   - 原生 DGHub 的 API 端口通常是 **8000 或 8001**（取决于端口占用情况，桥接器会自动探测，不是 Game Hub 的 8920）。
2. 检查设备状态：

```powershell
.\.venv\Scripts\python.exe dghub.py --check
```

正常输出应包含 `connected: true`、`device_type: "v2"` 或 `"v3"`、`strength_a` / `strength_b` 以及 `max_strength_a` / `max_strength_b`。该命令只读取接口，不触发输出，也不会连接为插件。

3. 在 `config.json` 中确认：

```json
"dghub": {
  "backend": "native",
  "base_url": "http://127.0.0.1:8000",
  "native": {
    "plugin_id": "strinova_dghub",
    "preset": "CS2-受伤",
    "channel": "a"
  }
}
```

- `client_id` 和 `base_url` 的 8920 只属于 `gamehub` 后端；`native` 下 `client_id` 可以保留占位值。
- `native.preset` 必须是 DGHub 中存在的波形预设名；`--check` 会返回 `preset_exists`。
- `native.channel` 只能是 `a`、`b`、`both`。默认 `a`；电极接在 B 通道就改成 `b`，双通道改成 `both`。
- 原生 DGHub 的强度是“设备最大强度的百分比”。本项目当前 `max_strength=100`，DGHub A/B 最大强度也已设为 100，因此项目上限和硬件上限一致。若你改低 DGHub 最大强度，项目会按新的最大强度自动换算，实际输出仍受 DGHub 上限约束。

4. 启动桥接器：

```powershell
.\.venv\Scripts\python.exe dghub.py
```

桥接器会作为名为 `strinova_dghub` 的远程插件出现在 DGHub 的插件状态中。它启动时会读取 `device_info`，并在 `reset_strength_on_start: true` 时把插件 baseline 归零；不需要像 Game Hub 那样额外点击“启动输出”。

5. 如果 `dghub.py` 启动时 DGHub 尚未运行，桥接器仍会启动，原生插件线程会按退避策略重连；DGHub 接通后可在 `/health` 看到 `plugin_id` 和 `reachable: true`。

### B. 使用 hyperzlib Game Hub（可选）

如果改用 [DG-Lab-Coyote-Game-Hub](https://github.com/hyperzlib/DG-Lab-Coyote-Game-Hub)：

1. 下载 Windows 发行包，解压运行 `start.bat`，浏览器打开 `http://localhost:8920`（Chrome/Edge，因为蓝牙直连依赖 Web Bluetooth）。
2. 在“连接设备”对话框中：
   - 蓝牙直连：选择“蓝牙连接郊狼”，郊狼 3.0 名称为 `47L121000`，郊狼 2.0 名称为 `D-LAB ESTIM01`；
   - 没有电脑蓝牙：用 DG-LAB App 扫码连接。
3. 选择波形并点击顶部“启动输出”，在“连接信息”里复制 **客户端ID**。
4. 修改配置：

```json
"dghub": {
  "backend": "gamehub",
  "base_url": "http://127.0.0.1:8920",
  "client_id": "在 DGHub“连接信息”中看到的客户端ID",
  "pulse_id": null
}
```

5. 再运行 `.\.venv\Scripts\python.exe dghub.py --check`。Game Hub 后端启动时默认还会把 `randomStrength` 和基础强度归零，并可按 `pulse_id` 切换波形。

> 两种后端不要同时使用；先确定 `dghub.backend`，再启动桥接器。

## 第二步：标定血条

`config.json` 当前默认按 **1920×1080、100% HUD 缩放**下的《卡拉彼丘》左下角**白色生命条**标定（紫色护甲条在其上方，不包含在内）。**换分辨率或 HUD 缩放后仍需重新标定**，标定区域要贴合白色生命条，不要包含护甲条和右侧数字。

1. 启动游戏，进入能看到血条的界面，保持无边框窗口模式。
2. 运行：

```powershell
.\.venv\Scripts\python.exe calibrate.py
```

3. 在第一步弹出的截图中，拖动框选**血条本身**（尽量贴近血条内部，避开外框和角色名）。按 Enter 确认，按 c 取消。
4. 在第二步窗口中点击血条“已填充”部分的颜色。点击后会生成 HSV 范围并实时预览绿色掩码。
5. 拖动 `H tol`、`S tol`、`V tol` 调整色彩容差，拖动 `Col fill %` 调整“一列中至少多少像素命中才算已填充”。目标是：满血区域几乎全被标绿，空血区域不标绿。
6. 按 `s` 保存到 `config.json`；按 `r` 重新取色；按 `q` 或 Esc 退出且不保存。

标定原则：

- 只框选血条填充区域，不要把外框、血条背景或文字包进去。
- 如果血条有渐变、高光或分格，适当增大 S/V 容差。
- 如果阴影或背景颜色接近血条，缩小容差或重新裁紧区域。
- 如果血条为空时仍被大面积标绿，说明颜色范围太宽或区域包含太多背景。

标定完成后验证：

```powershell
.\.venv\Scripts\python.exe vision.py --once --delay 3
```

运行后 3 秒内切回游戏窗口。命令会输出 `hp_ratio`（0~1）和截图平均亮度，应该与游戏当前血量比例接近。若输出“前台窗口不是游戏”，请把游戏窗口标题加入 `vision.window_titles`，或临时使用 `--ignore-foreground` 检查截图（忽略前台检查时，命令读取的是执行那一刻的整块屏幕）。

## 第三步：无电击联调

先确保链路跑通，但不让设备输出：

**终端 A：桥接器干跑**

```powershell
.\.venv\Scripts\python.exe dghub.py --dry-run
```

终端会显示 `dry_run=true`，并监听 8891。干跑模式下不会调用 DGHub。

**终端 B：视觉模块**

```powershell
.\.venv\Scripts\python.exe vision.py --delay 3
```

3 秒内切回游戏。此时视觉模块正常发送事件到桥接器，桥接器只打印 `DRY-RUN 扣血 ... -> fire ...`，不会真的电击。进入训练场或安全场景，观察扣血、回血、死亡/重生时终端输出是否符合预期。

也可以让视觉模块自身干跑（不经过桥接器）：

```powershell
.\.venv\Scripts\python.exe vision.py --dry-run --delay 3
```

## 第四步：正式运行

1. 确认 DGHub 已连接、设备已上线、强度上限设得足够低；原生 DGHub 还要确认 `native.preset` 存在。
2. 终端 A：

```powershell
.\.venv\Scripts\python.exe dghub.py
```

3. 终端 B：

```powershell
.\.venv\Scripts\python.exe vision.py --delay 3
```

4. 切回游戏。扣血时桥接器会调用 DGHub：

   - 默认 `fire` 模式：
     - `native`：通过 WebSocket 发送 `trigger`（rollback，`preset` 为配置的预设），按扣血比例触发一次电击；
     - `gamehub`：调用 `POST /api/v2/game/{clientId}/action/fire`。
   - `strength` 模式：
     - `native`：用 permanent `trigger` 调整插件 baseline；
     - `gamehub`：调用 `POST /api/v2/game/{clientId}/strength` 做基础强度加减。

### 紧急停止

- 在浏览器或 PowerShell 中调用桥接器的紧急停止端点：

```powershell
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8891/panic
```

  如果配置了 `bridge.token`，请加上请求头：

```powershell
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8891/panic -Headers @{ "X-Bridge-Token" = "你的token" }
```

  调用后桥接器会暂停处理所有事件，并尽力把基础强度归零；重新启用需要重启桥接器。

- 在视觉模块或桥接器窗口按 `Ctrl+C`。桥接器退出时会把基础强度归零；视觉模块退出时会发送 `session_end`，桥接器收到后也会归零。
- DGHub 的 `action/fire`（Game Hub）和原生 `trigger` 都没有文档化的“立即取消”接口；如果正在执行一次性触发，最直接的方式是通过 DGHub 界面暂停/断开输出或切断设备电源。原生触发的默认时长为 800ms。
- 原生 DGHub 的 `/panic` 会把插件 baseline 归零并暂停桥接器处理事件，但已经发出的一次性 `trigger` 仍会在自己的 duration 内结束。

## 惩罚模式与换算

配置项 `dghub.mode`：

### `fire`（默认，推荐）

每次血量变化事件触发一次电击：

- 扣血：`delta_percent = min(|delta| × 100, max_delta_percent)`；
- 目标强度：`round(delta_percent × strength_per_percent)`，再限制在 `[min_strength, max_strength]`；
- `gamehub`：请求 `POST /api/v2/game/{clientId}/action/fire`，携带 `strength`、`time=fire_duration_ms`、`override=fire_override`；`pulse_id` 为空时使用当前波形；
- `native`：把“目标强度 / 设备最大强度”换算为百分比，发送 `trigger`（`strength_mode=rollback`、`duration_s=fire_duration_ms/1000`、`preset=native.preset`、`channel=native.channel`）；
- 回血事件在 `fire` 模式下被忽略（一次性开火没有“减强度”的概念）。

`fire_override: true` 只影响 `gamehub` 后端，表示新开火会重置计时而不是叠加时长，建议保持 `true`。

### `strength`

- `gamehub`：扣血调用强度 `add`，回血在 `heal_reduces: true` 时调用 `sub`；每次读取当前基础强度并保证不超过 `max_strength`。
- `native`：用 `trigger(action=strength, strength_mode=permanent)` 调整插件 baseline；扣血为增加、回血为减少。
- `reset_strength_on_start`、`reset_on_session_end`、`reset_strength_on_exit` 控制何时归零；
- 桥接器启动时还会检查当前基础强度（原生为插件 baseline），避免残留。

### 事件节奏与重生保护

- 视觉模块每 `sample_interval_s` 秒采样一次，默认 50ms（20 帧/秒）。
- `smoothing_frames` 使用中值滤波抑制单帧噪点。
- `min_delta` 是触发变化的最小血量比例，默认 0.01（1%）。
- `event_cooldown_s` 内多次变化会合并为一次事件，避免一次掉血被拆成很多次电击。
- 首次采样只建立基准，不触发事件。
- 血量低于 `death_threshold` 视为死亡；死亡后重新回到较高血量、或单次上升超过 `respawn_jump` 时视为重生/回合重置，只重建基准，不发送 `hp_restore`。
- 游戏不在前台、截图过暗或采集异常时输入无效数据；持续 `reset_after_invalid_s` 后基线会被重置，切回游戏后重新建立基线。

## 配置说明

完整默认值见 [`config.json`](config.json)。主要字段：

### `vision`

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `region` | `{left:108, top:1018, width:240, height:18}` | 白色生命条区域（1920×1080 基准）；**换分辨率或 HUD 缩放后必须标定** |
| `all_screens` | `true` | 是否截取全部显示器组成的虚拟屏幕 |
| `hsv_lower` / `hsv_upper` | 白色范围 `[0,0,200]`~`[179,40,255]` | OpenCV HSV 范围；H 为 0~179，S/V 为 0~255；H 下界大于上界时表示跨 0/179 环绕。默认只匹配白色生命条，不匹配紫色护甲条 |
| `min_column_fill` | `0.3` | 一列中命中掩码的像素比例达到多少才算该列“已填充” |
| `min_mean_brightness` | `8.0` | 截图平均亮度低于此值视为无效帧，防止黑屏误判 |
| `sample_interval_s` | `0.05` | 采样间隔 |
| `smoothing_frames` | `3` | 中值滤波窗口 |
| `min_delta` | `0.01` | 最小触发血量变化比例 |
| `event_cooldown_s` | `0.25` | 事件合并/节流窗口 |
| `death_threshold` | `0.02` | 死亡判定的血量阈值 |
| `respawn_jump` | `0.30` | 单次上升超过此值视为重生/重置 |
| `reset_after_invalid_s` | `1.5` | 连续无效输入多久后重置基线 |
| `require_foreground` | `true` | 仅当前台窗口匹配游戏标题时才采集 |
| `window_titles` | `["Strinova","卡拉彼丘","卡拉比丘"]` | 前台窗口标题关键字（子串匹配、忽略大小写） |
| `debug` | `false` | 输出每帧血量读数 |

### `bridge`

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `host` | `127.0.0.1` | **只能绑定本机回环地址**，避免被局域网访问 |
| `port` | `8891` | 视觉模块连接的事件端口 |
| `path` | `/events` | 事件路径 |
| `token` | `null` | 可选本地共享令牌；设置后视觉模块和 `/panic` 都必须携带 `X-Bridge-Token` |
| `timeout_s` | `1.5` | 视觉模块发送超时 |
| `retries` | `1` | 发送失败重试次数 |
| `queue_size` | `100` | 视觉模块发送队列长度 |

### `dghub`

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `backend` | `native` | `native`（dghub.top 原生 DGHub）或 `gamehub`（hyperzlib Game Hub） |
| `base_url` | `http://127.0.0.1:8000` | DGHub 地址；`native` 用 8000/8001（自动探测），`gamehub` 通常用 8920 |
| `client_id` | `REPLACE_ME` | 仅 `gamehub` 使用；`native` 后端不使用 clientId |
| `native.plugin_id` | `strinova_dghub` | 原生 DGHub 远程插件 ID，必须匹配 `^[a-z][a-z0-9_-]{1,31}$` |
| `native.plugin_name` | `Strinova DGHub` | 原生 DGHub 插件显示名 |
| `native.plugin_version` | `0.1.0` | 原生 DGHub 插件版本 |
| `native.preset` | `CS2-受伤` | 原生 DGHub 触发的波形预设名，必须存在于 DGHub |
| `native.channel` | `a` | 原生 DGHub 触发通道：`a` / `b` / `both` |
| `native.label` | `Strinova HP` | 原生 DGHub 事件标签 |
| `mode` | `fire` | `fire` 或 `strength` |
| `strength_per_percent` | `2.0` | 每扣 1% 血对应的强度 |
| `min_strength` | `1` | 单次强度下限 |
| `max_strength` | `100` | 单次/基础上限；当前与 DGHub A/B 最大强度一致 |
| `max_delta_percent` | `50.0` | 单次事件最多按 50% 掉血换算；50% 及以上可达 `max_strength=100` |
| `fire_duration_ms` | `800` | 一次性开火时长 |
| `fire_override` | `true` | 仅 `gamehub` 使用：新开火覆盖计时 |
| `pulse_id` | `null` | 仅 `gamehub` 使用：指定波形 ID；`native` 用 `native.preset` |
| `heal_reduces` | `true` | `strength` 模式下回血是否降低强度 |
| `dry_run` | `false` | 桥接器干跑开关；也可用 `--dry-run` 临时覆盖 |
| `reset_strength_on_start` | `true` | 启动时把基础强度归零 |
| `reset_strength_on_exit` | `true` | 退出时把基础强度归零 |
| `reset_on_session_end` | `true` | 视觉模块退出时归零 |
| `zero_random_strength` | `true` | 仅 `gamehub` 使用：启动时将随机强度归零 |

### `safety`

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `hard_max_strength` | `100` | `max_strength` 的硬上限，配置超过它会启动失败 |
| `hard_max_fire_duration_ms` | `5000` | `fire_duration_ms` 的硬上限 |
| `max_events_per_minute` | `60` | 桥接器每分钟最多执行的动作数，超出会跳过并记录 |

### `logging`

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `level` | `INFO` | 日志级别 |
| `file` | `logs/strinova_dghub.log` | 滚动日志文件；实际运行时按进程追加后缀；设为 `null` 可关闭文件日志 |

## 事件协议

视觉模块向桥接器发送：

```json
{
  "version": 1,
  "id": "唯一事件ID",
  "type": "hp_drop",
  "hp_ratio": 0.85,
  "prev_ratio": 0.90,
  "delta": -0.05,
  "ts": 1760000000.0
}
```

- `hp_drop`：`delta` 必须为负；
- `hp_restore`：`delta` 必须为正；
- `session_end`：不需要 `delta`，用于让桥接器归零强度；
- `id` 用于桥接器去重；视觉模块开启 `retries` 时，重复事件不会重复电击。

桥接器端点：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/events`（可配置） | 接收事件；配置了 token 时需带 `X-Bridge-Token` |
| `GET` | `/health` | 返回桥接器状态、模式和 DGHub 连接信息 |
| `POST` | `/panic` | 暂停桥接器并尽力归零强度；重启桥接器才能恢复 |

## 安全机制清单

- 桥接器只绑定 `127.0.0.1`，配置校验拒绝非回环地址。
- 事件请求体大小上限、字段类型/范围校验、正负号校验。
- 事件 ID 去重，视觉模块重试不会重复电击。
- 每分钟动作次数限制。
- 强度/开火时长有配置上限和硬上限双重约束。
- 前台窗口检查 + 截图亮度检查，避免把桌面或其他窗口误认成血条。
- 中值滤波、最小变化阈值、事件冷却、重生/回合重置保护。
- `--dry-run` 可完整验证链路而不驱动设备。
- 启动/退出/视觉模块结束/紧急停止时归零基础强度。

## 常见问题

**`python` 没有输出或没有安装依赖**

Windows 应用商店的 `python.exe` 可能只是占位程序（常见表现为退出码 9009）。直接使用 `.\.venv\Scripts\python.exe`，例如：

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe dghub.py --check
```

不要使用 Git Bash 风格的 `/d/strinova_dghub/...` 路径，也不要在同一个命令里写两次 `-m`。

**视觉模块一直提示“前台窗口不是游戏”**

把游戏窗口标题加入 `vision.window_titles`。可以在运行游戏时切到其他窗口前观察标题栏；本项按子串匹配，不需要完整标题。也可以先临时加 `--ignore-foreground` 验证画面。

**`vision.py --once` 总是 0 或 1**

先重新运行 `calibrate.py`。本项目默认跟踪左下角**白色生命条**，不是上方紫色护甲条；常见原因：框选区域还是旧坐标、框选包含护甲条/数字、颜色容差过宽或过窄、截图区域对应到了桌面而不是游戏。检查 `hp_ratio` 和终端里的 `mean_brightness`。

**分辨率或 HUD 缩放变化后失灵**

重新标定。程序已调用 Windows DPI 感知接口，坐标使用物理像素；若修改了显示器缩放或游戏 HUD 缩放，`region` 仍需重新框选。

**桥接器日志显示 JSON 错误或 401**

确认视觉模块与桥接器使用同一个配置文件；`bridge.token` 一致。若使用不同配置文件，可用各自的 `--config` 同时指定。

**桥接器无法连接 DGHub**

先运行 `.\.venv\Scripts\python.exe dghub.py --check`：

- `native`：确认 DGHub 原生程序已启动、设备 `connected=true`。原生 API 端口可能是 8000 或 8001，桥接器会自动探测；也可以把 `dghub.base_url` 指向实际端口。桥接器连不上时查看日志中的 `DGHub 原生插件连接失败`；DGHub 重启或切换端口后会自动重连。`/health` 中应能看到 `backend: "native"`、`plugin_id` 和 `reachable: true`。
- `gamehub`：确认 DGHub 已启动、`client_id` 是当前游戏连接的 ID、`base_url` 端口正确。

DGHub 不可达时桥接器仍会启动，但事件会返回 502。

**原生 DGHub 需要 clientId 吗？**

不需要。原生 DGHub 没有 `/api/v2/game/{clientId}` 这套接口；它使用插件会话 token + WebSocket。项目会自动获取 token 并以 `dghub.native.plugin_id` 连接，`dghub.client_id` 只对 `gamehub` 后端有效。

**桥接器打印了触发，但设备没有输出**

- `native`：检查 `preset_exists` 是否为 `true`、`native.channel` 是否与实际电极通道一致（默认 `a`）、DGHub 是否 `connected=true`，以及是否被 `safety` 限流。原生 DGHub 由插件 `trigger` 直接触发，不需要先点“启动输出”。
- `gamehub`：检查是否选择了波形、`pulse_id` 是否正确、是否点击了 DGHub 的“启动输出”、强度上限是否为 0，以及是否被 `safety` 限流。

**`strength` 模式回血不降低强度**

检查 `heal_reduces` 是否为 `true`；如果基础强度本来已是 0，自然无法再减。`fire` 模式不处理回血。

**端口被占用**

修改 `bridge.port` 与对应的防火墙/快捷方式；视觉模块会自动读取同一个 `config.json`。原生 DGHub 的 API 端口为 8000 或 8001，桥接器会自动探测；Game Hub 默认端口 8920，若其 `config.yaml` 端口不同则修改 `dghub.base_url`。

**日志在哪里**

默认写入 `logs/strinova_dghub-vision.log` 和 `logs/strinova_dghub-bridge.log`，同时输出到控制台。可以用 `--debug` 增加调试输出。

## 运行测试

测试不连接真实 DGHub，也不截取屏幕：

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -t . -v
```

## 已知限制

- 只识别一个血条区域；若游戏有护盾、额外生命值或多段血条，需要自行扩展识别逻辑。
- 颜色阈值是静态配置，不同 HUD 主题、血条皮肤或画质设置可能需要重新标定。
- 前台窗口标题匹配基于关键字；如果游戏标题变化，需要更新 `window_titles`。
- 依赖 Windows 截图与 DGHub 本地 API；DGHub 没有文档化的“取消一次性开火”接口，紧急停止时仍需配合 DGHub 界面或设备电源。
- 若视觉模块被强制杀死而来不及发送 `session_end`，`strength` 模式下可能残留基础强度；请按 Ctrl+C 停止桥接器或调用 `/panic` 归零。
- 原生 DGHub 的插件层强度是设备最大强度的百分比，设备最大强度、其他插件层和 B 通道倍数由 DGHub 侧决定；如需绝对可控，请在 DGHub 侧设置更低的 A/B 最大强度，并确认没有其他插件处于启用状态。
- Game Hub 的 B 通道倍数、强度变化间隔等设置不在本项目控制范围内；如需绝对可控，请在 DGHub 侧设置更低的强度上限，或关闭这些增强项。
- 游戏反作弊与用户协议限制请自行确认；本项目只截屏，不读写游戏内存、不注入游戏进程。
