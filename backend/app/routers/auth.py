"""认证：账号密码直登（员工默认主店，绑定多店登录后切换）+ 滑块验证码 + 刷新令牌续期"""
import hashlib
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import or_
from sqlalchemy.orm import Session

import app.captcha as captcha
from app.config import JWT_EXPIRE_HOURS, REFRESH_TOKEN_DAYS, ROLE_LABELS
from app.deps import bound_hotel_ids, get_current_user
from app.db import get_db
from app.models import Hotel, RefreshToken, User
from app.schemas import (
    CaptchaConfigResult,
    CaptchaResult,
    CaptchaVerifyBody,
    CaptchaVerifyResult,
    LoginBody,
    LoginResult,
    RefreshBody,
    RefreshResult,
    UserInfo,
)
from app.security import create_token, dummy_verify_password, hash_token, new_refresh_token, verify_password

router = APIRouter(prefix="/api/auth", tags=["auth"])

_rate_lock = threading.Lock()
_MAX_RATE_KEYS = 10000
# 简易登录限流：每 IP 每分钟最多 10 次尝试（演示级防护，生产建议接入 Redis/网关）
_login_attempts: dict[str, deque] = defaultdict(lambda: deque(maxlen=10))
# 单账号失败限流：每账号每分钟最多 15 次失败尝试（抵御多 IP 分布式撞库）
_account_fails: dict[str, deque] = defaultdict(lambda: deque(maxlen=15))
# 验证码出图单独限流：每 IP 每分钟 30 次（防止刷图耗 CPU）
_captcha_hits: dict[str, deque] = defaultdict(lambda: deque(maxlen=30))
# 验证码校验独立限流：每 IP 每分钟 20 次（防止暴力碰撞坐标或刷轨迹）
_captcha_verify_hits: dict[str, deque] = defaultdict(lambda: deque(maxlen=20))
# 刷新接口限流：每 IP 每分钟 30 次
_refresh_hits: dict[str, deque] = defaultdict(lambda: deque(maxlen=30))

# 刷新令牌轮换宽限期：旧令牌换新后 60s 内仍可用（多标签页并发续期不互相踢下线）
_REFRESH_GRACE_SECONDS = 60


def _throttled(store: dict[str, deque], key: str, limit: int) -> bool:
    now = time.time()
    with _rate_lock:
        if len(store) > _MAX_RATE_KEYS:
            for k in [k for k, v in list(store.items()) if not v or now - v[-1] > 60]:
                store.pop(k, None)
        q = store[key]
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= limit:
            return True
        q.append(now)
        return False


def _record_account_fail(username: str) -> None:
    if not username:
        return
    now = time.time()
    with _rate_lock:
        if len(_account_fails) > _MAX_RATE_KEYS:
            for k in [k for k, v in list(_account_fails.items()) if not v or now - v[-1] > 60]:
                _account_fails.pop(k, None)
        q = _account_fails[username]
        while q and now - q[0] > 60:
            q.popleft()
        q.append(now)


def _account_throttled(username: str) -> bool:
    if not username:
        return False
    now = time.time()
    with _rate_lock:
        q = _account_fails.get(username)
        if not q:
            return False
        while q and now - q[0] > 60:
            q.popleft()
        if not q:
            _account_fails.pop(username, None)
            return False
        return len(q) >= 15


def _clear_account_fails(username: str) -> None:
    with _rate_lock:
        _account_fails.pop(username, None)


def _rate_limited(ip: str) -> bool:
    return _throttled(_login_attempts, ip, 10)


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _client_fingerprint(request: Request) -> str:
    """绑定出题/验证/登录三环节的客户端指纹（IP + UA 哈希），防止跨端中继票据"""
    ip = _client_ip(request)
    ua = request.headers.get("user-agent", "")
    return hashlib.sha256(f"{ip}|{ua}".encode()).hexdigest()[:16]


def _issue_refresh(db: Session, user: User) -> str:
    """签发刷新令牌：DB 只落哈希，返回明文给客户端；顺手清理该用户已过期或吊销超 24h 的旧记录防表膨胀。"""
    now = datetime.now()
    stale_revoked_before = now - timedelta(hours=24)
    (
        db.query(RefreshToken)
        .filter(
            RefreshToken.user_id == user.id,
            or_(
                RefreshToken.expires_at < now,
                RefreshToken.revoked_at < stale_revoked_before,
            ),
        )
        .delete(synchronize_session=False)
    )
    raw = new_refresh_token()
    db.add(RefreshToken(
        user_id=user.id,
        token_hash=hash_token(raw),
        expires_at=now + timedelta(days=REFRESH_TOKEN_DAYS),
    ))
    return raw


def _login_result(db: Session, user: User, hotel_name: str | None) -> LoginResult:
    refresh_raw = _issue_refresh(db, user)
    db.commit()
    return LoginResult(
        token=create_token(user.id, user.hotel_id, user.role, user.name, user.token_version or 0),
        refresh_token=refresh_raw,
        expires_in=JWT_EXPIRE_HOURS * 3600,
        user=UserInfo(
            id=user.id,
            name=user.name,
            username=user.username,
            role=user.role,
            role_label=ROLE_LABELS.get(user.role, user.role),
            hotel_id=user.hotel_id,
            hotel_name=hotel_name,
            hotel_ids=[] if user.role == "platform_admin" else bound_hotel_ids(db, user),
        ),
        hotel_name=hotel_name,
    )


@router.get("/captcha/config", response_model=CaptchaConfigResult)
def get_captcha_config():
    """轻量探测后端是否启用滑块验证码（不触发出图与限流）"""
    return CaptchaConfigResult(enabled=captcha.enabled())


@router.get("/captcha", response_model=CaptchaResult)
def get_captcha(request: Request):
    if not captcha.enabled():
        return CaptchaResult(enabled=False)
    ip = _client_ip(request)
    if _throttled(_captcha_hits, ip, 30):
        raise HTTPException(429, "请求过于频繁，请稍后再试")
    return CaptchaResult(enabled=True, **captcha.new_challenge(ip, _client_fingerprint(request)))


@router.post("/captcha/verify", response_model=CaptchaVerifyResult)
def verify_captcha(body: CaptchaVerifyBody, request: Request):
    ip = _client_ip(request)
    if _throttled(_captcha_verify_hits, ip, 20):
        raise HTTPException(429, "验证过于频繁，请稍后再试")
    ticket = captcha.verify(
        body.id,
        body.x,
        body.duration_ms,
        body.trail,
        client_ip=ip,
        fingerprint=_client_fingerprint(request),
    )
    if not ticket:
        raise HTTPException(400, "验证未通过，请重试")
    return CaptchaVerifyResult(ok=True, captcha_token=ticket)


@router.post("/login", response_model=LoginResult)
def login(body: LoginBody, request: Request, db: Session = Depends(get_db)):
    client_ip = _client_ip(request)
    if _rate_limited(client_ip):
        raise HTTPException(429, "尝试过于频繁，请稍后再试")
    # 验证码先于凭据校验（票据一次性且绑定客户端指纹：本次登录失败也作废，须重新滑动）
    if not captcha.consume(body.captcha_token, _client_fingerprint(request)):
        raise HTTPException(400, "请先完成滑块验证")

    # 账号密码直登，不再选酒店：员工默认主店，绑定多店的登录后在顶栏切换；
    # body.hotel_id 已废弃（历史客户端/dev-login 传入一律忽略）。
    uname = body.username.strip()
    if _account_throttled(uname):
        raise HTTPException(429, "该账号尝试过于频繁，请稍后再试")
    user = db.query(User).filter(User.username == uname).first()
    if user is None:
        dummy_verify_password(body.password)
        _record_account_fail(uname)
        raise HTTPException(400, "账号或密码不正确")
    if not verify_password(body.password, user.password_hash):
        _record_account_fail(uname)
        raise HTTPException(400, "账号或密码不正确")
    if not user.is_active:
        raise HTTPException(403, "账号已停用，请联系管理员")
    _clear_account_fails(uname)

    hotel_name = None
    if user.hotel_id is not None:
        hotel = db.get(Hotel, user.hotel_id)
        hotel_name = hotel.name if hotel else None

    user.last_login_at = datetime.now()
    return _login_result(db, user, hotel_name)


@router.post("/refresh", response_model=RefreshResult)
def refresh(body: RefreshBody, request: Request, db: Session = Depends(get_db)):
    """刷新令牌换新访问令牌（滑动窗口轮换：每次续期重新计 7 天）"""
    if _throttled(_refresh_hits, _client_ip(request), 30):
        raise HTTPException(429, "刷新过于频繁，请稍后再试")
    q = db.query(RefreshToken).filter(RefreshToken.token_hash == hash_token(body.refresh_token))
    bind = db.get_bind()
    if bind is not None and bind.dialect.name != "sqlite":
        q = q.with_for_update()
    rec = q.first()
    now = datetime.now()
    if rec is None:
        raise HTTPException(401, "登录已过期，请重新登录")
    if rec.expires_at < now:
        raise HTTPException(401, "登录已过期，请重新登录")
    if rec.revoked_at is not None:
        if (now - rec.revoked_at).total_seconds() > _REFRESH_GRACE_SECONDS:
            # 已轮换的旧令牌被再次使用且超出宽限：视为泄露，
            # 删除该用户全部刷新令牌（含宽限期内记录）并递增 token_version 作废旧 JWT
            db.query(RefreshToken).filter(RefreshToken.user_id == rec.user_id).delete(synchronize_session=False)
            u = db.get(User, rec.user_id)
            if u is not None:
                u.token_version = (u.token_version or 0) + 1
            db.commit()
            raise HTTPException(401, "登录状态异常，请重新登录")
        # 宽限期内：允许换新（多标签页并发续期）；不再刷新 revoked_at，避免宽限被无限续上
    else:
        rec.revoked_at = now
    user = db.get(User, rec.user_id)
    if user is None or not user.is_active:
        raise HTTPException(401, "账号不存在或已停用")

    new_raw = _issue_refresh(db, user)
    db.commit()
    return RefreshResult(
        token=create_token(user.id, user.hotel_id, user.role, user.name, user.token_version or 0),
        refresh_token=new_raw,
        expires_in=JWT_EXPIRE_HOURS * 3600,
    )


@router.post("/logout")
def logout(body: RefreshBody, db: Session = Depends(get_db)):
    """退出登录：吊销刷新令牌并递增 token_version 使已签发 JWT 立刻作废（令牌不存在也返回 200，避免探测）

    同时把 expires_at 置为当前时间——轮换宽限期只服务于「旧令牌并发续期」，
    主动登出必须立刻失效（含宽限期内的旧令牌），不能被 60s 宽限捞回来。
    """
    rec = db.query(RefreshToken).filter(RefreshToken.token_hash == hash_token(body.refresh_token)).first()
    if rec is not None:
        now = datetime.now()
        if rec.revoked_at is None:
            rec.revoked_at = now
        rec.expires_at = now
        u = db.get(User, rec.user_id)
        if u is not None:
            u.token_version = (u.token_version or 0) + 1
        db.commit()
    return {"ok": True}


@router.get("/me", response_model=UserInfo)
def me(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    hotel_name = None
    if user.hotel_id:
        hotel = db.get(Hotel, user.hotel_id)
        hotel_name = hotel.name if hotel else None
    return UserInfo(
        id=user.id,
        name=user.name,
        username=user.username,
        role=user.role,
        role_label=ROLE_LABELS.get(user.role, user.role),
        hotel_id=user.hotel_id,
        hotel_name=hotel_name,
        hotel_ids=[] if user.role == "platform_admin" else bound_hotel_ids(db, user),
    )
