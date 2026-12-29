"""视觉采集：截取血条、计算血量比例、把事件发送给本地桥接器。

这个进程是整条链路的起点：
1. 按 config.json 的 region 截屏；
2. 确认游戏在前台、画面不是黑屏；
3. 调用 hpdetect.compute_hp_ratio() 得到 0~1 的血量比例；
4. 用 HPStateMachine 把比例变成 hp_drop / hp_restore 事件；
5. 通过后台线程把事件 POST 到 dghub.py 的本地 HTTP 端点。

视觉模块不直接操作电击器；它只负责“看”和“报告变化”。
"""

from __future__ import annotations

import argparse
import json
import logging
import queue
import threading
import time
import uuid
from typing import Any

import numpy as np
import requests
from PIL import ImageGrab

from config import ConfigError, load_config, setup_logging
from hpdetect import HPEvent, HPStateMachine, compute_hp_ratio
from winutil import (
    enable_dpi_awareness,
    foreground_window_title,
    title_matches,
)

LOG = logging.getLogger("vision")


def capture_frame(region: dict[str, Any], all_screens: bool = True) -> np.ndarray:
    """截取 region 并返回 BGR 图像；坐标使用当前进程的物理像素坐标。"""
    left = int(region["left"])
    top = int(region["top"])
    width = int(region["width"])
    height = int(region["height"])
    # region 使用当前进程的物理像素 / 虚拟屏幕坐标；DPI 感知在 main() 中设置。
    # all_screens=True 时，多显示器也使用同一套虚拟屏幕坐标。
    image = ImageGrab.grab(
        bbox=(left, top, left + width, top + height),
        all_screens=all_screens,
    )
    # PIL 返回 RGB，OpenCV 需要 BGR；[::-1] 翻转通道后再 copy，
    # 保证数组是连续的，后续 cv2.cvtColor 可以安全处理。
    rgb = np.asarray(image.convert("RGB"))
    bgr = rgb[:, :, ::-1].copy()
    # 如果窗口最小化、坐标越界或显示器被移除，截图尺寸可能变化。
    # 这里直接报错，让主循环把该帧当成无效输入。
    if bgr.shape[0] != height or bgr.shape[1] != width:
        raise RuntimeError(
            f"截图尺寸不符，期望 {width}x{height}，实际 {bgr.shape[1]}x{bgr.shape[0]}；"
            "请检查 region、显示器范围和 DPI 设置"
        )
    return bgr


def bridge_url(config: dict[str, Any]) -> str:
    bridge = config["bridge"]
    host = bridge["host"]
    if ":" in host:
        host = f"[{host}]"
    return f"http://{host}:{bridge['port']}{bridge['path']}"


class EventSender:
    """后台线程发送事件，避免 HTTP 超时拖慢视觉采样。"""

    def __init__(
        self,
        url: str,
        *,
        token: str | None = None,
        timeout: float = 1.5,
        retries: int = 1,
        queue_size: int = 100,
    ) -> None:
        self.url = url
        self.timeout = float(timeout)
        self.retries = int(retries)
        # 事件统一走 JSON；配置了 token 时顺便带上认证头。
        self._headers = {"Content-Type": "application/json"}
        if token:
            self._headers["X-Bridge-Token"] = token
        # 有界队列：网络故障时主循环不会被无限堆积的事件拖住。
        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue(
            maxsize=max(1, int(queue_size))
        )
        # Session 只在发送线程中使用；主线程只负责入队。
        self._session = requests.Session()
        self._thread = threading.Thread(
            target=self._run,
            name="event-sender",
            daemon=True,
        )
        self._thread.start()

    def send(self, event: dict[str, Any]) -> None:
        # 入队是非阻塞的；队列满时丢弃最旧事件，保证最新状态优先。
        try:
            self._queue.put_nowait(event)
        except queue.Full:
            dropped: dict[str, Any] | None = None
            try:
                dropped = self._queue.get_nowait()
                self._queue.task_done()
            except queue.Empty:
                pass
            LOG.warning(
                "事件队列已满，丢弃最早的事件 %s",
                dropped.get("type") if isinstance(dropped, dict) else dropped,
            )
            try:
                self._queue.put_nowait(event)
            except queue.Full:
                LOG.error("事件队列仍满，丢弃当前事件 %s", event.get("type"))

    def _run(self) -> None:
        # close() 会放入 None 作为“排空队列后退出”的哨兵。
        while True:
            event = self._queue.get()
            try:
                if event is None:
                    return
                try:
                    self._post(event)
                except Exception:
                    LOG.exception("发送事件线程出现未预期错误")
            finally:
                self._queue.task_done()

    def _post(self, event: dict[str, Any]) -> None:
        attempts = self.retries + 1
        for attempt in range(attempts):
            try:
                response = self._session.post(
                    self.url,
                    json=event,
                    headers=self._headers,
                    timeout=self.timeout,
                )
            except requests.RequestException as exc:
                LOG.warning("发送事件失败（%d/%d）: %s", attempt + 1, attempts, exc)
                if attempt + 1 < attempts:
                    time.sleep(0.2 * (attempt + 1))
                continue

            # 2xx 视为桥接器已接收。
            if 200 <= response.status_code < 300:
                LOG.debug("事件已送达: %s", event.get("type"))
                return
            # 4xx 是请求本身有问题（如 token 错、参数非法），重试没有意义。
            if 400 <= response.status_code < 500:
                LOG.error(
                    "桥接器拒绝事件（HTTP %s）: %s",
                    response.status_code,
                    response.text[:300],
                )
                return
            LOG.warning(
                "桥接器返回 HTTP %s（%d/%d）: %s",
                response.status_code,
                attempt + 1,
                attempts,
                response.text[:300],
            )
            if attempt + 1 < attempts:
                time.sleep(0.2 * (attempt + 1))

        LOG.error("事件最终发送失败: %s", event.get("type"))

    def close(self, timeout: float = 3.0) -> None:
        try:
            self._queue.put(None, timeout=timeout)
        except queue.Full:
            pass
        self._thread.join(timeout)
        self._session.close()


def _event_payload(event: HPEvent) -> dict[str, Any]:
    payload = event.as_dict()
    payload["version"] = 1
    payload["id"] = uuid.uuid4().hex
    return payload


def _session_end_payload() -> dict[str, Any]:
    return {
        "version": 1,
        "id": uuid.uuid4().hex,
        "type": "session_end",
        "ts": time.time(),
    }


def is_foreground_game(config: dict[str, Any]) -> tuple[bool, str]:
    if not config["vision"]["require_foreground"]:
        return True, ""
    title = foreground_window_title()
    return title_matches(title, config["vision"]["window_titles"]), title


def read_hp_once(config: dict[str, Any]) -> tuple[float, float]:
    vision = config["vision"]
    frame = capture_frame(vision["region"], vision["all_screens"])
    mean = float(frame.mean())
    if mean < float(vision["min_mean_brightness"]):
        raise RuntimeError(
            f"截图过暗（平均亮度 {mean:.2f}），请确认游戏画面已渲染且坐标正确"
        )
    ratio, _ = compute_hp_ratio(
        frame,
        vision["hsv_lower"],
        vision["hsv_upper"],
        vision["min_column_fill"],
    )
    return ratio, mean


def run_once(config: dict[str, Any], args: argparse.Namespace) -> int:
    if args.delay > 0:
        time.sleep(args.delay)
    if not args.ignore_foreground:
        matched, title = is_foreground_game(config)
        if not matched:
            print(
                json.dumps(
                    {
                        "error": "前台窗口不是游戏",
                        "foreground_title": title,
                        "window_titles": config["vision"]["window_titles"],
                    },
                    ensure_ascii=False,
                )
            )
            return 2
    try:
        ratio, mean = read_hp_once(config)
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 1
    print(
        json.dumps(
            {
                "hp_ratio": round(ratio, 4),
                "mean_brightness": round(mean, 2),
                "region": config["vision"]["region"],
            },
            ensure_ascii=False,
        )
    )
    return 0


def run_loop(config: dict[str, Any], args: argparse.Namespace) -> int:
    vision = config["vision"]
    # 状态机只处理“每帧血量比例”，与截图、网络无关，因此可以单独测试。
    state = HPStateMachine(vision)
    interval = float(vision["sample_interval_s"])
    dry_run = bool(args.dry_run)

    # dry_run 为 True 时连桥接器都不需要，只打印检测结果。
    # 注意这不同于桥接器自身的 --dry-run：后者仍然会走 HTTP 链路。
    sender: EventSender | None = None
    if not dry_run:
        bridge = config["bridge"]
        sender = EventSender(
            bridge_url(config),
            token=bridge["token"],
            timeout=bridge["timeout_s"],
            retries=bridge["retries"],
            queue_size=bridge["queue_size"],
        )
        LOG.info("事件将发送到 %s", sender.url)
    else:
        LOG.info("--dry-run：只打印事件，不发送到桥接器")

    LOG.info(
        "开始监测：region=%s, interval=%.0fms, foreground=%s, titles=%s",
        vision["region"],
        interval * 1000,
        vision["require_foreground"] and not args.ignore_foreground,
        vision["window_titles"],
    )

    if args.delay > 0:
        time.sleep(args.delay)

    # 以下状态只用于限制日志频率，以及检测“进入/离开游戏”的状态切换。
    last_foreground: bool | None = None
    last_capture_error_log = 0.0
    last_dark_log = 0.0
    try:
        while True:
            frame_start = time.monotonic()
            # raw 为 None 表示这一帧没有可信读数，交给状态机按“无效输入”处理。
            raw: float | None = None
            foreground_ok = True

            # 只有在游戏处于前台时，region 里的内容才可能是血条。
            try:
                if not args.ignore_foreground:
                    foreground_ok, title = is_foreground_game(config)
                    if foreground_ok != last_foreground:
                        if foreground_ok:
                            LOG.info("检测到游戏窗口 %r，开始/恢复采集", title)
                        else:
                            LOG.info("前台窗口不是游戏（当前 %r），暂停采集", title)
                        last_foreground = foreground_ok
            except Exception as exc:
                foreground_ok = False
                if time.monotonic() - last_capture_error_log >= 5:
                    LOG.warning("读取前台窗口失败: %s", exc)
                    last_capture_error_log = time.monotonic()

            if foreground_ok:
                try:
                    # 截屏 → 黑屏检查 → 颜色掩码 → 血量比例。
                    frame = capture_frame(vision["region"], vision["all_screens"])
                    mean = float(frame.mean())
                    if mean < float(vision["min_mean_brightness"]):
                        if time.monotonic() - last_dark_log >= 5:
                            LOG.warning(
                                "截图过暗（平均亮度 %.2f），已忽略该帧；"
                                "请确认游戏未被最小化、坐标和显示器选择正确",
                                mean,
                            )
                            last_dark_log = time.monotonic()
                    else:
                        ratio, _ = compute_hp_ratio(
                            frame,
                            vision["hsv_lower"],
                            vision["hsv_upper"],
                            vision["min_column_fill"],
                        )
                        raw = ratio
                        if vision["debug"]:
                            LOG.debug("hp_ratio=%.4f", ratio)
                except Exception as exc:
                    if time.monotonic() - last_capture_error_log >= 5:
                        LOG.warning("采集失败: %s", exc)
                        last_capture_error_log = time.monotonic()

            # 无论这一帧是否有效都喂给状态机：无效帧会触发“超时后重置基准”的逻辑。
            now = time.monotonic()
            events = state.update(raw, now)
            for event in events:
                # 事件在状态机里只包含业务信息；这里补上协议版本和唯一 ID。
                payload = _event_payload(event)
                if dry_run:
                    LOG.info(
                        "检测到 %s: hp=%.1f%% prev=%.1f%% delta=%+.1f%%",
                        payload["type"],
                        payload["hp_ratio"] * 100,
                        payload["prev_ratio"] * 100,
                        payload["delta"] * 100,
                    )
                else:
                    LOG.info(
                        "发送 %s: hp=%.1f%% prev=%.1f%% delta=%+.1f%%",
                        payload["type"],
                        payload["hp_ratio"] * 100,
                        payload["prev_ratio"] * 100,
                        payload["delta"] * 100,
                    )
                    sender.send(payload)  # type: ignore[union-attr]

            # 补足到目标采样间隔；如果这一轮处理超过 interval，则立即进入下一轮。
            elapsed = time.monotonic() - frame_start
            if elapsed < interval:
                time.sleep(interval - elapsed)
    except KeyboardInterrupt:
        LOG.info("收到 Ctrl+C，正在停止")
    finally:
        # 退出前通知桥接器：把 strength 模式可能残留的基础强度清掉。
        if sender is not None:
            sender.send(_session_end_payload())
            sender.close()
            LOG.info("桥接器已收到 session_end，正在清除残留强度")
        LOG.info("视觉模块已退出")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="卡拉彼丘血量识别与电击事件发送")
    parser.add_argument("--config", default=None, help="配置文件路径，默认 config.json")
    parser.add_argument("--dry-run", action="store_true", help="只打印事件，不发送")
    parser.add_argument("--once", action="store_true", help="采集一次并打印血量比例后退出")
    parser.add_argument("--delay", type=float, default=0.0, help="启动/采集前等待秒数")
    parser.add_argument("--debug", action="store_true", help="输出每帧血量读数")
    parser.add_argument("--ignore-foreground", action="store_true", help="忽略前台窗口检查")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"配置错误: {exc}")
        return 2

    if args.debug or config["vision"]["debug"]:
        config["logging"]["level"] = "DEBUG"
        config["vision"]["debug"] = True
    setup_logging(config, role="vision")
    enable_dpi_awareness()

    if args.once:
        return run_once(config, args)
    return run_loop(config, args)


if __name__ == "__main__":
    raise SystemExit(main())
