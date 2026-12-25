"""酒店与员工管理：多店隔离的入口"""
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import func as sa_func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import ROLE_LABELS
from app.db import get_db
from app.deps import can_access_hotel, get_current_user, log_op, require_platform_admin, require_roles
from app.models import Hotel, RefreshToken, Room, User, UserHotel
from app.routers.payment_methods import ensure_default_methods
from app.schemas import HotelBody, HotelOut, HotelPatch, UserBody, UserOut, UserPatch
from app.security import hash_password

router = APIRouter(prefix="/api", tags=["hotels & users"])
_ADMIN_ROLES = ("platform_admin", "admin")


def _bound_ids(db: Session, u: User) -> list[int]:
    """员工绑定集合（主店兜底在前）；platform_admin 恒空"""
    if u.role == "platform_admin":
        return []
    ids: list[int] = []
    if u.hotel_id is not None:
        ids.append(u.hotel_id)
    for r in db.query(UserHotel).filter(UserHotel.user_id == u.id).all():
        if r.hotel_id not in ids:
            ids.append(r.hotel_id)
    return ids


def _user_out(db: Session, u: User) -> UserOut:
    """序列化员工：绑定集合一次查询（主店在前），hotel_name = 主店名"""
    h = db.get(Hotel, u.hotel_id) if u.hotel_id else None
    bound = _bound_ids(db, u)
    names = {x.id: x.name for x in db.query(Hotel).filter(Hotel.id.in_(bound)).all()} if bound else {}
    return UserOut(
        id=u.id, name=u.name, username=u.username, role=u.role,
        role_label=ROLE_LABELS.get(u.role, u.role),
        hotel_id=u.hotel_id, hotel_name=h.name if h else None,
        hotels=[{"id": hid, "name": names[hid]} for hid in bound if hid in names],
        is_active=u.is_active, last_login_at=u.last_login_at,
    )


def _apply_hotel_bindings(db: Session, target: User, hotel_ids: list[int]) -> None:
    """整体替换绑定集合（调用方先做校验与变更摘要；去重保序，第一个即主店）"""
    db.query(UserHotel).filter(UserHotel.user_id == target.id).delete(synchronize_session=False)
    for hid in dict.fromkeys(hotel_ids):
        db.add(UserHotel(user_id=target.id, hotel_id=hid))


@router.get("/hotels", response_model=list[HotelOut])
def list_hotels(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    q = db.query(Hotel)
    if user.role != "platform_admin":
        # 员工看主店 + 绑定集合内的酒店（多店员工登录后顶栏切换）
        q = q.filter(Hotel.id.in_(_bound_ids(db, user)))
    hotels = q.order_by(Hotel.id).all()
    if not hotels:
        return []
    hids = [h.id for h in hotels]
    room_counts = dict(
        db.query(Room.hotel_id, sa_func.count(Room.id))
        .filter(Room.hotel_id.in_(hids))
        .group_by(Room.hotel_id)
        .all()
    )
    staff_by_hotel: dict[int, set[int]] = {hid: set() for hid in hids}
    for hid, uid in db.query(UserHotel.hotel_id, UserHotel.user_id).filter(UserHotel.hotel_id.in_(hids)).all():
        staff_by_hotel[hid].add(uid)
    for hid, uid in db.query(User.hotel_id, User.id).filter(User.hotel_id.in_(hids)).all():
        if hid is not None:
            staff_by_hotel[hid].add(uid)
    return [
        HotelOut(
            id=h.id, name=h.name, city=h.city, address=h.address,
            contact_name=h.contact_name, is_active=h.is_active,
            room_count=int(room_counts.get(h.id, 0)),
            staff_count=len(staff_by_hotel.get(h.id, ())),
            status="营业中" if h.is_active else "筹备中",
        )
        for h in hotels
    ]


@router.post("/hotels", response_model=HotelOut)
def create_hotel(body: HotelBody, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_platform_admin(user)
    name = (body.name or "").strip()
    if not name or len(name) > 80:
        raise HTTPException(400, "酒店名称需为 1–80 个字符")
    h = Hotel(name=name, city=(body.city or "").strip()[:40],
              address=(body.address or "").strip()[:120],
              contact_name=(body.contact_name or "").strip()[:40])
    db.add(h)
    db.flush()
    # 新店开张即有默认收款方式（渠道无此步骤是历史行为，暂不补）
    ensure_default_methods(db, h.id)
    log_op(db, h.id, user, "hotel_create", "hotel", h.id, f"创建酒店「{h.name}」")
    db.commit()
    return HotelOut(id=h.id, name=h.name, city=h.city, address=h.address,
                    contact_name=h.contact_name, is_active=h.is_active)


@router.patch("/hotels/{hotel_id}", response_model=HotelOut)
def patch_hotel(hotel_id: int, body: HotelPatch, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """编辑酒店信息（仅平台管理员）：null=不改，无实际变化不打日志"""
    require_platform_admin(user)
    h = db.get(Hotel, hotel_id)
    if not h:
        raise HTTPException(404, "酒店不存在")
    new_name = body.name.strip() if body.name is not None else None
    if new_name is not None and not new_name:
        raise HTTPException(400, "酒店名称不能为空")

    changes: list[str] = []
    if new_name is not None and new_name != h.name:
        changes.append(f"名称 {h.name}→{new_name}")
        h.name = new_name
    if body.city is not None and body.city.strip() != h.city:
        changes.append(f"城市 {h.city or '空'}→{body.city.strip()}")
        h.city = body.city.strip()
    if body.address is not None and body.address.strip() != h.address:
        changes.append(f"地址 {h.address or '空'}→{body.address.strip()}")
        h.address = body.address.strip()
    if body.contact_name is not None and body.contact_name.strip() != h.contact_name:
        changes.append(f"店长姓名 {h.contact_name or '空'}→{body.contact_name.strip()}")
        h.contact_name = body.contact_name.strip()
    if body.is_active is not None and body.is_active != h.is_active:
        changes.append(f"状态 {'筹备中' if h.is_active else '营业中'}→{'营业中' if body.is_active else '筹备中'}")
        h.is_active = body.is_active

    if not changes:
        return HotelOut(id=h.id, name=h.name, city=h.city, address=h.address,
                        contact_name=h.contact_name, is_active=h.is_active)
    log_op(db, h.id, user, "hotel_update", "hotel", h.id,
           f"更新酒店「{h.name}」：{' · '.join(changes)}")
    db.commit()
    return HotelOut(id=h.id, name=h.name, city=h.city, address=h.address,
                    contact_name=h.contact_name, is_active=h.is_active)


@router.get("/users", response_model=list[UserOut])
def list_users(
    response: Response,
    hotel_id: int | None = None,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    require_roles(user, _ADMIN_ROLES, "仅管理员可查看员工列表")
    q = db.query(User)
    if user.role == "platform_admin":
        if hotel_id:
            sub = db.query(UserHotel.user_id).filter(UserHotel.hotel_id == hotel_id)
            q = q.filter(or_(User.hotel_id == hotel_id, User.id.in_(sub)))
    else:
        bound = _bound_ids(db, user)
        if hotel_id is not None:
            if hotel_id not in bound:
                raise HTTPException(403, "无权限查看该酒店员工")
            bound = [hotel_id]
        sub = db.query(UserHotel.user_id).filter(UserHotel.hotel_id.in_(bound))
        q = q.filter(or_(User.hotel_id.in_(bound), User.id.in_(sub)))
    total = q.count()
    response.headers["X-Total-Count"] = str(total)
    q = q.order_by(User.id)
    if offset:
        q = q.offset(offset)
    users = q.limit(limit).all()
    if not users:
        return []

    # 批量预加载绑定酒店与酒店名称，消除 3N+1 查询
    uids = [u.id for u in users]
    uh_by_user: dict[int, list[int]] = {}
    for uid, hid in db.query(UserHotel.user_id, UserHotel.hotel_id).filter(UserHotel.user_id.in_(uids)).all():
        uh_by_user.setdefault(uid, []).append(hid)
    all_hids: set[int] = set()
    for u in users:
        if u.hotel_id is not None:
            all_hids.add(u.hotel_id)
        all_hids.update(uh_by_user.get(u.id, ()))
    h_names = (
        {h.id: h.name for h in db.query(Hotel.id, Hotel.name).filter(Hotel.id.in_(all_hids)).all()}
        if all_hids else {}
    )

    out: list[UserOut] = []
    for u in users:
        if u.role == "platform_admin":
            bound_list: list[int] = []
        else:
            bound_list = []
            if u.hotel_id is not None:
                bound_list.append(u.hotel_id)
            for hid in uh_by_user.get(u.id, ()):
                if hid not in bound_list:
                    bound_list.append(hid)
        out.append(UserOut(
            id=u.id, name=u.name, username=u.username, role=u.role,
            role_label=ROLE_LABELS.get(u.role, u.role),
            hotel_id=u.hotel_id, hotel_name=h_names.get(u.hotel_id) if u.hotel_id else None,
            hotels=[{"id": hid, "name": h_names[hid]} for hid in bound_list if hid in h_names],
            is_active=u.is_active, last_login_at=u.last_login_at,
        ))
    return out


@router.post("/users", response_model=UserOut)
def create_user(body: UserBody, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    # 平台管理员可为任意酒店建号（可绑多店）；酒店管理员只能为自己所属酒店建号且不可建 platform_admin
    require_roles(user, _ADMIN_ROLES, "无权限创建员工账号")
    if user.role != "platform_admin" and body.role == "platform_admin":
        raise HTTPException(403, "无权限创建超级管理员账号")

    # 先统一归一化目标酒店集合，再做权限校验（杜绝省略 hotel_ids 传跨店 hotel_id 绕过）
    if body.hotel_ids:
        ids = list(dict.fromkeys(body.hotel_ids))
    elif body.hotel_id is not None:
        ids = [body.hotel_id]
    elif user.hotel_id is not None:
        ids = [user.hotel_id]
    else:
        ids = []

    if not ids or ids[0] is None:
        raise HTTPException(400, "请选择所属酒店")
    if user.role != "platform_admin":
        allowed = set(_bound_ids(db, user))
        if set(ids) - allowed:
            raise HTTPException(400, "酒店管理员只能为本店创建员工账号")
    for hid in ids:
        if not db.get(Hotel, hid):
            raise HTTPException(400, f"酒店 {hid} 不存在")
    hotel_ids = ids

    username = (body.username or "").strip()
    name = (body.name or "").strip()
    if not username or len(username) > 40:
        raise HTTPException(400, "登录账号需为 1–40 个字符")
    if not name or len(name) > 40:
        raise HTTPException(400, "员工姓名需为 1–40 个字符")
    if db.query(User).filter(User.username == username).first():
        raise HTTPException(400, "登录账号已存在")
    if not body.password or len(body.password.strip()) < 6 or len(body.password) > 128:
        raise HTTPException(400, "密码需为 6–128 位有效字符")
    u = User(
        hotel_id=hotel_ids[0],  # 主店 = 绑定集合第一个
        username=username,
        password_hash=hash_password(body.password),
        name=name,
        role=body.role,
    )
    db.add(u)
    try:
        db.flush()
        _apply_hotel_bindings(db, u, hotel_ids)
        h = db.get(Hotel, u.hotel_id)
        log_op(db, u.hotel_id, user, "user_create", "user", u.id,
               f"创建员工账号 {u.username}（{ROLE_LABELS.get(u.role, u.role)}）· {h.name if h else ''}"
               + (f" · 绑定 {len(hotel_ids)} 家酒店" if len(hotel_ids) > 1 else ""))
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(400, "登录账号已存在")
    return _user_out(db, u)


@router.patch("/users/{user_id}", response_model=UserOut)
def patch_user(user_id: int, body: UserPatch, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _ADMIN_ROLES, "仅管理员可编辑员工账号")
    u = db.get(User, user_id)
    if not u:
        raise HTTPException(404, "员工不存在")
    if user.role != "platform_admin":
        if u.role == "platform_admin":
            raise HTTPException(403, "无权限编辑超级管理员账号")
        if body.role == "platform_admin":
            raise HTTPException(403, "无权限授予超级管理员角色")
        caller_hotels = set(_bound_ids(db, user))
        target_hotels = set(_bound_ids(db, u))
        if not can_access_hotel(db, user, u.hotel_id) or (target_hotels - caller_hotels):
            raise HTTPException(403, "无权限编辑跨店员工")
        if u.id == user.id and (body.is_active is False or (body.role is not None and body.role != u.role)):
            raise HTTPException(400, "不能停用或变更自己的管理员权限")

    changes: list[str] = []
    revoke_sessions = False
    if body.name is not None:
        new_name = body.name.strip()
        if not new_name or len(new_name) > 40:
            raise HTTPException(400, "员工姓名需为 1–40 个字符")
        if new_name != u.name:
            changes.append(f"姓名 {u.name}→{new_name}")
            u.name = new_name
    if body.role is not None and body.role != u.role:
        if u.role == "platform_admin" and not body.hotel_ids:
            raise HTTPException(400, "降级超级管理员时必须指定所属酒店")
        changes.append(f"角色 {ROLE_LABELS.get(u.role, u.role)}→{ROLE_LABELS.get(body.role, body.role)}")
        u.role = body.role
        revoke_sessions = True
    if body.is_active is not None and body.is_active != u.is_active:
        changes.append("状态 启用→停用" if not body.is_active else "状态 停用→启用")
        u.is_active = body.is_active
        if not body.is_active:
            revoke_sessions = True
    if body.hotel_ids is not None and u.role != "platform_admin":
        # 整体替换绑定集合；第一个 = 新主店（users.hotel_id 跟随顺延）
        hotel_ids = list(dict.fromkeys(body.hotel_ids))
        if not hotel_ids:
            raise HTTPException(400, "至少绑定一家酒店")
        for hid in hotel_ids:
            if not db.get(Hotel, hid):
                raise HTTPException(400, f"酒店 {hid} 不存在")
        # 非平台管理员只能在自己绑定集合内分配
        if user.role != "platform_admin" and set(hotel_ids) - set(_bound_ids(db, user)):
            raise HTTPException(400, "酒店管理员只能分配自己所属酒店的绑定")
        old = _bound_ids(db, u)
        if hotel_ids != old:
            hotels_rows = db.query(Hotel).filter(Hotel.id.in_(list(set(hotel_ids) | set(old)))).all()
            names = {x.id: x.name for x in hotels_rows}
            old_s = ",".join(names.get(i, str(i)) for i in old)
            new_s = ",".join(names.get(i, str(i)) for i in hotel_ids)
            changes.append(f"绑定酒店 {old_s}→{new_s}")
            _apply_hotel_bindings(db, u, hotel_ids)
            if u.hotel_id != hotel_ids[0]:
                changes.append(f"主店 {names.get(u.hotel_id, u.hotel_id)}→{names.get(hotel_ids[0], hotel_ids[0])}")
                u.hotel_id = hotel_ids[0]
    if not changes:
        return _user_out(db, u)
    if revoke_sessions:
        u.token_version = (u.token_version or 0) + 1
        if not u.is_active:
            db.query(RefreshToken).filter(RefreshToken.user_id == u.id).delete(synchronize_session=False)
    log_op(db, u.hotel_id, user, "user_update", "user", u.id, f"更新员工 {u.name}（{u.username}）：{' · '.join(changes)}")
    db.commit()
    return _user_out(db, u)
