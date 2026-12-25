"""客户档案"""
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import func as sa_func, or_
from sqlalchemy.orm import Session

from app.db import get_db
from app.deps import can_access_hotel, get_current_user, log_op, money, require_roles, resolve_hotel_id
from app.models import Guest, Reservation, Room, User
from app.schemas import GuestBody, GuestDetail, GuestOut, GuestUpdateBody
from app.security import decrypt_field, encrypt_field, hash_id_last4, hash_id_number, mask_id_number

router = APIRouter(prefix="/api/guests", tags=["guests"])
_FRONT_ROLES = ("platform_admin", "admin", "receptionist")


def _stay_amount(r: Reservation) -> float:
    units = r.hours if r.stay_type == "hourly" else (r.check_out - r.check_in).days
    return money(units * r.rate)


def _validate_guest_fields(*, name: str | None = None, phone: str | None = None,
                           id_number: str | None = None, notes: str | None = None) -> None:
    if name is not None and (not name or len(name) > 40):
        raise HTTPException(400, "客人姓名需为 1–40 个字符")
    if phone is not None and len(phone) > 20:
        raise HTTPException(400, "手机号最多 20 个字符")
    if id_number is not None and len(id_number) > 50:
        raise HTTPException(400, "证件号最多 50 个字符")
    if notes is not None and len(notes) > 200:
        raise HTTPException(400, "备注最多 200 个字符")


def _dup_check(db: Session, hotel_id: int, *, phone: str | None = None,
               id_number: str | None = None, exclude_id: int | None = None) -> None:
    """同店内手机号/证件号查重：非空才查，撞已有档案直接 400（文案对齐 reservations.registration）。

    手机号走 (hotel_id, phone) 索引；证件号走 (hotel_id, id_number_hash) HMAC 盲索引，O(log N) 无需全表解密。
    """
    if phone:
        q = db.query(Guest).filter(Guest.hotel_id == hotel_id, Guest.phone == phone)
        if exclude_id:
            q = q.filter(Guest.id != exclude_id)
        dup = q.first()
        if dup:
            raise HTTPException(400, f"手机号已属于客户档案「{dup.name}」，请核对后再改")
    if id_number:
        h = hash_id_number(id_number)
        q = db.query(Guest).filter(Guest.hotel_id == hotel_id, Guest.id_number_hash == h)
        if exclude_id:
            q = q.filter(Guest.id != exclude_id)
        dup = q.first()
        if dup:
            raise HTTPException(400, f"证件号已属于客户档案「{dup.name}」，请核对后再改")


@router.get("")
def list_guests(
    response: Response,
    q: str | None = None,
    vip: str | None = None,
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    hotel_id: int | None = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    require_roles(user, _FRONT_ROLES, "无权限查看客户档案")
    hid = resolve_hotel_id(db, user, hotel_id)
    base_q = db.query(Guest).filter(Guest.hotel_id == hid)
    if vip:
        base_q = base_q.filter(Guest.vip_level == vip)
    if q and q.strip():
        kw_raw = q.strip()
        escaped = kw_raw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        kw = f"%{escaped}%"
        conds = [
            Guest.name.ilike(kw, escape="\\"),
            Guest.phone.ilike(kw, escape="\\"),
            Guest.id_number_hash == hash_id_number(kw_raw),
        ]
        if len(kw_raw) == 4:
            conds.append(Guest.id_number_last4_hash == hash_id_last4(kw_raw))
        base_q = base_q.filter(or_(*conds))

    total = base_q.count()
    response.headers["X-Total-Count"] = str(total)
    if total == 0:
        return []

    # 仅按入住次数降序、ID 升序在 SQL 层完成排序与分页，绝不把全店客户/历史订单拉入内存
    stay_sq = (
        db.query(
            Reservation.guest_id.label("gid"),
            sa_func.count(Reservation.id).label("stay_cnt"),
        )
        .filter(
            Reservation.hotel_id == hid,
            Reservation.status.in_(["checked_in", "checked_out"]),
        )
        .group_by(Reservation.guest_id)
        .subquery()
    )
    page_q = (
        base_q.outerjoin(stay_sq, Guest.id == stay_sq.c.gid)
        .order_by(sa_func.coalesce(stay_sq.c.stay_cnt, 0).desc(), Guest.id.asc())
    )
    if offset:
        page_q = page_q.offset(offset)
    page = page_q.limit(limit).all()
    if not page:
        return []

    # 仅针对当前页的 ≤limit 位客人批量查入住记录（标量列投影），并只解密当前页证件号
    page_ids = [g.id for g in page]
    res_rows = (
        db.query(
            Reservation.guest_id,
            Reservation.stay_type,
            Reservation.hours,
            Reservation.check_in,
            Reservation.check_out,
            Reservation.rate,
        )
        .filter(
            Reservation.hotel_id == hid,
            Reservation.guest_id.in_(page_ids),
            Reservation.status.in_(["checked_in", "checked_out"]),
        )
        .all()
    )
    stats: dict[int, list] = {}  # guest_id -> [count, spend_sum, max_check_in]
    for gid, stay_type, hours, cin, cout, rate in res_rows:
        units = hours if stay_type == "hourly" else (cout - cin).days
        amt = money(units * rate)
        st = stats.get(gid)
        if st is None:
            stats[gid] = [1, amt, cin]
        else:
            st[0] += 1
            st[1] += amt
            if cin > st[2]:
                st[2] = cin

    out = []
    for g in page:
        st = stats.get(g.id)
        out.append(GuestOut(
            id=g.id, name=g.name, phone=g.phone, id_number=decrypt_field(g.id_number),
            vip_level=g.vip_level, notes=g.notes,
            stay_count=st[0] if st else 0,
            total_spend=money(st[1]) if st else 0.0,
            last_stay=st[2].isoformat() if st else None,
        ))
    return out


@router.get("/{guest_id}", response_model=GuestDetail)
def guest_detail(guest_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _FRONT_ROLES, "无权限查看客户档案")
    g = db.get(Guest, guest_id)
    if not g or (not can_access_hotel(db, user, g.hotel_id)):
        raise HTTPException(404, "客户不存在")
    stays = (db.query(Reservation)
             .filter(Reservation.guest_id == g.id,
                     Reservation.status.in_(["checked_in", "checked_out"]))
             .order_by(Reservation.check_in.desc()).all())
    room_ids = {r.room_id for r in stays if r.room_id}
    rooms = ({r.id: r.room_number for r in db.query(Room).filter(Room.id.in_(room_ids)).all()}
             if room_ids else {})
    history = []
    spend = 0
    for r in stays:
        amount = _stay_amount(r)
        spend += amount
        room_no = rooms.get(r.room_id, "—") if r.room_id else "未分配"
        history.append({
            "reservation_id": r.id,
            "room_number": room_no,
            "check_in": r.check_in.isoformat(),
            "check_out": r.check_out.isoformat(),
            "status": r.status,
            "amount": amount,
        })
    return GuestDetail(
        id=g.id, name=g.name, phone=g.phone, id_number=decrypt_field(g.id_number),
        vip_level=g.vip_level, notes=g.notes,
        stay_count=len(stays), total_spend=money(spend),
        last_stay=history[0]["check_in"] if history else None,
        history=history,
    )


@router.post("")
def create_guest(body: GuestBody, hotel_id: int | None = None,
                 user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _FRONT_ROLES, "无权限新增客户档案")
    hid = resolve_hotel_id(db, user, hotel_id)
    name = (body.name or "").strip()
    phone = (body.phone or "").strip()
    id_number = (body.id_number or "").strip()
    notes = (body.notes or "").strip()
    _validate_guest_fields(name=name, phone=phone, id_number=id_number, notes=notes)
    _dup_check(db, hid, phone=phone, id_number=id_number)
    g = Guest(
        hotel_id=hid, name=name, phone=phone,
        id_number=encrypt_field(id_number),
        id_number_hash=hash_id_number(id_number),
        id_number_last4_hash=hash_id_last4(id_number),
        vip_level=body.vip_level, notes=notes,
    )
    db.add(g)
    db.flush()
    log_op(db, hid, user, "guest_create", "guest", g.id, f"新增客户档案「{g.name}」")
    db.commit()
    return {"ok": True, "id": g.id}


@router.patch("/{guest_id}")
def update_guest(guest_id: int, body: GuestUpdateBody,
                 user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _FRONT_ROLES, "无权限编辑客户档案")
    g = db.get(Guest, guest_id)
    if not g or (not can_access_hotel(db, user, g.hotel_id)):
        raise HTTPException(404, "客户不存在")

    new_name = body.name.strip() if body.name is not None else None
    new_phone = body.phone.strip() if body.phone is not None else None
    new_id = body.id_number.strip() if body.id_number is not None else None
    new_notes = body.notes.strip() if body.notes is not None else None
    plain_id = decrypt_field(g.id_number)  # 库内密文，比较/日志都用解密后的明文
    _validate_guest_fields(name=new_name, phone=new_phone, id_number=new_id, notes=new_notes)
    if (new_phone is not None and new_phone != g.phone) or \
            (new_id is not None and new_id != plain_id):
        _dup_check(db, g.hotel_id, phone=new_phone, id_number=new_id, exclude_id=g.id)

    changes: list[str] = []
    if new_name is not None and new_name != g.name:
        changes.append(f"姓名 {g.name}→{new_name}")
        g.name = new_name
    if new_phone is not None and new_phone != g.phone:
        changes.append(f"手机号 {mask_id_number(g.phone) or '未留'}→{mask_id_number(new_phone) or '未留'}")
        g.phone = new_phone
    if new_id is not None and new_id != plain_id:
        # 摘要落掩码：操作日志与库同泄露面，不落明文证件号
        changes.append(f"证件号 {mask_id_number(plain_id) or '未登记'}→{mask_id_number(new_id) or '未登记'}")
        g.id_number = encrypt_field(new_id)
        g.id_number_hash = hash_id_number(new_id)
        g.id_number_last4_hash = hash_id_last4(new_id)
    if new_notes is not None and new_notes != g.notes:
        changes.append(f"备注「{g.notes or '空'}」→「{new_notes or '空'}」")
        g.notes = new_notes

    if not changes:
        return {"ok": True}
    log_op(db, g.hotel_id, user, "guest_update", "guest", g.id,
           f"更新客户「{g.name}」：{' · '.join(changes)}")
    db.commit()
    return {"ok": True}
