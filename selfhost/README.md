# Self-host Studio · v0.2.0

[简体中文](README.zh-CN.md) · [Manual installation](../README.md#self-host)

Use the [v0.2.0](https://github.com/wanchurk/wanchurk-studio/releases/tag/v0.2.0) signed release or run one of the commands below. You need a private interactive terminal with curl, Docker Engine 28+ running Linux containers, and Docker Compose 2.24+. Use a local engine on the target machine, not a remote Docker context. The installer does not install Docker or change your firewall. It is not an upgrade tool.

Linux / macOS (amd64 or arm64)

```sh
curl -qfsS --proto =https https://wanchurk-studio.com/install.sh | sh
```

Windows PowerShell

```powershell
& ([scriptblock]::Create((irm https://wanchurk-studio.com/install.ps1 -MaximumRedirection 0)))
```

On Windows use an x64 terminal (PowerShell 5.1 or 7) and Docker Desktop in Linux container mode. Do not bypass execution policy. The first command trusts the official site over HTTPS. If you prefer not to execute a download directly, verify a local copy as described below.

1. Press Enter for a local installation at `http://127.0.0.1:8765`. Only that computer can open it. For a server, type your own lowercase DNS hostname (e.g. `studio.example.com`, without a scheme or port). Point DNS to that server first and make ports 80 and 443 available for Caddy. Never use the hosted site's domain. No database port is published.
2. Wait for version and signature verification, the container pull, database migration, and a challenge that confirms the address reaches this instance. A mismatched site stops setup before a code is issued. Open the displayed `/setup/` address on your own instance. Enter the private single-use code in that browser. It expires 20 minutes after issue, including the time spent filling the form. Never send the code to support.
3. Name your site and choose your first administrator email and password. Optionally save one developer application's credentials for the new organization, encrypted at rest. This does not confirm ownership of the email, contact the platform, authorize a social account or publish anything. Sign in separately, then review your own terms. Public registration and outbound mail are disabled by default.
4. Keep the private folder `~/.wanchurk-studio` (Windows: `$HOME\.wanchurk-studio`) and back up `compose.json`, the database, media and certificate volumes together. The JSON contains the database password and encryption material. Never commit it, attach it to issues, or print rendered Compose configuration. Configure your own SMTP before enabling mail. See [platform access, API and payments](../README.md#connections). The hosted site's credentials and checkout are not included.

The web and background services have separate temporary filesystems capped at 3 GiB each. Allow enough Docker memory for actual use, especially during parallel video uploads and transcoding.

Large multipart uploads are staged on disk in a private Docker volume, not in served media or the processing area. Keep enough free space for all pending files and their final copies. Normal requests remove temporary files on close. After an interrupted container, check free space before retrying; never remove the database or media volumes.

## Verification

The installers pin a release version and verify the downloaded Cosign executable's SHA-256 before use. They check a signed manifest against the dedicated main-branch workflow, GitHub OIDC issuer and source revision. The same identity must sign the exact GHCR digest with matching version and revision. No mutable tag or unverified fallback is run. PostgreSQL and Caddy are pinned to digests in the signed application image. **The short command does not independently authenticate the bootstrap itself.** For independent verification, get `install.sh` and its matching bundle from the reviewed release and use your own trusted Cosign installation before running `sh install.sh`:

```sh
cosign verify-blob --bundle install.sh.sigstore.json --certificate-identity https://github.com/wanchurk/wanchurk-studio/.github/workflows/selfhost.yml@refs/heads/main --certificate-oidc-issuer https://token.actions.githubusercontent.com install.sh
```

For PowerShell substitute `install.ps1` in both filenames, then run the verified file locally. Compare the release version and commit to the intended tag; add `--certificate-github-workflow-sha` with the full reviewed commit to pin it. Stop on any mismatch.

## Recovery, not reinstallation

The installer stops if the folder already exists. If verification fails, fix network access or wait for a valid release; do not turn off verification. After a startup interruption, check your Docker context and confirm that this is the installer-created directory, not another instance. If `compose.json` is intact, change into the private folder and run each command separately, stopping at any error. Use a shell without Compose overrides. This applies only to a fresh installer-created instance without an administrator. A successful reissue invalidates earlier codes and unfinished sessions.

```sh
docker compose --env-file empty.env -f compose.json config -q
docker compose --env-file empty.env -f compose.json up --no-build -d --wait --wait-timeout 240
docker compose --env-file empty.env -f compose.json exec app python manage.py migrate --check
```

In that same private folder run the entire block for your shell. It verifies the configured address against this installation. An ordinary health check is not sufficient. If it fails, check DNS, TLS and ports before retrying.

Linux / macOS

```sh
(
  set +x; set -eu; umask 077
  dc() { docker compose --env-file empty.env -f compose.json exec -T app "$@"; }
  origin=$(dc printenv APP_URL </dev/null)
  case "$origin" in http://127.0.0.1:8765) protocol='=http';; https://*) protocol='=https';; *) exit 1;; esac
  reply=$(mktemp ./studio-reply.XXXXXXXX)
  trap 'rm -f -- "$reply"' EXIT
  challenge=$(dc python manage.py selfhost_code --challenge </dev/null)
  case "$challenge" in *[!0-9a-f]*) exit 1;; esac
  [ "${#challenge}" = 64 ] || exit 1
  http_status=$(curl -q --noproxy '*' --proto "$protocol" --max-filesize 64 --max-time 15 -fsS \
    -H "X-Studio-Challenge: $challenge" -o "$reply" -w '%{http_code}' "$origin/setup/instance/") || exit 1
  [ "$http_status" = 200 ] && [ "$(wc -c < "$reply")" -eq 64 ] || exit 1
  dc python manage.py selfhost_code --issue < "$reply" > /dev/tty
)
```

Windows PowerShell

```powershell
& {
  $ErrorActionPreference = 'Stop'
  $dc = @('compose','--env-file','empty.env','-f','compose.json','exec','-T','app')
  $origin = docker @dc printenv APP_URL
  if ($LASTEXITCODE -ne 0 -or $origin -isnot [string]) { throw 'Origin unavailable.' }
  if ($origin -ceq 'http://127.0.0.1:8765') { $protocol = '=http' }
  elseif ($origin -cmatch '\Ahttps://[a-z0-9.-]+\z') { $protocol = '=https' }
  else { throw 'Invalid origin.' }
  $challenge = docker @dc python manage.py selfhost_code --challenge
  if ($LASTEXITCODE -ne 0 -or $challenge -isnot [string] -or $challenge -cnotmatch '\A[0-9a-f]{64}\z') { throw 'Setup unavailable.' }
  $reply = Join-Path (Get-Location).Path ([guid]::NewGuid().ToString('N'))
  try {
    $status = curl.exe -q --noproxy '*' --proto $protocol --max-filesize 64 --max-time 15 -fsS `
      -H "X-Studio-Challenge: $challenge" -o $reply -w '%{http_code}' "$origin/setup/instance/"
    if ($LASTEXITCODE -ne 0 -or $status -isnot [string] -or $status -cne '200') { throw 'Origin unavailable.' }
    if ((Get-Item -LiteralPath $reply).Length -ne 64) { throw 'Incomplete reply.' }
    $answer = [Text.Encoding]::ASCII.GetString([IO.File]::ReadAllBytes($reply))
    if ($answer -cnotmatch '\A[0-9a-f]{64}\z') { throw 'Invalid reply.' }
    $answer | docker @dc python manage.py selfhost_code --issue | Out-Host
    if ($LASTEXITCODE -ne 0) { throw 'Origin check failed.' }
  } finally { if ([IO.File]::Exists($reply)) { [IO.File]::Delete($reply) } }
}
```

After setup, `/setup/` returns 404 and new codes are refused. Use your normal login. If the plan is missing or damaged, restore the matching private backup. Never generate new secrets against existing volumes. There is no automatic update, deletion or data migration from a previous installation.
