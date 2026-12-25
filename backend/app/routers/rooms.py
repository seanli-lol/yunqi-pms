"""房型 / 客房管理 + 房态盘（日历与单日网格共用的聚合接口）"""
from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func as sa_func
from sqlalchemy.orm import Session

from app.db import get_db
from app.deps import (can_access_hotel, dates_overlap, fmt_money, free_rooms, get_current_user,
                      log_op, money, require_roles, resolve_hotel_id)
from app.models import Channel, FolioItem, Guest, HourlyRate, Hotel, Payment, Reservation, Room, RoomType, User
from app.schemas import HourlyRateOut, RoomBody, RoomOut, RoomPatch, RoomTypeBody, RoomTypeOut

router = APIRouter(prefix="/api", tags=["rooms"])
_ADMIN_ROLES = ("platform_admin", "admin")


def _parse_iso_date(raw: str, label: str = "日期") -> date:
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise HTTPException(400, f"{label}格式应为 YYYY-MM-DD")


def _validate_room_type(body: RoomTypeBody) -> str:
    name = (body.name or "").strip()
    if not name or len(name) > 40:
        raise HTTPException(400, "房型名称需为 1–40 个字符")
    if body.base_price < 0:
        raise HTTPException(400, "基础房价不能为负数")
    if body.hourly_price < 0:
        raise HTTPException(400, "钟点价不能为负数")
    if not (1 <= body.capacity <= 20):
        raise HTTPException(400, "可住人数需在 1–20 之间")
    if len(body.description or "") > 120:
        raise HTTPException(400, "房型描述最多 120 字")
    return name


def _type_tiers(db: Session, t: RoomType) -> list[HourlyRate]:
    return db.query(HourlyRate).filter(HourlyRate.room_type_id == t.id).order_by(HourlyRate.hours).all()


def _replace_tiers(db: Session, t: RoomType, rates: list) -> list:
    """整体替换房型档位（PATCH 全量替换口径）：先删后插。

    ⚠️ 必须 delete 后立刻 flush：SQLAlchemy 的 unit of work 默认 INSERT 先于 DELETE
    执行，新档撞 UniqueConstraint(room_type_id, hours) 会 IntegrityError（真机踩过）。
    返回插入后的档位行（按 hours 升序）。"""
    for old in db.query(HourlyRate).filter(HourlyRate.room_type_id == t.id).all():
        db.delete(old)
    db.flush()
    seen: set[int] = set()
    for r in rates:
        if r.hours in seen:
            raise HTTPException(400, f"钟点价档位时长重复：{r.hours} 小时")
        if not (1 <= r.hours <= 12):
            raise HTTPException(400, "钟点价档位时长需在 1–12 小时之间")
        if r.price <= 0:
            raise HTTPException(400, "钟点价档位价格需大于 0")
        seen.add(r.hours)
        db.add(HourlyRate(room_type_id=t.id, hotel_id=t.hotel_id, hours=r.hours, price=money(r.price)))
    db.flush()
    return _type_tiers(db, t)


def _tiers_tag(tiers: list[HourlyRate]) -> str:
    """日志摘要的档位片段：2小时¥80.00 · 3小时¥90.00"""
    return " · ".join(f"{x.hours}小时¥{fmt_money(x.price)}" for x in tiers)


# ---------- 房型 ----------
@router.get("/room-types", response_model=list[RoomTypeOut])
def list_room_types(hotel_id: int | None = None, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    hid = resolve_hotel_id(db, user, hotel_id)
    types = db.query(RoomType).filter(RoomType.hotel_id == hid).order_by(RoomType.id).all()
    if not types:
        return []
    tids = [t.id for t in types]
    tiers_by_type: dict[int, list[HourlyRateOut]] = {}
    for x in (
        db.query(HourlyRate)
        .filter(HourlyRate.room_type_id.in_(tids))
        .order_by(HourlyRate.hours)
        .all()
    ):
        tiers_by_type.setdefault(x.room_type_id, []).append(HourlyRateOut(id=x.id, hours=x.hours, price=x.price))
    room_counts = dict(
        db.query(Room.room_type_id, sa_func.count(Room.id))
        .filter(Room.hotel_id == hid, Room.room_type_id.in_(tids))
        .group_by(Room.room_type_id)
        .all()
    )
    return [
        RoomTypeOut(
            id=t.id, name=t.name, base_price=t.base_price, hourly_price=t.hourly_price,
            capacity=t.capacity, description=t.description,
            hourly_rates=tiers_by_type.get(t.id, []),
            room_count=int(room_counts.get(t.id, 0)),
        )
        for t in types
    ]


@router.post("/room-types", response_model=RoomTypeOut)
def create_room_type(body: RoomTypeBody, hotel_id: int | None = None,
                     user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _ADMIN_ROLES, "仅管理员可管理房型")
    hid = resolve_hotel_id(db, user, hotel_id)
    name = _validate_room_type(body)
    t = RoomType(hotel_id=hid, name=name, base_price=body.base_price,
                 hourly_price=body.hourly_price, capacity=body.capacity, description=(body.description or "").strip())
    db.add(t)
    db.flush()
    tiers = _replace_tiers(db, t, body.hourly_rates)
    price_tag = f" · 钟点 {_tiers_tag(tiers)}" if tiers else ""
    log_op(db, hid, user, "room_type_create", "room_type", t.id,
           f"新增房型「{t.name}」¥{fmt_money(t.base_price)}/晚{price_tag}")
    db.commit()
    return RoomTypeOut(id=t.id, name=t.name, base_price=t.base_price,
                       hourly_price=t.hourly_price, capacity=t.capacity,
                       description=t.description,
                       hourly_rates=[HourlyRateOut(id=x.id, hours=x.hours, price=x.price) for x in _type_tiers(db, t)],
                       room_count=0)


@router.patch("/room-types/{type_id}", response_model=RoomTypeOut)
def patch_room_type(type_id: int, body: RoomTypeBody,
                    user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _ADMIN_ROLES, "仅管理员可管理房型")
    t = db.get(RoomType, type_id)
    if not t or (not can_access_hotel(db, user, t.hotel_id)):
        raise HTTPException(404, "房型不存在")
    name = _validate_room_type(body)
    t.name, t.base_price, t.hourly_price, t.capacity, t.description = (
        name, body.base_price, body.hourly_price, body.capacity, (body.description or "").strip())
    tiers = _replace_tiers(db, t, body.hourly_rates)
    tag = f" · 钟点 {_tiers_tag(tiers)}" if tiers else " · 钟点不支持"
    log_op(db, t.hotel_id, user, "room_type_update", "room_type", t.id,
           f"更新房型「{t.name}」{tag}")
    db.commit()
    return RoomTypeOut(id=t.id, name=t.name, base_price=t.base_price,
                       hourly_price=t.hourly_price, capacity=t.capacity,
                       description=t.description,
                       hourly_rates=[HourlyRateOut(id=x.id, hours=x.hours, price=x.price) for x in _type_tiers(db, t)],
                       room_count=db.query(Room).filter(Room.room_type_id == t.id).count())


@router.delete("/room-types/{type_id}")
def delete_room_type(type_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _ADMIN_ROLES, "仅管理员可删除房型")
    t = db.get(RoomType, type_id)
    if not t or (not can_access_hotel(db, user, t.hotel_id)):
        raise HTTPException(404, "房型不存在")
    if db.query(Room).filter(Room.room_type_id == type_id).count():
        raise HTTPException(400, "该房型下仍有客房，不可删除")
    if db.query(Reservation).filter(Reservation.room_type_id == type_id).count():
        raise HTTPException(400, "该房型有历史预订记录，不可删除")
    # 必须先删除子表 HourlyRate 并 flush，否则外键约束（MySQL / SQLite FK=ON）会阻止删除父表 RoomType
    db.query(HourlyRate).filter(HourlyRate.room_type_id == type_id).delete(synchronize_session=False)
    db.flush()
    db.delete(t)
    db.commit()
    return {"ok": True}


# ---------- 客房 ----------
@router.get("/rooms", response_model=list[RoomOut])
def list_rooms(hotel_id: int | None = None, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    hid = resolve_hotel_id(db, user, hotel_id)
    rooms = (db.query(Room, RoomType)
             .join(RoomType, Room.room_type_id == RoomType.id)
             .filter(Room.hotel_id == hid)
             .order_by(Room.room_number).all())
    return [RoomOut(
        id=r.id, room_number=r.room_number, floor=r.floor, status=r.status,
        notes=r.notes, room_type_id=t.id, room_type_name=t.name, base_price=t.base_price,
    ) for r, t in rooms]


@router.post("/rooms", response_model=RoomOut)
def create_room(body: RoomBody, hotel_id: int | None = None,
                user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _ADMIN_ROLES, "仅管理员可新增客房")
    hid = resolve_hotel_id(db, user, hotel_id)
    room_no = (body.room_number or "").strip()
    if not room_no or len(room_no) > 10:
        raise HTTPException(400, "房号需为 1–10 个字符")
    t = db.get(RoomType, body.room_type_id)
    if not t or t.hotel_id != hid:
        raise HTTPException(400, "房型不存在")
    if db.query(Room).filter(Room.hotel_id == hid, Room.room_number == room_no).first():
        raise HTTPException(400, "房号已存在")
    r = Room(hotel_id=hid, room_type_id=t.id, room_number=room_no,
             floor=body.floor, notes=(body.notes or "").strip()[:120], status="vacant_clean")
    db.add(r)
    db.flush()
    log_op(db, hid, user, "room_create", "room", r.id, f"新增客房 {r.room_number}（{t.name}）")
    db.commit()
    return RoomOut(id=r.id, room_number=r.room_number, floor=r.floor, status=r.status,
                   notes=r.notes, room_type_id=t.id, room_type_name=t.name, base_price=t.base_price)


@router.patch("/rooms/{room_id}", response_model=RoomOut)
def patch_room(room_id: int, body: RoomPatch, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    r = db.get(Room, room_id)
    if not r or (not can_access_hotel(db, user, r.hotel_id)):
        raise HTTPException(404, "客房不存在")
    # 权限分层：客房基础信息编辑与设维修限管理员；纯净/脏房态切换允许前台与客房部操作
    editing_info = any(x is not None for x in (body.room_number, body.floor, body.room_type_id, body.notes))
    if editing_info or body.status == "maintenance":
        require_roles(user, _ADMIN_ROLES, "仅管理员可编辑客房信息或设为维修")
    # 局部更新口径：null = 不改；纯房态切换沿用 room_status 日志（操作列下拉），客房信息编辑记 room_update
    changed = []
    info_changed = False
    status_labels = {"vacant_clean": "空净", "vacant_dirty": "空脏", "maintenance": "维修"}
    if body.status and body.status != r.status:
        if body.status == "occupied":
            raise HTTPException(400, "不能直接设为在住，请通过办理入住流程")
        if r.status == "occupied":
            raise HTTPException(400, "该房有在住客人，请先办理退房再调整房态")
        r.status = body.status
        changed.append(f"房态→{status_labels.get(body.status, body.status)}")
    if body.room_number is not None:
        new_no = body.room_number.strip()
        if not new_no or len(new_no) > 10:
            raise HTTPException(400, "房号不能为空且最多 10 个字符")
        if new_no != r.room_number:
            if db.query(Room).filter(Room.hotel_id == r.hotel_id, Room.room_number == new_no,
                                     Room.id != r.id).first():
                raise HTTPException(400, "房号已存在")
            changed.append(f"房号 {r.room_number}→{new_no}")
            r.room_number = new_no
            info_changed = True
    if body.floor is not None and body.floor != r.floor:
        changed.append(f"楼层 {r.floor}→{body.floor}")
        r.floor = body.floor
        info_changed = True
    if body.room_type_id is not None and body.room_type_id != r.room_type_id:
        t = db.get(RoomType, body.room_type_id)
        if not t or t.hotel_id != r.hotel_id:
            raise HTTPException(400, "房型不存在")
        cur = db.get(RoomType, r.room_type_id)
        changed.append(f"房型 {cur.name}→{t.name}")
        r.room_type_id = t.id
        info_changed = True
    if body.notes is not None and body.notes != r.notes:
        r.notes = body.notes[:120]
        changed.append("更新备注")
        info_changed = True
    if not changed:  # 无实际变化不打日志
        t = db.get(RoomType, r.room_type_id)
        return RoomOut(id=r.id, room_number=r.room_number, floor=r.floor, status=r.status,
                       notes=r.notes, room_type_id=t.id, room_type_name=t.name, base_price=t.base_price)
    log_op(db, r.hotel_id, user, "room_update" if info_changed else "room_status", "room", r.id,
           f"客房 {r.room_number} {' · '.join(changed)}")
    db.commit()
    t = db.get(RoomType, r.room_type_id)
    return RoomOut(id=r.id, room_number=r.room_number, floor=r.floor, status=r.status,
                   notes=r.notes, room_type_id=t.id, room_type_name=t.name, base_price=t.base_price)


@router.delete("/rooms/{room_id}")
def delete_room(room_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _ADMIN_ROLES, "仅管理员可删除客房")
    r = db.get(Room, room_id)
    if not r or (not can_access_hotel(db, user, r.hotel_id)):
        raise HTTPException(404, "客房不存在")
    if db.query(Reservation).filter(Reservation.room_id == room_id).count():
        raise HTTPException(400, "该客房有历史预订，不可删除")
    t = db.get(RoomType, r.room_type_id)
    log_op(db, r.hotel_id, user, "room_delete", "room", r.id,
           f"删除客房 {r.room_number}（{t.name if t else '未知房型'}）")
    db.delete(r)
    db.commit()
    return {"ok": True}


# ---------- 可售房查询（入住向导选房） ----------
@router.get("/rooms/available")
def available_rooms(room_type_id: int, check_in: str, check_out: str,
                    exclude_res_id: int | None = None,
                    include_dirty: int | None = None,
                    allow_prev_guest: int | None = None,
                    hotel_id: int | None = None,
                    user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    hid = resolve_hotel_id(db, user, hotel_id)
    cin = _parse_iso_date(check_in, "入住日期")
    cout = _parse_iso_date(check_out, "离店日期")
    if cout <= cin:
        raise HTTPException(400, "离店日期必须晚于入住日期")
    # include_dirty / allow_prev_guest：入住放宽——空脏房、前客未退（在住）也可入选
    # exclude_res_id：办理入住时排除本预订自身，避免预订已锁定的房被自己挡住
    free = free_rooms(db, hid, room_type_id, cin, cout,
                      exclude_res_id=exclude_res_id,
                      only_clean=not include_dirty,
                      include_checked_in=not allow_prev_guest)
    return [{"id": r.id, "room_number": r.room_number, "floor": r.floor,
             "status": r.status} for r in free]


# ---------- 房态盘（日历 / 单日网格共用） ----------
WEEKDAYS = ["一", "二", "三", "四", "五", "六", "日"]


@router.get("/rooms/board")
def rooms_board(
    start: str | None = None,
    days: int = 14,
    hotel_id: int | None = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    hid = resolve_hotel_id(db, user, hotel_id)
    days = max(1, min(60, days))
    start_d = _parse_iso_date(start, "起始日期") if start else date.today() - timedelta(days=2)
    end_d = start_d + timedelta(days=days)

    types = db.query(RoomType).filter(RoomType.hotel_id == hid).order_by(RoomType.id).all()
    rooms = db.query(Room).filter(Room.hotel_id == hid).order_by(Room.room_number).all()
    # 覆盖窗口的预订（已锁定房号的）
    res_list = (db.query(Reservation)
                .filter(Reservation.hotel_id == hid,
                        Reservation.room_id.isnot(None),
                        Reservation.check_in < end_d,
                        Reservation.check_out > start_d,
                        Reservation.status.in_(["pending", "confirmed", "checked_in", "checked_out"]))
                .all())
    # 批量预加载：消除逐块查 folio/payment、逐房查在住单与钟点档位的双重 N+1，且只加载本窗用到的 Guest
    occ_room_ids = [r.id for r in rooms if r.status == "occupied"]
    cur_in_by_room: dict[int, Reservation] = {}
    if occ_room_ids:
        for cr in (db.query(Reservation)
                   .filter(Reservation.hotel_id == hid,
                           Reservation.room_id.in_(occ_room_ids),
                           Reservation.status == "checked_in")
                   .order_by(Reservation.check_out.desc(), Reservation.id.desc())
                   .all()):
            cur_in_by_room.setdefault(cr.room_id, cr)

    res_ids = [r.id for r in res_list]
    charge_sums: dict[int, float] = {}
    pay_sums: dict[int, float] = {}
    if res_ids:
        charge_sums = {
            rid: money(total or 0)
            for rid, total in db.query(FolioItem.reservation_id, sa_func.sum(FolioItem.amount))
            .filter(FolioItem.reservation_id.in_(res_ids))
            .group_by(FolioItem.reservation_id).all()
        }
        pay_sums = {
            rid: money(total or 0)
            for rid, total in db.query(Payment.reservation_id, sa_func.sum(Payment.amount))
            .filter(Payment.reservation_id.in_(res_ids))
            .group_by(Payment.reservation_id).all()
        }

    guest_ids = {r.guest_id for r in res_list} | {r.guest_id for r in cur_in_by_room.values()}
    guests = ({g.id: g for g in db.query(Guest).filter(Guest.id.in_(guest_ids)).all()}
              if guest_ids else {})
    channels = {c.id: c for c in db.query(Channel).filter(Channel.hotel_id == hid).all()}

    tiers_by_type: dict[int, list[dict]] = {}
    type_ids = [t.id for t in types]
    if type_ids:
        for hr in (db.query(HourlyRate)
                   .filter(HourlyRate.room_type_id.in_(type_ids))
                   .order_by(HourlyRate.hours).all()):
            tiers_by_type.setdefault(hr.room_type_id, []).append({"hours": hr.hours, "price": hr.price})

    blocks_by_room: dict[int, list[dict]] = {}
    occupied_by_day: list[set[int]] = [set() for _ in range(days)]
    for res in res_list:
        g = guests.get(res.guest_id)
        ch = channels.get(res.channel_id) if res.channel_id else None
        ci, co = res.check_in, res.check_out
        col_start = (ci - start_d).days
        col_end = (co - start_d).days
        if col_start < 0:
            col_start = 0
        if col_end > days:
            col_end = days
        span = col_end - col_start
        if span <= 0:
            continue
        items_total = charge_sums.get(res.id, 0.0)
        paid_total = pay_sums.get(res.id, 0.0)
        block = {
            "id": res.id,
            "code": res.code,
            "guest_id": res.guest_id,
            "guest_name": g.name if g else "",
            # housekeeper 最小权限隔离：不向客房部暴露客人手机号 PII
            "guest_phone": (g.phone if g else "") if user.role != "housekeeper" else "",
            "guest_vip": g.vip_level if g else "",
            "channel_id": res.channel_id,
            "channel_name": ch.name if ch else "",
            "channel_color": ch.color if ch else "#86868B",
            "check_in": ci.isoformat(),
            "check_out": co.isoformat(),
            "actual_check_out": res.actual_check_out.isoformat() if res.actual_check_out else None,
            "status": res.status,
            "rate": res.rate,
            "stay_type": res.stay_type,
            "hours": res.hours,
            "notes": res.notes or "",
            "items_total": items_total,
            "paid_total": paid_total,
            "balance_due": max(0.0, money(items_total - paid_total)),
            "col_start": col_start,
            "nights": span,
            # 提前退房截断标记（False = 正常占满原订区间）
            "truncated": False,
        }
        # 钟点房到时提醒：到时 = 实际入住时刻 + 购买小时数。仅 checked_in 计算，
        # overtime_minutes > 0 即前端「超时」态（延住会把 hours 累加 → 到时自动后移）
        if res.stay_type == "hourly":
            check_in_at = res.actual_check_in
            if res.status == "checked_in" and check_in_at is not None:
                due = check_in_at + timedelta(hours=res.hours)
                now = datetime.now()
                over_min = max(0, int((now - due).total_seconds() // 60))
                block["check_in_at"] = check_in_at.isoformat()
                block["due_at"] = due.isoformat()
                block["overtime_minutes"] = over_min
        blocks_by_room.setdefault(res.room_id, []).append(block)
        # 提前退房截断：灰块止于实际离店日（该日只压左 1/3，表示白天仍占房、下午腾空）。
        # 原「可售」虚纹已退役——截断后右侧空白即可售；当日入住当日退的窄存根
        # （stub_nights==1，钟点房/当日往返）由前端聚合为格角「退房」角标，不限笔数
        if res.status == "checked_out" and res.actual_check_out and res.actual_check_out < co:
            actual = res.actual_check_out
            # 灰块存根跨度：入住日 ~ 实际离店日（含，按窗口裁剪）；离店日在窗口之前则无存根
            stub_end = min(days, (actual - start_d).days + 1)
            stub_span = stub_end - col_start
            if stub_span <= 0:
                # 存根整段在窗口前（离店日早于窗口起点）：无可视部分，nights 归零让前端跳过渲染
                block["truncated"] = True
                block["nights"] = 0
            else:
                block["truncated"] = True
                block["stub_nights"] = stub_span
                # 存根末日 = 实际离店日本身 → 灰块右侧收进 1/3（视觉上该日只压左侧）
                block["stub_cut"] = (actual - start_d).days < days
        # 占用统计（与「订单来了」房态日历及经营报表对齐）：
        # - pending / confirmed / checked_in：按原住期 [check_in, check_out) 计入占房（与 blocking_ids 冲突口径一致）
        # - checked_out（已离店）：按有效住期 [check_in, actual_check_out or check_out) 计入占房，
        #   避免过去日期（如昨日/前日）已离店过夜单被误加回「剩 X 间」；提前退房尾夜自动释放可售；
        #   钟点房离店后（当日入住当日退）不占用过夜库存
        if res.status in ("pending", "confirmed", "checked_in"):
            for d in range(max(0, (ci - start_d).days), min(days, (co - start_d).days)):
                occupied_by_day[d].add(res.room_id)
        elif res.status == "checked_out" and res.stay_type != "hourly":
            eff_out = co
            if res.actual_check_out and res.actual_check_out < co:
                eff_out = res.actual_check_out
            for d in range(max(0, (ci - start_d).days), min(days, (eff_out - start_d).days)):
                occupied_by_day[d].add(res.room_id)

    room_meta = {r.id: r for r in rooms}
    groups = []
    for t in types:
        t_rooms = [r for r in rooms if r.room_type_id == t.id]
        if not t_rooms:
            continue
        rooms_out = []
        t_tiers = tiers_by_type.get(t.id, [])
        for r in t_rooms:
            current = None
            if r.status == "occupied":
                cur = cur_in_by_room.get(r.id)
                if cur:
                    g = guests.get(cur.guest_id)
                    current = {
                        "guest_name": g.name if g else "",
                        "check_out": cur.check_out.isoformat(),
                        "code": cur.code,
                    }
            rooms_out.append({
                "id": r.id,
                "number": r.room_number,
                "floor": r.floor,
                "status": r.status,
                "notes": r.notes,
                "room_type_name": t.name,
                "base_price": t.base_price,
                "hourly_price": t.hourly_price,
                # 钟点价档位 [{hours, price}]（price=该时长整单总价）；空 = 不支持钟点
                "hourly_tiers": t_tiers,
                "current_guest": current["guest_name"] if current else None,
                "current_check_out": current["check_out"] if current else None,
                "current_code": current["code"] if current else None,
                "blocks": blocks_by_room.get(r.id, []),
            })
        groups.append({"room_type_id": t.id, "name": t.name, "rooms": rooms_out})

    # 维修房计入占用（不可售）
    maint_ids = {r.id for r in rooms if r.status == "maintenance"}
    remain = []
    for d in range(days):
        day_d = start_d + timedelta(days=d)
        blocked = occupied_by_day[d] | maint_ids
        remain.append(len([r for r in rooms if r.id not in blocked]))

    day_list = []
    for d in range(days):
        dd = start_d + timedelta(days=d)
        day_list.append({
            "date": dd.isoformat(),
            "weekday": WEEKDAYS[dd.weekday()],
            "is_today": dd == date.today(),
        })

    return {
        "start": start_d.isoformat(),
        "days": days,
        "day_list": day_list,
        "remain": remain,
        "groups": groups,
    }
