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
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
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


class FILETIME(ctypes.Structure):
    _fields_ = [
        ("dwLowDateTime", wintypes.DWORD),
        ("dwHighDateTime", wintypes.DWORD),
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


def configure_process_identity_api(kernel32: object) -> None:
    kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
    ]
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL


def process_identity_from_handle(
    kernel32: object,
    handle: object,
    process_id: int,
) -> dict[str, Any]:
    """Read a PID-reuse-resistant identity from an already pinned handle."""

    created = FILETIME()
    exited = FILETIME()
    kernel = FILETIME()
    user = FILETIME()
    if not kernel32.GetProcessTimes(
        handle,
        ctypes.byref(created),
        ctypes.byref(exited),
        ctypes.byref(kernel),
        ctypes.byref(user),
    ):
        raise OSError(ctypes.get_last_error(), f"GetProcessTimes failed for PID {process_id}")
    size = wintypes.DWORD(32768)
    buffer = ctypes.create_unicode_buffer(size.value)
    if not kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
        raise OSError(
            ctypes.get_last_error(),
            f"QueryFullProcessImageNameW failed for PID {process_id}",
        )
    created_value = (int(created.dwHighDateTime) << 32) | int(created.dwLowDateTime)
    return {
        "processId": int(process_id),
        "creationTime100ns": created_value,
        "imagePath": os.path.normcase(os.path.abspath(buffer.value)),
    }


def process_identity(process_id: int) -> dict[str, Any]:
    """Return PID-reuse-resistant identity for a live Windows process."""

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    configure_process_identity_api(kernel32)
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, process_id)
    if not handle:
        raise OSError(ctypes.get_last_error(), f"OpenProcess failed for PID {process_id}")
    try:
        return process_identity_from_handle(kernel32, handle, process_id)
    finally:
        kernel32.CloseHandle(handle)


def same_process_identity(expected: object, actual: object) -> bool:
    if not isinstance(expected, dict) or not isinstance(actual, dict):
        return False
    return (
        int(expected.get("processId", -1)) == int(actual.get("processId", -2))
        and int(expected.get("creationTime100ns", -1))
        == int(actual.get("creationTime100ns", -2))
        and os.path.normcase(str(expected.get("imagePath", "")))
        == os.path.normcase(str(actual.get("imagePath", "__missing__")))
    )


def merge_expected_process_identities(
    identities: list[object],
) -> tuple[dict[int, dict[str, Any]], int | None]:
    """Merge identities by PID without allowing a later sample to overwrite a conflict."""

    merged: dict[int, dict[str, Any]] = {}
    for item in identities:
        if not isinstance(item, dict) or not isinstance(item.get("processId"), int):
            continue
        process_id = int(item["processId"])
        existing = merged.get(process_id)
        if existing is not None and not same_process_identity(existing, item):
            return merged, process_id
        merged[process_id] = item
    return merged, None


def basic_hwp_processes() -> list[dict[str, Any]]:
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


def hwp_processes() -> list[dict[str, Any]]:
    """Return identity-pinned Hwp processes, tolerating a verified exit race."""

    processes: list[dict[str, Any]] = []
    for basic in basic_hwp_processes():
        process_id = int(basic["processId"])
        try:
            identity = process_identity(process_id)
        except OSError:
            still_listed = any(
                int(item["processId"]) == process_id
                for item in basic_hwp_processes()
            )
            if still_listed:
                raise
            continue
        processes.append(
            {
                **basic,
                "creationTime100ns": identity["creationTime100ns"],
                "imagePath": identity["imagePath"],
            }
        )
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


def cleanup_launched_hwp(
    root_process_id: int,
    *,
    expected_root_identity: object,
    expected_window_handle: object = None,
    expected_window_identity: object = None,
    expected_windows: object = None,
) -> dict[str, Any]:
    """Close only the identity-pinned Hwp process/window opened by this call."""

    base = {
        "rootProcessId": root_process_id,
        "ownedProcessIds": [],
        "wmCloseWindowHandles": [],
        "gracefulWindowCloseSkipped": False,
        "terminatedProcessIds": [],
        "remainingOwnedProcessIds": [],
    }
    if not isinstance(expected_root_identity, dict):
        return {**base, "ok": False, "failureCode": "PROCESS_IDENTITY_REQUIRED"}
    expected_identities = [expected_root_identity]
    if isinstance(expected_window_identity, dict) and not same_process_identity(
        expected_root_identity, expected_window_identity
    ):
        expected_identities.append(expected_window_identity)
    expected_by_pid, conflicting_pid = merge_expected_process_identities(
        expected_identities
    )
    if conflicting_pid is not None:
        return {
            **base,
            "ok": False,
            "failureCode": "CONFLICTING_EXPECTED_PROCESS_IDENTITIES",
            "conflictingProcessId": conflicting_pid,
        }
    if not expected_by_pid:
        return {**base, "ok": False, "failureCode": "PROCESS_IDENTITY_REQUIRED"}

    before = hwp_processes()
    current_by_pid = {int(item["processId"]): item for item in before}
    for process_id, expected in expected_by_pid.items():
        actual = current_by_pid.get(process_id)
        if actual is not None and not same_process_identity(expected, actual):
            return {
                **base,
                "ok": False,
                "failureCode": "PROCESS_IDENTITY_MISMATCH",
                "mismatchedProcessId": process_id,
            }
    unexpected = sorted(set(current_by_pid) - set(expected_by_pid))
    if unexpected:
        return {
            **base,
            "ok": False,
            "failureCode": "AMBIGUOUS_HWP_PROCESS_SET",
            "unexpectedHwpProcessIds": unexpected,
        }

    active_owned = {
        process_id
        for process_id, expected in expected_by_pid.items()
        if process_id in current_by_pid
        and same_process_identity(expected, current_by_pid[process_id])
    }
    base["ownedProcessIds"] = sorted(active_owned)
    if not active_owned:
        return {**base, "ok": True, "alreadyExited": True}

    owned_windows = [
        item for item in visible_windows() if int(item["processId"]) in active_owned
    ]
    window_handles_to_close: list[int] = []
    if isinstance(expected_windows, list) and expected_windows:
        expected_window_map = {
            int(item["windowHandle"]): item
            for item in expected_windows
            if isinstance(item, dict)
            and item.get("windowHandle") not in (None, "")
            and item.get("processId") not in (None, "")
        }
        current_window_map = {
            int(item["windowHandle"]): item for item in owned_windows
        }
        if set(expected_window_map) != set(current_window_map):
            return {
                **base,
                "ok": False,
                "failureCode": "AMBIGUOUS_OWNED_HWP_WINDOWS",
                "expectedWindowHandles": sorted(expected_window_map),
                "currentWindowHandles": sorted(current_window_map),
            }
        for handle, expected_window in expected_window_map.items():
            current_window = current_window_map[handle]
            if (
                int(current_window["processId"])
                != int(expected_window["processId"])
                or str(current_window.get("title", ""))
                != str(expected_window.get("title", ""))
            ):
                return {
                    **base,
                    "ok": False,
                    "failureCode": "OWNED_HWP_WINDOW_IDENTITY_MISMATCH",
                    "mismatchedWindowHandle": handle,
                }
        window_handles_to_close = sorted(expected_window_map)
    elif expected_window_handle not in (None, ""):
        expected_handle = int(expected_window_handle)
        matching = [
            item
            for item in owned_windows
            if int(item["windowHandle"]) == expected_handle
            and (
                not isinstance(expected_window_identity, dict)
                or int(item["processId"])
                == int(expected_window_identity.get("processId", -1))
            )
        ]
        extras = [
            int(item["windowHandle"])
            for item in owned_windows
            if int(item["windowHandle"]) != expected_handle
        ]
        if len(matching) != 1 or extras:
            return {
                **base,
                "ok": False,
                "failureCode": "AMBIGUOUS_OWNED_HWP_WINDOWS",
                "unexpectedWindowHandles": extras,
            }
        window_handles_to_close = [expected_handle]
    elif owned_windows:
        return {
            **base,
            "ok": False,
            "failureCode": "EXPECTED_WINDOW_IDENTITY_REQUIRED",
        }

    # HWND values cannot be held as stable identity objects across a close action.
    # Do not post WM_CLOSE; pin the process object itself and recheck the complete
    # Hwp process/window set immediately before terminating that same handle.
    base["gracefulWindowCloseSkipped"] = bool(window_handles_to_close)
    expected_window_signature = {
        (int(item["windowHandle"]), int(item["processId"]), str(item.get("title", "")))
        for item in owned_windows
    }
    remaining = set(active_owned)
    terminated: list[int] = []
    if remaining:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        configure_process_identity_api(kernel32)
        kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.TerminateProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        pinned_handles: dict[int, object] = {}
        verified_handles: dict[int, object] = {}
        action_failure: str | None = None
        for process_id in sorted(remaining, reverse=True):
            handle = kernel32.OpenProcess(
                PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_TERMINATE,
                False,
                process_id,
            )
            if handle:
                pinned_handles[process_id] = handle
        try:
            for process_id, handle in pinned_handles.items():
                try:
                    current = process_identity_from_handle(kernel32, handle, process_id)
                except OSError:
                    continue
                if same_process_identity(expected_by_pid[process_id], current):
                    verified_handles[process_id] = handle

            action_processes = hwp_processes()
            action_by_pid = {int(item["processId"]): item for item in action_processes}
            if sorted(set(action_by_pid) - set(expected_by_pid)):
                action_failure = "AMBIGUOUS_HWP_PROCESS_SET_BEFORE_TERMINATE"
            elif any(
                process_id in action_by_pid
                and not same_process_identity(expected, action_by_pid[process_id])
                for process_id, expected in expected_by_pid.items()
            ):
                action_failure = "PROCESS_IDENTITY_MISMATCH_BEFORE_TERMINATE"

            action_windows = [
                item
                for item in visible_windows()
                if int(item["processId"]) in set(expected_by_pid)
            ]
            action_window_signature = {
                (
                    int(item["windowHandle"]),
                    int(item["processId"]),
                    str(item.get("title", "")),
                )
                for item in action_windows
            }
            if action_window_signature != expected_window_signature:
                action_failure = "OWNED_HWP_WINDOWS_CHANGED_BEFORE_TERMINATE"

            if action_failure is None:
                for process_id in sorted(verified_handles, reverse=True):
                    if kernel32.TerminateProcess(verified_handles[process_id], 1):
                        terminated.append(process_id)
        finally:
            for handle in pinned_handles.values():
                kernel32.CloseHandle(handle)

        if action_failure is not None:
            base["actionFailureCode"] = action_failure

    # TerminateProcess is asynchronous with respect to process teardown. Poll
    # only for the same recorded identities; never reinterpret a reused PID as
    # the owned process while waiting for the kernel object to disappear.
    deadline = time.monotonic() + (5.0 if terminated else 0.0)
    remaining_after: set[int] = set()
    while True:
        final_snapshot = {int(item["processId"]): item for item in hwp_processes()}
        remaining_after = {
            process_id
            for process_id, expected in expected_by_pid.items()
            if process_id in final_snapshot
            and same_process_identity(expected, final_snapshot[process_id])
        }
        if not remaining_after or time.monotonic() >= deadline:
            break
        time.sleep(0.1)
    result = {
        **base,
        "terminatedProcessIds": terminated,
        "remainingOwnedProcessIds": sorted(remaining_after),
        "ok": not remaining_after,
    }
    if remaining_after and base.get("actionFailureCode"):
        result["failureCode"] = base["actionFailureCode"]
    return result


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


def cleanup_from_open_result(
    result: dict[str, Any],
    started: subprocess.Popen[bytes],
) -> dict[str, Any]:
    return cleanup_launched_hwp(
        started.pid,
        expected_root_identity=result.get("launchProcessIdentity"),
        expected_window_handle=result.get("windowHandle"),
        expected_window_identity=result.get("windowProcessIdentity"),
        expected_windows=result.get("hwpWindowsAfter"),
    )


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
        result["launchProcessIdentity"] = process_identity(started.pid)
        deadline = time.monotonic() + args.timeout_seconds
        matches: list[dict[str, Any]] = []
        processes: list[dict[str, Any]] = []
        windows: list[dict[str, Any]] = []
        while time.monotonic() < deadline:
            time.sleep(0.25)
            processes = hwp_processes()
            process_ids = {item["processId"] for item in processes}
            windows = visible_windows()
            matches = [
                item
                for item in windows
                if item["processId"] in process_ids
                and item["title"].lower().startswith(document.name.lower())
            ]
            if len(matches) == 1:
                break
        result["hwpProcessesAfter"] = processes
        result["hwpWindowsAfter"] = [
            item for item in windows if item["processId"] in process_ids
        ]
        if len(matches) == 1:
            result["windowProcessId"] = matches[0]["processId"]
            result["windowHandle"] = matches[0]["windowHandle"]
            result["windowTitle"] = matches[0]["title"]
            result["windowProcessIdentity"] = process_identity(matches[0]["processId"])
        if len(processes) != 1:
            result["cleanup"] = cleanup_from_open_result(result, started)
            return fail(result, "UNEXPECTED_HWP_PROCESS_COUNT")
        if len(matches) != 1:
            result["cleanup"] = cleanup_from_open_result(result, started)
            return fail(result, "EXPECTED_WINDOW_NOT_FOUND")
        expected_map, conflicting_pid = merge_expected_process_identities(
            [result.get("launchProcessIdentity"), result.get("windowProcessIdentity")]
        )
        if conflicting_pid is not None:
            result["conflictingProcessId"] = conflicting_pid
            result["cleanup"] = cleanup_from_open_result(result, started)
            return fail(result, "CONFLICTING_EXPECTED_PROCESS_IDENTITIES")
        window_process_id = int(result["windowProcessId"])
        process_snapshot = {
            int(item["processId"]): item for item in result["hwpProcessesAfter"]
        }
        if (
            window_process_id not in expected_map
            or window_process_id not in process_snapshot
            or not same_process_identity(
                expected_map[window_process_id],
                process_snapshot[window_process_id],
            )
        ):
            result["cleanup"] = cleanup_from_open_result(result, started)
            return fail(result, "WINDOW_PROCESS_IDENTITY_MISMATCH")
        sha_after = sha256_file(document)
        result["shaAfter"] = sha_after
        if sha_after != sha_before:
            result["cleanup"] = cleanup_from_open_result(result, started)
            return fail(result, "POSTLAUNCH_SHA_MISMATCH")
        result["ok"] = True
        result["failureCode"] = None
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        if started is not None:
            try:
                result["cleanup"] = cleanup_from_open_result(result, started)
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
