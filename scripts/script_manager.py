# -*- coding: utf-8 -*-
"""游戏脚本模块发现、任务清单读取与勾选校验。

安全原则：只读取 game.json 元数据，不会自动 import 或执行游戏目录中的代码。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any


class ScriptManager:
    def __init__(self, games_dir: str | Path | None = None):
        self.games_dir = Path(games_dir) if games_dir else Path(__file__).parent / "games"

    @staticmethod
    def _read_json(path: Path) -> dict[str, Any]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise
        except Exception as exc:
            raise ValueError(f"配置文件读取失败：{path}：{exc}") from exc
        if not isinstance(data, dict):
            raise ValueError(f"配置文件格式错误：{path}")
        return data

    def list_games(self) -> list[dict[str, Any]]:
        self.games_dir.mkdir(parents=True, exist_ok=True)
        games = []
        for folder in sorted(self.games_dir.iterdir()):
            config_path = folder / "game.json"
            if not folder.is_dir() or not config_path.is_file():
                continue
            try:
                data = self._read_json(config_path)
                games.append({
                    "game_id": str(data.get("game_id") or folder.name),
                    "name": str(data.get("name") or folder.name),
                    "version": str(data.get("version") or "未标注"),
                    "path": str(folder),
                    "description": str(data.get("description") or ""),
                    "status": "可配置",
                })
            except Exception as exc:
                games.append({
                    "game_id": folder.name, "name": folder.name,
                    "version": "", "path": str(folder),
                    "description": str(exc), "status": "配置错误",
                })
        return games

    def get_game(self, game_id: str) -> dict[str, Any]:
        for game in self.list_games():
            if game["game_id"] == game_id:
                data = self._read_json(Path(game["path"]) / "game.json")
                data["_path"] = game["path"]
                return data
        raise KeyError(f"没有找到游戏模块：{game_id}")

    def list_tasks(self, game_id: str) -> list[dict[str, Any]]:
        game = self.get_game(game_id)
        tasks = game.get("tasks", [])
        if not isinstance(tasks, list):
            raise ValueError(f"{game_id} 的 tasks 必须是数组")
        normalized = []
        seen = set()
        for order, task in enumerate(tasks):
            if not isinstance(task, dict):
                continue
            task_id = str(task.get("task_id", "")).strip()
            if not task_id or task_id in seen:
                raise ValueError(f"{game_id} 存在空任务 ID 或重复任务 ID：{task_id}")
            seen.add(task_id)
            normalized.append({
                **task,
                "task_id": task_id,
                "name": str(task.get("name") or task_id),
                "group": str(task.get("group") or "其他任务"),
                "order": int(task.get("order", order)),
                "available": bool(task.get("available", False)),
            })
        return sorted(normalized, key=lambda item: (item["order"], item["task_id"]))

    def validate_selection(self, game_id: str, selected_task_ids: list[str]) -> list[dict[str, Any]]:
        """按 game.json 中的 order 返回勾选任务；不可用任务会明确报错。"""
        selected = set(map(str, selected_task_ids))
        if not selected:
            raise ValueError("请至少勾选一个任务")
        tasks = {item["task_id"]: item for item in self.list_tasks(game_id)}
        unknown = selected - set(tasks)
        if unknown:
            raise ValueError("存在未知任务：" + "、".join(sorted(unknown)))
        unavailable = [tasks[key]["name"] for key in selected if not tasks[key]["available"]]
        if unavailable:
            raise ValueError("以下任务尚未完成画面标定，暂不能运行：" + "、".join(sorted(unavailable)))
        return [item for item in sorted(tasks.values(), key=lambda x: (x["order"], x["task_id"])) if item["task_id"] in selected]

    # 兼容旧代码中的插件列表调用。
    def list_plugins(self):
        return [{"name": item["name"], "status": item["status"]} for item in self.list_games()]
