"""安全：密码哈希（PBKDF2，无外部依赖）、JWT 签发/校验、刷新令牌、PII 字段静态加密"""
import base64
import hashlib
import hmac
import os
import secrets
from datetime import datetime, timedelta, timezone

import jwt
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.config import DATA_SECRET_KEY, JWT_EXPIRE_HOURS, JWT_SECRET

_ITERATIONS = 60_000
_MAX_PASSWORD_LEN = 256
# 虚拟哈希串：用户不存在时执行一次等耗时哈希，减少用户名枚举时序差
_DUMMY_HASH = f"{'0' * 32}${'0' * 64}"


def hash_password(password: str) -> str:
    salt = os.urandom(16).hex()
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), _ITERATIONS).hex()
    return f"{salt}${digest}"


def verify_password(password: str, stored: str) -> bool:
    if not password or len(password) > _MAX_PASSWORD_LEN:
        return False
    try:
        salt, expected = stored.split("$", 1)
    except ValueError:
        return False
    calc = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), _ITERATIONS).hex()
    return hmac.compare_digest(calc, expected)


def dummy_verify_password(password: str) -> None:
    """用户不存在时的虚拟校验，平衡响应耗时"""
    verify_password((password or "")[:_MAX_PASSWORD_LEN], _DUMMY_HASH)


# ---- PII 字段静态加密（客人证件号）：AES-256-GCM，密钥来自 DATA_SECRET_KEY ----
# 目标：数据库泄露时证件号不可读（密钥只在应用配置，不落库）。API 层解密后仍返回明文
# （客户页明文口径不变），所以这是纯存储侧改造，前端零改动。enc1: 版本前缀为将来换钥留口。
_ENC_PREFIX = "enc1:"
_cached_aead: tuple[str, AESGCM] | None = None


def _field_aead() -> AESGCM:
    """按当前 DATA_SECRET_KEY 缓存 AESGCM 实例，避免全表解密时重复 SHA-256 派生。"""
    global _cached_aead
    if _cached_aead is None or _cached_aead[0] != DATA_SECRET_KEY:
        key = hashlib.sha256(DATA_SECRET_KEY.encode()).digest()
        _cached_aead = (DATA_SECRET_KEY, AESGCM(key))
    return _cached_aead[1]


def encrypt_field(plain: str, *, allow_prefixed: bool = False) -> str:
    """明文 → `enc1:` + base64(nonce ‖ 密文+GCM tag)。空值原样返回。

    allow_prefixed=False（默认）：即使外部输入自带 `enc1:` 前缀也正常加密，
    防止恶意输入毒化库内数据导致 decrypt_field 全店 500；仅存量回填传 True。"""
    if not plain:
        return plain
    if allow_prefixed and plain.startswith(_ENC_PREFIX):
        return plain
    nonce = os.urandom(12)
    sealed = _field_aead().encrypt(nonce, plain.encode(), None)
    return _ENC_PREFIX + base64.b64encode(nonce + sealed).decode()


def decrypt_field(stored: str) -> str:
    """`enc1:` 密文 → 明文。无前缀（存量明文/空串）原样返回；解密失败显式抛错不静默。"""
    if not stored.startswith(_ENC_PREFIX):
        return stored
    try:
        raw = base64.b64decode(stored[len(_ENC_PREFIX):])
        if len(raw) < 28:  # 12 字节 nonce + 16 字节 GCM tag
            raise ValueError("密文长度非法")
        nonce, sealed = raw[:12], raw[12:]
        return _field_aead().decrypt(nonce, sealed, None).decode()
    except Exception as exc:
        raise ValueError("字段密文解密失败：DATA_SECRET_KEY 与加密时不一致或密文已损坏") from exc


def mask_id_number(value: str) -> str:
    """证件号日志脱敏：保留前 3 后 4，中间固定 ***——操作日志与库同泄露面，不落明文。"""
    if not value:
        return value
    if len(value) <= 7:
        return "*" * len(value)
    return f"{value[:3]}***{value[-4:]}"


def hash_id_number(plain: str) -> str:
    """完整证件号盲索引（HMAC-SHA256，大小写归一）：用于 O(log N) 查重与完整号精确搜索。"""
    cleaned = (plain or "").strip().upper()
    if not cleaned:
        return ""
    return hmac.new(
        DATA_SECRET_KEY.encode(),
        f"id_hash:{cleaned}".encode(),
        hashlib.sha256,
    ).hexdigest()


def hash_id_last4(plain: str) -> str:
    """证件号后 4 位盲索引（HMAC-SHA256，大小写归一）：长度 < 4 返回空串，支持按尾号 4 位走索引检索。"""
    cleaned = (plain or "").strip().upper()
    if len(cleaned) < 4:
        return ""
    return hmac.new(
        DATA_SECRET_KEY.encode(),
        f"id_last4:{cleaned[-4:]}".encode(),
        hashlib.sha256,
    ).hexdigest()


def create_token(user_id: int, hotel_id: int | None, role: str, name: str, token_version: int = 0) -> str:
    payload = {
        "sub": str(user_id),
        "hotel_id": hotel_id,
        "role": role,
        "name": name,
        "ver": token_version,
        "exp": datetime.now(timezone.utc) + timedelta(hours=JWT_EXPIRE_HOURS),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm="HS256")


def decode_token(token: str) -> dict:
    payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
    return payload


def new_refresh_token() -> str:
    """不透明随机串（非 JWT）：DB 只存哈希，泄露库不等于泄露令牌"""
    return secrets.token_urlsafe(32)


def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()
