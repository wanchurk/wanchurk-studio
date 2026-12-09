# 部署：wanchurk-studio.kjpuzi.com

面向域名 `wanchurk-studio.kjpuzi.com` 的部署手册。两条路径，取决于落在那台机器上。

## 现状事实（2026-12-09 实测）

| 项 | 值 |
|---|---|
| `wanchurk-studio.kjpuzi.com` | 已解析到 Cloudflare（104.21.74.23 / 172.67.153.109），走橙云代理 |
| `kjpuzi.com` | 同上，Cloudflare |
| `app.cncarbridge.com` | `43.161.236.127`，nginx/1.18.0（Ubuntu），已有 Studio 在跑 |
| 到 `43.161.236.127:22` 的 SSH | 端口可达，但本机**没有可用的私钥/ssh-agent 身份**，进不去 |

因为 `kjpuzi.com` 在 Cloudflare 后面，源站 IP 对外不可见——要么复用 `43.161.236.127`，要么换一台新机器。

---

## 路径 A：复用 43.161.236.127（nginx 已有 80/443）

**不能**直接跑仓库自带的 Caddy 服务（会抢 80/443）。做法：只起 app/worker/postgres，把 app 绑到回环端口，nginx 做 vhost + TLS。

### A1. 拉代码

```bash
ssh <user>@43.161.236.127
sudo mkdir -p /srv/wanchurk-studio && sudo chown "$USER" /srv/wanchurk-studio
git clone https://github.com/wanchurk/wanchurk-studio /srv/wanchurk-studio
cd /srv/wanchurk-studio
git log --oneline -1        # 应为 main 最新提交
```

### A2. 环境变量

```bash
cp .env.example .env
```

必须改这些（其余按需）：

```dotenv
DJANGO_SETTINGS_MODULE=config.settings.production
SECRET_KEY=<openssl rand -hex 48 生成>
ENCRYPTION_KEY_SALT=<openssl rand -hex 32 生成>
DEBUG=false
ALLOWED_HOSTS=wanchurk-studio.kjpuzi.com
APP_URL=https://wanchurk-studio.kjpuzi.com
DATABASE_URL=postgres://postgres:<强密码>@postgres:5432/wanchurk_studio
STORAGE_BACKEND=local
SECURE_PROXY_SSL_HEADER=HTTP_X_FORWARDED_PROTO,true
CSRF_TRUSTED_ORIGINS=https://wanchurk-studio.kjpuzi.com
```

> 放在 nginx 后面时 `SECURE_PROXY_SSL_HEADER` 与 `CSRF_TRUSTED_ORIGINS` 是必需的，否则 Django 认为请求是 http、CSRF 校验失败，登录会被踢。

### A3. 用 override 去掉 Caddy 并只绑回环

新建 `docker-compose.kjpuzi.yml`：

```yaml
services:
  app:
    ports: []
    expose:
      - "8000"
  caddy:
    profiles: ["never"]      # 不启动 Caddy，80/443 归 nginx
```

启动：

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml -f docker-compose.kjpuzi.yml up -d --build
docker compose ps
```

如果要让 nginx 通过宿主机端口反代，把 `app` 的端口改成 `127.0.0.1:8010:8000`（只绑回环，不对外）。

### A4. nginx vhost

`/etc/nginx/sites-available/wanchurk-studio.kjpuzi.com`：

```nginx
server {
    listen 80;
    server_name wanchurk-studio.kjpuzi.com;

    client_max_body_size 1024m;      # 仓库允许 1 GB 上传

    location / {
        proxy_pass http://127.0.0.1:8010;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 300s;
        proxy_request_buffering off;   # 大文件直传，不落 nginx 临时盘
    }
}
```

```bash
sudo ln -s /etc/nginx/sites-available/wanchurk-studio.kjpuzi.com /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
```

TLS：Cloudflare 橙云在边缘已经有证书，源站这一段选**一条**：
- **推荐**：Cloudflare SSL 模式设为 `Full (strict)`，源站用 certbot 签一张：
  `sudo certbot --nginx -d wanchurk-studio.kjpuzi.com`
- 临时：模式设 `Flexible`（源站 http），**不要长期这样用**。

### A5. 首次初始化

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml -f docker-compose.kjpuzi.yml exec app python manage.py migrate --noinput
docker compose ... exec app python manage.py createsuperuser
```

`migrate` 是硬要求：`composer.0024_composer_account_group` 不跑，编辑器 500。

---

## 路径 B：新机器（独占 80/443，用仓库自带 Caddy）

```bash
git clone https://github.com/wanchurk/wanchurk-studio /srv/wanchurk-studio
cd /srv/wanchurk-studio && cp .env.example .env
# 同上改 .env，另加：
#   APP_DOMAIN=wanchurk-studio.kjpuzi.com
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build
docker compose exec app python manage.py createsuperuser
```

Caddy 自动申请证书。**但** `kjpuzi.com` 在 Cloudflare 橙云后面时，Caddy 的 HTTP-01 会被 Cloudflare 挡住拿不到证书：先把该记录设为**灰云（DNS only）**签完证书再开橙云，或改用 Cloudflare Origin Certificate。

---

## DNS（Cloudflare 侧）

| 类型 | 名称 | 内容 | 代理 |
|---|---|---|---|
| A | `wanchurk-studio` | `<源站 IPv4>` | 橙云 |

现在这条记录**已经存在且已解析**（指向 Cloudflare 边缘）——只需确认它的源站 IP 指向你要部署的那台机器。

---

## 部署后验证（逐条都能复制跑）

```bash
H=https://wanchurk-studio.kjpuzi.com

# 1. 存活与跳转
curl -sS -o /dev/null -w '%{http_code}\n' $H/            # 期望 302 → /accounts/login/

# 2. 静态与 CSS（新类的样式在构建产物里，容器构建时 collectstatic）
curl -sS -o /dev/null -w '%{http_code}\n' $H/static/css/dist/styles.css   # 期望 200

# 3. 登录页可渲染
curl -sS $H/accounts/login/ | grep -c 'csrfmiddlewaretoken'   # 期望 ≥1

# 4. 迁移是否跑过（编辑器页需登录，先看 API 是否在线）
curl -sS -o /dev/null -w '%{http_code}\n' $H/api/v1/me/   # 期望 401（未带 key 才对）

# 5. 密钥鉴权两形态（把 $API_KEY 换成新签发的 sk_live_ key）
API_KEY=sk_live_...
curl -sS -H "Authorization: Bearer $API_KEY" $H/api/v1/me          # 期望 200
curl -sS "$H/api/v1/me/?api_key=$API_KEY"                          # 期望 200
curl -sS -o /dev/null -w '%{http_code}\n' http://wanchurk-studio.kjpuzi.com/api/v1/me/  # 期望 401（明文头被拒）
```

浏览器里再确认四件事：
1. 编辑器账号行下方有「分组 + 新建分组」与「FACEBOOK 主页发布方式」两行；
2. 各列表有「反选」；
3. 深色模式下这些控件不发白、字体与页面一致（右上角头像菜单切主题）；
4. 设置 → API 文档 能打开，点复制按钮能复制到 curl。

---

## 回滚

```bash
cd /srv/wanchurk-studio
git log --oneline -5        # 找到上一个好提交
git checkout <sha>
docker compose -f docker-compose.yml -f docker-compose.prod.yml [-f docker-compose.kjpuzi.yml] up -d --build
```

迁移是向前兼容的（本次只新增表），回滚代码不需要回滚数据库。
