"""血条图像识别与血量变化状态机。

本模块分成两个独立阶段：

1. 图像识别（compute_hp_ratio）：
   BGR 截图 -> HSV 掩码 -> 判断每一列是否“已填充” -> 相加得到血量比例。

2. 状态机（HPStateMachine）：
   把每帧血量比例变成带平滑、节流、死亡/重生保护的 HPEvent。

事件约定：
- delta < 0：hp_drop，扣血；
- delta > 0：hp_restore，回血。
"""

from __future__ import annotations

import math
import time
from collections import deque
from dataclasses import dataclass
from statistics import median
from typing import Any, Callable, Iterable

import cv2
import numpy as np


@dataclass(frozen=True)
class HPEvent:
    """一次血量变化事件。delta 为负表示扣血，为正表示回血。"""

    type: str
    hp_ratio: float
    prev_ratio: float
    delta: float
    ts: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "type": self.type,
            "hp_ratio": round(self.hp_ratio, 4),
            "prev_ratio": round(self.prev_ratio, 4),
            "delta": round(self.delta, 4),
            "ts": round(self.ts, 3),
        }


def build_hsv_mask(
    hsv: np.ndarray,
    lower: Iterable[int],
    upper: Iterable[int],
) -> np.ndarray:
    """按 HSV 范围取掩码；lower H 大于 upper H 时按色相环绕处理。"""
    lo_h, lo_s, lo_v = (int(component) for component in lower)
    hi_h, hi_s, hi_v = (int(component) for component in upper)
    # S/V 的范围必须正常递增；H 可以跨 0/179 环绕，所以单独处理。
    if lo_s > hi_s or lo_v > hi_v:
        return np.zeros(hsv.shape[:2], dtype=np.uint8)

    # OpenCV 的 H 范围是 0~179。例如红色采样在 H=0 附近时，
    # 下界可能是 170、上界是 10，此时要拆成两段来取并集。
    if lo_h <= hi_h:
        ranges = [(lo_h, hi_h)]
    else:
        # 例如红色横跨 0/179：170..179 与 0..10
        ranges = [(lo_h, 179), (0, hi_h)]

    mask = np.zeros(hsv.shape[:2], dtype=np.uint8)
    for start, end in ranges:
        # cv2.inRange 的上下界都是闭区间；逐段生成后再或起来。
        part = cv2.inRange(
            hsv,
            np.array([start, lo_s, lo_v], dtype=np.uint8),
            np.array([end, hi_s, hi_v], dtype=np.uint8),
        )
        mask = cv2.bitwise_or(mask, part)
    return mask


def compute_hp_ratio(
    bgr_image: np.ndarray,
    hsv_lower: Iterable[int],
    hsv_upper: Iterable[int],
    min_column_fill: float = 0.3,
) -> tuple[float, np.ndarray]:
    """计算血条填充比例（0.0~1.0）。

    先按颜色得到掩码，再把每一列视为“已填充”当且仅当该列中超过
    min_column_fill 比例的像素命中掩码。这样可以抵抗单点高光、文字和
    边框噪点。返回值是 (比例, 掩码)。
    """
    if bgr_image is None:
        raise ValueError("图像为空")
    if bgr_image.ndim != 3 or bgr_image.shape[2] != 3:
        raise ValueError("需要 BGR 三通道图像")
    if bgr_image.shape[0] == 0 or bgr_image.shape[1] == 0:
        raise ValueError("图像尺寸为 0")

    # 1) 颜色筛选：只保留落在 HSV 范围内、像“血条填充色”的像素。
    hsv = cv2.cvtColor(bgr_image, cv2.COLOR_BGR2HSV)
    mask = build_hsv_mask(hsv, hsv_lower, hsv_upper)

    # 2) 按列判断：mask 是 0/255，除以 255 后求每列均值，
    #    也就是“这一列里有多大比例的像素命中血条颜色”。
    column_fill = mask.astype(np.float32).mean(axis=0) / 255.0
    filled_columns = column_fill >= float(min_column_fill)

    # 3) 已填充列占比就是血量比例。
    #    相比直接数像素，这能避免单点高光/文字/边框把比例抬得太高。
    total_columns = filled_columns.size
    ratio = float(filled_columns.sum() / total_columns) if total_columns else 0.0
    return ratio, mask


class HPStateMachine:
    """把连续血量读数转换为带节流和重生保护的 hp_drop/hp_restore 事件。"""

    def __init__(
        self,
        config: dict[str, Any],
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.smoothing_frames = int(config["smoothing_frames"])
        self.min_delta = float(config["min_delta"])
        self.event_cooldown_s = float(config["event_cooldown_s"])
        self.death_threshold = float(config["death_threshold"])
        self.respawn_jump = float(config["respawn_jump"])
        self.reset_after_invalid_s = float(config["reset_after_invalid_s"])
        self._wall_clock = wall_clock

        # _window：最近若干帧的原始比例，用来做中值滤波。
        self._window: deque[float] = deque(maxlen=self.smoothing_frames)
        # _reported：上一次“已经发出事件”的血量基准。
        #            冷却期间的新变化会相对这个基准累积，冷却结束后一次发出。
        self._reported: float | None = None
        # _prev：上一帧的平滑值，用来检测“突然大幅回升”（重生/回合重置）。
        self._prev: float | None = None
        # 是否已经进入死亡状态。
        self._dead = False
        # 上次发出事件的单调时间，用于冷却节流。
        self._last_emit = -math.inf
        # 连续无效输入开始的时间；超过阈值后重置基准。
        self._invalid_since: float | None = None

    def reset(self) -> None:
        """丢弃基准；下一帧有效读数会重新建立基准，不产生事件。"""
        self._window.clear()
        self._reported = None
        self._prev = None
        self._dead = False
        self._last_emit = -math.inf
        self._invalid_since = None

    def update(self, raw_ratio: float | None, now: float) -> list[HPEvent]:
        """输入当前帧血量比例和当前时间（单调钟），返回本轮要发送的事件。"""
        now = float(now)
        # None、NaN、无穷大等无效读数都走单独的超时重置逻辑。
        try:
            value = None if raw_ratio is None else float(raw_ratio)
        except (TypeError, ValueError):
            value = None
        if value is None or not math.isfinite(value):
            return self._handle_invalid(now)

        self._invalid_since = None
        raw = max(0.0, min(1.0, value))
        # 中值滤波：窗口太短时直接等于 raw；窗口长一些可以滤掉单帧尖刺。
        self._window.append(raw)
        smoothed = float(median(self._window))

        # 第一次有效读数（或重置后的第一帧）只建立基准，绝不产生事件。
        if self._reported is None or self._prev is None:
            self._reported = smoothed
            self._prev = smoothed
            return []

        # 与上一帧相比大幅上升，通常不是普通回血，而是重生/回合重置。
        # 同时，如果之前已经判定死亡且读数明显回升，也按重生处理。
        rise_since_last_frame = smoothed - self._prev
        # 死亡后回到高血量，或短时间内大幅度上升：按重生/回合重置处理，
        # 不发送 hp_restore，换一条命重新建立基准。
        if rise_since_last_frame > self.respawn_jump or (
            self._dead and smoothed > self.death_threshold + 0.05
        ):
            self._window.clear()
            self._window.append(raw)
            self._reported = smoothed
            self._prev = smoothed
            self._dead = False
            self._last_emit = -math.inf
            return []

        # 记录“这一帧刚刚死亡”。死亡瞬间仍允许发出最后一击的 hp_drop，
        # 之后直到重生前的波动都不再产生事件。
        was_dead = self._dead
        if smoothed <= self.death_threshold:
            self._dead = True
        just_died = (not was_dead) and self._dead

        if self._dead and not just_died:
            # 死亡状态下的微小波动不触发回血减免；真正重生由上面的分支处理。
            self._prev = smoothed
            return []

        events: list[HPEvent] = []
        # 冷却未到就只更新 _prev，不更新 _reported；
        # 下一次冷却结束时，delta 会自动包含这段时间的累计变化。
        if now - self._last_emit >= self.event_cooldown_s:
            delta = smoothed - self._reported
            if abs(delta) >= self.min_delta:
                events.append(
                    HPEvent(
                        type="hp_drop" if delta < 0 else "hp_restore",
                        hp_ratio=smoothed,
                        prev_ratio=self._reported,
                        delta=delta,
                        ts=self._wall_clock(),
                    )
                )
                # 只有真正发出事件时才推进上报基准。
                self._reported = smoothed
                self._last_emit = now

        self._prev = smoothed
        return events

    def _handle_invalid(self, now: float) -> list[HPEvent]:
        # 切出游戏、黑屏或截屏失败时，先记下开始时间；
        # 持续无效足够久后清空基准，防止切回游戏时把画面差异误判成扣血/回血。
        if self._invalid_since is None:
            self._invalid_since = now
        elif now - self._invalid_since >= self.reset_after_invalid_s:
            self.reset()
            self._invalid_since = now
        return []
