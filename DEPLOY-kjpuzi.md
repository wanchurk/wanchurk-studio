# Studio 部署清单 · Deployment checklist

[English guide](README.md#self-host) · [中文说明](README.zh-CN.md#self-host) · [官网 / Website](https://wanchurk-studio.com/)

这份清单供自行部署使用。下文的 `studio.example.com` 是示例域名，请替换为你控制的 HTTPS 站点。官网地址不是自托管实例的回调地址。

For a self-hosted installation, substitute your own HTTPS origin for `studio.example.com`. Register callbacks on that origin, not on the hosted Studio site.

## 1. 首次部署 · First installation

- 使用同一版本的 Web、任务进程和迁移代码。部署前备份数据库和媒体，并验证备份可读。新站先用独立的空库和存储目录。
- Keep the web, worker and migration code on compatible revisions. Back up the database and media before upgrading. Start a new installation with its own database and storage.
- 在部署环境中设置 `APP_URL`、`ALLOWED_HOSTS` 和 `CSRF_TRUSTED_ORIGINS`，使用生产设置并关闭调试。让反向代理保留真实主机名和 HTTPS 信息。仅向外开放必要的入口，数据库和内部应用端口不对公网开放。
- Set the public origin, allowed hosts and trusted origins in the runtime environment. Use production settings with debugging off. Forward the original host and HTTPS scheme through a trusted proxy. Keep application and database ports private.
- 另行注入密钥、加密材料和应用凭据。重新部署时保留原有加密材料，避免已连接账号无法读取。不要提交环境文件、数据库备份、账号信息或调试日志。
- Inject secrets through your deployment environment. Retain the original encryption material on upgrades. Keep environment files, backups, account data and debug logs out of version control.

## 2. 检查 · Verification

以下命令用于已经完成配置的环境。使用与实际部署相同的 Compose 文件组合，先审查迁移计划，再按部署流程执行。不要把完整的 Compose 配置打印到共享日志。

Run these checks on a configured instance, using the same Compose files as the deployment. Review the migration plan before applying it. Never print resolved configuration to shared logs.

```sh
docker compose -f docker-compose.yml -f docker-compose.prod.yml exec app python manage.py check --deploy
docker compose -f docker-compose.yml -f docker-compose.prod.yml exec app python manage.py showmigrations --plan
curl --fail --silent --show-error https://studio.example.com/health/
```

检查登录页、CSS 和登录后的工作区。用测试账号保存草稿并重开，确认其他工作区看不到它。逐一核对回调地址、队列和投递记录，不要通过向真实用户发送消息来验证部署。

Check sign-in, styles and workspace navigation. Reopen a test draft and confirm that it is private to its workspace. Verify callback origins and job status without sending messages to real users.

## 3. 回退 · Rollback

保留前一版镜像、路由和私有运行配置。若验证失败，停止本批切换，核对数据库兼容性，再恢复受影响的组件。不要用旧备份直接覆盖上线后的新增数据。

Retain the previous images, routing and private runtime configuration. If verification fails, stop the rollout, check schema compatibility and restore only the affected components. Do not overwrite newer data with an older snapshot.
