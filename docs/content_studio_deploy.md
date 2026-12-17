# Content Studio 部署与多租户接入指南

> **架构拓扑（Option 3 · 多租户单进程）**：独立 `content-studio.service` 监听 `127.0.0.1:8503`，通过共享 Nginx App Gateway 暴露于 `https://mika.wang/studio/<tenant_id>/`，并提供 `308` 永久重定向 `https://mika.wang/sunlife-studio/` → `https://mika.wang/studio/sunlife/`。
>
> **访问模型**：仅面向内部团队（`role: admin | editor`，严格按 `allowed_tenants` 隔离；不提供任何公开租户列表接口，访问不存在或无权租户一律返回 HTTP 404）。如需向外部撰稿人发料，内部编辑可在工作台顶栏一键点击 **「导出外发脱敏包 (.zip)」** 获取干净的脱敏参考包。

---

## 1. 服务与运行时隔离

| 项目 | 路径 / 值 | 说明 |
|---|---|---|
| 代码仓库 | `/home/ubuntu/insightbot-adaptive` | 复用现有 `.venv`（`fastapi`, `uvicorn`, `pyyaml`） |
| 监听地址 | `127.0.0.1:8503` | 严禁直接对公网开放端口 |
| 用户表（独立） | `~/.config/automationhub/content_studio_users.json` (`chmod 600`) | 与 Control Tower 用户表完全隔离 |
| Session 密钥 | `~/.config/automationhub/content_studio_secret.key` (`chmod 600`) | 首次启动自动生成 |
| Session Cookie | `cs_session` (`HttpOnly`, `SameSite=Lax`, `Path=/studio`) | 与 `ib_ct_session` 完全隔离 |
| 审计日志 | `~/.local/state/insightbot-content-studio/audit_log.jsonl` (`chmod 600`) | 记录登录、认领、工作流执行与外发包导出 |
| Sun Life KB | `/home/ubuntu/sunlife_agent_kb/` | 单一干净内部团队 KB（由本地 `scripts/export_sunlife_kb.py --push` 原子同步） |
| Sun Life Seeds | `~/.local/state/insightbot-adaptive/projects/sunlife/exports/seeds_latest.json` | 由上游 `insightbot.adaptive_brief` 生成，工作台认领同步写回 `memory.json["seed_claims"]` |

---

## 2. Systemd Unit (`/etc/systemd/system/content-studio.service`)

```ini
[Unit]
Description=InsightBot Multi-Tenant Content Studio Workbench
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=ubuntu
Group=ubuntu
WorkingDirectory=/home/ubuntu/insightbot-adaptive
Environment="PYTHONUNBUFFERED=1"
Environment="PYTHONPATH=/home/ubuntu/insightbot-adaptive"
ExecStart=/home/ubuntu/insightbot-adaptive/.venv/bin/python -m insightbot.content_studio.cli serve --host 127.0.0.1 --port 8503
Restart=always
RestartSec=3
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
```

启用与检查：

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now content-studio.service
systemctl is-active content-studio.service
curl -s http://127.0.0.1:8503/health
```

---

## 3. Nginx App Gateway 路由片段

在 `/etc/nginx/snippets/app-gateway-routes.conf` 中新增以下路由块（保留 `proxy_read_timeout 180s` 以覆盖 `/draft` RED 自动重写和 `/qc` 长文本调用）：

```nginx
# Branded shortcut for Sun Life team
location = /sunlife-studio {
    return 308 /studio/sunlife/;
}
location ^~ /sunlife-studio/ {
    return 308 /studio/sunlife/;
}

# Multi-tenant Content Studio (127.0.0.1:8503)
location ^~ /studio/ {
    proxy_pass http://127.0.0.1:8503;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_read_timeout 180s;
    proxy_send_timeout 180s;
    proxy_buffering off;
    add_header X-Robots-Tag "noindex, nofollow, noarchive" always;
}
```

校验并平滑重载：

```bash
sudo nginx -t && sudo systemctl reload nginx
```

---

## 4. Gateway Onboarding 模板 (`apps/content-studio.md`)

供 `/home/ubuntu/gateway-staging/apps/content-studio.md` 登记使用：

```markdown
# App: content-studio

- **Owner**: Mika (YGGBi)
- **Service**: `content-studio.service`
- **Upstream**: `http://127.0.0.1:8503`
- **Public Prefix**: `/studio/` (plus `308` alias `/sunlife-studio/` -> `/studio/sunlife/`)
- **Health Check**: `GET http://127.0.0.1:8503/health` -> `200 {"status":"ok","service":"content-studio"}`
- **Authentication**: Internal team cookie auth (`cs_session`, `Path=/studio`, `scrypt` + HMAC-SHA256, CSRF header `X-Content-Studio-CSRF: 1`, strict per-tenant 404 isolation)
- **Public Index Exposure**: None (`X-Robots-Tag: noindex, nofollow, noarchive`, zero public tenant list)
- **Proxy Timeouts**: `proxy_read_timeout 180s` (LLM editorial workflows)
- **Expected Memory**: ~60–75 MB RSS (single Uvicorn worker, multi-tenant)
```

---

## 5. 首次账号开通与上线冒烟校验

```bash
cd /home/ubuntu/insightbot-adaptive

# 1. 创建管理员账号（可访问全部租户）
./.venv/bin/python -m insightbot.content_studio.cli create-user \
  --username mika --display-name "Mika" --role admin --tenants "*" --generate-password

# 2. 创建 Sun Life 项目内部编辑账号（仅限 sunlife 租户）
./.venv/bin/python -m insightbot.content_studio.cli create-user \
  --username annie --display-name "Annie" --role editor --tenants "sunlife" --generate-password

# 3. 查看已配置账号（不输出密码哈希）
./.venv/bin/python -m insightbot.content_studio.cli list-users

# 4. 上线冒烟检查
curl -I -s https://mika.wang/sunlife-studio/ | grep -iE "HTTP/|location:|x-robots-tag:"
curl -I -s https://mika.wang/studio/sunlife/ | grep -iE "HTTP/|location:|x-robots-tag:"
curl -s https://mika.wang/studio/health
```

---

## 6. 未来接入第 2 个客户租户（零运维改动）

1. 在 `insightbot/content_studio/tenants/<client_id>/tenant.yaml` 添加一份配置（声明 `kb_dir`、`seeds_path`、`pillars`、`columns` 与 `linter_name`）。
2. 将脱敏后的知识库同步到 `/home/ubuntu/<client_id>_agent_kb/`。
3. 使用 `create-user --tenants "<client_id>"` 开通该项目组编辑账号。
4. `sudo systemctl restart content-studio.service` 即可直接访问 `https://mika.wang/studio/<client_id>/`，**无需新增端口、systemd unit 或修改 Nginx**。
