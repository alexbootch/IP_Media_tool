#!/usr/bin/env bash
# Install and select the native GStreamer runtimes on Ubuntu 26.04.
set -euo pipefail

ROOT=/opt/ip-media-tool/gstreamer
PRIMARY=1.28.9
LEGACY=1.24.2
DISABLED=/etc/ip-media-tool/disable-gstreamer-1.24.2
WORK=

die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

# Select binaries, libraries, plugins and typelibs from the same prefix.
select_runtime() {
    local prefix=$1 version=$2 extra_plugins=${3-} font_config
    export PATH="$prefix/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    export LD_LIBRARY_PATH="$prefix/lib"
    export GI_TYPELIB_PATH="$prefix/lib/girepository-1.0"
    export PYGI_OVERRIDES_PATH="$prefix/lib/pygi-overrides"
    export GST_PLUGIN_SYSTEM_PATH_1_0="$prefix/lib/gstreamer-1.0"
    export GST_PLUGIN_PATH_1_0="$extra_plugins"
    export GST_PLUGIN_SCANNER="$prefix/libexec/gstreamer-1.0/gst-plugin-scanner"
    export GST_PLUGIN_SCANNER_1_0="$GST_PLUGIN_SCANNER"
    export GST_REGISTRY="${XDG_CACHE_HOME:-${HOME:-/tmp}/.cache}/gstreamer-1.0/ip-media-tool-$version.bin"
    unset GST_PLUGIN_PATH GST_PLUGIN_SYSTEM_PATH
    if [[ -z "${FONTCONFIG_FILE:-}" ]]; then
        for font_config in /etc/fonts/fonts.conf /usr/share/fontconfig/fonts.conf; do
            if [[ -r "$font_config" ]]; then
                export FONTCONFIG_FILE="$font_config"
                break
            fi
        done
    fi
}

# Initialize the staged runtime in its own environment before promotion.
verify_runtime() (
    local prefix=$1 version=$2 factory
    shift 2
    select_runtime "$prefix" "$version"
    export GST_REGISTRY="$WORK/registry.bin"
    "$prefix/bin/gst-inspect-1.0" --version | grep -Fx "GStreamer $version"
    [[ -f "$prefix/lib/gstreamer-1.0/libgstnvcodec.so" ]] || die "Missing NVCodec plugin for GStreamer $version."
    for factory in "$@"; do
        timeout 30s "$prefix/bin/gst-inspect-1.0" --exists "$factory" || die "GStreamer $version is missing $factory."
    done
    if [[ "$version" == "$PRIMARY" ]]; then
        timeout 30s /usr/bin/python3 - "$prefix" "$version" <<'PY'
from pathlib import Path
import sys

import gi

for namespace in ("Gst", "GstVideo", "GstWebRTC"):
    gi.require_version(namespace, "1.0")
from gi.repository import Gst, GstVideo, GstWebRTC
from gi.overrides import Gst as overrides
from gi.overrides import _gi_gst as bindings

Gst.init(None)
assert Gst.version_string() == f"GStreamer {sys.argv[2]}"
assert Path(overrides.__file__).resolve().is_relative_to(sys.argv[1])
assert Path(bindings.__file__).resolve().is_relative_to(sys.argv[1])
assert GstVideo.VideoInfo and GstWebRTC.WebRTCSessionDescription
print(f"Python GI: {Gst.version_string()} ({overrides.__file__})")
PY
    fi
)

# Build pinned upstream sources into a staging directory on the destination filesystem.
install_runtime() {
    local version=$1 commit prefix="$ROOT/$1" staged flag
    local -a options factories overrides
    if [[ -e "$prefix" || -L "$prefix" ]]; then
        if [[ ! -L "$prefix" && -f "$prefix/.ip-media-tool-runtime" ]]; then
            return
        fi
        die "Existing runtime path has no installation marker: $prefix. Remove the previous runtime manually and retry."
    fi
    options=(--buildtype=release --libdir=lib --libexecdir=libexec -Dtests=disabled -Dexamples=disabled
        -Ddoc=disabled -Ddevtools=disabled -Dges=disabled -Dtools=enabled -Dgst-plugins-bad:nvcodec=enabled)
    if [[ "$version" == "$PRIMARY" ]]; then
        commit=3ced45da096032bdac8e0922faa492a079c3180e
        options+=(-Dpython=enabled -Dpython-exe=/usr/bin/python3 -Dintrospection=enabled
            -Dlibav=enabled -Dwebrtc=enabled -Dlibnice=enabled -Dforce_fallback_for=libnice,SvtJpegxs
            -Dgst-plugins-base:alsa=enabled -Dgst-plugins-base:opus=enabled -Dgst-plugins-good:jpeg=enabled
            -Dgst-plugins-bad:aom=enabled
            -Dgst-plugins-bad:svtjpegxs=enabled -Dgst-plugins-bad:decklink=enabled -Dgst-plugins-bad:srt=enabled
            -Dgst-plugins-bad:srtp=enabled -Dgst-plugins-bad:x265=enabled -Dgpl=enabled -Dgst-plugins-ugly:x264=enabled)
        factories=(appsrc appsink shmsrc shmsink queue videoconvert videoscale videorate deinterlace interlace
            audioconvert audioresample alsasrc alsasink jpegenc svtjpegxsenc svtjpegxsdec
            decklinkvideosrc decklinkaudiosrc decklinkvideosink decklinkaudiosink mpegtsmux tsdemux srtsrc srtsink
            h264parse h265parse mpegvideoparse av1parse avdec_h264 avdec_h265 avdec_mpeg2video av1dec
            avdec_aac avenc_aac x264enc x265enc webrtcbin nicesrc nicesink opusenc rtph264pay rtpopuspay)
    else
        commit=2d8273151571fcab887cc81de48e87aeb61b5c06
        options+=(-Dpython=disabled -Dintrospection=disabled -Dlibav=disabled -Dwebrtc=disabled
            -Dlibnice=disabled -Dugly=disabled -Dgst-plugins-bad:decklink=enabled)
        factories=(videotestsrc interlace h264parse mp4mux qtmux decklinkvideosrc decklinkvideosink)
    fi
    WORK=$(mktemp -d "$ROOT/.build-$version.XXXXXXXX")
    printf 'Building GStreamer %s from commit %s.\n' "$version" "$commit"
    curl --fail --location --silent --show-error --proto '=https' --proto-redir '=https' --retry 3 \
        "https://codeload.github.com/GStreamer/gstreamer/tar.gz/$commit" -o "$WORK/source.tar.gz"
    mkdir "$WORK/source"
    tar -xzf "$WORK/source.tar.gz" --strip-components=1 -C "$WORK/source"
    meson setup "$WORK/build" "$WORK/source" --prefix="$prefix" "${options[@]}"
    meson compile -C "$WORK/build" --jobs "${IP_MEDIA_TOOL_BUILD_JOBS:-4}"
    meson install -C "$WORK/build" --no-rebuild --destdir "$WORK/stage"
    staged="$WORK/stage$prefix"
    if [[ "$version" == "$PRIMARY" ]]; then
        # gst-python installs both its Python sources and compiled bindings under gi/overrides by default.
        mapfile -t overrides < <(find "$staged" -path '*/gi/overrides/Gst.py' -type f)
        ((${#overrides[@]} == 1)) || die "Expected one installed gst-python gi/overrides directory for GStreamer $version."
        ln -s -- "$(realpath --relative-to="$staged/lib" -- "${overrides[0]%/*}")" "$staged/lib/pygi-overrides"
    fi
    verify_runtime "$staged" "$version" "${factories[@]}"
    flag="$staged/.ip-media-tool-runtime"
    printf '%s %s\n' "$version" "$commit" > "$flag"
    mv -T -- "$staged" "$prefix"
    printf 'Installed GStreamer %s at %s\n' "$version" "$prefix"
}

# Remove temporary sources and staged files from this invocation only.
cleanup() {
    if [[ -n "$WORK" && "$WORK" == "$ROOT"/.build-* ]]; then rm -rf -- "$WORK"; fi
}

action=${1:-}
case "$action" in
    application)
        shift
        source /etc/os-release
        if [[ "${ID:-}:${VERSION_ID:-}" == ubuntu:26.04 ]]; then
            [[ -f "$ROOT/$PRIMARY/.ip-media-tool-runtime" && -x "$ROOT/$PRIMARY/bin/gst-inspect-1.0" ]] ||
                die "Missing managed GStreamer $PRIMARY."
            select_runtime "$ROOT/$PRIMARY" "$PRIMARY" /opt/ip-media-tool/current/lib/gstreamer-1.0
            export GST_REGISTRY="${IP_MEDIA_TOOL_GST_REGISTRY:-$GST_REGISTRY}"
            export NDI_RUNTIME_DIR_V6=/opt/ip-media-tool/current/lib/ndi
        fi
        exec "$@"
        ;;
    primary|legacy)
        shift
        version=$PRIMARY plugins=${IP_MEDIA_TOOL_GST_EXTRA_PLUGINS-/opt/ip-media-tool/current/lib/gstreamer-1.0}
        if [[ "$action" == legacy ]]; then version=$LEGACY plugins=; fi
        [[ -f "$ROOT/$version/.ip-media-tool-runtime" ]] || die "Missing managed GStreamer $version."
        case "${1:-}" in
            gst-launch-1.0|gst-inspect-1.0|gst-discoverer-1.0) ;;
            *) die "Usage: ip-media-tool-gstreamer $action {gst-launch-1.0|gst-inspect-1.0|gst-discoverer-1.0} [args]" ;;
        esac
        select_runtime "$ROOT/$version" "$version" "$plugins"
        export GST_REGISTRY="${IP_MEDIA_TOOL_GST_REGISTRY:-$GST_REGISTRY}"
        if [[ "$action" == primary ]]; then
            export NDI_RUNTIME_DIR_V6="${NDI_RUNTIME_DIR_V6:-/opt/ip-media-tool/current/lib/ndi}"
        fi
        exec "$ROOT/$version/bin/$1" "${@:2}"
        ;;
    install-primary|install-legacy|ensure-legacy|remove-legacy) ;;
    *) die 'Usage: ip-media-tool-gstreamer {primary|legacy|install-legacy|remove-legacy} ...' ;;
esac

((EUID == 0)) || die "Run $action with sudo."
source /etc/os-release
[[ "${ID:-}:${VERSION_ID:-}" == ubuntu:26.04 ]] || die 'Managed GStreamer runtimes require Ubuntu 26.04.'
umask 022
[[ ! -L "$ROOT" ]] || die "Runtime root is a symlink: $ROOT"
install -d -m 0755 "$ROOT" /etc/ip-media-tool
[[ "$(realpath -e -- "$ROOT")" == "$ROOT" && "$(stat -c %u -- "$ROOT")" == 0 ]] || die "Unsafe runtime root: $ROOT"
exec 8>/run/lock/ip-media-tool-gstreamer.lock
flock 8
trap cleanup EXIT

case "$action" in
    install-primary) install_runtime "$PRIMARY" ;;
    install-legacy)
        install_runtime "$LEGACY"
        rm -f -- "$DISABLED"
        ;;
    ensure-legacy)
        if [[ ! -e "$DISABLED" ]]; then install_runtime "$LEGACY"; fi
        ;;
    remove-legacy)
        prefix="$ROOT/$LEGACY"
        if [[ -e "$prefix" || -L "$prefix" ]]; then
            [[ ! -L "$prefix" && -f "$prefix/.ip-media-tool-runtime" && "$(realpath -e -- "$prefix")" == "$prefix" ]] ||
                die "Unmanaged runtime path: $prefix"
            rm -rf -- "$prefix"
        fi
        install -m 0644 /dev/null "$DISABLED"
        printf 'GStreamer %s disabled for future updates.\n' "$LEGACY"
        ;;
esac
