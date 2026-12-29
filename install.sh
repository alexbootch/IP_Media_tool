#!/usr/bin/env bash
# Public bootstrap: main by default; no Git checkout or credentials on the server.
set -Eeuo pipefail
export LC_ALL=C
umask 022
REPOSITORY=${IP_MEDIA_TOOL_REPOSITORY:-alexbootch/IP_Media_tool}
CHANNEL=main
REQUESTED_TAG=
REVISION=
PREPARED_SOURCE=
BASE_ONLY=0
RESTART_RUNNING=0
WORK_DIR=
LINK_TEMP=
STATE_TEMP=
ROLLBACK=0
FILES_CHANGED=0
POINTER_SWITCHED=0
STAGING=
NDI_VERIFY_DIR=
NDI_SDK_DIR=
NDI_LINKER_CHANGED=0
CREATED_RELEASE=
INSTALL_COMMITTED=0
ACTIVE_UNITS=()
UPDATE_WATCHER_ACTIVE=0
UPDATE_WATCHER=ip-media-tool-update.path
APPLICATION_UNITS=(ip-media-tool-runtime.service ip-media-tool.service)
MANAGED_FILES=(
    /etc/systemd/system/ip-media-tool.service
    /etc/systemd/system/ip-media-tool-runtime.service
    /etc/systemd/system/ip-media-tool-update.path
    /etc/systemd/system/ip-media-tool-update.service
    /etc/systemd/system/multi-user.target.wants/ip-media-tool.service
    /etc/systemd/system/multi-user.target.wants/ip-media-tool-runtime.service
    /etc/systemd/system/multi-user.target.wants/ip-media-tool-update.path
    /etc/tmpfiles.d/ip-media-tool-update.conf
    /etc/logrotate.d/ip-media-tool
    /usr/local/sbin/ip-media-tool-admin
    /usr/local/sbin/ip-media-tool-update
    /var/lib/ip-media-tool/installed-revision
)
CURRENT=/opt/ip-media-tool/current
NDI_SYSTEM_PLUGIN=/usr/lib/x86_64-linux-gnu/gstreamer-1.0/libgstndi.so
NDI_PLUGIN_TARGET="$CURRENT/lib/gstreamer-1.0/libgstndi.so"
NDI_LINKER_CONFIG=/etc/ld.so.conf.d/ip-media-tool-ndi.conf
NDI_RUNTIME_DIR="$CURRENT/lib/ndi"
RELEASE_ROOT=/opt/ip-media-tool/releases
LOG_DIR=/opt/ip-media-tool/logs
LOG_GROUP=ip-media-tool-logs
OLD_LINK=

remove_inactive_release() {
    local candidate=$1 name resolved active mounts target
    name=${candidate##*/}
    [[ "$name" =~ ^[0-9a-f]{40}$ && "$candidate" == "$RELEASE_ROOT/$name" ]] || return 1
    [[ -d "$candidate" && ! -L "$candidate" ]] || return 1
    resolved=$(readlink -e -- "$candidate") || return 1
    active=$(readlink -e -- "$CURRENT") || active=
    [[ "$resolved" == "$candidate" && "$candidate" != "$active" ]] || return 1
    [[ "$(stat -c '%u' -- "$candidate")" == 0 ]] || return 1
    [[ -f "$candidate/src/converter/control/app.py" && -f "$candidate/packaging/systemd/ip-media-tool.service" ]] || return 1
    mounts=$(findmnt -ln -o TARGET) || return 1
    while IFS= read -r target; do
        [[ "$target" != "$candidate" && "$target" != "$candidate/"* ]] || return 1
    done <<< "$mounts"
    rm -rf --one-file-system -- "$candidate" && [[ ! -e "$candidate" ]]
}

prune_releases() {
    local candidate
    [[ "$(readlink -e -- "$CURRENT")" == "$RELEASE_DIR" ]] || return 1
    for candidate in "$RELEASE_ROOT"/*; do
        [[ "${candidate##*/}" =~ ^[0-9a-f]{40}$ && "$candidate" != "$RELEASE_DIR" ]] || continue
        if remove_inactive_release "$candidate"; then
            printf 'Removed inactive release: %s\n' "${candidate##*/}"
        else
            printf 'WARNING: could not remove inactive release: %s\n' "$candidate" >&2
        fi
    done
}

wait_for_service() {
    local unit=$1 deadline=$((SECONDS + 25)) pid setting host port socket response
    while ((SECONDS < deadline)); do
        if systemctl is-active --quiet "$unit"; then
            pid=$(systemctl show --property=MainPID --value "$unit") || pid=
            if [[ "$pid" =~ ^[1-9][0-9]*$ && -r "/proc/$pid/environ" ]]; then
                host=0.0.0.0 port=8080 socket=/run/ip-media-tool/runtime.sock
                while IFS= read -r -d '' setting; do
                    case "$setting" in
                        IP_MEDIA_TOOL_BIND=*) host=${setting#*=} ;;
                        IP_MEDIA_TOOL_PORT=*) port=${setting#*=} ;;
                        IP_MEDIA_TOOL_RUNTIME_SOCKET=*) socket=${setting#*=} ;;
                    esac
                done < "/proc/$pid/environ"
                if [[ "$unit" == ip-media-tool-runtime.service ]]; then
                    if [[ -S "$socket" ]]; then return 0; fi
                else
                    case "$host" in
                        0.0.0.0) host=127.0.0.1 ;;
                        ::) host='[::1]' ;;
                        *:*) host="[$host]" ;;
                    esac
                    if response=$(curl -fSs --noproxy '*' --max-time 2 "http://$host:$port/healthz" 2>/dev/null) &&
                       [[ "$response" == *'"application":"IP_Media_tool"'* ]]; then return 0; fi
                fi
            fi
        fi
        sleep 1
    done
    return 1
}

cleanup() {
    local status=$? path saved recovery_failed=0
    trap - EXIT
    set +e
    if ((ROLLBACK)); then
        printf 'Update failed. Restoring the previous version and service state.\n' >&2
        if ((POINTER_SWITCHED)); then
            if ((${#ACTIVE_UNITS[@]})); then
                systemctl stop "${ACTIVE_UNITS[@]}" || recovery_failed=1
            fi
            if [[ -n "$OLD_LINK" ]]; then
                ln -s -- "$OLD_LINK" "$LINK_TEMP.rollback" && mv -Tf -- "$LINK_TEMP.rollback" "$CURRENT" || recovery_failed=1
            else
                rm -f -- "$CURRENT" || recovery_failed=1
            fi
        fi
        if ((FILES_CHANGED)); then
            if ((!UPDATE_WATCHER_ACTIVE)) && systemctl is-active --quiet "$UPDATE_WATCHER"; then
                systemctl stop "$UPDATE_WATCHER" || recovery_failed=1
            fi
            for path in "${MANAGED_FILES[@]}"; do
                saved="$WORK_DIR/previous$path"
                if [[ -e "$saved" || -L "$saved" ]]; then
                    cp -aT --remove-destination -- "$saved" "$path" || recovery_failed=1
                else
                    rm -f -- "$path" || recovery_failed=1
                fi
            done
            if ((NDI_LINKER_CHANGED)); then ldconfig || recovery_failed=1; fi
            systemctl daemon-reload || recovery_failed=1
            if ((UPDATE_WATCHER_ACTIVE)); then
                systemctl start "$UPDATE_WATCHER" || recovery_failed=1
            fi
        fi
        if (( ! recovery_failed )); then
            for path in "${ACTIVE_UNITS[@]}"; do
                systemctl start "$path" || recovery_failed=1
            done
        fi
        if ((recovery_failed)); then
            printf 'Automatic recovery was incomplete. Check ip-media-tool and ip-media-tool-runtime in systemctl.\n' >&2
        fi
    fi
    if (( ! INSTALL_COMMITTED && ! recovery_failed )) && [[ -n "$CREATED_RELEASE" ]]; then
        remove_inactive_release "$CREATED_RELEASE" || true
    fi
    if [[ -n "$STAGING" && ! -L "$STAGING" && "$STAGING" == "$RELEASE_ROOT"/.staging.* ]] &&
       [[ "$(readlink -e -- "$STAGING")" == "$STAGING" ]]; then
        rm -rf --one-file-system -- "$STAGING"
    fi
    if [[ -n "$LINK_TEMP" ]]; then rm -f -- "$LINK_TEMP" "$LINK_TEMP.rollback"; fi
    if [[ -n "$STATE_TEMP" ]]; then rm -f -- "$STATE_TEMP"; fi
    if [[ -n "$NDI_VERIFY_DIR" ]]; then rm -rf -- "$NDI_VERIFY_DIR"; fi
    if [[ -n "$NDI_SDK_DIR" ]]; then rm -rf -- "$NDI_SDK_DIR"; fi
    if [[ -n "$WORK_DIR" && -d "$WORK_DIR" ]]; then rm -rf -- "$WORK_DIR"; fi
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
while (($#)); do
    case "$1" in
        --channel) (($# >= 2)) || die '--channel requires main or stable.'; CHANNEL=$2; shift 2 ;;
        --version) (($# >= 2)) || die '--version requires a tag.'; REQUESTED_TAG=$2; CHANNEL=stable; shift 2 ;;
        --revision) (($# >= 2)) || die '--revision requires a commit SHA.'; REVISION=$2; shift 2 ;;
        --prepared-source) (($# >= 2)) || die 'Missing prepared Linux release.'; PREPARED_SOURCE=$2; shift 2 ;;
        --base-only) BASE_ONLY=1; shift ;;
        --restart-running) RESTART_RUNNING=1; shift ;;
        --help|-h)
            printf '%s\n' 'sudo bash install.sh [--channel main|stable] [--version vX.Y.Z] [--base-only]' \
                'Supported OS: Ubuntu 24.04 LTS and Ubuntu 26.04 LTS.' \
                'Installs web UI, system dependencies, ip-media-tool-admin and ip-media-tool-update.' \
                'Initial service startup is manual; --restart-running stops and restores active application services.'
            exit 0 ;;
        *) die "Unknown argument: $1" ;;
    esac
done
if [[ -n "$REQUESTED_TAG" ]]; then CHANNEL=stable; fi
[[ "$(uname -s)" == Linux ]] || die 'Run on the Linux server only.'
((EUID == 0)) || die 'Run with sudo bash install.sh.'
# Keep OS variables (notably VERSION) out of the installer argument namespace.
OS_PROFILE=$(
    source /etc/os-release
    printf '%s:%s' "${ID:-}" "${VERSION_ID:-}"
)
case "$OS_PROFILE" in
    ubuntu:24.04|ubuntu:26.04) ;;
    *) die "Supported profiles: Ubuntu 24.04 LTS and Ubuntu 26.04 LTS. Detected: $OS_PROFILE." ;;
esac
[[ "$REPOSITORY" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || die 'Invalid public repository.'
[[ "$CHANNEL" == main || "$CHANNEL" == stable ]] || die 'Channel must be main or stable.'
if [[ -n "$REQUESTED_TAG" ]]; then [[ "$REQUESTED_TAG" =~ ^v[0-9]+\.[0-9]+\.[0-9]+([.-][A-Za-z0-9.-]+)?$ ]] || die 'Invalid release tag; expected vX.Y.Z.'; fi
if [[ -n "$REVISION" ]]; then [[ "$REVISION" =~ ^[0-9a-f]{40}$ ]] || die 'Invalid commit SHA.'; fi
if [[ -n "$PREPARED_SOURCE" ]]; then
    UPDATE_LOCK_FD=${IP_MEDIA_TOOL_UPDATE_LOCK_FD:-}
    [[ -n "$REVISION" && "$CHANNEL" == main && "$RESTART_RUNNING" == 1 && "$BASE_ONLY" == 0 &&
       "$PREPARED_SOURCE" == "$RELEASE_ROOT"/.update-*/source &&
       "$(readlink -e -- "$PREPARED_SOURCE")" == "$PREPARED_SOURCE" &&
       "$(stat -c '%u' -- "$PREPARED_SOURCE")" == 0 &&
       "$UPDATE_LOCK_FD" =~ ^[0-9]+$ && "/proc/$$/fd/$UPDATE_LOCK_FD" -ef /run/lock/ip-media-tool-install.lock ]] ||
        die 'Invalid prepared Linux release or inherited update lock.'
    flock -n "$UPDATE_LOCK_FD" || die 'Another installation is running.'
elif [[ "$CHANNEL" == main && -n "$REVISION" && "$RESTART_RUNNING" == 1 && "$BASE_ONLY" == 0 &&
        -f "$CURRENT/Linux/src/converter/control/linux_updates.py" && -r /var/lib/ip-media-tool/installed-revision ]]; then
    # A previous updater may still call the pinned installer for its first code-only update.
    WORK_DIR=$(mktemp -d /tmp/ip-media-tool-install.XXXXXXXX)
    curl --fail --location --silent --show-error --proto '=https' --proto-redir '=https' \
        --tlsv1.2 --retry 3 --connect-timeout 15 --max-time 60 \
        "https://raw.githubusercontent.com/$REPOSITORY/$REVISION/Linux/src/converter/control/linux_apply_update.py" \
        -o "$WORK_DIR/linux_apply_update.py"
    /usr/bin/python3 -I -B "$WORK_DIR/linux_apply_update.py" "$REPOSITORY" "$REVISION" "${OS_PROFILE#ubuntu:}"
    exit 0
else
    exec 9>/run/lock/ip-media-tool-install.lock
    flock -n 9 || die 'Another installation is running.'
fi
if ((!BASE_ONLY)); then
    [[ ! -L /opt/ip-media-tool && ! -L "$LOG_DIR" ]] || die 'Expected real directories for installed application logs.'
    install -d -m 0750 "$LOG_DIR"
    [[ ! -L "$LOG_DIR/install.log" ]] || die 'Installation log must not be a symlink.'
    if [[ ! -e "$LOG_DIR/install.log" ]]; then
        install -m 0600 /dev/null "$LOG_DIR/install.log"
    fi
    [[ -f "$LOG_DIR/install.log" ]] || die 'Installation log must be a regular file.'
    exec > >(tee -a "$LOG_DIR/install.log") 2>&1
    printf '\nInstallation started at %s\n' "$(date -Is)"
fi
MISSING_BOOTSTRAP=()
for package in curl ca-certificates git python3; do
    if [[ "$(dpkg-query -W -f='${Status}' "$package" 2>/dev/null || true)" != 'install ok installed' ]]; then MISSING_BOOTSTRAP+=("$package"); fi
done
if ((${#MISSING_BOOTSTRAP[@]})); then
    apt-get update
    apt-get --no-remove --no-install-recommends install -y "${MISSING_BOOTSTRAP[@]}"
fi
WORK_DIR=$(mktemp -d /tmp/ip-media-tool-install.XXXXXXXX)
download() {
    curl --fail --location --silent --show-error --proto '=https' --proto-redir '=https' \
        --tlsv1.2 --retry 3 --connect-timeout 15 --max-time 300 "$1" -o "$2"
}
install_ndi_runtime() {
    local target=$1 runtime_version=6.4.0 archive_sha runtime_sha archive runtime candidate
    archive_sha=1b066cca076d3e8b49a5f1dc7fbf77065967256807e3cb5ea387c574176eace6
    runtime_sha=802ed10b68ef73068e197009c31f9a5bfc5f54d8f9046fbc1c3d101a68e405e4
    runtime="libndi.so.$runtime_version"
    archive="$WORK_DIR/ndi-sdk.tar.gz"
    for candidate in "$CURRENT/lib/ndi/$runtime" /usr/local/lib/ip-media-tool/ndi/libndi.so.6; do
        if [[ -r "$candidate" ]] && printf '%s  %s\n' "$runtime_sha" "$candidate" | sha256sum --check --status; then
            break
        fi
        candidate=
    done
    if [[ -z "$candidate" ]]; then
        if ! ( : </dev/tty ) 2>/dev/null; then
            die "Run the installer from a terminal to accept the NDI SDK $runtime_version license."
        fi
        printf 'Downloading official NDI SDK %s for Linux.\n' "$runtime_version"
        download 'https://downloads.ndi.tv/SDK/NDI_SDK_Linux/Install_NDI_SDK_v6_Linux.tar.gz' "$archive"
        printf '%s  %s\n' "$archive_sha" "$archive" | sha256sum --check --status ||
            die "The vendor archive changed. This install requires the pinned NDI SDK $runtime_version archive."
        NDI_SDK_DIR=$(mktemp -d /tmp/ip-media-tool-ndi-sdk.XXXXXXXX)
        chmod 0755 "$NDI_SDK_DIR"
        install -d -m 0700 -o ip-media-tool -g ip-media-tool "$NDI_SDK_DIR/extract"
        tar -xOzf "$archive" -- Install_NDI_SDK_v6_Linux.sh > "$NDI_SDK_DIR/sdk.sh"
        (
            cd "$NDI_SDK_DIR/extract"
            runuser -u ip-media-tool -- /bin/sh "$NDI_SDK_DIR/sdk.sh" </dev/tty
        ) || die 'The official NDI SDK installer did not complete.'
        candidate="$NDI_SDK_DIR/extract/NDI SDK for Linux/lib/x86_64-linux-gnu/$runtime"
    fi
    install -D -m 0644 -- "$candidate" "$target/$runtime"
    printf '%s  %s\n' "$runtime_sha" "$target/$runtime" | sha256sum --check --status ||
        die "NDI runtime $runtime_version failed its checksum check."
    ln -s -- "$runtime" "$target/libndi.so.6"
    printf 'NDI runtime %s staged.\n' "$runtime_version"
}
if [[ -z "$REVISION" ]]; then
    REF=refs/heads/main
    if [[ "$CHANNEL" == stable ]]; then
        if [[ -z "$REQUESTED_TAG" ]]; then
            RELEASE_URL=$(curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
                --connect-timeout 15 --max-time 60 --output /dev/null --write-out '%{url_effective}' \
                "https://github.com/$REPOSITORY/releases/latest") || die 'Could not resolve the latest stable release.'
            [[ "${RELEASE_URL,,}" == "https://github.com/${REPOSITORY,,}/releases/tag/"* ]] || die 'No stable release tag returned.'
            REQUESTED_TAG=${RELEASE_URL##*/}
        fi
        [[ "$REQUESTED_TAG" =~ ^v[0-9]+\.[0-9]+\.[0-9]+([.-][A-Za-z0-9.-]+)?$ ]] || die 'Invalid stable tag.'
        REF="refs/tags/$REQUESTED_TAG"
    fi
    REFS=$(GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_TERMINAL_PROMPT=0 GIT_ALLOW_PROTOCOL=https \
        timeout 20s /usr/bin/git -C "$WORK_DIR" -c http.followRedirects=false ls-remote --exit-code -- \
        "https://github.com/$REPOSITORY.git" "$REF" "$REF^{}") || die 'Could not resolve the requested revision over Git HTTPS.'
    REVISION=$(awk -v ref="$REF" '$2 == ref {sha=$1} $2 == ref "^{}" {peeled=$1} END {print peeled ? peeled : sha}' <<<"$REFS")
fi
[[ "$REVISION" =~ ^[0-9a-f]{40}$ ]] || die 'GitHub returned an invalid commit.'
printf 'Installing IP Media Tool: OS=%s channel=%s commit=%s\n' "$OS_PROFILE" "$CHANNEL" "$REVISION"
if [[ -n "$PREPARED_SOURCE" ]]; then
    SOURCE="$PREPARED_SOURCE"
else
    download "https://codeload.github.com/$REPOSITORY/tar.gz/$REVISION" "$WORK_DIR/source.tar.gz"
    mkdir "$WORK_DIR/source"
    tar -xzf "$WORK_DIR/source.tar.gz" --strip-components=1 --no-same-owner --no-same-permissions -C "$WORK_DIR/source"
    SOURCE="$WORK_DIR/source"
fi
PACKAGE_PROFILE="packaging/ubuntu-${OS_PROFILE#ubuntu:}.packages"
[[ -f "$SOURCE/$PACKAGE_PROFILE" ]] || die "Selected commit does not support $OS_PROFILE (missing $PACKAGE_PROFILE)."
for file in src/converter/control/app.py frontend/web/login.html packaging/systemd/ip-media-tool.service \
    packaging/systemd/ip-media-tool-runtime.service packaging/systemd/ip-media-tool-update.path \
    packaging/systemd/ip-media-tool-update.service packaging/systemd/ip-media-tool-update.tmpfiles.conf \
    packaging/logrotate/ip-media-tool tools/install/ip-media-tool-admin.sh tools/install/ip-media-tool-update.sh tools/install/ip-media-tool-gstreamer.sh; do
    [[ -f "$SOURCE/$file" ]] || die "Selected commit does not contain $file. Use a commit/channel with the web application."
done
PREREQUISITE_STATUS=0
# The web control plane can be installed independently of NDI and optional media hardware.
IP_MEDIA_TOOL_REPOSITORY="$REPOSITORY" bash "$SOURCE/tools/install/install-components.sh" --yes --base-only || PREREQUISITE_STATUS=$?
case "$PREREQUISITE_STATUS" in
    0|2) ;;
    *) die 'System dependency installation failed; active application unchanged.' ;;
esac
for package in python3-fastapi python3-uvicorn python3-argon2 python3-jsonschema; do
    [[ "$(dpkg-query -W -f='${Status}' "$package" 2>/dev/null || true)" == 'install ok installed' ]] || die "Web dependency missing: $package"
done
install_command() {
    local temporary
    temporary=$(mktemp /usr/local/sbin/.ip-media-tool-command.XXXXXXXX)
    if ! install -m 0755 "$1" "$temporary" || ! mv -f -- "$temporary" "$2"; then
        rm -f -- "$temporary"
        die "Cannot install $2"
    fi
}
install -d -m 0755 /usr/local/sbin
if ((BASE_ONLY)); then
    install_command "$SOURCE/tools/install/ip-media-tool-update.sh" /usr/local/sbin/ip-media-tool-update
    if [[ "$OS_PROFILE" == ubuntu:26.04 ]]; then
        install_command "$SOURCE/tools/install/ip-media-tool-gstreamer.sh" /usr/local/sbin/ip-media-tool-gstreamer
    fi
    printf 'Base dependency preparation complete. Web application was not installed.\n'
    exit "$PREREQUISITE_STATUS"
fi
if ! id ip-media-tool >/dev/null 2>&1; then
    useradd --system --user-group --home-dir /var/lib/ip-media-tool --no-create-home --shell /usr/sbin/nologin ip-media-tool
fi
[[ "$(id -u ip-media-tool)" != 0 ]] || die 'Service user must not be root.'
[[ ! -L "$RELEASE_ROOT" ]] || die 'Release storage must be a real directory.'
install -d -m 0755 "$RELEASE_ROOT" /var/lib/ip-media-tool /etc/ip-media-tool
[[ "$(readlink -e -- "$RELEASE_ROOT")" == "$RELEASE_ROOT" && "$(stat -c '%u' -- "$RELEASE_ROOT")" == 0 ]] ||
    die 'Release storage must be owned by root at /opt/ip-media-tool/releases.'
install -d -m 0700 -o ip-media-tool -g ip-media-tool /var/lib/ip-media-tool/security
install -d -m 0700 -o ip-media-tool -g ip-media-tool /var/lib/ip-media-tool/hardware
install -d -m 0700 -o ip-media-tool -g ip-media-tool /etc/ip-media-tool/nodes
install -d -m 0750 -o root -g ip-media-tool "$LOG_DIR"
getent group "$LOG_GROUP" >/dev/null || groupadd --system -- "$LOG_GROUP"
setfacl -m "g:$LOG_GROUP:rx" -- "$LOG_DIR"
for log_subdir in nodes audit; do
    [[ ! -L "$LOG_DIR/$log_subdir" ]] || die 'Application log subdirectory must not be a symlink.'
    install -d -m 0700 -o ip-media-tool -g ip-media-tool "$LOG_DIR/$log_subdir"
    setfacl -m "g:$LOG_GROUP:rx,d:g:$LOG_GROUP:rx" -- "$LOG_DIR/$log_subdir"
done
for service_log in runtime.log web.log; do
    [[ ! -L "$LOG_DIR/$service_log" ]] || die 'Service log must not be a symlink.'
    if [[ ! -e "$LOG_DIR/$service_log" ]]; then
        install -m 0660 -o root -g ip-media-tool /dev/null "$LOG_DIR/$service_log"
    fi
    [[ -f "$LOG_DIR/$service_log" ]] || die 'Service log must be a regular file.'
done
find -P "$LOG_DIR" -maxdepth 1 -type f -exec setfacl -m "g:$LOG_GROUP:r" -- {} +
# The caller's working directory can be a private home that the service user cannot enter.
(
    cd /
    runuser -u ip-media-tool -- find -P "$LOG_DIR/nodes" "$LOG_DIR/audit" -maxdepth 1 -type f \
        -exec setfacl -m "g:$LOG_GROUP:r" -- {} +
)
if [[ -n "${SUDO_USER:-}" && "${SUDO_USER}" != root && "${SUDO_USER}" != ip-media-tool &&
      "${SUDO_UID:-}" =~ ^[1-9][0-9]*$ ]]; then
    operator_uid=$(id -u -- "$SUDO_USER" 2>/dev/null) || operator_uid=
    if [[ "$operator_uid" == "$SUDO_UID" && " $(id -nG -- "$SUDO_USER") " != *" $LOG_GROUP "* ]]; then
        usermod -a -G "$LOG_GROUP" -- "$SUDO_USER" ||
            printf 'WARNING: could not grant log access to %s. Check group %s.\n' "$SUDO_USER" "$LOG_GROUP" >&2
    fi
fi
# Supplementary device access without creating absent groups or changing driver/device permissions.
for device_group in video render; do
    if getent group "$device_group" >/dev/null; then usermod -a -G "$device_group" ip-media-tool; fi
done
if [[ ! -e /etc/ip-media-tool/environment ]]; then
    cat > /etc/ip-media-tool/environment <<'ENVIRONMENT'
IP_MEDIA_TOOL_BIND=0.0.0.0
IP_MEDIA_TOOL_PORT=8080
IP_MEDIA_TOOL_SECURITY_DIR=/var/lib/ip-media-tool/security
IP_MEDIA_TOOL_COOKIE_SECURE=false
ENVIRONMENT
    chown root:ip-media-tool /etc/ip-media-tool/environment
    chmod 0640 /etc/ip-media-tool/environment
fi
RELEASE_DIR="$RELEASE_ROOT/$REVISION"
[[ ! -L "$RELEASE_DIR" ]] || die 'Selected release directory must not be a symlink.'
if [[ ! -d "$RELEASE_DIR" ]]; then
    STAGING=$(mktemp -d "$RELEASE_ROOT/.staging.XXXXXXXX")
    cp -a -- "$SOURCE/." "$STAGING/"
    if [[ "$(dpkg --print-architecture)" == amd64 && -f "$STAGING/packaging/gstreamer/linux-amd64/libgstndi.so" ]]; then
        install -d -m 0755 "$STAGING/lib"
        if [[ "$OS_PROFILE" == ubuntu:24.04 ]]; then
            ln -s -- ../packaging/gstreamer/linux-amd64 "$STAGING/lib/gstreamer-1.0"
        fi
        install_ndi_runtime "$STAGING/lib/ndi"
    fi
    chmod -R u=rwX,go=rX "$STAGING"
    mv -T -- "$STAGING" "$RELEASE_DIR"
    CREATED_RELEASE=$RELEASE_DIR STAGING=
fi
NDI_PLUGIN_DIR="$RELEASE_DIR/lib/gstreamer-1.0"
NDI_PLUGIN_CHECKSUMS="$RELEASE_DIR/packaging/gstreamer/linux-amd64/SHA256SUMS"
NDI_MANAGE_SYSTEM=0
NDI_INSPECT=(gst-inspect-1.0)
printf '%s\n' "$NDI_RUNTIME_DIR" > "$WORK_DIR/ndi-linker.conf"
if [[ "$OS_PROFILE" == ubuntu:26.04 ]]; then
    MANAGED_FILES+=(/usr/local/sbin/ip-media-tool-gstreamer)
    GST_PREFIX=$(bash "$RELEASE_DIR/tools/install/ip-media-tool-gstreamer.sh" primary-path)
    NDI_PLUGIN_DIR="$GST_PREFIX/lib/gstreamer-1.0"
    NDI_INSPECT=(bash "$RELEASE_DIR/tools/install/ip-media-tool-gstreamer.sh" primary gst-inspect-1.0)
    if [[ "$(dpkg --print-architecture)" == amd64 && ! -f "$NDI_PLUGIN_DIR/libgstndi.so" ]]; then
        die 'The installed GStreamer package is missing the bundled NDI plugin.'
    fi
elif [[ -f "$NDI_PLUGIN_DIR/libgstndi.so" ]]; then
    [[ -d "${NDI_SYSTEM_PLUGIN%/*}" ]] || die 'The Ubuntu GStreamer plugin directory is missing.'
    if [[ -e "$NDI_SYSTEM_PLUGIN" || -L "$NDI_SYSTEM_PLUGIN" ]]; then
        [[ "$(readlink -- "$NDI_SYSTEM_PLUGIN")" == "$NDI_PLUGIN_TARGET" ]] ||
            die "An unmanaged plugin already exists at $NDI_SYSTEM_PLUGIN."
    fi
    if [[ -e "$NDI_LINKER_CONFIG" || -L "$NDI_LINKER_CONFIG" ]]; then
        [[ -f "$NDI_LINKER_CONFIG" && ! -L "$NDI_LINKER_CONFIG" ]] &&
            cmp -s -- "$WORK_DIR/ndi-linker.conf" "$NDI_LINKER_CONFIG" ||
            die "An unmanaged linker configuration already exists at $NDI_LINKER_CONFIG."
    fi
    NDI_MANAGE_SYSTEM=1
elif [[ "$(readlink -- "$NDI_SYSTEM_PLUGIN" 2>/dev/null || true)" == "$NDI_PLUGIN_TARGET" &&
        -f "$NDI_LINKER_CONFIG" && ! -L "$NDI_LINKER_CONFIG" ]] &&
     cmp -s -- "$WORK_DIR/ndi-linker.conf" "$NDI_LINKER_CONFIG"; then
    NDI_MANAGE_SYSTEM=1
fi
if [[ -f "$NDI_PLUGIN_DIR/libgstndi.so" ]]; then
    (cd "$NDI_PLUGIN_DIR" && sha256sum --check --strict "$NDI_PLUGIN_CHECKSUMS") ||
        die 'The bundled NDI plugin failed its checksum check.'
    NDI_VERIFY_DIR=$(mktemp -d /tmp/ip-media-tool-ndi-verify.XXXXXXXX)
    chown ip-media-tool:ip-media-tool "$NDI_VERIFY_DIR"
    (
        cd /
        runuser -u ip-media-tool -- timeout 15s /usr/bin/python3 -c \
            'import ctypes, sys; runtime = ctypes.CDLL(sys.argv[1]); runtime.NDIlib_version.restype = ctypes.c_char_p; print(runtime.NDIlib_version().decode())' \
            "$RELEASE_DIR/lib/ndi/libndi.so.6" || exit 1
        runuser -u ip-media-tool -- env GST_REGISTRY="$NDI_VERIFY_DIR/registry.bin" \
            IP_MEDIA_TOOL_GST_REGISTRY="$NDI_VERIFY_DIR/registry.bin" \
            GST_PLUGIN_PATH_1_0="$NDI_PLUGIN_DIR" NDI_RUNTIME_DIR_V6="$RELEASE_DIR/lib/ndi" \
            timeout 30s "${NDI_INSPECT[@]}" "$NDI_PLUGIN_DIR/libgstndi.so" || exit 1
        if [[ "$OS_PROFILE" == ubuntu:26.04 ]]; then
            for factory in ndisrc ndisrcdemux ndisinkcombiner ndisink; do
                runuser -u ip-media-tool -- env IP_MEDIA_TOOL_GST_REGISTRY="$NDI_VERIFY_DIR/registry.bin" \
                    NDI_RUNTIME_DIR_V6="$RELEASE_DIR/lib/ndi" \
                    timeout 30s "${NDI_INSPECT[@]}" --exists "$factory" || exit 1
            done
        fi
    ) || die 'Could not load the NDI runtime or GStreamer plugin; active application unchanged.'
fi
if ((NDI_MANAGE_SYSTEM)); then MANAGED_FILES+=("$NDI_SYSTEM_PLUGIN" "$NDI_LINKER_CONFIG"); fi
if [[ -L "$CURRENT" ]]; then
    OLD_LINK=$(readlink -- "$CURRENT")
elif [[ -e "$CURRENT" ]]; then
    die "Expected a release symlink at $CURRENT."
fi
for unit in "${APPLICATION_UNITS[@]}"; do
    if systemctl is-active --quiet "$unit"; then ACTIVE_UNITS+=("$unit"); fi
done
if systemctl is-active --quiet "$UPDATE_WATCHER"; then UPDATE_WATCHER_ACTIVE=1; fi
if ((${#ACTIVE_UNITS[@]} && ! RESTART_RUNNING)); then
    die 'Application services are active. Use ip-media-tool-update to stop and restore them.'
fi
mkdir "$WORK_DIR/previous"
for path in "${MANAGED_FILES[@]}"; do
    if [[ -e "$path" || -L "$path" ]]; then
        saved="$WORK_DIR/previous$path"
        mkdir -p -- "${saved%/*}"
        cp -aT -- "$path" "$saved"
    fi
done
LINK_TEMP="/opt/ip-media-tool/.current.$$"
STATE_TEMP=$(mktemp /var/lib/ip-media-tool/.installed.XXXXXXXX)
printf '%s\n%s\n' "$REVISION" "$CHANNEL" > "$STATE_TEMP"
chmod 0644 "$STATE_TEMP"
ROLLBACK=1
# Stop the web API before runtime so it cannot submit new worker commands during activation.
for ((index=${#ACTIVE_UNITS[@]}-1; index>=0; index--)); do
    printf 'Stopping %s\n' "${ACTIVE_UNITS[index]}"
    systemctl stop "${ACTIVE_UNITS[index]}" || die "Could not stop ${ACTIVE_UNITS[index]}."
done
FILES_CHANGED=1
install -m 0644 "$SOURCE/packaging/systemd/ip-media-tool.service" /etc/systemd/system/ip-media-tool.service
install -m 0644 "$SOURCE/packaging/systemd/ip-media-tool-runtime.service" /etc/systemd/system/ip-media-tool-runtime.service
install -m 0644 "$SOURCE/packaging/systemd/ip-media-tool-update.path" /etc/systemd/system/ip-media-tool-update.path
install -m 0644 "$SOURCE/packaging/systemd/ip-media-tool-update.service" /etc/systemd/system/ip-media-tool-update.service
install -m 0644 "$SOURCE/packaging/systemd/ip-media-tool-update.tmpfiles.conf" /etc/tmpfiles.d/ip-media-tool-update.conf
systemd-tmpfiles --create /etc/tmpfiles.d/ip-media-tool-update.conf
install -m 0644 "$SOURCE/packaging/logrotate/ip-media-tool" /etc/logrotate.d/ip-media-tool
install_command "$SOURCE/tools/install/ip-media-tool-admin.sh" /usr/local/sbin/ip-media-tool-admin
install_command "$SOURCE/tools/install/ip-media-tool-update.sh" /usr/local/sbin/ip-media-tool-update
if [[ "$OS_PROFILE" == ubuntu:26.04 ]]; then
    install_command "$SOURCE/tools/install/ip-media-tool-gstreamer.sh" /usr/local/sbin/ip-media-tool-gstreamer
fi
ln -s -- "$RELEASE_DIR" "$LINK_TEMP"
POINTER_SWITCHED=1
mv -Tf -- "$LINK_TEMP" "$CURRENT"
if ((NDI_MANAGE_SYSTEM)); then
    NDI_LINKER_CHANGED=1
    if [[ -f "$NDI_PLUGIN_DIR/libgstndi.so" ]]; then
        if [[ ! -L "$NDI_SYSTEM_PLUGIN" ]]; then ln -sT -- "$NDI_PLUGIN_TARGET" "$NDI_SYSTEM_PLUGIN"; fi
        if [[ ! -f "$NDI_LINKER_CONFIG" ]]; then
            install -m 0644 "$WORK_DIR/ndi-linker.conf" "$NDI_LINKER_CONFIG"
        fi
        ldconfig
        ldconfig -p | awk -v active="$NDI_RUNTIME_DIR/libndi.so.6" -v release="$RELEASE_DIR/lib/ndi/libndi.so.6" '
            $1 == "libndi.so.6" && ($NF == active || $NF == release) { found = 1 }
            END { exit !found }
        ' || die 'The system linker cache does not contain the installed NDI runtime.'
        (
            cd /
            unset GST_PLUGIN_PATH GST_PLUGIN_PATH_1_0 GST_PLUGIN_SYSTEM_PATH GST_PLUGIN_SYSTEM_PATH_1_0
            export GST_REGISTRY="$NDI_VERIFY_DIR/system-registry.bin"
            runuser -u ip-media-tool -- timeout 30s gst-inspect-1.0 ndi || exit 1
            for factory in ndisrc ndisrcdemux ndisinkcombiner ndisink; do
                runuser -u ip-media-tool -- timeout 10s gst-inspect-1.0 --exists "$factory" || exit 1
            done
        ) || die 'GStreamer cannot discover the NDI plugin through its system plugin path.'
    else
        rm -f -- "$NDI_SYSTEM_PLUGIN" "$NDI_LINKER_CONFIG"
        ldconfig
    fi
fi
systemctl daemon-reload
systemctl enable --now "$UPDATE_WATCHER" || die 'Could not enable manual web updates.'
for unit in "${ACTIVE_UNITS[@]}"; do
    printf 'Starting %s\n' "$unit"
    systemctl start "$unit" || die "Could not start $unit."
done
for unit in "${ACTIVE_UNITS[@]}"; do
    wait_for_service "$unit" || die "$unit did not become ready."
done
systemctl enable "${APPLICATION_UNITS[@]}" || die 'Could not enable application services at boot.'
mv -f -- "$STATE_TEMP" /var/lib/ip-media-tool/installed-revision
ROLLBACK=0 INSTALL_COMMITTED=1
if [[ -f "$NDI_PLUGIN_DIR/libgstndi.so" ]]; then
    printf 'NDI ready: GStreamer found all four elements and libndi.so.6 loaded.\n'
fi
prune_releases || printf 'WARNING: release cleanup skipped because current changed.\n' >&2
printf '\nIP Media Tool web application installed.\n'
printf '%s\n' 'First setup: ip-media-tool-admin bootstrap' \
    'Boot startup: ip-media-tool-runtime and ip-media-tool are enabled; start media nodes from the graph.' \
    'Start now: sudo systemctl start ip-media-tool-runtime ip-media-tool' \
    'Browser: http://SERVER-IP:8080' \
    'Logs: /opt/ip-media-tool/logs/' \
    'Updates: ip-media-tool-update (main by default; restores previously active services, without starting media routes)'
if ((PREREQUISITE_STATUS != 0)); then
    printf 'Media prerequisites have unresolved checks (%s); web installation completed independently.\n' "$PREREQUISITE_STATUS" >&2
fi
