# social-fetch MCP 跨机与腾讯云共享网关部署指南

`social-fetch-mcp` 将 `social-fetch` 封装为双传输 MCP Server：
- **本机 `stdio`**：无需公网端口，直接给本机 Codex / Claude / Cherry Studio 调用。
- **跨机 `streamable-http`**：遵循腾讯云共享网关规范（仅绑定 `127.0.0.1:8765`，由共享 Nginx 网关在 `80/443` 上通过 `/social-fetch-mcp/` 暴露），强制 Bearer Token 鉴权、Scope 分级（`social_fetch_raw` 仅限 `admin`）及按 Key 每日/单次预算硬止损。

---

## 1. 生成 API Key（不存明文，仅落盘 SHA-256）

```bash
# 为 Mika 个人多台设备生成 admin Key（含 social_fetch_raw 权限）
./scripts/social-fetch-mcp keygen --name mika-admin --role admin --daily-budget 30 --per-call-budget 5

# 未来对外开放时生成普通 user Key（不含 social_fetch_raw，独立日预算上限）
./scripts/social-fetch-mcp keygen --name partner-demo --role user --daily-budget 5 --per-call-budget 1.5
```

密钥哈希保存在 `~/.config/automationhub/social_fetch_mcp_keys.json`（`chmod 600`）。

---

## 2. 腾讯云 systemd 服务单元

文件：`/etc/systemd/system/social-fetch-mcp.service`

```ini
[Unit]
Description=social-fetch Remote MCP Server (Streamable HTTP)
After=network.target

[Service]
Type=simple
User=ubuntu
WorkingDirectory=/home/ubuntu/marketing_bot
Environment=PYTHONUNBUFFERED=1
ExecStart=/home/ubuntu/marketing_bot/.venv/bin/python -m insightbot.adaptive_brief.mcp_server \
  --transport streamable-http \
  --host 127.0.0.1 \
  --port 8765 \
  --base-path /social-fetch-mcp
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```

---

## 3. 腾讯云共享网关 Nginx 反向代理片段

挂在现有 `https://mika.wang` 的 `443` server 块内：

```nginx
location /social-fetch-mcp/ {
    proxy_pass http://127.0.0.1:8765/social-fetch-mcp/;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_buffering off;
    proxy_read_timeout 120s;
}
```

健康探活（免鉴权）：
```bash
curl -s https://mika.wang/social-fetch-mcp/healthz
# {"status": "ok", "service": "social-fetch-mcp", "version": "1.0.0"}
```

---

## 4. 客户端接入配置（任意机器）

### Remote Streamable HTTP（推荐跨机使用）
```json
{
  "mcpServers": {
    "social-fetch": {
      "url": "https://mika.wang/social-fetch-mcp/mcp",
      "headers": {
        "Authorization": "Bearer sf_<your_token>"
      }
    }
  }
}
```

### 本机 stdio（零延迟）
```json
{
  "mcpServers": {
    "social-fetch-local": {
      "command": "/Users/mikawang/Projects/InsightBot-signal-desk/scripts/social-fetch-mcp",
      "args": ["--transport", "stdio"]
    }
  }
}
```

---

## 5. 数据源边界说明

- `social-fetch-mcp` 全部通过正规商业数据 API（JustOneAPI / Rnote / TikHub / 极致了）取数，完全无状态、不依赖任何浏览器 Cookie，也不触碰千瓜席位（千瓜自动化已冻结以防账号风控封禁）。
