# -*- coding: utf-8 -*-
"""如鸢桌面图标识别与启动。仅在 Android 完成启动后执行。"""
from __future__ import annotations

import random
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Callable
import cv2
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "scripts" / "ruyuan" / "templates" / "ruyuan_icon.png"


def _run(console: str, *args: str, timeout: int = 20) -> str:
    result = subprocess.run(
        [str(console), *map(str, args)],
        capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode:
        raise RuntimeError((result.stderr or result.stdout or "雷电 ADB 命令失败").strip())
    return result.stdout.strip()


def _screenshot(console: str, index: int, work_dir: Path):
    remote = "/sdcard/zk_ruyuan_home.png"
    local = work_dir / f"home_{index}.png"
    _run(console, "adb", "--index", str(index), "--command",
         f"shell screencap -p {remote}", timeout=20)
    _run(console, "adb", "--index", str(index), "--command",
         f'pull {remote} "{local}"', timeout=25)
    frame = cv2.imdecode(np.fromfile(str(local), dtype=np.uint8), cv2.IMREAD_COLOR)
    if frame is None:
        raise RuntimeError("模拟器桌面截图解码失败")
    return frame


def _match_icon(frame, template, threshold=0.78):
    """多尺度模板匹配，适应不同模拟器分辨率和图标缩放。"""
    fh, fw = frame.shape[:2]
    th, tw = template.shape[:2]
    best = None
    for scale in (0.65, 0.75, 0.85, 0.95, 1.0, 1.1, 1.2, 1.35, 1.5, 1.7, 1.9, 2.1):
        nw, nh = int(tw * scale), int(th * scale)
        if nw < 18 or nh < 18 or nw > fw or nh > fh:
            continue
        resized = cv2.resize(template, (nw, nh), interpolation=cv2.INTER_AREA if scale < 1 else cv2.INTER_CUBIC)
        result = cv2.matchTemplate(frame, resized, cv2.TM_CCOEFF_NORMED)
        _, score, _, point = cv2.minMaxLoc(result)
        if best is None or score > best[0]:
            best = (float(score), point[0], point[1], nw, nh)
    if best is None or best[0] < threshold:
        return None
    score, x, y, width, height = best
    return x, y, width, height, score


def _foreground_component(console: str, index: int) -> str:
    try:
        output = _run(console, "adb", "--index", str(index), "--command",
                      "shell dumpsys activity activities", timeout=12)
    except Exception:
        return ""
    for line in output.splitlines():
        if "mResumedActivity" in line or "topResumedActivity" in line:
            return line.strip()
    return ""


def launch_ruyuan_from_home(
    console: str,
    index: int,
    stop_event,
    on_status: Callable[[str], None] | None = None,
    timeout: int = 240,
) -> bool:
    """等待桌面图标出现，随机点击图标内部，再验证前台 Activity 已离开桌面。"""
    report = on_status or (lambda _message: None)
    if not TEMPLATE.is_file():
        raise FileNotFoundError(f"如鸢图标模板不存在：{TEMPLATE}")
    template = cv2.imdecode(np.fromfile(str(TEMPLATE), dtype=np.uint8), cv2.IMREAD_COLOR)
    if template is None:
        raise RuntimeError("如鸢图标模板无法读取")

    work_dir = Path(tempfile.gettempdir()) / "zk_ruyuan"
    work_dir.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    last_click = 0.0
    clicked = False
    before_activity = ""

    while time.monotonic() < deadline and not stop_event.is_set():
        frame = _screenshot(console, index, work_dir)
        found = _match_icon(frame, template)
        if not clicked:
            if found:
                x, y, width, height, score = found
                # 在图标内部留出边缘，随机选择点击点。
                margin_x = max(3, int(width * 0.22))
                margin_y = max(3, int(height * 0.22))
                tx = random.randint(x + margin_x, x + width - margin_x)
                ty = random.randint(y + margin_y, y + height - margin_y)
                before_activity = _foreground_component(console, index)
                report(f"已识别如鸢图标（匹配度 {score:.2f}），正在点击")
                _run(console, "adb", "--index", str(index), "--command",
                     f"shell input tap {tx} {ty}", timeout=10)
                clicked = True
                last_click = time.monotonic()
            else:
                report("正在等待识别如鸢图标")
        else:
            activity = _foreground_component(console, index)
            # 以前台 Activity 不再是桌面，且图标从桌面消失作为启动验证。
            launcher_words = ("launcher", "Launcher", "systemui", "SystemUI")
            left_home = bool(activity and not any(word in activity for word in launcher_words))
            icon_gone = found is None
            if left_home and icon_gone:
                report("如鸢已打开，检测到前台界面切换")
                return True
            if time.monotonic() - last_click >= 18:
                if found:
                    x, y, width, height, score = found
                    tx = random.randint(x + max(3, int(width * .22)), x + width - max(3, int(width * .22)))
                    ty = random.randint(y + max(3, int(height * .22)), y + height - max(3, int(height * .22)))
                    _run(console, "adb", "--index", str(index), "--command",
                         f"shell input tap {tx} {ty}", timeout=10)
                    report("游戏尚未进入，重新点击如鸢图标")
                    last_click = time.monotonic()
                elif left_home:
                    report("图标已消失，正在确认游戏前台状态")
        stop_event.wait(2.0)

    if stop_event.is_set():
        report("收到停止指令，取消如鸢启动")
        return False
    raise TimeoutError("等待如鸢图标或验证游戏启动超时")
