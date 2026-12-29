"""项目配置的默认值、加载、校验与日志初始化。

本模块是全项目的配置入口：
1. DEFAULT_CONFIG 保存开箱即用的默认值；
2. load_config() 把默认值和 config.json 做深度合并；
3. validate_config() 在启动前拒绝危险或非法的配置；
4. setup_logging() 为各进程创建控制台和文件日志。

配置分为五段：
- vision：截屏区域、HSV 颜色、采样频率与血量状态机参数；
- bridge：vision 与 dghub 之间的本地 HTTP 参数；
- dghub：到 DGHub 的连接、惩罚模式和强度换算；
- safety：硬上限与限流，防止误配置导致过高输出；
- logging：日志级别与轮转文件。
"""

from __future__ import annotations

import copy
import json
import logging
import logging.handlers
import re
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.json"

# 默认配置。运行时的最终配置 = 这里的默认值 + config.json 中覆盖的字段。
# 注意：vision.region、vision.hsv_lower、vision.hsv_upper 只是示例值，
# 首次使用必须运行 calibrate.py 按实际游戏画面标定。
DEFAULT_CONFIG: dict[str, Any] = {
    # 视觉识别：截屏区域、HSV 颜色、采样频率与状态机参数。
    "vision": {
        "region": {"left": 108, "top": 1018, "width": 240, "height": 18},
        "all_screens": True,
        # 默认按 1920x1080 下《卡拉彼丘》左下角白色生命条标定。
        # 紫色护甲条在更上方，不包含在本区域内。
        "hsv_lower": [0, 0, 200],
        "hsv_upper": [179, 40, 255],
        "min_column_fill": 0.3,
        "min_mean_brightness": 8.0,
        "sample_interval_s": 0.05,
        "smoothing_frames": 3,
        "min_delta": 0.01,
        "event_cooldown_s": 0.25,
        "death_threshold": 0.02,
        "respawn_jump": 0.30,
        "reset_after_invalid_s": 1.5,
        "require_foreground": True,
        "window_titles": ["Strinova", "卡拉彼丘", "卡拉比丘"],
        "debug": False,
    },
    # 本地事件桥接器：vision 通过这里的地址向 dghub 发送事件。
    "bridge": {
        "host": "127.0.0.1",
        "port": 8891,
        "path": "/events",
        "token": None,
        "timeout_s": 1.5,
        "retries": 1,
        "queue_size": 100,
    },
    # 到 DGHub 的连接与电击换算。
    "dghub": {
        # native：dghub.top 的原生 DGHub 2.x（插件 token + WebSocket trigger）
        # gamehub：hyperzlib/DG-Lab-Coyote-Game-Hub（/api/v2/game/{clientId}）
        "backend": "native",
        "base_url": "http://127.0.0.1:8000",
        # 仅 gamehub 后端使用；native 后端用 native.plugin_id 作为身份。
        "client_id": "REPLACE_ME",
        # native 后端的远程插件身份与触发参数。
        "native": {
            "plugin_id": "strinova_dghub",
            "plugin_name": "Strinova DGHub",
            "plugin_version": "0.1.0",
            "preset": "CS2-受伤",
            "channel": "a",
            "label": "Strinova HP",
        },
        "mode": "fire",
        "strength_per_percent": 2.0,
        "min_strength": 1,
        "max_strength": 100,
        "max_delta_percent": 50.0,
        "fire_duration_ms": 800,
        "fire_override": True,
        "pulse_id": None,
        "heal_reduces": True,
        "dry_run": False,
        "reset_strength_on_start": True,
        "reset_strength_on_exit": True,
        "reset_on_session_end": True,
        "zero_random_strength": True,
    },
    # 安全硬上限：dghub 段的配置不能超过这里的值。
    "safety": {
        "hard_max_strength": 100,
        "hard_max_fire_duration_ms": 5000,
        "max_events_per_minute": 60,
    },
    # 日志：实际运行时会在文件名后追加 -vision / -bridge 等角色后缀。
    "logging": {
        "level": "INFO",
        "file": "logs/strinova_dghub.log",
    },
}


class ConfigError(ValueError):
    """配置文件不合法。"""


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """递归合并字典，override 中的值覆盖 base。"""
    result = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ConfigError(message)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _require_float(section: dict[str, Any], name: str, path: str) -> float:
    value = section.get(name)
    _require(_is_number(value), f"{path}.{name} 必须是数字")
    return float(value)


def _require_bool(section: dict[str, Any], name: str, path: str) -> bool:
    value = section.get(name)
    _require(isinstance(value, bool), f"{path}.{name} 必须是 true/false")
    return value


def validate_config(cfg: dict[str, Any]) -> None:
    """启动前强校验配置。

    这里不仅检查类型，还检查会导致危险输出的组合，例如：
    - max_strength 超过 safety.hard_max_strength；
    - fire_duration_ms 超过硬上限；
    - bridge.host 不是本机回环地址；
    - HSV 值超出 OpenCV 的范围。
    """
    _require(isinstance(cfg, dict), "配置顶层必须是 JSON 对象")
    # 先保证五个配置段都存在，后面的校验就有明确的目标字段。
    for section_name in ("vision", "bridge", "dghub", "safety", "logging"):
        _require(
            isinstance(cfg.get(section_name), dict),
            f"缺少配置段：{section_name}",
        )

    # ---------------- vision：截屏与识别参数 ----------------
    vision = cfg["vision"]
    region = vision.get("region")
    _require(isinstance(region, dict), "vision.region 必须是对象")
    for key in ("left", "top", "width", "height"):
        _require(_is_int(region.get(key)), f"vision.region.{key} 必须是整数")
    _require(region["width"] > 0 and region["height"] > 0, "vision.region 的宽高必须大于 0")
    _require_bool(vision, "all_screens", "vision")

    for color_name in ("hsv_lower", "hsv_upper"):
        color = vision.get(color_name)
        _require(
            isinstance(color, list)
            and len(color) == 3
            and all(_is_int(component) for component in color),
            f"vision.{color_name} 必须是 3 个整数",
        )
        _require(
            0 <= color[0] <= 179 and all(0 <= component <= 255 for component in color[1:]),
            f"vision.{color_name} 的 H 必须在 0~179，S/V 必须在 0~255",
        )

    min_column_fill = _require_float(vision, "min_column_fill", "vision")
    _require(0 < min_column_fill <= 1, "vision.min_column_fill 必须在 (0, 1]")
    min_brightness = _require_float(vision, "min_mean_brightness", "vision")
    _require(0 <= min_brightness <= 255, "vision.min_mean_brightness 必须在 0~255")
    _require(
        _require_float(vision, "sample_interval_s", "vision") > 0,
        "vision.sample_interval_s 必须大于 0",
    )
    _require(
        _is_int(vision.get("smoothing_frames")) and vision["smoothing_frames"] >= 1,
        "vision.smoothing_frames 必须是 >=1 的整数",
    )
    _require(
        0 < _require_float(vision, "min_delta", "vision") <= 1,
        "vision.min_delta 必须在 (0, 1]",
    )
    _require(
        _require_float(vision, "event_cooldown_s", "vision") >= 0,
        "vision.event_cooldown_s 不能为负",
    )
    _require(
        0 <= _require_float(vision, "death_threshold", "vision") <= 1,
        "vision.death_threshold 必须在 0~1",
    )
    _require(
        0 <= _require_float(vision, "respawn_jump", "vision") <= 1,
        "vision.respawn_jump 必须在 0~1",
    )
    _require(
        _require_float(vision, "reset_after_invalid_s", "vision") > 0,
        "vision.reset_after_invalid_s 必须大于 0",
    )
    require_foreground = _require_bool(vision, "require_foreground", "vision")
    titles = vision.get("window_titles")
    _require(
        isinstance(titles, list) and all(isinstance(item, str) for item in titles),
        "vision.window_titles 必须是字符串数组",
    )
    if require_foreground:
        _require(len(titles) > 0, "vision.require_foreground 为 true 时 window_titles 不能为空")
    _require_bool(vision, "debug", "vision")

    # ---------------- bridge：本地 HTTP 监听参数 ----------------
    bridge = cfg["bridge"]
    # 只允许回环地址，避免事件端点暴露到局域网。
    _require(
        bridge.get("host") in ("127.0.0.1", "localhost"),
        "bridge.host 只能绑定本机回环地址（127.0.0.1 / localhost）",
    )
    _require(
        _is_int(bridge.get("port")) and 1 <= bridge["port"] <= 65535,
        "bridge.port 必须是 1~65535 的整数",
    )
    path = bridge.get("path")
    _require(
        isinstance(path, str) and path.startswith("/") and len(path) > 1,
        "bridge.path 必须以 / 开头",
    )
    _require(path not in ("/health", "/panic"), "bridge.path 不能占用保留路径 /health 或 /panic")
    token = bridge.get("token")
    _require(token is None or isinstance(token, str), "bridge.token 必须是字符串或 null")
    _require(_require_float(bridge, "timeout_s", "bridge") > 0, "bridge.timeout_s 必须大于 0")
    _require(
        _is_int(bridge.get("retries")) and 0 <= bridge["retries"] <= 5,
        "bridge.retries 必须是 0~5 的整数",
    )
    _require(
        _is_int(bridge.get("queue_size")) and bridge["queue_size"] >= 1,
        "bridge.queue_size 必须是 >=1 的整数",
    )

    # ---------------- dghub：连接 DGHub 与惩罚模式 ----------------
    dghub = cfg["dghub"]
    base_url = dghub.get("base_url")
    _require(
        isinstance(base_url, str) and base_url.startswith(("http://", "https://")),
        "dghub.base_url 必须是 http(s) 地址",
    )
    _require(
        isinstance(dghub.get("client_id"), str) and bool(dghub["client_id"].strip()),
        "dghub.client_id 不能为空",
    )
    _require(
        dghub.get("backend") in ("native", "gamehub"),
        "dghub.backend 只能是 native 或 gamehub",
    )
    native = dghub.get("native")
    _require(isinstance(native, dict), "dghub.native 必须是对象")
    _require(
        isinstance(native.get("plugin_id"), str)
        and re.fullmatch(r"[a-z][a-z0-9_-]{1,31}", native["plugin_id"]) is not None,
        "dghub.native.plugin_id 必须匹配 ^[a-z][a-z0-9_-]{1,31}$",
    )
    for field in ("plugin_name", "plugin_version", "preset", "label"):
        _require(
            isinstance(native.get(field), str) and bool(native[field].strip()),
            f"dghub.native.{field} 必须是非空字符串",
        )
    _require(
        native.get("channel") in ("a", "b", "both"),
        "dghub.native.channel 只能是 a、b 或 both",
    )
    _require(dghub.get("mode") in ("fire", "strength"), "dghub.mode 只能是 fire 或 strength")
    _require(
        _require_float(dghub, "strength_per_percent", "dghub") > 0,
        "dghub.strength_per_percent 必须大于 0",
    )
    _require(
        _is_number(dghub.get("min_strength")) and dghub["min_strength"] >= 0,
        "dghub.min_strength 必须 >=0",
    )
    max_strength = _require_float(dghub, "max_strength", "dghub")
    _require(max_strength >= float(dghub["min_strength"]), "dghub.max_strength 不能小于 min_strength")
    max_delta = _require_float(dghub, "max_delta_percent", "dghub")
    _require(0 < max_delta <= 100, "dghub.max_delta_percent 必须在 (0, 100]")
    _require(
        _is_int(dghub.get("fire_duration_ms")) and dghub["fire_duration_ms"] > 0,
        "dghub.fire_duration_ms 必须是正整数",
    )
    for name in (
        "fire_override",
        "heal_reduces",
        "dry_run",
        "reset_strength_on_start",
        "reset_strength_on_exit",
        "reset_on_session_end",
        "zero_random_strength",
    ):
        _require_bool(dghub, name, "dghub")
    pulse_id = dghub.get("pulse_id")
    _require(
        pulse_id is None or (isinstance(pulse_id, str) and bool(pulse_id.strip())),
        "dghub.pulse_id 必须是非空字符串或 null",
    )

    # ---------------- safety：不能被 dghub 段突破的硬上限 ----------------
    safety = cfg["safety"]
    hard_max_strength = _require_float(safety, "hard_max_strength", "safety")
    _require(0 < hard_max_strength <= 200, "safety.hard_max_strength 必须在 (0, 200]")
    hard_max_duration = _require_float(safety, "hard_max_fire_duration_ms", "safety")
    _require(
        0 < hard_max_duration <= 30000,
        "safety.hard_max_fire_duration_ms 必须在 (0, 30000]",
    )
    _require(
        _is_int(safety.get("max_events_per_minute")) and safety["max_events_per_minute"] >= 1,
        "safety.max_events_per_minute 必须是 >=1 的整数",
    )
    _require(
        max_strength <= hard_max_strength,
        "dghub.max_strength 不能超过 safety.hard_max_strength",
    )
    _require(
        dghub["fire_duration_ms"] <= hard_max_duration,
        "dghub.fire_duration_ms 不能超过 safety.hard_max_fire_duration_ms",
    )

    # ---------------- logging ----------------
    logging_cfg = cfg["logging"]
    level = logging_cfg.get("level")
    _require(
        isinstance(level, str) and level.upper() in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"),
        "logging.level 必须是 DEBUG/INFO/WARNING/ERROR/CRITICAL",
    )
    log_file = logging_cfg.get("file")
    _require(log_file is None or isinstance(log_file, str), "logging.file 必须是字符串或 null")


def load_config(path: str | Path | None = None) -> dict[str, Any]:
    """读取并校验配置；未写的字段使用默认值。"""
    config_path = Path(path) if path else DEFAULT_CONFIG_PATH
    _require(config_path.exists(), f"找不到配置文件：{config_path}")
    try:
        # config.json 允许只写想修改的字段，其余字段由 deep_merge 补齐。
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"读取配置失败：{exc}") from exc
    _require(isinstance(raw, dict), "配置文件顶层必须是 JSON 对象")
    cfg = deep_merge(DEFAULT_CONFIG, raw)
    validate_config(cfg)
    return cfg


def save_config(path: str | Path, cfg: dict[str, Any]) -> None:
    """校验后写回配置文件（主要供 calibrate.py 保存标定结果）。"""
    # 写回前再校验一次，避免把非法配置带到下一次启动。
    validate_config(cfg)
    config_path = Path(path)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def setup_logging(cfg: dict[str, Any], role: str | None = None) -> None:
    """同时输出到控制台和滚动日志文件。

    role 非空时会在文件名后追加进程角色（如 strinova_dghub-vision.log），
    避免 vision 与 dghub 两个进程同时轮转同一个日志文件。
    """
    level = getattr(logging, cfg["logging"]["level"].upper())
    root = logging.getLogger()
    root.setLevel(level)
    root.handlers.clear()

    # 每条日志带时间、级别和 logger 名称（vision / bridge / calibrate）。
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    console = logging.StreamHandler(sys.stderr)
    console.setLevel(level)
    console.setFormatter(formatter)
    root.addHandler(console)

    log_file = cfg["logging"].get("file")
    if log_file:
        log_path = Path(log_file)
        if not log_path.is_absolute():
            log_path = PROJECT_ROOT / log_path
        if role:
            log_path = log_path.with_name(f"{log_path.stem}-{role}{log_path.suffix}")
        log_path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            log_path,
            maxBytes=5 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        file_handler.setLevel(level)
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)
