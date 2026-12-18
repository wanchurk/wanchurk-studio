#!/bin/sh
# HTTPS bootstrap for a fresh Studio instance. All release data is untrusted until verified.
# Run as one unit: a truncated download must not start the installer.
studio_install() (
    set +x
    set -eu
    umask 077
    export LC_ALL=C
    die() { printf '%s\n' "Studio: $*" >&2; exit 1; }
    fetch() {
        curl -q -fsSL --proto '=https' --proto-redir '=https' --max-redirs 5 --connect-timeout 20 --max-time 480 --retry 2 -o "$2" "$1" || die 'Download failed. No release fallback.'
    }
    sha() {
        if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | awk '{print $1}'
        else shasum -a 256 "$1" | awk '{print $1}'; fi
    }
    version='v0.2.0'
    identity='https://github.com/wanchurk/wanchurk-studio/.github/workflows/selfhost.yml@refs/heads/main'
    issuer='https://token.actions.githubusercontent.com'
    release="https://github.com/wanchurk/wanchurk-studio/releases/download/$version"
    image_base='ghcr.io/wanchurk/wanchurk-studio'
    [ "${1:-}" != '--version' ] || { printf '%s\n' "$version"; exit 0; }
    [ "$#" -le 1 ] || die 'Enter either local or a DNS hostname.'
    case ${HOME:-} in /*) ;; *) die 'A private home directory is required.' ;; esac
    dest=$HOME/.wanchurk-studio
    if [ -e "$dest" ] || [ -L "$dest" ]; then die "Already exists: $dest. Nothing changed. See recovery instructions."; fi
    for tool in curl docker awk grep cmp mktemp wc; do command -v "$tool" >/dev/null || die "Missing $tool"; done
    command -v sha256sum >/dev/null || command -v shasum >/dev/null || die 'A SHA-256 utility is required.'
    unset COMPOSE_PROJECT_NAME COMPOSE_FILE COMPOSE_ENV_FILES COMPOSE_PROFILES COMPOSE_PATH_SEPARATOR
    export COMPOSE_DISABLE_ENV_FILE=1
    cd "$HOME" || exit 1
    case "${DOCKER_HOST:-}" in ''|unix://*) ;; *) die 'Select a local Docker engine.' ;; esac
    case "$(docker context inspect --format '{{.Endpoints.docker.Host}}')" in unix://*) ;; *) die 'Choose a local Docker context.' ;; esac
    docker version --format '{{.Server.Os}} {{.Server.Version}}' | awk '$1=="linux" && int($2)>=28 {ok=1} END{exit !ok}' || die 'Start Docker Engine 28+ with Linux containers.'
    docker compose version --short | awk -F. '{sub(/^v/, "", $1); if($1+0>2 || ($1+0==2 && $2+0>=24)) ok=1} END{exit !ok}' || die 'Install Docker Compose 2.24+.'
    case $(uname -s)-$(uname -m) in
        Darwin-arm64) asset=cosign-darwin-arm64; expected=b631fe3891235e5359c0564b789b958862b36cb16ef476954caac7e57c150522 ;;
        Darwin-x86_64) asset=cosign-darwin-amd64; expected=95e7b4de8ede9874d7e3550e80ba792341490fa6ad33b8dd704dec9fa86943b6 ;;
        Linux-aarch64|Linux-arm64) asset=cosign-linux-arm64; expected=c84ae4e7cf6e53144927a255cc74f160d737d916332d2e78eec681ec33b90977 ;;
        Linux-x86_64) asset=cosign-linux-amd64; expected=51c91de4d1a42872db0067b48518175e8cb08f6c1d53c21bdc8cb1c552f53afe ;;
        *) die 'Supported hosts: macOS and Linux on amd64 or arm64.' ;;
    esac
    if [ "$#" = 0 ]; then
        printf '%s' 'Local [Enter] or public hostname (DNS and ports 80/443 required): ' >/dev/tty
        IFS= read -r target </dev/tty || die 'An interactive terminal is required.'
        target=${target:-local}
    else target=$1; fi
    if [ "$target" = local ]; then origin=http://127.0.0.1:8765
    else
        case $target in ''|*[!a-z0-9.-]*) die 'Enter a lowercase hostname without scheme or path.' ;; esac
        [ "${#target}" -le 100 ] || die 'Hostname is too long.'
        printf '%s\n' "$target" | grep -Eq '^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$' || die 'Invalid DNS hostname.'
        origin="https://$target"
    fi
    work=$(mktemp -d "$HOME/.studio-fetch.XXXXXXXX") || exit 1
    trap 'rm -f -- "$work/cosign" "$work/release.txt" "$work/release.sigstore.json" "$work/canonical" "$work/reply"; rmdir -- "$work"' EXIT
    trap 'exit 1' HUP INT TERM
    cd "$work" || exit 1
    printf 'Verifying Studio %s ...\n' "$version"
    fetch "$release/release.txt" release.txt
    fetch "$release/release.sigstore.json" release.sigstore.json
    IFS=' ' read -r tag revision digest extra <release.txt || die 'Incomplete manifest.'
    [ "$tag" = "$version" ] && [ -z "$extra" ] || die 'Unexpected version.'
    printf '%s\n' "$revision" | grep -Eq '^[0-9a-f]{40}$' || die 'Invalid revision.'
    printf '%s\n' "$digest" | grep -Eq '^sha256:[0-9a-f]{64}$' || die 'Invalid digest.'
    printf '%s %s %s\n' "$version" "$revision" "$digest" >canonical
    cmp -s canonical release.txt || die 'Invalid release manifest.'
    fetch "https://github.com/sigstore/cosign/releases/download/v3.1.7/$asset" cosign
    [ "$(sha cosign)" = "$expected" ] || die 'Cosign checksum mismatch.'
    chmod 700 cosign
    verify() {
        cmd=$1; shift
        "$work/cosign" "$cmd" --certificate-identity "$identity" --certificate-oidc-issuer "$issuer" \
            --certificate-github-workflow-sha "$revision" "$@" >/dev/null || die 'Release verification failed.'
    }
    verify verify-blob --bundle release.sigstore.json release.txt
    image="$image_base@$digest"
    verify verify -a "version=$version" -a "revision=$revision" "$image"
    docker pull "$image" || die 'Unable to pull the verified image.'
    mkdir -m 700 "$dest" || die 'Installation folder exists.'
    cd "$dest" || exit 1
    : > empty.env
    compose() { docker compose --env-file empty.env -f compose.json "$@"; }
    docker run --rm --log-driver=none --pull never --network none --read-only --cap-drop ALL --security-opt no-new-privileges:true \
        "$image" python -I /app/selfhost/plan.py "$image" "$target" > compose.new || die 'Could not create the private plan.'
    mv compose.new compose.json
    compose config -q || die 'Invalid plan. Keep the folder private.'
    compose up --no-build -d --wait --wait-timeout 240 || die "Startup failed. Preserve $dest and see the recovery instructions."
    compose exec -T app python manage.py migrate --check || die 'Migration check failed.'
    printf '%s\n' 'Lost or expired code? Open Recovery for this release:' \
        "https://github.com/wanchurk/wanchurk-studio/blob/$version/selfhost/README.md" \
        "https://github.com/wanchurk/wanchurk-studio/blob/$version/selfhost/README.zh-CN.md" >/dev/tty
    challenge=$(compose exec -T app python manage.py selfhost_code --challenge </dev/null) || die 'Setup is closed or unavailable.'
    case "$challenge" in *[!0-9a-f]*) die 'Invalid installation challenge.' ;; esac
    [ "${#challenge}" -eq 64 ] || die 'Invalid installation challenge.'
    protocol='=https'
    if [ "$target" = local ]; then protocol='=http'; fi
    http_status=$(curl -q --noproxy '*' --proto "$protocol" --max-filesize 64 --max-time 15 --retry 4 --retry-all-errors \
        -fsS -H "X-Studio-Challenge: $challenge" -o "$work/reply" -w '%{http_code}' "$origin/setup/instance/") || die 'Origin verification failed. Check DNS and TLS.'
    [ "$http_status" = 200 ] && [ "$(wc -c < "$work/reply")" -eq 64 ] || die 'Incomplete or unexpected origin reply.'
    code=$(compose exec -T app python manage.py selfhost_code --issue < "$work/reply") || die 'Instance mismatch or setup is closed. Do not enter a setup code.'
    [ "${#code}" -eq 32 ] || die 'Unexpected setup response.'
    printf '\nStudio %s: %s/setup/\nPrivate files: %s\nOne-time setup code (20 min, do not share):\n%s\n' "$version" "$origin" "$dest" "$code" >/dev/tty
    unset code
)
studio_install "$@"
