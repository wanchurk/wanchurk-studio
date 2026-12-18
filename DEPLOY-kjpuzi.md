**[官网 / Website · wanchurk-studio.com](https://wanchurk-studio.com/)**　|　**[合作伙伴 / Partner · 跨境铺子 kjpuzi.com](https://kjpuzi.com)**

# Studio 部署清单 · Deployment checklist

不想维护服务器？直接在官网[注册](https://wanchurk-studio.com/accounts/signup/)或[登录](https://wanchurk-studio.com/accounts/login/)，然后在工作区授权你管理的社媒账号。以下步骤仅供自行部署使用。

Prefer not to run a server? [Sign up](https://wanchurk-studio.com/accounts/signup/) or [sign in](https://wanchurk-studio.com/accounts/login/) on the hosted site and connect the accounts you manage. This checklist is for self-hosting.

一行命令安装仅限全新实例，不用于升级。请按[中文安装与恢复说明](selfhost/README.zh-CN.md)安装 [v0.2.0](https://github.com/wanchurk/wanchurk-studio/releases/tag/v0.2.0)，或使用下方手动流程。

Use the [installation and recovery guide](selfhost/README.md) to install [v0.2.0](https://github.com/wanchurk/wanchurk-studio/releases/tag/v0.2.0) on a new instance, or follow the manual steps below. This is not an upgrade tool.

| 第一次安装 / First install | 说明 / Instructions |
| --- | --- |
| 准备配置 / Prepare your settings | [中文](README.zh-CN.md#self-host) · [English](README.md#self-host) |
| 本机试用 / Local preview | [中文](README.zh-CN.md#docker-setup) · [English](README.md#docker-setup) |
| VPS 与 HTTPS / Production | [中文](README.zh-CN.md#vps-setup) · [English](README.md#vps-setup) |
| API 与收款 / APIs and payments | [中文](README.zh-CN.md#connections) · [English](README.md#connections) |

## 1. 上线前 · Before going live

- 让 Web、后台任务和迁移使用同一版本，新站使用独立的目录、项目名、数据库和媒体卷。检查 `.dockerignore`，确保环境文件、Git 历史、备份和上传文件不进镜像。不要把密钥写入仓库、命令参数或截图。
- Use the same release for web, worker and migrations. Use a separate directory, project name, database and media volume. Check `.dockerignore` before building. Keep environment files, Git history, backups and uploads out of the image. Never put secrets in the repository, command arguments or screenshots.
- 设置自己的域名，并保持 `APP_DOMAIN`、`APP_URL`、`ALLOWED_HOSTS` 一致。`studio.example.com` 只是示例。正式站关闭调试，按需要限制注册。数据库及内部应用端口不应对公网开放。
- Use your own domain for `APP_DOMAIN`, `APP_URL` and `ALLOWED_HOSTS`. Replace `studio.example.com` with your hostname. Disable debugging, choose a sign-up policy and keep the database and internal app ports private.
- 如果 80 和 443 已由其他代理占用，不要直接启动示例中的 Caddy。保留原代理，在你自己的生产覆盖文件中停用自带代理，并让现有代理通过私有网络访问应用。转发真实主机名和 HTTPS 信息；不要把开发服务器直接暴露在公网。
- If another proxy already owns ports 80 and 443, do not start the bundled Caddy service. Disable it in your own production override and route requests through your existing proxy over a private network. Forward the original host and HTTPS scheme. Do not expose the development server.

## 2. 验证安装 · Verify the installation

如果你按 README 部署了新站，在仓库根目录使用同一套生产配置。已有站点请沿用原来的项目名和配置文件，不要复制下面的项目名来升级已有数据库。

For a fresh install following the README, run these commands from the repository root. For an existing site, keep the original Compose project name and file list so you use the correct volumes.

```sh
prod() { docker compose -p studio-prod -f docker-compose.yml -f docker-compose.prod.yml -f ../studio.edge.yaml "$@"; }
prod config -q
prod ps -a
prod exec app python manage.py migrate --check
prod exec app python manage.py check --deploy
curl -fsS https://studio.example.com/health/
```

检查登录页、样式和工作区，逐一核对回调地址、队列和投递记录。用测试账号保存并重开一份草稿，确认其他工作区看不到它。验证不需要向真实用户发消息。`config -q` 只检查配置，健康页正常也不能证明平台已授权或收款已接通。

Check sign-in, styles, workspace navigation, callbacks and queue status. Reopen a test draft and confirm that it is private to its workspace. You do not need to message real users. `config -q` only validates the configuration. A good health check does not establish platform authorization or payment readiness.

## 3. 分开验收 API 和收款 · Check integrations separately

| 项目 / Area | 验收标准 / What to verify |
| --- | --- |
| 社媒 API / Social APIs | 为每个平台配置自己的应用和回调，核对实际授权账号及权限。官网的开发者应用和额度不随仓库提供。<br>Use your own apps and callbacks. Check the account and actual permissions granted. Hosted app registrations and quotas are not included. |
| Studio API / MCP | 使用自己实例的域名和授权，先核对工作区的只读访问。<br>Use your own instance’s domain and authorization. Check read-only access to the intended workspace first. |
| 收款 / Payments | 自用无需配置。若向客户收费，须自行开发或接入支付和会员权益管理；用测试环境验证付款通知、重复通知、退款和取消订阅。<br>Skip this for internal use. If you charge customers, integrate payments and access management yourself. Test payment notifications, duplicates, refunds and cancellations in a sandbox. |

## 4. 升级与回退 · Upgrades and rollback

升级前备份数据库和媒体，验证可恢复性。保留原密钥、加密盐、镜像和路由配置。先在独立环境核对迁移计划。验证失败时先确认数据库兼容性，再恢复受影响的组件，不要用旧快照覆盖后续业务数据。

Back up the database and media and test recovery before an upgrade. Keep the original secrets, encryption salt, images and routes. Check migrations in an isolated environment. If verification fails, check database compatibility and roll back only affected components without overwriting newer data.
