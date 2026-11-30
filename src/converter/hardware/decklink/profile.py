"""Apply a DeckLink profile without opening video or audio streams."""

from contextlib import ExitStack
import ctypes as C
import json
import sys
import time
from uuid import UUID

from converter.config.validation import ConfigError


DEFAULT_PROFILE = "two-sub-devices-half"
PROFILE_IDS = {
    "one-sub-device-full": b"1dfd",
    "one-sub-device-half": b"1dhd",
    "two-sub-devices-full": b"2dfd",
    "two-sub-devices-half": b"2dhd",
    "four-sub-devices-half": b"4dhd",
}


class InterfaceId(C.Structure):
    """Linux DeckLink REFIID is a 16-byte value passed by value."""

    _fields_ = [("bytes", C.c_ubyte * 16)]


ATTRIBUTES = InterfaceId.from_buffer_copy(UUID("17d4bf8e-4911-473a-80a0-731cf6ff345b").bytes)
PROFILE_MANAGER = InterfaceId.from_buffer_copy(UUID("30d41429-3998-4b6d-84f8-78c94a797c6e").bytes)
STATUS = InterfaceId.from_buffer_copy(UUID("5f558200-4028-49bc-beac-db3fa4a96e46").bytes)
OUT_PTR = C.POINTER(C.c_void_p)
OUT_INT = C.POINTER(C.c_int64)


def invoke(obj, slot, signature=(), *arguments, result=C.c_int):
    """Call one method using the Linux SDK interface's vtable order."""
    vtable = C.cast(obj, C.POINTER(C.POINTER(C.c_void_p))).contents
    function = C.CFUNCTYPE(result, C.c_void_p, *signature)(vtable[slot])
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
        raise ConfigError("hardware_unavailable", f"DeckLink SDK could not read an interface (0x{status & 0xFFFFFFFF:08x}).")
    stack.callback(release, value)
    return value


def read_int(obj, key):
    """Read GetInt from IDeckLinkProfileAttributes or IDeckLinkStatus."""
    value = C.c_int64()
    if invoke(obj, 4, (C.c_uint32, OUT_INT), int.from_bytes(key, "big"), C.byref(value)) != 0:
        return None
    return value.value


def active(profile):
    """Read the driver's effective active flag rather than a configured preference."""
    value = C.c_bool()
    if invoke(profile, 4, (C.POINTER(C.c_bool),), C.byref(value)) != 0:
        raise ConfigError("hardware_unavailable", "DeckLink SDK could not verify the active profile.")
    return value.value


def find_device(stack, library, persistent_id):
    """Resolve a single native device by the same persistent ID used by GStreamer."""
    create_iterator = library.CreateDeckLinkIteratorInstance_0004
    create_iterator.argtypes = ()
    create_iterator.restype = C.c_void_p
    iterator = create_iterator()
    if not iterator:
        raise ConfigError("hardware_unavailable", "DeckLink SDK could not enumerate the installed devices.")
    stack.callback(release, iterator)
    selected = None
    while (device := object_result(stack, iterator, 3, (), optional=(1,))) is not None:
        attrs = object_result(stack, device, 0, (InterfaceId,), ATTRIBUTES, optional=(0x80000004,))
        if attrs is not None and read_int(attrs, b"peid") == persistent_id:
            if selected is not None:
                raise ConfigError("hardware_unavailable", "DeckLink SDK returned an ambiguous persistent ID.")
            selected = device
    if selected is None:
        raise ConfigError("hardware_unavailable", "DeckLink SDK cannot find the selected persistent ID.")
    return selected


def ensure_idle(stack, device, reserved):
    """Protect existing runtime leases and capture or playout opened outside Converter."""
    attrs = object_result(stack, device, 0, (InterfaceId,), ATTRIBUTES)
    persistent_id = read_int(attrs, b"peid")
    if persistent_id in reserved or (persistent_id is None and reserved):
        raise ConfigError("resource_busy", "Stop active nodes in this DeckLink profile group before changing its profile.")
    if read_int(attrs, b"dupx") == int.from_bytes(b"dxin", "big"):
        return
    status = object_result(stack, device, 0, (InterfaceId,), STATUS)
    busy = read_int(status, b"busy")
    if busy is None:
        raise ConfigError("hardware_unavailable", "DeckLink SDK could not verify that the profile group is idle.")
    if busy:
        raise ConfigError("resource_busy", "DeckLink reports an active stream in this profile group.")


def apply_profile(persistent_id, name, reserved):
    """Apply a supported profile only when it changes and every affected device is idle."""
    with ExitStack() as stack:
        library = C.CDLL("libDeckLinkAPI.so")
        device = find_device(stack, library, persistent_id)
        manager = object_result(stack, device, 0, (InterfaceId,), PROFILE_MANAGER, optional=(0x80000004,))
        profile = None
        if manager is not None:
            profile = object_result(stack, manager, 4, (C.c_uint32,),
                                    int.from_bytes(PROFILE_IDS[name], "big"), optional=(0x80000003,))
        if profile is None:
            raise ConfigError("unsupported_format", f"DeckLink does not support the {name} profile on this port.")
        if active(profile):
            return False
        ensure_idle(stack, device, reserved)
        peers = object_result(stack, profile, 6, ())
        while (peer := object_result(stack, peers, 3, (), optional=(1,))) is not None:
            peer_device = object_result(stack, peer, 3, ())
            ensure_idle(stack, peer_device, reserved)
        result = invoke(profile, 5)
        if result != 0:
            raise ConfigError("hardware_unavailable", f"DeckLink rejected profile {name} (0x{result & 0xFFFFFFFF:08x}).")
        deadline = time.monotonic() + 5
        while not active(profile):
            if time.monotonic() >= deadline:
                raise ConfigError("timeout", f"DeckLink did not confirm activation of profile {name}.")
            time.sleep(0.05)
        return True


def main():
    """Return a bounded operation result to the supervisor over its private stdout pipe."""
    persistent_id, profile, *reserved = sys.argv[1:]
    try:
        changed = apply_profile(int(persistent_id), profile, {int(item) for item in reserved})
        response = {"changed": changed}
    except ConfigError as error:
        response = {"code": error.code, "message": str(error)}
    except (OSError, AttributeError):
        response = {"code": "dependency_unavailable", "message": "The installed DeckLink driver does not expose the Linux profile API."}
    print(json.dumps(response))


if __name__ == "__main__":
    main()
