"""通过 smartctl JSON 读取设备身份和主机写入量，并使用 Win32 API 映射盘符。"""
import ctypes
from ctypes import wintypes
import hashlib
import json
import logging
import os
import re
import shutil
import struct
import subprocess
import sys
import threading
import time

LOG = logging.getLogger(__name__)
_ORIG_SUBPROCESS_RUN = subprocess.run
_PROC_LOCK = threading.Lock()
_ACTIVE_PROCS = set()

_VOLUME_CACHE_LOCK = threading.Lock()
_VOLUME_CACHE_TTL = 60.0
_VOLUME_CACHE = {"sig": None, "at": 0.0, "by_number": {}, "by_serial": {}}

_PLACEHOLDER_SERIALS = {"unknown", "none", "n/a", "00000000"}
_IOCTL_STORAGE_GET_DEVICE_NUMBER = 0x002D1080
_IOCTL_STORAGE_QUERY_PROPERTY = 0x002D1400
_FILE_DEVICE_DISK = 7
_DRIVE_REMOVABLE = 2
_DRIVE_FIXED = 3
_FILE_SHARE_READ_WRITE = 0x00000003
_OPEN_EXISTING = 3
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


class SmartError(RuntimeError):
    pass


class _StorageDeviceNumber(ctypes.Structure):
    _fields_ = [
        ("DeviceType", wintypes.DWORD),
        ("DeviceNumber", wintypes.DWORD),
        ("PartitionNumber", wintypes.DWORD),
    ]


class _StoragePropertyQuery(ctypes.Structure):
    _fields_ = [
        ("PropertyId", wintypes.DWORD),
        ("QueryType", wintypes.DWORD),
        ("AdditionalParameters", ctypes.c_byte * 1),
    ]


def hidden_process_options():
    if os.name != "nt":
        return {}
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0
    return {"startupinfo": si, "creationflags": 0x08000000}


def _run_command(cmd, timeout=15):
    """运行可中断的隐藏窗口子进程；单测 patch subprocess.run 时自动兼容。"""
    if subprocess.run is not _ORIG_SUBPROCESS_RUN:
        return subprocess.run(
            cmd, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout, **hidden_process_options(),
        )
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        encoding="utf-8", errors="replace", **hidden_process_options(),
    )
    with _PROC_LOCK:
        _ACTIVE_PROCS.add(proc)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
        return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.communicate(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            pass
        raise
    finally:
        with _PROC_LOCK:
            _ACTIVE_PROCS.discard(proc)


def terminate_active_processes():
    """退出时终止仍在执行的只读子进程，避免界面长时间等待。"""
    with _PROC_LOCK:
        procs = list(_ACTIVE_PROCS)
    for proc in procs:
        try:
            proc.terminate()
        except OSError:
            pass


def find_smartctl():
    # 打包版本优先使用随程序附带的工具，避免依赖目标机器的 PATH。
    if getattr(sys, "frozen", False):
        bundled = os.path.join(getattr(sys, "_MEIPASS", ""), "smartctl.exe")
        if os.path.isfile(bundled):
            return bundled
    found = shutil.which("smartctl")
    if found:
        return found
    roots = [os.path.dirname(os.path.abspath(__file__)), os.path.dirname(sys.executable)]
    roots.append(getattr(sys, "_MEIPASS", roots[0]))
    candidates = [
        r"C:\Program Files\smartmontools\bin\smartctl.exe",
        r"C:\Program Files (x86)\smartmontools\bin\smartctl.exe",
        *(os.path.join(root, "smartctl.exe") for root in roots),
    ]
    return next((path for path in candidates if os.path.isfile(path)), None)


def _run_json(args):
    executable = find_smartctl()
    if not executable:
        raise SmartError("未找到 smartctl，请安装 smartmontools 或放入程序目录")
    try:
        result = _run_command([executable, *args, "-j"], timeout=15)
    except subprocess.TimeoutExpired as exc:
        raise SmartError("读取超时（15 秒）") from exc
    except OSError as exc:
        raise SmartError(f"无法运行 smartctl：{exc}") from exc
    try:
        data = json.loads(result.stdout)
    except (ValueError, TypeError) as exc:
        raise SmartError("smartctl 未返回有效 JSON，请使用支持 -j 的版本") from exc
    if not isinstance(data, dict):
        raise SmartError("smartctl JSON 格式错误")
    # smartctl 返回值是位掩码；健康告警位不能被当成命令执行失败。
    status = data.get("smartctl", {}).get("exit_status", result.returncode)
    if status & 3:
        messages = data.get("smartctl", {}).get("messages", [])
        detail = "; ".join(item.get("string", "") for item in messages)
        raise SmartError(detail or "设备无法访问，请检查连接及读取权限")
    return data


def scan_disks():
    data = _run_json(["--scan"])
    return [
        {"device": item["name"], "dtype": item.get("type", "auto")}
        for item in data.get("devices", []) if item.get("name")
    ]


def _integer(value):
    if isinstance(value, bool) or isinstance(value, float):
        return None
    try:
        result = int(str(value).replace(",", "").strip())
        return result if result >= 0 else None
    except (ValueError, TypeError):
        return None


def _identity(model, serial, wwn):
    if serial and serial.lower() not in _PLACEHOLDER_SERIALS:
        raw = "serial:" + model + ":" + serial
    elif wwn:
        raw = "wwn:" + wwn
    else:
        return None
    return "disk-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _normalize_serial(serial):
    if not serial:
        return ""
    cleaned = re.sub(r"[^0-9A-Z]", "", str(serial).upper())
    if len(cleaned) < 4 or cleaned.lower() in _PLACEHOLDER_SERIALS:
        return ""
    return cleaned


def _sata_bytes(data):
    """只接受属性名称明确标注的单位，未知型号不猜测 F1 的倍率。"""
    keywords = (
        "host_writes", "total_lbas_written", "total_writes",
        "lifetime_writes", "nand_writes", "flash_writes",
    )
    for attr in data.get("ata_smart_attributes", {}).get("table", []):
        name = str(attr.get("name", "")).lower()
        if not any(word in name for word in keywords):
            continue
        raw = _integer(attr.get("raw", {}).get("value"))
        if raw is None:
            continue
        if "32mib" in name:
            return raw * 32 * 1024 ** 2
        if "tib" in name:
            return raw * 1024 ** 4
        if "gib" in name:
            return raw * 1024 ** 3
        if "mib" in name:
            return raw * 1024 ** 2
    return None


def _sata_health(data):
    """解析常见 SATA SSD 磨损/剩余寿命 SMART 属性（0–100%）。"""
    remain_names = (
        "ssd_life_left", "percent_lifetime_remain", "media_wearout_indicator",
        "wear_leveling_count", "remaining_lifetime_perc",
    )
    used_names = ("percent_lifetime_used", "percentage_used_endurance_indicator")
    for attr in data.get("ata_smart_attributes", {}).get("table", []):
        name = str(attr.get("name", "")).lower()
        if any(token in name for token in remain_names):
            value = _integer(attr.get("value"))
            if value is not None and 0 <= value <= 100:
                return value
        elif any(token in name for token in used_names):
            value = _integer(attr.get("value"))
            if value is None or not (0 <= value <= 100):
                value = _integer(attr.get("raw", {}).get("value"))
            if value is not None and 0 <= value <= 100:
                return max(0, 100 - value)
    return None


def parse_smart(data, device, dtype):
    model = str(data.get("model_name") or data.get("product") or "未知型号").strip()
    serial = str(data.get("serial_number") or "").strip()
    wwn_data = data.get("wwn")
    wwn = json.dumps(wwn_data, sort_keys=True) if wwn_data else ""
    protocol = data.get("device", {}).get("protocol", dtype).upper()
    nvme = data.get("nvme_smart_health_information_log", {})
    has_ata_attrs = bool(data.get("ata_smart_attributes", {}).get("table"))
    total = None
    sata_health = None
    if nvme:
        units = _integer(nvme.get("data_units_written_s", nvme.get("data_units_written")))
        if units is not None:
            total = units * 512_000
    elif protocol == "ATA" or has_ata_attrs:
        total = _sata_bytes(data)
        sata_health = _sata_health(data)
    rotation_rate = data.get("rotation_rate")
    is_ssd = (
        bool(nvme)
        or protocol == "NVME"
        or rotation_rate == 0
        or (rotation_rate is None and (total is not None or sata_health is not None))
    )
    error = ""
    if total is None:
        error = "未提供可确认单位的主机写入计数"
    disk_id = _identity(model, serial, wwn)
    if not disk_id:
        error = "缺少可靠的序列号或 WWN，暂不自动累计"
    used = _integer(nvme.get("percentage_used"))
    if used is not None:
        health_percent = max(0, 100 - used)
        health_source = "nvme"
    elif sata_health is not None:
        health_percent = sata_health
        health_source = "sata"
    else:
        health_percent = None
        health_source = ""
    warnings = _integer(nvme.get("critical_warning")) or 0
    warning_labels = [
        label for bit, label in enumerate((
            "备用空间不足", "温度越过设备阈值", "可靠性下降", "设备进入只读", "易失性缓存备份故障",
        )) if warnings & (1 << bit)
    ]
    if warnings & ~31:
        warning_labels.append(f"其他关键告警 0x{warnings:02x}")
    return {
        "disk_id": disk_id, "device": device, "dtype": dtype,
        "model": model, "serial": serial, "wwn": wwn, "protocol": protocol,
        "capacity_bytes": data.get("user_capacity", {}).get("bytes", data.get("nvme_total_capacity")),
        "is_ssd": is_ssd, "total_bytes": total,
        "temperature": data.get("temperature", {}).get("current", nvme.get("temperature")),
        "percentage_used": used,
        "health_percent": health_percent,
        "health_source": health_source,
        "health_warning": "；".join(warning_labels),
        "available_spare": nvme.get("available_spare"),
        "media_errors": nvme.get("media_errors"),
        "power_on_hours": data.get("power_on_time", {}).get("hours", nvme.get("power_on_hours")),
        "critical_warning": warnings,
        "supported": total is not None and disk_id is not None and is_ssd,
        "error": error if is_ssd else "当前版本仅监控固态硬盘",
    }


def read_smart(device, dtype="auto"):
    # 每次采样都读取身份，防止拔盘后同一路径指向另一块设备。
    return parse_smart(_run_json(["-i", "-A", "-d", dtype, device]), device, dtype)


def physical_disk_number(device):
    match = re.fullmatch(r"(?:/dev/)?sd([a-z]+)", device, flags=re.I)
    if match:
        number = 0
        for letter in match.group(1).lower():
            number = number * 26 + ord(letter) - ord("a") + 1
        return number - 1
    match = re.search(r"(?:PhysicalDrive|/dev/pd)(\d+)$", device, flags=re.I)
    return int(match.group(1)) if match else None


def clear_volume_cache():
    with _VOLUME_CACHE_LOCK:
        _VOLUME_CACHE.update(sig=None, at=0.0, by_number={}, by_serial={})


def _win32_kernel32():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetLogicalDriveStringsW.argtypes = [wintypes.DWORD, wintypes.LPWSTR]
    kernel.GetLogicalDriveStringsW.restype = wintypes.DWORD
    kernel.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    kernel.GetDriveTypeW.restype = wintypes.UINT
    kernel.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.DeviceIoControl.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
        ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
    ]
    kernel.DeviceIoControl.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    return kernel


def _list_candidate_drives(kernel=None):
    kernel = kernel or _win32_kernel32()
    needed = kernel.GetLogicalDriveStringsW(0, None)
    if not needed:
        return []
    buf = ctypes.create_unicode_buffer(needed + 2)
    length = kernel.GetLogicalDriveStringsW(len(buf), buf)
    if not length:
        return []
    roots = [part for part in buf[:length].split("\x00") if part]
    return [
        root[:2] for root in roots
        if kernel.GetDriveTypeW(root) in (_DRIVE_FIXED, _DRIVE_REMOVABLE)
    ]


def _query_drive_serial(kernel, handle):
    query = _StoragePropertyQuery(PropertyId=0, QueryType=0)
    out_buf = ctypes.create_string_buffer(1024)
    returned = wintypes.DWORD(0)
    ok = kernel.DeviceIoControl(
        handle, _IOCTL_STORAGE_QUERY_PROPERTY,
        ctypes.byref(query), ctypes.sizeof(query),
        out_buf, len(out_buf), ctypes.byref(returned), None,
    )
    if not ok or returned.value < 28:
        return ""
    serial_offset = struct.unpack_from("<I", out_buf.raw, 24)[0]
    if not (0 < serial_offset < returned.value):
        return ""
    raw = out_buf.raw[serial_offset:returned.value].split(b"\x00", 1)[0]
    return _normalize_serial(raw.decode("ascii", errors="ignore"))


def _win32_volume_info(drives=None):
    """使用 Win32 DeviceIoControl 零子进程查询盘符到物理盘号及序列号的映射。"""
    kernel = _win32_kernel32()
    drives = _list_candidate_drives(kernel) if drives is None else drives
    by_number = {}
    by_serial = {}
    queried_any = False
    for letter in drives:
        path = f"\\\\.\\{letter}"
        handle = kernel.CreateFileW(
            path, 0, _FILE_SHARE_READ_WRITE, None, _OPEN_EXISTING, 0, None,
        )
        if handle in (None, 0, _INVALID_HANDLE_VALUE):
            continue
        try:
            dev_num = _StorageDeviceNumber()
            returned = wintypes.DWORD(0)
            ok = kernel.DeviceIoControl(
                handle, _IOCTL_STORAGE_GET_DEVICE_NUMBER,
                None, 0, ctypes.byref(dev_num), ctypes.sizeof(dev_num),
                ctypes.byref(returned), None,
            )
            if ok and dev_num.DeviceType == _FILE_DEVICE_DISK:
                queried_any = True
                by_number.setdefault(int(dev_num.DeviceNumber), []).append(letter)
            serial = _query_drive_serial(kernel, handle)
            if serial:
                by_serial.setdefault(serial, []).append(letter)
        finally:
            kernel.CloseHandle(handle)
    for values in by_number.values():
        values.sort()
    for values in by_serial.values():
        values.sort()
    return queried_any, by_number, by_serial


def _powershell_volume_map():
    script = (
        "$ErrorActionPreference='Stop'; "
        "@(Get-Disk | ForEach-Object { "
        "$n=$_.Number; "
        "$letters=@(Get-Partition -DiskNumber $n -ErrorAction SilentlyContinue | "
        "Where-Object DriveLetter | ForEach-Object { [string]$_.DriveLetter + ':' }); "
        "[pscustomobject]@{number=$n; letters=$letters} "
        "}) | ConvertTo-Json -Compress -Depth 4"
    )
    try:
        result = _run_command(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            timeout=15,
        )
        if result.returncode:
            return {}
        data = json.loads(result.stdout or "[]")
        if isinstance(data, dict):
            data = [data]
        return {item["number"]: item.get("letters", []) for item in data}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {}


def volume_map():
    """盘符仅用于显示；优先 Win32 API + 缓存，异常时才回退 PowerShell。"""
    if os.name != "nt":
        return {}
    now = time.monotonic()
    try:
        drives = _list_candidate_drives()
        sig = tuple(sorted(drives))
    except OSError:
        drives = None
        sig = None
    with _VOLUME_CACHE_LOCK:
        if (
            sig is not None
            and _VOLUME_CACHE["sig"] == sig
            and now - _VOLUME_CACHE["at"] < _VOLUME_CACHE_TTL
        ):
            return {k: list(v) for k, v in _VOLUME_CACHE["by_number"].items()}

    ok = False
    by_number = {}
    by_serial = {}
    try:
        ok, by_number, by_serial = _win32_volume_info(drives)
    except OSError as exc:
        LOG.warning("Win32 盘符映射失败，回退 PowerShell：%s", exc)
    if not ok and not by_number:
        by_number = _powershell_volume_map()
    with _VOLUME_CACHE_LOCK:
        _VOLUME_CACHE.update(sig=sig, at=now, by_number=by_number, by_serial=by_serial)
    return {k: list(v) for k, v in by_number.items()}


def volumes_for_serial(serial):
    """当设备路径为 /dev/nvme0 等无法直接解析物理盘号时，按序列号匹配盘符。"""
    if os.name != "nt":
        return []
    key = _normalize_serial(serial)
    if not key:
        return []
    with _VOLUME_CACHE_LOCK:
        cached = _VOLUME_CACHE["by_serial"].get(key)
        at = _VOLUME_CACHE["at"]
    if cached is not None and time.monotonic() - at < _VOLUME_CACHE_TTL:
        return list(cached)
    volume_map()
    with _VOLUME_CACHE_LOCK:
        return list(_VOLUME_CACHE["by_serial"].get(key, []))
