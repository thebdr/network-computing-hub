#!/usr/bin/env python3
"""The OS seam: everything rcm asks of the operating system, in one module.

LinuxX11 is the reference implementation — the exact behaviour the manager
has always had, moved here verbatim. WindowsNative is the port's landing
strip: the pieces that could be written and parse-tested now are real
(detached spawn, process listing, ARP lookup, opening files, credentials
through the `keyring` package, typing them into a prompt through user32,
and system-wide hotkeys through RegisterHotKey), and everything still
owned by later phases of the port plan raises PlatformError naming that
plan, so nothing degrades silently.

`PLATFORM` is chosen once from sys.platform; the rest of the code imports it
and never asks "which OS?" again. The output parsers are module-level pure
functions so the Windows ones can be tested from any machine.
"""
from __future__ import annotations

import contextlib
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path


class PlatformError(RuntimeError):
    """This operation is not available on this platform (yet). Says why."""


# --------------------------------------------------------------------------- #
# programs we start, from the Windows .exe
# --------------------------------------------------------------------------- #
# The .exe (PyInstaller) points GTK at its own runtime folder through
# environment variables, and puts that folder on the DLL search path; both are
# inherited by every program it starts. A client that loads zlib1.dll or
# OpenSSL by name would then find GTK's copies before its own, and a GTK or
# Python program would look for its data in our folder. Children get neither.
FROZEN_BUNDLE = getattr(sys, "_MEIPASS", "") if getattr(sys, "frozen", False) else ""


def child_environ(environ: dict, bundle: str) -> dict:
    """`environ` without what a frozen app at `bundle` set for itself.

    Drops PyInstaller's own `_PYI_*` markers and every variable pointing into
    the bundle (GI_TYPELIB_PATH, GTK_*, XDG_DATA_DIRS…); PATH loses only its
    entries inside the bundle. Not frozen (`bundle` empty): unchanged.
    """
    if not bundle:
        return dict(environ)
    root = os.path.normcase(os.path.normpath(bundle))

    def inside(path: str) -> bool:
        p = os.path.normcase(os.path.normpath(path.strip().strip('"')))
        return p == root or p.startswith(root + os.sep)

    env = {}
    for key, value in environ.items():
        if key.upper().startswith("_PYI_"):
            continue
        if key.upper() == "PATH":
            env[key] = os.pathsep.join(
                p for p in value.split(os.pathsep) if p and not inside(p))
        elif os.path.normcase(bundle) not in os.path.normcase(value):
            env[key] = value
    return env


_dll_dir_lock = threading.Lock()


@contextlib.contextmanager
def _dll_dir_not_inherited():
    """Clear the frozen app's DLL directory while a child is created.

    Only for the instant of CreateProcess: GTK itself still loads DLLs from
    there later (pixbuf loaders, on first use), so it is put back at once.
    """
    if not (FROZEN_BUNDLE and os.name == "nt"):
        yield
        return
    import ctypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetDllDirectoryW.restype = ctypes.c_uint32
    kernel32.SetDllDirectoryW.argtypes = [ctypes.c_wchar_p]
    buf = ctypes.create_unicode_buffer(32768)
    with _dll_dir_lock:
        had = kernel32.GetDllDirectoryW(len(buf), buf) > 0
        kernel32.SetDllDirectoryW(None)
        try:
            yield
        finally:
            kernel32.SetDllDirectoryW(buf.value if had else None)


def start_child(argv, **kwargs) -> subprocess.Popen:
    """subprocess.Popen, minus what the frozen .exe set for itself."""
    kwargs["env"] = child_environ(kwargs.get("env") or os.environ, FROZEN_BUNDLE)
    with _dll_dir_not_inherited():
        return subprocess.Popen(argv, **kwargs)


def run_child(argv, *, input=None, timeout=None, capture_output=False,
              **kwargs) -> subprocess.CompletedProcess:
    """subprocess.run for a helper whose output we keep (ssh, a hook).

    Started through start_child, and on Windows without a console window:
    the windowed .exe has none to lend, so each would open its own.
    """
    if capture_output:
        kwargs["stdout"] = kwargs["stderr"] = subprocess.PIPE
    if os.name == "nt":
        kwargs["creationflags"] = (kwargs.get("creationflags", 0)
                                   | subprocess.CREATE_NO_WINDOW)
    with start_child(argv, **kwargs) as proc:
        try:
            out, err = proc.communicate(input, timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)


# --------------------------------------------------------------------------- #
# pure output parsers, testable everywhere
# --------------------------------------------------------------------------- #
def parse_ps_lines(text: str) -> list[tuple[int, str]]:
    """`ps -eo pid=,args=` output -> [(pid, command line)]."""
    rows: list[tuple[int, str]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        pid, _, args = line.partition(" ")
        try:
            rows.append((int(pid), args.strip()))
        except ValueError:
            continue
    return rows


def parse_xrandr_monitors(text: str) -> dict[int, tuple[int, int, int, int]]:
    """`xrandr --listactivemonitors` -> {1-based index: (x, y, w, h)}."""
    out: dict[int, tuple[int, int, int, int]] = {}
    for line in text.splitlines():
        m = re.match(r"\s*(\d+):\s+\S+\s+(\d+)/\d+x(\d+)/\d+\+(\d+)\+(\d+)", line)
        if m:
            idx, width, height, x, y = map(int, m.groups())
            out[idx + 1] = (x, y, width, height)
    return out


def parse_arp_windows(text: str, host: str) -> str:
    """Windows `arp -a` output -> the host's MAC as aa:bb:cc:dd:ee:ff, or ''."""
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == host:
            mac = parts[1].lower().replace("-", ":")
            if re.fullmatch(r"([0-9a-f]{2}:){5}[0-9a-f]{2}", mac):
                return mac
    return ""


# xdotool keysyms -> Windows virtual-key codes, for inject.steps' key:<keysym>.
_VK_NAMED = {"Return": 0x0D, "KP_Enter": 0x0D, "Tab": 0x09, "Escape": 0x1B,
             "BackSpace": 0x08, "space": 0x20, "Delete": 0x2E, "Insert": 0x2D,
             "Home": 0x24, "End": 0x23, "Prior": 0x21, "Next": 0x22,
             "Left": 0x25, "Up": 0x26, "Right": 0x27, "Down": 0x28,
             **{f"F{n}": 0x6F + n for n in range(1, 13)}}
_VK_MODIFIERS = {"ctrl": 0x11, "control": 0x11, "shift": 0x10, "alt": 0x12,
                 "super": 0x5B}
# Without the extended flag Windows reads these as their numpad twins.
_VK_EXTENDED = {0x2E, 0x2D, 0x24, 0x23, 0x21, 0x22, 0x25, 0x26, 0x27, 0x28}


def keysym_chord_to_vks(chord: str) -> list[tuple[int, bool]]:
    """An xdotool chord ("ctrl+a", "Return") -> [(virtual key, extended)].

    Modifiers come first, in the order written. A keysym with no Windows key
    raises ValueError naming it, rather than pressing something else.
    """
    keys: list[tuple[int, bool]] = []
    for part in chord.split("+"):
        name = part.strip()
        vk = _VK_MODIFIERS.get(name.lower()) or _VK_NAMED.get(name)
        if vk is None and len(name) == 1 and name.isascii() and name.isalnum():
            vk = ord(name.upper())
        if vk is None:
            raise ValueError(f"no Windows key for keysym {name!r} in {chord!r}")
        keys.append((vk, vk in _VK_EXTENDED))
    return keys


# --------------------------------------------------------------------------- #
# shortcuts.conf bindings -> Windows hotkeys
# --------------------------------------------------------------------------- #
MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN = 0x1, 0x2, 0x4, 0x8
_HOTKEY_MODIFIERS = {"super": MOD_WIN, "win": MOD_WIN,
                     "primary": MOD_CONTROL, "control": MOD_CONTROL,
                     "ctrl": MOD_CONTROL, "ctl": MOD_CONTROL,
                     "alt": MOD_ALT, "mod1": MOD_ALT,
                     "shift": MOD_SHIFT, "shft": MOD_SHIFT}
# GDK key names with a virtual key of their own, on any layout.
_VK_HOTKEY = {**_VK_NAMED, "Page_Up": 0x21, "Page_Down": 0x22, "Pause": 0x13,
              "Print": 0x2C, "Scroll_Lock": 0x91, "Menu": 0x5D,
              "KP_Multiply": 0x6A, "KP_Add": 0x6B, "KP_Subtract": 0x6D,
              "KP_Decimal": 0x6E, "KP_Divide": 0x6F,
              **{f"KP_{n}": 0x60 + n for n in range(10)},
              **{f"F{n}": 0x6F + n for n in range(13, 25)}}
# The only keys a hotkey may take without Ctrl, Alt or Win: nothing types
# with them, so no program loses a key it needs.
_VK_ALONE = {0x13, 0x2C, 0x91, *range(0x70, 0x88)}    # Pause, Print, Scroll, F1-F24
# GDK names for the ASCII punctuation; which key types each depends on the
# keyboard layout, so these go through vk_for_char.
_KEYSYM_CHARS = {
    "grave": "`", "minus": "-", "equal": "=", "bracketleft": "[",
    "bracketright": "]", "backslash": "\\", "semicolon": ";", "apostrophe": "'",
    "comma": ",", "period": ".", "slash": "/", "plus": "+", "less": "<",
    "greater": ">", "asciitilde": "~", "exclam": "!", "at": "@",
    "numbersign": "#", "dollar": "$", "percent": "%", "asciicircum": "^",
    "ampersand": "&", "asterisk": "*", "parenleft": "(", "parenright": ")",
    "underscore": "_", "braceleft": "{", "braceright": "}", "bar": "|",
    "colon": ":", "quotedbl": '"', "question": "?"}


def keysym_char(name: str) -> str:
    """The character a GDK key name stands for ("ograve" -> "ò"), or "".

    The ASCII names are known here; the rest (every layout's own letters) are
    asked of GDK, which a Python without PyGObject cannot do.
    """
    if len(name) == 1:
        return name
    if name in _KEYSYM_CHARS:
        return _KEYSYM_CHARS[name]
    try:
        import gi
        gi.require_version("Gdk", "3.0")
        from gi.repository import Gdk
    # No PyGObject, no GDK 3, or a `gi` folder that is not PyGObject at all.
    except (ImportError, ValueError, AttributeError):
        return ""
    code = Gdk.keyval_to_unicode(Gdk.keyval_from_name(name))
    return chr(code) if code else ""


def binding_to_hotkey(binding: str, vk_for_char=None) -> tuple[int, int]:
    """A shortcuts.conf binding ("<Super><Alt>1") -> (MOD_* flags, virtual key).

    `vk_for_char(char)` names the key that types a character on the current
    keyboard layout (0 for none); letters, digits and the named keys need no
    layout. Raises ValueError saying what is wrong with the binding: a
    modifier or key Windows does not have, or a key that would be taken from
    every program because nothing is held with it.
    """
    mods = 0
    for name in re.findall(r"<([^<>]*)>", binding):
        flag = _HOTKEY_MODIFIERS.get(name.strip().lower())
        if flag is None:
            raise ValueError(f"Windows has no <{name}> key")
        mods |= flag
    key = re.sub(r"<[^<>]*>", "", binding).strip()
    if not key:
        raise ValueError("it names no key, only modifiers")
    if len(key) == 1 and key.isascii() and key.isalnum():
        vk = ord(key.upper())
    else:
        vk = _VK_HOTKEY.get(key, 0)
    if not vk:
        char = keysym_char(key)
        vk = vk_for_char(char) if char and vk_for_char else 0
        if not vk:
            raise ValueError(f"this keyboard has no {key!r} key")
    if not mods & (MOD_WIN | MOD_CONTROL | MOD_ALT) and vk not in _VK_ALONE:
        raise ValueError("it needs Ctrl, Alt or Win -- alone it would take "
                         "the key from every program")
    return mods, vk



# --------------------------------------------------------------------------- #
# Linux / X11 — the machine this grew up on
# --------------------------------------------------------------------------- #
class LinuxX11:
    name = "linux-x11"
    window_control = True      # xdotool: search, activate, move, type
    system_shortcuts = True    # Cinnamon custom keybindings via gsettings
    hotkey_agent = False       # ...which run a command per key: nothing of ours stays running
    shortcut_host = "Cinnamon"
    shortcut_hint = ""
    super_name = "Super"
    desktop_files = True       # .desktop launcher + hicolor icon theme

    _keyring_backend = None    # lazy (Secret module, schema)

    # Capturing a shortcut: X says it all in the key event itself.
    super_keycodes: tuple[int, ...] = ()

    def captured_key(self, hardware_keycode: int) -> str:
        return ""

    # ---- processes -------------------------------------------------------- #
    def spawn_detached(self, argv: list[str], env: dict | None = None) -> None:
        e = dict(os.environ)
        if env:
            e.update(env)
        subprocess.Popen(argv, env=e, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)

    def process_command_lines(self) -> list[tuple[int, str]]:
        out = subprocess.run(["ps", "-eo", "pid=,args="], capture_output=True,
                             text=True).stdout
        return parse_ps_lines(out)

    # ---- windows ---------------------------------------------------------- #
    def xdotool(self, *args: str) -> str:
        try:
            return subprocess.run(["xdotool", *args], capture_output=True,
                                  text=True, timeout=10).stdout.strip()
        except Exception:
            return ""

    def session_window(self, pid: int, title_pattern: str) -> str:
        # By title alone, as it always was: a flatpak client reports its
        # sandbox's pid in _NET_WM_PID, so the pid cannot narrow it here.
        for w in self.xdotool("search", "--name", title_pattern).splitlines():
            if w.strip():
                return w.strip()
        return ""

    def screenshot_to(self, dest: Path) -> bool:
        if not shutil.which("gnome-screenshot"):
            return False
        subprocess.run(["gnome-screenshot", "--file", str(dest)],
                       capture_output=True)
        try:
            return bool(Path(dest).stat().st_size)
        except OSError:
            return False

    def credential_typing_problem(self) -> str:
        # xdotool cannot inject under Wayland; without this it fails silently.
        session = os.environ.get("XDG_SESSION_TYPE", "x11")
        if session != "x11":
            return (f"session is {session}, not X11 -- credential typing "
                    "will not work (ydotool is the fallback)")
        return ""

    # ---- network / displays ----------------------------------------------- #
    def ping(self, host: str, timeout: float = 1.0) -> bool | None:
        """One ICMP echo through the system ping (raw ICMP needs privileges
        it already has). None when it could not be asked: no ping, or a name
        that does not resolve."""
        if not shutil.which("ping"):
            return None
        wait = str(max(1, int(timeout + 0.999)))     # iputils takes whole seconds
        try:
            done = subprocess.run(["ping", "-n", "-q", "-c", "1", "-W", wait, host],
                                  stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, timeout=timeout + 5)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return {0: True, 1: False}.get(done.returncode)   # 2: could not send

    def mac_for_host(self, host: str) -> str:
        neigh = subprocess.run(["ip", "neigh", "show", host],
                               capture_output=True, text=True).stdout
        match = re.search(r"lladdr\s+([0-9a-f:]{17})", neigh)
        return match.group(1) if match else ""

    def monitor_geometry(self) -> dict[int, tuple[int, int, int, int]]:
        listing = subprocess.run(["xrandr", "--listactivemonitors"],
                                 capture_output=True, text=True).stdout
        return parse_xrandr_monitors(listing)

    # ---- desktop conveniences --------------------------------------------- #
    def notify(self, message: str) -> None:
        subprocess.run(["notify-send", "-a", "Remote Connections", "-t", "2500",
                        "Remote Connections", message], capture_output=True)

    def open_path(self, target: str) -> None:
        self.spawn_detached(["xdg-open", str(target)])

    def console_attached(self) -> bool:
        return True     # a terminal-less launch still has stdin for getpass

    # ---- credentials (libsecret; the operator's stored secrets stay put) -- #
    def _backend(self):
        if self._keyring_backend is None:
            try:
                import gi
                gi.require_version("Secret", "1")
                from gi.repository import Secret
                self._keyring_backend = (Secret, Secret.Schema.new(
                    "org.hyper.rcm", Secret.SchemaFlags.NONE,
                    {"app": Secret.SchemaAttributeType.STRING,
                     "key": Secret.SchemaAttributeType.STRING}))
            except Exception:
                self._keyring_backend = (None, None)
        return self._keyring_backend

    def secret_available(self) -> bool:
        return self._backend()[0] is not None

    def secret_get(self, key: str) -> str:
        Secret, schema = self._backend()
        if not Secret:
            return ""
        try:
            return Secret.password_lookup_sync(
                schema, {"app": "rcm", "key": key}, None) or ""
        except Exception:
            return ""

    def secret_set(self, key: str, password: str) -> bool:
        Secret, schema = self._backend()
        if not Secret:
            return False
        return bool(Secret.password_store_sync(
            schema, {"app": "rcm", "key": key}, Secret.COLLECTION_DEFAULT,
            f"rcm credential for {key}", password, None))

    def secret_clear(self, key: str) -> bool:
        Secret, schema = self._backend()
        if not Secret:
            return False
        try:
            return bool(Secret.password_clear_sync(
                schema, {"app": "rcm", "key": key}, None))
        except Exception:
            return False

    # ---- remote Windows PCs (backups) ------------------------------------- #
    _NO_REMOTE = ("backups drive Windows' own SMB and WMI clients, so they run "
                  "from the Windows build of the manager")

    def smb_connect(self, host: str, share: str, user: str,
                    password: str) -> tuple[str, bool]:
        raise PlatformError(self._NO_REMOTE)

    def smb_disconnect(self, unc: str) -> None:
        raise PlatformError(self._NO_REMOTE)

    def remote_start(self, host: str, user: str, password: str,
                     command_line: str, cwd: str) -> int:
        raise PlatformError(self._NO_REMOTE)


# --------------------------------------------------------------------------- #
# Windows — the port's landing strip
# --------------------------------------------------------------------------- #
class _Win32:
    """The user32 calls credential typing needs, the mpr ones backups use to
    reach admin shares, and the process queries session detection uses,
    bound on first use so this module still imports where there is no
    ctypes.windll."""

    INPUT_KEYBOARD = 1
    KEYEVENTF_EXTENDEDKEY = 0x1
    KEYEVENTF_KEYUP = 0x2
    KEYEVENTF_UNICODE = 0x4

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes as wt
        self.ctypes, self.wt = ctypes, wt
        u = self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        k = self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class KEYBDINPUT(ctypes.Structure):
            _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD),
                        ("dwFlags", wt.DWORD), ("time", wt.DWORD),
                        ("dwExtraInfo", ctypes.c_size_t)]

        class MOUSEINPUT(ctypes.Structure):   # never sent; sizes the union
            _fields_ = [("dx", wt.LONG), ("dy", wt.LONG),
                        ("mouseData", wt.DWORD), ("dwFlags", wt.DWORD),
                        ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t)]

        class _EVENT(ctypes.Union):
            _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT)]

        class INPUT(ctypes.Structure):
            _fields_ = [("type", wt.DWORD), ("event", _EVENT)]

        self.INPUT, self.KEYBDINPUT = INPUT, KEYBDINPUT
        self.ENUM_PROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        u.EnumWindows.argtypes = [self.ENUM_PROC, wt.LPARAM]
        u.GetForegroundWindow.restype = wt.HWND
        u.GetWindowTextLengthW.argtypes = [wt.HWND]
        u.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
        u.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
        u.IsWindowVisible.argtypes = [wt.HWND]
        u.IsIconic.argtypes = [wt.HWND]
        u.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
        u.BringWindowToTop.argtypes = [wt.HWND]
        u.SetForegroundWindow.argtypes = [wt.HWND]
        u.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
        u.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
        u.GetWindowThreadProcessId.restype = wt.DWORD
        u.AttachThreadInput.argtypes = [wt.DWORD, wt.DWORD, wt.BOOL]
        u.SendInput.argtypes = [wt.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
        u.SendInput.restype = wt.UINT
        k.GetCurrentThreadId.restype = wt.DWORD
        k.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        k.OpenProcess.restype = wt.HANDLE
        k.QueryFullProcessImageNameW.argtypes = [
            wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
        k.CloseHandle.argtypes = [wt.HANDLE]
        k.K32EnumProcesses.argtypes = [
            ctypes.POINTER(wt.DWORD), wt.DWORD, ctypes.POINTER(wt.DWORD)]
        nt = self.ntdll = ctypes.WinDLL("ntdll")
        nt.NtQueryInformationProcess.argtypes = [
            wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.ULONG,
            ctypes.POINTER(wt.ULONG)]
        nt.NtQueryInformationProcess.restype = ctypes.c_long

        class UNICODE_STRING(ctypes.Structure):
            _fields_ = [("Length", wt.USHORT), ("MaximumLength", wt.USHORT),
                        ("Buffer", ctypes.c_void_p)]

        self.UNICODE_STRING = UNICODE_STRING

        class NETRESOURCEW(ctypes.Structure):
            _fields_ = [("dwScope", wt.DWORD), ("dwType", wt.DWORD),
                        ("dwDisplayType", wt.DWORD), ("dwUsage", wt.DWORD),
                        ("lpLocalName", wt.LPWSTR), ("lpRemoteName", wt.LPWSTR),
                        ("lpComment", wt.LPWSTR), ("lpProvider", wt.LPWSTR)]

        self.NETRESOURCEW = NETRESOURCEW
        m = self.mpr = ctypes.WinDLL("mpr")
        m.WNetAddConnection2W.argtypes = [ctypes.POINTER(NETRESOURCEW),
                                          wt.LPCWSTR, wt.LPCWSTR, wt.DWORD]
        m.WNetAddConnection2W.restype = wt.DWORD
        m.WNetCancelConnection2W.argtypes = [wt.LPCWSTR, wt.DWORD, wt.BOOL]
        m.WNetCancelConnection2W.restype = wt.DWORD

        # Hotkeys: a window to receive them, and the loop that serves it.
        LRESULT = ctypes.c_ssize_t
        self.WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT,
                                          wt.WPARAM, wt.LPARAM)

        class WNDCLASSW(ctypes.Structure):
            _fields_ = [("style", wt.UINT), ("lpfnWndProc", self.WNDPROC),
                        ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                        ("hInstance", wt.HINSTANCE), ("hIcon", wt.HICON),
                        ("hCursor", wt.HANDLE), ("hbrBackground", wt.HBRUSH),
                        ("lpszMenuName", wt.LPCWSTR),
                        ("lpszClassName", wt.LPCWSTR)]

        self.WNDCLASSW = WNDCLASSW
        u.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
        u.RegisterClassW.restype = wt.ATOM
        u.CreateWindowExW.argtypes = [
            wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HWND, wt.HMENU,
            wt.HINSTANCE, wt.LPVOID]
        u.CreateWindowExW.restype = wt.HWND
        u.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        u.DefWindowProcW.restype = LRESULT
        u.PostQuitMessage.argtypes = [ctypes.c_int]
        u.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
        u.GetMessageW.restype = ctypes.c_int     # -1 on error, not just 0/1
        u.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
        u.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
        u.DispatchMessageW.restype = LRESULT
        u.UnregisterClassW.argtypes = [wt.LPCWSTR, wt.HINSTANCE]
        u.RegisterHotKey.argtypes = [wt.HWND, ctypes.c_int, wt.UINT, wt.UINT]
        u.UnregisterHotKey.argtypes = [wt.HWND, ctypes.c_int]
        u.FindWindowW.argtypes = [wt.LPCWSTR, wt.LPCWSTR]
        u.FindWindowW.restype = wt.HWND
        u.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        u.SendMessageTimeoutW.argtypes = [
            wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM, wt.UINT, wt.UINT,
            ctypes.POINTER(ctypes.c_size_t)]
        u.SendMessageTimeoutW.restype = LRESULT
        u.VkKeyScanW.argtypes = [wt.WCHAR]
        u.VkKeyScanW.restype = ctypes.c_short
        u.MessageBoxW.argtypes = [wt.HWND, wt.LPCWSTR, wt.LPCWSTR, wt.UINT]
        k.GetModuleHandleW.argtypes = [wt.LPCWSTR]
        k.GetModuleHandleW.restype = wt.HMODULE

    # ---- hotkeys ----------------------------------------------------------- #
    WM_DESTROY, WM_CLOSE, WM_HOTKEY = 0x0002, 0x0010, 0x0312
    WM_AGENT_OWNS = 0x8001              # WM_APP + 1: "is (mods << 16 | vk) yours?"
    MOD_NOREPEAT = 0x4000               # a held key fires once, not at the repeat rate

    def vk_for_char(self, char: str) -> int:
        """The key that types char on the current keyboard layout, or 0."""
        if len(char) != 1 or ord(char) > 0xFFFF:
            return 0
        code = self.user32.VkKeyScanW(char)
        return 0 if code == -1 else code & 0xFF

    def hotkey_free(self, mods: int, vk: int) -> bool:
        """Whether RegisterHotKey takes the combination now. Taken and handed
        straight back: Windows has no call that only asks."""
        probe = 0xBFFF                  # the last id an application may use
        if not self.user32.RegisterHotKey(None, probe, mods | self.MOD_NOREPEAT, vk):
            return False
        self.user32.UnregisterHotKey(None, probe)
        return True

    def agent_window(self, class_name: str) -> int:
        return self.user32.FindWindowW(class_name, None) or 0

    def agent_ask(self, hwnd: int, message: int, mods: int, vk: int) -> bool | None:
        """Send a running agent WM_AGENT_OWNS about a combination; its yes
        or no, or None when it does not answer."""
        reply = self.ctypes.c_size_t(0)
        sent = self.user32.SendMessageTimeoutW(
            hwnd, message, (mods << 16) | vk, 0,
            0x2, 1000, self.ctypes.byref(reply))            # SMTO_ABORTIFHUNG
        return bool(reply.value) if sent else None

    def close_window(self, hwnd: int) -> None:
        self.user32.PostMessageW(hwnd, self.WM_CLOSE, 0, 0)

    def hotkey_loop(self, class_name: str, combos: list[tuple[int, int]],
                    fired) -> None:
        """Hold `combos` [(mods, vk)] and call fired(index) on each press,
        until the agent's window is closed (WM_CLOSE, or the logon ending).

        The window is never shown: it is where WM_HOTKEY arrives, and what
        other rcm processes find by its class to ask or stop the agent.
        `fired` runs on this thread, between messages, so it must return at
        once. A combination Windows refuses is simply not held; WM_AGENT_OWNS
        says so.
        """
        ctypes, u = self.ctypes, self.user32
        owned: set[tuple[int, int]] = set()

        def handle(hwnd, message, wparam, lparam):
            if message == self.WM_HOTKEY:
                fired(wparam)
                return 0
            if message == self.WM_AGENT_OWNS:
                return int((wparam >> 16, wparam & 0xFFFF) in owned)
            if message == self.WM_DESTROY:
                u.PostQuitMessage(0)
                return 0
            return u.DefWindowProcW(hwnd, message, wparam, lparam)

        callback = self.WNDPROC(handle)      # kept alive for the loop's lifetime
        instance = self.kernel32.GetModuleHandleW(None)
        window_class = self.WNDCLASSW(lpfnWndProc=callback, hInstance=instance,
                                      lpszClassName=class_name)
        if not u.RegisterClassW(ctypes.byref(window_class)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            hwnd = u.CreateWindowExW(0, class_name, class_name, 0,
                                     0, 0, 0, 0, None, None, instance, None)
            if not hwnd:
                raise ctypes.WinError(ctypes.get_last_error())
            for index, (mods, vk) in enumerate(combos):
                if u.RegisterHotKey(hwnd, index, mods | self.MOD_NOREPEAT, vk):
                    owned.add((mods, vk))
            message = self.wt.MSG()
            while u.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
                u.TranslateMessage(ctypes.byref(message))
                u.DispatchMessageW(ctypes.byref(message))
        finally:
            u.UnregisterClassW(class_name, instance)

    def add_connection(self, unc: str, user: str, password: str) -> int:
        """Authenticate to a share without mapping a drive letter. 0 = done."""
        resource = self.NETRESOURCEW(dwType=1, lpRemoteName=unc)   # RESOURCETYPE_DISK
        return self.mpr.WNetAddConnection2W(self.ctypes.byref(resource),
                                            password, user, 0)

    def cancel_connection(self, unc: str) -> None:
        self.mpr.WNetCancelConnection2W(unc, 0, False)   # not if files are open

    def process_ids(self) -> list[int]:
        size = 1024
        while True:
            pids = (self.wt.DWORD * size)()
            got = self.wt.DWORD()
            if not self.kernel32.K32EnumProcesses(
                    pids, self.ctypes.sizeof(pids), self.ctypes.byref(got)):
                raise self.ctypes.WinError(self.ctypes.get_last_error())
            count = got.value // self.ctypes.sizeof(self.wt.DWORD)
            if count < size:       # a full array may have been cut short
                return [p for p in pids[:count] if p]
            size *= 2

    def command_line(self, pid: int) -> str:
        """The process's command line, or "" where Windows will not say.

        ProcessCommandLineInformation (60) needs only query-limited access,
        the same Task Manager's column gets by with.
        """
        ctypes = self.ctypes
        handle = self.kernel32.OpenProcess(0x1000, False, pid)  # query-limited
        if not handle:
            return ""
        try:
            need = self.wt.ULONG(0)
            buf = ctypes.create_string_buffer(512)
            status = self.ntdll.NtQueryInformationProcess(
                handle, 60, buf, len(buf), ctypes.byref(need))
            if status != 0 and need.value > len(buf):   # too small: retry
                buf = ctypes.create_string_buffer(need.value)
                status = self.ntdll.NtQueryInformationProcess(
                    handle, 60, buf, len(buf), ctypes.byref(need))
            if status != 0:
                return ""
            text = self.UNICODE_STRING.from_buffer(buf)
            if not text.Length or not text.Buffer:
                return ""
            return ctypes.wstring_at(text.Buffer, text.Length // 2)
        finally:
            self.kernel32.CloseHandle(handle)

    def top_level_windows(self) -> list[int]:
        found: list[int] = []
        callback = self.ENUM_PROC(lambda hwnd, _: found.append(hwnd or 0) or True)
        self.user32.EnumWindows(callback, 0)
        return [h for h in found if h]

    def visible(self, hwnd: int) -> bool:
        return bool(self.user32.IsWindowVisible(hwnd))

    def title(self, hwnd: int) -> str:
        size = self.user32.GetWindowTextLengthW(hwnd) + 1
        buf = self.ctypes.create_unicode_buffer(size)
        self.user32.GetWindowTextW(hwnd, buf, size)
        return buf.value

    def class_name(self, hwnd: int) -> str:
        buf = self.ctypes.create_unicode_buffer(256)
        self.user32.GetClassNameW(hwnd, buf, 256)
        return buf.value

    def pid(self, hwnd: int) -> int:
        pid = self.wt.DWORD()
        self.user32.GetWindowThreadProcessId(hwnd, self.ctypes.byref(pid))
        return pid.value

    def program(self, hwnd: int) -> str:
        """Image name of the process that owns the window, e.g. Radmin.exe."""
        handle = self.kernel32.OpenProcess(0x1000, False, self.pid(hwnd))  # query-limited
        if not handle:
            return ""
        try:
            size = self.wt.DWORD(1024)
            buf = self.ctypes.create_unicode_buffer(size.value)
            if self.kernel32.QueryFullProcessImageNameW(handle, 0, buf,
                                                        self.ctypes.byref(size)):
                return os.path.basename(buf.value)
            return ""
        finally:
            self.kernel32.CloseHandle(handle)

    def rect(self, hwnd: int) -> tuple[int, int, int, int]:
        r = self.wt.RECT()
        self.user32.GetWindowRect(hwnd, self.ctypes.byref(r))
        return r.left, r.top, r.right, r.bottom

    def foreground(self) -> int:
        return self.user32.GetForegroundWindow() or 0

    def activate(self, hwnd: int, timeout: float = 2.0) -> bool:
        """Bring hwnd to the front; True once Windows reports it there.

        Only the foreground thread may hand focus on, so the switch borrows
        that thread's input queue for its duration (AttachThreadInput).
        """
        u, k = self.user32, self.kernel32
        if u.IsIconic(hwnd):
            u.ShowWindow(hwnd, 9)   # SW_RESTORE
        deadline = time.time() + timeout
        while self.foreground() != hwnd:
            if time.time() > deadline:
                return False
            front = self.foreground()
            theirs = u.GetWindowThreadProcessId(front, None) if front else 0
            mine = k.GetCurrentThreadId()
            attached = bool(theirs and theirs != mine
                            and u.AttachThreadInput(mine, theirs, True))
            try:
                u.BringWindowToTop(hwnd)
                u.SetForegroundWindow(hwnd)
            finally:
                if attached:
                    u.AttachThreadInput(mine, theirs, False)
            time.sleep(0.05)
        return True

    def send_keys(self, events: list[tuple[int, int, int]]) -> None:
        """(virtual key, scan or UTF-16 unit, flags) events through SendInput."""
        batch = (self.INPUT * len(events))()
        for slot, (vk, scan, flags) in zip(batch, events):
            slot.type = self.INPUT_KEYBOARD
            slot.event.ki = self.KEYBDINPUT(vk, scan, flags, 0, 0)
        sent = self.user32.SendInput(len(events), batch,
                                     self.ctypes.sizeof(self.INPUT))
        if sent != len(events):
            raise RuntimeError("Windows refused the keystrokes (a prompt running "
                               "as administrator only takes input from an "
                               "elevated program)")


class WindowsNative:
    name = "windows"
    window_control = False
    system_shortcuts = True    # RegisterHotKey, held by `rcm agent`
    hotkey_agent = True        # Windows keeps no key -> command registry
    shortcut_host = "Windows"
    shortcut_hint = ("Windows keeps Win+letter and Win+digit for itself: "
                     "hold Ctrl, Alt or Shift with them.")
    super_name = "Win"
    desktop_files = False

    _TRAY_AGENT = ("not available on Windows yet -- moving windows arrives "
                   "with the tray agent phase of the port plan")

    # ---- processes -------------------------------------------------------- #
    def spawn_detached(self, argv: list[str], env: dict | None = None) -> None:
        e = dict(os.environ)
        if env:
            e.update(env)
        flags = (subprocess.DETACHED_PROCESS
                 | subprocess.CREATE_NEW_PROCESS_GROUP)
        start_child(argv, env=e, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, creationflags=flags)

    def process_command_lines(self) -> list[tuple[int, str]]:
        """Read in this process, never through PowerShell.

        The PowerShell Get-CimInstance query this replaces took 1.5-3 s on a
        quiet PC and 26 s on a busy one, and the manager runs it on its main
        loop every few seconds: the window was "Not responding" most of the
        time. Read from the kernel the same text takes ~35 ms.

        Processes Windows will not reveal (System, other users' unless
        elevated) have no command line. That means "unreadable", not "no
        arguments", so they are dropped: left in, an empty string matches
        web's deliberately unmatchable `^$`.
        """
        w32 = self._win32()
        rows: list[tuple[int, str]] = []
        for pid in w32.process_ids():
            args = w32.command_line(pid).strip()
            if args:
                rows.append((pid, args))
        return rows

    # ---- windows ---------------------------------------------------------- #
    _w32: _Win32 | None = None
    _typing_target = 0     # the window `windowactivate` last brought forward

    def _win32(self) -> _Win32:
        if self._w32 is None:
            self._w32 = _Win32()
        return self._w32

    def xdotool(self, *args: str) -> str:
        """The xdotool subcommands credential typing, calibrate and focusing
        use, done with user32 so rcm keeps one code path for both systems.

        X11's WM_CLASS names the program, while a Windows window class names
        the widget (#32770 is every dialog), so `search --class` also matches
        the owning program's image name: [Rr]admin finds Radmin.exe's prompt
        as it did under Wine. A window that will not come forward fails
        quietly, as with xdotool, but then `type` and `key` refuse: they go
        only to the window `windowactivate` last brought forward, and stop
        once it is no longer in front -- xdotool would type on into whatever
        took focus, and here that can be a password. Moving windows stays
        with the tray agent.
        """
        w32 = self._win32()
        cmd, rest = args[0], list(args[1:])
        if cmd == "search":
            # xdotool compiles its patterns case-insensitively too.
            pattern = re.compile(rest[-1], re.IGNORECASE)
            by_class = "--class" in rest
            hits = []
            for hwnd in w32.top_level_windows():
                if "--onlyvisible" in rest and not w32.visible(hwnd):
                    continue
                names = ((w32.class_name(hwnd), w32.program(hwnd)) if by_class
                         else (w32.title(hwnd),))
                if any(pattern.search(n) for n in names):
                    hits.append(str(hwnd))
            return "\n".join(hits)
        if cmd == "getwindowname":
            return w32.title(int(rest[-1]))
        if cmd == "getwindowfocus":
            return str(w32.foreground())
        if cmd == "getwindowgeometry":
            left, top, right, bottom = w32.rect(int(rest[-1]))
            return (f"WINDOW={rest[-1]}\nX={left}\nY={top}\n"
                    f"WIDTH={right - left}\nHEIGHT={bottom - top}")
        if cmd == "windowactivate":
            hwnd = int(rest[-1])
            self._typing_target = hwnd if w32.activate(hwnd) else 0
            return ""
        if cmd == "type":
            delay = int(rest[rest.index("--delay") + 1]) if "--delay" in rest else 12
            text = rest[rest.index("--") + 1] if "--" in rest else rest[-1]
            units = text.encode("utf-16-le")
            for i in range(0, len(units), 2):
                self._ensure_target_in_front(w32)
                unit = int.from_bytes(units[i:i + 2], "little")
                w32.send_keys([(0, unit, w32.KEYEVENTF_UNICODE),
                               (0, unit, w32.KEYEVENTF_UNICODE | w32.KEYEVENTF_KEYUP)])
                time.sleep(delay / 1000)
            return ""
        if cmd == "key":
            for chord in rest:
                try:
                    keys = keysym_chord_to_vks(chord)
                except ValueError as e:
                    raise RuntimeError(str(e)) from None
                self._ensure_target_in_front(w32)
                down = [(vk, 0, w32.KEYEVENTF_EXTENDEDKEY if ext else 0)
                        for vk, ext in keys]
                up = [(vk, 0, flags | w32.KEYEVENTF_KEYUP)
                      for vk, _, flags in reversed(down)]
                w32.send_keys(down + up)
            return ""
        raise PlatformError(f"window control ({cmd}) is {self._TRAY_AGENT}")

    def _ensure_target_in_front(self, w32: _Win32) -> None:
        if not self._typing_target:
            raise RuntimeError("the prompt would not come to the front -- "
                               "typed nothing")
        if w32.foreground() != self._typing_target:
            raise RuntimeError("the prompt is no longer in front -- stopped "
                               "typing so nothing lands in another window")

    def session_window(self, pid: int, title_pattern: str) -> str:
        """The live session's own window: visible, owned by its process, and
        whose title matches if any does.

        The process decides before the title does. An Explorer window open on
        \\\\host\\c$ names the host in its title too, and a title search alone
        would focus that instead of the RDP session.
        """
        w32 = self._win32()
        mine = [h for h in w32.top_level_windows()
                if w32.pid(h) == pid and w32.visible(h) and w32.title(h)]
        try:
            pattern = re.compile(title_pattern, re.IGNORECASE)
        except re.error:
            pattern = re.compile(re.escape(title_pattern), re.IGNORECASE)
        titled = [h for h in mine if pattern.search(w32.title(h))]
        return str((titled or mine or [""])[0])

    def screenshot_to(self, dest: Path) -> bool:
        return False

    def credential_typing_problem(self) -> str:
        return ""

    # ---- hotkeys ----------------------------------------------------------- #
    # Windows has no registry of "this key runs that command": a combination
    # belongs to whichever running program asked for it first. So one small
    # windowless process, `rcm agent`, holds them all and acts on each press.
    _AGENT_CLASS = "rcm-hotkey-agent"       # one per logon session
    _RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
    _RUN_VALUE = "NetworkComputingHub hotkeys"

    # Capturing a shortcut. GDK on Windows never reports the Windows key as a
    # modifier -- Win+Alt+1 arrives as <Alt>1 -- only as a key of its own,
    # pressed and released: these are its two hardware keycodes, so whoever
    # captures can follow it. Asking Windows instead whether the key is down
    # (GetKeyState, GetAsyncKeyState) answers for the last message GDK has
    # read, which is ahead of the event being handled: measured, both missed
    # the key on a quick press.
    super_keycodes = (0x5B, 0x5C)           # VK_LWIN, VK_RWIN

    def captured_key(self, hardware_keycode: int) -> str:
        """The letter or digit on a key being captured, or "" for any other.

        GDK names a key by what the held modifiers make it type, so Shift+1
        is "exclam" and AltGr+E is "EuroSign". The hardware keycode is the
        virtual key, which says which key it was.
        """
        vk = hardware_keycode
        return chr(vk).lower() if 0x30 <= vk <= 0x39 or 0x41 <= vk <= 0x5A else ""

    def hotkey_for(self, binding: str) -> tuple[int, int]:
        """binding_to_hotkey on this PC's keyboard layout."""
        return binding_to_hotkey(binding, self._win32().vk_for_char)

    def hotkey_free(self, mods: int, vk: int) -> bool:
        return self._win32().hotkey_free(mods, vk)

    def hotkey_agent_running(self) -> bool:
        return bool(self._win32().agent_window(self._AGENT_CLASS))

    def hotkey_agent_owns(self, mods: int, vk: int) -> bool | None:
        """Whether the running agent holds the combination; None with no
        agent, or one that does not answer."""
        w32 = self._win32()
        hwnd = w32.agent_window(self._AGENT_CLASS)
        return w32.agent_ask(hwnd, w32.WM_AGENT_OWNS, mods, vk) if hwnd else None

    def script_running(self, script) -> bool:
        """Whether AutoHotkey is running this script file.

        Every running script has a main window, hidden unless opened from
        its tray icon, of class AutoHotkey and titled "<the script's full
        path> - AutoHotkey v2...". The path is compared as a file, not as
        text: the same file is spelled several ways (case, a short name).
        """
        w32 = self._win32()
        for hwnd in w32.top_level_windows():
            if w32.class_name(hwnd) != "AutoHotkey":
                continue
            running = w32.title(hwnd).rsplit(" - AutoHotkey", 1)[0]
            try:
                if os.path.samefile(running, script):
                    return True
            except OSError:
                pass
        return False

    # Where AutoHotkey v2 is found: the Store edition's alias, then where
    # its installer puts it for everyone, or for one user.
    _AUTOHOTKEY = (r"%LOCALAPPDATA%\Microsoft\WindowsApps\AutoHotkeyV2.exe",
                   r"%ProgramFiles%\AutoHotkey\v2\AutoHotkey64.exe",
                   r"%ProgramFiles%\AutoHotkey\v2\AutoHotkey32.exe",
                   r"%LOCALAPPDATA%\Programs\AutoHotkey\v2\AutoHotkey64.exe",
                   r"%LOCALAPPDATA%\Programs\AutoHotkey\v2\AutoHotkey32.exe")

    def autohotkey(self) -> str:
        """The AutoHotkey v2 program on this PC, or "".

        Named, not left to whatever opens an .ahk file: that may be
        version 1, an editor, or nothing -- measured on a PC with the Store
        edition, where `assoc .ahk` knows of no program at all.
        """
        places = [shutil.which("AutoHotkeyV2.exe")] + [
            os.path.expandvars(place) for place in self._AUTOHOTKEY]
        # lexists: the Store edition's is an alias, which not every Python's
        # exists() can follow.
        return next((str(Path(place)) for place in places
                     if place and os.path.lexists(place)), "")

    def command_line(self, argv: list[str]) -> str:
        """argv as one command line that Explorer, or AutoHotkey, can start.

        Paths are spelled Windows' way: MSYS2's Python, started from its own
        shell, writes them with "/" -- pathlib included, so it is no help.
        """
        return subprocess.list2cmdline(
            part.replace("/", "\\") if os.path.isabs(part) else part
            for part in argv)

    def hotkey_agent_stop(self, timeout: float = 5.0) -> bool:
        """Close the running agent; True once it is gone (or was not there).
        Its combinations are free again the moment its window is."""
        w32 = self._win32()
        hwnd = w32.agent_window(self._AGENT_CLASS)
        if not hwnd:
            return True
        w32.close_window(hwnd)
        deadline = time.time() + timeout
        while w32.agent_window(self._AGENT_CLASS):
            if time.time() > deadline:
                return False
            time.sleep(0.05)
        return True

    def hotkey_agent_run(self, combos: list[tuple[int, int]], fired) -> bool:
        """Be the agent until told to stop. False, at once, when one is
        already running: two would only race for the same combinations."""
        w32 = self._win32()
        if w32.agent_window(self._AGENT_CLASS):
            return False
        w32.hotkey_loop(self._AGENT_CLASS, combos, fired)
        return True

    def hotkey_autostart(self, argv: list[str] | None) -> None:
        """Start `argv` at every logon (the user's own Run key), or with
        None stop doing so."""
        import winreg
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, self._RUN_KEY, 0,
                                winreg.KEY_SET_VALUE) as key:
            if argv:
                winreg.SetValueEx(key, self._RUN_VALUE, 0, winreg.REG_SZ,
                                  self.command_line(argv))
                return
            try:
                winreg.DeleteValue(key, self._RUN_VALUE)
            except FileNotFoundError:
                pass

    def hotkey_autostart_command(self) -> str:
        """The command line registered to start at logon, or ""."""
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self._RUN_KEY) as key:
                return str(winreg.QueryValueEx(key, self._RUN_VALUE)[0])
        except OSError:
            return ""

    # ---- network / displays ----------------------------------------------- #
    def ping(self, host: str, timeout: float = 1.0) -> bool | None:
        """One ICMP echo, in this process (IcmpSendEcho needs no admin and
        starts no ping.exe). None when it could not be asked: a name that
        does not resolve, or an IPv6 address, which this call cannot take."""
        import ctypes
        import socket
        import struct
        from ctypes import wintypes as wt
        try:
            address = socket.gethostbyname(host)
        except OSError:
            return None
        icmp = ctypes.WinDLL("iphlpapi", use_last_error=True)
        icmp.IcmpCreateFile.restype = wt.HANDLE
        icmp.IcmpSendEcho.argtypes = [wt.HANDLE, wt.ULONG, ctypes.c_void_p,
                                      wt.WORD, ctypes.c_void_p, ctypes.c_void_p,
                                      wt.DWORD, wt.DWORD]
        icmp.IcmpSendEcho.restype = wt.DWORD
        icmp.IcmpCloseHandle.argtypes = [wt.HANDLE]
        handle = icmp.IcmpCreateFile()
        if not handle or handle == wt.HANDLE(-1).value:
            return None
        try:
            payload = b"rcm"
            reply = ctypes.create_string_buffer(256)   # ICMP_ECHO_REPLY + data
            # IPAddr is the address in network byte order, as inet_aton's bytes.
            target = struct.unpack("<I", socket.inet_aton(address))[0]
            count = icmp.IcmpSendEcho(handle, target, payload, len(payload),
                                      None, reply, len(reply),
                                      max(1, int(timeout * 1000)))
            # A router's "host unreachable" is a reply too; only IP_SUCCESS
            # (Status, after the 4-byte Address) means the host itself answered.
            return bool(count) and struct.unpack_from("<I", reply.raw, 4)[0] == 0
        finally:
            icmp.IcmpCloseHandle(handle)

    def mac_for_host(self, host: str) -> str:
        out = subprocess.run(["arp", "-a", host], capture_output=True,
                             text=True,
                             creationflags=subprocess.CREATE_NO_WINDOW).stdout
        return parse_arp_windows(out, host)

    def monitor_geometry(self) -> dict[int, tuple[int, int, int, int]]:
        raise PlatformError(f"monitor placement is {self._TRAY_AGENT}")

    # ---- desktop conveniences --------------------------------------------- #
    def notify(self, message: str) -> None:
        """On the console when there is one. A windowed program (the hotkey
        agent, the .exe) has nowhere to print, so it says it in a box --
        from a thread of its own, since the box waits to be closed."""
        if self.console_attached():
            print(f"rcm: {message}", file=sys.stderr)
            return
        flags = 0x30 | 0x10000 | 0x40000    # warning icon, foreground, topmost
        # Not the manager's own title: `rcm focus` finds the manager by it.
        threading.Thread(target=self._win32().user32.MessageBoxW, daemon=True,
                         args=(None, message, "Remote Connections: shortcut",
                               flags)).start()

    def open_path(self, target: str) -> None:
        with _dll_dir_not_inherited():
            os.startfile(str(target))    # noqa: S606 -- the Windows "xdg-open"

    def console_attached(self) -> bool:
        """False in a windowed program (pythonw, NetworkComputingHub.exe).

        There no prompt can be answered: getpass would wait forever on a
        console that does not exist, even with stdout piped somewhere. Asked
        of the console's process list, not its window: a console program
        started with CREATE_NO_WINDOW has a console but no window.
        """
        import ctypes
        pids = (ctypes.c_uint32 * 1)()
        return ctypes.windll.kernel32.GetConsoleProcessList(pids, 1) > 0

    # ---- credentials (`keyring` -> Windows Credential Locker) -------------- #
    def _keyring(self):
        try:
            import keyring
            return keyring
        except ImportError:
            return None

    def secret_available(self) -> bool:
        return self._keyring() is not None

    def secret_get(self, key: str) -> str:
        kr = self._keyring()
        if not kr:
            return ""
        try:
            return kr.get_password("rcm", key) or ""
        except Exception:
            return ""

    def secret_set(self, key: str, password: str) -> bool:
        kr = self._keyring()
        if not kr:
            return False
        try:
            kr.set_password("rcm", key, password)
            return True
        except Exception:
            return False

    def secret_clear(self, key: str) -> bool:
        kr = self._keyring()
        if not kr:
            return False
        try:
            kr.delete_password("rcm", key)
            return True
        except Exception:
            return False

    # ---- remote Windows PCs (backups) ------------------------------------- #
    def smb_connect(self, host: str, share: str, user: str,
                    password: str) -> tuple[str, bool]:
        """Authenticate to \\\\host\\share; (UNC path, whether we opened it).

        The password goes to the API, never onto a command line the way
        `net use` would put it. Windows keeps one set of credentials per
        server, so when this PC already holds another (an Explorer window on
        \\\\host\\c$, say) that session is used if it reaches the share, and
        left as it was found.
        """
        unc = f"\\\\{host}\\{share}"
        w32 = self._win32()
        # No account means the default one: NULL, not an empty name.
        code = w32.add_connection(unc, user or None, password)
        if code == 0:
            return unc, True
        if code == 1219 and os.path.isdir(unc):
            return unc, False
        raise RuntimeError(f"{unc}: {w32.ctypes.FormatError(code).strip()} "
                           f"(error {code})")

    def smb_disconnect(self, unc: str) -> None:
        self._win32().cancel_connection(unc)

    # Starts one process through WMI over DCOM (RPC on 135 plus the dynamic
    # ports), below-normal priority so production software keeps the CPU.
    # The job, password included, arrives on stdin as JSON.
    _WMI_START = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
try {
    $job = [Console]::In.ReadToEnd() | ConvertFrom-Json
    $secret = ConvertTo-SecureString $job.password -AsPlainText -Force
    $cred = New-Object System.Management.Automation.PSCredential($job.user, $secret)
    $session = New-CimSession -ComputerName $job.host -Credential $cred `
        -SessionOption (New-CimSessionOption -Protocol Dcom)
    try {
        $startup = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly `
            -Property @{ PriorityClass = [uint32]16384; ShowWindow = [uint16]0 }
        $r = Invoke-CimMethod -CimSession $session -ClassName Win32_Process `
            -MethodName Create -Arguments @{ CommandLine = $job.command;
                CurrentDirectory = $job.cwd; ProcessStartupInformation = $startup }
        'OK|{0}|{1}' -f $r.ReturnValue, $r.ProcessId
    } finally { Remove-CimSession $session }
} catch { 'ERR|' + $_.Exception.Message }
"""
    _WMI_CREATE_ERRORS = {2: "access denied", 3: "insufficient privilege",
                          8: "unknown failure", 9: "path not found",
                          21: "invalid parameter"}

    def remote_start(self, host: str, user: str, password: str,
                     command_line: str, cwd: str) -> int:
        """Start command_line on host as user; its pid there. Does not wait."""
        import base64
        import json
        encoded = base64.b64encode(self._WMI_START.encode("utf-16-le")).decode()
        job = json.dumps({"host": host, "user": user, "password": password,
                          "command": command_line, "cwd": cwd})
        try:
            reply = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive",
                 "-EncodedCommand", encoded],
                input=job, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=120,
                creationflags=subprocess.CREATE_NO_WINDOW).stdout
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"{host}: WMI did not answer within 120 s") from None
        last = next((ln for ln in reversed(reply.splitlines())
                     if ln.startswith(("OK|", "ERR|"))), "ERR|no reply from PowerShell")
        if last.startswith("ERR|"):
            raise RuntimeError(f"{host}: WMI: {last[4:].strip()}")
        _, code, pid = last.split("|")
        if int(code):
            raise RuntimeError(f"{host}: WMI could not start the process: "
                               f"{self._WMI_CREATE_ERRORS.get(int(code), 'code ' + code)}")
        return int(pid)


PLATFORM = WindowsNative() if sys.platform == "win32" else LinuxX11()
