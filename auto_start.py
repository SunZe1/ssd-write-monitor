import logging
import os
import shlex
import sys
import winreg

LOG = logging.getLogger(__name__)
REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
APP_NAME = "SSDMonitor"


def get_script_path():
    """获取主脚本完整路径"""
    base = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, "disk_monitor.py")


def expected_command():
    """返回当前运行入口对应的标准开机自启命令行。"""
    if getattr(sys, "frozen", False):
        return f'"{os.path.abspath(sys.executable)}"'
    script = os.path.abspath(get_script_path())
    pythonw = _find_pythonw()
    if os.path.isabs(pythonw) or os.sep in pythonw or "/" in pythonw:
        pythonw = os.path.abspath(pythonw)
    return f'"{pythonw}" "{script}"'


def _split_command(cmd):
    if not isinstance(cmd, str) or not cmd.strip():
        return []
    try:
        parts = shlex.split(cmd, posix=False)
    except ValueError:
        return []
    cleaned = []
    for part in parts:
        if len(part) >= 2 and part[0] == part[-1] and part[0] in ('"', "'"):
            part = part[1:-1]
        cleaned.append(part)
    return cleaned


def _norm_path(path):
    return os.path.normcase(os.path.abspath(path))


def _command_matches_current(cmd):
    """校验注册表命令行是否确实指向当前的 exe 或源码入口。"""
    parts = _split_command(cmd)
    if getattr(sys, "frozen", False):
        return len(parts) == 1 and _norm_path(parts[0]) == _norm_path(sys.executable)
    if len(parts) != 2:
        return False
    launcher, script = parts
    if _norm_path(script) != _norm_path(get_script_path()):
        return False
    if os.path.basename(launcher).lower() != "pythonw.exe":
        return False
    pythonw = _find_pythonw()
    if os.path.isabs(pythonw) or os.sep in pythonw or "/" in pythonw:
        return _norm_path(launcher) == _norm_path(pythonw)
    return launcher.lower() == "pythonw.exe"


def is_auto_start_enabled(verify_target=True):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_PATH, 0, winreg.KEY_READ) as key:
            value, _ = winreg.QueryValueEx(key, APP_NAME)
        if not verify_target:
            return True
        return isinstance(value, str) and _command_matches_current(value)
    except (FileNotFoundError, OSError):
        return False


def _find_pythonw():
    """查找 pythonw.exe，优先用当前解释器同目录"""
    # 1. 当前 python.exe 同目录下的 pythonw.exe（最可靠）
    exe_dir = os.path.dirname(sys.executable)
    pw = os.path.join(exe_dir, "pythonw.exe")
    if os.path.isfile(pw):
        return pw
    # 2. 当前解释器的 conda 环境根目录
    #    sys.executable 可能在 envs/xxx/Scripts/python.exe 或 envs/xxx/python.exe
    env_dir = exe_dir
    for _ in range(3):  # 向上最多找 3 层
        parent = os.path.dirname(env_dir)
        if parent == env_dir:
            break
        env_dir = parent
        pw2 = os.path.join(env_dir, "pythonw.exe")
        if os.path.isfile(pw2):
            return pw2
    # 3. 常见 conda 环境路径
    conda_candidates = [
        os.path.expanduser(r"~\.conda\envs\query\pythonw.exe"),
        os.path.expanduser(r"~\anaconda3\pythonw.exe"),
        os.path.expanduser(r"~\miniconda3\pythonw.exe"),
    ]
    for candidate in conda_candidates:
        if os.path.isfile(candidate):
            return candidate
    # 4. fallback 到 PATH
    return "pythonw.exe"


def set_auto_start(enabled):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, expected_command())
            else:
                try:
                    winreg.DeleteValue(key, APP_NAME)
                except FileNotFoundError:
                    pass
        return True
    except OSError:
        LOG.exception("设置开机自启失败")
        return False
