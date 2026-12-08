# -*- coding: utf-8 -*-
"""通用图色识别基础函数。仅提供识别，不在这里执行点击。"""
from __future__ import annotations

try:
    import cv2
    import numpy as np
except Exception:
    cv2 = None
    np = None


def require_vision():
    if cv2 is None or np is None:
        raise RuntimeError("图色识别依赖缺失，请安装项目 requirements.txt 中的 OpenCV 和 NumPy")


def find_template(frame, template, threshold=0.86, roi=None):
    """在截图或 ROI 中匹配模板，返回中心点和置信度；未命中返回 None。"""
    require_vision()
    if frame is None or template is None:
        return None
    x_offset = y_offset = 0
    search = frame
    if roi is not None:
        x1, y1, x2, y2 = map(int, roi)
        search = frame[y1:y2, x1:x2]
        x_offset, y_offset = x1, y1
    fh, fw = search.shape[:2]
    th, tw = template.shape[:2]
    if th > fh or tw > fw:
        return None
    result = cv2.matchTemplate(search, template, cv2.TM_CCOEFF_NORMED)
    _, score, _, point = cv2.minMaxLoc(result)
    if float(score) < float(threshold):
        return None
    return (x_offset + point[0] + tw // 2, y_offset + point[1] + th // 2, float(score))


def color_ratio(frame, lower_hsv, upper_hsv, roi=None):
    """返回 HSV 指定范围内像素比例，可用于按钮/状态颜色判定。"""
    require_vision()
    if frame is None:
        return 0.0
    image = frame
    if roi is not None:
        x1, y1, x2, y2 = map(int, roi)
        image = image[y1:y2, x1:x2]
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    lower = np.array(lower_hsv, dtype=np.uint8)
    upper = np.array(upper_hsv, dtype=np.uint8)
    mask = cv2.inRange(hsv, lower, upper)
    return float(cv2.countNonZero(mask)) / float(mask.size or 1)
