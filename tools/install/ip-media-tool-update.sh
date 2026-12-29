#!/usr/bin/env bash
# Public main-channel updater; the Windows developer controls push, the operator controls execution.
set -Eeuo pipefail
export LC_ALL=C
REPOSITORY=${IP_MEDIA_TOOL_REPOSITORY:-alexbootch/IP_Media_tool}
CHANNEL=main
REQUESTED_TAG=
MODE=update
BASE_ONLY=0
SKIP_CURRENT=0
WORK_DIR=
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
cleanup() { if [[ -n "$WORK_DIR" && -d "$WORK_DIR" ]]; then rm -rf -- "$WORK_DIR"; fi; }
trap cleanup EXIT
while (($#)); do
    case "$1" in
        --check) MODE=check; shift ;;
        --channel) (($# >= 2)) || die '--channel requires main or stable.'; CHANNEL=$2; shift 2 ;;
        --version) (($# >= 2)) || die '--version requires a tag.'; REQUESTED_TAG=$2; CHANNEL=stable; shift 2 ;;
        --base-only) BASE_ONLY=1; shift ;;
        --skip-current) SKIP_CURRENT=1; shift ;;
        --help|-h)
            printf '%s\n' 'ip-media-tool-update [--check] [--channel main|stable] [--version vX.Y.Z] [--base-only] [--skip-current]' \
                'Supported OS: Ubuntu 24.04 LTS and Ubuntu 26.04 LTS.' \
                'Default: current main commit. No Git login or release publication required.' \
                'Application updates stop and restore active services. Running media routes will stop.'
            exit 0 ;;
        *) die "Unknown argument: $1" ;;
    esac
done
if [[ -n "$REQUESTED_TAG" ]]; then CHANNEL=stable; fi
[[ "$(uname -s)" == Linux && -r /etc/os-release ]] || die 'Run on the Ubuntu server.'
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
if [[ "$MODE" == update ]] && ((EUID != 0)); then
    ARGS=(--channel "$CHANNEL")
    if [[ -n "$REQUESTED_TAG" ]]; then ARGS+=(--version "$REQUESTED_TAG"); fi
    if ((BASE_ONLY)); then ARGS+=(--base-only); fi
    if ((SKIP_CURRENT)); then ARGS+=(--skip-current); fi
    exec sudo -- /usr/local/sbin/ip-media-tool-update "${ARGS[@]}"
fi
if [[ "$MODE" == update && -d /opt/ip-media-tool/logs && ! -L /opt/ip-media-tool/logs ]]; then
    [[ ! -L /opt/ip-media-tool/logs/update.log ]] || die 'Update log must not be a symlink.'
    if [[ ! -e /opt/ip-media-tool/logs/update.log ]]; then
        install -m 0600 /dev/null /opt/ip-media-tool/logs/update.log
    fi
    [[ -f /opt/ip-media-tool/logs/update.log ]] || die 'Update log must be a regular file.'
    if command -v setfacl >/dev/null && getent group ip-media-tool-logs >/dev/null; then
        setfacl -m g:ip-media-tool-logs:r -- /opt/ip-media-tool/logs/update.log
    fi
    exec > >(tee -a /opt/ip-media-tool/logs/update.log) 2>&1
    printf '\nUpdate started at %s\n' "$(date -Is)"
fi
[[ -x /usr/bin/git ]] || die 'Git is missing. Run the current public Linux installer once to migrate.'
command -v /usr/bin/python3 >/dev/null || die 'System Python is missing. Rerun the public installer.'
WORK_DIR=$(mktemp -d /tmp/ip-media-tool-update.XXXXXXXX)
download() {
    curl --fail --location --silent --show-error --proto '=https' --proto-redir '=https' \
        --tlsv1.2 --retry 3 --connect-timeout 15 --max-time 300 "$1" -o "$2"
}
INSTALLED=none
if [[ -r /var/lib/ip-media-tool/installed-revision ]]; then read -r INSTALLED < /var/lib/ip-media-tool/installed-revision; fi
SELECTOR=/opt/ip-media-tool/current/Linux/src/converter/control/linux_updates.py
SELECT_ARGS=("$REPOSITORY")
REF=refs/heads/main
if [[ "$CHANNEL" == stable ]]; then
    if [[ -z "$REQUESTED_TAG" ]]; then
        command -v curl >/dev/null || die 'curl is missing. Rerun the public installer.'
        RELEASE_URL=$(curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
            --connect-timeout 15 --max-time 60 --output /dev/null --write-out '%{url_effective}' \
            "https://github.com/$REPOSITORY/releases/latest") || die 'Could not resolve the latest stable release.'
        [[ "${RELEASE_URL,,}" == "https://github.com/${REPOSITORY,,}/releases/tag/"* ]] || die 'No stable release tag returned.'
        REQUESTED_TAG=${RELEASE_URL##*/}
    fi
    [[ "$REQUESTED_TAG" =~ ^v[0-9]+\.[0-9]+\.[0-9]+([.-][A-Za-z0-9.-]+)?$ ]] || die 'Invalid stable release tag.'
    REF="refs/tags/$REQUESTED_TAG"
    SELECT_ARGS+=(--tag "$REQUESTED_TAG")
fi
if [[ -f "$SELECTOR" ]]; then
    if [[ "$CHANNEL" == main && "$BASE_ONLY" == 0 ]]; then SELECT_ARGS+=("$INSTALLED"); fi
    REVISION=$(/usr/bin/python3 -I -B "$SELECTOR" "${SELECT_ARGS[@]}") ||
        die 'Failed to determine the Linux revision over Git HTTPS.'
elif [[ "$INSTALLED" == none || "$CHANNEL" == stable || "$BASE_ONLY" == 1 ]]; then
    REFS=$(GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_TERMINAL_PROMPT=0 GIT_ALLOW_PROTOCOL=https \
        timeout 20s /usr/bin/git -C "$WORK_DIR" -c http.followRedirects=false ls-remote --exit-code -- \
        "https://github.com/$REPOSITORY.git" "$REF" "$REF^{}") || die 'Could not resolve the requested revision over Git HTTPS.'
    REVISION=$(awk -v ref="$REF" '$2 == ref {sha=$1} $2 == ref "^{}" {peeled=$1} END {print peeled ? peeled : sha}' <<<"$REFS")
else
    die 'Linux Git update selector is missing. Run the current public Linux installer once to migrate.'
fi
if [[ "$REVISION" == none ]]; then
    printf 'OS: %s\nInstalled: %s\nNo Linux update available on main.\n' "$OS_PROFILE" "$INSTALLED"
    exit 0
fi
[[ "$REVISION" =~ ^[0-9a-f]{40}$ ]] || die 'Invalid commit SHA returned by GitHub.'
printf 'OS: %s\nInstalled: %s\nAvailable %s: %s\n' "$OS_PROFILE" "$INSTALLED" "$CHANNEL" "$REVISION"
if [[ "$MODE" == check ]]; then exit 0; fi
if ((SKIP_CURRENT && !BASE_ONLY)) && [[ "$INSTALLED" == "$REVISION" ]]; then
    printf '%s\n' 'The requested revision is already installed.'
    exit 0
fi
APPLY=/opt/ip-media-tool/current/Linux/src/converter/control/linux_apply_update.py
if [[ "$CHANNEL" == main && "$BASE_ONLY" == 0 && "$INSTALLED" != none && -f "$APPLY" ]]; then
    /usr/bin/python3 -I -B "$APPLY" "$REPOSITORY" "$REVISION" "${OS_PROFILE#ubuntu:}" --expected "$INSTALLED"
    exit 0
fi
command -v curl >/dev/null || die 'curl is missing. Rerun the public installer.'
download "https://raw.githubusercontent.com/$REPOSITORY/$REVISION/install.sh" "$WORK_DIR/install.sh"
ARGS=(--channel "$CHANNEL" --revision "$REVISION" --restart-running)
if [[ -n "$REQUESTED_TAG" ]]; then ARGS+=(--version "$REQUESTED_TAG"); fi
if ((BASE_ONLY)); then ARGS+=(--base-only); fi
bash "$WORK_DIR/install.sh" "${ARGS[@]}"
