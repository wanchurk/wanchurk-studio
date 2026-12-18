# Fresh installation only. PowerShell 5.1 / 7, x64 Windows with Linux containers.
[CmdletBinding()]
param([string]$Target, [switch]$Version)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$tag = 'v0.2.0'
if ($Version) { Write-Output $tag; return }
if ($PSVersionTable.PSVersion -lt [version]'5.1') { throw 'PowerShell 5.1 or newer is required.' }
$win = [Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT
$destination = Join-Path $HOME '.wanchurk-studio'
if (Test-Path -LiteralPath $destination) { throw 'Studio folder exists. Nothing changed. See recovery instructions.' }
if ($env:COMPOSE_PROJECT_NAME -or $env:COMPOSE_FILE -or $env:COMPOSE_ENV_FILES -or $env:COMPOSE_PROFILES) {
    throw 'Open a terminal without Compose overrides.'
}
$docker = (Get-Command docker -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
$curl = (Get-Command $(if ($win) {'curl.exe'} else {'curl'}) -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
function Invoke-Docker {
    & $docker @args
    if ($LASTEXITCODE -ne 0) { throw 'Docker command failed. Keep the installation folder private.' }
}
function Save-Download([string]$Url, [string]$Path) {
    & $curl -q -fsSL --proto '=https' --proto-redir '=https' --max-redirs 5 --connect-timeout 20 --max-time 480 --retry 2 -o $Path $Url
    if ($LASTEXITCODE -ne 0) { throw 'Download failed. No release fallback.' }
}
function New-SecureFolder([string]$Path) {
    $dir = New-Item -Path $Path -ItemType Directory -ErrorAction Stop
    if ($win) {
        $me = [Security.Principal.WindowsIdentity]::GetCurrent().User
        $acl = New-Object System.Security.AccessControl.DirectorySecurity
        $acl.SetAccessRuleProtection($true, $false)
        $acl.SetOwner($me)
        $rule = [Security.AccessControl.FileSystemAccessRule]::new($me, 'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow')
        $acl.AddAccessRule($rule)
        Set-Acl -LiteralPath $dir.FullName -AclObject $acl
        $saved = Get-Acl -LiteralPath $dir.FullName
        if (!$saved.AreAccessRulesProtected -or $saved.GetOwner([Security.Principal.SecurityIdentifier]) -ne $me) { throw 'Could not restrict the installation directory.' }
    } else {
        & /bin/chmod 700 $dir.FullName
        if ($LASTEXITCODE -ne 0) { throw 'Could not restrict the installation directory.' }
    }
}
$endpoint = Invoke-Docker context inspect --format '{{.Endpoints.docker.Host}}'
if ($endpoint -notmatch '^(npipe|unix)://' -or ($env:DOCKER_HOST -and $env:DOCKER_HOST -notmatch '^(npipe|unix)://')) { throw 'Choose a local Docker context.' }
$engine = Invoke-Docker version --format '{{.Server.Os}} {{.Server.Version}}'
if ($engine -notmatch '^linux ([0-9]+)\.' -or [int]$Matches[1] -lt 28) { throw 'Start Docker Engine 28+ with Linux containers.' }
$compose = Invoke-Docker compose version --short
if ($compose -notmatch '^v?([0-9]+\.[0-9]+)\.' -or [version]$Matches[1] -lt [version]'2.24') { throw 'Install Compose 2.24+.' }
if (!$Target) {
    $Target = Read-Host 'Local [Enter] or public hostname (DNS and ports 80/443 required)'
    if (!$Target) { $Target = 'local' }
}
if ($Target -ceq 'local') { $origin = 'http://127.0.0.1:8765' }
elseif ($Target.Length -le 100 -and $Target -cmatch '\A([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}\z') { $origin = "https://$Target" }
else { throw 'Enter a lowercase DNS hostname without scheme, port or path.' }
$platform = if ($win) { 'Win32NT' } else { [Runtime.InteropServices.RuntimeInformation]::OSDescription }
$arch = if ($win) { $env:PROCESSOR_ARCHITECTURE } else { [Runtime.InteropServices.RuntimeInformation]::OSArchitecture.ToString() }
if ($win -and $arch -eq 'AMD64') {
    $asset = 'cosign-windows-amd64.exe'; $expected = 'be12bfd0f59136ea1c044edbca976a15b448a931239c58e020edc90dd6721695'
} elseif (!$win -and $platform -match 'Darwin|macOS' -and $arch -eq 'Arm64') {
    $asset = 'cosign-darwin-arm64'; $expected = 'b631fe3891235e5359c0564b789b958862b36cb16ef476954caac7e57c150522'
} else { throw 'Use x64 Windows or use install.sh on Linux and macOS.' }
$release = "https://github.com/wanchurk/wanchurk-studio/releases/download/$tag"
$identity = 'https://github.com/wanchurk/wanchurk-studio/.github/workflows/selfhost.yml@refs/heads/main'
$issuer = 'https://token.actions.githubusercontent.com'
$work = Join-Path $HOME ('.studio-fetch.' + [guid]::NewGuid().ToString('N'))
New-SecureFolder $work
$manifest = Join-Path $work 'release.txt'
$bundle = Join-Path $work 'release.sigstore.json'
$cosign = Join-Path $work $asset
$reply = Join-Path $work 'reply'
try {
    Write-Host "Verifying Studio $tag ..."
    Save-Download "$release/release.txt" $manifest
    Save-Download "$release/release.sigstore.json" $bundle
    $text = [Text.Encoding]::ASCII.GetString([IO.File]::ReadAllBytes($manifest))
    if ($text -cnotmatch '\A(v[0-9]+\.[0-9]+\.[0-9]+) ([a-f0-9]{40}) (sha256:[a-f0-9]{64})\n\z') { throw 'Invalid release manifest.' }
    if ($Matches[1] -cne $tag) { throw 'Unexpected release version.' }
    $revision = $Matches[2]; $digest = $Matches[3]
    Save-Download "https://github.com/sigstore/cosign/releases/download/v3.1.7/$asset" $cosign
    if ((Get-FileHash -LiteralPath $cosign -Algorithm SHA256).Hash -ne $expected) { throw 'Cosign checksum mismatch.' }
    if (!$win) { & /bin/chmod 700 $cosign; if ($LASTEXITCODE -ne 0) { throw 'Cannot enable verifier.' } }
    $policy = @('--certificate-identity', $identity, '--certificate-oidc-issuer', $issuer, '--certificate-github-workflow-sha', $revision)
    & $cosign verify-blob @policy --bundle $bundle $manifest | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Invalid release signature.' }
    $image = "ghcr.io/wanchurk/wanchurk-studio@$digest"
    & $cosign verify @policy -a "version=$tag" -a "revision=$revision" $image | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Invalid image signature.' }
    Invoke-Docker pull $image
    New-SecureFolder $destination
    $empty = Join-Path $destination 'empty.env'
    $file = Join-Path $destination 'compose.json'
    [IO.File]::WriteAllText($empty,'')
    $plan = Invoke-Docker run --rm --log-driver=none --pull never --network none --read-only --cap-drop ALL --security-opt no-new-privileges:true $image python -I /app/selfhost/plan.py $image $Target
    try {
        $stream = [IO.File]::Open($file, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
        try {
            $bytes = [Text.Encoding]::UTF8.GetBytes(($plan -join "`n"))
            $stream.Write($bytes,0,$bytes.Length)
        } finally { $stream.Dispose() }
    } finally { $plan = $null; $bytes = $null }
    if (!$win) { & /bin/chmod 600 $file; if ($LASTEXITCODE -ne 0) { throw 'Check file permissions.' } }
    $argsCompose = @('compose','--env-file',$empty,'-f',$file)
    Invoke-Docker @argsCompose config -q
    Invoke-Docker @argsCompose up --no-build -d --wait --wait-timeout 240
    Invoke-Docker @argsCompose exec -T app python manage.py migrate --check
    Write-Host 'Lost or expired code? Open Recovery for this release:'
    Write-Host "https://github.com/wanchurk/wanchurk-studio/blob/$tag/selfhost/README.md"
    Write-Host "https://github.com/wanchurk/wanchurk-studio/blob/$tag/selfhost/README.zh-CN.md"
    $challenge = Invoke-Docker @argsCompose exec -T app python manage.py selfhost_code --challenge
    if ($challenge -isnot [string] -or $challenge -cnotmatch '\A[0-9a-f]{64}\z') { throw 'Invalid installation challenge.' }
    $protocol = if ($Target -ceq 'local') { '=http' } else { '=https' }
    $status = & $curl -q --noproxy '*' --proto $protocol --max-filesize 64 --max-time 15 --retry 4 --retry-all-errors `
        -fsS -H "X-Studio-Challenge: $challenge" -o $reply -w '%{http_code}' "$origin/setup/instance/"
    if ($LASTEXITCODE -ne 0 -or $status -isnot [string] -or $status -cne '200') { throw 'Origin verification failed. Check DNS and TLS.' }
    if ((Get-Item -LiteralPath $reply).Length -ne 64) { throw 'Unexpected origin reply size.' }
    $answer = [Text.Encoding]::ASCII.GetString([IO.File]::ReadAllBytes($reply))
    if ($answer -cnotmatch '\A[0-9a-f]{64}\z') { throw 'Invalid origin reply.' }
    try {
        $code = $answer | & $docker @argsCompose exec -T app python manage.py selfhost_code --issue
        if ($LASTEXITCODE -ne 0 -or $code -isnot [string] -or $code -cnotmatch '\A[A-Za-z0-9_-]{32}\z') {
            throw 'Instance mismatch or setup is closed. Do not enter a setup code.'
        }
        Write-Host "Studio $tag`: $origin/setup/`nPrivate files: $destination`nOne-time setup code (20 min, do not share):`n$code"
    } finally { $code = $null; $answer = $null }
} finally {
    foreach ($download in @($cosign,$manifest,$bundle,$reply)) {
        if ([IO.File]::Exists($download)) { [IO.File]::Delete($download) }
    }
    [IO.Directory]::Delete($work, $false)
}
