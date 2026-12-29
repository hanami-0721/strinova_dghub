"""本地事件桥接器：接收视觉模块事件，调用 DGHub v2 HTTP API 控制电击。

这是 vision.py 与 DGHub 之间的唯一通道，职责分三层：

1. HTTP 层（BridgeRequestHandler）：
   提供 /events、/health、/panic，解析并校验请求体。

2. 控制层（BridgeController）：
   事件去重、每分钟限流、fire/strength 模式换算、强度上限、暂停状态。

3. 设备层（DGHubClient）：
   封装 DGHub v2 API：读取状态、设置强度、设置波形、一次性开火。

所有电击动作都必须先经过控制层，视觉模块无法直接访问设备。
"""

from __future__ import annotations

import argparse
import hmac
import json
import logging
import math
import threading
import time
from collections import OrderedDict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import quote, urlparse

import requests

from config import ConfigError, load_config, setup_logging

LOG = logging.getLogger("bridge")

PLACEHOLDER_CLIENT_IDS = {"", "REPLACE_ME", "你的_clientId", "your_clientId"}
MAX_REQUEST_BYTES = 64 * 1024


class DGHubError(RuntimeError):
    """与 DGHub 通信或 DGHub 返回错误。"""


class DGHubClient:
    """DGHub v2 插件接口的薄封装。

    每个实例对应一个游戏连接（clientId）。URL 前缀固定为：
        {base_url}/api/v2/game/{client_id}
    具体接口见各方法及 DGHub 的 /api/docs。
    """

    def __init__(self, base_url: str, client_id: str, timeout: float = 2.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.client_id = client_id
        self.timeout = float(timeout)
        self._session = requests.Session()
        self._session.headers.update({"Accept": "application/json"})

    def close(self) -> None:
        # 进程退出前释放连接池。
        self._session.close()

    def _url(self, suffix: str) -> str:
        # clientId 可能是 UUID 或其他字符，统一做 URL 编码，避免路径注入/解析错误。
        return f"{self.base_url}/api/v2/game/{quote(self.client_id, safe='')}{suffix}"

    def _request(
        self,
        method: str,
        suffix: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = self._url(suffix)
        # 网络层错误（连接拒绝、超时等）统一转换成 DGHubError，
        # 让上层只处理一种异常类型。
        try:
            response = self._session.request(
                method,
                url,
                json=payload,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise DGHubError(f"无法连接 DGHub（{url}）: {exc}") from exc

        # DGHub 的业务错误通常仍是 HTTP 200 + JSON 中的 status=0，
        # 所以不能只看 HTTP 状态码。
        try:
            data = response.json()
        except ValueError as exc:
            raise DGHubError(
                f"DGHub 返回非 JSON（HTTP {response.status_code}）: {response.text[:200]}"
            ) from exc

        if not isinstance(data, dict):
            raise DGHubError(f"DGHub 返回了意外的 JSON 类型：{type(data).__name__}")

        # 先处理 HTTP 4xx/5xx，再处理业务 status=0。
        if response.status_code >= 400:
            raise DGHubError(
                f"DGHub HTTP {response.status_code}: {data.get('message') or data.get('code') or response.text[:200]}"
            )
        if data.get("status") == 0:
            raise DGHubError(
                f"DGHub 错误 {data.get('code') or ''}: {data.get('message') or '未知错误'}"
            )
        return data

    # ---- 状态查询（只读） ----

    def get_game(self) -> dict[str, Any]:
        """获取游戏连接信息：strengthConfig、clientStrength、currentPulseId 等。"""
        return self._request("GET", "")

    def get_strength_config(self) -> dict[str, Any]:
        """获取当前基础强度/随机强度配置。"""
        data = self._request("GET", "/strength")
        strength_config = data.get("strengthConfig")
        if not isinstance(strength_config, dict):
            raise DGHubError("DGHub 未返回 strengthConfig")
        return strength_config

    # ---- 强度控制 ----

    def set_strength(
        self,
        *,
        add: float | None = None,
        sub: float | None = None,
        set_value: float | None = None,
    ) -> dict[str, Any]:
        # DGHub 的请求体形如 {"strength": {"add": 1}}；add/sub/set 三选一。
        body: dict[str, float] = {}
        if add is not None:
            body["add"] = round(float(add), 3)
        if sub is not None:
            body["sub"] = round(float(sub), 3)
        if set_value is not None:
            body["set"] = round(float(set_value), 3)
        if not body:
            raise ValueError("至少需要 add/sub/set 之一")
        # DGHub 服务端会做范围限制，但我们仍然只发自己算好的数值。
        return self._request("POST", "/strength", {"strength": body})

    def set_random_strength(self, value: float) -> dict[str, Any]:
        return self._request("POST", "/strength", {"randomStrength": {"set": round(float(value), 3)}})

    def reset_strength(self) -> dict[str, Any]:
        return self.set_strength(set_value=0)

    # ---- 波形控制 ----

    def set_pulse(self, pulse_id: str | list[str]) -> dict[str, Any]:
        # pulseId 可以是单个 ID，也可以是按顺序播放的 ID 列表。
        return self._request("POST", "/pulse", {"pulseId": pulse_id})

    def get_pulse(self) -> dict[str, Any]:
        return self._request("GET", "/pulse")

    def get_pulse_list(self) -> dict[str, Any]:
        return self._request("GET", "/pulse_list")

    # ---- 一次性开火 ----

    def fire(
        self,
        strength: float,
        time_ms: int,
        override: bool = False,
        pulse_id: str | None = None,
    ) -> dict[str, Any]:
        # override=True：重复触发时重置计时；False：叠加持续时间。
        # 为保证单次持续时间有界，项目默认使用 override=True。
        body: dict[str, Any] = {
            "strength": round(float(strength), 3),
            "time": int(time_ms),
            "override": bool(override),
        }
        if pulse_id:
            body["pulseId"] = pulse_id
        return self._request("POST", "/action/fire", body)


def is_placeholder_client_id(client_id: str) -> bool:
    return client_id.strip() in PLACEHOLDER_CLIENT_IDS


def validate_event_payload(payload: Any) -> dict[str, Any]:
    """校验视觉模块发来的事件，返回规范化后的事件。"""
    if not isinstance(payload, dict):
        raise ValueError("事件必须是 JSON 对象")
    event_type = payload.get("type")
    if event_type not in ("hp_drop", "hp_restore", "session_end"):
        raise ValueError("type 必须是 hp_drop、hp_restore 或 session_end")
    if payload.get("version", 1) != 1:
        raise ValueError("不支持的协议版本")

    event: dict[str, Any] = {"type": event_type}

    # hp_drop / hp_restore 必须带 delta，并且符号要和类型一致。
    if event_type != "session_end":
        delta = payload.get("delta")
        if (
            not isinstance(delta, (int, float))
            or isinstance(delta, bool)
            or not math.isfinite(float(delta))
            or float(delta) == 0
        ):
            raise ValueError("delta 必须是非零有限数字")
        delta = float(delta)
        if event_type == "hp_drop" and delta >= 0:
            raise ValueError("hp_drop 的 delta 必须为负数")
        if event_type == "hp_restore" and delta <= 0:
            raise ValueError("hp_restore 的 delta 必须为正数")
        if abs(delta) > 1:
            raise ValueError("delta 的绝对值不能超过 1")
        event["delta"] = delta
        # hp_ratio / prev_ratio 是可选的展示字段，如果提供就必须在 0~1。
        for key in ("hp_ratio", "prev_ratio"):
            if key in payload:
                value = payload[key]
                if (
                    not isinstance(value, (int, float))
                    or isinstance(value, bool)
                    or not math.isfinite(float(value))
                    or not 0 <= float(value) <= 1
                ):
                    raise ValueError(f"{key} 必须在 0~1")
                event[key] = float(value)

    # id 用于去重；长度限制不仅防止异常输入，也限制去重缓存的键大小。
    event_id = payload.get("id")
    if event_id is not None:
        if not isinstance(event_id, str) or not event_id or len(event_id) > 128:
            raise ValueError("id 必须是非空字符串（最长 128 字符）")
        event["id"] = event_id

    # ts 只用于日志/调试显示，不参与控制逻辑。
    ts = payload.get("ts")
    if ts is not None:
        if (
            not isinstance(ts, (int, float))
            or isinstance(ts, bool)
            or not math.isfinite(float(ts))
        ):
            raise ValueError("ts 必须是有限数字")
        event["ts"] = float(ts)
    return event


def _half_up(value: float) -> int:
    # Python 内置 round() 使用银行家舍入（2.5 -> 2），这里改成常见的四舍五入，
    # 让“5% 扣血 × 2 = 10”等换算结果更符合直觉。
    return int(math.floor(value + 0.5))


class BridgeController:
    """把血量变化换算为电击动作，并维护去重、限流与暂停。"""

    def __init__(
        self,
        config: dict[str, Any],
        client: DGHubClient | None = None,
        *,
        dry_run: bool = False,
        clock=time.monotonic,
    ) -> None:
        self.bridge_cfg = config["bridge"]
        self.dghub_cfg = config["dghub"]
        self.safety = config["safety"]
        self.backend = self.dghub_cfg.get("backend", "gamehub")
        self._client = client
        self.dry_run = bool(dry_run or self.dghub_cfg["dry_run"])
        self._clock = clock
        self._lock = threading.RLock()
        self._token = self.bridge_cfg.get("token")

        # paused 是“锁存”的紧急停止：置为 True 后只能重启进程恢复。
        self.paused = False
        # OrderedDict 同时作为“最近事件 ID 缓存”和“淘汰顺序”：
        # 超过上限时淘汰最旧的 ID，避免内存无限增长。
        self._recent_ids: OrderedDict[str, None] = OrderedDict()
        self._recent_limit = 2048
        # 最近 60 秒内已执行动作的时间戳，用于每分钟限流。
        self._event_times: deque[float] = deque()
        # 仅用于 /health 与调试展示。
        self._last_event: dict[str, Any] | None = None
        self._total_events = 0

    def verify_token(self, provided: str | None) -> bool:
        if not self._token:
            return True
        if provided is None:
            return False
        # compare_digest 是常量时间比较，避免通过响应时间推测 token。
        return hmac.compare_digest(provided, self._token)

    def _remember(self, event_id: str) -> None:
        self._recent_ids[event_id] = None
        self._recent_ids.move_to_end(event_id)
        while len(self._recent_ids) > self._recent_limit:
            self._recent_ids.popitem(last=False)

    def _prune_event_times(self, now: float) -> None:
        while self._event_times and now - self._event_times[0] >= 60.0:
            self._event_times.popleft()

    def _record_result(self, event_type: str, result: dict[str, Any]) -> dict[str, Any]:
        self._last_event = {
            "type": event_type,
            "ts": time.time(),
            **result,
        }
        return result

    def handle_event(self, event: dict[str, Any]) -> dict[str, Any]:
        # 所有事件串行处理：同一时刻最多只有一个 DGHub 动作在执行。
        with self._lock:
            # 1) 暂停状态：直接拒绝，不再触碰设备。
            if self.paused:
                return self._record_result(event["type"], {
                    "ok": True,
                    "applied": False,
                    "skipped": "paused",
                })

            # 2) 幂等去重：同一个事件 ID 只执行一次。
            event_id = event.get("id")
            if event_id:
                if event_id in self._recent_ids:
                    self._recent_ids.move_to_end(event_id)
                    return self._record_result(event["type"], {
                        "ok": True,
                        "applied": False,
                        "duplicate": True,
                    })
                # 先记 ID 再执行动作：宁可少电一次，也避免重试造成重复电击。
                self._remember(event_id)

            # 3) session_end 不需要换算，只做一次归零。
            event_type = event["type"]
            if event_type == "session_end":
                result = self._reset_strength("session_end", force=False)
                return self._record_result(event_type, result)

            # 4) 限流：最近 60 秒内实际执行的动作数不能超过配置值。
            now = self._clock()
            self._prune_event_times(now)
            if len(self._event_times) >= int(self.safety["max_events_per_minute"]):
                return self._record_result(event_type, {
                    "ok": True,
                    "applied": False,
                    "skipped": "rate_limited",
                })

            # 5) 按事件类型换算并执行。这里用 abs(delta)，因为符号已经由
            #    validate_event_payload() 校验过，类型本身表达方向。
            delta = float(event["delta"])
            try:
                if event_type == "hp_drop":
                    result = self._apply_drop(abs(delta))
                elif event_type == "hp_restore":
                    result = self._apply_restore(abs(delta))
                else:  # pragma: no cover - validate_event_payload 已拦截
                    raise ValueError(f"未知事件类型：{event_type}")
            except DGHubError:
                raise

            if result.get("applied"):
                self._event_times.append(now)
                self._total_events += 1
            return self._record_result(event_type, result)

    def _require_client(self) -> DGHubClient:
        if self._client is None:
            raise DGHubError("DGHub 客户端未初始化")
        return self._client

    def _current_base_strength(self) -> float:
        client = self._require_client()
        strength_config = client.get_strength_config()
        try:
            return float(strength_config.get("strength", 0.0))
        except (TypeError, ValueError) as exc:
            raise DGHubError(f"DGHub 返回的基础强度无效：{strength_config.get('strength')!r}") from exc

    def _target_strength(self, delta_abs: float) -> tuple[int, float]:
        # 换算公式：强度 = 百分比 × 每 1% 的强度，并受 max_delta_percent、
        # min_strength、max_strength 三层限制。返回 (整数强度, 参与换算的百分比)。
        dghub = self.dghub_cfg
        delta_percent = min(delta_abs * 100.0, float(dghub["max_delta_percent"]))
        raw = delta_percent * float(dghub["strength_per_percent"])
        clamped = max(float(dghub["min_strength"]), min(float(dghub["max_strength"]), raw))
        return _half_up(clamped), delta_percent

    def _apply_drop(self, delta_abs: float) -> dict[str, Any]:
        dghub = self.dghub_cfg
        strength, delta_percent = self._target_strength(delta_abs)
        base = {
            "ok": True,
            "applied": True,
            "delta_percent": round(delta_percent, 3),
            "strength": strength,
        }

        # fire 模式：按计算出的绝对强度做一次有时长的开火。
        if dghub["mode"] == "fire":
            payload = {
                "action": "fire",
                "strength": strength,
                "time_ms": int(dghub["fire_duration_ms"]),
                "override": bool(dghub["fire_override"]),
                "pulse_id": dghub.get("pulse_id"),
            }
            if self.dry_run:
                LOG.info("DRY-RUN 扣血 %.1f%% -> fire 强度 %d，%dms", delta_percent, strength, payload["time_ms"])
                base.update({"dry_run": True, **payload})
                return base
            client = self._require_client()
            client.fire(
                strength=payload["strength"],
                time_ms=payload["time_ms"],
                override=payload["override"],
                pulse_id=payload["pulse_id"],
            )
            LOG.info(
                "扣血 %.1f%% -> fire 强度 %d，%dms（波形=%s）",
                delta_percent,
                strength,
                payload["time_ms"],
                payload["pulse_id"] or "当前波形",
            )
            base.update(payload)
            return base

        # strength 模式：在 DGHub 当前基础强度上增加。
        # 先读取当前值，计算“离 max_strength 还有多少空间”，避免叠加超过上限。
        if self.dry_run:
            LOG.info("DRY-RUN 扣血 %.1f%% -> strength add %d", delta_percent, strength)
            base.update({"action": "strength_add", "dry_run": True})
            return base
        client = self._require_client()
        current = self._current_base_strength()
        room = float(dghub["max_strength"]) - current
        add = min(float(strength), max(0.0, room))
        add_value = _half_up(add)
        if add_value <= 0:
            LOG.warning("基础强度已达上限 %.1f，跳过本次增加", float(dghub["max_strength"]))
            return {
                "ok": True,
                "applied": False,
                "skipped": "max_strength_reached",
                "strength": strength,
                "current_strength": current,
            }
        client.set_strength(add=add_value)
        LOG.info(
            "扣血 %.1f%% -> strength add %d（当前基础强度 %.1f）",
            delta_percent,
            add_value,
            current,
        )
        base.update({
            "action": "strength_add",
            "strength": add_value,
            "requested_strength": strength,
            "current_strength": current,
        })
        return base

    def _apply_restore(self, delta_abs: float) -> dict[str, Any]:
        # 回血只在 strength 模式下有意义：一次性开火没有“降低强度”的概念。
        dghub = self.dghub_cfg
        if dghub["mode"] == "fire":
            return {
                "ok": True,
                "applied": False,
                "skipped": "heal_ignored_in_fire_mode",
            }
        if not dghub["heal_reduces"]:
            return {
                "ok": True,
                "applied": False,
                "skipped": "heal_reduces_disabled",
            }

        strength, delta_percent = self._target_strength(delta_abs)
        # 回血减少量同样按扣血的换算规则计算，但不能减掉比当前基础强度更多的值。
        if self.dry_run:
            LOG.info("DRY-RUN 回血 %.1f%% -> strength sub %d", delta_percent, strength)
            return {
                "ok": True,
                "applied": True,
                "action": "strength_sub",
                "dry_run": True,
                "delta_percent": round(delta_percent, 3),
                "strength": strength,
            }

        client = self._require_client()
        current = self._current_base_strength()
        sub = min(float(strength), max(0.0, current))
        sub_value = _half_up(sub)
        if sub_value <= 0:
            return {
                "ok": True,
                "applied": False,
                "skipped": "no_strength_to_reduce",
                "current_strength": current,
            }
        client.set_strength(sub=sub_value)
        LOG.info(
            "回血 %.1f%% -> strength sub %d（当前基础强度 %.1f）",
            delta_percent,
            sub_value,
            current,
        )
        return {
            "ok": True,
            "applied": True,
            "action": "strength_sub",
            "delta_percent": round(delta_percent, 3),
            "strength": sub_value,
            "requested_strength": strength,
            "current_strength": current,
        }

    def _reset_strength(self, reason: str, *, force: bool) -> dict[str, Any]:
        """把 DGHub 基础强度归零。

        reason:
        - session_end：视觉模块退出，受 reset_on_session_end 控制；
        - panic：紧急停止，force=True，忽略是否允许自动归零的配置。
        """
        dghub = self.dghub_cfg
        if reason == "session_end" and not dghub.get("reset_on_session_end"):
            return {"ok": True, "applied": False, "skipped": "reset_on_session_end_disabled"}
        if self.dry_run:
            return {"ok": True, "applied": False, "dry_run": True, "action": "reset_strength", "reason": reason}
        client = self._require_client()
        client.reset_strength()
        LOG.info("已将 DGHub 基础强度归零（%s）", reason)
        return {"ok": True, "applied": True, "action": "reset_strength", "reason": reason}

    def panic(self) -> dict[str, Any]:
        """紧急停止：停止处理事件，并尽力将基础强度归零。"""
        with self._lock:
            self.paused = True
            reset_ok = False
            error: str | None = None
            if self.dry_run:
                reset_ok = True
            else:
                try:
                    self._reset_strength("panic", force=True)
                    reset_ok = True
                except Exception as exc:  # 紧急停止不能因为设备不可达而抛错
                    error = str(exc)
                    LOG.error("紧急停止时归零强度失败: %s", exc)
            LOG.warning("收到紧急停止指令，桥接器已暂停事件处理")
            return {
                "ok": True,
                "paused": True,
                "reset_ok": reset_ok,
                "dry_run": self.dry_run,
                "error": error,
            }

    def shutdown(self) -> None:
        """桥接器被 Ctrl+C 或进程退出时调用，尽力把基础强度归零。"""
        with self._lock:
            self.paused = True
            if self.dry_run or self._client is None:
                return
            if not self.dghub_cfg.get("reset_strength_on_exit"):
                return
            try:
                self._client.reset_strength()
                LOG.info("桥接器退出，已将基础强度归零")
            except Exception as exc:
                LOG.error("桥接器退出时归零强度失败: %s", exc)

    def health(self) -> dict[str, Any]:
        """返回桥接器状态，并实时查询 DGHub 当前强度/波形。"""
        # 查询 DGHub 时也持有锁，避免和 handle_event() 并发使用同一个 Session。
        with self._lock:
            info: dict[str, Any] = {
                "ok": True,
                "paused": self.paused,
                "dry_run": self.dry_run,
                "backend": self.backend,
                "mode": self.dghub_cfg["mode"],
                "max_strength": self.dghub_cfg["max_strength"],
                "last_event": self._last_event,
                "total_events": self._total_events,
            }
            if self.dry_run or self._client is None:
                info["dghub"] = {
                    "reachable": False,
                    "reason": "dry_run" if self.dry_run else "no_client",
                }
                return info
            try:
                game = self._client.get_game()
                info["dghub"] = {
                    "reachable": True,
                    "client_id": getattr(self._client, "client_id", None),
                    "plugin_id": getattr(self._client, "plugin_id", None),
                    "client_strength": game.get("clientStrength"),
                    "strength_config": game.get("strengthConfig"),
                    "current_pulse_id": game.get("currentPulseId"),
                }
            except Exception as exc:
                info["dghub"] = {"reachable": False, "error": str(exc)}
            return info


def prepare_dghub(config: dict[str, Any], client: DGHubClient) -> dict[str, Any]:
    """启动时检查 DGHub 状态，并按配置归零随机强度/基础强度、设置波形。"""
    dghub = config["dghub"]
    # 先读取一次状态，确认 clientId 有效，同时拿到当前强度/波形信息。
    game = client.get_game()
    strength_config = game.get("strengthConfig") or {}
    current_pulse = game.get("currentPulseId")

    # 可选的启动清理：让每次测试从可预测的状态开始。
    if dghub["zero_random_strength"] and strength_config.get("randomStrength") not in (0, None):
        client.set_random_strength(0)
        LOG.info("已将 DGHub 随机强度归零，确保强度可控")

    if dghub["reset_strength_on_start"]:
        client.reset_strength()
        LOG.info("已将 DGHub 基础强度归零")

    # 如果配置了固定波形就在启动时选中；否则沿用 DGHub 当前波形。
    if dghub.get("pulse_id"):
        client.set_pulse(dghub["pulse_id"])
        LOG.info("已设置 DGHub 波形为 %s", dghub["pulse_id"])

    if not dghub.get("pulse_id") and not current_pulse:
        LOG.warning(
            "DGHub 当前没有播放波形；请先在 DGHub 中选择波形，"
            "或在 config.json 中设置 dghub.pulse_id，否则 fire 可能没有实际输出"
        )

    client_strength = game.get("clientStrength") or {}
    LOG.info(
        "DGHub 就绪：基础强度=%s 随机强度=%s 当前波形=%s 设备当前强度=%s 设备上限=%s",
        strength_config.get("strength"),
        strength_config.get("randomStrength"),
        current_pulse,
        client_strength.get("strength"),
        client_strength.get("limit"),
    )
    return {
        "game": game,
        "strengthConfig": strength_config,
        "currentPulseId": current_pulse,
    }


class BridgeHTTPServer(ThreadingHTTPServer):
    """多线程 HTTP 服务器：每个请求一个线程，daemon_threads 保证退出时不被阻塞。"""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], controller: BridgeController) -> None:
        self.controller = controller
        super().__init__(address, BridgeRequestHandler)


class BridgeRequestHandler(BaseHTTPRequestHandler):
    """处理 /events、/health、/panic 三个端点。"""

    server_version = "StrinovaDGHubBridge/1.0"

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        # 所有响应都明确带 Content-Length；默认 HTTP/1.0 响应后连接关闭。
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        try:
            return self.server.controller.verify_token(  # type: ignore[attr-defined]
                self.headers.get("X-Bridge-Token")
            )
        except Exception:
            return False

    def do_GET(self) -> None:  # noqa: N802
        # 目前 GET 只提供健康检查，其余路径统一 404。
        path = urlparse(self.path).path
        if path == "/health":
            self._send_json(200, self.server.controller.health())  # type: ignore[attr-defined]
            return
        self._send_json(404, {"ok": False, "error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802
        # 注意：解析 path 时忽略 query string，只比较路径部分。
        path = urlparse(self.path).path
        controller: BridgeController = self.server.controller  # type: ignore[attr-defined]

        # /panic 不要求事件 body，只要求（如果配置了）token。
        if path == "/panic":
            if not self._authorized():
                self._send_json(401, {"ok": False, "error": "unauthorized"})
                return
            self._send_json(200, controller.panic())
            return

        if path != controller.bridge_cfg["path"]:
            self._send_json(404, {"ok": False, "error": "not_found"})
            return
        if not self._authorized():
            self._send_json(401, {"ok": False, "error": "unauthorized"})
            return

        # 读取并限制 Content-Length，防止异常/恶意的大请求体占满内存。
        length_header = self.headers.get("Content-Length")
        if length_header is None:
            self._send_json(411, {"ok": False, "error": "content_length_required"})
            return
        try:
            length = int(length_header)
        except ValueError:
            self._send_json(400, {"ok": False, "error": "invalid_content_length"})
            return
        if length <= 0:
            self._send_json(400, {"ok": False, "error": "empty_body"})
            return
        if length > MAX_REQUEST_BYTES:
            self._send_json(413, {"ok": False, "error": "body_too_large"})
            return

        # 先做“请求形状”校验（JSON/字段/符号），再进入控制层。
        body = self.rfile.read(length)
        try:
            payload = json.loads(body.decode("utf-8"))
            event = validate_event_payload(payload)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return

        try:
            result = controller.handle_event(event)
        except RuntimeError as exc:
            # DGHubError 和原生后端的 NativeDGHubError 都是 RuntimeError：
            # 表示 DGHub/设备侧失败，返回 502，而不是 500。
            LOG.error("处理 %s 事件失败: %s", event["type"], exc)
            self._send_json(502, {"ok": False, "error": str(exc)})
            return
        except Exception as exc:
            LOG.exception("处理事件时发生内部错误")
            self._send_json(500, {"ok": False, "error": "internal_error"})
            return
        self._send_json(200, result)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        LOG.debug("%s - %s", self.address_string(), format % args)


def check_dghub(config: dict[str, Any]) -> int:
    """只读检查 DGHub 连接、强度配置和波形列表，不发送任何电击。"""
    dghub = config["dghub"]
    client = DGHubClient(dghub["base_url"], dghub["client_id"], timeout=config["bridge"]["timeout_s"])
    try:
        game = client.get_game()
        strength = client.get_strength_config()
        try:
            pulses = client.get_pulse_list()
        except DGHubError as exc:
            LOG.warning("读取波形列表失败: %s", exc)
            pulses = None
        print(
            json.dumps(
                {
                    "client_id": dghub["client_id"],
                    "game": game,
                    "strengthConfig": strength,
                    "pulseList": pulses,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    except DGHubError as exc:
        LOG.error("DGHub 检查失败: %s", exc)
        return 1
    finally:
        client.close()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="本地 HTTP 事件桥接器（视觉模块 -> DGHub）")
    parser.add_argument("--config", default=None, help="配置文件路径，默认 config.json")
    parser.add_argument("--dry-run", action="store_true", help="不调用 DGHub，只记录动作")
    parser.add_argument("--debug", action="store_true", help="输出调试日志")
    parser.add_argument("--check", action="store_true", help="检查 DGHub 并打印状态后退出")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"配置错误: {exc}")
        return 2

    if args.debug:
        config["logging"]["level"] = "DEBUG"
    setup_logging(config, role="bridge")

    dghub = config["dghub"]
    bridge_cfg = config["bridge"]
    backend = dghub.get("backend", "gamehub")
    client_id = dghub["client_id"].strip()

    # --check 是只读检查：不监听端口，也不发送电击。
    if args.check:
        if backend == "native":
            # 原生 DGHub 没有 clientId，检查接口也不需要插件 token。
            from dghub_native import check_native_dghub

            return check_native_dghub(config)
        if is_placeholder_client_id(client_id):
            LOG.error("请先把 config.json 的 dghub.client_id 改成 DGHub 中实际的 clientId")
            return 2
        return check_dghub(config)

    # dry_run 为 True 时不创建 DGHub 客户端，所有动作只写日志。
    dry_run = bool(args.dry_run or dghub["dry_run"])
    client: Any = None
    if not dry_run:
        if backend == "native":
            from dghub_native import NativeDGHubClient, NativeDGHubError, prepare_native_dghub

            # 原生 DGHub：创建一个远程插件连接，给它一个固定 plugin_id。
            client = NativeDGHubClient(
                dghub["base_url"],
                dghub["native"],
                timeout=bridge_cfg["timeout_s"],
            )
            try:
                prepare_native_dghub(config, client)
            except NativeDGHubError as exc:
                LOG.warning(
                    "启动时无法准备 DGHub native: %s；桥接器仍会启动，"
                    "原生插件线程会继续重连，连接恢复后可继续使用",
                    exc,
                )
        else:
            # 真实模式必须有真实 clientId；占位值直接拒绝启动，避免误操作。
            if is_placeholder_client_id(client_id):
                LOG.error("请先把 config.json 的 dghub.client_id 改成 DGHub 中实际的 clientId（或先用 --dry-run）")
                return 2
            client = DGHubClient(dghub["base_url"], client_id, timeout=bridge_cfg["timeout_s"])
            # 启动清理：按配置归零随机强度/基础强度，并检查/设置波形。
            try:
                prepare_dghub(config, client)
            except DGHubError as exc:
                LOG.warning(
                    "启动时无法准备 DGHub: %s；桥接器仍会启动，但请先启动/修复 DGHub，"
                    "否则事件会返回 502。若 DGHub 之后才启动，建议重启桥接器以完成归零和波形检查。",
                    exc,
                )

    controller = BridgeController(config, client, dry_run=dry_run)
    # 绑定本机端口；配置校验已经保证 host 是回环地址。
    try:
        server = BridgeHTTPServer((bridge_cfg["host"], bridge_cfg["port"]), controller)
    except OSError as exc:
        LOG.error("无法监听 %s:%s: %s", bridge_cfg["host"], bridge_cfg["port"], exc)
        if client is not None:
            client.close()
        return 1

    LOG.info(
        "桥接器已启动：http://%s:%s%s（backend=%s, dry_run=%s, mode=%s, max_strength=%s）",
        bridge_cfg["host"],
        bridge_cfg["port"],
        bridge_cfg["path"],
        backend,
        dry_run,
        dghub["mode"],
        dghub["max_strength"],
    )
    try:
        # 阻塞在这里等待 HTTP 请求；Ctrl+C 会抛出 KeyboardInterrupt。
        server.serve_forever()
    except KeyboardInterrupt:
        LOG.info("收到 Ctrl+C，正在停止桥接器")
    finally:
        # 无论正常退出还是异常，都关闭端口并尽力归零 DGHub 强度。
        server.server_close()
        controller.shutdown()
        if client is not None:
            client.close()
        LOG.info("桥接器已退出")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
