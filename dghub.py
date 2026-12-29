"""本地事件桥接器：接收视觉模块事件，调用 DGHub v2 HTTP API 控制电击。"""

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
    def __init__(self, base_url: str, client_id: str, timeout: float = 2.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.client_id = client_id
        self.timeout = float(timeout)
        self._session = requests.Session()
        self._session.headers.update({"Accept": "application/json"})

    def close(self) -> None:
        self._session.close()

    def _url(self, suffix: str) -> str:
        return f"{self.base_url}/api/v2/game/{quote(self.client_id, safe='')}{suffix}"

    def _request(
        self,
        method: str,
        suffix: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = self._url(suffix)
        try:
            response = self._session.request(
                method,
                url,
                json=payload,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise DGHubError(f"无法连接 DGHub（{url}）: {exc}") from exc

        try:
            data = response.json()
        except ValueError as exc:
            raise DGHubError(
                f"DGHub 返回非 JSON（HTTP {response.status_code}）: {response.text[:200]}"
            ) from exc

        if not isinstance(data, dict):
            raise DGHubError(f"DGHub 返回了意外的 JSON 类型：{type(data).__name__}")

        if response.status_code >= 400:
            raise DGHubError(
                f"DGHub HTTP {response.status_code}: {data.get('message') or data.get('code') or response.text[:200]}"
            )
        if data.get("status") == 0:
            raise DGHubError(
                f"DGHub 错误 {data.get('code') or ''}: {data.get('message') or '未知错误'}"
            )
        return data

    def get_game(self) -> dict[str, Any]:
        return self._request("GET", "")

    def get_strength_config(self) -> dict[str, Any]:
        data = self._request("GET", "/strength")
        strength_config = data.get("strengthConfig")
        if not isinstance(strength_config, dict):
            raise DGHubError("DGHub 未返回 strengthConfig")
        return strength_config

    def set_strength(
        self,
        *,
        add: float | None = None,
        sub: float | None = None,
        set_value: float | None = None,
    ) -> dict[str, Any]:
        body: dict[str, float] = {}
        if add is not None:
            body["add"] = round(float(add), 3)
        if sub is not None:
            body["sub"] = round(float(sub), 3)
        if set_value is not None:
            body["set"] = round(float(set_value), 3)
        if not body:
            raise ValueError("至少需要 add/sub/set 之一")
        return self._request("POST", "/strength", {"strength": body})

    def set_random_strength(self, value: float) -> dict[str, Any]:
        return self._request("POST", "/strength", {"randomStrength": {"set": round(float(value), 3)}})

    def reset_strength(self) -> dict[str, Any]:
        return self.set_strength(set_value=0)

    def set_pulse(self, pulse_id: str | list[str]) -> dict[str, Any]:
        return self._request("POST", "/pulse", {"pulseId": pulse_id})

    def get_pulse(self) -> dict[str, Any]:
        return self._request("GET", "/pulse")

    def get_pulse_list(self) -> dict[str, Any]:
        return self._request("GET", "/pulse_list")

    def fire(
        self,
        strength: float,
        time_ms: int,
        override: bool = False,
        pulse_id: str | None = None,
    ) -> dict[str, Any]:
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

    event_id = payload.get("id")
    if event_id is not None:
        if not isinstance(event_id, str) or not event_id or len(event_id) > 128:
            raise ValueError("id 必须是非空字符串（最长 128 字符）")
        event["id"] = event_id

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
        self._client = client
        self.dry_run = bool(dry_run or self.dghub_cfg["dry_run"])
        self._clock = clock
        self._lock = threading.RLock()
        self._token = self.bridge_cfg.get("token")

        self.paused = False
        self._recent_ids: OrderedDict[str, None] = OrderedDict()
        self._recent_limit = 2048
        self._event_times: deque[float] = deque()
        self._last_event: dict[str, Any] | None = None
        self._total_events = 0

    def verify_token(self, provided: str | None) -> bool:
        if not self._token:
            return True
        if provided is None:
            return False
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
        with self._lock:
            if self.paused:
                return self._record_result(event["type"], {
                    "ok": True,
                    "applied": False,
                    "skipped": "paused",
                })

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

            event_type = event["type"]
            if event_type == "session_end":
                result = self._reset_strength("session_end", force=False)
                return self._record_result(event_type, result)

            now = self._clock()
            self._prune_event_times(now)
            if len(self._event_times) >= int(self.safety["max_events_per_minute"]):
                return self._record_result(event_type, {
                    "ok": True,
                    "applied": False,
                    "skipped": "rate_limited",
                })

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

        # strength 模式：在基础强度上增加，并保证不超过配置上限。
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
        with self._lock:
            info: dict[str, Any] = {
                "ok": True,
                "paused": self.paused,
                "dry_run": self.dry_run,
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
                    "client_id": self._client.client_id,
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
    game = client.get_game()
    strength_config = game.get("strengthConfig") or {}
    current_pulse = game.get("currentPulseId")

    if dghub["zero_random_strength"] and strength_config.get("randomStrength") not in (0, None):
        client.set_random_strength(0)
        LOG.info("已将 DGHub 随机强度归零，确保强度可控")

    if dghub["reset_strength_on_start"]:
        client.reset_strength()
        LOG.info("已将 DGHub 基础强度归零")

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
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], controller: BridgeController) -> None:
        self.controller = controller
        super().__init__(address, BridgeRequestHandler)


class BridgeRequestHandler(BaseHTTPRequestHandler):
    server_version = "StrinovaDGHubBridge/1.0"

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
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
        path = urlparse(self.path).path
        if path == "/health":
            self._send_json(200, self.server.controller.health())  # type: ignore[attr-defined]
            return
        self._send_json(404, {"ok": False, "error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        controller: BridgeController = self.server.controller  # type: ignore[attr-defined]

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

        body = self.rfile.read(length)
        try:
            payload = json.loads(body.decode("utf-8"))
            event = validate_event_payload(payload)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return

        try:
            result = controller.handle_event(event)
        except DGHubError as exc:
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
    client_id = dghub["client_id"].strip()

    if args.check:
        if is_placeholder_client_id(client_id):
            LOG.error("请先把 config.json 的 dghub.client_id 改成 DGHub 中实际的 clientId")
            return 2
        return check_dghub(config)

    dry_run = bool(args.dry_run or dghub["dry_run"])
    client: DGHubClient | None = None
    if not dry_run:
        if is_placeholder_client_id(client_id):
            LOG.error("请先把 config.json 的 dghub.client_id 改成 DGHub 中实际的 clientId（或先用 --dry-run）")
            return 2
        client = DGHubClient(dghub["base_url"], client_id, timeout=bridge_cfg["timeout_s"])
        try:
            prepare_dghub(config, client)
        except DGHubError as exc:
            LOG.warning(
                "启动时无法准备 DGHub: %s；桥接器仍会启动，但请先启动/修复 DGHub，"
                "否则事件会返回 502。若 DGHub 之后才启动，建议重启桥接器以完成归零和波形检查。",
                exc,
            )

    controller = BridgeController(config, client, dry_run=dry_run)
    try:
        server = BridgeHTTPServer((bridge_cfg["host"], bridge_cfg["port"]), controller)
    except OSError as exc:
        LOG.error("无法监听 %s:%s: %s", bridge_cfg["host"], bridge_cfg["port"], exc)
        if client is not None:
            client.close()
        return 1

    LOG.info(
        "桥接器已启动：http://%s:%s%s（dry_run=%s, mode=%s, max_strength=%s）",
        bridge_cfg["host"],
        bridge_cfg["port"],
        bridge_cfg["path"],
        dry_run,
        dghub["mode"],
        dghub["max_strength"],
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        LOG.info("收到 Ctrl+C，正在停止桥接器")
    finally:
        server.server_close()
        controller.shutdown()
        if client is not None:
            client.close()
        LOG.info("桥接器已退出")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
