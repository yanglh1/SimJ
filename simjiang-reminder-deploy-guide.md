# simJ 云端提醒服务部署指南

本指南对应仓库中的当前 v3 服务端：`server/simjiang-reminder/server.py`。部署时直接使用仓库文件，不要从旧教程复制服务端源码。

## 1. 要求

- Linux
- Python 3.8 或更高版本
- 约 128 MB 内存
- 一个用于 HTTPS 反向代理的域名

服务端只使用 Python 标准库和 SQLite，不需要 pip 依赖。

## 2. 安装文件

在仓库根目录执行：

```bash
sudo install -d -m 700 /opt/simjiang-reminder
sudo install -m 600 server/simjiang-reminder/server.py /opt/simjiang-reminder/server.py
sudo install -m 700 server/simjiang-reminder/backup.sh /opt/simjiang-reminder/backup.sh
```

服务默认只监听 `127.0.0.1:8787`。可通过环境变量修改：

- `SIMJ_BASE`：数据目录，默认 `/opt/simjiang-reminder`
- `SIMJ_HOST`：监听地址，生产环境保持 `127.0.0.1`
- `SIMJ_PORT`：监听端口，默认 `8787`
- `SIMJ_BACKUP_KEEP`：备份保留数量，默认 `30`
- `SIMJ_REMINDER_HOUR`/`SIMJ_REMINDER_MINUTE`：缺少用户提醒时间时使用的默认值

## 3. systemd

创建 `/etc/systemd/system/simjiang-reminder.service`：

```ini
[Unit]
Description=simJ Cloud Reminder Service
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/opt/simjiang-reminder
Environment=SIMJ_BASE=/opt/simjiang-reminder
Environment=SIMJ_HOST=127.0.0.1
Environment=SIMJ_PORT=8787
ExecStartPre=/opt/simjiang-reminder/backup.sh
ExecStart=/usr/bin/python3 /opt/simjiang-reminder/server.py
Restart=always
RestartSec=3
NoNewPrivileges=true
PrivateTmp=true
ProtectHome=true
ReadWritePaths=/opt/simjiang-reminder

[Install]
WantedBy=multi-user.target
```

启动：

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now simjiang-reminder
sudo systemctl status simjiang-reminder
```

本机验证：

```bash
curl http://127.0.0.1:8787/api/status
```

健康接口不返回数据库路径、用户数或记录数。未提供有效 `X-API-Key` 时，通知状态布尔值一律为 `false`，不能据此判断某个用户的配置。

## 4. HTTPS 反向代理

App 只接受 HTTPS 的远程地址。不要把 `8787` 直接暴露到公网，也不要在 App 中使用未加密的 HTTP 公网地址。

Nginx 示例：

```nginx
server {
    listen 443 ssl;
    server_name reminder.yourdomain.com;

    ssl_certificate     /path/to/cert.pem;
    ssl_certificate_key /path/to/key.pem;

    location / {
        proxy_pass http://127.0.0.1:8787;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    }
}
```

完成反代后，App 中填写：

```text
https://reminder.yourdomain.com
```

## 5. App 配置

1. 填写 HTTPS 服务地址。
2. 点击生成 API Key，或把同一个 API Key 填入多台设备。
3. 点击“测试连接”。
4. 确认云端数据为空或已存在后，再选择同步/恢复方式。
5. 最后启用“云端提醒”和“自动同步”。

同步快照和云端备份不会包含 Telegram Bot Token、SMTP 用户名、SMTP 密码、收发件地址或云端 API Key。测试接口会临时使用请求中的渠道凭据，但不会持久化这些凭据。

### 自动通知配置与验证

一次性测试成功不代表后台已配置。自动通知使用当前 API Key 对应的服务端凭据。管理员可先备份数据库，在安装目录用服务账号运行 `python3 -B`，交互式执行下列代码。使用自定义数据目录时须先设置与服务相同的 `SIMJ_BASE`。仅在可信终端输入，提示时留空保留旧值，不要将真实凭据写进命令、日志或截图。

```python
import server as s
from getpass import getpass

def configure():
    key = s.clean_key(getpass('API Key: '))
    if not s.user_enabled(key):
        raise ValueError('无效或未启用的 Key')
    fields = ('botToken', 'chatId', 'smtpHost', 'smtpPort', 'smtpUser', 'smtpPass', 'smtpFrom', 'smtpTo')
    values = {name: getpass(name + ': ') for name in fields}
    updates = {name: value for name, value in values.items() if value.strip()}
    if 'smtpPort' in updates:
        if not updates['smtpPort'].isdigit() or not 1 <= int(updates['smtpPort']) <= 65535:
            raise ValueError('端口无效')
        updates['smtpPort'] = int(updates['smtpPort'])
    conn = s.db()
    try:
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            cfg = {**s.load_settings_dict(conn, key), **updates}
            s.upsert_settings_from_payload(conn, key, cfg)
        print(s.notification_status(cfg))
    finally:
        conn.close()

configure()
```

带有效 `X-API-Key` 请求 `GET /api/reminder-status`（App 使用）、`/api/status`、`/api/meta` 或 `/api/key-info`，可查看以下布尔值，不返回通知凭据：

- `telegramReady`：服务端 `botToken` 和 `chatId` 均已填写。`emailReady`：`smtpHost`、`smtpUser`、`smtpPass`、`smtpTo` 均已填写且端口有效；使用 SMTP SSL，端口默认 465，`smtpFrom` 默认使用 `smtpUser`。配置齐全不等于网络可达或凭据有效。
- `telegramEnabled`：`cloudTelegramEnabled` 和 `tgEnabled` 均开启。`emailEnabled`：`cloudEmailEnabled` 和 `smtpEnabled` 均开启。开关通过 App 同步；相应渠道必须同时启用、配置齐全，并且 `/api/reminder-status` 的总开关 `cloudEnabled` 为真才会发送。

## 6. 调度和失败重试

服务端每 30 分钟扫描一次，按服务进程所在时区，在提醒区间内的**每一天**达到用户设置的时分后才发送。`remindDays` 优先于兼容字段 `remind天`，`0` 表示仅到期当天，`remindHour=0`、`remindMinute=0` 表示午夜。发送发生在符合条件的扫描时，不保证整点；设置过于接近午夜可能错过当日扫描。`dueNow` 按日历天数统计，不代表已发送。成功按当天、号码记录、渠道和到期日去重；失败可在后续扫描重试。

`/api/check-now` 只跳过每日时分限制，不跳过提前天数、过期判断、开关和成功去重。`ok` 表示检查已执行，查看 `message` 和 `stats.configMissing`（已启用但缺配置的应发条数）、`stats.failed`（发送失败条数）确认结果。

手动检查当前 API Key：

```bash
curl -X POST https://reminder.yourdomain.com/api/check-now \
  -H 'X-API-Key: YOUR_API_KEY'
```

## 7. 备份和恢复

手动执行备份：

```bash
sudo /opt/simjiang-reminder/backup.sh
```

脚本使用 SQLite backup API，默认保留最近 30 份一致性快照。数据库文件不存在时，会从最近快照恢复。查看日志：

```bash
journalctl -u simjiang-reminder -f
```

恢复云端同步备份应优先通过 App 的云端备份页面完成。恢复前服务端会先创建 `pre-restore` 备份。

`number` 为 `""` 的 LPA 卡必须提供有效且唯一的字符串 `id` 以及非空白字符串 `smdp`、`activationCode`。无号码卡按 ID 区分，保留在同步和备份中，不参加号码到期提醒。完整同步数据、数据库和备份可能包含激活信息；不要公开或记录完整快照。数据库级备份还包含服务端通知凭据。

## 8. API 概览

| 路径 | 方法 | 认证 | 说明 |
|---|---|---|---|
| `/api/status` | GET | 可选 `X-API-Key` | 健康检查；认证后提供当前用户的渠道状态 |
| `/api/reminder-status` | GET | `X-API-Key` | 提醒总开关、渠道开关、配置状态和检查统计 |
| `/api/register` | POST | 无 | 注册 API Key |
| `/api/sync` | GET/POST | `X-API-Key` | 版本化快照同步 |
| `/api/reminder-enabled` | POST | `X-API-Key` | 修改服务端提醒开关 |
| `/api/backups` | GET | `X-API-Key` | 备份列表和详情 |
| `/api/restore-backup` | POST | `X-API-Key` | 恢复指定备份 |
| `/api/test-telegram` | POST | `X-API-Key` | 一次性 Telegram 测试 |
| `/api/test-email` | POST | `X-API-Key` | 一次性 SMTP 测试 |
| `/api/check-now` | POST | `X-API-Key` | 当前 Key 立即检查 |

## 9. 安全检查

- 只通过 HTTPS 暴露服务。
- 保持 `/opt/simjiang-reminder` 和备份目录权限为 `700`。
- 不要把 `data.db`、备份文件或通知凭据提交到 Git。
- 定期把备份复制到独立存储。
- API Key 泄露后应禁用旧 Key 并重新注册；当前服务没有公开的 Key 轮换接口。
- 升级服务端前先运行 `backup.sh`，再替换 `server.py`。

## 10. 故障排查

```bash
systemctl status simjiang-reminder
journalctl -u simjiang-reminder -n 100 --no-pager
ss -tlnp | grep 8787
curl http://127.0.0.1:8787/api/status
```

如果 App 报地址无效，检查是否填写了远程 HTTP 地址。远程地址必须是 HTTPS；HTTP 只用于服务器本机健康检查。