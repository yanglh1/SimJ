# SIMJ 4.0 预览版 Go 云端服务

此服务可选。使用 3086 的 Python 服务时，4.0 客户端无需修改云端设置。Go 服务沿用 SQLite v3、X-API-Key、recordMergeVersion 3 和原来的 /api 路径，支持注册、合并、覆盖、单卡与整表恢复、备份管理、到期提醒、Telegram 和 SMTP。旧 Python 实现保留在 [simjiang-reminder](../simjiang-reminder/)。

## 本地验证

在本目录执行以下命令。兼容测试使用 Python 3 和临时数据库，仅访问本机回环地址。通知测试使用模拟发送函数或空配置。

```sh
go mod verify
go test -count=1 ./...
go vet ./...
python3 compat_test.py
go test -bench . -benchmem ./...
CGO_ENABLED=0 go build -trimpath -o simj-go .
SIMJ_BASE="$PWD/data" SIMJ_REMINDERS=off ./simj-go
```

默认使用 `127.0.0.1:8787` 和 `/opt/simjiang-reminder/data.db`。本地检查可执行 `curl -fsS http://127.0.0.1:8787/api/status`。公网使用 HTTPS 反向代理，限制注册和通知测试接口的访问频率，在网络层限制服务的外发目的地址。请勿直接公开数据库目录、日志、密钥或 8787 端口。单次 POST 请求体上限为 32 MiB。

## 从 Python 切换与回退

1. 先用 `../simjiang-reminder/backup.sh` 做一致性备份。数据库中有敏感资料，请保护备份权限。若仍在使用早于 3086 的旧表结构，先按原部署说明用 3086 Python 服务完成迁移，再备份。
2. 用副本验证。将备份复制为独立目录中的 `data.db`，把 `SIMJ_BASE` 指向该目录，使用另一个 `SIMJ_PORT` 和 `SIMJ_REMINDERS=off`。此开关只停用周期任务，手动检查、邮件和 Telegram 测试仍可能发送通知。请用测试账号验证。
3. 正式切换时停用旧服务，再做一次最终备份。沿用原目录、时区、主机和端口，只运行一个实例。确认 `/api/status` 返回 schemaVersion 3，已认证的 `/api/sync` 返回 recordMergeVersion 3。核对号码数量、备份与提醒设置。
4. 回退时先停止 Go 服务，保留最新数据库副本，再让 3086 Python 服务使用当前 v3 数据库。只有确认需要恢复到旧时间点时才使用旧备份，以免覆盖新写入的数据。

## 通知与同步

- 保留 `SIMJ_HOST`、`SIMJ_PORT`、`SIMJ_BASE`、`SIMJ_REMINDER_HOUR` 和 `SIMJ_REMINDER_MINUTE`。默认每 30 分钟检查一次，使用本地时区。容器应显式配置 `TZ`。零天提前量只提醒当日到期号码。无号码 eSIM 不参与提醒。
- API Key、云提醒总开关及 Telegram、SMTP 凭据不随普通同步和备份下发。已有账号沿用服务端单独配置的凭据。测试接口只使用当前请求中的配置。邮件使用隐式 TLS 和 SMTP AUTH PLAIN，需要兼容的服务器。
- GET /api/sync 读取当前 revision。POST /api/sync 必须带 baseRevision，冲突时返回 409。重新获取并合并后再提交。每个账号保留最近 200 个自动备份。替换及恢复会在同一事务中保存恢复前的内容。
- 当前使用单 SQLite 连接串行执行事务，提醒的网络发送在事务外完成。大规模并发部署前请按真实数据量评估。

## 可选的容器部署

```sh
docker build -t simj-go:4.0-preview .
docker run -d --name simj-go --restart unless-stopped -p 127.0.0.1:8787:8787 \
  -e TZ=Asia/Shanghai -v simj-go-data:/data simj-go:4.0-preview
```

示例使用新数据卷。部署前请按实际提醒时区修改 TZ。若挂载现有目录，容器用户 65532 必须有权读写该目录及其中的 SQLite 文件。
