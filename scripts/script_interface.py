# -*- coding: utf-8 -*-
"""通用游戏脚本接口与任务上下文。"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from threading import Event
from typing import Any, Callable


@dataclass
class TaskContext:
    """单台模拟器的一次任务运行上下文。"""
    emulator_index: int
    console_path: str
    config: dict[str, Any] = field(default_factory=dict)
    stop_event: Event = field(default_factory=Event)
    pause_event: Event = field(default_factory=Event)
    logger: Callable[[str], None] = print
    progress: Callable[[str, int, int], None] = lambda _task, _done, _total: None

    def check_control(self) -> bool:
        """等待暂停结束；返回 False 表示已请求停止。"""
        while self.pause_event.is_set() and not self.stop_event.is_set():
            self.stop_event.wait(0.2)
        return not self.stop_event.is_set()


class ScriptInterface(ABC):
    """兼容旧版脚本插件接口。"""
    @abstractmethod
    def metadata(self):
        raise NotImplementedError

    @abstractmethod
    def initialize(self, context):
        raise NotImplementedError

    @abstractmethod
    def execute(self, context, reporter):
        raise NotImplementedError

    @abstractmethod
    def request_stop(self):
        raise NotImplementedError


class GameTask(ABC):
    """一个可独立勾选的任务模块，例如新手引导或主线章节。"""
    task_id: str = ""
    task_name: str = ""

    @abstractmethod
    def run(self, context: TaskContext) -> dict[str, Any]:
        raise NotImplementedError
