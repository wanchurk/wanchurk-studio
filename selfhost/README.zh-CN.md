# 自行部署 Studio · v0.2.0

[English](README.md) · [回到手动部署](../README.zh-CN.md#self-host)

下载[v0.2.0](https://github.com/wanchurk/wanchurk-studio/releases/tag/v0.2.0) 的签名文件，或使用下方命令。需要本机交互式终端、curl、已运行的 Docker Engine 28 及以上（Linux 容器）和 Docker Compose 2.24 及以上。请在实际部署机操作，不能使用远程 Docker 上下文。安装器不代装 Docker、不改防火墙，也不用于升级。

Linux / macOS（amd64 或 arm64）

```sh
curl -qfsS --proto =https https://wanchurk-studio.com/install.sh | sh
```

Windows PowerShell

```powershell
& ([scriptblock]::Create((irm https://wanchurk-studio.com/install.ps1 -MaximumRedirection 0)))
```

Windows 使用 x64 终端（PowerShell 5.1 或 7），Docker Desktop 切到 Linux 容器。不要绕过执行策略。快捷命令首先依赖官网 HTTPS；不想直接运行下载内容，请按下方验签步骤使用本地文件。

1. 直接回车安装到本机 `http://127.0.0.1:8765`，仅本机访问。在服务器上则输入自己的小写域名（例如 `studio.example.com`，不带协议、端口或路径）。请先解析到该服务器，确保 Caddy 可使用 80 和 443 端口。不要填托管站域名。数据库不对外开放端口。
2. 等待版本与签名校验、拉取镜像、迁移数据库和本次实例的地址验证完成。若域名指向别的站点，安装器会停止，不发设置码。打开终端显示的自己站点的 `/setup/`，在同一浏览器输入一次性设置码。自签发起 20 分钟内需填完表单。设置码不要发给客服。
3. 设置站点名称、首位管理员邮箱和密码。可选填一个开发者应用的凭据，仅为新组织加密保存。不代表邮箱已验证，不会联系平台、授权社媒账号或发帖。创建后请另行登录并自行确认条款。默认关闭公开注册和对外发信。
4. 保存私有目录 `~/.wanchurk-studio`（Windows 为 `$HOME\.wanchurk-studio`）。将 `compose.json` 与数据库、媒体、证书卷配套备份。该文件含数据库口令和加密材料，不能提交、对外发送或打印渲染后的配置。启用邮件前需自配 SMTP。参阅[平台授权、API 和收款](../README.zh-CN.md#connections)。不包含官网凭据或官网收款系统。

Web 与后台服务各有独立的临时目录，上限各为 3 GiB，按实际写入占用内存。处理大视频时请给 Docker 留出充足内存，尤其在并发上传或转码时。

批量上传的大文件先写到独立的 Docker 私有磁盘卷，不占用上述处理空间，也不会作为媒体公开。请为整批文件及最终副本预留磁盘空间。正常请求结束后会清理临时文件；容器异常中断后，重试前先检查剩余空间，不要删除数据库卷或媒体卷。

## 版本与签名校验

安装器固定版本，先验证下载的 Cosign 工具的 SHA-256，再验证发布清单的主分支工作流身份、GitHub OIDC 签发方及源码提交。相同身份还必须签署对应 GHCR 镜像摘要，且版本和提交标记须一致。不会改用浮动标签或跳过验签。PostgreSQL 与 Caddy 的摘要固定在已签名的应用镜像内。**短命令本身不能独立验证下载入口脚本。** 如需独立校验，从已审核的 Release 获取 `install.sh` 及配套签名包，用自己信任的 Cosign 执行以下命令，通过后再在本地运行 `sh install.sh`：

```sh
cosign verify-blob --bundle install.sh.sigstore.json --certificate-identity https://github.com/wanchurk/wanchurk-studio/.github/workflows/selfhost.yml@refs/heads/main --certificate-oidc-issuer https://token.actions.githubusercontent.com install.sh
```

PowerShell 请将两处文件名中的 `install.sh` 换为 `install.ps1`，验签成功后再执行本地脚本。核对发布版本和标签提交，可加 `--certificate-github-workflow-sha` 及已审核的完整提交号。任何一项不符都应停止。

## 失败恢复，不重装

目录已存在时安装器会直接停止。验签失败请核实网络或等有效版本，不能关闭校验。若启动中断，先确认 Docker 环境和安装器创建的目录确实属于本实例。仅在 `compose.json` 完整时进入该私有目录，逐行执行，失败即停。请确认没有设置 Compose 覆盖变量。仅限本安装器创建、尚未设置管理员的实例。成功补发会使旧设置码和未完成的验证失效。

```sh
docker compose --env-file empty.env -f compose.json config -q
docker compose --env-file empty.env -f compose.json up --no-build -d --wait --wait-timeout 240
docker compose --env-file empty.env -f compose.json exec app python manage.py migrate --check
```

在同一个私有目录，根据系统完整执行下面对应的一段。它会验证配置中的地址确实指向这台实例；普通健康检查不能代替这一步。验证失败请修复域名、证书或端口后重试。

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

完成后 `/setup/` 返回 404，不能再申请设置码，请正常登录。配置损坏或丢失请恢复匹配的私有备份，不要对旧数据卷重新生成密钥。本安装器不会自动升级、卸载或迁移已有实例。
