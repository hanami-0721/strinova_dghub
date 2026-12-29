"""DGHub 原生版（dghub.top 2.x）远程插件客户端。

原生 DGHub 不使用 ``clientId``，而是使用插件会话 token + WebSocket 协议：
1. GET /api/plugins/_session_token 获取当前会话 token；
2. 连接 ws://host:port/ws/plugin?token=...；
3. 发送 hello（manifest.id 必须匹配插件 ID 规则）；
4. 收到 hello_ack / config / device_info 后，通过 trigger 触发强度与波形。

原生 DGHub 的插件强度是“占设备最大强度的百分比”。本客户端会把 bridge
计算出的设备原始强度（0~max_strength）换算成该百分比。

兼容旧 hyperzlib Game Hub 的代码在 dghub.py；本模块只负责原生 DGHub。
"""

from __future__ import annotations

import json
import logging
import queue
import threading
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlparse

import requests
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

LOG = logging.getLogger("dghub-native")

# 原生 DGHub 的 API 端口并不总是固定的：桌面程序会占用可用的 8000/8001。
# 下面两个端口作为自动探测候选；config 里的 base_url 是首选。
NATIVE_DEFAULT_PORTS = (8000, 8001)


class NativeDGHubError(RuntimeError):
    """原生 DGHub 插件连接或指令发送失败。"""


def candidate_base_urls(configured: str) -> list[str]:
    """生成原生 DGHub 的候选 base_url，首选使用配置里的地址。"""
    configured = configured.rstrip("/")
    parsed = urlparse(configured)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return [configured]
    host = parsed.hostname
    if ":" in host:
        host = f"[{host}]"
    candidates = [configured]
    for port in NATIVE_DEFAULT_PORTS:
        url = f"{parsed.scheme}://{host}:{port}"
        if url not in candidates:
            candidates.append(url)
    return candidates


def discover_native_base_url(configured: str, timeout: float = 1.0) -> str:
    """探测原生 DGHub API 的实际端口，返回第一个能响应 /api/status 的地址。"""
    configured = configured.rstrip("/")
    for candidate in candidate_base_urls(configured):
        try:
            response = requests.get(f"{candidate}/api/status", timeout=timeout)
            data = response.json() if response.status_code == 200 else None
        except (requests.RequestException, ValueError):
            continue
        if isinstance(data, dict) and "connected" in data and "device_type" in data:
            return candidate
    # 探测失败时仍然返回配置地址，让后续错误信息指向用户配置的位置。
    return configured


def clamp_pct(value: float) -> float:
    """把插件强度百分比限制在原生 DGHub 允许的 0~100 范围内。"""
    return max(0.0, min(100.0, float(value)))


def raw_strength_to_pct(raw_strength: float, max_strength: float) -> float:
    """把“设备原始强度”换算成“相对设备最大强度的百分比”。"""
    if max_strength <= 0:
        raise NativeDGHubError("DGHub 设备最大强度为 0，无法换算百分比")
    return clamp_pct(float(raw_strength) / float(max_strength) * 100.0)


def make_trigger_payload(
    *,
    strength_pct: float,
    baseline_pct: float,
    duration_s: float,
    preset: str,
    channel: str,
    label: str,
    mode: str = "rollback",
) -> dict[str, Any]:
    """构造原生 DGHub 的 trigger 消息。

    delta_pct 是相对插件 baseline 的增量；最终该插件层的强度为
    baseline + delta_pct。因此这里传 target - baseline，使本次触发到达
    “目标百分比”而不是“在 baseline 上再加目标百分比”。
    """
    return {
        "op": "trigger",
        "action": "both",
        "delta_pct": round(clamp_pct(strength_pct) - clamp_pct(baseline_pct), 3),
        "strength_mode": mode,
        "duration_s": round(max(0.05, min(300.0, float(duration_s))), 3),
        "preset": preset,
        "channel": channel,
        "label": label,
    }


@dataclass
class _Outgoing:
    payload: dict[str, Any]
    sent: threading.Event
    error: BaseException | None = None


class NativeDGHubClient:
    """以远程插件身份连接本机原生 DGHub。

    对象创建后会在后台线程中连接、自动重连，并处理 DGHub 的 ping /
    device_info / config / stop 消息。调用方只需要使用 fire()、
    set_strength()、reset_strength() 等方法，方法与旧 GameHubClient 兼容。
    """

    def __init__(
        self,
        base_url: str,
        plugin_config: dict[str, Any],
        *,
        timeout: float = 2.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = float(timeout)
        self.plugin_id = str(plugin_config["plugin_id"])
        self.plugin_name = str(plugin_config["plugin_name"])
        self.plugin_version = str(plugin_config["plugin_version"])
        self.preset = str(plugin_config["preset"])
        self.channel = str(plugin_config["channel"])
        self.label = str(plugin_config["label"])

        self._stop = threading.Event()
        self._ready = threading.Event()
        self._device_connected = False
        self._device_type = ""
        self._max_a = 200.0
        self._max_b = 200.0
        # 插件 baseline（原生 DGHub 的 idle_strength），单位是百分比。
        self._baseline_pct = 0.0
        self._last_error: str | None = None

        self._outbox: queue.Queue[_Outgoing] = queue.Queue(maxsize=100)
        self._thread = threading.Thread(
            target=self._run,
            name=f"dghub-native-{self.plugin_id}",
            daemon=True,
        )
        self._thread.start()

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def close(self, timeout: float = 3.0) -> None:
        self._stop.set()
        self._thread.join(timeout)

    def wait_ready(self, timeout: float = 5.0) -> bool:
        """等待插件握手完成且收到设备信息。"""
        return self._ready.wait(timeout)

    @property
    def device_connected(self) -> bool:
        return self._device_connected

    @property
    def last_error(self) -> str | None:
        return self._last_error

    @property
    def max_strength_a(self) -> float:
        return self._max_a

    @property
    def max_strength_b(self) -> float:
        return self._max_b

    @property
    def baseline_pct(self) -> float:
        return self._baseline_pct

    # ------------------------------------------------------------------
    # REST / WebSocket
    # ------------------------------------------------------------------
    def _api_url(self, path: str) -> str:
        return f"{self.base_url}{path}"

    def _fetch_token(self) -> str:
        response = requests.get(
            self._api_url("/api/plugins/_session_token"),
            timeout=self.timeout,
        )
        response.raise_for_status()
        data = response.json()
        token = data.get("token")
        if not isinstance(token, str) or not token:
            raise NativeDGHubError("DGHub 未返回有效的插件会话 token")
        return token

    def _ws_url(self, token: str) -> str:
        parsed = urlparse(self.base_url)
        scheme = "wss" if parsed.scheme == "https" else "ws"
        path = parsed.path.rstrip("/") + "/ws/plugin"
        return f"{scheme}://{parsed.netloc}{path}?token={quote(token, safe='')}"

    def _run(self) -> None:
        delay = 0.5
        while not self._stop.is_set():
            try:
                # DGHub 重启后可能因为 8000/8001 占用情况换端口；每次重连前重新探测。
                self.base_url = discover_native_base_url(self.base_url, timeout=min(self.timeout, 1.0))
                token = self._fetch_token()
                ws_url = self._ws_url(token)
                with connect(
                    ws_url,
                    max_size=2 * 1024 * 1024,
                    open_timeout=self.timeout,
                    close_timeout=2.0,
                ) as ws:
                    self._last_error = None
                    delay = 0.5
                    hello = {
                        "op": "hello",
                        "token": token,
                        "manifest": {
                            "id": self.plugin_id,
                            "name": self.plugin_name,
                            "version": self.plugin_version,
                            "sdk": "1",
                            "description": "Strinova HP penalty bridge",
                        },
                    }
                    ws.send(json.dumps(hello, ensure_ascii=False))
                    LOG.info("已连接 DGHub 原生插件接口（plugin_id=%s）", self.plugin_id)
                    self._loop(ws)
            except Exception as exc:
                self._last_error = str(exc)
                # 连接失败时 DGHub 可能还没启动；退避后自动重试。
                LOG.warning("DGHub 原生插件连接失败，将重试: %s", exc)
            finally:
                self._ready.clear()
                self._device_connected = False
                self._fail_pending("DGHub 原生插件连接已断开")

            if self._stop.wait(delay):
                break
            delay = min(delay * 2, 5.0)

    def _loop(self, ws: Any) -> None:
        """在同一个线程里发送队列消息并读取服务端消息。"""
        while not self._stop.is_set():
            # 先把出站队列发完，保证 bridge 的事件尽量低延迟。
            while True:
                try:
                    item = self._outbox.get_nowait()
                except queue.Empty:
                    break
                try:
                    ws.send(json.dumps(item.payload, ensure_ascii=False))
                    item.sent.set()
                except Exception as exc:
                    item.error = exc
                    item.sent.set()
                    raise

            try:
                raw = ws.recv(timeout=0.05)
            except TimeoutError:
                continue
            except ConnectionClosed:
                return
            if raw is None:
                continue
            try:
                message = json.loads(raw)
            except (TypeError, json.JSONDecodeError):
                LOG.debug("忽略 DGHub 非 JSON 消息: %r", raw)
                continue
            if not self._handle_message(ws, message):
                return

    def _handle_message(self, ws: Any, message: dict[str, Any]) -> bool:
        op = message.get("op")
        if op == "hello_ack":
            if not message.get("accepted"):
                raise NativeDGHubError(f"DGHub 拒绝插件握手: {message.get('reason')}")
            LOG.info("DGHub 插件握手成功（SDK %s）", message.get("sdk_version"))
        elif op == "config":
            data = message.get("data") or {}
            if isinstance(data, dict) and "idle_strength" in data:
                try:
                    self._baseline_pct = clamp_pct(float(data["idle_strength"]))
                except (TypeError, ValueError):
                    LOG.warning("DGHub 返回的 idle_strength 无效: %r", data["idle_strength"])
        elif op == "config_changed":
            if message.get("key") == "idle_strength":
                try:
                    self._baseline_pct = clamp_pct(float(message.get("value")))
                except (TypeError, ValueError):
                    LOG.warning("DGHub 推送的 idle_strength 无效: %r", message.get("value"))
        elif op == "device_info":
            self._device_connected = bool(message.get("connected"))
            self._device_type = str(message.get("device_type") or "")
            try:
                self._max_a = float(message.get("max_strength_a") or 0)
                self._max_b = float(message.get("max_strength_b") or 0)
            except (TypeError, ValueError):
                LOG.warning("DGHub 返回的最大强度无效")
            self._ready.set()
            LOG.info(
                "DGHub 设备信息：connected=%s type=%s maxA=%s maxB=%s",
                self._device_connected,
                self._device_type,
                self._max_a,
                self._max_b,
            )
        elif op == "ping":
            try:
                ws.send(json.dumps({"op": "pong", "t": message.get("t")}))
            except Exception:
                return False
        elif op == "stop":
            LOG.info("DGHub 请求停止远程插件: %s", message.get("reason"))
            self._stop.set()
            return False
        elif op in ("pong", "event", "log"):
            pass
        else:
            LOG.debug("忽略 DGHub 消息: %s", message)
        return True

    def _fail_pending(self, reason: str) -> None:
        while True:
            try:
                item = self._outbox.get_nowait()
            except queue.Empty:
                break
            item.error = NativeDGHubError(reason)
            item.sent.set()

    def _send(self, payload: dict[str, Any], timeout: float = 2.0) -> None:
        if self._stop.is_set():
            raise NativeDGHubError("DGHub 原生插件连接已停止")
        item = _Outgoing(payload=payload, sent=threading.Event())
        try:
            self._outbox.put(item, timeout=0.5)
        except queue.Full as exc:
            raise NativeDGHubError("DGHub 原生插件发送队列已满") from exc
        if not item.sent.wait(timeout):
            raise NativeDGHubError("发送到 DGHub 原生插件接口超时")
        if item.error is not None:
            raise NativeDGHubError(f"DGHub 原生插件发送失败: {item.error}") from item.error

    def _ensure_ready(self) -> None:
        if not self._ready.is_set():
            if not self.wait_ready(self.timeout):
                raise NativeDGHubError(
                    f"DGHub 原生插件接口尚未就绪: {self.last_error or '未连接'}"
                )
        if not self._device_connected:
            raise NativeDGHubError("DGHub 当前未连接郊狼设备")

    def _channel_max_strength(self) -> float:
        if self.channel == "a":
            return self._max_a
        if self.channel == "b":
            return self._max_b
        return min(self._max_a, self._max_b)

    # ------------------------------------------------------------------
    # 与旧 DGHubClient 兼容的调用接口
    # ------------------------------------------------------------------
    def get_game(self) -> dict[str, Any]:
        """供 bridge 的 /health 和启动检查读取 DGHub 当前状态。"""
        try:
            response = requests.get(self._api_url("/api/status"), timeout=self.timeout)
            response.raise_for_status()
        except requests.RequestException:
            # 端口变化时主动探测一次，避免 /health 一直失败。
            self.base_url = discover_native_base_url(self.base_url, timeout=min(self.timeout, 1.0))
            response = requests.get(self._api_url("/api/status"), timeout=self.timeout)
            response.raise_for_status()
        status = response.json()
        max_strength = self._channel_max_strength()
        baseline_raw = self._baseline_pct / 100.0 * max_strength
        return {
            "status": 1,
            "strengthConfig": {
                "strength": baseline_raw,
                "randomStrength": 0,
            },
            "clientStrength": {
                "strength": status.get("strength_a", 0),
                "limit": status.get("max_strength_A", 0),
            },
            "currentPulseId": self.preset,
            "connected": status.get("connected"),
            "device_type": status.get("device_type"),
            "native_status": status,
        }

    def get_strength_config(self) -> dict[str, Any]:
        max_strength = self._channel_max_strength()
        return {
            "strength": self._baseline_pct / 100.0 * max_strength,
            "randomStrength": 0,
        }

    def fire(
        self,
        strength: float,
        time_ms: int,
        override: bool = False,
        pulse_id: str | None = None,
    ) -> dict[str, Any]:
        """触发一次 rollback 电击：强度到达目标百分比后播放 preset 波形。"""
        # override/pulse_id 是旧 Game Hub 接口的参数，原生 DGHub 用 preset。
        self._ensure_ready()
        max_strength = self._channel_max_strength()
        target_pct = raw_strength_to_pct(strength, max_strength)
        payload = make_trigger_payload(
            strength_pct=target_pct,
            baseline_pct=self._baseline_pct,
            duration_s=float(time_ms) / 1000.0,
            preset=self.preset,
            channel=self.channel,
            label=self.label,
        )
        self._send(payload)
        LOG.info(
            "DGHub native trigger: strength=%.3f%% (raw %.2f/%.0f), duration=%.3fs, preset=%s, channel=%s",
            target_pct,
            float(strength),
            max_strength,
            payload["duration_s"],
            self.preset,
            self.channel,
        )
        return {"status": "success"}

    def set_strength(
        self,
        *,
        add: float | None = None,
        sub: float | None = None,
        set_value: float | None = None,
    ) -> dict[str, Any]:
        """strength 模式：用 permanent trigger 调整插件 baseline。"""
        self._ensure_ready()
        max_strength = self._channel_max_strength()
        if max_strength <= 0:
            raise NativeDGHubError("DGHub 设备最大强度为 0")
        if set_value is not None:
            target_pct = raw_strength_to_pct(set_value, max_strength)
            delta_pct = target_pct - self._baseline_pct
        elif add is not None:
            delta_pct = float(add) / max_strength * 100.0
        elif sub is not None:
            delta_pct = -float(sub) / max_strength * 100.0
        else:
            raise ValueError("至少需要 add/sub/set 之一")

        if abs(delta_pct) < 1e-9:
            return {"status": "success"}
        payload = {
            "op": "trigger",
            "action": "strength",
            "delta_pct": round(delta_pct, 3),
            "strength_mode": "permanent",
            "channel": self.channel,
        }
        self._send(payload)
        self._baseline_pct = clamp_pct(self._baseline_pct + delta_pct)
        return {"status": "success"}

    def reset_strength(self) -> dict[str, Any]:
        if abs(self._baseline_pct) < 1e-9:
            return {"status": "success"}
        max_strength = self._channel_max_strength()
        return self.set_strength(sub=self._baseline_pct / 100.0 * max_strength)


def prepare_native_dghub(
    config: dict[str, Any],
    client: NativeDGHubClient,
    *,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """启动时等待原生插件连接并读取设备状态，可选重置 baseline。"""
    dghub = config["dghub"]
    if not client.wait_ready(timeout):
        raise NativeDGHubError(
            f"等待 DGHub 原生插件接口超时: {client.last_error or '未连接'}"
        )
    if not client.device_connected:
        raise NativeDGHubError("DGHub 已连接插件接口，但郊狼设备尚未连接")
    if dghub.get("reset_strength_on_start"):
        client.reset_strength()
    status = client.get_game()
    LOG.info(
        "DGHub native 就绪：plugin=%s, channel=%s, preset=%s, maxA=%.0f, maxB=%.0f, "
        "device_strength=%.0f, connected=%s",
        client.plugin_id,
        client.channel,
        client.preset,
        client.max_strength_a,
        client.max_strength_b,
        float((status.get("clientStrength") or {}).get("strength", 0)),
        client.device_connected,
    )
    return status


def check_native_dghub(config: dict[str, Any]) -> int:
    """只读检查原生 DGHub：状态、版本、可用预设。不会触发输出。"""
    dghub = config["dghub"]
    timeout = float(config["bridge"]["timeout_s"])
    base_url = discover_native_base_url(dghub["base_url"].rstrip("/"), timeout=timeout)
    try:
        status = requests.get(f"{base_url}/api/status", timeout=timeout).json()
        version = requests.get(f"{base_url}/api/version", timeout=timeout).json()
        presets = requests.get(f"{base_url}/api/pulse-presets", timeout=timeout).json()
    except (requests.RequestException, ValueError) as exc:
        LOG.error("DGHub native 检查失败: %s", exc)
        return 1

    preset_names = [item.get("name") for item in (presets.get("presets") or [])]
    configured_preset = dghub["native"]["preset"]
    result = {
        "backend": "native",
        "base_url": base_url,
        "version": version.get("version"),
        "connected": status.get("connected"),
        "device_type": status.get("device_type"),
        "strength_a": status.get("strength_a"),
        "strength_b": status.get("strength_b"),
        "max_strength_a": status.get("max_strength_A"),
        "max_strength_b": status.get("max_strength_B"),
        "plugin_id": dghub["native"]["plugin_id"],
        "preset": configured_preset,
        "preset_exists": configured_preset in preset_names,
        "preset_names": preset_names,
        "note": "原生 DGHub 不使用 clientId，bridge 以远程插件身份接入",
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if status.get("connected") else 1
