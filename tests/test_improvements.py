"""v2.2.0 全部 16 项改进的回归与单元测试（仅使用临时目录和 mock）。"""
import copy
from datetime import date, datetime, timedelta
import os
from pathlib import Path
import tempfile
import threading
import time
import tkinter as tk
import unittest
from ctypes import wintypes
from unittest.mock import Mock, patch

from openpyxl import load_workbook

import auto_start
import config_manager
import csv_logger
import disk_monitor
from monitor_service import MonitorService
import smart_reader
from storage_db import HistoryStore
import tray_locator
from tray_popup import HoverIcon, LABELS, TrayPopup
from version import __version__, VERSION_TUPLE
from weekly_stats import GIB


def make_config():
    cfg = copy.deepcopy(config_manager.DEFAULT_CONFIG)
    cfg["track_processes"] = False
    return cfg


def nvme_payload(serial="SN-001", units=100, temp=42, used=2, warning=0):
    return {
        "model_name": "NVMe Test",
        "serial_number": serial,
        "device": {"protocol": "NVMe"},
        "user_capacity": {"bytes": 1_000_000_000_000},
        "nvme_smart_health_information_log": {
            "data_units_written": units,
            "temperature": temp,
            "percentage_used": used,
            "critical_warning": warning,
        },
    }


class MenuAndPopupTests(unittest.TestCase):
    def test_right_button_drag_out_clears_stuck_menu_open(self):
        with patch("tray_popup.pystray.Icon.__init__", return_value=None):
            icon = HoverIcon("test", None, "", None)
        icon._running = False
        icon._icon_handle = None
        with patch("tray_popup.pystray.Icon._on_notify", return_value=None), \
                patch("tray_popup.time.monotonic", return_value=10.0):
            icon._on_notify(0, 0x0204)
        self.assertTrue(icon.menu_open)
        icon.refresh_menu_state(now=10.1, button_down=False)
        self.assertTrue(icon.menu_open)
        icon.refresh_menu_state(now=10.3, button_down=False)
        self.assertFalse(icon.menu_open)
        # Held button past 3 seconds also unlocks safely.
        with patch("tray_popup.pystray.Icon._on_notify", return_value=None), \
                patch("tray_popup.time.monotonic", return_value=20.0):
            icon._on_notify(0, 0x0204)
        icon.refresh_menu_state(now=23.5, button_down=True)
        self.assertFalse(icon.menu_open)

    def test_popup_signature_ignores_irrelevant_fields_and_shows_sample_avg(self):
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        popup = TrayPopup(root, lambda: None)
        disk = {
            "disk_id": "d1",
            "alias": "系统盘",
            "enabled": True,
            "status": "ok",
            "today_bytes": 2 * GIB,
            "week_bytes": 10 * GIB,
            "week_days": 2,
            "health_percent": 98,
            "temperature": 40,
            "last_seen": "2026-12-25T10:00:00",
            "state": {"last_total_bytes": 5 * 1024 ** 4},
        }
        popup.update({"disks": [disk]})
        popup.render(wintypes.RECT(0, 0, 1920, 1080))
        first_card = popup.cards.winfo_children()[0]
        self.assertEqual(LABELS, ("今日写入：", "近七天写入：", "近七天日均写入：", "健康度：", "总写入："))
        texts = [child.cget("text") for child in first_card.winfo_children()]
        self.assertTrue(any("采样日均 5.00 GiB" in t for t in texts))

        # Changing non-displayed fields must NOT destroy/recreate card widgets.
        disk_copy = dict(disk, temperature=49, last_seen="2026-12-25T10:10:00")
        popup.update({"disks": [disk_copy]})
        popup.render(wintypes.RECT(0, 0, 1920, 1080))
        self.assertIs(popup.cards.winfo_children()[0], first_card)

    def test_popup_dpi_scaling_stays_within_work_area(self):
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        popup = TrayPopup(root, lambda: None)
        disks = [
            {
                "disk_id": f"d{i}", "alias": f"SSD {i}", "enabled": True, "status": "ok",
                "today_bytes": GIB, "week_bytes": 7 * GIB, "week_days": 7,
                "health_percent": 99, "state": {"last_total_bytes": 1024 ** 4},
            }
            for i in range(6)
        ]
        popup.update({"disks": disks})
        with patch.object(popup, "_dpi_scale", return_value=1.5):
            popup.render(wintypes.RECT(0, 0, 1000, 700))
        root.update_idletasks()
        cards = popup.cards.winfo_children()
        self.assertEqual(max(card.grid_info()["column"] for card in cards), 1)
        self.assertLessEqual(popup.canvas.winfo_reqwidth(), 1000)


class TrayLocatorOptimizationTests(unittest.TestCase):
    def test_taskbar_outside_tray_notify_area_is_ignored(self):
        locator = tray_locator.TrayIconLocator()
        point = [100, 1060]

        def cursor(target):
            target._obj.x, target._obj.y = point
            return True

        def cls(hwnd, target, length):
            target.value = "Shell_TrayWnd"
            return len(target.value)

        def win_rect(hwnd, target):
            target._obj.left, target._obj.top = 1600, 1032
            target._obj.right, target._obj.bottom = 1920, 1080
            return True

        with patch("tray_locator.USER.GetPhysicalCursorPos", side_effect=cursor), \
                patch("tray_locator.USER.WindowFromPhysicalPoint", return_value=10), \
                patch("tray_locator.USER.GetAncestor", return_value=10), \
                patch("tray_locator.USER.GetClassNameW", side_effect=cls), \
                patch("tray_locator.USER.FindWindowExW", return_value=20), \
                patch("tray_locator.USER.GetWindowRect", side_effect=win_rect):
            self.assertFalse(locator.hit())
            self.assertIsNone(locator.host)
            point[:] = [1700, 1060]
            locator.hit()
            self.assertEqual(locator.host, 10)


class AutoStartTests(unittest.TestCase):
    def test_verify_target_matches_current_and_rejects_moved_path(self):
        class FakeKey:
            def __init__(self, value):
                self.value = value
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        expected = auto_start.expected_command()
        with patch.object(auto_start.winreg, "OpenKey", return_value=FakeKey(expected)), \
                patch.object(auto_start.winreg, "QueryValueEx", return_value=(expected, 1)):
            self.assertTrue(auto_start.is_auto_start_enabled())
        moved = r'"C:\Moved\SSDMonitor.exe"'
        with patch.object(auto_start.winreg, "OpenKey", return_value=FakeKey(moved)), \
                patch.object(auto_start.winreg, "QueryValueEx", return_value=(moved, 1)):
            self.assertFalse(auto_start.is_auto_start_enabled(verify_target=True))
            self.assertTrue(auto_start.is_auto_start_enabled(verify_target=False))

    def test_set_auto_start_logs_error_instead_of_printing(self):
        with patch.object(auto_start.winreg, "OpenKey", side_effect=OSError("access denied")), \
                patch.object(auto_start.LOG, "exception") as log_exc, \
                patch("builtins.print") as mock_print:
            self.assertFalse(auto_start.set_auto_start(True))
        log_exc.assert_called_once()
        mock_print.assert_not_called()


class SmartReaderEnhancementTests(unittest.TestCase):
    def test_sata_extended_writes_health_and_usb_ssd_detection(self):
        data = {
            "model_name": "Crucial MX500",
            "serial_number": "SATA1234",
            "device": {"protocol": "SAT"},
            "ata_smart_attributes": {
                "table": [
                    {"id": 246, "name": "Lifetime_Writes_GiB", "raw": {"value": 1200}, "value": 100},
                    {"id": 202, "name": "Percent_Lifetime_Remain", "value": 92, "raw": {"value": 8}},
                ]
            },
        }
        parsed = smart_reader.parse_smart(data, "/dev/sda", "sat")
        self.assertTrue(parsed["is_ssd"])
        self.assertTrue(parsed["supported"])
        self.assertEqual(parsed["total_bytes"], 1200 * 1024 ** 3)
        self.assertEqual(parsed["health_percent"], 92)
        self.assertEqual(parsed["health_source"], "sata")

        used_data = copy.deepcopy(data)
        used_data["ata_smart_attributes"]["table"][1] = {
            "id": 231, "name": "Percent_Lifetime_Used", "value": 15, "raw": {"value": 15}
        }
        self.assertEqual(smart_reader.parse_smart(used_data, "/dev/sda", "sat")["health_percent"], 85)

        hdd = copy.deepcopy(data)
        hdd["rotation_rate"] = 7200
        self.assertFalse(smart_reader.parse_smart(hdd, "/dev/sdb", "ata")["is_ssd"])

    def test_win32_failure_falls_back_to_powershell(self):
        if os.name != "nt":
            self.skipTest("Windows only")
        smart_reader.clear_volume_cache()
        with patch.object(smart_reader, "_list_candidate_drives", return_value=["C:"]), \
                patch.object(smart_reader, "_win32_volume_info", side_effect=OSError("boom")), \
                patch.object(smart_reader, "_powershell_volume_map", return_value={0: ["C:"]}) as ps_fallback:
            result = smart_reader.volume_map()
        ps_fallback.assert_called_once()
        self.assertEqual(result, {0: ["C:"]})
        smart_reader.clear_volume_cache()

    def test_terminate_active_processes_stops_registered_popen(self):
        fake_proc = Mock()
        with smart_reader._PROC_LOCK:
            smart_reader._ACTIVE_PROCS.add(fake_proc)
        try:
            smart_reader.terminate_active_processes()
            fake_proc.terminate.assert_called_once()
        finally:
            with smart_reader._PROC_LOCK:
                smart_reader._ACTIVE_PROCS.discard(fake_proc)


class StorageAndCsvOptimizationTests(unittest.TestCase):
    def test_sqlite_store_ingest_query_and_excel_seed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            day1 = date(2026, 12, 20)
            day2 = date(2026, 12, 25)
            batch = {
                "id": "b1",
                "samples": [{
                    "record_id": "s1", "timestamp": "2026-12-20T10:00:00", "disk_id": "disk-1",
                    "name": "A", "model": "M", "serial": "S", "device": "/dev/sda",
                    "total_bytes": 1000, "delta_bytes": 500, "today_bytes": 500,
                    "unallocated_bytes": 0, "temperature": 40, "interval_start": "2026-12-20T09:50:00",
                    "note": "", "health_percent": 99, "percentage_used": 1, "health_warning": "",
                }],
                "days": [{
                    "date": day1.isoformat(), "disk_id": "disk-1", "name": "A",
                    "written_bytes": 2 * GIB, "unallocated_bytes": 0,
                    "start_bytes": 0, "end_bytes": 2 * GIB, "readings": 2,
                    "sampled_at": "2026-12-20T10:00:00", "note": "",
                }],
                "processes": [{
                    "record_id": "p1", "timestamp": "2026-12-20T10:00:00",
                    "name": "proc.exe", "pid": 123, "delta_bytes": 1024,
                }],
            }
            csv_logger.flush_batches([batch], root)
            store = HistoryStore(root)
            self.assertTrue(store.seed_from_excel(root))
            self.assertFalse(store.seed_from_excel(root))
            # Newer day ingested directly into SQLite (idempotent).
            batch2 = {
                "id": "b2", "samples": [], "processes": [],
                "days": [{
                    "date": day2.isoformat(), "disk_id": "disk-1", "name": "A",
                    "written_bytes": 4 * GIB, "unallocated_bytes": 0,
                    "start_bytes": 2 * GIB, "end_bytes": 6 * GIB, "readings": 3,
                    "sampled_at": "2026-12-25T10:00:00", "note": "",
                }],
            }
            store.ingest_batches([batch2, batch2])
            daily = store.get_recent_daily(day2)
            self.assertEqual(len(daily), 2)
            trend = store.get_recent_trend("disk-1", days=30, today=day2)
            latest = next(r for r in trend if r["date"] == day2.isoformat())
            self.assertAlmostEqual(latest["avg_7d_gib"], 3.0)
            self.assertEqual(latest["sample_days"], 2)

    def test_incremental_averages_and_readonly_trend_and_temp_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stale = root / ".xlsx-stale.xlsx"
            stale.write_bytes(b"tmp")
            old_ts = time.time() - 7200
            os.utime(stale, (old_ts, old_ts))

            def mk_day(d, gib):
                return {
                    "date": d, "disk_id": "a", "name": "a",
                    "written_bytes": gib * GIB, "unallocated_bytes": 0,
                    "start_bytes": 0, "end_bytes": 10 * GIB, "readings": 1,
                    "sampled_at": d + "T12:00:00", "note": "",
                }

            csv_logger.flush_batches([{"id": "1", "samples": [], "days": [
                mk_day("2026-10-01", 10), mk_day("2026-10-20", 4),
            ]}], root)
            self.assertFalse(stale.exists())
            csv_logger.flush_batches([{"id": "2", "samples": [], "days": [
                mk_day("2026-10-21", 8),
            ]}], root)
            book = load_workbook(root / "trend_summary.xlsx", read_only=True, data_only=True)
            try:
                rows = {r["date"]: r for r in csv_logger._records(book.active, csv_logger.TREND_COLUMNS)}
            finally:
                book.close()
            self.assertEqual(rows["2026-10-01"]["avg_7d_gib"], 10)
            self.assertEqual(rows["2026-10-21"]["avg_7d_gib"], 6)
            self.assertEqual(rows["2026-10-21"]["sample_days"], 2)

            # Corrupt trend file read via get_recent_trend must NOT create .bad backup.
            (root / "trend_summary.xlsx").write_bytes(b"not-a-zip")
            with self.assertRaises(Exception):
                csv_logger.get_recent_trend(directory=root)
            self.assertEqual(list(root.glob("*.bad")), [])


class ServiceEnhancementTests(unittest.TestCase):
    def test_dismiss_notices_history_dirty_hourly_mode_and_remove_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_config()
            cfg["recovery_notice"] = "恢复提示"
            cfg["legacy"] = {"backup_directory": str(root / "bak")}
            cfg["excel_export_mode"] = "hourly"
            exported = []
            reader_calls = []

            def fake_history(today):
                reader_calls.append(today)
                return []

            def fake_save(updated, state):
                pass

            devices = {"/dev/sda": nvme_payload()}
            service = MonitorService(
                cfg,
                scanner=lambda: [{"device": p, "dtype": "nvme"} for p in devices],
                reader=lambda p, d: smart_reader.parse_smart(devices[p], p, d),
                volumes=lambda: {},
                exporter=lambda batches: exported.append(batches),
                saver=fake_save,
                history_reader=fake_history,
                clock=lambda: datetime(2026, 12, 25, 10, 0),
                store=HistoryStore(root),
            )
            rev0 = service.revision()
            service.dismiss_notices()
            self.assertGreater(service.revision(), rev0)
            snap = service.snapshot()
            self.assertEqual(snap["recovery_notice"], "")
            self.assertFalse(snap["legacy_notice"])
            self.assertEqual(snap["legacy"]["backup_directory"], str(root / "bak"))

            # Hourly mode defers Excel export until force=True / export_excel_now().
            service.collect()
            self.assertEqual(len(exported), 0)
            self.assertTrue(service.has_pending())
            # Calling maybe_refresh_history repeatedly should not re-read Excel.
            calls_after_collect = len(reader_calls)
            service.maybe_refresh_history()
            service.maybe_refresh_history()
            self.assertEqual(len(reader_calls), calls_after_collect)

            service.export_excel_now()
            self.assertEqual(len(exported), 1)
            self.assertFalse(service.has_pending())

            # Cannot remove online disk; can remove offline disk.
            disk_id = next(iter(service.config["disks"]))
            with self.assertRaises(ValueError):
                service.remove_disk(disk_id)
            devices.clear()
            service.collect()
            service.remove_disk(disk_id)
            self.assertNotIn(disk_id, service.config["disks"])

    def test_collect_respects_stop_event(self):
        stop = threading.Event()
        stop.set()
        scanner = Mock(return_value=[{"device": "/dev/sda", "dtype": "nvme"}])
        service = MonitorService(make_config(), scanner=scanner, history_reader=lambda d: [])
        service.collect(stop_event=stop)
        scanner.assert_not_called()


class AppEnhancementTests(unittest.TestCase):
    def test_midnight_delay_and_icon_state_and_version(self):
        self.assertEqual(disk_monitor.compute_next_collect_delay(datetime(2026, 12, 25, 10, 0), 10), 600.0)
        self.assertEqual(disk_monitor.compute_next_collect_delay(datetime(2026, 12, 25, 23, 55), 10), 295.0)
        self.assertEqual(disk_monitor.compute_next_collect_delay(datetime(2026, 12, 25, 23, 59, 55), 10), 10.0)
        self.assertEqual(disk_monitor.compute_next_collect_delay(datetime(2026, 12, 26, 0, 0, 5), 10), 600.0)
        self.assertEqual(disk_monitor._compute_icon_state({"disks": [{"enabled": True, "status": "ok"}]}, False), "ok")
        self.assertEqual(disk_monitor._compute_icon_state({"disks": [{"enabled": True, "status": "ok"}]}, True), "paused")
        self.assertEqual(disk_monitor._compute_icon_state({"disks": [{"enabled": True, "status": "ok"}], "pending": 1}, False), "warning")
        self.assertEqual(disk_monitor._compute_icon_state({"disks": [{"enabled": True, "status": "ok", "critical_warning": 2}]}, False), "error")
        self.assertIsNotNone(disk_monitor.create_icon_image("error"))
        self.assertEqual(len(VERSION_TUPLE), 4)
        self.assertIn(__version__, Path("assets/version_info.txt").read_text(encoding="utf-8"))

    def test_signal_trigger_alerts_and_table_week_column_sorting(self):
        with tempfile.TemporaryDirectory() as tmp:
            trigger = Path(tmp) / "show.trigger"
            disk_monitor.signal_existing_instance(str(trigger))
            self.assertTrue(trigger.exists())

        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        devices = {
            "/dev/sda": nvme_payload(serial="A", units=100, temp=80, warning=4),
            "/dev/sdb": nvme_payload(serial="B", units=200, temp=40, warning=0),
        }
        service = MonitorService(
            make_config(),
            scanner=lambda: [{"device": p, "dtype": "nvme"} for p in devices],
            reader=lambda p, d: smart_reader.parse_smart(devices[p], p, d),
            volumes=lambda: {0: ["C:"], 1: ["D:"]},
            exporter=lambda batches: None,
            saver=lambda cfg, state: None,
            history_reader=lambda today: [],
        )
        service.collect()
        app = disk_monitor.MonitorApp(root, service)
        app.icon = Mock(menu_open=False, icon=None)
        app.refresh(force_window=True)
        # Notification fired once per alert key (critical + high temp).
        self.assertEqual(app.icon.notify.call_count, 2)
        app.refresh(force_window=True)
        self.assertEqual(app.icon.notify.call_count, 2)
        # Table includes week column and supports sorting.
        self.assertIn("week", app.table["columns"])
        app._sort_by("temperature")
        ordered = [app.row_data[iid]["temperature"] for iid in app.table.get_children()]
        self.assertEqual(ordered, [40, 80])
        app._sort_by("temperature")
        ordered_desc = [app.row_data[iid]["temperature"] for iid in app.table.get_children()]
        self.assertEqual(ordered_desc, [80, 40])


if __name__ == "__main__":
    unittest.main()
