"""Read Windows host and worker telemetry from native 64-bit counters."""

import ctypes as C
from ctypes import wintypes as W
import time


class MemoryStatus(C.Structure):
    """Win32 MEMORYSTATUSEX, including total and available physical memory."""

    _fields_ = [
        ("length", W.DWORD), ("load", W.DWORD), ("total_physical", C.c_uint64),
        ("available_physical", C.c_uint64), ("total_page_file", C.c_uint64),
        ("available_page_file", C.c_uint64), ("total_virtual", C.c_uint64),
        ("available_virtual", C.c_uint64), ("available_extended_virtual", C.c_uint64),
    ]


class ProcessMemory(C.Structure):
    """Win32 PROCESS_MEMORY_COUNTERS, with the resident working set in bytes."""

    _fields_ = [
        ("size", W.DWORD), ("page_faults", W.DWORD), ("peak_working_set", C.c_size_t),
        ("working_set", C.c_size_t), ("peak_paged_pool", C.c_size_t), ("paged_pool", C.c_size_t),
        ("peak_nonpaged_pool", C.c_size_t), ("nonpaged_pool", C.c_size_t),
        ("page_file", C.c_size_t), ("peak_page_file", C.c_size_t),
    ]


class InterfaceRow(C.Structure):
    """Mirror MIB_IF_ROW2 so interface rates use the native 64-bit octet counters."""

    _fields_ = [
        ("luid", C.c_uint64), ("index", W.DWORD), ("guid", W.DWORD * 4),
        ("alias", W.WCHAR * 257), ("description", W.WCHAR * 257),
        ("physical_address_length", W.DWORD), ("physical_address", W.BYTE * 32),
        ("permanent_physical_address", W.BYTE * 32), ("mtu", W.DWORD), ("interface_type", W.DWORD),
        ("tunnel_type", W.DWORD), ("media_type", W.DWORD), ("physical_medium_type", W.DWORD),
        ("access_type", W.DWORD), ("direction_type", W.DWORD), ("status_flags", W.BYTE),
        ("oper_status", W.DWORD), ("admin_status", W.DWORD), ("media_connect_state", W.DWORD),
        ("network_guid", W.DWORD * 4), ("connection_type", W.DWORD),
        ("transmit_speed", C.c_uint64), ("receive_speed", C.c_uint64),
        ("in_octets", C.c_uint64), ("in_packet_error_and_octet_counters", C.c_uint64 * 8),
        ("out_octets", C.c_uint64), ("out_packet_error_and_octet_counters", C.c_uint64 * 8),
    ]


class InterfaceTable(C.Structure):
    """Describe the first row and its alignment inside the variable-length MIB_IF_TABLE2."""

    _fields_ = [("count", W.DWORD), ("rows", InterfaceRow * 1)]


def bind(library, name, result, *arguments):
    """Bind one Win32 function with its documented parameter sizes."""
    function = getattr(library, name)
    function.restype, function.argtypes = result, arguments
    return function


kernel = C.WinDLL("kernel32.dll", winmode=0x800)
ip_helper = C.WinDLL("iphlpapi.dll", winmode=0x800)
FILETIME_PTR = C.POINTER(W.FILETIME)
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
ALL_PROCESSOR_GROUPS = 0xFFFF
IF_TYPE_SOFTWARE_LOOPBACK = 24
IF_OPER_STATUS_UP = 1
UNKNOWN_LINK_SPEED = 0xFFFFFFFFFFFFFFFF

_system_times = bind(kernel, "GetSystemTimes", W.BOOL, FILETIME_PTR, FILETIME_PTR, FILETIME_PTR)
_memory_status = bind(kernel, "GlobalMemoryStatusEx", W.BOOL, C.POINTER(MemoryStatus))
_group_count = bind(kernel, "GetActiveProcessorGroupCount", W.WORD)
_processor_count = bind(kernel, "GetActiveProcessorCount", W.DWORD, W.WORD)
_open_process = bind(kernel, "OpenProcess", W.HANDLE, W.DWORD, W.BOOL, W.DWORD)
_close_handle = bind(kernel, "CloseHandle", W.BOOL, W.HANDLE)
_process_times = bind(kernel, "GetProcessTimes", W.BOOL, W.HANDLE, *([FILETIME_PTR] * 4))
_process_memory = bind(kernel, "K32GetProcessMemoryInfo", W.BOOL, W.HANDLE, C.POINTER(ProcessMemory), W.DWORD)
_get_table = bind(ip_helper, "GetIfTable2", W.DWORD, C.POINTER(C.POINTER(InterfaceTable)))
_free_table = bind(ip_helper, "FreeMibTable", None, C.c_void_p)


def ticks(value):
    """Convert a FILETIME to an integer count of 100 ns units."""
    return (value.dwHighDateTime << 32) | value.dwLowDateTime


def cpu_times():
    """Return total and idle CPU ticks when GetSystemTimes covers the entire host."""
    if _group_count() != 1:
        return None
    idle, kernel_time, user_time = W.FILETIME(), W.FILETIME(), W.FILETIME()
    if not _system_times(C.byref(idle), C.byref(kernel_time), C.byref(user_time)):
        return None
    return ticks(kernel_time) + ticks(user_time), ticks(idle)


def memory_usage():
    """Report physical memory used and total, excluding available reclaimable memory."""
    status = MemoryStatus(length=C.sizeof(MemoryStatus))
    if not _memory_status(C.byref(status)) or not status.total_physical:
        return None
    if status.available_physical > status.total_physical:
        return None
    return {"used_bytes": status.total_physical - status.available_physical, "total_bytes": status.total_physical}


def interface_counters():
    """Read RX/TX counters and link speeds for active non-loopback interfaces."""
    table = C.POINTER(InterfaceTable)()
    if _get_table(C.byref(table)) != 0 or not table:
        return None
    try:
        header = table.contents
        rows = (InterfaceRow * header.count).from_address(C.addressof(header) + InterfaceTable.rows.offset)
        result = {}
        for row in rows:
            if row.interface_type == IF_TYPE_SOFTWARE_LOOPBACK or row.oper_status != IF_OPER_STATUS_UP:
                continue
            name = row.alias or row.description or str(row.index)
            speed = max((value for value in (row.receive_speed, row.transmit_speed)
                         if 0 < value < UNKNOWN_LINK_SPEED), default=0)
            result[row.luid, name] = (row.in_octets, row.out_octets, speed / 1_000_000 if speed else None)
        return result
    finally:
        _free_table(table)


def process_counters(pids):
    """Read worker identity, CPU time and working set using query-only handles."""
    result = {}
    for pid in pids:
        handle = _open_process(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            continue
        try:
            created, exited, kernel_time, user_time = (W.FILETIME() for _ in range(4))
            if not _process_times(handle, C.byref(created), C.byref(exited), C.byref(kernel_time), C.byref(user_time)):
                continue
            memory = ProcessMemory(size=C.sizeof(ProcessMemory))
            resident = memory.working_set if _process_memory(handle, C.byref(memory), memory.size) else None
            result[pid] = (ticks(created), ticks(kernel_time) + ticks(user_time), resident)
        finally:
            _close_handle(handle)
    logical_cpus = _processor_count(ALL_PROCESSOR_GROUPS)
    capacity = (time.monotonic_ns() // 100) * logical_cpus if logical_cpus else None
    return capacity, result
