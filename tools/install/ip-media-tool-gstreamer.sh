#!/usr/bin/env bash
# Package, install and select the native GStreamer runtimes on Ubuntu 26.04.
set -euo pipefail

ROOT=/opt/ip-media-tool/gstreamer
PRIMARY=1.28.9
PRIMARY_PACKAGE=ip-media-tool-gstreamer-1289
PRIMARY_PACKAGE_VERSION=$PRIMARY-1
PRIMARY_PREFIX="$ROOT/$PRIMARY_PACKAGE_VERSION"
PRIMARY_RELEASE="gstreamer-$PRIMARY_PACKAGE_VERSION"
LEGACY=1.24.2
DISABLED=/etc/ip-media-tool/disable-gstreamer-1.24.2
REPOSITORY=${IP_MEDIA_TOOL_REPOSITORY:-alexbootch/IP_Media_tool}
SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
WORK=
STAGED_RUNTIME=
PRIMARY_FACTORIES=(appsrc appsink shmsrc shmsink queue videoconvert videoscale videorate deinterlace interlace
    audioconvert audioresample alsasrc alsasink jpegenc svtjpegxsenc svtjpegxsdec
    decklinkvideosrc decklinkaudiosrc decklinkvideosink decklinkaudiosink mpegtsmux tsdemux srtsrc srtsink
    h264parse h265parse mpegvideoparse av1parse avdec_h264 avdec_h265 avdec_mpeg2video av1dec
    avdec_aac avenc_aac x264enc x265enc webrtcbin nicesrc nicesink opusenc rtph264pay rtpopuspay)

die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

# Select binaries, libraries, plugins and typelibs from the same prefix.
select_runtime() {
    local prefix=$1 version=$2 font_config
    export PATH="$prefix/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    export LD_LIBRARY_PATH="$prefix/lib"
    export GI_TYPELIB_PATH="$prefix/lib/girepository-1.0"
    export PYGI_OVERRIDES_PATH="$prefix/lib/pygi-overrides"
    export GST_PLUGIN_SYSTEM_PATH_1_0="$prefix/lib/gstreamer-1.0"
    export GST_PLUGIN_PATH_1_0=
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
            -Dgst-plugins-bad:aom=enabled
            -Dgst-plugins-bad:svtjpegxs=enabled -Dgst-plugins-bad:decklink=enabled -Dgst-plugins-bad:srt=enabled
            -Dgst-plugins-bad:srtp=enabled -Dgst-plugins-bad:x265=enabled -Dgpl=enabled -Dgst-plugins-ugly:x264=enabled)
        factories=("${PRIMARY_FACTORIES[@]}")
    else
        commit=2d8273151571fcab887cc81de48e87aeb61b5c06
        options+=(-Dpython=disabled -Dintrospection=disabled -Dlibav=disabled -Dwebrtc=disabled
            -Dlibnice=disabled -Dugly=disabled -Dgst-plugins-bad:decklink=enabled)
        factories=(videotestsrc interlace h264parse mp4mux qtmux decklinkvideosrc decklinkvideosink)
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
        /tmp/ip-media-gst.*|"$ROOT"/.build-1.24.2.*) rm -rf -- "$WORK" ;;
    esac
}

# Read the primary package identity from dpkg and resolve its private runtime prefix.
primary_path() {
    [[ "$(dpkg-query -W -f='${db:Status-Status} ${Version}' "$PRIMARY_PACKAGE" 2>/dev/null || true)" == "installed $PRIMARY_PACKAGE_VERSION" &&
        -f "$PRIMARY_PREFIX/.ip-media-tool-runtime" && -x "$PRIMARY_PREFIX/bin/gst-inspect-1.0" ]] ||
        die "Missing or incomplete package $PRIMARY_PACKAGE=$PRIMARY_PACKAGE_VERSION."
    printf '%s\n' "$PRIMARY_PREFIX"
}

# Download the public release asset by its fixed tag and verify its GitHub digest and package metadata.
install_primary_package() {
    local asset archive digest apt_plan
    local -a apt_args=(--no-remove --no-install-recommends)
    if [[ "${1:-}" == --yes ]]; then apt_args+=(-y); fi
    if primary_path >/dev/null 2>&1; then return; fi
    [[ ! -e "$PRIMARY_PREFIX" && ! -L "$PRIMARY_PREFIX" ]] || die "Existing package directory requires manual review: $PRIMARY_PREFIX"
    [[ "$REPOSITORY" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || die 'Invalid GitHub repository.'
    WORK=$(mktemp -d /tmp/ip-media-gst.XXXXXXXX)
    asset="${PRIMARY_PACKAGE}_${PRIMARY_PACKAGE_VERSION}_amd64.deb"
    archive="$WORK/$asset"
    curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
        --retry 3 --connect-timeout 15 --max-time 60 \
        "https://api.github.com/repos/$REPOSITORY/releases/tags/$PRIMARY_RELEASE" -o "$WORK/release.json" ||
        die "Publish the public GitHub release $PRIMARY_RELEASE with $asset before installing."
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
        "https://github.com/$REPOSITORY/releases/download/$PRIMARY_RELEASE/$asset" -o "$archive"
    printf '%s  %s\n' "$digest" "$archive" | sha256sum --check --strict
    [[ "$(dpkg-deb -f "$archive" Package)" == "$PRIMARY_PACKAGE" &&
        "$(dpkg-deb -f "$archive" Version)" == "$PRIMARY_PACKAGE_VERSION" &&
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
    primary_path >/dev/null
}

# Package the verified runtime and derive its system dependencies from installed ELF files.
build_primary_package() {
    local output=$1 stage file soname depends python_minor python_next asset
    local -a elf_files=()
    output=$(realpath -m -- "$output")
    mkdir -p -- "$output"
    WORK=$(mktemp -d /tmp/ip-media-gst.XXXXXXXX)
    build_runtime "$PRIMARY" "$PRIMARY_PREFIX"
    stage="$WORK/stage"
    local ndi="$SCRIPT_DIR/../../packaging/gstreamer/linux-amd64"
    (cd "$ndi" && sha256sum --check --strict SHA256SUMS)
    install -m 0644 "$ndi/libgstndi.so" "$STAGED_RUNTIME/lib/gstreamer-1.0/libgstndi.so"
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
            printf '%s %s %s\n' "${BASH_REMATCH[1]}" "${BASH_REMATCH[2]}" "$PRIMARY_PACKAGE" >> "$WORK/debian/shlibs.local"
        fi
    done < <(find "$STAGED_RUNTIME" -type f \( -name '*.so' -o -name '*.so.*' -o -perm /111 \) -print0)
    ((${#elf_files[@]})) || die 'No ELF files found in GStreamer staging.'
    cat > "$WORK/debian/control" <<EOF
Source: $PRIMARY_PACKAGE
Section: video
Priority: optional
Maintainer: IP Media Tool maintainers <noreply@github.com>

Package: $PRIMARY_PACKAGE
Architecture: amd64
Description: Private GStreamer runtime for IP Media Tool
EOF
    depends=$(
        cd "$WORK"
        # Libraries in this package already ship alongside the executables.
        dpkg-shlibdeps -O -x"$PRIMARY_PACKAGE" -l"$STAGED_RUNTIME/lib" "${elf_files[@]}"
    )
    [[ "$depends" == 'shlibs:Depends='* ]] || die 'Could not resolve GStreamer ELF dependencies.'
    depends=${depends#shlibs:Depends=}
    if grep -Eq '(^|, )(libgstreamer|gstreamer1[.]0|python3-gst-1[.]0)' <<< "$depends"; then
        die "Unexpected dependency on distribution GStreamer: $depends"
    fi
    read -r python_minor python_next < <(/usr/bin/python3 -c 'import sys; m=sys.version_info.minor; print(f"3.{m} 3.{m+1}")')
    cat > "$stage/DEBIAN/control" <<EOF
Package: $PRIMARY_PACKAGE
Version: $PRIMARY_PACKAGE_VERSION
Section: video
Priority: optional
Architecture: amd64
Maintainer: IP Media Tool maintainers <noreply@github.com>
Depends: python3 (>= $python_minor~), python3 (<< $python_next~), python3-gi, fontconfig-config, $depends
Description: Private GStreamer $PRIMARY runtime for IP Media Tool on Ubuntu 26.04
 Includes Python GI bindings, DeckLink, ALSA, NVCodec, NDI, SRT, JPEG XS and WebRTC.
EOF
    local doc_dir="$stage/usr/share/doc/$PRIMARY_PACKAGE"
    install -d -m 0755 "$doc_dir"
    install -m 0644 "$ndi/README.md" "$doc_dir/NDI.md"
    if [[ -f "$WORK/source/COPYING" ]]; then install -m 0644 "$WORK/source/COPYING" "$doc_dir/COPYING"; fi
    asset="${PRIMARY_PACKAGE}_${PRIMARY_PACKAGE_VERSION}_amd64.deb"
    dpkg-deb --root-owner-group --build "$stage" "$output/$asset"
    (cd "$output" && sha256sum "$asset" > SHA256SUMS)
}

# Build the optional 1.24.2 runtime only when explicitly requested on the Linux host.
install_legacy_runtime() {
    local prefix="$ROOT/$LEGACY" profile package
    local -a build_packages=()
    if [[ -e "$prefix" || -L "$prefix" ]]; then
        [[ ! -L "$prefix" && -f "$prefix/.ip-media-tool-runtime" ]] || die "Unmanaged runtime path: $prefix"
        return
    fi
    profile="$SCRIPT_DIR/../../packaging/gstreamer/ubuntu-26.04-build.packages"
    if [[ ! -r "$profile" ]]; then profile=/opt/ip-media-tool/current/packaging/gstreamer/ubuntu-26.04-build.packages; fi
    [[ -r "$profile" ]] || die 'Install IP Media Tool before building the optional runtime.'
    mapfile -t build_packages < <(awk '/^[a-z0-9][a-z0-9.+-]*$/ {print}' "$profile")
    for package in "${!build_packages[@]}"; do
        if [[ "${build_packages[package]}" == libsrt-gnutls-dev ]] &&
            [[ "$(dpkg-query -W -f='${db:Status-Status}' libsrt-openssl-dev 2>/dev/null || true)" == installed ]]; then
            build_packages[package]=libsrt-openssl-dev
        fi
    done
    apt-get update
    apt-get --no-remove --no-install-recommends install -y "${build_packages[@]}"
    WORK=$(mktemp -d "$ROOT/.build-$LEGACY.XXXXXXXX")
    build_runtime "$LEGACY" "$prefix"
    mv -T -- "$STAGED_RUNTIME" "$prefix"
    printf 'Installed GStreamer %s at %s\n' "$LEGACY" "$prefix"
}

action=${1:-}
case "$action" in
    primary-path) primary_path; exit ;;
    application)
        shift
        source /etc/os-release
        if [[ "${ID:-}:${VERSION_ID:-}" == ubuntu:26.04 ]]; then
            prefix=$(primary_path)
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
            prefix=$(primary_path)
        else
            version=$LEGACY prefix="$ROOT/$LEGACY"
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
    build-primary-deb|verify-primary|install-primary|install-legacy|remove-legacy) ;;
    *) die 'Usage: ip-media-tool-gstreamer {primary|legacy|install-legacy|remove-legacy} ...' ;;
esac

source /etc/os-release
[[ "${ID:-}:${VERSION_ID:-}" == ubuntu:26.04 ]] || die 'Managed GStreamer runtimes require Ubuntu 26.04.'
umask 022
trap cleanup EXIT
case "$action" in
    build-primary-deb)
        (($# == 2)) || die 'Usage: build-primary-deb OUTPUT_DIRECTORY'
        [[ "$(dpkg --print-architecture)" == amd64 ]] || die 'GStreamer .deb build requires Ubuntu 26.04 amd64.'
        build_primary_package "$2"
        exit
        ;;
    verify-primary)
        prefix=$(primary_path)
        WORK=$(mktemp -d /tmp/ip-media-gst.XXXXXXXX)
        verify_runtime "$prefix" "$PRIMARY" "${PRIMARY_FACTORIES[@]}" ndisrc ndisrcdemux ndisinkcombiner ndisink
        exit
        ;;
esac

((EUID == 0)) || die "Run $action with sudo."
[[ ! -L "$ROOT" ]] || die "Runtime root is a symlink: $ROOT"
install -d -m 0755 "$ROOT" /etc/ip-media-tool
[[ "$(realpath -e -- "$ROOT")" == "$ROOT" && "$(stat -c %u -- "$ROOT")" == 0 ]] || die "Unsafe runtime root: $ROOT"
exec 8>/run/lock/ip-media-tool-gstreamer.lock
flock 8

case "$action" in
    install-primary)
        [[ "$(dpkg --print-architecture)" == amd64 ]] || die 'The published GStreamer package requires Ubuntu 26.04 amd64.'
        install_primary_package "${2:-}"
        ;;
    install-legacy)
        install_legacy_runtime
        rm -f -- "$DISABLED"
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
