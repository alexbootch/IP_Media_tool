"""Socket sizing for high-bitrate SRT media transport."""


TS_PAYLOAD_BYTES = 7 * 188
DEFAULT_FLIGHT_PACKETS = 25_600
MIN_BUFFER_BYTES = 16 * 1024 * 1024
MAX_BUFFER_BYTES = 256 * 1024 * 1024
# 500 Mbit/s with 25% headroom, in bytes per millisecond.
BUFFER_BYTES_PER_MS = 78_125
RTT_ALLOWANCE_MS = 100


def socket_buffer_query(latency_ms, *, sending):
    """Size the libSRT buffer and packet window before connect or listen."""
    size = min(MAX_BUFFER_BYTES, max(MIN_BUFFER_BYTES, (latency_ms + RTT_ALLOWANCE_MS) * BUFFER_BYTES_PER_MS))
    flight = max(DEFAULT_FLIGHT_PACKETS, (size + TS_PAYLOAD_BYTES - 1) // TS_PAYLOAD_BYTES)
    if sending:
        return f"fc={flight}&sndbuf={size}&payloadsize={TS_PAYLOAD_BYTES}"
    return f"fc={flight}&rcvbuf={size}"
