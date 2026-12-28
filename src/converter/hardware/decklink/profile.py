"""Apply a DeckLink profile without opening video or audio streams."""

from contextlib import ExitStack
import ctypes as C
import json
import os
import sys
import time
from uuid import UUID

PROFILE_IDS = {
    "one-sub-device-full": b"1dfd",
    "one-sub-device-half": b"1dhd",
    "two-sub-devices-full": b"2dfd",
    "two-sub-devices-half": b"2dhd",
    "four-sub-devices-half": b"4dhd",
}


class ProfileError(Exception):
    """Carry a DeckLink diagnostic across the probe process boundary."""

    def __init__(self, code, message):
        """Keep the runtime error code together with the driver-facing message."""
        super().__init__(message)
        self.code = code


class InterfaceId(C.Structure):
    """Hold the 16-byte interface identifier in the platform's ABI layout."""

    _fields_ = [("bytes", C.c_ubyte * 16)]


WINDOWS = os.name == "nt"
COM_CALL = C.WINFUNCTYPE if WINDOWS else C.CFUNCTYPE
BOOL = C.c_int32 if WINDOWS else C.c_bool
NO_INTERFACE = 0x80004002 if WINDOWS else 0x80000004
INVALID_ARGUMENT = 0x80070057 if WINDOWS else 0x80000003


def interface_id(value):
    """Encode a COM GUID on Windows or a by-value DeckLink IID on Linux."""
    guid = UUID(value)
    return InterfaceId.from_buffer_copy(guid.bytes_le if WINDOWS else guid.bytes)


ATTRIBUTES = interface_id("17d4bf8e-4911-473a-80a0-731cf6ff345b")
PROFILE_MANAGER = interface_id("30d41429-3998-4b6d-84f8-78c94a797c6e")
STATUS = interface_id("5f558200-4028-49bc-beac-db3fa4a96e46")
OUT_PTR = C.POINTER(C.c_void_p)
OUT_INT = C.POINTER(C.c_int64)


def invoke(obj, slot, signature=(), *arguments, result=C.c_int):
    """Call one native DeckLink method by its SDK vtable slot."""
    vtable = C.cast(obj, C.POINTER(C.POINTER(C.c_void_p))).contents
    function = COM_CALL(result, C.c_void_p, *signature)(vtable[slot])
    return function(obj, *arguments)


def release(obj):
    """Drop a reference through IUnknown::Release."""
    invoke(obj, 2, result=C.c_ulong)


def object_result(stack, obj, slot, signature, *arguments, optional=()):
    """Acquire an out-parameter interface and release it when its stack closes."""
    value = C.c_void_p()
    status = invoke(obj, slot, (*signature, OUT_PTR), *arguments, C.byref(value))
    if (status & 0xFFFFFFFF) in optional and not value:
        return None
    if status != 0 or not value:
        raise ProfileError("hardware_unavailable", f"DeckLink SDK could not read an interface (0x{status & 0xFFFFFFFF:08x}).")
    stack.callback(release, value)
    return value


def query_interface(stack, device, iid, *, optional=False):
    """Query an interface with the Windows reference or the Linux by-value ABI."""
    signature = (C.POINTER(InterfaceId),) if WINDOWS else (InterfaceId,)
    argument = C.byref(iid) if WINDOWS else iid
    return object_result(stack, device, 0, signature, argument, optional=(NO_INTERFACE,) if optional else ())


def read_int(obj, key):
    """Read GetInt from IDeckLinkProfileAttributes or IDeckLinkStatus."""
    value = C.c_int64()
    if invoke(obj, 4, (C.c_uint32, OUT_INT), int.from_bytes(key, "big"), C.byref(value)) != 0:
        return None
    return value.value


def active(profile):
    """Read the driver's effective active flag rather than a configured preference."""
    value = BOOL()
    if invoke(profile, 4, (C.POINTER(BOOL),), C.byref(value)) != 0:
        raise ProfileError("hardware_unavailable", "DeckLink SDK could not verify the active profile.")
    return bool(value.value)


def create_iterator(stack):
    """Open the Desktop Video iterator and keep its native context alive until release."""
    if WINDOWS:
        ole = C.WinDLL("ole32.dll", winmode=0x800)
        ole.CoInitializeEx.argtypes = (C.c_void_p, C.c_uint32)
        ole.CoInitializeEx.restype = C.c_int32
        ole.CoUninitialize.argtypes = ()
        ole.CoUninitialize.restype = None
        status = ole.CoInitializeEx(None, 0)  # COINIT_MULTITHREADED
        if status not in (0, 1):
            raise ProfileError("hardware_unavailable", f"DeckLink COM initialization failed (0x{status & 0xFFFFFFFF:08x}).")
        stack.callback(ole.CoUninitialize)
        clsid = interface_id("ba6c6f44-6da5-4dce-94aa-ee2d1372a676")
        iid = interface_id("50fb36cd-3063-4b73-bdbb-958087f2d8ba")
        ole.CoCreateInstance.argtypes = (C.POINTER(InterfaceId), C.c_void_p, C.c_uint32, C.POINTER(InterfaceId), OUT_PTR)
        ole.CoCreateInstance.restype = C.c_int32
        iterator = C.c_void_p()
        status = ole.CoCreateInstance(C.byref(clsid), None, 0x17, C.byref(iid), C.byref(iterator))  # CLSCTX_ALL
        if status != 0:
            raise ProfileError("hardware_unavailable", f"DeckLink COM iterator is unavailable (0x{status & 0xFFFFFFFF:08x}).")
    else:
        library = C.CDLL("libDeckLinkAPI.so")
        create = library.CreateDeckLinkIteratorInstance_0004
        create.argtypes = ()
        create.restype = C.c_void_p
        iterator = create()
    if not iterator:
        raise ProfileError("hardware_unavailable", "DeckLink SDK could not enumerate the installed devices.")
    stack.callback(release, iterator)
    return iterator


def identified_devices(stack):
    """Enumerate native devices by the persistent identifier used by GStreamer."""
    iterator = create_iterator(stack)
    while (device := object_result(stack, iterator, 3, (), optional=(1,))) is not None:
        attrs = query_interface(stack, device, ATTRIBUTES, optional=True)
        if attrs is not None and (persistent_id := read_int(attrs, b"peid")) is not None:
            yield persistent_id, device


def find_device(stack, persistent_id):
    """Resolve exactly one native device for the selected persistent ID."""
    matches = [device for identifier, device in identified_devices(stack) if identifier == persistent_id]
    if not matches:
        raise ProfileError("hardware_unavailable", "DeckLink SDK cannot find the selected persistent ID.")
    if len(matches) != 1:
        raise ProfileError("hardware_unavailable", "DeckLink SDK returned an ambiguous persistent ID.")
    return matches[0]


def get_profile(stack, manager, name):
    """Return the requested profile when Desktop Video advertises it for the device."""
    return object_result(stack, manager, 4, (C.c_uint32,),
                         int.from_bytes(PROFILE_IDS[name], "big"), optional=(INVALID_ARGUMENT,))


def supported_profiles(persistent_ids):
    """Read supported profile names for the requested ports without activating any."""
    result = {}
    seen = set()
    with ExitStack() as stack:
        for persistent_id, device in identified_devices(stack):
            if persistent_id not in persistent_ids:
                continue
            if persistent_id in seen:
                result.pop(persistent_id, None)
                continue
            seen.add(persistent_id)
            with ExitStack() as device_stack:
                manager = query_interface(device_stack, device, PROFILE_MANAGER, optional=True)
                if manager is not None:
                    result[persistent_id] = [name for name in PROFILE_IDS if get_profile(device_stack, manager, name) is not None]
    return result


def ensure_idle(stack, device, reserved):
    """Protect existing runtime leases and capture or playout opened outside Converter."""
    attrs = query_interface(stack, device, ATTRIBUTES)
    persistent_id = read_int(attrs, b"peid")
    if persistent_id in reserved or (persistent_id is None and reserved):
        raise ProfileError("resource_busy", "Stop active nodes in this DeckLink profile group before changing its profile.")
    if read_int(attrs, b"dupx") == int.from_bytes(b"dxin", "big"):
        return
    status = query_interface(stack, device, STATUS)
    busy = read_int(status, b"busy")
    if busy is None:
        raise ProfileError("hardware_unavailable", "DeckLink SDK could not verify that the profile group is idle.")
    if busy:
        raise ProfileError("resource_busy", "DeckLink reports an active stream in this profile group.")


def apply_profile(persistent_id, name, reserved):
    """Apply a supported profile only when it changes and every affected device is idle."""
    with ExitStack() as stack:
        device = find_device(stack, persistent_id)
        manager = query_interface(stack, device, PROFILE_MANAGER, optional=True)
        profile = get_profile(stack, manager, name) if manager is not None else None
        if profile is None:
            raise ProfileError("unsupported_format", f"DeckLink does not support the {name} profile on this port.")
        if active(profile):
            return False
        ensure_idle(stack, device, reserved)
        peers = object_result(stack, profile, 6, ())
        while (peer := object_result(stack, peers, 3, (), optional=(1,))) is not None:
            peer_device = object_result(stack, peer, 3, ())
            ensure_idle(stack, peer_device, reserved)
        result = invoke(profile, 5)
        if result != 0:
            raise ProfileError("hardware_unavailable", f"DeckLink rejected profile {name} (0x{result & 0xFFFFFFFF:08x}).")
        deadline = time.monotonic() + 5
        while not active(profile):
            if time.monotonic() >= deadline:
                raise ProfileError("timeout", f"DeckLink did not confirm activation of profile {name}.")
            time.sleep(0.05)
        return True


def main():
    """Return a bounded operation result to the supervisor over its private stdout pipe."""
    persistent_id, profile, *reserved = sys.argv[1:]
    try:
        changed = apply_profile(int(persistent_id), profile, {int(item) for item in reserved})
        response = {"changed": changed}
    except ProfileError as error:
        response = {"code": error.code, "message": str(error)}
    except (OSError, AttributeError):
        response = {"code": "dependency_unavailable", "message": "The installed DeckLink driver does not expose the profile API."}
    print(json.dumps(response))


if __name__ == "__main__":
    main()
