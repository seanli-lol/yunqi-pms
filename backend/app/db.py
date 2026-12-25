"""数据库：引擎、会话、模型基类 + 轻量通用迁移（SQLite / MySQL 两方言通用）+ PII 存量回填"""
from sqlalchemy import Integer, create_engine, event, inspect, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import DATABASE_URL
from app.security import decrypt_field, encrypt_field, hash_id_last4, hash_id_number

# check_same_thread 是 SQLite 专属参数，MySQL（PyMySQL）不认识，按方言条件传入
_is_sqlite = DATABASE_URL.startswith("sqlite")
_engine_kwargs: dict = {
    "connect_args": {"check_same_thread": False} if _is_sqlite else {},
    "pool_pre_ping": True,
}
if not _is_sqlite:
    _engine_kwargs["pool_recycle"] = 1800
engine = create_engine(DATABASE_URL, **_engine_kwargs)

if _is_sqlite:
    @event.listens_for(engine, "connect")
    def _sqlite_on_connect(dbapi_conn, _conn_record):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA busy_timeout=5000")
        cur.close()
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# 轻量迁移：create_all 只建新表不改旧表，存量库缺列时在此补齐。
# 新增列时同步登记到 _MIGRATION_COLUMNS（幂等：已有列会跳过）。
_MIGRATION_COLUMNS = [
    ("room_types", "hourly_price", "INTEGER NOT NULL DEFAULT 0"),
    ("reservations", "stay_type", "VARCHAR(10) NOT NULL DEFAULT 'normal'"),
    ("reservations", "hours", "INTEGER NOT NULL DEFAULT 0"),
    ("reservations", "actual_check_out", "DATE NULL"),
    # 钟点房到时提醒：实际入住时刻（DATETIME 含时分秒），办理入住写入、撤销入住清空
    ("reservations", "actual_check_in", "DATETIME NULL"),
    ("guests", "id_number", "VARCHAR(40) NOT NULL DEFAULT ''"),
    # 证件号盲索引（完整号 + 后 4 位 HMAC-SHA256，不落明文）
    ("guests", "id_number_hash", "VARCHAR(64) NOT NULL DEFAULT ''"),
    ("guests", "id_number_last4_hash", "VARCHAR(64) NOT NULL DEFAULT ''"),
    ("payments", "remark", "VARCHAR(120) NOT NULL DEFAULT ''"),
    # OTA 同步：外部渠道订单号（「单号#间序号」），手工开单为 NULL
    ("reservations", "external_ref", "VARCHAR(64) NULL"),
    # 会话版本号：登出/停用/改角色递增，使旧 JWT 立即作废
    ("users", "token_version", "INTEGER NOT NULL DEFAULT 0"),
]

# 列类型放宽：仅 MySQL 执行 MODIFY（SQLite 不强制 VARCHAR 长度，无需处理）。
# (table, column, 目标长度, 完整列 DDL)——当前列长度更短时执行，幂等。
_MIGRATION_ALTERTYPES = [
    ("guests", "id_number", 120, "VARCHAR(120) NOT NULL DEFAULT ''"),  # 证件号密文（enc1: ~69 字符）
]

# 金额列改型（INT → DECIMAL(12,2)，保留到分）：仅 MySQL 执行 MODIFY，存量整数数据自动保值。
# 幂等守卫用「反射类型仍是整型才改」——不能复用上面 _MIGRATION_ALTERTYPES 的 .length 判断
# （MySQL 反射出的 INTEGER 类型对象没有 .length 属性，会 AttributeError）；改完反射出
# DECIMAL 不再命中 isinstance(Integer)，重复启动直接跳过。SQLite 无 MODIFY，靠类型亲和
# 按实存值返回（模型层 Numeric(asdecimal=False) 读出即 float），测试库无需改列。
_MIGRATION_ALTERTYPES_NUMERIC = [
    ("room_types", "base_price", "DECIMAL(12,2) NOT NULL DEFAULT 0"),
    ("room_types", "hourly_price", "DECIMAL(12,2) NOT NULL DEFAULT 0"),
    ("reservations", "rate", "DECIMAL(12,2) NOT NULL DEFAULT 0"),
    ("folio_items", "amount", "DECIMAL(12,2) NOT NULL DEFAULT 0"),
    ("payments", "amount", "DECIMAL(12,2) NOT NULL DEFAULT 0"),
]

# 复合索引补齐（SQLite / MySQL 通用；已有同名索引时跳过，幂等）
_MIGRATION_INDEXES = [
    ("guests", "ix_guest_hotel_phone", ("hotel_id", "phone")),
    ("guests", "ix_guest_hotel_id_hash", ("hotel_id", "id_number_hash")),
    ("guests", "ix_guest_hotel_id_last4", ("hotel_id", "id_number_last4_hash")),
    ("reservations", "ix_res_hotel_status_ci", ("hotel_id", "status", "check_in")),
    ("reservations", "ix_res_hotel_dates", ("hotel_id", "check_in", "check_out")),
    ("reservations", "ix_res_hotel_room_status", ("hotel_id", "room_id", "status", "check_in")),
    ("reservations", "ix_res_hotel_guest_status", ("hotel_id", "guest_id", "status")),
    ("reservations", "ix_res_checkin", ("check_in",)),
    ("folio_items", "ix_folio_hotel_cat_created", ("hotel_id", "category", "created_at")),
    ("operation_logs", "ix_oplog_hotel_obj_time", ("hotel_id", "object_type", "object_id", "created_at")),
    ("operation_logs", "ix_oplog_hotel_time", ("hotel_id", "created_at")),
    ("ota_alerts", "ix_ota_alert_hotel_resolved", ("hotel_id", "resolved_at")),
]


def run_db_migrations() -> None:
    """列存在性用 SQLAlchemy inspector 探测（SQLite/MySQL 通用），ALTER 语句两方言兼容。"""
    insp = inspect(engine)
    with engine.begin() as conn:
        for table, column, ddl in _MIGRATION_COLUMNS:
            if not insp.has_table(table):
                continue  # 防御：create_all 之前不会发生，存量库缺表时跳过
            cols = {c["name"] for c in insp.get_columns(table)}
            if column not in cols:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))
        if engine.dialect.name == "mysql":
            for table, column, target_len, ddl in _MIGRATION_ALTERTYPES:
                if not insp.has_table(table):
                    continue
                col = next((c for c in insp.get_columns(table) if c["name"] == column), None)
                if col and (col["type"].length or 0) < target_len:
                    conn.execute(text(f"ALTER TABLE {table} MODIFY {column} {ddl}"))
            for table, column, ddl in _MIGRATION_ALTERTYPES_NUMERIC:
                if not insp.has_table(table):
                    continue
                col = next((c for c in insp.get_columns(table) if c["name"] == column), None)
                if col and isinstance(col["type"], Integer):
                    conn.execute(text(f"ALTER TABLE {table} MODIFY {column} {ddl}"))
        # 复合索引幂等补齐（新建表已由 create_all 建好，这里服务存量库升级）
        existing_idx_cache: dict[str, set[str]] = {}
        for table, idx_name, cols in _MIGRATION_INDEXES:
            if not insp.has_table(table):
                continue
            if table not in existing_idx_cache:
                existing_idx_cache[table] = {ix["name"] for ix in insp.get_indexes(table)}
            if idx_name not in existing_idx_cache[table]:
                col_sql = ", ".join(cols)
                conn.execute(text(f"CREATE INDEX {idx_name} ON {table} ({col_sql})"))
                existing_idx_cache[table].add(idx_name)


def backfill_encrypted_fields(db: Session) -> None:
    """存量明文证件号一次性加密回填（幂等：enc1: 前缀视为已加密跳过）。

    main.lifespan 在 ensure_seed 之前调用；密钥换掉的历史密文不在回填范围（解密交给 API 显式报错）。
    Guest 延迟导入：models.py 依赖本模块的 Base，模块级 import 会成环。
    """
    from app.models import Guest  # noqa: PLC0415

    rows = (db.query(Guest)
            .filter(Guest.id_number != "", ~Guest.id_number.like("enc1:%"))
            .all())
    for g in rows:
        g.id_number = encrypt_field(g.id_number, allow_prefixed=True)
    if rows:
        db.commit()


def backfill_guest_id_hashes(db: Session) -> None:
    """存量证件号盲索引一次性回填（幂等：仅处理有证件号但缺哈希的行）。"""
    from app.models import Guest  # noqa: PLC0415

    rows = (db.query(Guest)
            .filter(Guest.id_number != "", Guest.id_number_hash == "")
            .all())
    for g in rows:
        plain = decrypt_field(g.id_number)
        g.id_number_hash = hash_id_number(plain)
        g.id_number_last4_hash = hash_id_last4(plain)
    if rows:
        db.commit()


def backfill_user_hotels(db: Session) -> None:
    """存量员工补账号-酒店绑定行（幂等：已有绑定集的用户跳过）。

    main.lifespan 在 ensure_seed 之前调用；users.hotel_id 即主店恒在集合内，
    存量单店用户回填后仍只有 1 行，行为不变。UserHotel 延迟导入防成环（同上）。
    """
    from app.models import UserHotel  # noqa: PLC0415
    from app.models import User  # noqa: PLC0415

    existing = {row[0] for row in db.query(UserHotel.user_id).all()}
    rows = []
    for u in db.query(User).filter(User.hotel_id.isnot(None)).all():
        if u.id in existing:
            continue
        rows.append(UserHotel(user_id=u.id, hotel_id=u.hotel_id))
    if rows:
        db.add_all(rows)
        db.commit()
