# -*- coding: utf-8 -*-
"""如鸢新手引导自动化。

当前按用户录屏中已核对的开局流程执行：
登录弹窗 -> 公告 -> 开始游戏/剧情 -> 剧情自动推进 ->
按录屏路线选择选项 -> 到达屋顶地图教学边界。

识别优先使用屏幕图像结构与颜色，不依赖固定分辨率坐标；
无法确认界面或选项时保存诊断截图并停止，不盲点。
"""
from __future__ import annotations

import json
import random
import re
import subprocess
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

try:
    import cv2
    import numpy as np
except Exception:
    cv2 = None
    np = None


ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = ROOT / "scripts" / "games" / "ruyuan" / "guide" / "config.json"


@dataclass
class UiNode:
    text: str
    bounds: tuple[int, int, int, int]


class RuYuanScript:
    """单台雷电模拟器上的如鸢任务执行器。"""

    def __init__(
        self,
        emulator_index: int,
        console_path: str,
        config_path: str | Path | None = None,
        on_log: Optional[Callable[[str], None]] = None,
        stop_event: Optional[threading.Event] = None,
        pause_event: Optional[threading.Event] = None,
        task_ids: Optional[list[str]] = None,
        task_options: Optional[dict] = None,
    ):
        self.index = int(emulator_index)
        self.console = Path(console_path)
        self.config_path = Path(config_path or DEFAULT_CONFIG)
        self.on_log = on_log or (lambda _msg: None)
        self.stop_event = stop_event or threading.Event()
        self.pause_event = pause_event or threading.Event()
        self.task_ids = list(task_ids or ["guide_new_player"])
        self.task_options = dict(task_options or {})
        self.config = self._load_config()
        self.last_frame = None
        self.last_action = 0.0
        self.stage = "检查模拟器"
        self._tmp = Path(tempfile.gettempdir()) / "zk_ruyuan"
        self._tmp.mkdir(parents=True, exist_ok=True)
        self.route_index = 0
        self.route = self.config.get("guide_route", [])

    def _log(self, message: str):
        self.on_log(f"[如鸢][模拟器{self.index}] {message}")

    def _load_config(self):
        defaults = {
            "poll_interval": 0.8,
            "action_cooldown": 0.9,
            "max_retries": 3,
            "unknown_screen_limit": 35,
            "random_offset_px": 4,
            "stop_on_unknown_option": True,
            "guide_route": [
                {"option_count": 2, "index": 1, "label": "询问召自己入宫的原因"},
                {"option_count": 2, "index": 1, "label": "好奇这竹简的来历"},
                {"option_count": 1, "index": 0, "label": "熄灭烛火"},
            ],
        }
        if not self.config_path.exists():
            return defaults
        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("配置根节点必须是对象")
            return {**defaults, **data}
        except Exception as exc:
            raise ValueError(f"脚本配置文件无法读取：{exc}") from exc

    def _command(self, *args, timeout=20):
        result = subprocess.run(
            [str(self.console), *map(str, args)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode:
            raise RuntimeError((result.stderr or result.stdout or "雷电命令失败").strip())
        return result.stdout.strip()

    def _adb(self, command: str, timeout=20):
        return self._command("adb", "--index", self.index, "--command", command, timeout=timeout)

    def _check_running(self):
        output = self._command("isrunning", "--index", self.index, timeout=10)
        if output.strip().lower() != "running":
            raise RuntimeError("模拟器当前未运行")

    def screenshot(self):
        if cv2 is None or np is None:
            raise RuntimeError("缺少 OpenCV/NumPy，请安装 requirements.txt 中的依赖")
        remote = "/sdcard/zk_ruyuan_screen.png"
        local = self._tmp / f"screen_{self.index}.png"
        self._adb(f"shell screencap -p {remote}", timeout=15)
        self._adb(f'pull {remote} "{local}"', timeout=20)
        if not local.is_file():
            raise RuntimeError("截图文件未生成")
        frame = cv2.imdecode(np.fromfile(str(local), dtype=np.uint8), cv2.IMREAD_COLOR)
        if frame is None:
            raise RuntimeError("截图解码失败")
        self.last_frame = frame
        return frame

    def save_diagnostic_screenshot(self, tag="unknown"):
        if cv2 is None or self.last_frame is None:
            return ""
        folder = self._tmp / "diagnostics"
        folder.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        path = folder / f"ruyuan_{self.index}_{tag}_{stamp}.png"
        if not cv2.imwrite(str(path), self.last_frame):
            return ""
        return str(path)

    def tap(self, x: int, y: int):
        frame = self.last_frame if self.last_frame is not None else self.screenshot()
        height, width = frame.shape[:2]
        radius = int(self.config.get("random_offset_px", 4))
        tx = max(1, min(width - 2, int(x) + random.randint(-radius, radius)))
        ty = max(1, min(height - 2, int(y) + random.randint(-radius, radius)))
        self._adb(f"shell input tap {tx} {ty}", timeout=10)
        self.last_action = time.monotonic()
        self._log("已执行图像识别点击")

    def tap_ratio(self, x_ratio: float, y_ratio: float):
        frame = self.last_frame if self.last_frame is not None else self.screenshot()
        h, w = frame.shape[:2]
        self.tap(int(w * x_ratio), int(h * y_ratio))

    def ui_nodes(self):
        remote = "/sdcard/zk_ruyuan_ui.xml"
        local = self._tmp / f"ui_{self.index}.xml"
        try:
            self._adb(f"shell uiautomator dump {remote}", timeout=12)
            self._adb(f'pull {remote} "{local}"', timeout=15)
        except Exception:
            return []
        if not local.exists():
            return []
        try:
            root = ET.parse(str(local)).getroot()
        except Exception:
            return []
        nodes = []
        for node in root.iter("node"):
            text = (node.attrib.get("text") or node.attrib.get("content-desc") or "").strip()
            match = re.fullmatch(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", node.attrib.get("bounds", ""))
            if text and match:
                nodes.append(UiNode(text, tuple(map(int, match.groups()))))
        return nodes

    def _find_choice_buttons(self, frame):
        """识别剧情选项的横向浅金色按钮，返回从上到下排序的中心点。"""
        hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
        h, w = frame.shape[:2]
        y1, y2 = int(h * 0.38), int(h * 0.84)
        roi = hsv[y1:y2, int(w * 0.04):int(w * 0.96)]
        # 选项按钮为高亮、低至中饱和的暖白/浅金色；背景有暗化遮罩。
        mask = cv2.inRange(
            roi,
            np.array([8, 0, 175], dtype=np.uint8),
            np.array([45, 145, 255], dtype=np.uint8),
        )
        kernel_w = max(11, int(w * 0.045))
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (kernel_w, 3))
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel, iterations=2)
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        found = []
        x_offset = int(w * 0.04)
        for contour in contours:
            x, y, bw, bh = cv2.boundingRect(contour)
            aspect = bw / max(1, bh)
            if bw < w * 0.58 or bh < h * 0.025 or bh > h * 0.085 or aspect < 5.0:
                continue
            if y + y1 < h * 0.40 or y + y1 > h * 0.82:
                continue
            found.append((x_offset + x + bw // 2, y1 + y + bh // 2, bw, bh))
        found.sort(key=lambda item: item[1])
        # 合并同一按钮因边框/填充产生的重复轮廓。
        unique = []
        for item in found:
            if not unique or abs(item[1] - unique[-1][1]) > h * 0.035:
                unique.append(item)
            elif item[2] > unique[-1][2]:
                unique[-1] = item
        return [(item[0], item[1]) for item in unique[:4]]

    def _find_blue_login_button(self, frame):
        hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
        h, w = frame.shape[:2]
        mask = cv2.inRange(
            hsv,
            np.array([88, 75, 90], dtype=np.uint8),
            np.array([135, 255, 255], dtype=np.uint8),
        )
        mask = cv2.morphologyEx(
            mask, cv2.MORPH_CLOSE,
            cv2.getStructuringElement(cv2.MORPH_RECT, (max(9, w // 35), 5)),
            iterations=2,
        )
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        candidates = []
        for contour in contours:
            x, y, bw, bh = cv2.boundingRect(contour)
            if bw >= w * 0.25 and bh >= h * 0.025 and bw / max(1, bh) >= 2.5:
                if h * 0.25 <= y <= h * 0.75:
                    candidates.append((bw * bh, x + bw // 2, y + bh // 2))
        if not candidates:
            return None
        _, x, y = max(candidates)
        return x, y

    def _find_map_forward(self, frame):
        """识别录屏末尾地图教学中的蓝色高亮前进节点。"""
        hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
        h, w = frame.shape[:2]
        mask = cv2.inRange(
            hsv,
            np.array([85, 55, 95], dtype=np.uint8),
            np.array([135, 255, 255], dtype=np.uint8),
        )
        mask[:int(h * 0.30), :] = 0
        mask[int(h * 0.86):, :] = 0
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        candidates = []
        for contour in contours:
            x, y, bw, bh = cv2.boundingRect(contour)
            if bw >= w * 0.16 and bh >= h * 0.12 and x > w * 0.18 and x < w * 0.72:
                candidates.append((bw * bh, x + bw // 2, y + bh // 2))
        if not candidates:
            return None
        _, x, y = max(candidates)
        return x, y

    def _has_dialogue_advance(self, frame):
        """检查剧情界面右下方圆形推进控件；避免在任意背景上盲点。"""
        h, w = frame.shape[:2]
        x1, x2 = int(w * 0.70), int(w * 0.98)
        y1, y2 = int(h * 0.70), int(h * 0.89)
        gray = cv2.cvtColor(frame[y1:y2, x1:x2], cv2.COLOR_BGR2GRAY)
        circles = cv2.HoughCircles(
            gray, cv2.HOUGH_GRADIENT, dp=1.2, minDist=max(12, int(h * 0.025)),
            param1=85, param2=18,
            minRadius=max(6, int(h * 0.010)),
            maxRadius=max(12, int(h * 0.032)),
        )
        if circles is None:
            return False
        for cx, cy, radius in circles[0]:
            absolute_x = x1 + cx
            absolute_y = y1 + cy
            if absolute_x >= w * 0.80 and h * 0.74 <= absolute_y <= h * 0.86:
                return True
        return False

    def _looks_like_notice(self, frame):
        """识别被暗化背景衬托的大公告面板，或全白的用户中心页。"""
        h, w = frame.shape[:2]
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        roi = gray[int(h * 0.14):int(h * 0.90), int(w * 0.05):int(w * 0.95)]
        bright_ratio = float(np.count_nonzero(roi > 205)) / float(roi.size or 1)
        center_mean = float(np.mean(roi))
        corners = np.concatenate([
            gray[:int(h * 0.12), :int(w * 0.18)].reshape(-1),
            gray[:int(h * 0.12), int(w * 0.82):].reshape(-1),
            gray[int(h * 0.90):, :int(w * 0.18)].reshape(-1),
            gray[int(h * 0.90):, int(w * 0.82):].reshape(-1),
        ])
        outside_mean = float(np.mean(corners)) if corners.size else center_mean
        # 公告弹窗：面板明显亮于被遮罩压暗的背景。
        if bright_ratio > 0.26 and center_mean - outside_mean > 38:
            return True
        # 用户中心页：整个页面近乎纯白，四角也同样明亮。
        return center_mean > 210 and bright_ratio > 0.72

    def _find_start_logo(self, frame):
        """检测开始界面中央圆形游戏标识。"""
        h, w = frame.shape[:2]
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        roi_y1, roi_y2 = int(h * 0.08), int(h * 0.55)
        roi = gray[roi_y1:roi_y2, int(w * 0.12):int(w * 0.88)]
        circles = cv2.HoughCircles(
            roi, cv2.HOUGH_GRADIENT, dp=1.25, minDist=max(25, int(w * 0.18)),
            param1=90, param2=32,
            minRadius=max(25, int(min(w, h) * 0.10)),
            maxRadius=max(40, int(min(w, h) * 0.25)),
        )
        return circles is not None

    def _wait_while_paused(self):
        while self.pause_event.is_set() and not self.stop_event.is_set():
            self.stop_event.wait(0.2)

    def _wait_for_action(self):
        self._wait_while_paused()
        cooldown = float(self.config.get("action_cooldown", 0.9))
        remain = cooldown - (time.monotonic() - self.last_action)
        if remain > 0:
            self.stop_event.wait(remain)

    def _safe_stop(self, reason, tag):
        self._log(reason)
        saved = self.save_diagnostic_screenshot(tag)
        if saved:
            self._log(f"诊断截图已保存：{saved}")
        return {"success": False, "reason": tag, "screenshot": saved}

    def _run_guide(self):
        idle = 0
        retries = 0
        game_icon_checked = False
        self._log("开始执行已标定的新手引导开局流程")
        while not self.stop_event.is_set():
            self._wait_while_paused()
            if self.stop_event.is_set():
                break
            try:
                frame = self.screenshot()
                h, w = frame.shape[:2]

                # 如果模拟器仍停留在 Android 桌面，优先通过无障碍节点查找“如鸢”图标。
                # 仅点击名称完全匹配的游戏图标，不使用桌面固定坐标。
                if not game_icon_checked:
                    game_icon_checked = True
                    for node in self.ui_nodes():
                        if node.text.strip() in ("如鸢", "如鸢游戏"):
                            x1, y1, x2, y2 = node.bounds
                            self._wait_for_action()
                            self.tap((x1 + x2) // 2, (y1 + y2) // 2)
                            self._log("在模拟器桌面识别到“如鸢”图标，已启动游戏")
                            self.stop_event.wait(5.0)
                            frame = self.screenshot()
                            h, w = frame.shape[:2]
                            break

                # 登录弹窗：识别蓝色登录按钮，不输入或读取账号密码。
                login_button = self._find_blue_login_button(frame)
                if login_button:
                    self._wait_for_action()
                    self.tap(*login_button)
                    self._log("识别到登录弹窗，已点击登录按钮")
                    idle = 0
                    retries = 0
                    self.stop_event.wait(1.5)
                    continue

                # 公告弹窗：仅在检测到大面积公告样式面板时发送返回键。
                if self._looks_like_notice(frame):
                    self._wait_for_action()
                    self._adb("shell input keyevent 4", timeout=8)
                    self.last_action = time.monotonic()
                    self._log("识别到公告弹窗，已尝试关闭")
                    idle = 0
                    self.stop_event.wait(1.0)
                    continue

                # 录屏已确认的三次选择，按出现顺序选择固定攻略路线。
                choices = self._find_choice_buttons(frame)
                if choices:
                    if self.route_index >= len(self.route):
                        return self._safe_stop(
                            "出现了录屏路线之外的新剧情选项，已暂停，等待补充攻略路线。",
                            "unknown_choice",
                        )
                    route = self.route[self.route_index]
                    expected_count = int(route.get("option_count", -1))
                    choice_index = int(route.get("index", -1))
                    if len(choices) != expected_count or not 0 <= choice_index < len(choices):
                        return self._safe_stop(
                            "剧情选项数量与已标定攻略不一致，已暂停，避免误选。",
                            "route_mismatch",
                        )
                    self._wait_for_action()
                    self.tap(*choices[choice_index])
                    self._log(
                        "按固定攻略选择：{}（第 {}/{} 个选项）".format(
                            route.get("label", "已配置选项"),
                            self.route_index + 1,
                            len(self.route),
                        )
                    )
                    self.route_index += 1
                    idle = 0
                    retries = 0
                    self.stop_event.wait(1.2)
                    continue

                # 到达录屏最后一帧中的屋顶地图教学时，作为本段脚本的安全终点。
                map_forward = self._find_map_forward(frame)
                if map_forward and self.route_index >= len(self.route):
                    self._log("已到达录屏覆盖终点：屋顶地图的「前进」教学节点。")
                    self._log("当前新手引导开局段完成；未擅自推进录屏之外的关卡。")
                    return {"success": True, "completed": True, "boundary": "roof_map_forward"}

                # 游戏开始页：检测到中央圆形标识后，点击底部开始区域。
                if self._find_start_logo(frame):
                    self._wait_for_action()
                    self.tap_ratio(0.50, 0.88)
                    self._log("识别到游戏开始界面，已点击开始区域")
                    idle = 0
                    self.stop_event.wait(1.5)
                    continue

                # 剧情推进：只有检测到右下角圆形推进控件时才点击。
                if self._has_dialogue_advance(frame):
                    self._wait_for_action()
                    self.tap_ratio(0.87, 0.80)
                    self._log("识别到剧情推进控件，自动推进")
                    idle = 0
                    retries = 0
                    self.stop_event.wait(float(self.config.get("poll_interval", 0.8)))
                    continue

                idle += 1
                if idle in (5, 12, 20):
                    self._log("正在等待可识别的游戏界面……")
                if idle >= int(self.config.get("unknown_screen_limit", 35)):
                    return self._safe_stop(
                        "长时间未识别到已标定界面，脚本安全停止。",
                        "unknown_screen",
                    )
                self.stop_event.wait(float(self.config.get("poll_interval", 0.8)))

            except Exception as exc:
                retries += 1
                self._log(f"本轮识别/操作异常（{retries}）：{exc}")
                if retries >= int(self.config.get("max_retries", 3)):
                    return self._safe_stop("连续识别异常达到上限，脚本已停止。", "runtime_error")
                self.stop_event.wait(min(2 * retries, 8))

        self._log("收到停止指令，脚本已停止")
        return {"success": True, "stopped": True}

    def run(self):
        self._check_running()
        if not self.task_ids:
            raise ValueError("中控没有下发可执行任务")
        unsupported = [task for task in self.task_ids if task != "guide_new_player"]
        if unsupported:
            raise ValueError(
                "以下任务尚未完成录屏标定，暂不能执行：" + "、".join(unsupported)
            )
        if "guide_new_player" not in self.task_ids:
            raise ValueError("当前没有选择已标定的新手引导任务")
        return self._run_guide()
