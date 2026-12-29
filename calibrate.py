"""交互式标定工具：框选血条区域、采样填充色并保存到 config.json。

标定分三步：
1. 截取当前全部显示器画面，拖拽框选血条；
2. 点击血条“已填充”部分的颜色，调节 HSV 容差和列填充阈值；
3. 按 s 把 region / hsv_lower / hsv_upper / min_column_fill 写回配置。

识别算法是颜色驱动的，所以这一步是首次使用前的必要步骤。
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import ImageGrab

from config import (
    ConfigError,
    DEFAULT_CONFIG_PATH,
    load_config,
    save_config,
)
from hpdetect import compute_hp_ratio
from winutil import enable_dpi_awareness, virtual_screen_origin

LOG = logging.getLogger("calibrate")


def grab_full_screen() -> tuple[np.ndarray, tuple[int, int]]:
    """截取虚拟屏幕，并返回画面左上角的屏幕坐标。"""
    image = ImageGrab.grab(all_screens=True)
    # RGB -> BGR；同时拿到虚拟屏幕原点，用于把窗口内坐标换算成屏幕绝对坐标。
    bgr = cv2.cvtColor(np.asarray(image.convert("RGB")), cv2.COLOR_RGB2BGR)
    return bgr, virtual_screen_origin()


def fit_to_display(image: np.ndarray, max_width: int = 1400, max_height: int = 800) -> tuple[np.ndarray, float]:
    """缩小全屏截图以便放进窗口；返回 (显示图像, 缩放比例)。"""
    height, width = image.shape[:2]
    # 只缩小不放大；selectROI 返回的是显示坐标，后面要除以 scale 还原。
    scale = min(1.0, max_width / max(width, 1), max_height / max(height, 1))
    if scale < 1.0:
        resized = cv2.resize(
            image,
            (max(1, int(round(width * scale))), max(1, int(round(height * scale)))),
            interpolation=cv2.INTER_AREA,
        )
        return resized, scale
    return image, 1.0


def noop(_value: int) -> None:
    pass


def calibrate(config_path: str | None) -> int:
    """交互式主流程：截屏 → 框选 → 取色 → 实时预览 → 保存。"""
    # 标定必须使用和 vision.py 相同的物理像素坐标，所以先开启 DPI 感知。
    enable_dpi_awareness()
    cfg = load_config(config_path)
    save_path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH

    print("正在截取当前全部显示器画面……")
    screen, origin = grab_full_screen()
    display, scale = fit_to_display(screen)

    window_select = "1. Select HP bar (drag, Enter to confirm, c to cancel)"
    cv2.namedWindow(window_select, cv2.WINDOW_AUTOSIZE)
    rect = cv2.selectROI(window_select, display, showCrosshair=True, fromCenter=False)
    cv2.destroyWindow(window_select)
    cv2.waitKey(1)

    if rect is None or rect[2] < 2 or rect[3] < 2:
        print("未选择有效区域，已取消。")
        return 1

    # selectROI 给出的是“缩放后显示图”里的坐标；先除以 scale 还原到全屏图，
    # 再裁剪出血条 ROI。最终保存时还要加上虚拟屏幕原点 origin。
    x0 = int(round(rect[0] / scale))
    y0 = int(round(rect[1] / scale))
    width = int(round(rect[2] / scale))
    height = int(round(rect[3] / scale))
    # 夹紧到全屏图范围内，防止拖到边缘时越界。
    x0 = max(0, min(x0, screen.shape[1] - 1))
    y0 = max(0, min(y0, screen.shape[0] - 1))
    width = max(1, min(width, screen.shape[1] - x0))
    height = max(1, min(height, screen.shape[0] - y0))
    roi = screen[y0 : y0 + height, x0 : x0 + width]

    # 血条通常很矮，放大预览是为了看清掩码；zoom 最大 6 倍。
    zoom = max(1, min(6, int(960 / max(width, 1))))
    preview_size = (width * zoom, height * zoom)
    window = "2. Click filled HP color; adjust sliders; s=save q=quit r=resample"
    cv2.namedWindow(window, cv2.WINDOW_AUTOSIZE)
    cv2.createTrackbar("H tol", window, 10, 89, noop)
    cv2.createTrackbar("S tol", window, 80, 255, noop)
    cv2.createTrackbar("V tol", window, 80, 255, noop)
    cv2.createTrackbar("Col fill %", window, 30, 100, noop)

    state: dict[str, Any] = {"sample": None}

    def on_mouse(event: int, x: int, y: int, flags: int, param: Any) -> None:
        # 鼠标坐标是放大预览里的坐标，除以 zoom 才是 roi 内的坐标。
        if event != cv2.EVENT_LBUTTONDOWN:
            return
        ox = max(0, min(int(x / zoom), width - 1))
        oy = max(0, min(int(y / zoom), height - 1))
        # 取点击点附近 5x5 区域的 HSV 中位数，避免单个噪点影响采样。
        patch = roi[
            max(0, oy - 2) : min(height, oy + 3),
            max(0, ox - 2) : min(width, ox + 3),
        ]
        if patch.size == 0:
            return
        hsv_patch = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV).reshape(-1, 3)
        # 取 HSV 中位数作为样本颜色，比只取单个像素更稳定。
        median = np.median(hsv_patch, axis=0)
        state["sample"] = tuple(int(round(float(v))) for v in median)
        print(f"已采样颜色 HSV={state['sample']}")

    cv2.setMouseCallback(window, on_mouse)

    print("操作说明：")
    print("1. 在窗口中点击血条“已填充”部分的颜色，可多次点击重新取色。")
    print("2. 拖动滑块调整容差和列填充阈值，直到预览中填充区域被标绿。")
    print("3. 按 s 保存配置，r 清除采样，q 或 ESC 退出且不保存。")

    lower: list[int] | None = None
    upper: list[int] | None = None
    ratio: float | None = None

    # 主预览循环：每轮根据滑块重新计算 HSV 范围、掩码和血量比例。
    while True:
        h_tol = cv2.getTrackbarPos("H tol", window)
        s_tol = cv2.getTrackbarPos("S tol", window)
        v_tol = cv2.getTrackbarPos("V tol", window)
        col_fill_pct = max(1, cv2.getTrackbarPos("Col fill %", window))
        min_column_fill = col_fill_pct / 100.0

        preview = cv2.resize(roi, preview_size, interpolation=cv2.INTER_NEAREST)
        sample = state["sample"]

        if sample is None:
            frame = preview.copy()
            cv2.putText(
                frame,
                "Click the filled HP bar color",
                (8, min(24, frame.shape[0] - 6)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.55,
                (0, 255, 255),
                1,
                cv2.LINE_AA,
            )
        else:
            hue, sat, val = sample
            # H 容差围绕采样值向两边展开并模 180；
            # 如果跨过 0/179，lower[0] > upper[0]，build_hsv_mask 会按环绕处理。
            lower = [
                (hue - h_tol) % 180,
                max(0, sat - s_tol),
                max(0, val - v_tol),
            ]
            upper = [
                (hue + h_tol) % 180,
                min(255, sat + s_tol),
                min(255, val + v_tol),
            ]
            ratio, mask = compute_hp_ratio(roi, lower, upper, min_column_fill)
            mask_preview = cv2.resize(mask, preview_size, interpolation=cv2.INTER_NEAREST)
            frame = preview.copy()
            # 把命中的像素用绿色半透明覆盖，方便肉眼判断阈值是否合适。
            hit = mask_preview > 0
            if np.any(hit):
                frame[hit] = (
                    frame[hit].astype(np.float32) * 0.45
                    + np.array([0, 255, 0], dtype=np.float32) * 0.55
                ).astype(np.uint8)
            cv2.putText(
                frame,
                f"ratio={ratio:.3f}  HSV lo={lower} hi={upper}",
                (8, min(24, frame.shape[0] - 6)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.5,
                (0, 255, 255),
                1,
                cv2.LINE_AA,
            )

        cv2.imshow(window, frame)
        key = cv2.waitKey(30) & 0xFF
        if key in (ord("q"), 27):
            print("退出且不保存。")
            break
        if key == ord("r"):
            state["sample"] = None
            continue
        if key == ord("s"):
            if sample is None or lower is None or upper is None:
                print("请先点击血条填充部分取色，再保存。")
                continue
            # region 保存为虚拟屏幕绝对坐标（origin + 框选位置）。
            cfg["vision"]["region"] = {
                "left": int(origin[0] + x0),
                "top": int(origin[1] + y0),
                "width": int(width),
                "height": int(height),
            }
            cfg["vision"]["hsv_lower"] = lower
            cfg["vision"]["hsv_upper"] = upper
            cfg["vision"]["min_column_fill"] = min_column_fill
            save_config(save_path, cfg)
            print("已保存到", save_path)
            print(
                json.dumps(
                    {
                        "region": cfg["vision"]["region"],
                        "hsv_lower": lower,
                        "hsv_upper": upper,
                        "min_column_fill": min_column_fill,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            break

    cv2.destroyAllWindows()
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="标定血条区域与颜色")
    parser.add_argument("--config", default=None, help="配置文件路径，默认 config.json")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        # 统一在这里捕获配置错误和其他未预期异常，给用户一个明确的退出码。
        return calibrate(args.config)
    except ConfigError as exc:
        print(f"配置错误: {exc}")
        return 2
    except Exception as exc:
        LOG.exception("标定失败: %s", exc)
        print(f"标定失败: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
