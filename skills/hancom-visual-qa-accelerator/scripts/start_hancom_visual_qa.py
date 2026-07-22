#!/usr/bin/env python3
"""Fail-closed direct opener and environment preflight for Hancom visual QA."""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import platform
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any


DEFAULT_HWP_EXE = Path(
    r"C:\Program Files (x86)\HNC\Office 2022\HOffice120\bin\hwp.exe"
)
OPEN_SCHEMA = "hancom.direct_open_result.v1"
ENVIRONMENT_SCHEMA = "hancom.visual_qa_environment.v1"
TH32CS_SNAPPROCESS = 0x00000002
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
MAX_PATH = 260
PROCESS_TERMINATE = 0x0001
WM_CLOSE = 0x0010


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", wintypes.WPARAM),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * MAX_PATH),
    ]


class VS_FIXEDFILEINFO(ctypes.Structure):
    _fields_ = [
        ("dwSignature", wintypes.DWORD),
        ("dwStrucVersion", wintypes.DWORD),
        ("dwFileVersionMS", wintypes.DWORD),
        ("dwFileVersionLS", wintypes.DWORD),
        ("dwProductVersionMS", wintypes.DWORD),
        ("dwProductVersionLS", wintypes.DWORD),
        ("dwFileFlagsMask", wintypes.DWORD),
        ("dwFileFlags", wintypes.DWORD),
        ("dwFileOS", wintypes.DWORD),
        ("dwFileType", wintypes.DWORD),
        ("dwFileSubtype", wintypes.DWORD),
        ("dwFileDateMS", wintypes.DWORD),
        ("dwFileDateLS", wintypes.DWORD),
    ]


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def sha256_json(value: object) -> str:
    payload = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest().upper()


def hwp_processes() -> list[dict[str, Any]]:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snapshot == INVALID_HANDLE_VALUE:
        raise OSError(ctypes.get_last_error(), "CreateToolhelp32Snapshot failed")
    entry = PROCESSENTRY32W()
    entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
    processes: list[dict[str, Any]] = []
    try:
        if kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            while True:
                if entry.szExeFile.lower() == "hwp.exe":
                    processes.append(
                        {
                            "processId": int(entry.th32ProcessID),
                            "parentProcessId": int(entry.th32ParentProcessID),
                            "exeName": entry.szExeFile,
                        }
                    )
                if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                    break
    finally:
        kernel32.CloseHandle(snapshot)
    return processes


def visible_windows() -> list[dict[str, Any]]:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    windows: list[dict[str, Any]] = []
    enum_proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    @enum_proc_type
    def callback(hwnd: int, _: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buffer = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buffer, length + 1)
        process_id = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(process_id))
        windows.append(
            {
                "windowHandle": int(hwnd),
                "processId": int(process_id.value),
                "title": buffer.value,
            }
        )
        return True

    if not user32.EnumWindows(callback, 0):
        raise OSError(ctypes.get_last_error(), "EnumWindows failed")
    return windows


def owned_process_ids(processes: list[dict[str, Any]], root_process_id: int) -> set[int]:
    owned = {root_process_id}
    changed = True
    while changed:
        changed = False
        for item in processes:
            process_id = int(item["processId"])
            parent_id = int(item["parentProcessId"])
            if parent_id in owned and process_id not in owned:
                owned.add(process_id)
                changed = True
    return owned


def cleanup_launched_hwp(root_process_id: int) -> dict[str, Any]:
    """Close and, if necessary, terminate only the Hwp tree launched by this call."""
    before = hwp_processes()
    owned = owned_process_ids(before, root_process_id)
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    posted_to: list[int] = []
    for item in visible_windows():
        if int(item["processId"]) in owned:
            user32.PostMessageW(int(item["windowHandle"]), WM_CLOSE, 0, 0)
            posted_to.append(int(item["windowHandle"]))

    deadline = time.monotonic() + 2.0
    remaining: set[int] = set()
    while time.monotonic() < deadline:
        remaining = {
            int(item["processId"])
            for item in hwp_processes()
            if int(item["processId"]) in owned
        }
        if not remaining:
            break
        time.sleep(0.2)

    terminated: list[int] = []
    if remaining:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.TerminateProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        for process_id in sorted(remaining, reverse=True):
            handle = kernel32.OpenProcess(PROCESS_TERMINATE, False, process_id)
            if not handle:
                continue
            try:
                if kernel32.TerminateProcess(handle, 1):
                    terminated.append(process_id)
            finally:
                kernel32.CloseHandle(handle)
        time.sleep(0.5)

    remaining_after = {
        int(item["processId"])
        for item in hwp_processes()
        if int(item["processId"]) in owned
    }
    return {
        "rootProcessId": root_process_id,
        "ownedProcessIds": sorted(owned),
        "wmCloseWindowHandles": posted_to,
        "terminatedProcessIds": terminated,
        "remainingOwnedProcessIds": sorted(remaining_after),
        "ok": not remaining_after,
    }


def file_version(path: Path) -> str:
    version = ctypes.WinDLL("version", use_last_error=True)
    ignored = wintypes.DWORD()
    size = version.GetFileVersionInfoSizeW(str(path), ctypes.byref(ignored))
    if not size:
        return "not_available"
    buffer = ctypes.create_string_buffer(size)
    if not version.GetFileVersionInfoW(str(path), 0, size, buffer):
        return "not_available"
    pointer = ctypes.c_void_p()
    length = wintypes.UINT()
    if not version.VerQueryValueW(buffer, "\\", ctypes.byref(pointer), ctypes.byref(length)):
        return "not_available"
    info = ctypes.cast(pointer, ctypes.POINTER(VS_FIXEDFILEINFO)).contents
    return ".".join(
        str(part)
        for part in (
            info.dwFileVersionMS >> 16,
            info.dwFileVersionMS & 0xFFFF,
            info.dwFileVersionLS >> 16,
            info.dwFileVersionLS & 0xFFFF,
        )
    )


def registry_value(root: Any, subkey: str, name: str) -> str:
    try:
        import winreg

        with winreg.OpenKey(root, subkey) as key:
            value, _ = winreg.QueryValueEx(key, name)
            return str(value)
    except (FileNotFoundError, OSError, ImportError):
        return "not_available"


def font_registry_fingerprint() -> str:
    try:
        import winreg

        subkey = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts"
        entries: list[str] = []
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, subkey) as key:
            index = 0
            while True:
                try:
                    name, value, _ = winreg.EnumValue(key, index)
                except OSError:
                    break
                entries.append(f"{name}={value}")
                index += 1
        return hashlib.sha256("\n".join(sorted(entries)).encode("utf-8")).hexdigest().upper()
    except (OSError, ImportError):
        return "not_available"


def environment_evidence(hwp_exe: Path) -> dict[str, Any]:
    import winreg

    fields = {
        "osVersion": platform.version(),
        "hwpFileVersion": file_version(hwp_exe),
        "hwpExeSha256": sha256_file(hwp_exe),
        "appliedDpi": registry_value(
            winreg.HKEY_CURRENT_USER,
            r"Control Panel\Desktop\WindowMetrics",
            "AppliedDPI",
        ),
        "defaultPrinterDevice": registry_value(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows NT\CurrentVersion\Windows",
            "Device",
        ),
        "fontRegistrySha256": font_registry_fingerprint(),
    }
    return {
        "schemaVersion": ENVIRONMENT_SCHEMA,
        "fingerprint": sha256_json(fields),
        "fields": fields,
    }


def resolve_hwp(path: Path) -> Path:
    resolved = path.expanduser().resolve(strict=False)
    if not resolved.is_file():
        raise ValueError(f"Hwp.exe not found: {resolved}")
    return resolved


def fail(result: dict[str, Any], code: str, *, exit_code: int = 1, error: str | None = None) -> int:
    result["ok"] = False
    result["failureCode"] = code
    if error:
        result["error"] = error
    print(json.dumps(result, ensure_ascii=False))
    return exit_code


def command_environment(args: argparse.Namespace) -> int:
    try:
        if os.name != "nt":
            raise ValueError("Windows is required")
        hwp_exe = resolve_hwp(args.hwp_exe)
        result = environment_evidence(hwp_exe)
        result["ok"] = True
        result["hwpExe"] = str(hwp_exe)
    except (OSError, ValueError, ImportError) as exc:
        result = {
            "schemaVersion": ENVIRONMENT_SCHEMA,
            "ok": False,
            "failureCode": "ENVIRONMENT_PREFLIGHT_FAILED",
            "error": f"{type(exc).__name__}: {exc}",
        }
        print(json.dumps(result, ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


def command_open(args: argparse.Namespace) -> int:
    result: dict[str, Any] = {
        "schemaVersion": OPEN_SCHEMA,
        "ok": False,
        "launchMethod": "hwp_file_argument",
        "documentPath": str(args.document),
        "expectedSha256": args.expected_sha256.upper(),
        "expectedEnvironmentFingerprint": args.expected_environment_fingerprint.upper(),
    }
    started: subprocess.Popen[bytes] | None = None
    try:
        if os.name != "nt":
            return fail(result, "WINDOWS_REQUIRED", exit_code=2)
        hwp_exe = resolve_hwp(args.hwp_exe)
        document = args.document.expanduser().resolve(strict=False)
        result["documentPath"] = str(document)
        result["expectedWindowTitlePrefix"] = document.name
        if not document.is_file():
            return fail(result, "DOCUMENT_NOT_FOUND", exit_code=2)
        if document.suffix.lower() != ".hwpx":
            return fail(result, "NOT_HWPX", exit_code=2)
        sha_before = sha256_file(document)
        result["shaBefore"] = sha_before
        if sha_before != args.expected_sha256.upper():
            return fail(result, "PRELAUNCH_SHA_MISMATCH")
        before_processes = hwp_processes()
        result["hwpProcessesBefore"] = before_processes
        if before_processes:
            return fail(result, "EXISTING_HWP_PROCESS")
        environment = environment_evidence(hwp_exe)
        result["environmentFingerprint"] = environment["fingerprint"]
        result["environment"] = environment["fields"]
        if environment["fingerprint"] != args.expected_environment_fingerprint.upper():
            return fail(result, "ENVIRONMENT_FINGERPRINT_MISMATCH")

        started = subprocess.Popen([str(hwp_exe), str(document)])
        result["launchProcessId"] = started.pid
        deadline = time.monotonic() + args.timeout_seconds
        matches: list[dict[str, Any]] = []
        processes: list[dict[str, Any]] = []
        while time.monotonic() < deadline:
            time.sleep(0.25)
            processes = hwp_processes()
            process_ids = {item["processId"] for item in processes}
            matches = [
                item
                for item in visible_windows()
                if item["processId"] in process_ids
                and item["title"].lower().startswith(document.name.lower())
            ]
            if len(matches) == 1:
                break
        result["hwpProcessesAfter"] = processes
        if len(processes) != 1:
            result["cleanup"] = cleanup_launched_hwp(started.pid)
            return fail(result, "UNEXPECTED_HWP_PROCESS_COUNT")
        if len(matches) != 1:
            result["cleanup"] = cleanup_launched_hwp(started.pid)
            return fail(result, "EXPECTED_WINDOW_NOT_FOUND")
        sha_after = sha256_file(document)
        result["shaAfter"] = sha_after
        if sha_after != sha_before:
            result["cleanup"] = cleanup_launched_hwp(started.pid)
            return fail(result, "POSTLAUNCH_SHA_MISMATCH")
        result["ok"] = True
        result["failureCode"] = None
        result["windowProcessId"] = matches[0]["processId"]
        result["windowHandle"] = matches[0]["windowHandle"]
        result["windowTitle"] = matches[0]["title"]
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        if started is not None:
            try:
                result["cleanup"] = cleanup_launched_hwp(started.pid)
            except OSError as cleanup_error:
                result["cleanup"] = {
                    "ok": False,
                    "error": f"{type(cleanup_error).__name__}: {cleanup_error}",
                }
        return fail(
            result,
            "UNEXPECTED_EXCEPTION",
            exit_code=2,
            error=f"{type(exc).__name__}: {exc}",
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    environment = subparsers.add_parser("environment", help="print the receipt environment fingerprint")
    environment.add_argument("--hwp-exe", type=Path, default=DEFAULT_HWP_EXE)
    opener = subparsers.add_parser("open", help="open one SHA-pinned HWPX in a new Hancom process")
    opener.add_argument("--document", type=Path, required=True)
    opener.add_argument("--expected-sha256", required=True)
    opener.add_argument("--expected-environment-fingerprint", required=True)
    opener.add_argument("--hwp-exe", type=Path, default=DEFAULT_HWP_EXE)
    opener.add_argument("--timeout-seconds", type=float, default=15.0)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    if args.command == "environment":
        return command_environment(args)
    if args.timeout_seconds < 3 or args.timeout_seconds > 60:
        print(json.dumps({"ok": False, "error": "timeout-seconds must be between 3 and 60"}))
        return 2
    if not isinstance(args.expected_sha256, str) or len(args.expected_sha256) != 64:
        print(json.dumps({"ok": False, "error": "expected-sha256 must be 64 hex characters"}))
        return 2
    try:
        int(args.expected_sha256, 16)
    except ValueError:
        print(json.dumps({"ok": False, "error": "expected-sha256 must be hexadecimal"}))
        return 2
    if (
        not isinstance(args.expected_environment_fingerprint, str)
        or len(args.expected_environment_fingerprint) != 64
    ):
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "expected-environment-fingerprint must be 64 hex characters",
                }
            )
        )
        return 2
    try:
        int(args.expected_environment_fingerprint, 16)
    except ValueError:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "expected-environment-fingerprint must be hexadecimal",
                }
            )
        )
        return 2
    return command_open(args)


if __name__ == "__main__":
    sys.exit(main())
