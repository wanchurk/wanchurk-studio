<p align="center">
  <img src="static/img/wanchurk-studio-logo.png" alt="wanchurk-studio" width="150">
</p>

# wanchurk-studio

[English](README.md) · **简体中文** &nbsp; | &nbsp; [官网](https://wanchurk-studio.com/) · [产品介绍](https://wanchurk-studio.com/product/) · [使用指南](https://wanchurk-studio.com/guide/)

把一周要发的内容排进日历，按账号调整文案和素材，交给同事或客户审核。发布后，逐个账号查看投递结果。wanchurk-studio 是面向跨境品牌、卖家和代运营团队的开源社媒工作台，可以[在线使用](https://wanchurk-studio.com/)，也可以自行部署。

[近期更新](#updates) · [支持平台](#支持平台) · [自行部署](#self-host) · [API 与 MCP](#agents) · [许可证](LICENSE)

![发布日历：查看排期，按账号和状态筛选帖子](.github/assets/studio-calendar.webp)

## 关于 wanchurk-studio

比如周五要上新，Instagram 用多图展示细节，Facebook 需要附上商品链接，两份稿子都得等客户确认。你可以先写一份草稿，再给不同账号调整配图和文案。回到日历就能看出哪些帖子还在等审批、哪些已排好时间。如果只有一个账号投递异常，先查这个账号的记录，不必把整篇帖子再发一遍。

<a id="updates"></a>
## 近期更新

- **X 发布**：管理员可为指定组织开启。纯文字帖无需上传附件，也可在独立发布页添加支持的图片或视频。手动同步指标需单独开启。
- **Discord 频道**：在 Discord 授权时选定目标频道，支持立即发送和定时发送。此功能不读取私人会话。
- **登录与工作区**：Google 登录和 YouTube 渠道授权分开处理，已有账号需要本人确认关联。从个人主页切换工作区，排期前可检查失效的连接。
- **REST 与 MCP**：客户端可先核对授权范围，再创建草稿。MCP 支持 OAuth、PKCE 和服务发现。详见[接入说明](#agents)。
- **获客工作台入口**：工作区可跳转到单独部署的获客工具。入口默认关闭，仅向明确授权的成员显示。这里提供的是入口，不包含工作台程序、客户数据或共享登录。

## 功能

| 工作环节 | 可以做什么 |
| --- | --- |
| 策划选题 | 在看板收集选题，套用发帖模板，从素材库挑选图片或视频。 |
| 编写内容 | 选定目标账号，分别调整文案、附件和平台选项，对照预览效果。 |
| 团队审批 | 提交内部审核，或邀请客户确认。团队备注和公开文案分开保存。 |
| 安排发布 | 按工作区时区安排日期，或用固定时段队列排期。日历可按账号和状态筛选。 |
| 处理互动 | 在社媒收件箱分派支持的评论、提及、私信和评价。回复可先存草稿。 |
| 复盘表现 | 逐个账号查看投递结果，按时间范围对比平台返回的单帖和账号数据。 |

## 界面截图

| 内容编辑器 | 数据分析 |
| --- | --- |
| ![选择账号、编辑文案和预览草稿](.github/assets/studio-post-editor.webp) | ![按时间范围查看渠道表现](.github/assets/studio-analytics.webp) |

截图用于说明操作流程。实际可见的渠道、报表和操作取决于部署配置与账号权限。

## 支持平台

| 渠道 | 主要用途 |
| --- | --- |
| Facebook 公共主页、Instagram 专业账号 | 按授权范围发布、处理评论和私信、查看数据。Instagram 支持关联公共主页和直接登录两种接入方式。 |
| TikTok | 确认创作者账号及发布选项后投递视频，按权限查看账号或视频数据。仅连接账号不会发布视频。 |
| YouTube、Threads | 发布内容、处理评论、查看可用指标。 |
| Pinterest、Google 商家资料 | 向获授权的账号发布内容，查看平台提供的数据。 |
| Bluesky、Mastodon | 发布内容、参与对话。 |
| DEV.to | 发布文章。 |
| X、Discord | 可选的独立发布入口。X 限指定组织，Discord 只发往授权时选择的频道。 |

这里列的是代码支持的功能，不代表托管站向每个工作区开放。能否使用取决于平台审批、账号类型、部署开关和成员权限。可选的手工电商信箱与社媒收件箱分开，出现信箱入口不代表已连通真实店铺。

<a id="self-host"></a>
## 开始使用

**在线使用**：[登录](https://wanchurk-studio.com/accounts/login/)或[创建账号](https://wanchurk-studio.com/accounts/signup/)。[首次发帖指南](https://wanchurk-studio.com/guide/)介绍如何选择账号、送审、排期和核对结果。

**自行部署**：可从 [Docker 快速开始](#docker-setup) 入手，正式上线前核对[部署清单](DEPLOY-kjpuzi.md)。项目使用 Django、PostgreSQL、HTMX、Alpine.js 和 Tailwind CSS。请使用自己的域名和平台应用，敏感配置放在仓库外。公开版本不包含托管站的凭据和商业配置。

<a id="agents"></a>
## 接入客户端

REST 根路径为 `/api/v1/`，MCP 地址为 `/api/v1/mcp`。先用只读请求核对当前工作区和权限，再决定是否创建草稿、安排发布或发送消息。操作清单见 [API 与 MCP 参考](#integration-reference)。

## 合作伙伴

<a href="https://kjpuzi.com"><img src="https://img.shields.io/badge/%E5%90%88%E4%BD%9C%E4%BC%99%E4%BC%B4-%E8%B7%A8%E5%A2%83%E9%93%BA%E5%AD%90%20kjpuzi.com-ea580c?style=for-the-badge" alt="合作伙伴：跨境铺子 kjpuzi.com"></a>

[跨境铺子 · kjpuzi.com](https://kjpuzi.com) 提供跨境电商选品、平台运营与出海工具，是本项目的中文运营实践伙伴。

[参与贡献](CONTRIBUTING.md) · [私下报告安全问题](SECURITY.md) · [AGPL-3.0 许可证](LICENSE)

---

<details>
<summary><strong>部署与开发文档：安装、渠道配置、API 和故障排查</strong></summary>

### 托管版

[在线服务](https://wanchurk-studio.com/)独立运营。以下说明供自行部署使用，回调地址请填写**你自己实例的域名**。

### 从本仓库部署

在部署平台中导入下方仓库，核对清单中的服务和存储配置后再部署。

```
https://github.com/wanchurk/wanchurk-studio
```

- **Heroku** —— New → Create new app → 部署方式选 **GitHub** → 选择本仓库。
- **Render** —— New → **Blueprint** → 连接仓库。
- **Railway** —— New project → **Deploy from GitHub repo** → 选择本仓库。

平台代你拉取代码时仓库必须是公开的；否则请连接你自己的 GitHub 账号并选择仓库。导入使用的清单：`Procfile` + `app.json`（Heroku）、`render.yaml`（Render）、`railway.toml`（Railway）。

部署完成后，在平台面板里设置以下环境变量：

| 变量 | 是否必需 | 说明 |
|----------|----------|-------------|
| `DJANGO_SETTINGS_MODULE` | 自动设置 | `config.settings.production`。若部署配置未设置则手动补上。 |
| `SECRET_KEY` | 自动生成 | Django 密钥。导入仓库时由平台清单生成。 |
| `ENCRYPTION_KEY_SALT` | 自动生成 | 加密盐。导入仓库时由平台清单生成。 |
| `DATABASE_URL` | 自动提供 | PostgreSQL 连接串，自动设置。 |
| `ALLOWED_HOSTS` | 是 | 你的域名，例如 `studio.example.com` |
| `APP_URL` | 是 | 完整公开地址，例如 `https://studio.example.com` |
| `STORAGE_BACKEND` | 否 | 设为 `s3` 使用 S3/R2。默认 `local`。Heroku、Render、Railway 文件系统是临时的，不接 S3 时重新部署会丢上传文件。 |
| `SERVE_MEDIA` | 否 | 仅在 `STORAGE_BACKEND=local` 时使用。默认 `true`，由 Django 在 `/media/` 提供上传文件。这些文件是**未经鉴权**的：拿到路径即可访问。该模式下这是必需的——Instagram、Threads、Facebook、Pinterest、Google Business 与 dev.to 在发布时会由服务端抓取附件地址，所以 `/media/` 必须可被公网访问。只有素材库、头像与工作区图标走这条路径（见 `config/urls.py` 的 `PUBLIC_MEDIA_PREFIXES`）；评论附件走带权限校验的视图。只有在反向代理或 CDN 于同一公开路径提供这些前缀时，才设为 `false`。 |
| `CADDY_MEDIA_ROOT` | 否 | 仅 docker-compose 使用。Caddy 读取上传文件的位置，默认 `/app/media`。当 `STORAGE_BACKEND=s3` 时设为 `/var/empty`——`media_data` 卷在切换后仍然存在，而 Caddy 读不到 `SERVE_MEDIA`，否则会继续提供此前残留的上传文件。 |
| `S3_ENDPOINT_URL` | 使用 S3 时 | S3 兼容端点地址 |
| `S3_ACCESS_KEY_ID` | 使用 S3 时 | S3 Access Key |
| `S3_SECRET_ACCESS_KEY` | 使用 S3 时 | S3 Secret Key |
| `S3_BUCKET_NAME` | 使用 S3 时 | S3 桶名 |
| `EMAIL_HOST` | 否 | 发送邀请与重置密码的 SMTP 服务器 |
| `EMAIL_PORT` | 否 | SMTP 端口（默认 `587`） |
| `EMAIL_HOST_USER` | 否 | SMTP 用户名 |
| `EMAIL_HOST_PASSWORD` | 否 | SMTP 密码 |
| `GOOGLE_AUTH_CLIENT_ID` | 否 | Google OAuth 登录用，见 [Google Cloud Console](https://console.cloud.google.com/) → Credentials。 |
| `GOOGLE_AUTH_CLIENT_SECRET` | 否 | Google OAuth 密钥 |
| `CUSTOM_SIGNUP_URL` | 否 | 「注册」链接指向的位置，例如候补名单或营销页：登录页的链接、向不存在账号的邮箱发重置邮件时的跳转、以及所有者删除组织后的跳转。必须是 `http(s)://` 地址或以 `/` 开头的路径。默认使用内置的 `/accounts/signup/`。在 `SIGNUP_MODE=open` 下该页面无论哪种设置都保持可访问（便于你的页面链回）；在 `invite` 或 `closed` 下，不允许注册的访客都会被重定向到这里（见[限制注册](#signup-mode)）。已有待接受邀请的用户仍走内置注册页，因为只有它能接受邀请（`closed` 模式除外，该模式下邀请无法创建账号）。 |
| `UNSPLASH_ACCESS_KEY` | 否 | 启用编辑器内的 Unsplash 图库搜索。在 [unsplash.com/developers](https://unsplash.com/developers) 创建免费应用。 |

社媒 API 密钥见[平台凭据](#平台凭据)。基础变量示例见 `.env.example`。

### 独立渠道与工作区权限

X 和 Discord 初始均关闭，使用专用的授权和发布页。回调路径分别为 `/social-accounts/callback/x/` 和 `/social-accounts/callback/discord/`。请使用自己的应用。两者都要求 HTTPS、数据库会话、已配置加密盐、关闭调试且未配置 Sentry DSN。启用前还需核实回调日志脱敏和发布权限。

- X：`STUDIO_X_ENABLED` 还需要 `STUDIO_X_ORGANIZATION_ID` 指定一个组织。`STUDIO_X_METRICS_ENABLED` 单独控制手动指标同步。
- Discord：`STUDIO_DISCORD_ENABLED` 是实例级开关，不是单组织开关。成员仍须有相应权限，并通过 Discord 选择目标频道。
- Google 登录仅用于进入 Studio；管理 YouTube 账号还需走独立的渠道授权流程。
- 获客工作台：`STUDIO_PROSPECT_DESK_ENABLED` 默认为关闭。独立 HTTPS 地址和成员授权名单确认后，才可在私有环境配置。撤下 Studio 入口不会结束用户在独立工作台中的会话。

### 可选：电商消息

手动电商收件箱默认关闭。启用方式：在 Web 服务的运行环境中设置 `COMMERCE_INBOX_ENABLED=true`（Docker Compose 为部署用的 `.env`），保持 `DJANGO_SETTINGS_MODULE=config.settings.production`，然后重新部署或重建 Web 服务。服务器上不要使用本地预览配置。

登录后打开某个工作区，在侧栏选择**电商消息**，或访问 `/commerce/` 回到当前工作区的收件箱。成员需要 `use_inbox` 才能查看会话，还需要 `reply_from_inbox` 才能记录或编辑。该收件箱只保存手工录入的会话、草稿与状态变更；它不同步店铺消息，也不会向买家发送回复。

关闭方式：设置 `COMMERCE_INBOX_ENABLED=false` 并重建 Web 服务。侧栏入口消失，相关地址返回 404。已有记录与社媒收件箱不受影响。

<a id="docker-setup"></a>
## 快速开始（Docker）

```bash
git clone https://github.com/wanchurk/wanchurk-studio.git
cd wanchurk-studio
cp .env.example .env
```

在本机的 `.env` 中将 `DATABASE_URL` 指向 Compose 内部的 `postgres` 服务，使用与数据库容器一致的库名、用户名和密码。不要把这些值提交到 Git。

然后启动全部服务：

```bash
docker compose up -d --build
docker compose exec app python manage.py createsuperuser
```

数据库迁移由 Compose 里的 `migrate` 服务在 `app` 与 `worker` 启动前自动执行，无需单独跑迁移。

开发配置包含 Tailwind 服务。运行 `docker compose logs -f tailwind` 检查样式构建进度。

打开 http://localhost:8000 即可使用。

## 纯本地开发（不用 Docker）

全部原生运行——不装 Docker，也不装 PostgreSQL，数据库使用 SQLite。

### 前置条件

- Python 3.12+
- Node.js 20+

### 配置步骤

**1. 克隆并配置**

```bash
git clone https://github.com/wanchurk/wanchurk-studio.git
cd wanchurk-studio
cp .env.example .env
```

**2. 切换到 SQLite**

打开 `.env`，替换 `DATABASE_URL` 一行：

```
DATABASE_URL=sqlite:///db.sqlite3
```

就这样——不需要安装或维护数据库服务。

**3. 配置 Python**

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

**4. 配置 Tailwind CSS**

```bash
cd theme/static_src
npm install
cd ../..
```

**5. 执行数据库迁移**

```bash
python manage.py migrate
```

**6. 创建管理员账号**

```bash
python manage.py createsuperuser
```

**7. 启动应用（3 个终端标签页）**

标签 1 —— Tailwind 监听：
```bash
cd theme/static_src && npm run start
```

标签 2 —— Django 开发服务器：
```bash
source .venv/bin/activate
python manage.py runserver
```

标签 3 —— 后台 worker：
```bash
source .venv/bin/activate
python manage.py run_studio_worker
```

打开 http://localhost:8000，用刚创建的超级用户登录。

### 日常开发流程（不用 Docker）

```bash
source .venv/bin/activate                # 激活 Python 环境
python manage.py runserver               # 启动 Web 服务
# （另开一个标签页）
python manage.py run_studio_worker       # 启动 worker
```

> **提示：** SQLite 适合本地开发与小型部署。生产环境或高并发场景请切换到 PostgreSQL。

## 运行测试

```bash
pytest
```

带覆盖率：

```bash
pytest --cov=apps --cov-report=term-missing
```

## 代码检查与类型检查

```bash
ruff check .                             # 静态检查
ruff format --check .                    # 格式检查
mypy apps/ config/ --ignore-missing-imports  # 类型检查
```

自动修复：

```bash
ruff check --fix .
ruff format .
```

## 生产部署

### VPS 上的 Docker Compose（推荐）

```bash
# 在服务器上：
git clone https://github.com/wanchurk/wanchurk-studio.git
cd wanchurk-studio
cp .env.example .env
# 编辑 .env：
#   SECRET_KEY 和 ENCRYPTION_KEY_SALT：在本机生成并妥善保管，不要提交
#   DEBUG=false
#   ALLOWED_HOSTS=studio.example.com
#   APP_URL=https://studio.example.com
#   DATABASE_URL：在部署环境中配置，需与数据库服务一致

docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build
docker compose -f docker-compose.yml -f docker-compose.prod.yml exec app python manage.py createsuperuser
```

这会启动 5 个容器：app（Gunicorn）、worker、PostgreSQL、Caddy（自动 HTTPS），以及一个一次性 migrate 容器（启动时自动执行迁移）。把 `Caddyfile` 里的域名改成你的。

在默认 `STORAGE_BACKEND=local` 下，Caddy 直接从 `media_data` 卷提供 `/media/`，因此大图与视频不占用 Gunicorn 工作线程，也支持字节范围请求（视频拖动进度）。没有该代理的部署仍可回退到 Django 自带的 `/media/` 路由。

更新方式：

```bash
git pull
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build
```

### 其他平台

| 平台 | 配置文件 | 说明 |
|----------|-------------|-------|
| **Heroku** | `Procfile` + `app.json` | 从你的 GitHub 仓库导入。必须使用 Basic+ dyno（Eco dyno 会让 worker 无法工作）。 |
| **Railway** | `railway.toml` | 模板会创建三个服务：web（Gunicorn，启动时执行 `migrate`）、worker（`python manage.py run_studio_worker`）与托管 PostgreSQL。Web 启动时的 `migrate` 会触发 `post_migrate` 钩子注册周期任务，因此排期开箱即用。 |
| **Render** | `render.yaml` | Blueprint，含 web、worker 与 PostgreSQL。必须使用付费套餐。 |

所有使用临时文件系统的平台都需要 `STORAGE_BACKEND=s3`——S3 配置见 `.env.example`。

**内存规划。** 应用导入到能响应请求大约需要 100 MB，热身后的 Gunicorn 工作进程约 200 MB——因此仓库中的命令只起一个多线程 worker（`--workers 1 --threads 4`），512 MB 的 dyno 也留有余量给媒体处理。只有同步提高内存时才调高 `--workers`，经验值约为每个 worker 250 MB。**不要**加 `--max-requests`：gthread 会在触发计数的那次请求开始时停止心跳，一旦超过 `--timeout`（30 秒）仲裁器就会在请求中途杀掉 worker——被丢掉的正是恰好落在该请求上的上传，而这里的上传可达 1 GB。`worker` 进程同样需要余量：它要把视频下载到磁盘再上传给平台，如果在发布中途被杀（Heroku R15、OOM、部署），该帖会由确认扫描判为失败，而不是一直悬着。

**单 worker、预留发布能力。** `run_studio_worker` 单进程开两个任务执行线程：一个负责发布与发布确认，另一个负责收件箱同步、分析、健康检查、媒体与维护。只有在对应线程空闲时才领取任务，并保留原有的数据库锁、重试与重复计划。任务日志包含派发延迟与执行时长。默认派发轮询间隔为 1 秒（`--sleep`）。按仓库给出的发布与 Web 并发上限，数据库峰值连接数为 17，低于 PostgreSQL 的 20 连接上限。

**Heroku 为何用 `--duration 3600`。** 峰值分配会让 RSS 永久抬高，因为 CPython 与 glibc 不会把释放的页还给系统。每小时重启会先停止接纳一般任务，发布任务则继续到完成；随后发布线程排空，进程干净退出。SIGINT/SIGTERM 会同时停止两个线程的接纳，并让在途任务跑完（受平台关闭宽限期约束）。未完成的任务保留锁，便于常规恢复。不要低于约 1800 秒，否则会触发 Heroku 的崩溃冷却。Docker、Render、Railway 使用不带 duration 的命令，因此不依赖干净退出的重启策略。旧的 `python manage.py process_tasks` 仍保留以便回滚。

**`MALLOC_ARENA_MAX`。** glibc 给每个线程一个 arena（最大 64 MB），上限为 `8 × nproc`，而容器会报告宿主机的核数，所以上限实际等于没有。本应用存在真实的线程抖动——发布器每 15 秒新建一个池，boto3 的托管传输每次下载再加十个线程——这些 arena 从不归还给系统。Heroku 上仓库的 `.profile` 已把它设为 2，web、worker、release 阶段与一次性 `heroku run` dyno 都生效；它写成默认值而非强制覆盖，所以你要调整时配置变量仍然优先。从 `Dockerfile` 构建的目标（Render、Railway、docker-compose）不读 `.profile`，若宿主机内存紧张，请在它们各自的环境配置里设置。

各平台的详细步骤与成本拆分见 `architecture.md`。

<a id="signup-mode"></a>
### 限制注册

自托管实例必须能从公网访问——平台要往这里回调 OAuth 与 Webhook——所以默认任何人找到域名都能注册。`SIGNUP_MODE` 用于控制：

| 取值 | 谁可以注册 |
|---|---|
| `open`（默认） | 任何人。 |
| `invite` | 仅通过有效邀请链接进入的访客。 |
| `closed` | 任何人都不行。请在 Django admin 里创建账号。邀请只能发给已有账号的人。 |

```bash
SIGNUP_MODE=invite
```

该设置对邮箱表单与社交登录同时生效——只守护表单会留下 provider 回调的口子，因为 `SOCIALACCOUNT_AUTO_SIGNUP` 会在那里直接建号，从不渲染注册页。

**登录不受任何影响**，包括通过 Google 认证的用户：已有账号会按邮箱关联，而不是新建。

在 `invite` 模式下，邀请必须未被接受且未过期，因此单个链接不能被无限复用。邀请从 **设置 → 成员** 发出。

不允许注册的访客看到什么取决于 `CUSTOM_SIGNUP_URL`：

- **留空：** 显示「注册已关闭」页面，登录页隐藏「注册」链接。
- **已设置**（例如 `https://example.com/signup`）：访客会被重定向到该地址——无论从 `/accounts/signup/` 还是 Google 回调进入，且在创建账号之前——登录页的「注册」链接同样指向它。在 `invite` 模式下，持有有效邀请的访客仍走内置注册。若该地址指向自身的 `/accounts/signup/`（会形成循环），Studio 会拒绝启动。

使用重定向时需要注意：Google 新用户会先经过 Google 的授权页再被重定向；Google 邮箱与既有账号邮箱不同的用户会被视为新用户；在一个浏览器打开邀请、在另一个浏览器注册的受访者，那里没有邀请记录。

取值无法识别时应用会在启动阶段直接失败，而不是回退到默认值——一个把注册悄悄留在开放状态的拼写错误，值得大声报错。

## 项目结构

```
wanchurk-studio/
├── config/
│   ├── settings/
│   │   ├── base.py            # 公共配置
│   │   ├── development.py     # 本地开发覆盖
│   │   ├── production.py      # 生产加固
│   │   └── test.py            # 测试覆盖
│   ├── urls.py                # 根路由
│   ├── wsgi.py
│   └── asgi.py
├── apps/
│   ├── accounts/              # 自定义 User、认证、OAuth、会话
│   ├── organizations/         # 组织管理
│   ├── workspaces/            # 工作区增删改查
│   ├── members/               # RBAC、邀请、中间件、装饰器
│   ├── settings_manager/      # 带级联逻辑的可配置默认值
│   ├── credentials/           # 平台 API 凭据存储（加密）
│   └── common/                # 公共：加密字段、作用域模型管理器
├── providers/                 # 社媒平台 API 模块（每平台一个文件）
├── templates/                 # Django 模板
│   ├── base.html              # 含侧栏与导航的布局
│   └── components/            # 可复用 HTMX 片段
├── static/
│   └── js/                    # 内置 HTMX + Alpine.js
├── theme/                     # django-tailwind 主题应用
│   └── static_src/
│       ├── src/styles.css     # Tailwind 指令
│       └── tailwind.config.js
├── Dockerfile
├── docker-compose.yml         # 开发：app + worker + postgres
├── docker-compose.prod.yml    # 生产覆盖：加 Caddy，使用 Gunicorn
├── Caddyfile                  # 反向代理 + 自动 HTTPS
├── .env.example               # 全部环境变量
├── Procfile                   # Heroku
├── app.json                   # Heroku 应用清单
├── railway.toml               # Railway 配置
└── render.yaml                # Render blueprint
```

> **配置选择：** 由环境变量 `DJANGO_SETTINGS_MODULE` 决定 Django 使用哪个配置文件。默认值已按场景接好：`manage.py` 用 `development`，`wsgi.py`/`asgi.py` 用 `production`，`pytest` 用 `test`（见 `pyproject.toml`）。Docker Compose 文件与平台部署配置（Heroku、Render）也显式设置。只有当某条命令需要非默认模块时才手动覆盖，例如 `DJANGO_SETTINGS_MODULE=config.settings.production python manage.py check --deploy`。

## 平台凭据

下方配置块只列变量名。请在私有部署环境设置对应值，不要写入仓库。

接入社媒账号需要各平台开发者后台的 API 凭据。可以通过 `.env` 环境变量配置（见 `.env.example`），也可以按组织在 Django admin（`{APP_URL}/admin/` → **Credentials → Platform credentials**，仅超级用户）里设置。两处都配置时，`.env` 优先。

**admin 入口（仅超级用户）：** `{APP_URL}/admin/`（例如 `https://app.example.com/admin/`）仅限超级用户，只有他们能查看或编辑平台凭据。若还没有超级用户，先创建一个再登录打开 **Credentials → Platform credentials**：

```bash
python manage.py createsuperuser
# Docker：docker compose exec app python manage.py createsuperuser
```

**回调地址：** 在任一平台注册应用时，把 OAuth 回调设为：

```
{APP_URL}/social-accounts/callback/{platform}/
```

例如 `APP_URL` 为 `https://app.example.com`，Facebook 的回调就是 `https://app.example.com/social-accounts/callback/facebook/`。

> **TikTok：** 用 `social1` 而不是 `tiktok` —— TikTok 会拒绝包含其品牌名的回调地址。详见 [TikTok](#tiktok) 一节。

<a id="meta-connect"></a>
### Meta（Facebook、Instagram、Threads）

Facebook 与 Instagram 共用同一套 Meta 应用凭据。Threads 运行在同一个 Meta 应用上但使用**独立的应用身份**——自己的 App ID、App Secret 与回调列表（见下方第 6–7 步）。

1. 打开 [Meta for Developers](https://developers.facebook.com/) 新建应用（类型选 **Business**）
2. 在 **App Settings → Basic** 复制 **App ID** 与 **App Secret**——Facebook 与 Instagram 用的是这一对原始值。添加 Threads 用例后本页还会出现 **Threads App ID** / **Threads App Secret**，那是另一个应用身份，要填到第 7 步的 Threads 变量，不要填这里。
3. 在应用面板进入 **Use cases**，添加以下四个用例。每个用例点进去，在 **Permissions and features** 里补上所需权限：

   **用例「Manage everything on your Page」**（Facebook）
   - 自动包含 `business_management`、`pages_show_list`、`public_profile`
   - 追加：`pages_manage_posts`、`pages_manage_engagement`、`pages_read_engagement`、`pages_read_user_content`、`pages_manage_metadata`、`read_insights`

   **用例「Messenger from Meta」**（Facebook 私信）
   - 用于开通 `pages_messaging`，该权限在「Manage Pages」用例下拿不到
   - 追加：`pages_messaging`

   **用例「Manage messaging & content on Instagram」**（Instagram）
   - 追加：`instagram_basic`、`instagram_content_publish`、`instagram_manage_comments`、`instagram_manage_insights`、`instagram_manage_messages`、`pages_manage_metadata`

   **用例「Access the Threads API」**（Threads）
   - 自动包含 `threads_basic`
   - 追加：`threads_content_publish`、`threads_manage_insights`、`threads_manage_replies`

4. 在 **Facebook Login → Settings → Valid OAuth Redirect URIs** 添加：
   ```
   {APP_URL}/social-accounts/callback/facebook/
   {APP_URL}/social-accounts/callback/instagram/
   ```
   > **Threads 是分开的。** 它的回调**不**填这里——Threads 用例有自己的回调列表，见第 7 步。
5. **Webhook（收件箱必需）。** 在应用面板进入 **Webhooks**（也可从 **Use cases → Manage everything on your Page → Webhooks** 进入），订阅 **Page** 对象：
   - **Callback URL：** `{APP_URL}/webhooks/facebook/`
   - **Verify token：** `.env` 里 `FACEBOOK_WEBHOOK_VERIFY_TOKEN` 的值（任意随机串；先生成并写入环境变量，再点 *Verify and save*）
   - 验证通过后订阅 `feed`、`mention`、`messages` 字段。Page 帖子上的评论走 `feed`。

   > **这一步最容易漏，而且失败是静默的。** 连接 Page 时应用会自动订阅该 Page，所以账号看起来是健康的——但如果这里没配回调地址，Meta 不会投递任何内容。评论只能靠 5 分钟轮询兜底，提及则完全收不到。可用 `python manage.py diagnose_facebook --account-id <uuid>` 检查。

   **若通过这个 Facebook 应用接入 Instagram，还需在同一 Webhooks 页面订阅 `Instagram` 对象：**
   - **Callback URL：** `{APP_URL}/webhooks/facebook/`（同一端点，处理两个平台）
   - 订阅 `comments`、`mentions`、`messages` 字段。

   > `comments` 与 `mentions` 属于 **Instagram** 对象而非 Page——Page 只接受自己的字段（`feed`、`mention`、`messages` 等）。连接时 Studio 会自动订阅 Instagram *账号*，但对象级配置只能在面板里做。不做的话，Instagram 评论只能通过 5 分钟轮询到达，提及完全收不到。
6. 设置环境变量：
   ```
   PLATFORM_FACEBOOK_APP_ID
   PLATFORM_FACEBOOK_APP_SECRET
   # 可选：面向机构/多主体的 Facebook Login for Business 配置 ID
   PLATFORM_FACEBOOK_CONFIG_ID
   FACEBOOK_WEBHOOK_VERIFY_TOKEN
   ```
   设置 `PLATFORM_FACEBOOK_CONFIG_ID` 后，Facebook 与 Facebook 登录版 Instagram 连接器会使用该 Login for Business 配置，而不是临时下发 `scope` 列表。所需权限与资产选择都要在 Meta 的配置里设置，并纳入所有应可登录的业务主体。该配置同样要包含 `instagram_manage_messages` 与 `pages_manage_metadata`；改代码里的 scope 列表不会改变 Meta 的配置。
7. **Threads：**「Access the Threads API」用例有自己的 App ID、App Secret 与回调。进入 **Use cases → Access the Threads API → Settings** 添加回调：
   ```
   {APP_URL}/social-accounts/callback/threads/
   ```
   然后复制 **Threads App ID** 与 **Threads App Secret**（也在 **App settings → Basic** 里，与 Facebook 的并列且不同），设置：
   ```
   PLATFORM_THREADS_APP_ID
   PLATFORM_THREADS_APP_SECRET
   ```
   这两项没有回退：未同时设置前，Threads 在接入页显示为**未配置**。把 Facebook App ID 用于 Threads 会报错 `4476002`。

### Instagram 私信与回复窗口

两个 Instagram 连接器都能在统一收件箱接收私信与支持的入站媒体，并发送文字回复。Facebook 登录版连接器使用所选 Page 的令牌与 ID 进行会话与发送，而入站 Webhook 条目用于识别 Instagram 账号。Studio 会在该 Page 已有订阅上追加 `messages`，不替换 Facebook 的 feed/mention 字段。

使用 Facebook 登录版 Instagram 私信时，登录需要 `instagram_manage_messages` 与 `pages_manage_metadata`、一个已关联的专业账号，以及 Page 的 `MESSAGING` 任务。在 Instagram 里开启 **设置 → 消息和限时动态回复 → 消息控制 → 已连接的工具 → 允许访问消息**。新增权限（包括任何 Login for Business 配置里的权限）后需要重新连接已有账号。缺少私信权限不会影响发布或评论轮询。

自托管实例需要在自己创建的 Meta 应用上配置相应权限与访问级别。

设置 `PLATFORM_FACEBOOK_CONFIG_ID` 时，Facebook Login for Business 的权限来自 Meta 的配置而非 OAuth scope 列表。该配置要包含 `instagram_manage_messages` 与 `pages_manage_metadata`；改代码里的 scope 列表不会改变 Meta 的配置。

面向外部客户时，需要完成 Meta App Review、所需的 Advanced Access 与业务验证。准备一段审核录像，展示登录与账号选择、客户私信出现在 Studio、入站附件、文字回复，以及该回复在 Instagram 上收到。在 Meta 面板配置 Instagram 对象的 `messages` 字段与回调；仅配置 Page 订阅不会配置应用级回调。

REST/MCP 发送以客户最近一条已验证消息起算的 24 小时窗口为准。窗口关闭后仍可保存草稿。只有在 Meta 批准 **Human Agent** 权限且管理员打开对应开关后，人才能在 Web 收件箱里审阅并发送，最长 7 天：

- `PLATFORM_FACEBOOK_HUMAN_AGENT_ENABLED=true` —— Facebook Messenger 与通过 Facebook 登录接入的 Instagram。
- `PLATFORM_INSTAGRAM_HUMAN_AGENT_ENABLED=true` —— Instagram 直连。
- 使用组织凭据时，在对应平台的凭据 JSON 里把 `human_agent_enabled` 设为 `true`。

这些开关默认关闭，未获批准前不要打开。任何端点或 MCP 参数都无法自行声明「程序化回复由人操作」。超过七天，或无法验证消息时间戳时，请等待客户发来新消息。

部署后执行迁移并检查受影响的连接：

```sh
python manage.py migrate
python manage.py diagnose_instagram_messages --account-id <uuid> --refresh-scopes
python manage.py subscribe_webhooks --platform instagram --retry-failed
```

诊断命令不会发送私信；`--refresh-scopes` 会保存验证到的权限结果。对缺少授权的账号先重新连接再重试订阅。线上验证应覆盖文字与媒体接收、24 小时内的文字回复、重复/回声抑制，以及 24 小时后经批准的人工客服回复。入站媒体链接可能过期；附件打不开时请到 Instagram 查看。出站媒体与新的自动回复流程不在本版本范围内。

### Instagram（直连，通过 Instagram 登录）

Instagram（直连）连接器使用 **Instagram API with Instagram Login**——与上面基于 Facebook 登录的连接器是两套独立的 OAuth 流程。它支持**专业** Instagram 账号（Business 或 Creator），**不需要**关联 Facebook 主页。

> **账号类型要求：** 自 2024-12-04 Instagram Basic Display API 下线后，个人账号没有 API 访问权限。用户必须先把账号转为专业账号（免费，IG 设置 → *账号类型和工具* → *切换为专业账号*）。

1. 在同一个 Meta 应用里进入 **Use cases**，添加 **「Instagram API」** 用例
2. 在 **API setup with Instagram Login** 里记下 **Instagram App ID** 与 **Instagram App Secret**（与 Facebook 的 App ID/Secret 不同）
3. 进入 **Permissions and features** 添加权限：
   - `instagram_business_basic`、`instagram_business_content_publish`、`instagram_business_manage_comments`、`instagram_business_manage_messages`、`instagram_business_manage_insights`
4. 在 **API setup with Instagram Login → Step 4: Set up Instagram business login** 点 **Set up**，添加回调地址（必须完全一致，含结尾斜杠）：
   ```
   {APP_URL}/social-accounts/callback/instagram_login/
   ```
5. 在 **API setup with Instagram Login → Step 3: Configure webhooks** 设置：
   - **Callback URL：** `{APP_URL}/webhooks/instagram_login/`
   - **Verify token：** `.env` 里 `INSTAGRAM_LOGIN_WEBHOOK_VERIFY_TOKEN` 的值（任意随机串；先生成并写入环境变量再点 Verify and save）。验证通过后订阅 `messages`、`comments`、`mentions`。
6. 设置环境变量：
   ```
   PLATFORM_INSTAGRAM_APP_ID
   PLATFORM_INSTAGRAM_APP_SECRET
   INSTAGRAM_LOGIN_WEBHOOK_VERIFY_TOKEN
   ```

### TikTok

1. 打开 [TikTok 开发者门户](https://developers.tiktok.com/)新建应用
2. 添加 **Login Kit** 与 **Content Posting API** 两个产品
3. 配置回调——用 `social1` 而不是 `tiktok`（TikTok 会拒绝包含其品牌名的地址）：
   ```
   {APP_URL}/social-accounts/callback/social1/
   ```
4. 必需 scope：`user.info.basic`、`video.publish`、`video.upload`、`video.list`
5. 注意 TikTok 使用 **Client Key**（不是 Client ID）。从应用面板复制 **Client Key** 与 **Client Secret**
6. 设置环境变量：
   ```
   PLATFORM_TIKTOK_CLIENT_KEY
   PLATFORM_TIKTOK_CLIENT_SECRET
   ```
7. 生产审核时，在 TikTok **Sandbox** 上录制演示视频，展示所申请的每个 scope 的实际使用。

### Google（YouTube、Google Business Profile）

YouTube 与 Google Business Profile 共用同一套 Google Cloud 凭据。

YouTube 分析使用原生频道报告：播放次数、总观看时长、平均观看比例、点赞、评论、分享与新增订阅。7/30/90 天窗口按太平洋时区的日历日计算，截止到昨天。缺失的报告保持不可用；不会用生命周期总量反推每日缺口。YouTube 不计算互动率。头部平均值取自整段报告，而不是每日百分比的平均。

已有的 YouTube 连接保留其授权，无需迁移重连。新连接与主动续期会记录授权的用户。断开 YouTube、删除该授权用户、或请求删除组织，会立即移除 YouTube 连接与已复制的 API 数据，包括评论与发布错误通知的副本。原创帖子与已上传媒体仍保留；其他组织数据仍适用 14 天删除宽限期。取消组织删除需要重新连接 YouTube。

每日 YouTube 合规任务会检查各连接状态下的授权与留存视频是否存在，包括超过 90 天的视频。已复制的资料/评论在第 25 天刷新，第 29 天仍取不到则移除。已授权的统计历史保留 180 天；当前生命周期统计同样要求已验证的授权与视频存在。撤销会在本地清理提交后尝试；瞬时失败进入加密发件箱，七天后过期。

按年龄的自动强制执行默认关闭，直到 staging 计数与 worker 执行经过复核（`YOUTUBE_COMPLIANCE_ENFORCEMENT=false`）。显式删除请求与确认的永久授权拒绝仍会触发立即清理。启用强制前请阅读 [YouTube 审计实现与上线说明](development_specs/youtube-audit-remediation.md)。Intelligence 不在本次整改范围内。

1. 打开 [Google Cloud Console](https://console.cloud.google.com/)新建项目（或选择已有项目）
2. 在 **APIs & Services → Library** 启用：
   - **YouTube Data API v3**（YouTube）
   - **YouTube Analytics API**（原生 YouTube 频道报告）
   - **My Business Account Management API**、**My Business Business Information API**、**Google My Business API**（Google Business Profile）
3. 在 **APIs & Services → Credentials** 创建 **OAuth 2.0 Client ID**（类型：Web application）
4. 在 **Authorized redirect URIs** 添加：
   ```
   {APP_URL}/social-accounts/callback/youtube/
   {APP_URL}/social-accounts/callback/google_business/
   ```
5. 复制 **Client ID** 与 **Client Secret**
6. 必需 scope：
   - **YouTube：** `https://www.googleapis.com/auth/youtube.upload`、`https://www.googleapis.com/auth/youtube.readonly`、`https://www.googleapis.com/auth/youtube.force-ssl`、`https://www.googleapis.com/auth/yt-analytics.readonly`
   - **Google Business Profile：** `https://www.googleapis.com/auth/business.manage`
7. 设置环境变量：
   ```
   PLATFORM_GOOGLE_CLIENT_ID
   PLATFORM_GOOGLE_CLIENT_SECRET
   ```

### Pinterest

1. 打开 [Pinterest 开发者门户](https://developers.pinterest.com/)新建应用
2. 在应用设置里添加回调：
   ```
   {APP_URL}/social-accounts/callback/pinterest/
   ```
3. 复制 **App ID** 与 **App Secret**
4. 必需 scope：`user_accounts:read`、`boards:read`、`boards:write`、`pins:read`、`pins:write`
5. 设置环境变量：
   ```
   PLATFORM_PINTEREST_APP_ID
   PLATFORM_PINTEREST_APP_SECRET
   ```

### Bluesky

无需注册开发者应用。用户输入自己的 Bluesky 句柄与一个 **App Password** 即可连接：

1. 登录 [Bluesky](https://bsky.app/)
2. 进入 **Settings → Privacy and Security → App Passwords**
3. 新建一个应用专用密码，在 wanchurk-studio 里连接账号时填入

### Mastodon

无需注册开发者应用。用户连接账号时，wanchurk-studio 会在对应实例上自动注册一个 OAuth 应用。用户只需输入实例地址（例如 `mastodon.social`）。

### DEV.to

无需注册开发者应用。用户输入个人 **API key** 即可连接：

1. 登录 [DEV.to](https://dev.to/)，打开 **[Settings → Extensions](https://dev.to/settings/extensions)**
2. 在 **DEV Community API Keys** 填一个描述（例如 `wanchurk-studio`），点 **Generate API Key**
3. 复制生成的 key，在 wanchurk-studio 里连接账号时填入

帖子以 DEV.to 文章形式发布（标题 + Markdown 正文）。该 key 可随时在同一设置页吊销。

## 收件箱：回填历史消息

渠道概览见[支持平台](#支持平台)。能否获取消息还需逐项核对平台和授权范围。

回填历史消息（例如最近 7 天）：

```bash
python manage.py backfill_inbox --days 7
```

参数：
- `--days N` —— 回填天数（默认 7）
- `--platform NAME` —— 只回填某个平台（例如 `facebook`、`youtube`、`tiktok`）
- `--account-id UUID` —— 只回填某个账号

对 Facebook 而言，这能取回该 Page 帖子最近 30 天的评论——在修好一个从未投递的 Webhook 之后特别有用，因为故障期间的评论本来是无从看到的：

```bash
python manage.py backfill_inbox --platform facebook --days 30
```

## 收件箱：诊断收不到消息的 Facebook Page

当某个 Page 的评论始终进不了收件箱，或帖子的首条评论不出现，原因通常是某个权限没授到、或 Webhook 从未配置——这两者在应用内部都看不出来。直接问 Meta：

```bash
python manage.py diagnose_facebook --account-id <uuid>
```

它会报告令牌实际获得的 scope（缺 `pages_manage_engagement` 就是首条评论失败的原因）、哪个应用订阅了该 Page 以及订阅了哪些字段（评论走 `feed`）、以及评论是否可读。加 `--subscribe` 可就地修复缺失的 Page 订阅，加 `--json` 输出便于粘贴进事故记录。

<a id="integration-reference"></a>
## 面向 Agent 的 API 与 MCP

wanchurk-studio 提供 REST API 与 MCP（Model Context Protocol）服务，便于 Agent 与脚本读取分析、管理素材、创建或排期帖子。两者共用同一套认证、权限模型、限流与审计日志。按你的客户端选择协议即可。

**Base URL：** `{APP_URL}/api/v1/`（例如 `https://studio.example.com/api/v1/`）

### 认证

先在工作区内查看可用权限，只授予客户端所需范围。优先使用 OAuth 授权。使用 API 密钥时，通过客户端的安全存储和 HTTPS 请求头传递，不写入网址、终端历史或版本库。`GET /api/v1/me/` 可核对调用方身份和工作区权限。

权限键：`create_posts`、`publish_directly`、`upload_media`、`view_analytics`、`use_inbox`、`reply_from_inbox`。每个端点要求相应权限，缺失返回 `403`。

### 限流

| 范围 | 上限 |
|---|---|
| 每 key 写入 | 120 / 分钟 |
| 每 key 读取 | 300 / 分钟 |
| 每工作区合计 | 1000 / 分钟 |
| 每 key 全部调用 | 1,000 / 小时 |
| 每 key 全部调用 | 20,000 / 天 |

小时与日上限把 REST 与 MCP 调用合并计算（每条 JSON-RPC 消息，含 `ping` 与 `tools/list`），按固定 UTC 小时与 UTC 日统计。被 `429` 拒绝的调用不计入。限流响应（`429`）含 `tier`（`per_key_hourly`、`per_key_daily` 等）以及 `Retry-After`、`X-RateLimit-Limit`、`X-RateLimit-Remaining` 头；小时与日上限的 `Retry-After` 是窗口重置所需时间。

不要比数据变化更快地轮询。Studio 每 5 分钟同步收件箱、每小时同步分析，因此比 5 分钟更频繁地 `GET /inbox/`、或比每小时更频繁地取分析，只会拿到同样的数据并浪费额度。

### REST 端点

| 方法 | 路径 | 用途 | 权限 |
|---|---|---|---|
| `GET` | `/me` | 查看调用方范围与工作区权限 | — |
| `GET` | `/accounts` | 列出已连接社媒账号 | — |
| `POST` | `/posts` | 创建草稿或已排期帖子 | `create_posts`（排期还需 `publish_directly`） |
| `GET` | `/posts/{post_id}` | 读取单帖 | — |
| `PATCH` | `/posts/{post_id}` | 更新草稿字段 | `create_posts` |
| `POST` | `/posts/{post_id}/schedule` | 为草稿排期 | `create_posts` + `publish_directly` |
| `POST` | `/posts/{post_id}/cancel` | 把已排期帖子退回草稿 | `create_posts` |
| `GET` | `/analytics/accounts/{account_id}` | 账号分析摘要（7/30/90 天窗口） | `view_analytics` |
| `GET` | `/analytics/posts/{post_id}` | 单帖分析，含逐平台指标 | `view_analytics` |
| `POST` | `/media` | 上传媒体文件（multipart） | `upload_media` |
| `GET` | `/media/{media_id}` | 获取单个素材 | — |
| `GET` | `/media` | 列出素材（筛选、分页） | — |
| `GET` | `/inbox` | 列出收件箱消息（按状态/类型/账号筛选，分页） | `use_inbox` |
| `GET` | `/inbox/{message_id}` | 读取单条消息及其回复串 | `use_inbox` |
| `POST` | `/inbox/{message_id}/replies` | 起草回复（`send: true` 立即投递） | `use_inbox`（发送还需 `reply_from_inbox`） |
| `PATCH` | `/inbox/replies/{reply_id}` | 编辑草稿回复 | `use_inbox` |
| `POST` | `/inbox/replies/{reply_id}/send` | 投递草稿回复到平台 | `reply_from_inbox` |
| `DELETE` | `/inbox/replies/{reply_id}` | 丢弃草稿回复 | `use_inbox` |
| `POST` | `/mcp` | 面向 MCP 客户端的 JSON-RPC 2.0 端点 | — |

创建帖子、上传媒体与创建收件箱回复都支持 `idempotency_key`（或 `Idempotency-Key` 头）以安全重试。

对收件箱回复创建，重放同一 key 与请求会返回原始响应，不会新建或重复发送。创建即发送失败时的响应同样会重放；请从消息串里取出保留下来的失败回复，再用 `/inbox/replies/{reply_id}/send` 重试投递。

### MCP 工具

MCP 服务位于 `POST {APP_URL}/api/v1/mcp`，通过 Streamable HTTP 使用 JSON-RPC 2.0，实现标准 `initialize`、`tools/list`、`tools/call` 与 `ping` 方法。工具如下：

| 工具 | 用途 | 权限 |
|---|---|---|
| `list_accounts` | 列出该 API key 可操作的社媒账号 | — |
| `create_draft` | 创建草稿（文案、标题、媒体、首条评论、可选建议发布时间） | `create_posts` |
| `schedule_post` | 一步创建并排期 | `create_posts` + `publish_directly` |
| `schedule_draft` | 为已有草稿排期 | `create_posts` + `publish_directly` |
| `get_post` | 读取帖子聚合状态与逐平台状态 | — |
| `list_posts` | 按最新排序列出帖子，支持状态筛选与游标分页 | — |
| `cancel_post` | 把已排期帖子退回草稿 | `create_posts` |
| `search_media` | 按查询、类型、标签或文件夹查找素材 | — |
| `get_media` | 按 ID 获取单个素材 | — |
| `upload_media` | 上传小的 base64 文件（原始 ≤ 1 MB）。更大的文件请用 REST `POST /media`。 | `upload_media` |
| `get_account_analytics` | 滚动 7–90 天窗口的账号分析 | `view_analytics` |
| `get_post_analytics` | 单帖的逐平台指标（可安全用于草稿轮询） | `view_analytics` |
| `list_inbox_messages` | 列出收件箱条目（评论、提及、私信、评价）及其回复串 | `use_inbox` |
| `get_inbox_message` | 读取单条收件箱消息及其回复串 | `use_inbox` |
| `create_reply_draft` | 为收件箱消息起草回复（保存，不发送） | `use_inbox` |
| `update_reply_draft` | 替换草稿（或失败）回复的正文 | `use_inbox` |
| `discard_reply_draft` | 删除草稿（或失败）回复 | `use_inbox` |
| `send_reply` | 投递回复（`reply_id`，或 `message_id` + `body` 起草并发送） | `reply_from_inbox` |

### 连接 MCP 客户端

在支持 OAuth 的客户端添加 `{APP_URL}/api/v1/mcp`，在浏览器中检查站点、工作区及权限后自行确认。支持 PKCE 的客户端可通过服务发现获取授权信息。先运行 `tools/list` 查看提供的工具，再使用只读工具。存回复草稿和实际发送是两个不同操作。

## 技术栈

| 层 | 技术 |
|-------|-----------|
| 后端 | Django 5.x |
| 前端 | Django 模板、HTMX、Alpine.js |
| 样式 | Tailwind CSS 4（via django-tailwind） |
| 数据库 | PostgreSQL 16+ |
| 后台任务 | django-background-tasks（无需 Redis） |
| 认证 | django-allauth（邮箱 + Google OAuth） |
| 媒体 | Pillow（图片）、FFmpeg（视频） |
| 部署 | Docker、Gunicorn、Caddy |

## 故障排查

**Docker：`postgres` 容器 unhealthy**
`docker compose up` 后等 10–15 秒让健康检查通过再重试命令。用 `docker compose logs postgres` 查看日志。

**`python manage.py migrate` 报连接错误**
确认 PostgreSQL 正在运行且健康。Docker 下 `docker compose ps` 应显示 postgres 为 "healthy"；本地下请确认 `.env` 里的 `DATABASE_URL` 与实际一致。

**Tailwind 样式改动不生效**
确认 Tailwind 监听在运行：`cd theme/static_src && npm run start`。仍不更新就 `npm run build` 完整重建。

**OAuth 回调报「redirect URI mismatch」**
平台上注册的回调必须与 `{APP_URL}/social-accounts/callback/{platform}/` 完全一致。检查 `.env` 的 `APP_URL` 与你访问的地址是否一致（包括 `http`/`https` 与端口）。

**Threads：报「No app ID was provided in the request」（错误 `4476002`）**
Threads 用自己的 App ID，不是 Facebook 的。从 **Use cases → Access the Threads API → Settings** 取 `PLATFORM_THREADS_APP_ID` / `PLATFORM_THREADS_APP_SECRET`，并在同一面板注册 `{APP_URL}/social-accounts/callback/threads/`——Facebook 登录的回调列表不覆盖 Threads。详见 [Meta](#meta-connect) 一节。

**后台任务没跑（帖子不发布）**
确认 worker 在运行：`python manage.py run_studio_worker`。Docker 下看 `docker compose logs worker`。

**帖子一直卡在「发布中」**
正常情况下不该停留。`confirm_pending_publishes` 每 60 秒运行一次并结清该状态：异步发布（TikTok 先接收上传再转码）会向平台确认，按平台给出的原因标记为已发布或失败；worker 在发布中途死掉的帖子会在 `PUBLISHER_STALE_PUBLISHING_TIMEOUT` 之后判为失败，从而重新可编辑、可重试。系统不会自动重发——无法区分「平台从未收到」与「平台已接收但我们崩溃前没记下」，而线上账号上的重复视频无法撤回。还有一种情况被刻意单独处理：平台已接收上传，但我们问不到结果，扫描会在 `PUBLISHER_UNCONFIRMED_TIMEOUT`（默认 6 小时）内持续核对，若始终得不到答案，则把帖子判为失败，文案提示用户**先到账号上确认再决定是否重发**，而不是直接重试——帖子可能已经在线。如果超过这个时间还卡在「发布中」，说明 worker 没在跑（见上）或被反复杀掉——检查它的内存。

**生产环境上传的图片 404（Instagram/Facebook/Pinterest 发帖失败）**
`STORAGE_BACKEND=local` 时 `/media/` 必须可被公网访问。检查 `SERVE_MEDIA` 未设为 `false`（除非反向代理在同一路径提供 `MEDIA_ROOT`），并确认 `MEDIA_ROOT` 在持久化卷上。这些平台会在服务端抓取附件地址，那里的 404 会导致发布失败，不只是缩略图裂开。

</details>

## 贡献

开发环境、编码规范与提交 PR 的方式见 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 安全

报告安全漏洞见 [SECURITY.md](SECURITY.md)，请勿开公开 issue。

## 许可证

[AGPL-3.0](LICENSE) —— 详见 LICENSE。
