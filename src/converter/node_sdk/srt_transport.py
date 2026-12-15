"""Socket sizing for high-bitrate SRT media transport."""


TS_PAYLOAD_BYTES = 7 * 188
DEFAULT_FLIGHT_PACKETS = 25_600
MIN_BUFFER_BYTES = 16 * 1024 * 1024
MAX_BUFFER_BYTES = 256 * 1024 * 1024
# 500 Mbit/s with 25% headroom, in bytes per millisecond.
BUFFER_BYTES_PER_MS = 78_125
RTT_ALLOWANCE_MS = 100
SRT_OVERHEAD_PCT = 25


def socket_buffer_query(latency_ms, *, sending, bitrate_kbps=None):
    """Size the socket window and enable native pacing when the source rate is known."""
    bytes_per_second = (bitrate_kbps or 0) * 125
    bytes_per_ms = max(BUFFER_BYTES_PER_MS, (bytes_per_second * (100 + SRT_OVERHEAD_PCT) + 99_999) // 100_000)
    size = min(MAX_BUFFER_BYTES, max(MIN_BUFFER_BYTES, (latency_ms + RTT_ALLOWANCE_MS) * bytes_per_ms))
    flight = max(DEFAULT_FLIGHT_PACKETS, (size + TS_PAYLOAD_BYTES - 1) // TS_PAYLOAD_BYTES)
    if sending:
        query = f"fc={flight}&sndbuf={size}&payloadsize={TS_PAYLOAD_BYTES}"
        if bytes_per_second:
            query += f"&maxbw=0&inputbw={bytes_per_second}&oheadbw={SRT_OVERHEAD_PCT}"
        return query
    return f"fc={flight}&rcvbuf={size}"
