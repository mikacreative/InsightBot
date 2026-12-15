# InsightBot Control Tower 腾讯云部署与退役 Streamlit 手册

本文档说明如何在腾讯云（`ubuntu@111.229.166.6`）上线轻量 FastAPI Control Tower，升级无 `sudo` 多项目自适应调度器，并平滑替换原 Streamlit 控制台（`insightbot-web.service`）。

---

## 1. 升级云端代码与安装 FastAPI / Uvicorn

```bash
cd /home/ubuntu/insightbot-adaptive
git fetch origin feat/adaptive-brief-mvp
git checkout feat/adaptive-brief-mvp
git reset --hard origin/feat/adaptive-brief-mvp

.venv/bin/pip install -q "fastapi>=0.115.0" "uvicorn>=0.32.0"
.venv/bin/python -m compileall -q insightbot/control_tower insightbot/adaptive_brief
```

---

## 2. 启用零 `sudo` 多项目调度器（替代写死 10:30 的单项目 timer）

```bash
cd /home/ubuntu/insightbot-adaptive
sudo cp deploy/systemd/adaptive-brief-dispatch.service deploy/systemd/adaptive-brief-dispatch.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl disable --now adaptive-brief@sunlife.timer || true
sudo systemctl enable --now adaptive-brief-dispatch.timer
systemctl list-timers --all | grep adaptive-brief
```

确保 `~/.local/state/insightbot-adaptive/projects/sunlife/profile.yaml` 的 `schedule:` 包含 `enabled: true`、`hour: 10`、`minute: 30`；此后在 Web 端启停或调整时间仅原子写入 `profile.yaml`，无需 `sudo`。

---

## 3. 初始化控制台账号（`chmod 600`）

```bash
cd /home/ubuntu/insightbot-adaptive
# 创建主理人 Admin 账号（生成高强度随机密码并仅回显一次）
./scripts/insightbot-control-tower useradd --username mika --role admin --display-name "Mika" --generate-password

# 创建只读 Viewer 账号（仅限查看 sunlife 项目，看不到成本/报错/操控按钮）
./scripts/insightbot-control-tower useradd --username sunlife_viewer --role viewer --display-name "Sun Life 观察员" --projects sunlife --generate-password
```

---

## 4. 两步切流退役 Streamlit（零改 Nginx）

### 4.1 备份原 Streamlit drop-in 并切为 FastAPI Control Tower

```bash
sudo cp /etc/systemd/system/insightbot-web.service.d/20-localhost-gateway.conf \
        /etc/systemd/system/insightbot-web.service.d/20-localhost-gateway.conf.streamlit.bak

sudo tee /etc/systemd/system/insightbot-web.service.d/20-localhost-gateway.conf >/dev/null <<'UNIT'
[Service]
WorkingDirectory=/home/ubuntu/insightbot-adaptive
Environment=PYTHONPATH=/home/ubuntu/insightbot-adaptive
Environment=CONTROL_TOWER_BOT_DIR=/home/ubuntu/marketing_bot
Environment=CONTROL_TOWER_BASE_PATH=/insightbot
ExecStart=
ExecStart=/home/ubuntu/insightbot-adaptive/.venv/bin/python -m insightbot.control_tower.cli serve --host 127.0.0.1 --port 8501 --base-path /insightbot
UNIT

sudo systemctl daemon-reload
sudo systemctl restart insightbot-web.service
sleep 2
systemctl is-active insightbot-web.service insightbot-scheduler.service social-fetch-mcp.service adaptive-brief-dispatch.timer
curl -fsS http://127.0.0.1:8501/insightbot/healthz
curl -I -s http://127.0.0.1:8501 | head -n 3
curl -I -s https://mika.wang/insightbot/app/static/screen/Daily_brief.html | head -n 3
```

### 4.2 一键回滚至 Streamlit（若需应急回退）

```bash
sudo mv /etc/systemd/system/insightbot-web.service.d/20-localhost-gateway.conf.streamlit.bak \
        /etc/systemd/system/insightbot-web.service.d/20-localhost-gateway.conf
sudo systemctl daemon-reload
sudo systemctl restart insightbot-web.service
```

---

## 5. 未来新增任意外部抓取任务的接入协议

无需修改 Web 代码，只需让新任务把最新状态与只读摘要落盘至 `~/.local/state/insightbot-control/external_tasks/<task_id>.json`：

```json
{
  "task_id": "competitor_web_watch",
  "name": "竞品官网变动监测",
  "type_label": "网页监测",
  "enabled": true,
  "schedule_text": "每日 09:00",
  "last_status": "verified",
  "last_run_at": "2026-12-16T09:00:12+08:00",
  "next_run_at": "2026-12-17 09:00 CST",
  "latest_headline": "检测到友邦官网新增 1 篇产品页更新",
  "artifact_url": "https://mika.wang/...",
  "delivery_summary": "飞书内部群",
  "cost_30d_cny": 0.45,
  "config_sections": [
    {"title": "监测目标", "items": ["AIA HK 官网", "保诚 HK 官网"]}
  ]
}
```
