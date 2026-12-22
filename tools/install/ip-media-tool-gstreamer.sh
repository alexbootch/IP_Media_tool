#!/usr/bin/env bash
# Package, install and select the native GStreamer runtimes on Ubuntu 26.04.
set -euo pipefail

ROOT=/opt/ip-media-tool/gstreamer
PRIMARY=1.28.9
LEGACY=1.24.2
DISABLED=/etc/ip-media-tool/disable-gstreamer-1.24.2
REPOSITORY=${IP_MEDIA_TOOL_REPOSITORY:-alexbootch/IP_Media_tool}
SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
WORK=
STAGED_RUNTIME=
PRIMARY_FACTORIES=(appsrc appsink shmsrc shmsink queue videoconvert videoscale videorate deinterlace interlace
    audioconvert audioresample alsasrc alsasink jpegenc svtjpegxsenc svtjpegxsdec
    decklinkvideosrc decklinkaudiosrc decklinkvideosink decklinkaudiosink mpegtsmux tsdemux tsparse clocksync srtsrc srtsink
    h264parse h265parse mpegvideoparse av1parse avdec_h264 avdec_h265 avdec_mpeg2video av1dec
    avdec_aac avenc_aac x264enc x265enc webrtcbin nicesrc nicesink opusenc rtph264pay rtpopuspay udpsrc udpsink rtpmp2tpay rtpmp2tdepay rtpjitterbuffer)
LEGACY_FACTORIES=(videotestsrc videoconvert rawvideoparse interlace h264parse mp4mux qtmux
    decklinkvideosrc decklinkaudiosrc decklinkvideosink decklinkaudiosink)

die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

# Select binaries, libraries, plugins and typelibs from the same prefix.
select_runtime() {
    local prefix=$1 version=$2 font_config registry_suffix= system_cairo=/usr/lib/x86_64-linux-gnu/libcairo.so.2
    export PATH="$prefix/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    export LD_LIBRARY_PATH="$prefix/lib"
    export GI_TYPELIB_PATH="$prefix/lib/girepository-1.0"
    export PYGI_OVERRIDES_PATH="$prefix/lib/pygi-overrides"
    export GST_PLUGIN_SYSTEM_PATH_1_0="$prefix/lib/gstreamer-1.0"
    export GST_PLUGIN_PATH_1_0=
    export GST_PLUGIN_SCANNER="$prefix/libexec/gstreamer-1.0/gst-plugin-scanner"
    export GST_PLUGIN_SCANNER_1_0="$GST_PLUGIN_SCANNER"
    if [[ "$version" == "$PRIMARY" ]]; then
        # Existing packages can contain a Cairo build without the Xlib ABI used by system PyCairo.
        if [[ -r "$prefix/lib/libcairo.so.2" && -r "$system_cairo" ]]; then
            export LD_PRELOAD="$system_cairo${LD_PRELOAD:+:$LD_PRELOAD}"
        fi
        # The Ubuntu runtime package ships a versioned library, which NVCodec does not try by default.
        if [[ -z "${GST_CUDA_NVRTC_LIBNAME:-}" && -r /usr/lib/x86_64-linux-gnu/libnvrtc.so.12 ]]; then
            export GST_CUDA_NVRTC_LIBNAME=/usr/lib/x86_64-linux-gnu/libnvrtc.so.12
        fi
        # Rescan instead of reusing a registry created before NVRTC was available.
        if [[ -n "${GST_CUDA_NVRTC_LIBNAME:-}" ]]; then registry_suffix=-nvrtc; fi
    fi
    export GST_REGISTRY="${XDG_CACHE_HOME:-${HOME:-/tmp}/.cache}/gstreamer-1.0/ip-media-tool-$version$registry_suffix.bin"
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

for namespace in ("Gst", "GstVideo", "GstSdp", "GstWebRTC"):
    gi.require_version(namespace, "1.0")
from gi.repository import Gst, GstSdp, GstVideo, GstWebRTC
from gi.overrides import Gst as overrides
from gi.overrides import _gi_gst as bindings

Gst.init(None)
assert Gst.version_string() == f"GStreamer {sys.argv[2]}"
assert Path(overrides.__file__).resolve().is_relative_to(sys.argv[1])
assert Path(bindings.__file__).resolve().is_relative_to(sys.argv[1])
assert GstVideo.VideoInfo and GstSdp.SDPMessage and GstWebRTC.WebRTCSessionDescription
print(f"Python GI: {Gst.version_string()} ({overrides.__file__})")
PY
    fi
)

# Build pinned upstream sources into a staging directory without installing the runtime.
build_runtime() {
    local version=$1 prefix=$2 commit staged
    local -a options factories overrides
    options=(--buildtype=release --libdir=lib --libexecdir=libexec -Dtests=disabled -Dexamples=disabled
        -Ddoc=disabled -Ddevtools=disabled -Dges=disabled -Dtools=enabled -Dgst-plugins-bad:nvcodec=enabled)
    if [[ "$version" == "$PRIMARY" ]]; then
        commit=3ced45da096032bdac8e0922faa492a079c3180e
        options+=(-Dpython=enabled -Dpython-exe=/usr/bin/python3 -Dintrospection=enabled
            -Dlibav=enabled -Dwebrtc=enabled -Dlibnice=enabled -Dforce_fallback_for=libnice,SvtJpegxs
            -Dgst-plugins-base:alsa=enabled -Dgst-plugins-base:opus=enabled -Dgst-plugins-good:jpeg=enabled
            -Dgst-plugins-good:twolame=enabled
            -Dgst-plugins-bad:aom=enabled
            -Dgst-plugins-bad:svtjpegxs=enabled -Dgst-plugins-bad:decklink=enabled -Dgst-plugins-bad:srt=enabled
            -Dgst-plugins-bad:srtp=enabled -Dgst-plugins-bad:x265=enabled -Dgpl=enabled -Dgst-plugins-ugly:x264=enabled)
        factories=("${PRIMARY_FACTORIES[@]}" capssetter twolamemp2enc mpegaudioparse aacparse avdec_mp2float avenc_s302m avdec_s302m)
    else
        commit=2d8273151571fcab887cc81de48e87aeb61b5c06
        # Keep the old runtime focused on H.264 NVENC and the SDI/MP4 tests.
        options+=(-Dauto_features=disabled -Dpython=disabled -Dintrospection=disabled -Dlibav=disabled
            -Dwebrtc=disabled -Dlibnice=disabled -Dugly=disabled
            -Dgst-plugins-base:app=enabled -Dgst-plugins-base:audioconvert=enabled
            -Dgst-plugins-base:audioresample=enabled -Dgst-plugins-base:audiotestsrc=enabled
            -Dgst-plugins-base:playback=enabled -Dgst-plugins-base:rawparse=enabled -Dgst-plugins-base:typefind=enabled
            -Dgst-plugins-base:videoconvertscale=enabled -Dgst-plugins-base:videotestsrc=enabled
            -Dgst-plugins-good:isomp4=enabled -Dgst-plugins-bad:decklink=enabled
            -Dgst-plugins-bad:interlace=enabled -Dgst-plugins-bad:videoparsers=enabled)
        factories=("${LEGACY_FACTORIES[@]}")
    fi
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
        [[ ! -e "$staged/lib/libcairo.so.2" ]] || die 'Primary runtime must link to Ubuntu Cairo. Install libcairo2-dev on the build host.'
        # gst-python installs both its Python sources and compiled bindings under gi/overrides by default.
        mapfile -t overrides < <(find "$staged" -path '*/gi/overrides/Gst.py' -type f)
        ((${#overrides[@]} == 1)) || die "Expected one installed gst-python gi/overrides directory for GStreamer $version."
        ln -s -- "$(realpath --relative-to="$staged/lib" -- "${overrides[0]%/*}")" "$staged/lib/pygi-overrides"
    fi
    verify_runtime "$staged" "$version" "${factories[@]}"
    printf '%s %s\n' "$version" "$commit" > "$staged/.ip-media-tool-runtime"
    STAGED_RUNTIME=$staged
}

# Remove temporary sources and staged files from this invocation only.
cleanup() {
    case "$WORK" in
        /tmp/ip-media-gst.*) rm -rf -- "$WORK" ;;
    esac
}

# Resolve the private runtime prefix of an installed package of the expected version.
package_path() {
    local version=$1 package="ip-media-tool-gstreamer-${1//./}" prefix="$ROOT/$1-1"
    if [[ "$(dpkg-query -W -f='${db:Status-Status} ${Version}' "$package" 2>/dev/null || true)" != "installed $version-1" ||
        ! -f "$prefix/.ip-media-tool-runtime" || ! -x "$prefix/bin/gst-inspect-1.0" ]]; then
        printf 'ERROR: Missing or incomplete package %s=%s-1.\n' "$package" "$version" >&2
        return 1
    fi
    printf '%s\n' "$prefix"
}

# Download the public release asset by its fixed tag and verify its GitHub digest and package metadata.
install_runtime_package() {
    local version=$1 package="ip-media-tool-gstreamer-${1//./}" package_version="$1-1"
    local prefix="$ROOT/$1-1" release="gstreamer-$1-1" asset archive digest apt_plan
    local -a apt_args=(--no-remove --no-install-recommends)
    if [[ "${2:-}" == --yes ]]; then apt_args+=(-y); fi
    if package_path "$version" >/dev/null 2>&1; then return 0; fi
    [[ ! -e "$prefix" && ! -L "$prefix" ]] || die "Existing package directory requires manual review: $prefix"
    [[ "$REPOSITORY" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || die 'Invalid GitHub repository.'
    WORK=$(mktemp -d /tmp/ip-media-gst.XXXXXXXX)
    asset="${package}_${package_version}_amd64.deb"
    archive="$WORK/$asset"
    printf 'Downloading %s from GitHub release %s.\n' "$asset" "$release"
    curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
        --retry 3 --connect-timeout 15 --max-time 60 \
        "https://api.github.com/repos/$REPOSITORY/releases/tags/$release" -o "$WORK/release.json" ||
        die "Publish the public GitHub release $release with $asset before installing."
    digest=$(/usr/bin/python3 - "$WORK/release.json" "$asset" <<'PY'
import json
import re
import sys

with open(sys.argv[1], encoding="utf-8") as release_file:
    release = json.load(release_file)
matches = [asset.get("digest") for asset in release.get("assets", [])
           if asset.get("name") == sys.argv[2] and asset.get("state") == "uploaded"]
if len(matches) != 1 or not re.fullmatch(r"sha256:[0-9a-f]{64}", matches[0] or ""):
    sys.exit("Missing SHA-256 for the published package.")
print(matches[0].removeprefix("sha256:"))
PY
    ) || die "Cannot verify release asset $asset."
    curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
        --retry 3 --connect-timeout 15 --max-time 600 \
        "https://github.com/$REPOSITORY/releases/download/$release/$asset" -o "$archive"
    printf '%s  %s\n' "$digest" "$archive" | sha256sum --check --strict
    [[ "$(dpkg-deb -f "$archive" Package)" == "$package" &&
        "$(dpkg-deb -f "$archive" Version)" == "$package_version" &&
        "$(dpkg-deb -f "$archive" Architecture)" == amd64 ]] || die "Unexpected metadata in $asset."

    apt-get update
    apt_plan="$WORK/apt-plan.txt"
    if ! apt-get -s -o APT::Get::Remove=true --no-install-recommends install "$archive" > "$apt_plan" 2>&1; then
        cat "$apt_plan" >&2
        die 'APT could not resolve the GStreamer package dependencies.'
    fi
    cat "$apt_plan"
    if grep -Eq '^(Remv|Purg) |^Inst (desktopvideo|blackmagic|nvidia-|libnvidia-|linux-|kube|docker|containerd)' "$apt_plan"; then
        die 'APT proposes removing packages or changing protected system packages.'
    fi
    chmod 0755 "$WORK"
    chmod 0644 "$archive"
    apt-get "${apt_args[@]}" install "$archive"
    package_path "$version" >/dev/null
}

# Package the verified runtime and derive its system dependencies from installed ELF files.
build_runtime_package() {
    local version=$1 output=$2 package="ip-media-tool-gstreamer-${1//./}"
    local stage file soname depends python_minor python_next asset
    local description='Includes tools for DeckLink and H.264 NVENC compatibility testing.'
    local -a elf_files=()
    output=$(realpath -m -- "$output")
    mkdir -p -- "$output"
    WORK=$(mktemp -d /tmp/ip-media-gst.XXXXXXXX)
    build_runtime "$version" "$ROOT/$version-1"
    stage="$WORK/stage"
    local ndi="$SCRIPT_DIR/../../packaging/gstreamer/linux-amd64"
    if [[ "$version" == "$PRIMARY" ]]; then
        (cd "$ndi" && sha256sum --check --strict SHA256SUMS)
        install -m 0644 "$ndi/libgstndi.so" "$STAGED_RUNTIME/lib/gstreamer-1.0/libgstndi.so"
        description='Includes Python GI bindings, DeckLink, ALSA, NVCodec, NDI, SRT, JPEG XS and WebRTC.'
    fi
    for file in "$STAGED_RUNTIME"/include "$STAGED_RUNTIME"/lib/pkgconfig "$STAGED_RUNTIME"/share/gir-1.0; do
        rm -rf -- "$file"
    done
    mkdir -- "$WORK/debian" "$stage/DEBIAN"
    : > "$WORK/debian/shlibs.local"
    while IFS= read -r -d '' file; do
        if ! readelf -h "$file" >/dev/null 2>&1; then continue; fi
        elf_files+=("$file")
        soname=$(LC_ALL=C readelf -d "$file" | awk -F '[][]' '/\(SONAME\)/ {print $2}')
        if [[ "$soname" =~ ^(.+)\.so\.([0-9][A-Za-z0-9.+~-]*)$ ]]; then
            printf '%s %s %s\n' "${BASH_REMATCH[1]}" "${BASH_REMATCH[2]}" "$package" >> "$WORK/debian/shlibs.local"
        fi
    done < <(find "$STAGED_RUNTIME" -type f \( -name '*.so' -o -name '*.so.*' -o -perm /111 \) -print0)
    ((${#elf_files[@]})) || die 'No ELF files found in GStreamer staging.'
    cat > "$WORK/debian/control" <<EOF
Source: $package
Section: video
Priority: optional
Maintainer: IP Media Tool maintainers <noreply@github.com>

Package: $package
Architecture: amd64
Description: Private GStreamer runtime for IP Media Tool
EOF
    depends=$(
        cd "$WORK"
        # Libraries in this package already ship alongside the executables.
        dpkg-shlibdeps -O -x"$package" -l"$STAGED_RUNTIME/lib" "${elf_files[@]}"
    )
    [[ "$depends" == 'shlibs:Depends='* ]] || die 'Could not resolve GStreamer ELF dependencies.'
    depends=${depends#shlibs:Depends=}
    if grep -Eq '(^|, )(libgstreamer|gstreamer1[.]0|python3-gst-1[.]0)' <<< "$depends"; then
        die "Unexpected dependency on distribution GStreamer: $depends"
    fi
    if [[ "$version" == "$PRIMARY" ]]; then
        read -r python_minor python_next < <(/usr/bin/python3 -c 'import sys; m=sys.version_info.minor; print(f"3.{m} 3.{m+1}")')
        depends="python3 (>= $python_minor~), python3 (<< $python_next~), python3-gi, $depends"
    fi
    cat > "$stage/DEBIAN/control" <<EOF
Package: $package
Version: $version-1
Section: video
Priority: optional
Architecture: amd64
Maintainer: IP Media Tool maintainers <noreply@github.com>
Depends: fontconfig-config, $depends
Description: Private GStreamer $version runtime for IP Media Tool on Ubuntu 26.04
 $description
EOF
    local doc_dir="$stage/usr/share/doc/$package"
    install -d -m 0755 "$doc_dir"
    if [[ "$version" == "$PRIMARY" ]]; then install -m 0644 "$ndi/README.md" "$doc_dir/NDI.md"; fi
    if [[ -f "$WORK/source/COPYING" ]]; then install -m 0644 "$WORK/source/COPYING" "$doc_dir/COPYING"; fi
    asset="${package}_${version}-1_amd64.deb"
    dpkg-deb --root-owner-group --build "$stage" "$output/$asset"
    (cd "$output" && sha256sum "$asset" > SHA256SUMS)
}

action=${1:-}
case "$action" in
    primary-path) package_path "$PRIMARY"; exit ;;
    application)
        shift
        source /etc/os-release
        if [[ "${ID:-}:${VERSION_ID:-}" == ubuntu:26.04 ]]; then
            prefix=$(package_path "$PRIMARY")
            select_runtime "$prefix" "$PRIMARY"
            export GST_REGISTRY="${IP_MEDIA_TOOL_GST_REGISTRY:-$GST_REGISTRY}"
            export NDI_RUNTIME_DIR_V6=/opt/ip-media-tool/current/lib/ndi
        fi
        exec "$@"
        ;;
    primary|legacy)
        shift
        if [[ "$action" == primary ]]; then
            version=$PRIMARY
            prefix=$(package_path "$PRIMARY")
        else
            version=$LEGACY
            prefix=$(package_path "$version" 2>/dev/null) || prefix="$ROOT/$version"
            [[ -f "$prefix/.ip-media-tool-runtime" ]] || die "Missing managed GStreamer $version."
        fi
        case "${1:-}" in
            gst-launch-1.0|gst-inspect-1.0|gst-discoverer-1.0) ;;
            *) die "Usage: ip-media-tool-gstreamer $action {gst-launch-1.0|gst-inspect-1.0|gst-discoverer-1.0} [args]" ;;
        esac
        select_runtime "$prefix" "$version"
        export GST_REGISTRY="${IP_MEDIA_TOOL_GST_REGISTRY:-$GST_REGISTRY}"
        if [[ "$action" == primary ]]; then
            export NDI_RUNTIME_DIR_V6="${NDI_RUNTIME_DIR_V6:-/opt/ip-media-tool/current/lib/ndi}"
        fi
        exec "$prefix/bin/$1" "${@:2}"
        ;;
    build-deb|verify-package|install-primary|ensure-legacy|install-legacy|remove-legacy) ;;
    *) die 'Usage: ip-media-tool-gstreamer {primary|legacy|install-legacy|remove-legacy} ...' ;;
esac

source /etc/os-release
[[ "${ID:-}:${VERSION_ID:-}" == ubuntu:26.04 ]] || die 'Managed GStreamer runtimes require Ubuntu 26.04.'
umask 022
trap cleanup EXIT
case "$action" in
    build-deb|verify-package)
        [[ "$(dpkg --print-architecture)" == amd64 ]] || die 'GStreamer .deb build requires Ubuntu 26.04 amd64.'
        version=${2:-}
        [[ "$version" == "$PRIMARY" || "$version" == "$LEGACY" ]] || die "Select GStreamer $PRIMARY or $LEGACY."
        if [[ "$action" == build-deb ]]; then
            (($# == 3)) || die 'Usage: build-deb VERSION OUTPUT_DIRECTORY'
            build_runtime_package "$version" "$3"
        else
            prefix=$(package_path "$version")
            WORK=$(mktemp -d /tmp/ip-media-gst.XXXXXXXX)
            if [[ "$version" == "$PRIMARY" ]]; then
                verify_runtime "$prefix" "$version" "${PRIMARY_FACTORIES[@]}" ndisrc ndisrcdemux ndisinkcombiner ndisink
            else
                verify_runtime "$prefix" "$version" "${LEGACY_FACTORIES[@]}"
            fi
        fi
        exit
        ;;
esac

((EUID == 0)) || die "Run $action with sudo."
[[ "$(dpkg --print-architecture)" == amd64 ]] || die 'The published GStreamer packages require Ubuntu 26.04 amd64.'
[[ ! -L "$ROOT" ]] || die "Runtime root is a symlink: $ROOT"
install -d -m 0755 "$ROOT" /etc/ip-media-tool
[[ "$(realpath -e -- "$ROOT")" == "$ROOT" && "$(stat -c %u -- "$ROOT")" == 0 ]] || die "Unsafe runtime root: $ROOT"
exec 8>/run/lock/ip-media-tool-gstreamer.lock
flock 8

case "$action" in
    install-primary) install_runtime_package "$PRIMARY" "${2:-}" ;;
    ensure-legacy)
        if [[ ! -e "$DISABLED" ]]; then install_runtime_package "$LEGACY" "${2:-}"; fi
        ;;
    install-legacy)
        install_runtime_package "$LEGACY" "${2:-}"
        rm -f -- "$DISABLED"
        ;;
    remove-legacy)
        prefix="$ROOT/$LEGACY"
        if [[ -e "$prefix" || -L "$prefix" ]]; then
            [[ ! -L "$prefix" && -f "$prefix/.ip-media-tool-runtime" && "$(realpath -e -- "$prefix")" == "$prefix" ]] ||
                die "Unmanaged runtime path: $prefix"
            if mountpoint -q -- "$prefix"; then die "Runtime path is a mount point: $prefix"; fi
        fi
        package="ip-media-tool-gstreamer-${LEGACY//./}"
        if [[ "$(dpkg-query -W -f='${db:Status-Status}' "$package" 2>/dev/null || true)" == installed ]]; then
            apt-get --no-auto-remove remove "$package"
        fi
        if [[ -d "$prefix" ]]; then rm -rf --one-file-system -- "$prefix"; fi
        install -m 0644 /dev/null "$DISABLED"
        printf 'GStreamer %s disabled for future updates.\n' "$LEGACY"
        ;;
esac
