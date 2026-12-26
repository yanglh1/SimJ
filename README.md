# simJ 正式版

simJ 帮你在 Android 手机上管理多张 SIM 卡与 eSIM，记录号码的保号周期，在到期前收到提醒。正式版适合日常使用。想提前体验新功能，可以同时安装预览版。

**[下载 v4.1.2 · ARM64 APK](https://github.com/yanglh1/SimJ/releases/download/v4.1.2/SimJ-4.1.2-arm64.apk)**　|　[本版说明](https://github.com/yanglh1/SimJ/releases/tag/v4.1.2)　|　[历史版本](https://github.com/yanglh1/SimJ/releases)　|　[体验预览版](https://github.com/yanglh1/simj-preview#readme)

## 安装与更新

| 项目 | 正式版 |
| --- | --- |
| 版本 | v4.1.2（4102） |
| 设备 | Android 8.0 及以上，ARM64（arm64-v8a） |
| 安装文件 | `SimJ-4.1.2-arm64.apk` |
| 包名 | `com.sansim.app` |

本版对齐订阅页顶栏交互（跟随系统/浅色/深色主题菜单、网络状态、3D 地球、LPA 解析器/读卡器/资产统计独立弹窗），新增紧凑卡片布局与批量选择操作，完善资产统计货币选择与排序并修复底部裁切。仅支持 32 位或 x86 的设备请保留兼容的旧版本。

1. 升级前先导出 JSON 备份，另行妥善保存云端 API Key。
2. 点击上方下载链接，或在发布页的 **Assets** 中选择 `.apk` 文件。源码压缩包不能安装到手机上。
3. 同一渠道、同一签名的新版可以覆盖安装。两个渠道可同时安装，本地数据各自独立。

App 的「检查更新」仍从[本仓库的 Releases](https://github.com/yanglh1/SimJ/releases)读取正式版更新。手动更新也可使用[最新正式版发布页](https://github.com/yanglh1/SimJ/releases/latest)。

<details>
<summary>核对 v4.1.2 安装包的 SHA-256</summary>

```text
07ec7a1aac23f79c3d88562ed3544d4cacc1510202bc3f3b2ca2f574cbcd92cd
```

Windows 可在下载目录运行 `Get-FileHash .\SimJ-4.1.2-arm64.apk -Algorithm SHA256`，核对结果与上方数值是否一致。

</details>

## 主要功能

- **管理号码**　按保号周期跟踪到期日，搜索、排序或批量管理号码，使用 JSON 或 CSV 导入导出数据。
- **管理 eSIM**　通过扫码、相册或手动输入添加配置。内置 eSIM、USB 读卡和 VoWiFi 功能取决于设备、卡片及运营商支持。
- **同步与提醒**　使用本地通知，或自建服务同步号码、恢复备份，配置 Telegram 和邮件提醒。

## 自建云端备份与提醒

**[Python 部署与恢复教程](simjiang-reminder-deploy-guide.md)**　|　[Python 服务](server/simjiang-reminder/)　|　[Go 部署与迁移教程](server/simj-go/README.md)

1. [下载云端服务和教程](https://github.com/yanglh1/SimJ/archive/refs/heads/main.zip)，解压后进入项目根目录。首次部署可按 Python 教程安装服务、配置启动前备份和 HTTPS 反向代理。已有兼容的 Python 服务可以继续使用。
2. 在 App 的「云端提醒」中填写自己的 HTTPS 地址，例如 `https://reminder.yourdomain.com`。注册后保存 API Key，多台设备同步时使用同一个 Key。
3. 测试连接后再开启同步。需要恢复时，先导出当前数据，再到「云端备份」选择要恢复的记录。服务器管理员也可以用 [backup.sh](server/simjiang-reminder/backup.sh) 创建数据库快照。

请勿公开 API Key、数据库、备份或 eSIM 激活信息。自动云端通知需要单独在服务端配置发送凭据。

## 仓库范围与反馈

本仓库公开云端备份与提醒服务的源码、自建教程和 Android 安装包。Android 客户端源码已转为私有维护。历史版本的 APK 仍可从发布页下载，标签下的源码压缩包仅包含公开资料。

[提交使用反馈](https://github.com/yanglh1/SimJ/issues) 时请注明版本、设备和复现步骤，并遮挡手机号、二维码及其他个人信息。
