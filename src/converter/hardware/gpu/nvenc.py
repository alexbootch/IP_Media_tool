"""Query NVENC field encoding through the Video Codec SDK 12.1 ABI."""

import ctypes as C
import os
from uuid import UUID


API_VERSION = 12 | (1 << 24)
MIN_DRIVER_API = (12 << 4) | 1
CUDA_DEVICE_TYPE = 1
FIELD_ENCODING = 2
CODEC_GUIDS = {
    "h264": UUID("6bc82762-4e63-4ca4-aa85-1e50f321f6bf"),
    "hevc": UUID("790cdc88-4522-4d7b-9425-bda9975f7603"),
    "av1": UUID("0a352289-0aa7-4759-862d-5d15cd16d254"),
}


def struct_version(version):
    """Encode an SDK 12.1 structure revision in its version flag."""
    return API_VERSION | (version << 16) | (0x7 << 28)


class Guid(C.Structure):
    """Represent the codec identifier passed by value to the NVENC API."""

    _fields_ = [("data1", C.c_uint32), ("data2", C.c_uint16), ("data3", C.c_uint16), ("data4", C.c_uint8 * 8)]


class CapsParams(C.Structure):
    """Mirror NV_ENC_CAPS_PARAM with zero-initialized reserved fields."""

    _fields_ = [("version", C.c_uint32), ("capability", C.c_int), ("reserved", C.c_uint32 * 62)]


class SessionParams(C.Structure):
    """Mirror NV_ENC_OPEN_ENCODE_SESSION_EX_PARAMS on x64."""

    _fields_ = [
        ("version", C.c_uint32), ("device_type", C.c_int), ("device", C.c_void_p),
        ("reserved", C.c_void_p), ("api_version", C.c_uint32),
        ("reserved1", C.c_uint32 * 253), ("reserved2", C.c_void_p * 64),
    ]


class FunctionList(C.Structure):
    """Keep the 12.1 function-table offsets, with unused entries as pointer arrays."""

    _fields_ = [
        ("version", C.c_uint32), ("reserved", C.c_uint32),
        ("before_get_caps", C.c_void_p * 7),
        ("get_caps", C.CFUNCTYPE(C.c_int, C.c_void_p, Guid, C.POINTER(CapsParams), C.POINTER(C.c_int))),
        ("before_destroy", C.c_void_p * 19),
        ("destroy", C.CFUNCTYPE(C.c_int, C.c_void_p)),
        ("invalidate_refs", C.c_void_p),
        ("open_session", C.CFUNCTYPE(C.c_int, C.POINTER(SessionParams), C.POINTER(C.c_void_p))),
        ("remaining", C.c_void_p * 288),
    ]


def bind(library, name, *arguments):
    """Declare the signature of one CUDA or NVENC driver entry point."""
    function = getattr(library, name)
    function.argtypes = arguments
    function.restype = C.c_int
    return function


def load_cuda():
    """Load the host's CUDA driver library for this probe."""
    if os.name == "nt":
        return C.WinDLL("nvcuda.dll", winmode=0x800)  # LOAD_LIBRARY_SEARCH_SYSTEM32
    return C.CDLL("libcuda.so.1")


def field_encoding(cuda_ordinal, codecs):
    """Read codec-specific capabilities on one already identified CUDA device."""
    if (C.sizeof(FunctionList), C.sizeof(SessionParams), C.sizeof(CapsParams), C.sizeof(Guid)) != (2552, 1552, 256, 16):
        return {}
    driver = (C.WinDLL("nvEncodeAPI64.dll", winmode=0x800) if os.name == "nt"
              else C.CDLL("libnvidia-encode.so.1"))
    max_version = C.c_uint32()
    if (bind(driver, "NvEncodeAPIGetMaxSupportedVersion", C.POINTER(C.c_uint32))(C.byref(max_version)) != 0
            or max_version.value < MIN_DRIVER_API):
        return {}
    api = FunctionList(version=struct_version(2))
    if bind(driver, "NvEncodeAPICreateInstance", C.POINTER(FunctionList))(C.byref(api)) != 0:
        return {}
    if not (api.get_caps and api.open_session and api.destroy):
        return {}

    cuda = load_cuda()
    get_device = bind(cuda, "cuDeviceGet", C.POINTER(C.c_int), C.c_int)
    create_context = bind(cuda, "cuCtxCreate_v2", C.POINTER(C.c_void_p), C.c_uint, C.c_int)
    destroy_context = bind(cuda, "cuCtxDestroy_v2", C.c_void_p)
    device, context = C.c_int(), C.c_void_p()
    if get_device(C.byref(device), cuda_ordinal) != 0 or create_context(C.byref(context), 0, device) != 0:
        return {}
    try:
        parameters = SessionParams(version=struct_version(1), device_type=CUDA_DEVICE_TYPE,
                                   device=context.value, api_version=API_VERSION)
        session = C.c_void_p()
        if api.open_session(C.byref(parameters), C.byref(session)) != 0 or not session:
            return {}
        try:
            values = {}
            caps = CapsParams(version=struct_version(1), capability=FIELD_ENCODING)
            for codec in codecs:
                codec_guid = Guid.from_buffer_copy(CODEC_GUIDS[codec].bytes_le)
                result = C.c_int()
                if api.get_caps(session, codec_guid, C.byref(caps), C.byref(result)) == 0 and result.value in {0, 1, 2}:
                    values[codec] = result.value
            return values
        finally:
            api.destroy(session)
    finally:
        destroy_context(context)
