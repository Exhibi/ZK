
import threading
import time

import core.database as database

from PySide6.QtCore import Qt, Signal, QThread, QObject, QTimer
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QLabel,
    QPushButton, QTabWidget, QTableWidget, QTableWidgetItem,
    QLineEdit, QComboBox, QMessageBox, QPlainTextEdit,
    QFrame, QFormLayout, QDialog, QDialogButtonBox, QMenu,
    QAbstractItemView, QFileDialog, QProgressDialog, QGroupBox, QCheckBox
)

from core.logger import log
from master.server import MasterServer
from agent.client import AgentClient
from agent.emulator import list_emulators, find_console
from agent.ruyuan_script import RuYuanScript
from scripts.script_manager import ScriptManager
from .theme import STYLE


STATUSES = [
    "待用账号", "在线账号", "完成账号",
    "异常账号", "卖出账号", "其他账号",
]

ERROR_TYPES = [
    "执行失败", "账号封禁", "登录失败",
    "网络异常", "模拟器异常", "其他",
]


class Bus(QObject):
    event = Signal(str, object)


class BackgroundWorker(QThread):
    def __init__(self, function, *args, **kwargs):
        super().__init__()
        self.function = function
        self.args = args
        self.kwargs = kwargs
        self.success = False
        self.result = None
        self.error = None

    def run(self):
        try:
            self.result = self.function(*self.args, **self.kwargs)
            self.success = True
        except Exception as exc:
            self.error = str(exc)


class AccountImportWorker(QThread):
    progress = Signal(int, int, str)

    def __init__(self, file_path):
        super().__init__()
        self.file_path = file_path
        self._cancel_event = threading.Event()
        self.result = None

    def cancel(self):
        self._cancel_event.set()

    def is_cancelled(self):
        return self._cancel_event.is_set()

    @staticmethod
    def read_text(file_path):
        with open(file_path, "rb") as f:
            raw = f.read()

        for encoding in ("utf-8-sig", "gb18030", "utf-16"):
            try:
                return raw.decode(encoding)
            except UnicodeDecodeError:
                continue

        return raw.decode("utf-8", errors="replace")

    @staticmethod
    def parse_lines(content):
        records = []
        errors = []

        for line_number, raw_line in enumerate(content.splitlines(), 1):
            line = raw_line.strip()

            if not line or line.startswith("#"):
                continue

            if "----" in line:
                parts = line.split("----", 2)
            elif "\t" in line:
                parts = line.split("\t", 2)
            else:
                errors.append(f"第 {line_number} 行：格式不正确")
                continue

            if len(parts) < 2:
                errors.append(f"第 {line_number} 行：缺少密码")
                continue

            account = parts[0].strip()
            password = parts[1].strip()
            remark = parts[2].strip() if len(parts) >= 3 else ""

            if not account:
                errors.append(f"第 {line_number} 行：账号为空")
                continue

            if not password:
                errors.append(f"第 {line_number} 行：密码为空")
                continue

            records.append({
                "account": account,
                "password": password,
                "remark": remark,
                "line": line_number,
            })

        return records, errors

    def run(self):
        result = {
            "success": 0, "duplicate": 0, "failed": 0,
            "cancelled": False, "errors": [],
        }

        try:
            content = self.read_text(self.file_path)
            records, parse_errors = self.parse_lines(content)
            result["errors"].extend(parse_errors)
            result["failed"] += len(parse_errors)

            if not records:
                self.result = result
                return

            existing_rows = database.list_accounts()
            existing_accounts = {
                str(item.get("account", "")).strip().lower()
                for item in existing_rows
            }

            total = len(records)
            last_progress_time = 0
            index = 0

            for index, item in enumerate(records, 1):
                if self.is_cancelled():
                    result["cancelled"] = True
                    break

                account = item["account"]
                account_key = account.lower()

                if account_key in existing_accounts:
                    result["duplicate"] += 1
                else:
                    try:
                        database.add_account(
                            account, item["password"], item["remark"]
                        )
                        existing_accounts.add(account_key)
                        result["success"] += 1
                    except Exception as exc:
                        error_text = str(exc)

                        if any(word in error_text.lower() for word in (
                            "unique", "duplicate", "重复", "已存在"
                        )):
                            result["duplicate"] += 1
                        else:
                            result["failed"] += 1
                            result["errors"].append(
                                f"第 {item['line']} 行账号 {account}：{error_text}"
                            )

                now = time.monotonic()

                if (
                    index == total or index % 20 == 0
                    or now - last_progress_time >= 0.15
                ):
                    self.progress.emit(
                        index, total, f"正在处理 {index}/{total}"
                    )
                    last_progress_time = now

            self.progress.emit(
                min(index, total),
                total,
                "导入任务已取消" if result["cancelled"] else "导入任务处理完成"
            )

        except Exception as exc:
            result["fatal_error"] = str(exc)

        self.result = result


class EmulatorAccountWorker(QThread):
    progress = Signal(str)
    finished_result = Signal(list, list, str)

    def __init__(self, client, already_requested):
        super().__init__()
        self.client = client
        self.already_requested = set(already_requested)

    def run(self):
        emulator_rows = []
        messages = []
        error_text = ""

        try:
            emulators = list_emulators()

            for emulator in emulators:
                name = emulator["name"]
                index = emulator["index"]

                row = {
                    "index": index,
                    "name": name,
                    "started": emulator["started"],
                    "account": "",
                    "status": "未领取",
                }

                if name in self.already_requested:
                    row["status"] = "已领取"
                    emulator_rows.append(row)
                    continue

                self.progress.emit(f"模拟器 {name} 正在请求账号……")

                try:
                    account_info = self.client.request_account(name)

                    if account_info:
                        account_name = str(account_info.get("account", ""))
                        row["account"] = account_name
                        row["status"] = "已领取"
                        self.already_requested.add(name)
                        messages.append(f"{name} 已领取账号：{account_name}")
                    else:
                        row["status"] = "暂无可用账号"
                        messages.append(f"{name} 暂无可用账号")

                except Exception as exc:
                    row["status"] = "请求失败"
                    messages.append(f"{name} 请求失败：{exc}")

                emulator_rows.append(row)

        except Exception as exc:
            error_text = str(exc)

        self.finished_result.emit(
            emulator_rows, messages, error_text
        )




class RuYuanScriptWorker(QThread):
    message = Signal(str)
    result_ready = Signal(int, object)

    def __init__(self, emulator_index, console_path, task_ids=None, task_options=None):
        super().__init__()
        self.emulator_index = int(emulator_index)
        self.console_path = str(console_path)
        self.task_ids = list(task_ids or ["guide_new_player"])
        self.task_options = dict(task_options or {})
        self.stop_event = threading.Event()
        self.pause_event = threading.Event()

    def stop(self):
        self.stop_event.set()

    def pause(self):
        self.pause_event.set()

    def resume(self):
        self.pause_event.clear()

    def run(self):
        try:
            engine = RuYuanScript(
                self.emulator_index,
                self.console_path,
                on_log=self.message.emit,
                stop_event=self.stop_event,
                pause_event=self.pause_event,
                task_ids=self.task_ids,
                task_options=self.task_options,
            )
            result = engine.run()
        except Exception as exc:
            result = {"success": False, "reason": str(exc)}
            self.message.emit(
                f"[如鸢][模拟器{self.emulator_index}] 脚本启动失败：{exc}"
            )
        self.result_ready.emit(self.emulator_index, result)


class MainWindow(QMainWindow):
    def __init__(self, cfg, mode):
        super().__init__()

        if mode not in ("master", "agent", "both"):
            raise ValueError(f"不支持的运行模式：{mode}")

        self.cfg = cfg
        self.mode = mode
        self.server = None
        self.client = None

        self.account_tables = {}
        self.search_inputs = {}
        self.stat_labels = {}

        self._workers = set()
        self._worker_callbacks = {}

        self._db_ready = False
        self._refreshing = False
        self._refresh_pending = False
        self._refresh_scheduled = False

        self._batch_busy = False
        self._db_write_busy = False

        self._all_accounts = []
        self._all_agents = []
        self._emulator_status_by_agent = {}

        self._import_worker = None
        self._import_dialog = None

        self._agent_connected = False
        self._emulator_worker = None
        self._requested_emulators = set()
        self._emulator_rows = []
        self._script_workers = {}

        # 双端模式的启动保护
        self._agent_start_requested = False
        self._master_listening = False
        self._closing = False

        self.bus = Bus()
        self.bus.event.connect(self.on_network_event)

        mode_titles = {
            "master": "主控模式",
            "agent": "辅助端",
            "both": "中控 + 本机辅助模式",
        }

        if mode == "agent":
            self.setWindowTitle("辅助端")
        else:
            self.setWindowTitle("雷电模拟器局域网中控 V2.2 - " + mode_titles[mode])
        self.resize(1450, 850)
        self.setMinimumSize(1150, 700)
        self.setStyleSheet(STYLE)

        self.build_ui()
        self.net_label.setText("数据库初始化中……")

        self.run_background(
            database.init_db,
            on_success=self.after_database_ready,
            on_error=self.database_init_failed
        )

        self.emulator_timer = QTimer(self)
        self.emulator_timer.setInterval(30000)
        self.emulator_timer.timeout.connect(self.scan_emulators)

    # ---------------- 模式判断 ----------------

    def is_master_mode(self):
        return self.mode in ("master", "both")

    def is_agent_mode(self):
        return self.mode in ("agent", "both")

    # ---------------- 后台任务 ----------------

    def run_background(
        self, function, *args,
        on_success=None, on_error=None, **kwargs
    ):
        worker = BackgroundWorker(function, *args, **kwargs)
        self._workers.add(worker)
        self._worker_callbacks[worker] = (on_success, on_error)
        worker.finished.connect(
            lambda w=worker: self.on_worker_finished(w)
        )
        worker.start()
        return worker

    def on_worker_finished(self, worker):
        callbacks = self._worker_callbacks.pop(worker, (None, None))
        self._workers.discard(worker)
        on_success, on_error = callbacks

        try:
            if worker.success:
                if on_success:
                    on_success(worker.result)
            else:
                if on_error:
                    on_error(worker.error)
                else:
                    self.write_log(f"后台任务失败：{worker.error}", "error")
        except Exception as exc:
            self.write_log(f"处理后台任务结果失败：{exc}", "error")

        worker.deleteLater()

    # ---------------- 主界面 ----------------

    def build_ui(self):
        root = QWidget()
        self.setCentralWidget(root)

        outer = QVBoxLayout(root)
        outer.setContentsMargins(18, 15, 18, 12)
        outer.setSpacing(10)

        top = QHBoxLayout()

        title = QLabel("辅助端" if self.mode == "agent" else "雷电模拟器中控")
        title.setStyleSheet(
            "font-size:24px;font-weight:700;color:#17345c;"
        )

        mode_titles = {
            "master": "主控中心",
            "agent": "辅助端",
            "both": "中控 + 本机辅助端",
        }

        self.mode_label = QLabel(mode_titles[self.mode])
        self.mode_label.setStyleSheet(
            "color:#2563eb;font-weight:600;font-size:14px;"
        )

        self.net_label = QLabel("网络：初始化")

        top.addWidget(title)
        top.addWidget(self.mode_label)
        top.addStretch()
        top.addWidget(self.net_label)
        outer.addLayout(top)

        if self.is_master_mode():
            self.build_master_ui(outer)

            # 双端模式：把原有辅助端界面加入中控标签页
            if self.mode == "both":
                self.build_agent_tab()

        else:
            self.build_agent_ui(outer)

        outer.addWidget(QLabel("运行日志"))

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(1500)
        self.log_view.setFixedHeight(90)
        outer.addWidget(self.log_view)

        bottom = QHBoxLayout()
        bottom.addWidget(QLabel("局域网中控 V2.2"))
        bottom.addStretch()
        bottom.addWidget(QLabel("游戏脚本执行：暂未启用"))
        outer.addLayout(bottom)

    def build_master_ui(self, outer):
        cards = QHBoxLayout()

        for key in [
            "全部账号", "待用账号", "在线账号", "完成账号",
            "异常账号", "卖出账号", "其他账号", "在线辅助端",
        ]:
            frame = QFrame()
            frame.setObjectName("Card")
            box = QVBoxLayout(frame)

            number = QLabel("0")
            number.setAlignment(Qt.AlignCenter)
            number.setStyleSheet(
                "font-size:21px;font-weight:700;color:#2563eb;"
            )

            label = QLabel(key)
            label.setAlignment(Qt.AlignCenter)
            label.setStyleSheet("color:#718096;")

            box.addWidget(number)
            box.addWidget(label)
            cards.addWidget(frame)
            self.stat_labels[key] = number

        outer.addLayout(cards)

        self.tabs = QTabWidget()
        outer.addWidget(self.tabs, 1)

        for status in STATUSES:
            self.create_account_tab(status)

        self.device_table = QTableWidget(0, 5)
        self.device_table.setHorizontalHeaderLabels([
            "设备 ID", "辅助端名称", "IP 地址", "连接状态", "最后心跳"
        ])
        self.device_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.device_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.device_table.horizontalHeader().setStretchLastSection(True)
        self.tabs.addTab(self.device_table, "辅助执行端管理")

        self.emulator_status_table = QTableWidget(0, 5)
        self.emulator_status_table.setHorizontalHeaderLabels(["辅助执行端", "模拟器序号", "模拟器名称", "运行状态", "最后上报"])
        self.emulator_status_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.emulator_status_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.emulator_status_table.horizontalHeader().setStretchLastSection(True)
        self.tabs.addTab(self.emulator_status_table, "模拟器状态")

        self.add_placeholder_tab(
            "任务管理",
            "预留任务列表、任务队列、任务分配、暂停、恢复和结果回传接口。"
        )
        self.build_script_management_tab()
        self.add_placeholder_tab(
            "图色识别",
            "预留本地截图、RGB/HSV 取色、坐标采集、ROI 区域框选和图色检测。"
        )
        self.add_placeholder_tab(
            "图片模板",
            "预留图片模板导入、模板分类、匹配阈值、搜索区域和匹配测试。"
        )
        self.add_placeholder_tab(
            "OCR 识别",
            "预留 OCR 引擎、识别区域和文字关键词规则。"
        )

    def create_account_tab(self, status):
        page = QWidget()
        layout = QVBoxLayout(page)

        toolbar = QHBoxLayout()

        search = QLineEdit()
        search.setPlaceholderText("搜索账号或备注……")
        search.textChanged.connect(
            lambda text, s=status: self.refresh_accounts(s, text)
        )

        add_button = QPushButton("添加账号")
        add_button.clicked.connect(self.add_account_dialog)

        import_button = QPushButton("TXT批量添加")
        import_button.clicked.connect(self.bulk_import_dialog)

        delete_button = QPushButton("删除选中账号")
        delete_button.clicked.connect(
            lambda checked=False, s=status: self.delete_selected_from_status(s)
        )

        clear_button = QPushButton("清空全部账号")
        clear_button.clicked.connect(self.clear_all_accounts)

        toolbar.addWidget(search, 1)
        toolbar.addWidget(add_button)
        toolbar.addWidget(import_button)
        toolbar.addWidget(delete_button)
        toolbar.addWidget(clear_button)

        if status == "卖出账号":
            export_button = QPushButton("导出卖出账号 TXT")
            export_button.clicked.connect(self.export_sold_accounts)
            toolbar.addWidget(export_button)

        layout.addLayout(toolbar)

        table = QTableWidget(0, 10)
        table.setHorizontalHeaderLabels([
            "ID", "账号", "备注", "分类", "辅助端",
            "模拟器", "引导状态", "当前阶段", "异常类型", "异常原因"
        ])

        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setContextMenuPolicy(Qt.CustomContextMenu)
        table.customContextMenuRequested.connect(
            lambda pos, t=table: self.show_account_menu(t, pos)
        )

        table.horizontalHeader().setStretchLastSection(True)
        table.setAlternatingRowColors(True)

        for column, width in enumerate(
            [55, 150, 130, 95, 120, 100, 100, 110, 100]
        ):
            table.setColumnWidth(column, width)

        table.setMinimumHeight(350)
        table.verticalHeader().setDefaultSectionSize(29)
        layout.addWidget(table, 1)

        self.tabs.addTab(page, status)
        self.account_tables[status] = table
        self.search_inputs[status] = search

    # ---------------- 辅助端界面 ----------------

    def build_agent_tab(self):
        """双端模式下，将本机辅助端界面加入中控标签页。"""
        page = self.create_agent_page()
        self.tabs.addTab(page, "本机辅助端")

    def build_agent_ui(self, outer):
        """独立辅助端模式使用原来的独立界面。"""
        page = self.create_agent_page()
        outer.addWidget(page, 1)

    def create_agent_page(self):
        page = QWidget()
        layout = QVBoxLayout(page)

        self.agent_info = QLabel("正在初始化……")
        self.agent_info.setStyleSheet(
            "font-size:17px;font-weight:600;color:#2563eb;"
        )
        layout.addWidget(self.agent_info)

        toolbar = QHBoxLayout()
        self.scan_button = QPushButton("立即扫描并上报模拟器状态")
        self.scan_button.clicked.connect(self.scan_emulators)
        toolbar.addWidget(self.scan_button)
        toolbar.addStretch()
        layout.addLayout(toolbar)

        self.emulator_table = QTableWidget(0, 5)
        self.emulator_table.setHorizontalHeaderLabels([
            "模拟器序号", "模拟器名称", "运行状态", "领取账号", "领取状态"
        ])
        self.emulator_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.emulator_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.emulator_table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.emulator_table, 1)

        status_group = QGroupBox("本机模拟器状态")
        status_layout = QVBoxLayout(status_group)
        status_tip = QLabel(
            "辅助执行端只负责扫描并上报本机模拟器状态。脚本任务由中控统一选择、启动、暂停和停止。"
        )
        status_tip.setWordWrap(True)
        status_layout.addWidget(status_tip)
        layout.addWidget(status_group)

        return page


    # ---------------- 模块化游戏任务列表 ----------------

    def refresh_script_task_list(self):
        if not hasattr(self, "script_task_list_layout"):
            return
        while self.script_task_list_layout.count():
            item = self.script_task_list_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self.script_task_checks.clear()
        try:
            game = self.script_manager.get_game("ruyuan")
            tasks = self.script_manager.list_tasks("ruyuan")
            title = QLabel(f"当前游戏：{game.get('name', '如鸢')}    任务数：{len(tasks)}")
            title.setStyleSheet("font-weight:600;color:#17345c;")
            self.script_task_list_layout.addWidget(title)
            groups = {}
            for task in tasks:
                groups.setdefault(task["group"], []).append(task)
            for group_name, group_tasks in groups.items():
                group_label = QLabel(group_name)
                group_label.setStyleSheet("font-weight:600;color:#2563eb;margin-top:5px;")
                self.script_task_list_layout.addWidget(group_label)
                for task in group_tasks:
                    available = bool(task.get("available", False))
                    suffix = "" if available else "（待画面标定）"
                    checkbox = QCheckBox(task["name"] + suffix)
                    checkbox.setEnabled(available)
                    checkbox.setProperty("task_id", task["task_id"])
                    self.script_task_checks[task["task_id"]] = checkbox
                    self.script_task_list_layout.addWidget(checkbox)
            if not tasks:
                self.script_task_list_layout.addWidget(QLabel("尚未配置任务。"))
        except Exception as exc:
            self.script_task_list_layout.addWidget(QLabel(f"任务列表加载失败：{exc}"))

    def selected_script_task_ids(self):
        return [
            task_id for task_id, checkbox in self.script_task_checks.items()
            if checkbox.isChecked()
        ]

    # ---------------- 如鸢自动剧情脚本 ----------------

    def _append_script_log(self, message):
        self.write_log(message)
        if hasattr(self, "script_log_view"):
            self.script_log_view.appendPlainText(str(message))

    def _refresh_script_emulators(self, rows):
        if not hasattr(self, "script_emulator_combo"):
            return
        current = self.script_emulator_combo.currentData()
        self.script_emulator_combo.clear()
        for item in rows:
            self.script_emulator_combo.addItem(
                f"{item.get('index')} - {item.get('name')}",
                int(item.get("index"))
            )
        if current is not None:
            pos = self.script_emulator_combo.findData(current)
            if pos >= 0:
                self.script_emulator_combo.setCurrentIndex(pos)

    def start_ruyuan_script(self):
        if not self.is_agent_mode():
            return
        if not hasattr(self, "script_emulator_combo"):
            return
        index = self.script_emulator_combo.currentData()
        if index is None:
            QMessageBox.information(self, "提示", "请先扫描并选择一台模拟器。")
            return
        index = int(index)
        if index in self._script_workers and self._script_workers[index].isRunning():
            QMessageBox.information(self, "提示", "这台模拟器的脚本已经在运行。")
            return
        try:
            console = find_console()
        except Exception as exc:
            QMessageBox.warning(self, "无法启动脚本", str(exc))
            return

        worker = RuYuanScriptWorker(index, console, ["guide_new_player"], {})
        worker.message.connect(self._append_script_log)
        worker.result_ready.connect(self.ruyuan_script_finished)
        self._script_workers[index] = worker
        worker.start()
        self.script_start_button.setEnabled(False)
        self.script_stop_button.setEnabled(True)
        self.script_status_label.setText(
            f"模拟器 {index}：正在执行自动剧情；所有对话自动推进，选项按固定攻略路线选择。"
        )
        self._append_script_log(f"[如鸢][模拟器{index}] 已提交脚本启动任务")

    def stop_ruyuan_script(self):
        if not hasattr(self, "script_emulator_combo"):
            return
        index = self.script_emulator_combo.currentData()
        if index is None:
            return
        index = int(index)
        worker = self._script_workers.get(index)
        if worker and worker.isRunning():
            worker.stop()
            self.script_status_label.setText(
                f"模拟器 {index}：已发送停止指令，等待当前识别步骤结束。"
            )
            self._append_script_log(f"[如鸢][模拟器{index}] 收到停止请求")

    def ruyuan_script_finished(self, index, result):
        worker = self._script_workers.pop(int(index), None)
        if worker is not None:
            worker.deleteLater()
        success = bool(result.get("success"))
        reason = result.get("reason", "")
        if hasattr(self, "script_status_label"):
            if success:
                self.script_status_label.setText("模拟器 {}：脚本已停止。".format(index))
            else:
                self.script_status_label.setText(
                    "模拟器 {}：已安全暂停，原因：{}".format(index, reason)
                )
        self._append_script_log(
            "[如鸢][模拟器{}] 执行结束：{}".format(index, result)
        )
        if hasattr(self, "script_start_button") and not any(
            w.isRunning() for w in self._script_workers.values()
        ):
            self.script_start_button.setEnabled(True)
            self.script_stop_button.setEnabled(False)



    # ---------------- 中控脚本任务管理 ----------------

    def build_script_management_tab(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        intro = QLabel(
            "在中控选择一套任务，启动后将发送给所有在线辅助执行端。"
            "每台辅助端在自己的本机模拟器上执行。"
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        self.script_manager = ScriptManager()
        self.script_task_checks = {}
        self.script_task_list_layout = QVBoxLayout()
        layout.addLayout(self.script_task_list_layout)

        toolbar = QHBoxLayout()
        refresh_button = QPushButton("刷新任务列表")
        refresh_button.clicked.connect(self.refresh_script_task_list)
        toolbar.addWidget(refresh_button)
        toolbar.addStretch()
        self.task_start_button = QPushButton("启动所有在线辅助端")
        self.task_pause_button = QPushButton("暂停")
        self.task_resume_button = QPushButton("继续")
        self.task_stop_button = QPushButton("停止")
        self.task_pause_button.setEnabled(False)
        self.task_resume_button.setEnabled(False)
        self.task_stop_button.setEnabled(False)
        self.task_start_button.clicked.connect(self.start_distributed_task)
        self.task_pause_button.clicked.connect(lambda: self.send_task_control("pause"))
        self.task_resume_button.clicked.connect(lambda: self.send_task_control("resume"))
        self.task_stop_button.clicked.connect(lambda: self.send_task_control("stop"))
        toolbar.addWidget(self.task_start_button)
        toolbar.addWidget(self.task_pause_button)
        toolbar.addWidget(self.task_resume_button)
        toolbar.addWidget(self.task_stop_button)
        layout.addLayout(toolbar)

        self.task_status_label = QLabel("当前没有下发任务。")
        layout.addWidget(self.task_status_label)
        self.task_log_view = QPlainTextEdit()
        self.task_log_view.setReadOnly(True)
        self.task_log_view.setMaximumBlockCount(1000)
        layout.addWidget(self.task_log_view, 1)
        self.refresh_script_task_list()
        self.tabs.addTab(page, "脚本管理")

    def refresh_script_task_list(self):
        if not hasattr(self, "script_task_list_layout"):
            return
        while self.script_task_list_layout.count():
            item = self.script_task_list_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self.script_task_checks.clear()
        try:
            game = self.script_manager.get_game("ruyuan")
            tasks = self.script_manager.list_tasks("ruyuan")
            title = QLabel("当前游戏：{}    任务数：{}".format(game.get("name", "如鸢"), len(tasks)))
            title.setStyleSheet("font-weight:600;color:#17345c;")
            self.script_task_list_layout.addWidget(title)
            groups = {}
            for task in tasks:
                groups.setdefault(task["group"], []).append(task)
            for group_name, group_tasks in groups.items():
                group_label = QLabel(group_name)
                group_label.setStyleSheet("font-weight:600;color:#2563eb;margin-top:5px;")
                self.script_task_list_layout.addWidget(group_label)
                for task in group_tasks:
                    available = bool(task.get("available", False))
                    suffix = "" if available else "（待画面标定）"
                    checkbox = QCheckBox(task["name"] + suffix)
                    checkbox.setEnabled(available)
                    checkbox.setProperty("task_id", task["task_id"])
                    self.script_task_checks[task["task_id"]] = checkbox
                    self.script_task_list_layout.addWidget(checkbox)
            if not tasks:
                self.script_task_list_layout.addWidget(QLabel("尚未配置任务。"))
        except Exception as exc:
            self.script_task_list_layout.addWidget(QLabel("任务列表加载失败：{}".format(exc)))

    def selected_script_task_ids(self):
        return [
            task_id for task_id, checkbox in self.script_task_checks.items()
            if checkbox.isChecked()
        ]

    def _append_task_log(self, message):
        self.write_log(message)
        if hasattr(self, "task_log_view"):
            self.task_log_view.appendPlainText(str(message))

    def start_distributed_task(self):
        if not self.is_master_mode() or self.server is None:
            return
        selected = self.selected_script_task_ids()
        if not selected:
            QMessageBox.information(self, "请选择任务", "请至少勾选一个已完成画面标定的任务。")
            return
        task_id = "ruyuan-{}-{}".format(int(time.time()), threading.get_ident())
        payload = {
            "task_id": task_id,
            "game_id": "ruyuan",
            "task_ids": selected,
            "options": {
                "skip_story": True,
                "auto_advance": True,
                "fixed_route_only": True,
                "stop_on_unknown_choice": True
            }
        }
        try:
            sent_count = self.server.broadcast_command({"type": "task_start", "task": payload})
        except Exception as exc:
            QMessageBox.warning(self, "下发失败", "任务下发失败：{}".format(exc))
            return
        if sent_count <= 0:
            QMessageBox.information(self, "没有在线辅助端", "当前没有在线辅助执行端，任务未下发。")
            return
        self._active_distributed_task = task_id
        self.task_status_label.setText("任务已发送至 {} 台辅助端：{}".format(sent_count, task_id))
        self.task_pause_button.setEnabled(True)
        self.task_stop_button.setEnabled(True)
        self.task_resume_button.setEnabled(False)
        self._append_task_log("已向所有在线辅助执行端下发任务：{}".format(selected))

    def send_task_control(self, action):
        if not self.is_master_mode() or self.server is None:
            return
        task_id = getattr(self, "_active_distributed_task", None)
        if not task_id:
            return
        try:
            self.server.broadcast_command({
                "type": "task_control",
                "task_id": task_id,
                "action": action
            })
        except Exception as exc:
            self.write_log("任务控制指令发送失败：{}".format(exc), "error")
            return
        if action == "pause":
            self.task_status_label.setText("已发送全局暂停指令")
            self.task_resume_button.setEnabled(True)
        elif action == "resume":
            self.task_status_label.setText("已发送全局继续指令")
            self.task_resume_button.setEnabled(False)
        elif action == "stop":
            self.task_status_label.setText("已发送全局停止指令")
            self.task_pause_button.setEnabled(False)
            self.task_resume_button.setEnabled(False)
            self.task_stop_button.setEnabled(False)
            self._active_distributed_task = None
        self._append_task_log("已发送任务控制指令：{}".format(action))

    # ---------------- 占位页面 ----------------

    def add_placeholder_label(self, layout, text):
        frame = QFrame()
        frame.setObjectName("Card")
        box = QVBoxLayout(frame)
        label = QLabel(text)
        label.setWordWrap(True)
        box.addWidget(label)
        layout.addWidget(frame)

    def add_placeholder_tab(self, title, description):
        page = QWidget()
        layout = QVBoxLayout(page)
        self.add_placeholder_label(layout, description)
        layout.addStretch()
        self.tabs.addTab(page, title)

    # ---------------- 日志 ----------------

    def write_log(self, message, level="info"):
        log(message, level)
        if hasattr(self, "log_view"):
            self.log_view.appendPlainText(str(message))

    # ---------------- 数据库初始化 ----------------

    def after_database_ready(self, result=None):
        self._db_ready = True
        self.write_log("数据库初始化完成")

        if self.is_master_mode():
            # master 和 both 都先启动中控服务
            self.start_master()
            self.refresh_all_accounts()
        else:
            self.start_agent()

    def database_init_failed(self, message):
        self.net_label.setText("数据库初始化失败")
        self.write_log(f"数据库初始化失败：{message}", "error")
        QMessageBox.critical(self, "数据库初始化失败", str(message))

    # ---------------- 网络启动 ----------------

    def start_master(self):
        if self.server is not None:
            return

        master = self.cfg.get("master", {})
        token = master.get("auth_token", "")

        if not token:
            QMessageBox.critical(
                self, "启动失败",
                "主控连接密钥为空，请返回启动界面重新输入。"
            )
            return

        host = master.get("host", "0.0.0.0")
        port = int(master.get("port", 8765))

        self.server = MasterServer(
            host, port, token, self.bus.event.emit
        )
        self.server.start()

        self.net_label.setText(f"主控启动中：{port}")
        self.write_log(f"主控正在启动，监听地址：{host}:{port}")

    def start_agent(self):
        if self.client is not None:
            return

        agent = self.cfg.get("agent", {})
        name = agent.get("name", "辅助端-01")
        host = agent.get("master_host", "")
        port = int(agent.get("master_port", 8765))
        token = agent.get("auth_token", "")

        if not host or not token:
            QMessageBox.critical(
                self, "启动失败",
                "辅助端主控 IP 或连接密钥为空。"
            )
            return

        self.client = AgentClient(
            name, host, port, token, self.bus.event.emit
        )
        self.client.start()

        if self.mode == "both":
            self.net_label.setText("中控：监听中 | 本机辅助：连接中")
        else:
            self.net_label.setText("辅助端：连接中")

        self.agent_info.setText("正在连接主控……")
        self.write_log(f"正在连接主控：{host}:{port}")

    # ---------------- 网络事件 ----------------

    def on_network_event(self, kind, data):
        if self._closing:
            return

        if kind == "agent":
            self.write_log(
                f"辅助端上线：{data.get('name')} ({data.get('ip')})"
            )
            self.refresh_all_accounts()

        elif kind == "offline":
            agent_id = str(data.get("agent_id", ""))
            self.write_log("辅助端离线：{}".format(agent_id))
            self._emulator_status_by_agent.pop(agent_id, None)
            self.render_emulator_status_table()
            self.refresh_all_accounts()

        elif kind == "server":
            status = data.get("status", "")

            if status == "监听中":
                self._master_listening = True

                address = data.get("address", "")
                self.net_label.setText(f"主控监听中：{address}")
                self.write_log(f"主控监听成功：{address}")

                # 双端模式：监听成功后才启动本机辅助客户端
                if (
                    self.mode == "both"
                    and not self._agent_start_requested
                ):
                    self._agent_start_requested = True
                    QTimer.singleShot(300, self.start_agent)

            elif status == "启动失败":
                self._master_listening = False
                self.net_label.setText("主控启动失败")
                self.write_log(
                    f"主控监听失败：{data.get('error')}", "error"
                )
                QMessageBox.critical(
                    self, "主控启动失败",
                    str(data.get("error", "未知错误"))
                )

        elif kind == "connected":
            self._agent_connected = True

            if hasattr(self, "agent_info"):
                self.agent_info.setText(
                    "已连接主控，设备 ID：" + str(data.get("agent_id", ""))
                )

            if self.mode == "both":
                self.net_label.setText("中控：监听中 | 本机辅助：已连接")
            else:
                self.net_label.setText("辅助端：已连接")

            self.write_log("本机辅助端已连接主控")

            if self.is_agent_mode():
                self.scan_emulators()
                self.emulator_timer.start()

        elif kind == "disconnected":
            self._agent_connected = False

            if self.mode == "both":
                self.net_label.setText("中控：监听中 | 本机辅助：重连中")
            else:
                self.net_label.setText("辅助端：重连中")

            self.write_log(
                "连接中断，等待重连：" + str(data.get("reason", ""))
            )

        elif kind == "message":
            message = data.get("message") or {}
            self.write_log("收到辅助端消息：" + str(message))
            if message.get("type") in ("task_ack", "task_progress", "emulator_status"):
                self._append_task_log("辅助端 {}：{}".format(data.get("agent_id"), message))
            if message.get("type") == "emulator_status":
                agent_id = str(data.get("agent_id", ""))
                self._emulator_status_by_agent[agent_id] = message.get("emulators", [])
                self.render_emulator_status_table()
            if message.get("type") == "task_progress" and hasattr(self, "task_status_label"):
                self.task_status_label.setText(
                    "辅助端 {} 任务状态：{}".format(data.get("agent_id"), message.get("status", "运行中"))
                )
        elif kind == "command":
            self.handle_master_command(data)

        elif kind == "progress":
            self.write_log(
                f"账号进度更新：账号 ID={data.get('account_id')}"
            )
            self.refresh_all_accounts()


    def handle_master_command(self, message):
        if not self.is_agent_mode():
            return
        command = message.get("type")
        if command == "task_start":
            task = message.get("task") or {}
            task_id = str(task.get("task_id", ""))
            if not task_id:
                return
            if getattr(self, "_agent_task_id", None) == task_id:
                return
            self._agent_task_id = task_id
            self._agent_task_options = task.get("options", {})
            self._append_agent_command_log("收到中控任务：{}".format(task_id))
            started = self._start_task_on_local_emulators(task)
            try:
                self.client.request_sync({
                    "type": "task_ack",
                    "task_id": task_id,
                    "status": "accepted" if started else "rejected"
                }, timeout=8)
            except Exception as exc:
                self.write_log("任务确认回传失败：{}".format(exc), "warning")
            if not started:
                self._agent_task_id = None
        elif command == "task_control":
            task_id = str(message.get("task_id", ""))
            if task_id != getattr(self, "_agent_task_id", None):
                return
            action = message.get("action")
            for worker in list(self._script_workers.values()):
                if action == "pause":
                    worker.pause()
                elif action == "resume":
                    worker.resume()
                elif action == "stop":
                    worker.stop()
            self._append_agent_command_log("中控控制指令：{}".format(action))
            if action == "stop":
                self._agent_task_id = None
            self.client.request_sync({
                "type": "task_progress",
                "task_id": task_id,
                "status": action
            }, timeout=8)

    def _append_agent_command_log(self, message):
        self.write_log(message)

    def _start_task_on_local_emulators(self, task):
        if not self._emulator_rows:
            self.write_log("本机尚未扫描到模拟器，无法启动中控任务。", "warning")
            return False
        try:
            console = find_console()
        except Exception as exc:
            self.write_log("获取雷电控制程序失败：{}".format(exc), "error")
            return False
        started = [
            row for row in self._emulator_rows
            if row.get("started")
        ]
        if not started:
            self.write_log("本机没有正在运行的模拟器，任务未启动。", "warning")
            return False
        for row in started:
            index = int(row.get("index"))
            old = self._script_workers.get(index)
            if old and old.isRunning():
                continue
            worker = RuYuanScriptWorker(index, console, task.get("task_ids") or [], task.get("options") or {})
            worker.message.connect(self.write_log)
            worker.result_ready.connect(self.ruyuan_script_finished)
            self._script_workers[index] = worker
            worker.start()
        self.write_log("已在本机 {} 台运行中的模拟器启动任务。".format(len(started)))
        return True

    # ---------------- 辅助端自动扫描和领取 ----------------

    def scan_emulators(self):
        if not self.is_agent_mode():
            return

        if not self._agent_connected or self.client is None:
            return

        if (
            self._emulator_worker is not None
            and self._emulator_worker.isRunning()
        ):
            return

        self.scan_button.setEnabled(False)
        self.scan_button.setText("正在扫描模拟器……")

        worker = EmulatorAccountWorker(
            self.client, self._requested_emulators
        )
        self._emulator_worker = worker

        worker.progress.connect(
            lambda message: self.write_log(message)
        )
        worker.finished_result.connect(self.emulator_scan_finished)
        worker.start()

    def emulator_scan_finished(self, rows, messages, error_text):
        self.scan_button.setEnabled(True)
        self.scan_button.setText("立即扫描并上报模拟器状态")
        self._emulator_worker = None

        if error_text:
            self.write_log(f"扫描模拟器失败：{error_text}", "error")
            self.agent_info.setText(
                "模拟器扫描失败，请检查雷电模拟器安装路径。"
            )
            return

        self._emulator_rows = rows

        for row in rows:
            if row.get("status") == "已领取":
                self._requested_emulators.add(row["name"])

        self.emulator_table.setUpdatesEnabled(False)

        try:
            self.emulator_table.setRowCount(len(rows))

            for row_index, item in enumerate(rows):
                values = [
                    item.get("index", ""),
                    item.get("name", ""),
                    "运行中" if item.get("started") else "未启动",
                    item.get("account", ""),
                    item.get("status", ""),
                ]

                for column, value in enumerate(values):
                    self.emulator_table.setItem(
                        row_index, column, QTableWidgetItem(str(value))
                    )
        finally:
            self.emulator_table.setUpdatesEnabled(True)

        for message in messages:
            self.write_log(message)

        self.agent_info.setText(
            "已扫描 {} 台模拟器；已领取账号的模拟器 {} 台".format(
                len(rows), len(self._requested_emulators)
            )
        )
        if self.client is not None and self._agent_connected:
            try:
                status_payload = {
                    "type": "emulator_status",
                    "emulators": [
                        {
                            "index": item.get("index"),
                            "name": item.get("name"),
                            "started": bool(item.get("started")),
                            "status": "运行中" if item.get("started") else "未启动"
                        }
                        for item in rows
                    ]
                }
                self.run_background(self.client.request_sync, status_payload, timeout=8)
            except Exception as exc:
                self.write_log("模拟器状态上报失败：{}".format(exc), "warning")

    # ---------------- 账号数据加载和刷新 ----------------

    def refresh_all_accounts(self):
        if not self._db_ready or not self.is_master_mode():
            return

        if self._db_write_busy:
            self._refresh_pending = True
            return

        if self._refreshing:
            self._refresh_pending = True
            return

        if self._refresh_scheduled:
            return

        self._refresh_scheduled = True
        QTimer.singleShot(120, self._start_accounts_refresh)

    def _start_accounts_refresh(self):
        self._refresh_scheduled = False

        if not self._db_ready or not self.is_master_mode():
            return

        if self._db_write_busy or self._refreshing:
            self._refresh_pending = True
            return

        self._refreshing = True
        self._refresh_pending = False

        def load_data():
            return database.list_accounts(), database.list_agents()

        self.run_background(
            load_data,
            on_success=self.accounts_loaded,
            on_error=self.accounts_load_failed
        )

    def accounts_loaded(self, result):
        self._refreshing = False
        accounts, agents = result
        self._all_accounts = accounts
        self._all_agents = agents

        for status in STATUSES:
            keyword = self.search_inputs[status].text()
            self.render_account_table(status, keyword)

        self.render_agents()
        self.update_stats()

        if self._refresh_pending:
            self._refresh_pending = False
            self.refresh_all_accounts()

    def accounts_load_failed(self, message):
        self._refreshing = False
        self.write_log(f"刷新账号数据失败：{message}", "warning")

        if self._refresh_pending:
            self._refresh_pending = False
            self.refresh_all_accounts()

    def refresh_accounts(self, status, keyword=""):
        self.render_account_table(status, keyword)

    def render_account_table(self, status, keyword=""):
        table = self.account_tables.get(status)
        if table is None:
            return

        keyword = (keyword or "").strip().lower()

        rows = [
            item for item in self._all_accounts
            if item.get("status") == status
        ]

        if keyword:
            rows = [
                item for item in rows
                if keyword in str(item.get("account", "")).lower()
                or keyword in str(item.get("remark", "")).lower()
            ]

        table.setUpdatesEnabled(False)
        table.setSortingEnabled(False)

        try:
            table.clearContents()
            table.setRowCount(len(rows))

            for row_index, item in enumerate(rows):
                values = [
                    item.get("id", ""),
                    item.get("account", ""),
                    item.get("remark", ""),
                    item.get("status", ""),
                    item.get("agent_id", ""),
                    item.get("emulator_name", ""),
                    item.get("guide_status", ""),
                    item.get("current_stage", ""),
                    item.get("error_type", ""),
                    item.get("error_reason", ""),
                ]

                for column, value in enumerate(values):
                    cell = QTableWidgetItem(str(value or ""))

                    if column == 0:
                        cell.setData(Qt.UserRole, item.get("id"))

                    table.setItem(row_index, column, cell)

        finally:
            table.setUpdatesEnabled(True)

    def render_emulator_status_table(self):
        table = getattr(self, "emulator_status_table", None)
        if table is None:
            return
        rows = []
        for agent_id, emulators in self._emulator_status_by_agent.items():
            for item in emulators:
                rows.append((agent_id, item))
        table.setUpdatesEnabled(False)
        try:
            table.setRowCount(len(rows))
            for row_index, pair in enumerate(rows):
                agent_id, item = pair
                values = [agent_id, item.get("index", ""), item.get("name", ""), item.get("status", ""), time.strftime("%Y-%m-%d %H:%M:%S")]
                for column, value in enumerate(values):
                    table.setItem(row_index, column, QTableWidgetItem(str(value)))
        finally:
            table.setUpdatesEnabled(True)
    # ---------------- 辅助端列表和统计 ----------------

    def refresh_agents(self):
        self.refresh_all_accounts()

    def render_agents(self):
        if not hasattr(self, "device_table"):
            return

        table = self.device_table
        table.setUpdatesEnabled(False)

        try:
            table.setRowCount(len(self._all_agents))

            for row, item in enumerate(self._all_agents):
                values = [
                    item.get("agent_id", ""),
                    item.get("name", ""),
                    item.get("ip", ""),
                    item.get("status", ""),
                    item.get("last_seen", ""),
                ]

                for column, value in enumerate(values):
                    table.setItem(
                        row, column, QTableWidgetItem(str(value or ""))
                    )
        finally:
            table.setUpdatesEnabled(True)

    def update_stats(self):
        if not self.stat_labels:
            return

        counts = {status: 0 for status in STATUSES}

        for item in self._all_accounts:
            status = item.get("status")
            if status in counts:
                counts[status] += 1

        self.stat_labels["全部账号"].setText(str(len(self._all_accounts)))

        for status, count in counts.items():
            self.stat_labels[status].setText(str(count))

        online_count = sum(
            1 for item in self._all_agents
            if item.get("status") == "在线"
        )
        self.stat_labels["在线辅助端"].setText(str(online_count))

    # ---------------- 添加单个账号 ----------------

    def add_account_dialog(self):
        if self._db_write_busy:
            QMessageBox.information(
                self, "提示", "当前有数据库写入任务正在执行，请稍后再添加。"
            )
            return

        dialog = QDialog(self)
        dialog.setWindowTitle("添加账号")
        dialog.resize(420, 220)

        form = QFormLayout(dialog)
        account_input = QLineEdit()

        password_input = QLineEdit()
        password_input.setEchoMode(QLineEdit.Password)

        remark_input = QLineEdit()
        remark_input.setPlaceholderText("备注可以不填写")

        form.addRow("账号：", account_input)
        form.addRow("密码：", password_input)
        form.addRow("备注：", remark_input)

        buttons = QDialogButtonBox(
            QDialogButtonBox.Ok | QDialogButtonBox.Cancel
        )
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)

        if dialog.exec() != QDialog.Accepted:
            return

        account = account_input.text().strip()
        password = password_input.text()
        remark = remark_input.text().strip()

        if not account:
            QMessageBox.warning(self, "提示", "账号不能为空。")
            return

        if not password:
            QMessageBox.warning(self, "提示", "密码不能为空。")
            return

        self._db_write_busy = True
        self.write_log("正在后台添加账号……")

        self.run_background(
            database.add_account,
            account, password, remark,
            on_success=lambda result: self.account_added(account),
            on_error=self.account_add_failed
        )

    def account_added(self, account):
        self._db_write_busy = False
        self.write_log(f"新增账号：{account}")
        self.refresh_all_accounts()
        QMessageBox.information(self, "添加成功", "账号已添加。")

    def account_add_failed(self, message):
        self._db_write_busy = False
        QMessageBox.warning(self, "添加失败", str(message))

        if self._refresh_pending:
            self._refresh_pending = False
            self.refresh_all_accounts()

    # ---------------- TXT 批量导入 ----------------

    def bulk_import_dialog(self):
        if not self.is_master_mode():
            return

        if not self._db_ready:
            QMessageBox.information(
                self, "提示", "数据库尚未初始化完成，请稍后再试。"
            )
            return

        if self._db_write_busy:
            QMessageBox.information(
                self, "提示", "当前有数据库写入任务正在执行，请稍后再导入。"
            )
            return

        if (
            self._import_worker is not None
            and self._import_worker.isRunning()
        ):
            QMessageBox.information(
                self, "提示", "当前已有一个 TXT 导入任务正在执行。"
            )
            return

        file_path, _ = QFileDialog.getOpenFileName(
            self, "选择账号 TXT 文件", "",
            "文本文件 (*.txt);;所有文件 (*.*)"
        )

        if not file_path:
            return

        self._db_write_busy = True
        self._refresh_pending = False

        dialog = QProgressDialog(
            "正在准备导入……", "取消导入", 0, 100, self
        )
        dialog.setWindowTitle("TXT 批量导入")
        dialog.setWindowModality(Qt.NonModal)
        dialog.setMinimumDuration(0)
        dialog.setValue(0)
        dialog.setAutoClose(False)
        dialog.setAutoReset(False)

        worker = AccountImportWorker(file_path)
        self._import_worker = worker
        self._import_dialog = dialog

        dialog.canceled.connect(worker.cancel)
        worker.progress.connect(self.update_import_progress)
        worker.finished.connect(self.import_worker_finished)

        self.write_log(f"开始 TXT 批量导入：{file_path}")
        dialog.show()
        worker.start()

    def update_import_progress(self, current, total, message):
        dialog = self._import_dialog
        if dialog is None:
            return

        if total > 0:
            value = int(current * 100 / total)
            dialog.setValue(max(0, min(100, value)))

        dialog.setLabelText(str(message))

    def import_worker_finished(self):
        worker = self._import_worker
        result = worker.result if worker is not None else None
        self._import_worker = None

        dialog = self._import_dialog
        self._import_dialog = None

        if dialog is not None:
            dialog.setValue(100)
            dialog.close()
            dialog.deleteLater()

        self._db_write_busy = False

        if worker is not None:
            worker.deleteLater()

        if result is not None:
            self.finish_import_result(result)

        self._refresh_pending = False
        self.refresh_all_accounts()

    def finish_import_result(self, result):
        if result.get("fatal_error"):
            self.write_log(f"TXT 导入失败：{result['fatal_error']}", "error")
            QMessageBox.critical(self, "导入失败", str(result["fatal_error"]))
            return

        success = result.get("success", 0)
        duplicate = result.get("duplicate", 0)
        failed = result.get("failed", 0)
        cancelled = result.get("cancelled", False)
        errors = result.get("errors", [])

        self.write_log(
            f"TXT 导入结束：成功 {success}，重复 {duplicate}，失败 {failed}"
        )

        summary = (
            f"成功导入：{success} 条\n"
            f"重复跳过：{duplicate} 条\n"
            f"失败数量：{failed} 条"
        )

        if cancelled:
            summary += "\n\n导入任务已取消，已经完成写入的记录不会回滚。"

        if errors:
            summary += "\n\n部分错误详情：\n"
            summary += "\n".join(errors[:20])

            if len(errors) > 20:
                summary += f"\n……还有 {len(errors) - 20} 条错误未显示"

        QMessageBox.information(self, "批量导入结果", summary)

    # ---------------- 卖出账号 TXT 导出 ----------------

    def export_sold_accounts(self):
        if not self.is_master_mode():
            return

        if self._db_write_busy:
            QMessageBox.information(
                self, "提示", "当前数据库正在写入，请稍后再导出。"
            )
            return

        file_path, _ = QFileDialog.getSaveFileName(
            self, "导出卖出账号", "卖出账号.txt",
            "文本文件 (*.txt)"
        )

        if not file_path:
            return

        self._db_write_busy = True
        self.write_log("正在读取卖出账号……")

        self.run_background(
            database.list_sold_accounts_for_export,
            on_success=lambda rows: self.sold_export_loaded(rows, file_path),
            on_error=self.sold_export_failed
        )

    def sold_export_loaded(self, rows, file_path):
        self._db_write_busy = False

        try:
            with open(
                file_path, "w", encoding="utf-8-sig", newline="\n"
            ) as f:
                for item in rows:
                    account = str(item.get("account", "")).strip()
                    password = str(item.get("password", ""))

                    if account:
                        f.write(f"{account}----{password}\n")

            self.write_log(
                f"卖出账号导出完成：{len(rows)} 条，文件：{file_path}"
            )

            QMessageBox.information(
                self, "导出完成",
                f"成功导出 {len(rows)} 个卖出账号。\n\n"
                f"保存位置：\n{file_path}\n\n"
                "数据库中的账号不会被删除或修改。"
            )

        except Exception as exc:
            QMessageBox.critical(self, "导出失败", str(exc))

    def sold_export_failed(self, message):
        self._db_write_busy = False
        QMessageBox.warning(self, "导出失败", str(message))

    # ---------------- 删除选中账号 ----------------

    def delete_selected_from_status(self, status):
        table = self.account_tables.get(status)
        if table is None:
            return

        self.delete_selected_accounts(table)

    def delete_selected_accounts(self, table):
        if not self.is_master_mode():
            return

        if self._db_write_busy or self._batch_busy:
            QMessageBox.information(
                self, "提示", "当前正在执行数据库操作，请稍后再试。"
            )
            return

        account_ids = self.get_selected_account_ids(table)

        if not account_ids:
            QMessageBox.information(
                self, "提示", "请先用鼠标选择要删除的账号。"
            )
            return

        confirm = QMessageBox.question(
            self,
            "确认删除账号",
            f"确定永久删除选中的 {len(account_ids)} 个账号吗？\n\n"
            "删除后账号记录无法从本软件恢复。",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No
        )

        if confirm != QMessageBox.Yes:
            return

        self._db_write_busy = True
        self.set_account_tables_enabled(False)
        self.write_log(f"正在删除选中的 {len(account_ids)} 个账号……")

        self.run_background(
            database.delete_accounts,
            account_ids,
            on_success=self.delete_accounts_finished,
            on_error=self.delete_accounts_failed
        )

    def delete_accounts_finished(self, deleted_count):
        self._db_write_busy = False
        self.set_account_tables_enabled(True)

        self.write_log(f"删除账号完成：实际删除 {deleted_count} 个")
        self.refresh_all_accounts()

        QMessageBox.information(
            self, "删除完成",
            f"成功删除 {deleted_count} 个账号。"
        )

    def delete_accounts_failed(self, message):
        self._db_write_busy = False
        self.set_account_tables_enabled(True)

        self.write_log(f"删除账号失败：{message}", "error")
        QMessageBox.warning(self, "删除失败", str(message))

        if self._refresh_pending:
            self._refresh_pending = False
            self.refresh_all_accounts()

    # ---------------- 清空全部账号 ----------------

    def clear_all_accounts(self):
        if not self.is_master_mode():
            return

        if not self._db_ready:
            QMessageBox.information(
                self, "提示", "数据库尚未初始化完成。"
            )
            return

        if self._db_write_busy or self._batch_busy:
            QMessageBox.information(
                self, "提示", "当前正在执行数据库操作，请稍后再试。"
            )
            return

        total = len(self._all_accounts)

        if total <= 0:
            QMessageBox.information(
                self, "提示", "当前数据库中没有账号，无需清空。"
            )
            return

        first = QMessageBox.warning(
            self,
            "第一次确认：清空全部账号",
            f"数据库当前共有 {total} 个账号。\n\n"
            "此操作会删除所有分类中的账号，包括待用、在线、完成、异常、卖出和其他账号。\n\n"
            "辅助端信息、任务记录和操作日志不会删除。\n\n"
            "确定继续吗？",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No
        )

        if first != QMessageBox.Yes:
            return

        second = QMessageBox.warning(
            self,
            "最后确认：不可恢复",
            "即将永久清空全部账号记录！\n\n"
            "确定要执行吗？",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No
        )

        if second != QMessageBox.Yes:
            return

        self._db_write_busy = True
        self.set_account_tables_enabled(False)
        self.write_log("正在清空全部账号……")

        self.run_background(
            database.clear_all_accounts,
            on_success=self.clear_all_accounts_finished,
            on_error=self.clear_all_accounts_failed
        )

    def clear_all_accounts_finished(self, deleted_count):
        self._db_write_busy = False
        self.set_account_tables_enabled(True)

        self._all_accounts = []
        self.refresh_all_accounts()

        self.write_log(f"清空全部账号完成：删除 {deleted_count} 个")

        QMessageBox.information(
            self, "清空完成",
            f"已清空全部账号，共删除 {deleted_count} 个账号。\n\n"
            "辅助端信息、任务记录和操作日志均已保留。"
        )

    def clear_all_accounts_failed(self, message):
        self._db_write_busy = False
        self.set_account_tables_enabled(True)

        self.write_log(f"清空全部账号失败：{message}", "error")
        QMessageBox.critical(self, "清空失败", str(message))

        if self._refresh_pending:
            self._refresh_pending = False
            self.refresh_all_accounts()

    # ---------------- 右键菜单和多选 ----------------

    def get_selected_account_ids(self, table):
        selected_rows = sorted({
            index.row()
            for index in table.selectionModel().selectedRows()
        })

        account_ids = []

        for row in selected_rows:
            id_item = table.item(row, 0)
            if id_item is None:
                continue

            account_id = id_item.data(Qt.UserRole)

            if account_id is None:
                account_id = id_item.text()

            try:
                account_ids.append(int(account_id))
            except (TypeError, ValueError):
                continue

        return account_ids

    def show_account_menu(self, table, position):
        clicked_item = table.itemAt(position)
        if clicked_item is None:
            return

        clicked_row = clicked_item.row()

        selected_rows = {
            index.row()
            for index in table.selectionModel().selectedRows()
        }

        if clicked_row not in selected_rows:
            table.clearSelection()
            table.selectRow(clicked_row)

        account_ids = self.get_selected_account_ids(table)
        if not account_ids:
            return

        menu = QMenu(self)

        title_action = QAction(
            f"已选择 {len(account_ids)} 个账号", menu
        )
        title_action.setEnabled(False)
        menu.addAction(title_action)
        menu.addSeparator()

        status_menu = menu.addMenu("转移到账号分类")

        for target in STATUSES:
            action = QAction(target, status_menu)

            if target == "异常账号":
                action.setToolTip("转移到异常账号，需要选择异常类型")

            action.triggered.connect(
                lambda checked=False, t=target, tb=table,
                ids=list(account_ids):
                self.move_selected_accounts(tb, t, ids)
            )
            status_menu.addAction(action)

        menu.addSeparator()

        delete_action = QAction(
            f"删除选中的 {len(account_ids)} 个账号", menu
        )
        delete_action.triggered.connect(
            lambda checked=False, tb=table:
            self.delete_selected_accounts(tb)
        )
        menu.addAction(delete_action)

        menu.setStyleSheet("""
            QMenu {
                background: #ffffff;
                border: 1px solid #d8e0eb;
                padding: 5px;
            }
            QMenu::item {
                padding: 8px 28px 8px 18px;
                border-radius: 4px;
                color: #243247;
            }
            QMenu::item:selected {
                background: #fee2e2;
                color: #b91c1c;
            }
            QMenu::item:disabled {
                color: #94a3b8;
            }
            QMenu::separator {
                height: 1px;
                background: #e5eaf1;
                margin: 4px 8px;
            }
        """)

        status_menu.setStyleSheet(menu.styleSheet())
        menu.exec(table.viewport().mapToGlobal(position))

    # ---------------- 批量状态转移 ----------------

    def move_selected_accounts(self, table, target, account_ids=None):
        if self._batch_busy or self._db_write_busy:
            QMessageBox.information(
                self, "提示", "当前正在执行数据库操作，请稍后再试。"
            )
            return

        if account_ids is None:
            account_ids = self.get_selected_account_ids(table)

        account_ids = list(dict.fromkeys(
            int(value) for value in account_ids
        ))

        if not account_ids:
            QMessageBox.information(self, "提示", "请先选择账号。")
            return

        error_type = ""
        error_reason = ""

        if target == "异常账号":
            dialog = QDialog(self)
            dialog.setWindowTitle("批量设置异常原因")
            dialog.resize(420, 190)

            form = QFormLayout(dialog)
            type_combo = QComboBox()
            type_combo.addItems(ERROR_TYPES)

            reason_input = QLineEdit()
            reason_input.setPlaceholderText(
                "可选填写，例如：登录时出现异常提示"
            )

            form.addRow("异常类型：", type_combo)
            form.addRow("具体原因：", reason_input)

            buttons = QDialogButtonBox(
                QDialogButtonBox.Ok | QDialogButtonBox.Cancel
            )
            buttons.accepted.connect(dialog.accept)
            buttons.rejected.connect(dialog.reject)
            form.addRow(buttons)

            if dialog.exec() != QDialog.Accepted:
                return

            error_type = type_combo.currentText()
            error_reason = reason_input.text().strip()

        confirm = QMessageBox.question(
            self,
            "确认转移",
            f"确定将选中的 {len(account_ids)} 个账号转移到「{target}」吗？",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No
        )

        if confirm != QMessageBox.Yes:
            return

        self._batch_busy = True
        self._db_write_busy = True

        self.write_log(
            f"正在后台批量转移 {len(account_ids)} 个账号到「{target}」……"
        )

        self.run_background(
            database.update_accounts_status,
            account_ids, target, error_type, error_reason,
            on_success=lambda count: self.batch_status_finished(
                target,
                count,
                len(account_ids),
                account_ids,
                error_type,
                error_reason
            ),
            on_error=self.batch_status_failed
        )

    def set_account_tables_enabled(self, enabled):
        for table in self.account_tables.values():
            table.setEnabled(enabled)

    def batch_status_finished(
        self,
        target,
        changed_count,
        requested_count,
        account_ids,
        error_type="",
        error_reason=""
    ):
        self._batch_busy = False
        self._db_write_busy = False

        id_set = set(account_ids)
        affected_statuses = set()

        updated = 0

        for item in self._all_accounts:
            try:
                account_id = int(item.get("id"))
            except (TypeError, ValueError):
                continue

            if account_id not in id_set:
                continue

            old_status = item.get("status")

            if old_status:
                affected_statuses.add(old_status)

            item["status"] = target
            item["error_type"] = error_type if target == "异常账号" else ""
            item["error_reason"] = error_reason if target == "异常账号" else ""

            affected_statuses.add(target)
            updated += 1

            if updated >= changed_count:
                break

        for status in affected_statuses:
            keyword = self.search_inputs[status].text()
            self.render_account_table(status, keyword)

        self.update_stats()

        self.write_log(
            f"批量转移完成：目标分类={target}，"
            f"成功={changed_count}，选择={requested_count}"
        )

        if changed_count != requested_count:
            QMessageBox.warning(
                self, "转移完成",
                f"选择账号：{requested_count}\n"
                f"实际更新：{changed_count}\n\n"
                "部分账号可能已被删除或不存在。"
            )
        else:
            QMessageBox.information(
                self, "转移完成",
                f"已成功将 {changed_count} 个账号转移到「{target}」。"
            )

        if self._refresh_pending:
            self._refresh_pending = False
            self.refresh_all_accounts()

    def batch_status_failed(self, message):
        self._batch_busy = False
        self._db_write_busy = False

        self.write_log(f"批量转移失败：{message}", "error")
        QMessageBox.warning(self, "转移失败", str(message))

        if self._refresh_pending:
            self._refresh_pending = False
            self.refresh_all_accounts()

    # ---------------- 退出清理 ----------------

    def closeEvent(self, event):
        self._closing = True

        try:
            if hasattr(self, "emulator_timer"):
                self.emulator_timer.stop()
        except Exception:
            pass

        # 停止所有正在运行的剧情脚本
        for script_worker in list(self._script_workers.values()):
            try:
                script_worker.stop()
                if script_worker.isRunning():
                    # ADB/UIAutomator commands have their own timeouts; wait
                    # for safe worker shutdown before destroying its QThread.
                    script_worker.wait()
            except Exception:
                pass
        self._script_workers.clear()

        # 停止本机辅助端
        try:
            if self.client:
                self.client.stop()
        except Exception as exc:
            self.write_log(f"停止辅助端失败：{exc}", "error")

        # 停止中控服务
        try:
            if self.server:
                self.server.stop()
        except Exception as exc:
            self.write_log(f"停止中控服务失败：{exc}", "error")

        # 停止 TXT 导入
        if self._import_worker is not None:
            try:
                self._import_worker.cancel()
                self._import_worker.wait()
            except Exception:
                pass

        # 等待模拟器扫描任务结束
        if self._emulator_worker is not None:
            try:
                if self._emulator_worker.isRunning():
                    self._emulator_worker.wait()
            except Exception:
                pass

        # 等待其他后台任务
        for worker in list(self._workers):
            try:
                if worker.isRunning():
                    worker.wait()
            except Exception:
                pass

        self._workers.clear()
        self._worker_callbacks.clear()

        event.accept()
