"""Channel-slot operations for interleaved PCM banks."""

from converter.node_sdk.worker import WorkerDiagnostic


PCM_BYTES = {"S16LE": 2, "S32LE": 4, "F32LE": 4}


def pad_pcm(data, sample_bytes, channels, capacity, offset):
    """Copy signed or float PCM into ordered slots and fill the rest with silence."""
    input_stride = channels * sample_bytes
    output_stride = capacity * sample_bytes
    frames, remainder = divmod(len(data), input_stride)
    if remainder:
        raise WorkerDiagnostic("transport_error", "Audio buffer contains an incomplete PCM frame.")
    output = bytearray(frames * output_stride)
    for byte_index in range(input_stride):
        target = offset * sample_bytes + byte_index
        output[target::output_stride] = data[byte_index::input_stride]
    return bytes(output)
