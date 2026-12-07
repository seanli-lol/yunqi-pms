# 数据库备份与恢复

两级备份，解决两个不同的问题：

| 层级 | 位置 | 触发 | 保留 | 解决的问题 |
|---|---|---|---|---|
| 服务器本地 | 服务器 `/home/deploy/backups/` | 服务器 cron，每天 03:00 UTC（北京 11:00） | 14 天 | 误删数据、误操作回滚 |
| **坚果云 WebDAV 异地（主）** | 坚果云 `/yunqi-pms-backups/` | 随服务器 `scripts/backup.sh` 自动同步 | 30 天（超期删除并由坚果云留存回收站；始终至少保留最新 1 份） | **服务器整机挂掉**，无需依赖个人电脑开机 |
| 本机拉取（可选应急） | 本机 `backups/` | 手动执行 `scripts/pull-backup.sh`（默认可停用 launchd） | 30 天 | 本地线下核验或双保险副本 |

服务器上的备份如果和服务器一起没了，就没有备份。所以必须有异地副本。

## 坚果云 WebDAV 配置（一次性，1 分钟搞定）

`scripts/webdav_backup.py` 基于标准 WebDAV 协议（RFC 4918），纯 Python 3 标准库实现（零第三方依赖，Ubuntu / macOS 宿主机开箱即用）。坚果云个人免费版免绑卡、国内直连快、应用密码长期有效不掉线，且手机/电脑坚果云 App 随时可直接查看和下载每日备份。

### 1. 在坚果云网页端生成应用密码

1. 登录坚果云网页版：https://www.jianguoyun.com
2. 点击右上角头像/账号 → **账户信息** → **安全选项**。
3. 滑到页面底部 **第三方应用管理** → 点击 **添加应用**，名称填 `yunqi-pms-backup` → 点击 **生成密码**。
4. 复制生成的**应用密码**（注意：**不是**坚果云登录密码）。

### 2. 在服务器创建私有配置文件

```bash
cd /home/deploy/yunqi-pms
cp scripts/.webdav-backup.env.example scripts/.webdav-backup.env
chmod 600 scripts/.webdav-backup.env
```

编辑 `scripts/.webdav-backup.env`，填入你的坚果云邮箱与应用密码：

```dotenv
WEBDAV_URL=https://dav.jianguoyun.com/dav/
WEBDAV_USERNAME=你的坚果云注册邮箱
WEBDAV_PASSWORD=刚才生成的应用密码
WEBDAV_REMOTE_DIR=/yunqi-pms-backups
WEBDAV_KEEP_DAYS=30
```

> `scripts/.webdav-backup.env` 已加入 `.gitignore`，**绝不会入库**。

### 3. 验收连通性与全链路测试

```bash
# 校验账号、应用密码并自动创建 /yunqi-pms-backups 目录
python3 scripts/webdav_backup.py check

# 手动触发一次完整备份 + 自动上传到坚果云
./scripts/backup.sh

# 查看坚果云目录里的备份文件（同时可在手机/电脑坚果云 App 确认）
python3 scripts/webdav_backup.py list
```

## 服务器挂了怎么恢复

在**任意一台有 Docker 的机器**上：

```bash
git clone git@github.com:seanli-lol/yunqi-pms.git
cd yunqi-pms

# 1. 造 .env（密钥从旧服务器的 .env 找，或重新生成）
cp .env.example .env 2>/dev/null || cp backend/.env.example backend/.env
# 编辑 .env：DB_ENGINE=mysql + 五项连接参数 + DATA_SECRET_KEY
# ⚠️ DATA_SECRET_KEY 必须是原来那把，否则存量证件号密文全部解不开

# 2. 起库
docker compose up -d mysql
# 等 docker compose ps 显示 mysql healthy

# 3. 从坚果云「yunqi-pms-backups」下载最新一份 pms-*.sql.gz，执行恢复
./scripts/restore.sh /path/to/pms-20261207-030001.sql.gz
# 会要求输入 yes 确认

# 4. 起前后端
docker compose up -d --build
```

## 日常操作

```bash
# 手动触发完整备份（本地导出校验 + 自动同步到坚果云 + 云端过期清理）
cd /home/deploy/yunqi-pms && ./scripts/backup.sh

# 仅校验坚果云 WebDAV 连通性与当前备份数量
python3 scripts/webdav_backup.py check

# 列出坚果云备份目录中的文件
python3 scripts/webdav_backup.py list

# 仅补传本地目录中缺失的备份到坚果云
python3 scripts/webdav_backup.py sync-dir "$HOME/backups"

# 预演云端 30 天过期清理（只打印不实际删除）
python3 scripts/webdav_backup.py prune --dry-run

# 看服务器备份与云端上传日志
ssh -i ~/.ssh/pms_deploy -p 22 deploy@YOUR_SERVER_IP 'tail -30 /home/deploy/backups/backup.log'
```

## 校验备份是否可用

每份备份都有配对的 `.summary.txt`，记录表数与关键表行数（也会一并上传到坚果云）：

```bash
cat "$HOME/backups"/pms-*.summary.txt | head -15
```

`backup.sh` 会在生成后立即校验（`gzip -t` + 是否含 `CREATE TABLE` + 体积下限），空备份或截断文件会被判定为失败且不会上传到云端；`webdav_backup.py` 上传完成后会通过标准 `PROPFIND Depth: 0` 读取 `<d:getcontentlength>` 核对云端字节数与本地一致——**没验证过的备份等于没有备份**。

## 定时任务

**服务器**（cron，本地备份 + 坚果云自动同步一步完成）：
```bash
crontab -l
# 0 3 * * * /home/deploy/yunqi-pms/scripts/backup.sh >> /home/deploy/backups/backup.log 2>&1
```

**停用旧本机定时拉取**（Mac 上已有坚果云接管异地备份后，建议卸载旧的 launchd 任务）：
```bash
launchctl unload ~/Library/LaunchAgents/com.yunqi.pms.backup-pull.plist
```

> `scripts/pull-backup.sh` 与 `scripts/com.yunqi.pms.backup-pull.plist` 仍保留在仓库中。如需手动从服务器拉一份到本机，随时可执行 `./scripts/pull-backup.sh`（连接参数放在已忽略的 `scripts/.pull-backup.env`）。

## 可调参数

- `backup.sh`：
  - `BACKUP_DIR`（默认 `$HOME/backups`）、`KEEP_DAYS`（本地保留默认 14）、`BACKUP_PREFIX`（默认 `pms`）
  - `WEBDAV_BACKUP_ENABLED`（默认 `auto`：检测到 `scripts/.webdav-backup.env` 或 `WEBDAV_USERNAME` 自动启用；设 `off` 可临时跳过上传）
  - `WEBDAV_STRICT`（默认 `on`：云端上传失败返回非 0 以便告警，且**绝不删除**已校验通过的本地备份；设 `off` 仅打告警不中断）
  - `WEBDAV_ENV_FILE`（默认 `scripts/.webdav-backup.env`）、`PYTHON_BIN`（默认 `python3`）
- `webdav_backup.py`（环境变量优先级高于 `scripts/.webdav-backup.env`）：
  - `WEBDAV_URL`（默认 `https://dav.jianguoyun.com/dav/`，也兼容任意标准 WebDAV 服务）
  - `WEBDAV_USERNAME` / `WEBDAV_PASSWORD`（必填：坚果云注册邮箱 + 第三方应用密码）
  - `WEBDAV_REMOTE_DIR`（默认 `/yunqi-pms-backups`）
  - `WEBDAV_KEEP_DAYS`（默认 `30`，超期删除且强制保留最新至少 1 份）

> `.gitignore` 已忽略 `backups/`、`*.sql.gz`、`*.summary.txt`、`scripts/.pull-backup.env`、`scripts/.webdav-backup.env`，备份文件与凭据**永远不会被 git 追踪**。
