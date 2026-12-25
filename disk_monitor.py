"""Windows 多 SSD 写入监控：托盘、硬盘管理和采集调度。"""
import ctypes
from datetime import datetime, timedelta
import logging
from logging.handlers import RotatingFileHandler
import os
import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox, simpledialog

from PIL import Image, ImageDraw
import psutil
import pystray
from pystray import MenuItem as Item

from auto_start import is_auto_start_enabled, set_auto_start
from config_manager import load_config, DATA_DIR, ensure_dirs
from csv_logger import get_recent_trend
from monitor_service import MonitorService
from smart_reader import terminate_active_processes
from tray_popup import HoverIcon, TrayPopup
from tray_locator import TRAY_TITLE
from version import __version__

LOG = logging.getLogger(__name__)
GIB = 1024 ** 3
TIB = 1024 ** 4
HIGH_TEMP_THRESHOLD_C = 75
SHOW_TRIGGER_FILE = os.path.join(DATA_DIR, "show_window.trigger")
STATUS = {
    "ok": "正常", "offline": "未连接", "error": "读取失败",
    "unsupported": "暂不支持", "disabled": "已停用", "pending": "等待检测",
    "warning": "健康告警",
}
ICON_DOT_COLORS = {
    "ok": "#4ade80",
    "paused": "#94a3b8",
    "warning": "#f59e0b",
    "error": "#ef4444",
}


def enable_dpi_awareness():
    """在创建 Tk 窗口前声明 DPI 感知，确保高缩放屏下文字清晰、坐标一致。"""
    if os.name != "nt":
        return
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        return
    except (AttributeError, OSError):
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return
    except (AttributeError, OSError):
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except (AttributeError, OSError):
        pass


def signal_existing_instance(path=None):
    """重复启动时向已运行实例发送唤起主窗口的触发信号。"""
    target = path or SHOW_TRIGGER_FILE
    try:
        os.makedirs(os.path.dirname(os.path.abspath(target)), exist_ok=True)
        with open(target, "w", encoding="ascii") as stream:
            stream.write("show")
    except OSError:
        pass


def compute_next_collect_delay(now_dt, interval_minutes):
    """常规采集间隔外，在 23:59:55 和 00:00:05 附近自动对齐，降低跨夜未分配区间。"""
    regular = max(60.0, float(interval_minutes) * 60.0)
    pre_midnight = now_dt.replace(hour=23, minute=59, second=55, microsecond=0)
    to_pre = (pre_midnight - now_dt).total_seconds()
    if 5.0 <= to_pre < regular:
        return to_pre
    if now_dt.hour == 23 and now_dt.minute == 59 and now_dt.second >= 50:
        post_midnight = (now_dt + timedelta(days=1)).replace(hour=0, minute=0, second=5, microsecond=0)
        to_post = (post_midnight - now_dt).total_seconds()
        return min(regular, max(1.0, to_post))
    return regular


def _compute_icon_state(snapshot, paused=False):
    enabled = [disk for disk in snapshot.get("disks", []) if disk.get("enabled")]
    if snapshot.get("error") or any(
        disk.get("critical_warning") or disk.get("status") == "error"
        for disk in enabled
    ):
        return "error"
    if paused:
        return "paused"
    if (
        snapshot.get("export_error")
        or snapshot.get("pending")
        or not enabled
        or all(disk.get("status") == "offline" for disk in enabled)
    ):
        return "warning"
    return "ok"


def create_icon_image(state="ok"):
    image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((8, 12, 56, 52), radius=7, fill="#3498db", outline="#2980b9", width=3)
    draw.text((18, 23), "SSD", fill="white")
    dot_color = ICON_DOT_COLORS.get(state, ICON_DOT_COLORS["ok"])
    draw.ellipse((44, 40, 52, 48), fill=dot_color, outline="#ffffff", width=1)
    return image


class SingleInstance:
    """操作系统文件锁；同时识别没有持锁的旧版监控进程。"""
    def __init__(self, path):
        self.path = path
        self.stream = None

    def acquire(self):
        import msvcrt
        stream = open(self.path, "a+b")
        try:
            stream.seek(0)
            pid_text = stream.read().decode("ascii", errors="ignore").strip()
            if pid_text.isdigit() and int(pid_text) != os.getpid():
                try:
                    process = psutil.Process(int(pid_text))
                    args = process.cmdline()
                    script_paths = {
                        os.path.normcase(os.path.abspath(__file__)),
                        os.path.normcase(os.path.abspath(os.path.join(
                            os.path.dirname(os.path.dirname(self.path)), "disk_monitor.py"
                        ))),
                    }
                    same_script = any(
                        os.path.normcase(os.path.abspath(os.path.join(process.cwd(), arg))) in script_paths
                        for arg in args[1:]
                    )
                    same_exe = getattr(sys, "frozen", False) and os.path.normcase(process.exe()) == os.path.normcase(sys.executable)
                    if same_script or same_exe:
                        stream.close()
                        return False
                except (psutil.Error, OSError):
                    pass
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            stream.close()
            return False
        stream.seek(0)
        stream.truncate()
        stream.write(str(os.getpid()).encode("ascii"))
        stream.flush()
        self.stream = stream
        return True

    def close(self):
        if self.stream:
            import msvcrt
            self.stream.seek(0)
            msvcrt.locking(self.stream.fileno(), msvcrt.LK_UNLCK, 1)
            self.stream.close()
            self.stream = None


class MonitorApp:
    def __init__(self, root, service):
        self.root, self.service = root, service
        self.actions = queue.Queue()
        self.stop_event = threading.Event()
        self.request_event = threading.Event()
        self.paused = threading.Event()
        self.worker = None
        self.icon = None
        self.menu_signature = None
        self.row_data = {}
        self._sort_values = {}
        self._sort_col = None
        self._sort_reverse = False
        self._headings = {}
        self._icon_state = None
        self._notified_alerts = set()
        self._last_refresh_key = None
        self._window_dirty = True
        self._exit_deadline = None
        self.closing = False
        self.root.title(f"SSD 写入监控 v{__version__} · 硬盘管理")
        self.root.geometry("1180x600")
        self.root.minsize(960, 480)
        self.root.protocol("WM_DELETE_WINDOW", self.root.withdraw)
        self._build_window()
        self.popup = TrayPopup(self.root, self.show_window)
        self.root.withdraw()

    def _build_window(self):
        panel = ttk.Frame(self.root, padding=16)
        panel.pack(fill="both", expand=True)
        self.summary = ttk.Label(panel, text="正在扫描固态硬盘…", font=("Microsoft YaHei UI", 12, "bold"))
        self.summary.pack(anchor="w")
        notice_frame = ttk.Frame(panel)
        notice_frame.pack(fill="x", pady=(6, 10))
        self.notice = ttk.Label(notice_frame, text="", wraplength=1000, foreground="#8a4b00")
        self.notice.pack(side="left", fill="x", expand=True, anchor="w")
        self.dismiss_btn = ttk.Button(
            notice_frame, text="忽略提示", command=lambda: self.invoke(self.dismiss_notices)
        )
        controls = ttk.Frame(panel)
        controls.pack(fill="x", pady=(0, 10))
        for label, action in (
            ("立即采集 / 重新扫描", self.request_collect),
            ("启用 / 停用所选", self.toggle_selected),
            ("重命名", self.rename_selected),
            ("移除离线盘", self.remove_selected),
            ("查看所选盘趋势", self.show_history),
            ("导出 Excel", self.export_excel),
            ("打开日志目录", self.open_logs),
        ):
            ttk.Button(controls, text=label, command=lambda fn=action: self.invoke(fn)).pack(side="left", padx=(0, 8))
        columns = ("name", "volumes", "capacity", "today", "week", "total", "temperature", "health", "status", "last")
        table_frame = ttk.Frame(panel)
        table_frame.pack(fill="both", expand=True)
        self.table = ttk.Treeview(table_frame, columns=columns, show="headings", selectmode="browse")
        headings = (
            ("名称", 195), ("盘符", 70), ("容量", 80), ("今日已确认 GiB", 115),
            ("近七天 GiB", 95), ("累计 TiB", 95), ("温度 ℃", 70),
            ("健康度估计", 85), ("状态", 95), ("最后成功采样", 155),
        )
        self._headings = dict(zip(columns, (label for label, _ in headings)))
        for column, (label, width) in zip(columns, headings):
            self.table.heading(column, text=label, command=lambda c=column: self._sort_by(c))
            self.table.column(column, width=width, minwidth=60, stretch=column == "name")
        vertical = ttk.Scrollbar(table_frame, orient="vertical", command=self.table.yview)
        horizontal = ttk.Scrollbar(table_frame, orient="horizontal", command=self.table.xview)
        self.table.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        self.table.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)
        self.table.tag_configure("error", foreground="#b42318")
        self.table.tag_configure("warning", foreground="#b35b00")
        self.table.tag_configure("offline", foreground="#777777")
        self.table.bind("<<TreeviewSelect>>", lambda event: self.update_details())
        self.detail = ttk.Label(panel, text="选择硬盘查看型号、序列号和采样详情。", wraplength=1120)
        self.detail.pack(anchor="w", pady=(12, 4))
        self.process_label = ttk.Label(panel, text="", wraplength=1120, foreground="#555555")
        self.process_label.pack(anchor="w", pady=(4, 0))
        ttk.Label(
            panel, text="GiB / TiB 使用 1024 进制。跨日区间的写入单独保留，不强行分配到某一天。",
            foreground="#666666",
        ).pack(anchor="w", pady=(8, 0))

    def _sort_by(self, column):
        if self._sort_col == column:
            self._sort_reverse = not self._sort_reverse
        else:
            self._sort_col = column
            self._sort_reverse = False
        self._apply_sort()
        for col, base_label in self._headings.items():
            suffix = ""
            if col == self._sort_col:
                suffix = " ▼" if self._sort_reverse else " ▲"
            self.table.heading(col, text=base_label + suffix)

    def _apply_sort(self):
        if not self._sort_col:
            return
        items = list(self.table.get_children())
        if not items:
            return
        col = self._sort_col
        numeric_cols = {"capacity", "today", "week", "total", "temperature", "health"}
        if col in numeric_cols:
            with_val = []
            missing = []
            for iid in items:
                val = self._sort_values.get(iid, {}).get(col)
                if val is None:
                    missing.append(iid)
                else:
                    with_val.append((val, iid))
            with_val.sort(key=lambda pair: pair[0], reverse=self._sort_reverse)
            ordered = [iid for _, iid in with_val] + missing
        else:
            items.sort(
                key=lambda iid: str(self._sort_values.get(iid, {}).get(col) or "").lower(),
                reverse=self._sort_reverse,
            )
            ordered = items
        for index, iid in enumerate(ordered):
            self.table.move(iid, "", index)

    def invoke(self, action):
        try:
            action()
        except Exception as exc:
            LOG.exception("界面操作失败")
            messagebox.showerror("操作失败", str(exc), parent=self.root)

    def queued(self, action):
        def callback(icon, item):
            self.actions.put(action)
        return callback

    def request_collect(self):
        self.request_event.set()
        self.notice.configure(text="已请求采集和扫描，正在处理…")

    def show_window(self):
        self.popup.hide()
        self.refresh(force_window=True)
        self.root.deiconify()
        self.root.lift()

    def open_logs(self):
        os.startfile(DATA_DIR)

    def selected(self):
        selection = self.table.selection()
        if not selection:
            messagebox.showinfo("选择硬盘", "请先选择一块硬盘。", parent=self.root)
            return None
        return selection[0]

    def toggle_disk(self, disk_id):
        disk = next((row for row in self.service.snapshot()["disks"] if row["disk_id"] == disk_id), None)
        if not disk:
            return
        self.service.update_disk(disk_id, enabled=not disk["enabled"])
        self.request_collect()
        self.refresh(force_window=True)

    def toggle_selected(self):
        disk_id = self.selected()
        if disk_id:
            self.toggle_disk(disk_id)

    def remove_selected(self):
        disk_id = self.selected()
        if not disk_id:
            return
        disk = self.row_data.get(disk_id)
        if not disk:
            return
        if disk.get("online") and not disk_id.startswith("unidentified-"):
            messagebox.showinfo("无法移除", "当前硬盘仍在线，请先停用或断开连接后再移除。", parent=self.root)
            return
        if messagebox.askyesno("移除离线硬盘", f"确定从列表中移除“{disk['alias']}”吗？\n历史 Excel / SQLite 记录不会被删除。", parent=self.root):
            self.service.remove_disk(disk_id)
            self.refresh(force_window=True)

    def dismiss_notices(self):
        self.service.dismiss_notices()
        self.refresh(force_window=True)

    def export_excel(self):
        self.notice.configure(text="正在导出 Excel…")

        def run_export():
            try:
                self.service.export_excel_now()
                self.actions.put(lambda: (
                    self.refresh(force_window=True),
                    messagebox.showinfo("导出完成", "待写记录已同步到 Excel 工作簿。", parent=self.root),
                ))
            except Exception as exc:
                message = str(exc)
                self.actions.put(lambda: (
                    self.refresh(force_window=True),
                    messagebox.showerror("导出失败", message, parent=self.root),
                ))

        threading.Thread(target=run_export, daemon=True, name="excel-exporter").start()

    def rename_selected(self):
        disk_id = self.selected()
        if not disk_id:
            return
        disk = self.row_data[disk_id]
        alias = simpledialog.askstring("硬盘名称", "例如：系统盘、游戏盘、资料盘",
                                       initialvalue=disk["alias"], parent=self.root)
        if alias is not None:
            self.service.update_disk(disk_id, alias=alias)
            self.refresh(force_window=True)

    def toggle_pause(self):
        if self.paused.is_set():
            self.paused.clear()
            self.request_collect()
        else:
            self.paused.set()
        self.refresh(force_window=True)

    def set_interval(self, minutes):
        self.service.set_option("interval_minutes", minutes)
        if not self.paused.is_set():
            self.request_collect()

    def toggle_tracking(self):
        self.service.set_option("track_processes", not self.service.snapshot()["track_processes"])
        self.refresh(force_window=True)

    def toggle_excel_mode(self):
        current = self.service.snapshot().get("excel_export_mode", "realtime")
        target = "realtime" if current == "hourly" else "hourly"
        self.service.set_option("excel_export_mode", target)
        self.refresh(force_window=True)

    def toggle_autostart(self):
        enabled = not is_auto_start_enabled()
        if not set_auto_start(enabled):
            raise RuntimeError("开机自启设置失败，请查看运行日志")
        self.service.set_option("auto_start", enabled)

    def _disk_menu_item(self, disk):
        disk_id = disk["disk_id"]
        def checked(item):
            return any(row["disk_id"] == disk_id and row["enabled"] for row in self.service.snapshot()["disks"])
        return Item(
            disk["alias"], self.queued(lambda: self.toggle_disk(disk_id)),
            checked=checked, enabled=bool(disk.get("supported")),
        )

    def _interval_item(self, minutes):
        return Item(
            f"{minutes} 分钟", self.queued(lambda: self.set_interval(minutes)),
            checked=lambda item: self.service.snapshot()["interval_minutes"] == minutes, radio=True,
        )

    def build_menu(self, snapshot):
        disk_items = [self._disk_menu_item(disk) for disk in snapshot["disks"]]
        if not disk_items:
            disk_items = [Item("尚未发现硬盘", None, enabled=False)]
        return pystray.Menu(
            Item("硬盘管理 / 今日统计", self.queued(self.show_window), default=True),
            Item("立即采集 / 重新扫描", self.queued(self.request_collect)),
            Item("监控硬盘", pystray.Menu(*disk_items)),
            Item("立即导出 Excel", self.queued(self.export_excel)),
            Item("打开日志目录", self.queued(self.open_logs)),
            Item(lambda item: "恢复监控" if self.paused.is_set() else "暂停监控",
                 self.queued(self.toggle_pause)),
            Item("采集间隔", pystray.Menu(*(self._interval_item(n) for n in (5, 10, 30, 60)))),
            Item("低写入模式（按小时同步 Excel）", self.queued(self.toggle_excel_mode),
                 checked=lambda item: self.service.snapshot().get("excel_export_mode") == "hourly"),
            Item("整机进程 I/O 参考", self.queued(self.toggle_tracking),
                 checked=lambda item: self.service.snapshot()["track_processes"]),
            Item("开机自启", self.queued(self.toggle_autostart),
                 checked=lambda item: is_auto_start_enabled()),
            Item(f"版本 v{__version__}", None, enabled=False),
            Item("退出", self.queued(self.exit)),
        )

    def update_details(self):
        selected = self.table.selection()
        disk = self.row_data.get(selected[0]) if selected else None
        if not disk:
            return
        state = disk.get("state", {})
        health_source = disk.get("health_source", "")
        if health_source == "sata":
            health_note = "健康度来自 SATA SMART 磨损/剩余寿命属性。"
        elif health_source == "nvme" or disk.get("percentage_used") is not None:
            health_note = "健康度按 100% − NVMe 寿命已用百分比估算。"
        else:
            health_note = "当前设备未提供寿命百分比属性。"
        text = (
            f"型号：{disk.get('model', '未知')}　序列号：{disk.get('serial') or '未提供'}　"
            f"协议：{disk.get('protocol', '未知')}　路径：{disk.get('device', '')}\n"
            f"本日发现的未分配写入：{disk.get('today_unallocated', 0) / GIB:.4f} GiB　"
            f"通电：{disk.get('power_on_hours') if disk.get('power_on_hours') is not None else '—'} 小时　"
            f"寿命已用：{disk.get('percentage_used') if disk.get('percentage_used') is not None else '—'}%\n"
            f"{health_note}"
            f"{disk.get('health_warning') or disk.get('error') or state.get('day_note', '')}"
        )
        self.detail.configure(text=text)

    def _update_tray_icon(self, snapshot):
        if not self.icon:
            return
        state = _compute_icon_state(snapshot, self.paused.is_set())
        if state != self._icon_state:
            self._icon_state = state
            try:
                self.icon.icon = create_icon_image(state)
            except Exception:
                LOG.debug("更新托盘状态图标失败", exc_info=True)

    def _check_health_alerts(self, snapshot):
        if not self.icon:
            return
        active = set()
        for disk in snapshot.get("disks", []):
            if not disk.get("enabled"):
                continue
            disk_id = disk["disk_id"]
            alias = disk.get("alias") or disk.get("model") or "SSD"
            if disk.get("critical_warning"):
                detail = disk.get("health_warning") or "关键健康告警"
                key = (disk_id, "critical", detail)
                active.add(key)
                if key not in self._notified_alerts:
                    self._send_notification(f"{alias}：{detail}")
            temp = disk.get("temperature")
            if temp is not None and temp >= HIGH_TEMP_THRESHOLD_C:
                key = (disk_id, "temp")
                active.add(key)
                if key not in self._notified_alerts:
                    self._send_notification(f"{alias}：温度偏高（{temp}℃）")
        self._notified_alerts = active

    def _send_notification(self, message):
        try:
            self.icon.notify(message, title="SSD 健康告警")
        except Exception:
            LOG.debug("发送系统通知失败：%s", message, exc_info=True)

    def refresh(self, force_window=True):
        if self.icon and isinstance(self.icon, HoverIcon):
            self.icon.refresh_menu_state()
        snapshot = self.service.snapshot()
        self.popup.update(snapshot, self.paused.is_set())
        self._update_tray_icon(snapshot)
        self._check_health_alerts(snapshot)
        if self.icon and not self.icon.menu_open:
            signature = tuple(
                (disk["disk_id"], disk["alias"], disk["enabled"], disk.get("supported"))
                for disk in snapshot["disks"]
            )
            if signature != self.menu_signature:
                self.icon.menu = self.build_menu(snapshot)
                self.menu_signature = signature
            self.icon.update_menu()
        try:
            is_withdrawn = self.root.state() == "withdrawn"
        except tk.TclError:
            is_withdrawn = False
        if is_withdrawn and not force_window:
            self._window_dirty = True
            return

        enabled = [disk for disk in snapshot["disks"] if disk.get("enabled")]
        total = sum(disk["today_bytes"] for disk in enabled)
        gap = sum(disk["today_unallocated"] for disk in enabled)
        online = sum(disk.get("status") == "ok" for disk in enabled)
        mode = "已暂停" if self.paused.is_set() else ("采集中" if snapshot["collecting"] else "监控中")
        self.summary.configure(text=f"{mode}　今日已确认：{total / GIB:.3f} GiB　正常 {online} / 启用 {len(enabled)} 块")
        notices = [snapshot["error"], snapshot["export_error"], snapshot["recovery_notice"]]
        if snapshot["pending"]:
            mode_note = "（低写入模式，按小时同步）" if snapshot.get("excel_export_mode") == "hourly" else ""
            notices.append(f"{snapshot['pending']} 批数据已持久保存，等待写入 Excel{mode_note}。")
        if gap:
            notices.append(f"本日发现跨日未分配写入 {gap / GIB:.4f} GiB，详见明细日志。")
        if snapshot.get("legacy_notice"):
            notices.append("旧版记录已备份并保留，因缺少硬盘身份未自动绑定。")
        self.notice.configure(text="  ".join(text for text in notices if text))
        if snapshot.get("recovery_notice") or snapshot.get("legacy_notice"):
            if not self.dismiss_btn.winfo_manager():
                self.dismiss_btn.pack(side="right", padx=(8, 0))
        elif self.dismiss_btn.winfo_manager():
            self.dismiss_btn.pack_forget()

        ids = {disk["disk_id"] for disk in snapshot["disks"]}
        for existing in self.table.get_children():
            if existing not in ids:
                self.table.delete(existing)
        self.row_data = {disk["disk_id"]: disk for disk in snapshot["disks"]}
        self._sort_values = {}
        for disk_id, disk in self.row_data.items():
            state = disk.get("state", {})
            total_bytes = state.get("last_total_bytes", disk.get("total_bytes"))
            capacity = disk.get("capacity_bytes")
            last = state.get("last_sample_at", "")
            temperature = disk.get("temperature")
            week_bytes = disk.get("week_bytes")
            status = STATUS.get(disk.get("status"), "等待检测")
            if not disk.get("enabled"):
                status = "已停用" if disk.get("supported") else status
            values = (
                disk["alias"], ", ".join(disk.get("volumes", [])),
                f"{capacity / 10**9:.0f} GB" if capacity else "—",
                f"{disk['today_bytes'] / GIB:.3f}" if state else "—",
                f"{week_bytes / GIB:.3f}" if week_bytes is not None else "—",
                f"{total_bytes / TIB:.3f}" if total_bytes is not None else "—",
                temperature if temperature is not None else "—",
                f"{disk['health_percent']}%" if disk.get("health_percent") is not None else "—", status,
                last[:19].replace("T", " ") if last else "—",
            )
            self._sort_values[disk_id] = {
                "name": disk["alias"],
                "volumes": values[1],
                "capacity": capacity,
                "today": disk["today_bytes"] if state else None,
                "week": week_bytes,
                "total": total_bytes,
                "temperature": temperature,
                "health": disk.get("health_percent"),
                "status": status,
                "last": last,
            }
            if self.table.exists(disk_id):
                self.table.item(disk_id, values=values, tags=(disk.get("status", ""),))
            else:
                self.table.insert("", "end", iid=disk_id, values=values, tags=(disk.get("status", ""),))
        if self._sort_col:
            self._apply_sort()
        if not self.table.selection() and self.table.get_children():
            self.table.selection_set(self.table.get_children()[0])
        self.update_details()
        sources = snapshot["process_sources"]
        self.process_label.configure(text="整机进程 I/O 参考（未归属具体硬盘）： " + (
            "；".join(f"{row['name']} {row['delta_bytes'] / GIB:.3f} GiB" for row in sources)
            if sources else "暂无区间数据"
        ))
        self._window_dirty = False

    def show_history(self):
        disk_id = self.selected()
        if not disk_id:
            return
        name = self.row_data[disk_id]["alias"]
        self.notice.configure(text="正在读取最近 90 天趋势…")
        store = getattr(self.service, "store", None)

        def read():
            try:
                if store is not None:
                    rows = store.get_recent_trend(disk_id, days=90)
                else:
                    rows = get_recent_trend(disk_id, days=90)
                self.actions.put(lambda: (self.refresh(force_window=True), self._show_history_rows(name, rows)))
            except Exception as exc:
                message = str(exc)
                self.actions.put(lambda: (
                    self.refresh(force_window=True),
                    messagebox.showerror("读取趋势失败", message, parent=self.root),
                ))

        threading.Thread(target=read, daemon=True, name="history-reader").start()

    def _draw_history_chart(self, parent, rows):
        chart_rows = sorted(rows, key=lambda item: item["date"])[-30:]
        canvas = tk.Canvas(parent, height=160, background="#ffffff", highlightthickness=1,
                           highlightbackground="#e2e8f0")
        canvas.pack(fill="x", padx=12, pady=(0, 8))
        tooltip = ttk.Label(parent, text="鼠标悬停柱状图查看每日数值。", foreground="#475569")
        tooltip.pack(anchor="w", padx=12, pady=(0, 6))
        if not chart_rows:
            canvas.create_text(420, 80, text="暂无可绘制的趋势数据", fill="#64748b")
            return

        def render_bars(event=None):
            canvas.delete("all")
            width = max(canvas.winfo_width(), 600)
            height = 160
            pad_l, pad_r, pad_t, pad_b = 54, 16, 16, 26
            plot_w = max(10, width - pad_l - pad_r)
            plot_h = max(10, height - pad_t - pad_b)
            max_val = max((float(row.get("written_gib") or 0) for row in chart_rows), default=0.0)
            scale_max = max_val if max_val > 0 else 1.0
            canvas.create_line(pad_l, pad_t, pad_l, pad_t + plot_h, fill="#cbd5e1")
            canvas.create_line(pad_l, pad_t + plot_h, pad_l + plot_w, pad_t + plot_h, fill="#cbd5e1")
            canvas.create_text(pad_l - 6, pad_t + 4, text=f"{scale_max:.1f}", anchor="e", fill="#64748b",
                               font=("Microsoft YaHei UI", 8))
            canvas.create_text(pad_l - 6, pad_t + plot_h, text="0", anchor="e", fill="#64748b",
                               font=("Microsoft YaHei UI", 8))
            step = plot_w / len(chart_rows)
            bar_w = max(4, min(28, step * 0.72))
            for idx, row in enumerate(chart_rows):
                val = max(0.0, float(row.get("written_gib") or 0))
                bar_h = (val / scale_max) * plot_h
                cx = pad_l + step * (idx + 0.5)
                x0, x1 = cx - bar_w / 2, cx + bar_w / 2
                y0, y1 = pad_t + plot_h - bar_h, pad_t + plot_h
                rect_id = canvas.create_rectangle(x0, y0, x1, y1, fill="#3b82f6", outline="#2563eb")
                label_text = f"{row['date']}：已确认 {val:.3f} GiB"
                canvas.tag_bind(rect_id, "<Enter>", lambda e, t=label_text: tooltip.configure(text=t))
                if idx == 0 or idx == len(chart_rows) - 1 or idx == len(chart_rows) // 2:
                    canvas.create_text(cx, pad_t + plot_h + 12, text=row["date"][5:], fill="#64748b",
                                       font=("Microsoft YaHei UI", 8))

        canvas.bind("<Configure>", render_bars)
        parent.update_idletasks()
        render_bars()

    def _show_history_rows(self, name, rows):
        window = tk.Toplevel(self.root)
        window.title(f"{name} · 最近 90 天")
        window.geometry("880x620")
        ttk.Label(
            window,
            text="近 7 日采样日均仅除以有采样天数；托盘浮窗日均按总写入÷7摊薄。未分配量不计入日均。",
            padding=12,
        ).pack(anchor="w")
        self._draw_history_chart(window, rows)
        columns = ("date", "written_gib", "unallocated_gib", "avg_7d_gib", "sample_days")
        table = ttk.Treeview(window, columns=columns, show="headings")
        for column, title in zip(columns, ("日期", "已确认 GiB", "未分配 GiB", "近7日采样日均 GiB", "采样天数")):
            table.heading(column, text=title)
            table.column(column, width=155, anchor="center")
        scrollbar = ttk.Scrollbar(window, orient="vertical", command=table.yview)
        table.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        table.pack(fill="both", expand=True, padx=12, pady=(0, 12))
        for row in sorted(rows, key=lambda item: item["date"], reverse=True):
            table.insert("", "end", values=[
                f"{row[key]:.4f}" if isinstance(row[key], float) else row[key] for key in columns
            ])
        if not rows:
            ttk.Label(window, text="暂无已写入历史的趋势记录。", padding=12).pack()

    def _worker_loop(self):
        next_collect = 0
        next_retry = time.monotonic() + 30
        wall_prev = time.time()
        while not self.stop_event.is_set():
            now_mono = time.monotonic()
            now_wall = time.time()
            woke_from_sleep = (now_wall - wall_prev) > 90
            wall_prev = now_wall
            requested = self.request_event.is_set() or (woke_from_sleep and not self.paused.is_set())
            if requested or (not self.paused.is_set() and now_mono >= next_collect):
                self.request_event.clear()
                self.service.collect(stop_event=self.stop_event)
                if self.stop_event.is_set():
                    break
                delay = compute_next_collect_delay(
                    datetime.now(), self.service.snapshot()["interval_minutes"]
                )
                next_collect = time.monotonic() + delay
                next_retry = time.monotonic() + 30
            elif now_mono >= next_retry:
                if self.service.has_pending():
                    self.service.flush_pending(force=False)
                self.service.maybe_refresh_history()
                next_retry = time.monotonic() + 30
            self.request_event.wait(timeout=1)

    def _check_show_trigger(self):
        if os.path.exists(SHOW_TRIGGER_FILE):
            try:
                os.remove(SHOW_TRIGGER_FILE)
            except OSError:
                pass
            self.show_window()

    def _pump(self):
        if self.closing:
            return
        self._check_show_trigger()
        while True:
            try:
                action = self.actions.get_nowait()
            except queue.Empty:
                break
            self.invoke(action)
            if self.closing:
                return
        self.root.after(150, self._pump)

    def _refresh_loop(self):
        if not self.closing:
            try:
                is_withdrawn = self.root.state() == "withdrawn"
            except tk.TclError:
                is_withdrawn = False
            key = (self.service.revision(), datetime.now().date(), self.paused.is_set())
            if key != self._last_refresh_key or (self._window_dirty and not is_withdrawn):
                self._last_refresh_key = key
                self.invoke(lambda: self.refresh(force_window=False))
            self.root.after(3000, self._refresh_loop)

    def start(self):
        self.icon = HoverIcon("SSDMonitor", create_icon_image("ok"), TRAY_TITLE,
                              self.build_menu(self.service.snapshot()))
        # Windows 托盘消息循环与 Tk 主线程分离；所有 GUI 操作通过队列回主线程。
        threading.Thread(target=self.icon.run, daemon=True, name="tray").start()
        self.worker = threading.Thread(target=self._worker_loop, name="ssd-collector")
        self.worker.start()
        self.popup.start(self.icon)
        self._pump()
        self._refresh_loop()

    def exit(self):
        self.closing = True
        self.stop_event.set()
        self.request_event.set()
        terminate_active_processes()
        self.popup.close()
        self.summary.configure(text="正在完成当前采集并退出…")
        if self.icon:
            self.icon.stop()
        self._exit_deadline = time.monotonic() + 5.0
        self._wait_for_worker()

    def _wait_for_worker(self):
        if (
            self.worker
            and self.worker.is_alive()
            and (self._exit_deadline is None or time.monotonic() < self._exit_deadline)
        ):
            self.root.after(100, self._wait_for_worker)
        else:
            self.root.destroy()


def main():
    ensure_dirs()
    instance = SingleInstance(os.path.join(DATA_DIR, "ssd_monitor.lock"))
    if not instance.acquire():
        signal_existing_instance()
        return
    handler = RotatingFileHandler(os.path.join(DATA_DIR, "monitor.log"), maxBytes=2_000_000,
                                  backupCount=3, encoding="utf-8")
    logging.basicConfig(level=logging.INFO, handlers=[handler],
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    LOG.info("SSDMonitor v%s 启动 (frozen=%s)", __version__, getattr(sys, "frozen", False))
    enable_dpi_awareness()
    root = None
    app = None
    try:
        root = tk.Tk()
        root.withdraw()
        config = load_config()
        if config.get("auto_start") and not is_auto_start_enabled():
            if not set_auto_start(True):
                LOG.warning("自动启动设置未能恢复")
        app = MonitorApp(root, MonitorService(config))
        app.start()
        root.mainloop()
    except Exception as exc:
        LOG.exception("程序启动或运行失败")
        if os.name == "nt":
            ctypes.windll.user32.MessageBoxW(None, str(exc), "SSD 监控启动失败", 0x10)
    finally:
        if app:
            app.stop_event.set()
            app.request_event.set()
            terminate_active_processes()
            if app.worker:
                app.worker.join(timeout=5)
            if app.icon:
                app.icon.stop()
        if root:
            try:
                root.destroy()
            except tk.TclError:
                pass
        instance.close()


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--self-test":
        from diagnostics import run_self_test
        sys.exit(run_self_test(sys.argv[2]))
    main()
