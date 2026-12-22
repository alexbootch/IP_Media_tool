#!/usr/bin/env bash
# Run manually on Ubuntu, never on the Windows development workstation.
set -Eeuo pipefail
export LC_ALL=C

MODE=install
ASSUME_YES=0
BASE_ONLY=0
ISSUES=0
TEMP_DIR=
NVIDIA_POLICY_TEMP=
SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
PROJECT_DIR=$(cd -- "$SCRIPT_DIR/../.." && pwd)
DECKLINK_BASELINE=16.4a1
NVIDIA_BASELINE=580.178.04
NVIDIA_UPDATE_POLICY=/etc/apt/apt.conf.d/99-ip-media-tool-nvidia-manual
PACKAGES=()
MISSING=()

log() { printf '%s\n' "$*"; }
warn() { printf 'WARNING: %s\n' "$*" >&2; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
issue() { warn "$*"; ISSUES=$((ISSUES + 1)); }
cleanup() {
    if [[ -n "$NVIDIA_POLICY_TEMP" ]]; then rm -f -- "$NVIDIA_POLICY_TEMP"; fi
    if [[ -n "$TEMP_DIR" && -d "$TEMP_DIR" ]]; then rm -rf -- "$TEMP_DIR"; fi
}
trap cleanup EXIT
trap 'printf "ERROR: command failed at line %s (exit %s). No automatic rollback of OS packages was attempted.\n" "$LINENO" "$?" >&2' ERR

usage() {
    cat <<'USAGE'
Usage: sudo bash tools/install/install-components.sh [--yes] [--base-only]
       bash tools/install/install-components.sh --check [--base-only]

--check      Inspect installed prerequisites without changing packages or APT configuration.
--yes        Accept the displayed APT installation transaction without its prompt.
--base-only  Prepare the runtime; missing NDI does not affect exit status.
--help       Show this help.

Exit codes: 0 = selected scope satisfied; 1 = installation/command error;
            2 = unresolved prerequisites (including NDI unless --base-only).

Supported OS: Ubuntu 24.04 LTS and Ubuntu 26.04 LTS (amd64 package).
No drivers, application code, Python pip packages or SDKs are downloaded/built.
Install mode excludes a verified NVIDIA driver and its libraries from unattended-upgrades.
No Converter services, media pipelines, tests, reboots or Git operations run.
Distribution package maintainer scripts may start their own services (e.g. Avahi).
USAGE
}

for arg in "$@"; do
    case "$arg" in
        --check) MODE=check ;;
        --yes) ASSUME_YES=1 ;;
        --base-only) BASE_ONLY=1 ;;
        --help|-h) usage; exit 0 ;;
        *) die "Unknown argument: $arg (use --help)" ;;
    esac
done
[[ "$(uname -s)" == Linux ]] || die 'Run this script on the Linux server, not Windows.'
[[ -r /etc/os-release ]] || die '/etc/os-release is unavailable.'
# OS-owned file, not a repository-supplied script.
source /etc/os-release
case "${ID:-}:${VERSION_ID:-}" in
    ubuntu:24.04|ubuntu:26.04) PACKAGE_FILE="$PROJECT_DIR/packaging/ubuntu-$VERSION_ID.packages" ;;
    *) die "Supported profiles: Ubuntu 24.04 LTS and Ubuntu 26.04 LTS. Detected: ${PRETTY_NAME:-unknown}." ;;
esac
for tool in dpkg-query dpkg awk grep readlink mktemp timeout; do
    command -v "$tool" >/dev/null || die "Required base OS command is missing: $tool"
done
if [[ ! -r "$PACKAGE_FILE" ]]; then
    # The standalone release assets place the manifest beside this script.
    PACKAGE_FILE="$SCRIPT_DIR/${PACKAGE_FILE##*/}"
fi
[[ -r "$PACKAGE_FILE" ]] || die "Missing package list for Ubuntu $VERSION_ID. Use the complete checkout or download the matching release manifest."

installed() {
    local status
    status=$(dpkg-query -W -f='${Status}' "$1" 2>/dev/null) || return 1
    [[ "$status" == 'install ok installed' ]]
}

while IFS= read -r package || [[ -n "$package" ]]; do
    package=${package%%#*}
    [[ -n "$package" ]] || continue
    [[ "$package" =~ ^[a-z0-9][a-z0-9.+-]*$ ]] || die "Invalid package entry: $package"
    PACKAGES+=("$package")
done < "$PACKAGE_FILE"
((${#PACKAGES[@]} > 0)) || die 'Empty package list.'
if [[ "$MODE" == install ]]; then
    ((EUID == 0)) || die 'Installation requires root: sudo bash tools/install/install-components.sh'
    command -v apt-get >/dev/null || die 'apt-get is missing.'
    command -v flock >/dev/null || die 'flock is missing (base Ubuntu util-linux package).'
    # No concurrent Converter installers; APT also maintains its own package lock.
    exec 9>/run/lock/converter-components.lock
    flock -n 9 || die 'Another Converter component installation is in progress.'
fi

log "Converter prerequisites: $PRETTY_NAME / $(dpkg --print-architecture) / kernel $(uname -r)"
log "Mode: $MODE; recorded driver baseline: Desktop Video $DECKLINK_BASELINE, NVIDIA $NVIDIA_BASELINE"

# Keep the NVIDIA exception separate from the system and administrator APT configuration.
configure_nvidia_manual_updates() {
    if [[ -L "$NVIDIA_UPDATE_POLICY" || ( -e "$NVIDIA_UPDATE_POLICY" && ! -f "$NVIDIA_UPDATE_POLICY" ) ]]; then
        return 1
    fi
    NVIDIA_POLICY_TEMP=$(mktemp /etc/apt/apt.conf.d/.ip-media-tool-nvidia.XXXXXXXX) || return 1
    cat > "$NVIDIA_POLICY_TEMP" <<'APT_POLICY' || return 1
// Managed by IP Media Tool. NVIDIA driver packages are updated manually.
Unattended-Upgrade::Package-Blacklist {
    "^nvidia-(?!container-|docker)";
    "^libnvidia-(?!container)";
    "^xserver-xorg-video-nvidia-";
    "^linux-(modules|objects|signatures)-nvidia-";
};
APT_POLICY
    if ! cmp -s -- "$NVIDIA_POLICY_TEMP" "$NVIDIA_UPDATE_POLICY"; then
        chmod 0644 "$NVIDIA_POLICY_TEMP" &&
            mv -fT -- "$NVIDIA_POLICY_TEMP" "$NVIDIA_UPDATE_POLICY" || return 1
    else
        rm -f -- "$NVIDIA_POLICY_TEMP" || return 1
    fi
    NVIDIA_POLICY_TEMP=
    log "NVIDIA: automatic driver updates excluded via $NVIDIA_UPDATE_POLICY; manual APT updates remain available."
}

check_driver() {
    local vendor=$1 label=$2 module=$3 expected=$4 found=0 bound=0 device value driver version
    for device in /sys/bus/pci/devices/*; do
        [[ -r "$device/vendor" ]] || continue
        read -r value < "$device/vendor"
        [[ "$value" == "$vendor" ]] || continue
        if [[ "$vendor" == 0x10de ]]; then
            read -r value < "$device/class"
            [[ "$value" == 0x03* ]] || continue
        fi
        found=$((found + 1))
        driver=$(readlink -- "$device/driver" 2>/dev/null) || driver=
        driver=${driver##*/}
        log "$label PCI ${device##*/}: driver=${driver:-unbound}"
        if [[ "$module" == blackmagic_io && "$driver" == blackmagic-io ]] ||
           [[ "$driver" == "$module" ]]; then
            bound=$((bound + 1))
        fi
    done
    if ((found == 0)); then
        log "$label: no matching PCI hardware found; this driver is not required on this host."
        return
    fi
    if ((bound != found)) || [[ ! -d "/sys/module/$module" ]]; then
        issue "$label: driver missing, unloaded, or not bound to every detected device."
        if [[ "$module" == blackmagic_io ]]; then
            log "ACTION: manually install Blackmagic Desktop Video for Linux compatible with your card/kernel (baseline $expected), complete any required reboot, then rerun this script."
            log 'Download: https://www.blackmagicdesign.com/support/'
        else
            log "ACTION: manually install an NVIDIA Linux driver compatible with your GPU/kernel, including encode/decode userspace libraries (baseline $expected); complete any required reboot and confirm nvidia-smi."
            log 'Download: https://www.nvidia.com/Download/index.aspx'
        fi
        return
    fi
    version=
    if [[ -r "/sys/module/$module/version" ]]; then read -r version < "/sys/module/$module/version"; fi
    log "$label: loaded version=${version:-unknown}; recorded baseline=$expected"
    if [[ -n "$version" && "$version" != "$expected" ]]; then
        warn "$label version differs from the inventory baseline; no automatic driver replacement. Media compatibility remains to be verified."
    fi
    if [[ "$module" == nvidia ]]; then
        local driver_issues=$ISSUES
        if ! command -v nvidia-smi >/dev/null || ! timeout 15s nvidia-smi --query-gpu=name,driver_version --format=csv,noheader; then
            issue 'NVIDIA: nvidia-smi is unavailable or unsuccessful. Repair the driver/userspace installation manually.'
        fi
        if command -v ldconfig >/dev/null; then
            local library_cache library
            library_cache=$(ldconfig -p 2>/dev/null) || library_cache=
            for library in libcuda.so.1 libnvidia-encode.so.1 libnvcuvid.so.1; do
                if ! awk -v name="$library" '$1 == name {found=1} END {exit !found}' <<< "$library_cache"; then
                    issue "NVIDIA driver library missing from linker cache: $library. Install matching NVIDIA driver encode/decode userspace libraries manually."
                fi
            done
        else
            issue 'ldconfig is unavailable; NVIDIA userspace library availability could not be checked.'
        fi
        if [[ "$MODE" == install ]] && ((ISSUES == driver_issues)); then
            configure_nvidia_manual_updates ||
                issue "NVIDIA: could not configure the unattended-upgrades exception at $NVIDIA_UPDATE_POLICY."
        fi
    fi
}

log '=== Driver checks (drivers will not be installed or replaced) ==='
check_driver 0xbdbd DeckLink blackmagic_io "$DECKLINK_BASELINE"
check_driver 0x10de NVIDIA nvidia "$NVIDIA_BASELINE"

log '=== Distribution components ==='
for package in "${PACKAGES[@]}"; do
    if installed "$package"; then
        dpkg-query -W -f='OK ${binary:Package} ${Version}\n' "$package"
    else
        log "MISSING $package"
        MISSING+=("$package")
    fi
done

if [[ "$MODE" == install && ${#MISSING[@]} -gt 0 ]]; then
    log 'Refreshing APT indexes; no repositories or PPAs will be added.'
    apt-get update
    # Let the simulation show conflicting removals; the actual installation forbids them.
    TEMP_DIR=$(mktemp -d /tmp/converter-components.XXXXXXXX)
    APT_PLAN="$TEMP_DIR/apt-plan.txt"
    if ! apt-get --simulate -o APT::Get::Remove=true --no-upgrade --no-install-recommends \
        install "${MISSING[@]}" > "$APT_PLAN" 2>&1; then
        cat "$APT_PLAN" >&2
        die 'APT could not resolve the component dependencies. No installation transaction started.'
    fi
    cat "$APT_PLAN"
    APT_REMOVALS=$(awk '/^(Remv|Purg) / {print $2}' "$APT_PLAN")
    if [[ -n "$APT_REMOVALS" ]]; then
        printf 'APT would remove these installed packages:\n%s\n' "$APT_REMOVALS" >&2
        die 'Component installation would remove existing packages. No installation transaction started.'
    fi
    if awk '/^Inst / {print $2}' "$APT_PLAN" |
        grep -Eq '^(desktopvideo|blackmagic|nvidia-|libnvidia-|linux-|kube|docker|containerd)'; then
        die 'APT proposes changing protected driver/kernel/container packages. Resolve dependencies manually; no installation transaction started.'
    fi
    APT_ARGS=(--no-remove --no-upgrade --no-install-recommends)
    if ((ASSUME_YES)); then APT_ARGS+=(-y); fi
    apt-get "${APT_ARGS[@]}" install "${MISSING[@]}"
fi

for package in "${PACKAGES[@]}"; do
    if ! installed "$package"; then issue "Required distribution package is still missing: $package"; fi
done

log '=== GStreamer factory availability (no media pipelines) ==='
GST_INSPECT=(gst-inspect-1.0)
GST_PYTHON=(/usr/bin/python3)
GST_READY=0
if [[ "$VERSION_ID" == 26.04 ]]; then
    GST_MANAGER="$PROJECT_DIR/tools/install/ip-media-tool-gstreamer.sh"
    if [[ ! -r "$GST_MANAGER" ]]; then GST_MANAGER="$SCRIPT_DIR/ip-media-tool-gstreamer.sh"; fi
    if [[ "$MODE" == install ]]; then
        [[ -f "$GST_MANAGER" ]] || die 'Missing ip-media-tool-gstreamer.sh. Use the complete checkout or the matching release assets.'
        GST_INSTALL_ARGS=()
        if ((ASSUME_YES)); then GST_INSTALL_ARGS+=(--yes); fi
        bash "$GST_MANAGER" install-primary "${GST_INSTALL_ARGS[@]}"
        bash "$GST_MANAGER" ensure-legacy "${GST_INSTALL_ARGS[@]}" || warn 'GStreamer 1.24.2 could not be installed. GStreamer 1.28.9 remains available.'
    fi
    GST_INSPECT=(bash "$GST_MANAGER" primary gst-inspect-1.0)
    GST_PYTHON=(bash "$GST_MANAGER" application /usr/bin/python3)
    if [[ -r "$GST_MANAGER" ]] && bash "$GST_MANAGER" primary-path >/dev/null; then GST_READY=1; fi
elif command -v gst-inspect-1.0 >/dev/null; then
    GST_READY=1
fi
if ((GST_READY)); then
    # Keep registry inspection out of the service/user caches, even in --check mode.
    if [[ -z "$TEMP_DIR" ]]; then TEMP_DIR=$(mktemp -d /tmp/converter-components.XXXXXXXX); fi
    export GST_REGISTRY="$TEMP_DIR/gst-registry.bin"
    export IP_MEDIA_TOOL_GST_REGISTRY="$GST_REGISTRY"
    "${GST_INSPECT[@]}" --version
    FACTORIES=(shmsrc shmsink videoconvert videoscale videorate deinterlace interlace
        audioconvert audioresample srtsrc srtsink tsdemux tsparse clocksync mpegtsmux
        webrtcbin nicesrc nicesink udpsrc udpsink rtpmp2tpay rtpmp2tdepay rtpjitterbuffer rtph264pay rtpopuspay opusenc x264enc
        decklinkvideosrc decklinkaudiosrc decklinkvideosink decklinkaudiosink)
    for factory in "${FACTORIES[@]}"; do
        if timeout 30s "${GST_INSPECT[@]}" "$factory" > "$TEMP_DIR/inspect.txt" 2>&1; then
            log "OK GStreamer $factory"
        else
            issue "GStreamer factory/plugin unavailable: $factory"
            cat "$TEMP_DIR/inspect.txt" >&2
        fi
    done
    if [[ -d /sys/module/nvidia ]]; then
        for factory in nvh264enc nvh265enc; do
            if timeout 30s "${GST_INSPECT[@]}" "$factory" > "$TEMP_DIR/inspect.txt" 2>&1; then
                log "AVAILABLE GStreamer $factory (per-device capabilities not validated)"
            else
                warn "Optional GPU encoder $factory unavailable; CPU encoding remains possible. Check the driver and GPU capabilities."
            fi
        done
        if [[ "$VERSION_ID" == 26.04 ]]; then
            if timeout 30s "${GST_INSPECT[@]}" --exists cudacompositor; then
                log 'AVAILABLE GStreamer cudacompositor'
            else
                warn 'Optional GPU compositor cudacompositor unavailable. Check NVRTC and NVIDIA driver access.'
            fi
        fi
    fi
    log '=== System Python / GI / GStreamer / GstWebRTC ==='
    if timeout 30s "${GST_PYTHON[@]}" - > "$TEMP_DIR/python-gi.txt" 2>&1 <<'PYTHON'
import sys
import traceback

stage = "import gi"
try:
    print("Python:", sys.executable, sys.version.split()[0], flush=True)
    import gi

    stage = "load Gst 1.0 typelib and Python overrides"
    gi.require_version("Gst", "1.0")
    from gi.repository import Gst

    stage = "initialize GStreamer (no pipeline)"
    Gst.init(None)
    print("OK GStreamer:", Gst.version_string(), flush=True)

    stage = "load GstSdp and GstWebRTC 1.0 typelibs"
    gi.require_version("GstSdp", "1.0")
    gi.require_version("GstWebRTC", "1.0")
    from gi.repository import GstSdp, GstWebRTC

    stage = "resolve GstWebRTC session description type"
    assert GstSdp.SDPMessage and GstWebRTC.WebRTCSessionDescription
    print("OK Python GI / Gst / GstSdp / GstWebRTC", flush=True)

    stage = "load PyCairo (python3-cairo)"
    import cairo

    stage = "load PyGObject Cairo bridge (python3-gi-cairo)"
    gi.require_foreign("cairo")

    stage = "load Pango and PangoCairo (gir1.2-pango-1.0)"
    gi.require_version("Pango", "1.0")
    gi.require_version("PangoCairo", "1.0")
    from gi.repository import Pango, PangoCairo

    stage = "verify the PangoCairo bridge with a Cairo context"
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 8, 8)
    layout = PangoCairo.create_layout(cairo.Context(surface))
    assert isinstance(layout, Pango.Layout)
    print("OK Python GI / Cairo / PangoCairo", flush=True)
except Exception:
    print("FAILED stage:", stage, file=sys.stderr, flush=True)
    traceback.print_exc()
    sys.exit(1)
PYTHON
    then
        cat "$TEMP_DIR/python-gi.txt"
    else
        issue 'System Python GI/GStreamer verification failed or timed out; detailed output follows.'
        cat "$TEMP_DIR/python-gi.txt" >&2
        log 'ACTION: inspect the failing stage above and the runtime for this Ubuntu profile. Keep the system python3-gi package.'
    fi
else
    issue 'gst-inspect-1.0 is unavailable.'
fi

if ((!BASE_ONLY)); then
    log '=== NDI runtime/plugin ==='
    NDI_RUNTIME_DIR=/opt/ip-media-tool/current/lib/ndi
    NDI_READY=1
    for factory in ndisrc ndisrcdemux ndisinkcombiner ndisink; do
        if ! timeout 30s "${GST_INSPECT[@]}" "$factory" >/dev/null 2>&1; then
            warn "Missing GStreamer element: $factory"
            NDI_READY=0
        fi
    done
    NDI_LIBRARY=0
    if ldconfig -p 2>/dev/null | grep -E 'libndi\.so\.[56] ' >/dev/null; then NDI_LIBRARY=1; fi
    if [[ -r "${NDI_RUNTIME_DIR_V6:-$NDI_RUNTIME_DIR}/libndi.so.6" ||
          -r "${NDI_RUNTIME_DIR_V5:-$NDI_RUNTIME_DIR}/libndi.so.5" ]]; then
        NDI_LIBRARY=1
    fi
    if ((NDI_READY && NDI_LIBRARY)); then
        log 'NDI factories and a runtime library were found; media and discovery require a separate Linux check.'
    else
        issue 'NDI requires the GStreamer plugin and a compatible NDI runtime.'
        log 'ACTION: install or update IP Media Tool from a terminal. See docs/INSTALL_UPDATE.uk.md.'
    fi
fi

log '=== Summary ==='
if ((ISSUES > 0)); then
    log "Unresolved prerequisite checks: $ISSUES. Available distribution components were processed; this host is not fully ready."
    exit 2
fi
log "Selected prerequisite scope satisfied (base-only=$BASE_ONLY). No Converter application or media routes have been installed or started."
