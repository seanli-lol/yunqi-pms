#!/usr/bin/env bash
# 云栖 PMS · MySQL 自动备份
#
# 做什么：用 mysqldump 导出一份逻辑备份（单事务一致性快照），gzip 压缩后落到
#         $BACKUP_DIR，并按保留策略清理过期文件；失败时保留现场并返回非 0。
# 怎么用：
#   手动         ./scripts/backup.sh
#   定时（cron） 0 3 * * * /path/to/repo/scripts/backup.sh >> "$HOME/backups/backup.log" 2>&1
#
# 可调环境变量（都有默认值）：
#   BACKUP_DIR            备份目录（默认 $HOME/backups）
#   KEEP_DAYS             本地保留天数（默认 14 天；每天一份，够回滚两周）
#   BACKUP_PREFIX         文件名前缀（默认 pms）
#   COMPOSE_FILE          compose 文件路径（默认仓库根的 docker-compose.yml）
#   WEBDAV_BACKUP_ENABLED 坚果云 WebDAV 上传开关：auto（默认，存在 .webdav-backup.env 或
#                         WEBDAV_USERNAME 时启用）| on | off
#   WEBDAV_ENV_FILE       WebDAV 配置文件（默认 scripts/.webdav-backup.env）
#   WEBDAV_STRICT         云端上传失败是否返回非 0：on（默认）| off（仅打告警）
#   PYTHON_BIN            Python 解释器（默认 python3）
#
# 设计取舍：
#   - 走 `docker compose exec` 而不是宿主机 mysql 客户端：宿主机不必装客户端，
#     且口令由容器环境变量提供，不落到命令行/进程表（--defaults 之外的泄露面）。
#   - --single-transaction：InnoDB 一致性快照，不锁表，白天手动跑也不影响前台开单。
#   - 备份成功后立刻校验（gzip -t + 是否含 CREATE TABLE），空文件/截断文件当失败处理
#     —— 一个 0 字节的"备份"比没有备份更危险，它会让人以为有退路。
set -euo pipefail
# 备份文件含客户姓名、手机号与账务数据，强制仅属主可读写（600/700）
umask 077

BACKUP_DIR="${BACKUP_DIR:-$HOME/backups}"
KEEP_DAYS="${KEEP_DAYS:-14}"
BACKUP_PREFIX="${BACKUP_PREFIX:-pms}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
COMPOSE_FILE="${COMPOSE_FILE:-$REPO_DIR/docker-compose.yml}"
MYSQL_SERVICE="${MYSQL_SERVICE:-mysql}"

ts() { date +%Y%m%d-%H%M%S; }

log() { printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"; }

die() {
  log "ERROR: $*"
  exit 1
}

mkdir -m 700 -p "$BACKUP_DIR"

STAMP="$(ts)"
OUT="$BACKUP_DIR/${BACKUP_PREFIX}-${STAMP}.sql.gz"
TMP="$OUT.part"

log "开始备份 → $OUT"

# 1) 导出 + 压缩。通过 MYSQL_PWD 环境变量传递口令，避免 -p 出现在进程表（ps aux / /proc/cmdline）中。
if ! docker compose -f "$COMPOSE_FILE" exec -T "$MYSQL_SERVICE" \
      sh -c 'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" exec mysqldump -uroot \
             --single-transaction --quick --routines --triggers \
             --default-character-set=utf8mb4 "$MYSQL_DATABASE"' \
      | gzip -9 > "$TMP"; then
  rm -f "$TMP"
  die "mysqldump 失败（容器未运行？磁盘满？）"
fi

# 2) 校验：能解压 + 含建表语句 + 体积合理。空备份当失败处理。
gzip -t "$TMP" 2>/dev/null || { rm -f "$TMP"; die "备份文件 gzip 校验失败（文件损坏）"; }

SIZE_BYTES="$(stat -c %s "$TMP" 2>/dev/null || stat -f %z "$TMP")"
if [ "$SIZE_BYTES" -lt 1024 ]; then
  rm -f "$TMP"
  die "备份文件仅 ${SIZE_BYTES} 字节，判定为空备份"
fi

# 用 grep -c 读完整个流而非 grep -q：set -o pipefail 下，解压超 64KB 时 grep -q 提前退出会触发 gzip SIGPIPE(141) 误判
TABLE_COUNT="$(gzip -dc "$TMP" | grep -c '^CREATE TABLE' || true)"
if [ "${TABLE_COUNT:-0}" -lt 1 ]; then
  rm -f "$TMP"
  die "备份内容不含 CREATE TABLE，判定无效"
fi

mv "$TMP" "$OUT"

# 3) 记录一行人能读的摘要（单次解压统计表数与关键表 INSERT 数，避免空表 grep 返回 1 触发 pipefail 崩溃）
SUMMARY="$BACKUP_DIR/${BACKUP_PREFIX}-${STAMP}.summary.txt"
{
  echo "backup: ${BACKUP_PREFIX}-${STAMP}.sql.gz"
  echo "time:   $(date -Iseconds)"
  echo "size:   ${SIZE_BYTES} bytes"
  echo "tables: ${TABLE_COUNT}"
  gzip -dc "$OUT" | awk '
    BEGIN {
      split("hotels rooms reservations guests payments folio_items users", tbls, " ")
      for (i in tbls) cnt[tbls[i]] = 0
    }
    /^INSERT INTO `/ {
      line = $0
      sub(/^INSERT INTO `/, "", line)
      sub(/`.*$/, "", line)
      if (line in cnt) cnt[line]++
    }
    END {
      for (i = 1; i <= length(tbls); i++) {
        printf "  %s: %d INSERT statements\n", tbls[i], cnt[tbls[i]]
      }
    }
  '
} > "$SUMMARY"

log "完成：$(du -h "$OUT" | cut -f1)  ${TABLE_COUNT} 张表"

# 4) 清理过期备份（按修改时间，同时清掉配对的 summary）
DELETED=0
while IFS= read -r -d '' old; do
  rm -f "$old"
  rm -f "${old%.sql.gz}.summary.txt"
  DELETED=$((DELETED + 1))
done < <(find "$BACKUP_DIR" -maxdepth 1 -type f -name "${BACKUP_PREFIX}-*.sql.gz" \
              -mtime +"$KEEP_DAYS" -print0)

[ "$DELETED" -gt 0 ] && log "清理过期备份 ${DELETED} 份（保留 ${KEEP_DAYS} 天）"

log "本地备份完成。当前本地保留 $(find "$BACKUP_DIR" -maxdepth 1 -type f -name "${BACKUP_PREFIX}-*.sql.gz" | wc -l | tr -d ' ') 份"

# 5) 坚果云 WebDAV 异地备份：检测到配置即自动同步缺失文件并清理云端超期备份
WEBDAV_BACKUP_ENABLED="${WEBDAV_BACKUP_ENABLED:-auto}"
WEBDAV_ENV_FILE="${WEBDAV_ENV_FILE:-$SCRIPT_DIR/.webdav-backup.env}"
WEBDAV_STRICT="${WEBDAV_STRICT:-on}"
PYTHON_BIN="${PYTHON_BIN:-python3}"

SHOULD_UPLOAD=0
case "$WEBDAV_BACKUP_ENABLED" in
  off|0|false|no|OFF|FALSE|NO)
    SHOULD_UPLOAD=0
    ;;
  on|1|true|yes|ON|TRUE|YES)
    SHOULD_UPLOAD=1
    ;;
  *)
    if [ -f "$WEBDAV_ENV_FILE" ] || [ -n "${WEBDAV_USERNAME:-}" ]; then
      SHOULD_UPLOAD=1
    fi
    ;;
esac

if [ "$SHOULD_UPLOAD" -eq 1 ]; then
  log "开始同步备份到坚果云 WebDAV…"
  if ! WEBDAV_ENV_FILE="$WEBDAV_ENV_FILE" "$PYTHON_BIN" "$SCRIPT_DIR/webdav_backup.py" \
        sync-dir "$BACKUP_DIR" --prefix "$BACKUP_PREFIX"; then
    if [ "$WEBDAV_STRICT" = "off" ] || [ "$WEBDAV_STRICT" = "0" ] || [ "$WEBDAV_STRICT" = "false" ]; then
      log "WARN: 坚果云 WebDAV 异地备份失败（已保留本地校验通过的备份，WEBDAV_STRICT=off 忽略非 0 返回）"
    else
      die "坚果云 WebDAV 异地备份失败（本地备份 $OUT 已完整保留，请检查日志与配置）"
    fi
  fi
else
  log "跳过坚果云 WebDAV 上传（未发现 $WEBDAV_ENV_FILE 且未配置 WEBDAV_USERNAME，或 WEBDAV_BACKUP_ENABLED=off）"
fi
