"""预订全流程：创建（按房型或锁定房号）、拖动改期/换房、入住、退房结算、账目与收款"""
from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import case as sa_case, func as sa_func, or_
from sqlalchemy.orm import Session

from app.db import get_db
from app.deps import (assert_hotel_active, balance_of, blocking_ids, can_access_hotel, fmt_money,
                      folio_totals, free_rooms, get_current_user, lock_reservation,
                      lock_reservation_with_rooms, lock_rooms_for_write, log_op, money,
                      require_roles, resolve_hotel_id)
from app.models import (Channel, FolioItem, Guest, HourlyRate, OperationLog,
                        Payment, Reservation, Room, RoomType, User)
from app.schemas import (CheckInBody, CheckOutBody, ExtendBody, FolioItemBody,
                         MergeChainBody, PaidTotalBody, PaymentBody, RegistrationBody,
                         ReservationBody, ReservationOut, ReservationPatch)
from app.routers.payment_methods import assert_method_usable, pay_method_label
from app.security import decrypt_field, encrypt_field, hash_id_last4, hash_id_number

router = APIRouter(prefix="/api/reservations", tags=["reservations"])
_FRONT_ROLES = ("platform_admin", "admin", "receptionist")
_MAX_STAY_NIGHTS = 365


def _parse_iso_date(raw: str, label: str = "日期") -> date:
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise HTTPException(400, f"{label}格式应为 YYYY-MM-DD")


def _hourly_default_for(db: Session, rt: RoomType, hours: int) -> tuple[float, float]:
    """钟点默认 (每小时单价, 整单总价)：精确命中档位时保留档位原总价不丢分，未命中回落最大档折合单价。"""
    tiers = db.query(HourlyRate).filter(HourlyRate.room_type_id == rt.id).order_by(HourlyRate.hours).all()
    exact = next((x for x in tiers if x.hours == hours), None)
    if exact:
        return money(exact.price / exact.hours), money(exact.price)
    if tiers:
        ref = tiers[-1]
        rate = money(ref.price / ref.hours)
        return rate, money(rate * hours)
    return 0.0, 0.0


def _room_charge_desc(prefix: str, stay_type: str, units: int, rate: float, amount: float) -> str:
    """房费账目说明：可由单价精确还原时沿用「N 晚/小时 × ¥单价」，整单总价除不尽时直显「共 ¥总额」。"""
    unit = "小时" if stay_type == "hourly" else "晚"
    if abs(amount - money(units * rate)) < 0.005:
        return f"{prefix} · {units} {unit} × ¥{fmt_money(rate)}"
    return f"{prefix} · {units} {unit} · 共 ¥{fmt_money(amount)}"


def _remark_suffix(remark: str) -> str:
    """收款日志摘要的备注后缀（非空才追加；删除收款时记录被物理删除，日志必须留痕原文）"""
    remark = (remark or "").strip()
    return f" · 备注「{remark}」" if remark else ""


# ---------- 序列化 ----------
def room_charge_total_of(db: Session, res_id: int) -> float:
    """房费合计（Σ category='room_charge' 账目）——合并/分段计价订单的收入口径。

    连住合并（自动并入 / 手动 merge-chain）之后房费分多行、单价也不同，
    rate × nights 不再等于应收，前端展示与编辑初值都必须取这个值。"""
    rows = (db.query(FolioItem)
            .filter(FolioItem.reservation_id == res_id, FolioItem.category == "room_charge")
            .all())
    return money(sum(x.amount for x in rows))


def res_out(db: Session, r: Reservation, *, merged: bool = False) -> ReservationOut:
    guest = db.get(Guest, r.guest_id)
    rt = db.get(RoomType, r.room_type_id)
    room = db.get(Room, r.room_id) if r.room_id else None
    ch = db.get(Channel, r.channel_id) if r.channel_id else None
    op = db.get(User, r.created_by) if r.created_by else None
    nights = (r.check_out - r.check_in).days
    items_total, paid_total = folio_totals(db, r.id)
    bal = money(items_total - paid_total)
    return ReservationOut(
        id=r.id, code=r.code,
        guest_id=r.guest_id,
        guest_name=guest.name if guest else "",
        guest_phone=guest.phone if guest else "",
        vip_level=guest.vip_level if guest else "",
        room_type_id=r.room_type_id,
        room_type_name=rt.name if rt else "",
        room_id=r.room_id,
        room_number=room.room_number if room else None,
        room_status=room.status if room else None,
        check_in=r.check_in, check_out=r.check_out,
        actual_check_out=r.actual_check_out,
        nights=nights,
        status=r.status,
        channel_id=r.channel_id,
        channel_name=ch.name if ch else None,
        channel_color=ch.color if ch else None,
        rate=r.rate, stay_type=r.stay_type, hours=r.hours,
        notes=r.notes,
        balance_due=max(0.0, bal),
        refund_due=max(0.0, money(-bal)),
        paid_total=paid_total,
        room_charge_total=room_charge_total_of(db, r.id),
        merged=merged,
        external_ref=r.external_ref,
        operator_name=op.name if op else None,
        created_at=r.created_at,
    )


def gen_code(db: Session, check_in: date) -> str:
    n = db.query(Reservation).filter(
        Reservation.check_in == check_in).count() + 1
    while True:
        code = f"YQ{check_in:%Y%m%d}{n:02d}"
        if not db.query(Reservation).filter(Reservation.code == code).first():
            return code
        n += 1


def recalc_room_charge(db: Session, r: Reservation, *, total_override: float | None = None) -> None:
    """按当前房价与住期重算房费账目，并把多条房费行收拢为一条。

    连住合并（自动并入 / 手动 merge-chain）与延住都会让一笔订单挂多条 room_charge：
    拖动改期或编辑总额若只重算首条，会与追加行叠加产生双重计费（旧已知边界）。
    这里按「total_override 或新 rate × 晚数/小时数」重写首条并删除其余房费行——改期后的整单房费
    只有一条按新口径计的账目；杂费（category='other'）与收款不受影响。"""
    fees = (db.query(FolioItem)
            .filter(FolioItem.reservation_id == r.id, FolioItem.category == "room_charge")
            .order_by(FolioItem.id)
            .all())
    if not fees:
        return
    first, extra = fees[0], fees[1:]
    if r.stay_type == "hourly":
        amount = money(total_override) if total_override is not None else money(r.hours * r.rate)
        first.amount = amount
        first.description = _room_charge_desc("钟点房费", "hourly", r.hours, r.rate, amount)
    else:
        nights = (r.check_out - r.check_in).days
        amount = money(total_override) if total_override is not None else money(nights * r.rate)
        first.amount = amount
        first.description = _room_charge_desc("房费", "normal", nights, r.rate, amount)
    for x in extra:
        db.delete(x)


def upsert_guest(db: Session, hotel_id: int, name: str, phone: str, id_number: str) -> Guest:
    g = None
    id_clean = (id_number or "").strip()
    if phone:
        g = db.query(Guest).filter(Guest.hotel_id == hotel_id, Guest.phone == phone).first()
    if g is None and not phone:
        g = db.query(Guest).filter(Guest.hotel_id == hotel_id, Guest.name == name).first()
    if g is None:
        # 新建档前校验证件号：走 (hotel_id, id_number_hash) 盲索引 O(log N)，不扫全表解密
        if id_clean:
            id_hash = hash_id_number(id_clean)
            other = (
                db.query(Guest)
                .filter(Guest.hotel_id == hotel_id, Guest.id_number_hash == id_hash)
                .first()
            )
            if other is not None:
                raise HTTPException(
                    400, f"证件号已属于客户档案「{other.name}」，请在客人联想中选择该档案")
        g = Guest(
            hotel_id=hotel_id, name=name.strip(), phone=phone.strip(),
            id_number=encrypt_field(id_clean),
            id_number_hash=hash_id_number(id_clean),
            id_number_last4_hash=hash_id_last4(id_clean),
        )
        db.add(g)
        db.flush()
    else:
        if id_clean and not g.id_number:
            g.id_number = encrypt_field(id_clean)
            g.id_number_hash = hash_id_number(id_clean)
            g.id_number_last4_hash = hash_id_last4(id_clean)
    return g


def _notes_append(old: str, new: str) -> str:
    """连住并入时合并备注：追加不重复的片段，截到列宽 200。"""
    old = (old or "").strip()
    new = (new or "").strip()
    if not new or new in old:
        return old
    joined = f"{old}；{new}" if old else new
    return joined[:200]


def apply_guest_identity_changes(db: Session, r: Reservation, g: Guest | None,
                                 new_name: str | None, new_phone: str | None,
                                 changes: list[str]) -> None:
    """客人姓名 / 手机号更正：改的是 guests 档案本身（该客人全部订单跟随更新）。

    空姓名 400；手机号同店撞其他档案 400（按手机号复用档案是预订创建的联动口径，
    同店两档案共用一个号码会让自动挂档无所适从）。变更摘要追加进 changes。"""
    if new_name is not None and not new_name:
        raise HTTPException(400, "客人姓名不能为空")
    if new_phone is not None and new_phone and g:
        dup = (db.query(Guest)
               .filter(Guest.hotel_id == r.hotel_id, Guest.phone == new_phone,
                       Guest.id != g.id)
               .first())
        if dup:
            raise HTTPException(400, f"手机号已属于客户档案「{dup.name}」，请核对后再改")
    if g:
        if new_name is not None and new_name != g.name:
            changes.append(f"姓名 {g.name}→{new_name}")
            g.name = new_name
        if new_phone is not None and new_phone != g.phone:
            changes.append(f"手机号 {g.phone or '未留'}→{new_phone or '未留'}")
            g.phone = new_phone


def apply_channel_and_notes_changes(db: Session, r: Reservation,
                                    channel_id: int | None, notes: str | None,
                                    changes: list[str]) -> None:
    """预订来源 / 备注（编辑预订与在住登记编辑共用：本店校验、变更摘要）。"""
    if channel_id is not None and channel_id != r.channel_id:
        ch = db.get(Channel, channel_id)
        if not ch or ch.hotel_id != r.hotel_id:
            raise HTTPException(400, "来源渠道不存在")
        if not ch.is_active:
            raise HTTPException(400, f"预订渠道「{ch.name}」已停用")
        old = db.get(Channel, r.channel_id) if r.channel_id else None
        changes.append(f"来源 {old.name if old else '未填'}→{ch.name}")
        r.channel_id = ch.id
    if notes is not None and notes != r.notes:
        changes.append(f"备注「{r.notes or '空'}」→「{notes or '空'}」")
        r.notes = notes


def join_chain_target(db: Session, *, hotel_id: int, guest_id: int,
                      channel_id: int | None, room_id: int | None,
                      room_type_id: int, check_in: date, check_out: date) -> Reservation | None:
    """找可并入的连住订单（开单自动并入的判定核心）。

    条件全部满足才并入：同店、同客人、同来源、同一笔住法（整晚）、状态仍在
    pending/confirmed/checked_in、且日期严格首尾相接（本单接在它后面，或本单接在它前面）。
    已退房 / 已取消 / 钟点房一律不参与（历史账目口径不动、钟点按小时计不按夜连片）。
    房间：指定房号要求同房号；按房型预订要求同房型且该房在新增夜次无冲突（冲突则返回 None
    让调用方正常新建——不能因为「想并」而忽略占房校验）。"""
    candidates = (db.query(Reservation)
                  .filter(Reservation.hotel_id == hotel_id,
                          Reservation.guest_id == guest_id,
                          Reservation.stay_type == "normal",
                          Reservation.external_ref.is_(None),
                          Reservation.status.in_(["pending", "confirmed", "checked_in"]))
                  .all())
    best = None
    for c in candidates:
        if (c.channel_id or None) != (channel_id or None):
            continue
        if c.check_out == check_in:      # 接在它后面（最常见：按晚续开下一晚）
            extend_in, extend_out = c.check_out, check_out
        elif c.check_in == check_out and c.status != "checked_in":
            # 接在它前面（补开更早的一晚）；已在住的单只能往后延，往前插会破坏已办入住的住期
            extend_in, extend_out = check_in, c.check_in
        else:
            continue
        if room_id is not None:
            if c.room_id != room_id:
                continue
        else:
            if c.room_type_id != room_type_id:
                continue
            # 冲突口径对齐规则 3a：在住单按「延住」算——只按未到店预订计冲突
            # （include_checked_in=False）；未到店的单照常全量校验（在住也算占房）
            if c.room_id is not None and blocking_ids(
                    db, hotel_id, c.room_id, extend_in, extend_out,
                    exclude=c.id, include_checked_in=(c.status != "checked_in")):
                continue
        # 同客同房命中多个（前后各一笔）时优先「接在后面」——续住语义更常见
        rank = 0 if c.check_out == check_in else 1
        if best is None or rank < best[0]:
            best = (rank, c)
    return best[1] if best else None


def absorb_into_chain(db: Session, target: Reservation, body: ReservationBody,
                      rate: float, nights: int, user: User, *,
                      amount_override: float | None = None) -> Reservation:
    """把本次开单并入连住目标订单：扩展住期 + 追加一条房费行（原房费行不动）。

    价格口径：新晚数按本单自己的 rate（或 total_amount 原值）追加「续住房费」，不篡改已开价格
    （相邻两晚房价不同也照并，整单应收 = 两段相加）。
    已入住的订单按延住口径写「延住房费」，状态与房态都不动。"""
    appending = target.check_out == body.check_in      # True=接在后面（续住）
    was_checked_in = target.status == "checked_in"
    if appending:
        target.check_out = body.check_out
    else:
        # 只可能是「接在前面」（补开更早的一晚）——join_chain_target 已排除在住单的前插
        target.check_in = body.check_in
    desc_prefix = "延住房费" if was_checked_in else "续住房费"
    amount = money(amount_override) if amount_override is not None else money(nights * rate)
    db.add(FolioItem(hotel_id=target.hotel_id, reservation_id=target.id,
                     category="room_charge",
                     description=_room_charge_desc(desc_prefix, "normal", nights, rate, amount),
                     amount=amount, created_by=user.id))
    target.notes = _notes_append(target.notes, body.notes)
    db.flush()
    g = db.get(Guest, target.guest_id)
    span = f"{body.check_in:%m/%d}–{body.check_out:%m/%d}"
    log_op(db, target.hotel_id, user, "reservation_merge", "reservation", target.id,
           f"连住并入 {g.name if g else ''} · {target.code}：{span} {nights} 晚 × ¥{fmt_money(rate)}"
           f"（应收 ¥{fmt_money(amount)}，{'延住' if was_checked_in else '续住'}，原房费保留）")
    return target


def _res_out_batch(db: Session, rows: list[Reservation]) -> list[ReservationOut]:
    """批量序列化预订列表：将每条 10 次 SQL 的 N+1 压缩为常数次批量查询。"""
    if not rows:
        return []
    res_ids = [r.id for r in rows]
    guest_ids = {r.guest_id for r in rows}
    type_ids = {r.room_type_id for r in rows}
    room_ids = {r.room_id for r in rows if r.room_id}
    ch_ids = {r.channel_id for r in rows if r.channel_id}
    user_ids = {r.created_by for r in rows if r.created_by}

    guests = {g.id: g for g in db.query(Guest).filter(Guest.id.in_(guest_ids)).all()} if guest_ids else {}
    types = {t.id: t for t in db.query(RoomType).filter(RoomType.id.in_(type_ids)).all()} if type_ids else {}
    rooms = {rm.id: rm for rm in db.query(Room).filter(Room.id.in_(room_ids)).all()} if room_ids else {}
    channels = {c.id: c for c in db.query(Channel).filter(Channel.id.in_(ch_ids)).all()} if ch_ids else {}
    users = {u.id: u for u in db.query(User).filter(User.id.in_(user_ids)).all()} if user_ids else {}

    charge_rows = (
        db.query(
            FolioItem.reservation_id,
            sa_func.sum(FolioItem.amount),
            sa_func.sum(sa_case((FolioItem.category == "room_charge", FolioItem.amount), else_=0)),
        )
        .filter(FolioItem.reservation_id.in_(res_ids))
        .group_by(FolioItem.reservation_id)
        .all()
    )
    all_charges = {rid: total for rid, total, _ in charge_rows}
    room_charges = {rid: rc for rid, _, rc in charge_rows}
    all_pays = dict(
        db.query(Payment.reservation_id, sa_func.sum(Payment.amount))
        .filter(Payment.reservation_id.in_(res_ids))
        .group_by(Payment.reservation_id).all()
    )

    out: list[ReservationOut] = []
    for r in rows:
        g = guests.get(r.guest_id)
        rt = types.get(r.room_type_id)
        rm = rooms.get(r.room_id) if r.room_id else None
        ch = channels.get(r.channel_id) if r.channel_id else None
        creator = users.get(r.created_by) if r.created_by else None
        items_total = money(all_charges.get(r.id) or 0)
        paid_total = money(all_pays.get(r.id) or 0)
        rc_total = money(room_charges.get(r.id) or 0)
        raw_bal = money(items_total - paid_total)
        bal = max(0.0, raw_bal)
        refund = max(0.0, money(-raw_bal))
        out.append(ReservationOut(
            id=r.id, code=r.code,
            guest_id=r.guest_id,
            guest_name=g.name if g else "",
            guest_phone=g.phone if g else "",
            vip_level=g.vip_level if g else "",
            room_type_id=r.room_type_id,
            room_type_name=rt.name if rt else "",
            room_id=r.room_id,
            room_number=rm.room_number if rm else None,
            room_status=rm.status if rm else None,
            check_in=r.check_in, check_out=r.check_out,
            actual_check_out=r.actual_check_out,
            nights=(r.check_out - r.check_in).days,
            status=r.status,
            channel_id=r.channel_id,
            channel_name=ch.name if ch else None,
            channel_color=ch.color if ch else None,
            rate=r.rate,
            stay_type=r.stay_type,
            hours=r.hours,
            notes=r.notes,
            balance_due=bal,
            refund_due=refund,
            paid_total=paid_total,
            room_charge_total=rc_total,
            merged=False,
            external_ref=r.external_ref,
            operator_name=creator.name if creator else None,
            created_at=r.created_at,
        ))
    return out


def _apply_list_filters(qy, *, date_str: str | None = None, from_date: str | None = None,
                        to_date: str | None = None, q: str | None = None):
    """预订列表与状态计数共用的过滤口径，保证分页与角标严格一致。"""
    if date_str:
        d = _parse_iso_date(date_str, "抵店日期")
        qy = qy.filter(Reservation.check_in == d)
    if from_date:
        qy = qy.filter(Reservation.check_out > _parse_iso_date(from_date, "开始日期"))
    if to_date:
        qy = qy.filter(Reservation.check_in < _parse_iso_date(to_date, "结束日期"))
    if q and q.strip():
        escaped = q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        kw = f"%{escaped}%"
        qy = (
            qy.outerjoin(Guest, Reservation.guest_id == Guest.id)
            .outerjoin(Room, Reservation.room_id == Room.id)
            .filter(or_(
                Guest.name.ilike(kw, escape="\\"),
                Guest.phone.ilike(kw, escape="\\"),
                Reservation.code.ilike(kw, escape="\\"),
                Room.room_number.ilike(kw, escape="\\"),
            ))
        )
    return qy


# ---------- 列表 ----------
@router.get("")
def list_reservations(
    response: Response,
    date_str: str | None = Query(None, alias="date"),      # 抵店日期
    status: str | None = None,
    q: str | None = None,             # 客人 / 手机号 / 预订号 / 房号
    from_date: str | None = None,
    to_date: str | None = None,
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    hotel_id: int | None = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    require_roles(user, _FRONT_ROLES, "无权限查看预订列表")
    hid = resolve_hotel_id(db, user, hotel_id)
    qy = _apply_list_filters(
        db.query(Reservation).filter(Reservation.hotel_id == hid),
        date_str=date_str, from_date=from_date, to_date=to_date, q=q,
    )
    if status and status != "all":
        qy = qy.filter(Reservation.status == status)
    total = qy.count()
    response.headers["X-Total-Count"] = str(total)
    qy = qy.order_by(Reservation.check_in.desc(), Reservation.id.desc())
    if offset:
        qy = qy.offset(offset)
    qy = qy.limit(limit)
    return _res_out_batch(db, qy.all())


# ---------- 状态计数（预订页分页后的各状态角标） ----------
@router.get("/status-counts")
def reservation_status_counts(
    date_str: str | None = Query(None, alias="date"),
    q: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    hotel_id: int | None = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    require_roles(user, _FRONT_ROLES, "无权限查看预订列表")
    hid = resolve_hotel_id(db, user, hotel_id)
    qy = _apply_list_filters(
        db.query(Reservation.status, sa_func.count(Reservation.id)).filter(Reservation.hotel_id == hid),
        date_str=date_str, from_date=from_date, to_date=to_date, q=q,
    )
    rows = qy.group_by(Reservation.status).all()
    counts = {st: int(cnt) for st, cnt in rows}
    total = sum(counts.values())
    return {
        "all": total,
        "pending": counts.get("pending", 0),
        "confirmed": counts.get("confirmed", 0),
        "checked_in": counts.get("checked_in", 0),
        "checked_out": counts.get("checked_out", 0),
        "no_show": counts.get("no_show", 0),
        "cancelled": counts.get("cancelled", 0),
    }


# ---------- 账务分页与汇总（SQL 下推过滤，避免拉取全量历史已离店订单） ----------
@router.get("/billing")
def billing_reservations(
    response: Response,
    tab: str = Query("active"),
    q: str | None = None,
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    hotel_id: int | None = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """账务页专用聚合与分页：
    tab = active（默认：在住或未结清或待退款）| inhouse | unpaid | overpaid | all。
    顶部卡片汇总由 SQL 条件聚合一次算出；列表在 SQL 层过滤并分页，不再拉取全库历史离店单。
    """
    require_roles(user, _FRONT_ROLES, "无权限查看账务列表")
    if tab not in ("active", "inhouse", "unpaid", "overpaid", "all"):
        raise HTTPException(400, "无效的账务筛选标签")
    hid = resolve_hotel_id(db, user, hotel_id)

    charge_sq = (
        db.query(FolioItem.reservation_id.label("rid"), sa_func.sum(FolioItem.amount).label("chg"))
        .filter(FolioItem.hotel_id == hid)
        .group_by(FolioItem.reservation_id)
        .subquery()
    )
    pay_sq = (
        db.query(Payment.reservation_id.label("rid"), sa_func.sum(Payment.amount).label("paid"))
        .filter(Payment.hotel_id == hid)
        .group_by(Payment.reservation_id)
        .subquery()
    )
    bal_expr = sa_func.coalesce(charge_sq.c.chg, 0) - sa_func.coalesce(pay_sq.c.paid, 0)

    stat_row = (
        db.query(
            sa_func.count(Reservation.id),
            sa_func.sum(sa_case((Reservation.status == "checked_in", 1), else_=0)),
            sa_func.sum(sa_case(((Reservation.status == "checked_in") & (bal_expr >= 0.005), 1), else_=0)),
            sa_func.sum(sa_case(((Reservation.status == "checked_in") & (bal_expr >= 0.005), bal_expr), else_=0)),
            sa_func.sum(sa_case((bal_expr >= 0.005, 1), else_=0)),
            sa_func.sum(sa_case((bal_expr >= 0.005, bal_expr), else_=0)),
            sa_func.sum(sa_case((bal_expr <= -0.005, 1), else_=0)),
            sa_func.sum(sa_case((bal_expr <= -0.005, -bal_expr), else_=0)),
        )
        .select_from(Reservation)
        .outerjoin(charge_sq, Reservation.id == charge_sq.c.rid)
        .outerjoin(pay_sq, Reservation.id == pay_sq.c.rid)
        .filter(Reservation.hotel_id == hid, Reservation.status.in_(["checked_in", "checked_out"]))
        .one()
    )
    summary = {
        "total_count": int(stat_row[0] or 0),
        "inhouse_count": int(stat_row[1] or 0),
        "inhouse_unpaid_count": int(stat_row[2] or 0),
        "inhouse_unpaid_amount": money(stat_row[3] or 0),
        "unpaid_count": int(stat_row[4] or 0),
        "unpaid_amount": money(stat_row[5] or 0),
        "overpaid_count": int(stat_row[6] or 0),
        "overpaid_amount": money(stat_row[7] or 0),
    }

    list_qy = (
        db.query(Reservation)
        .outerjoin(charge_sq, Reservation.id == charge_sq.c.rid)
        .outerjoin(pay_sq, Reservation.id == pay_sq.c.rid)
        .filter(Reservation.hotel_id == hid, Reservation.status.in_(["checked_in", "checked_out"]))
    )
    if tab == "active":
        list_qy = list_qy.filter(or_(
            Reservation.status == "checked_in",
            bal_expr >= 0.005,
            bal_expr <= -0.005,
        ))
    elif tab == "inhouse":
        list_qy = list_qy.filter(Reservation.status == "checked_in")
    elif tab == "unpaid":
        list_qy = list_qy.filter(bal_expr >= 0.005)
    elif tab == "overpaid":
        list_qy = list_qy.filter(bal_expr <= -0.005)

    list_qy = _apply_list_filters(list_qy, q=q)
    total = list_qy.count()
    response.headers["X-Total-Count"] = str(total)

    if tab == "unpaid":
        list_qy = list_qy.order_by(bal_expr.desc(), Reservation.id.desc())
    elif tab == "overpaid":
        list_qy = list_qy.order_by(bal_expr.asc(), Reservation.id.desc())
    else:
        list_qy = list_qy.order_by(
            sa_case((Reservation.status == "checked_in", 0), else_=1),
            bal_expr.desc(),
            Reservation.check_in.desc(),
            Reservation.id.desc(),
        )
    if offset:
        list_qy = list_qy.offset(offset)
    rows = list_qy.limit(limit).all()
    return {
        "summary": summary,
        "total": total,
        "items": _res_out_batch(db, rows),
    }


# ---------- 创建（预订管理 / 房态盘直接预订共用） ----------
@router.post("")
def create_reservation(body: ReservationBody, hotel_id: int | None = None,
                       user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _FRONT_ROLES, "无权限创建预订")
    hid = resolve_hotel_id(db, user, hotel_id)
    assert_hotel_active(db, hid)
    if body.rate is not None and body.rate < 0:
        raise HTTPException(400, "房价不能为负数")
    if body.total_amount is not None and body.total_amount < 0:
        raise HTTPException(400, "房费总价不能为负数")

    # 钟点房：占用整日（check_out 固定为 check_in + 1，调用方可省略），按时长计价
    if body.stay_type == "hourly":
        if not (1 <= body.hours <= 12):
            raise HTTPException(400, "钟点房时长需在 1–12 小时之间")
        check_in = body.check_in
        check_out = check_in + timedelta(days=1)
        nights = 1
        hours = body.hours
    else:
        if body.hours:
            raise HTTPException(400, "仅钟点房可指定入住时长")
        if body.check_out is None or body.check_out <= body.check_in:
            raise HTTPException(400, "离店日期必须晚于入住日期")
        check_in, check_out = body.check_in, body.check_out
        nights = (check_out - check_in).days
        if nights > _MAX_STAY_NIGHTS:
            raise HTTPException(400, f"单次入住晚数不能超过 {_MAX_STAY_NIGHTS} 晚")
        hours = 0

    room = None
    rt = None
    if body.room_id:
        lock_rooms_for_write(db, hid, room_id=body.room_id)
        room = db.get(Room, body.room_id)
        if not room or room.hotel_id != hid:
            raise HTTPException(400, "客房不存在")
        if room.status == "maintenance":
            raise HTTPException(400, f"{room.room_number} 维修中，不可预订")
        if blocking_ids(db, hid, room.id, check_in, check_out):
            raise HTTPException(409, f"{room.room_number} 所选时段已被占用")
        rt = db.get(RoomType, room.room_type_id)
        rate = body.rate if body.rate is not None else rt.base_price
        room_type_id = rt.id
    else:
        if not body.room_type_id:
            raise HTTPException(400, "请选择房型或指定房号")
        rt = db.get(RoomType, body.room_type_id)
        if not rt or rt.hotel_id != hid:
            raise HTTPException(400, "房型不存在")
        lock_rooms_for_write(db, hid, room_type_id=rt.id)
        rate = body.rate if body.rate is not None else rt.base_price
        room_type_id = rt.id

    if body.stay_type == "hourly":
        # 铁律：房型未配置钟点价档位不可按钟点房售卖——显式传价也不放行
        tiers = db.query(HourlyRate).filter(HourlyRate.room_type_id == rt.id).all() if rt else []
        if not tiers:
            raise HTTPException(400, f"房型「{rt.name if rt else ''}」未配置钟点价，不能按钟点房售卖，请先在设置 → 房型 中配置")
        if body.total_amount is not None:
            if body.total_amount <= 0:
                raise HTTPException(400, "请设置钟点房价")
            fee_amount = money(body.total_amount)
            rate = money(fee_amount / hours)
        elif body.rate is None:
            # 默认价：hours 精确命中档位时直接保留档位整单原价（避免如 3h ¥80 先除后乘变 ¥80.01）；
            # 未命中档位回落最大档折合单价
            rate, fee_amount = _hourly_default_for(db, rt, hours)
        elif rate <= 0:
            raise HTTPException(400, "请设置钟点房价")
        else:
            fee_amount = money(hours * rate)
    else:
        if body.total_amount is not None:
            fee_amount = money(body.total_amount)
            rate = money(fee_amount / nights)
        else:
            fee_amount = money(nights * rate)

    if body.channel_id:
        ch = db.get(Channel, body.channel_id)
        if not ch or ch.hotel_id != hid:
            raise HTTPException(400, "来源渠道不存在")
        if not ch.is_active:
            raise HTTPException(400, f"预订渠道「{ch.name}」已停用")

    guest = upsert_guest(db, hid, body.guest_name, body.guest_phone, body.guest_id_number)

    # 预收款校验提前到写入前（金额/方式/备注任一非法都直接 400，不留半成品订单）；
    # 实际 Payment 写入在建单或并入之后（两条路径都要收——并入单同样会带押金）
    deposit_amt = money(body.deposit_amount) if body.deposit_amount is not None else 0.0
    deposit_remark = ""
    if deposit_amt > 0:
        deposit_remark = (body.deposit_remark or "").strip()
        if len(deposit_remark) > 120:
            raise HTTPException(400, "备注最多 120 字")
        assert_method_usable(db, hid, body.deposit_method)

    def _write_deposit(res: Reservation) -> bool:
        """把预收款落成一笔 Payment + payment 日志（新建与连住并入两条路径共用）。"""
        if deposit_amt <= 0:
            return False
        db.add(Payment(hotel_id=hid, reservation_id=res.id,
                       method=body.deposit_method, amount=deposit_amt,
                       remark=deposit_remark, created_by=user.id))
        db.flush()
        log_op(db, hid, user, "payment", "payment", res.id,
               f"预收款 ¥{fmt_money(deposit_amt)} · {pay_method_label(db, hid, body.deposit_method)}{_remark_suffix(deposit_remark)}")
        return True

    # 连住自动并入：同客 / 同来源 / 同房（或同房型）/ 日期首尾相接 且仍在预订或已入住 →
    # 不新建订单，直接扩原单住期并追加一条房费（原房费保留，价格不同也照并）。
    # 钟点房不参与（按小时计不按夜连片），已退房/已取消不参与（历史账目口径不动）。
    if body.stay_type == "normal":
        target = join_chain_target(
            db, hotel_id=hid, guest_id=guest.id, channel_id=body.channel_id,
            room_id=room.id if room else None, room_type_id=room_type_id,
            check_in=check_in, check_out=check_out)
        if target is not None:
            # 统一锁顺序（已持有 Room 锁 → 再锁目标 Reservation，防止与退房/延住等并发竞态）
            locked_target = lock_reservation(db, target.id)
            if locked_target is not None and locked_target.status in ("pending", "confirmed", "checked_in"):
                absorb_into_chain(db, locked_target, body, rate, nights, user, amount_override=fee_amount)
                if _write_deposit(locked_target):
                    log_op(db, hid, user, "reservation_extend", "reservation", locked_target.id,
                           f"连住并入收预收款 ¥{fmt_money(deposit_amt)}（{_remark_suffix(deposit_remark).lstrip(' ·')}）")
                db.commit()
                return res_out(db, locked_target, merged=True)

    if room is None:
        # 按房型预订且没有可并入的连住单：此时再校验可售数量并预占空净房
        free = free_rooms(db, hid, rt.id, check_in, check_out)
        if not free:
            raise HTTPException(409, "所选房型该时段已满房")
        room = free[0]  # 预留空净房；入住时允许改派

    r = Reservation(
        hotel_id=hid,
        code=gen_code(db, check_in),
        guest_id=guest.id,
        room_type_id=room_type_id,
        room_id=room.id if room else None,
        check_in=check_in,
        check_out=check_out,
        status=body.status,
        channel_id=body.channel_id,
        rate=rate,
        stay_type=body.stay_type,
        hours=hours,
        notes=body.notes,
        created_by=user.id,
    )
    db.add(r)
    db.flush()
    # 预生成房费账目（在住挂账可见；整单总价优先按原值入账避免除不尽丢 1 分）
    if body.stay_type == "hourly":
        fee_desc = _room_charge_desc("钟点房费", "hourly", hours, rate, fee_amount)
    else:
        fee_desc = _room_charge_desc("房费", "normal", nights, rate, fee_amount)
    db.add(FolioItem(
        hotel_id=hid, reservation_id=r.id, category="room_charge",
        description=fee_desc,
        amount=fee_amount, created_by=user.id,
    ))
    # 预收款：校验已在建单前完成（_write_deposit 落账 + payment 日志）
    deposit_paid = _write_deposit(r)
    stay_tag = " · 钟点" if body.stay_type == "hourly" else ""
    log_op(db, hid, user, "reservation_create", "reservation", r.id,
           f"创建预订 {r.code} · {guest.name} · {rt.name}{(' · ' + room.room_number + ' 房') if room else ''} · {check_in:%m/%d}–{check_out:%m/%d}{stay_tag}"
           + (f" · 预收款 ¥{fmt_money(deposit_amt)}" if deposit_paid else ""))
    db.commit()
    return res_out(db, r)


# ---------- 编辑预订（拖动改期 / 换房 / 日期房价 / 客人姓名手机号 / 来源备注） ----------
@router.patch("/{res_id}")
def move_reservation(res_id: int, body: ReservationPatch,
                     user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _FRONT_ROLES, "无权限编辑预订")
    r = lock_reservation_with_rooms(db, res_id, extra_room_id=body.room_id, lock_room_type=True)
    if not r or (not can_access_hotel(db, user, r.hotel_id)):
        raise HTTPException(404, "预订不存在")
    if r.status not in ("pending", "confirmed", "checked_in"):
        raise HTTPException(400, "当前状态不可调整（仅待确认 / 已确认 / 在住可拖动）")
    if body.rate is not None and body.rate < 0:
        raise HTTPException(400, "房价不能为负数")
    if body.total_amount is not None and body.total_amount < 0:
        raise HTTPException(400, "房价不能为负数")
    if r.stay_type == "hourly" and (
        (body.check_in is not None and body.check_in != r.check_in)
        or (body.check_out is not None and body.check_out != r.check_out)
    ):
        raise HTTPException(400, "钟点房预订不可拖动改期（占整日固定），如需调整请延住或重新开单")

    cin = body.check_in or r.check_in
    cout = body.check_out or r.check_out
    if cout <= cin:
        raise HTTPException(400, "离店日期必须晚于入住日期")
    if (cout - cin).days > _MAX_STAY_NIGHTS:
        raise HTTPException(400, f"入住晚数不能超过 {_MAX_STAY_NIGHTS} 晚")
    if r.status == "checked_in" and cin > date.today():
        raise HTTPException(400, "在住预订的入住日期不能晚于今天")

    old_room = db.get(Room, r.room_id) if r.room_id else None
    span_changed = (cin, cout) != (r.check_in, r.check_out)
    units = r.hours if r.stay_type == "hourly" else (cout - cin).days
    old_rc_total = room_charge_total_of(db, r.id)
    if body.total_amount is not None:
        new_rate = money(body.total_amount / max(1, units))
        rate_changed = abs(body.total_amount - old_rc_total) >= 0.005 or new_rate != r.rate
    else:
        new_rate = body.rate
        rate_changed = body.rate is not None and body.rate != r.rate

    if body.room_id is not None or r.room_id is not None:
        new_room_id = body.room_id if body.room_id is not None else r.room_id
        lock_rooms_for_write(db, r.hotel_id, room_id=new_room_id)
        room = db.get(Room, new_room_id)
        if not room or room.hotel_id != r.hotel_id:
            raise HTTPException(400, "客房不存在")
        if room.status == "maintenance":
            raise HTTPException(400, f"{room.room_number} 维修中，不可调入")
        conflict = blocking_ids(db, r.hotel_id, room.id, cin, cout, exclude=r.id)
        if conflict:
            raise HTTPException(409, f"{room.room_number} 所选时段已被占用")
        room_changed = new_room_id != r.room_id
        if r.status == "checked_in" and room_changed and old_room:
            other_in = db.query(Reservation).filter(
                Reservation.hotel_id == r.hotel_id,
                Reservation.room_id == old_room.id,
                Reservation.status == "checked_in",
                Reservation.id != r.id,
            ).count()
            if not other_in and old_room.status != "maintenance":
                old_room.status = "vacant_dirty"
            room.status = "occupied"
        r.room_id = room.id
        if room.room_type_id != r.room_type_id:
            r.room_type_id = room.room_type_id
    else:
        room = None
        room_changed = False
        if span_changed:
            lock_rooms_for_write(db, r.hotel_id, room_type_id=r.room_type_id)
            if not free_rooms(db, r.hotel_id, r.room_type_id, cin, cout, exclude_res_id=r.id):
                raise HTTPException(409, "所选新住期该房型已满房")

    r.check_in = cin
    r.check_out = cout
    if rate_changed and new_rate is not None:
        r.rate = new_rate

    if span_changed or rate_changed:
        recalc_room_charge(db, r, total_override=body.total_amount)

    guest = db.get(Guest, r.guest_id)
    changes: list[str] = []
    apply_guest_identity_changes(
        db, r, guest,
        body.guest_name.strip() if body.guest_name is not None else None,
        body.guest_phone.strip() if body.guest_phone is not None else None,
        changes)
    apply_channel_and_notes_changes(db, r, body.channel_id, body.notes, changes)

    detail = []
    if room_changed:
        detail.append(f"{old_room.room_number if old_room else '—'} → {room.room_number if room else '—'}")
    if span_changed:
        detail.append(f"{cin:%m/%d}–{cout:%m/%d}")
    if rate_changed:
        if body.total_amount is not None:
            detail.append(f"房费总价 ¥{fmt_money(body.total_amount)}")
        else:
            detail.append(f"房价 ¥{fmt_money(body.rate)}/晚")
    detail.extend(changes)
    log_op(db, r.hotel_id, user, "reservation_move", "reservation", r.id,
           f"编辑预订 {r.code}（{guest.name if guest else ''}）：{' · '.join(detail) or '无变化'}")
    db.commit()
    return res_out(db, r)


# ---------- 确认 ----------
@router.post("/{res_id}/confirm")
def confirm_reservation(res_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _FRONT_ROLES, "无权限确认预订")
    r = lock_reservation(db, res_id)
    if not r or (not can_access_hotel(db, user, r.hotel_id)):
        raise HTTPException(404, "预订不存在")
    if r.status != "pending":
        raise HTTPException(400, "仅「待确认」预订需要确认")
    r.status = "confirmed"
    g = db.get(Guest, r.guest_id)
    log_op(db, r.hotel_id, user, "reservation_confirm", "reservation", r.id,
           f"确认预订 {r.code}（{g.name if g else ''}）")
    db.commit()
    return res_out(db, r)


def cancel_reservation_in_tx(db: Session, r: Reservation, user: User) -> None:
    """在当前事务内取消一笔未到店预订（不主动 commit，供批量 OTA 取消/改签保持原子性）。"""
    if r.status not in ("pending", "confirmed"):
        raise HTTPException(400, "仅待确认 / 已确认的预订可取消")
    r.status = "cancelled"
    pays = db.query(Payment).filter(Payment.reservation_id == r.id).all()
    paid_total = money(sum(p.amount for p in pays))
    for p in pays:
        db.delete(p)
    g = db.get(Guest, r.guest_id)
    if paid_total > 0:
        log_op(db, r.hotel_id, user, "payment", "payment", r.id,
               f"取消预订清除收款 ¥{fmt_money(paid_total)}（共 {len(pays)} 笔，无退款凭证）")
    log_op(db, r.hotel_id, user, "reservation_cancel", "reservation", r.id,
           f"取消预订 {r.code}（{g.name if g else ''}）"
           + (f" · 清除已收款 ¥{fmt_money(paid_total)}" if paid_total > 0 else ""))


# ---------- 取消 ----------
@router.post("/{res_id}/cancel")
def cancel_reservation(res_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _FRONT_ROLES, "无权限取消预订")
    r = lock_reservation(db, res_id)
    if not r or (not can_access_hotel(db, user, r.hotel_id)):
        raise HTTPException(404, "预订不存在")
    cancel_reservation_in_tx(db, r, user)
    db.commit()
    return res_out(db, r)


# ---------- 标记未到店（No-Show：释放占房，原房费清零，已收定金转为违约金计入其他收入） ----------
@router.post("/{res_id}/no-show")
def mark_no_show(res_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _FRONT_ROLES, "无权限标记未到店")
    r = lock_reservation(db, res_id)
    if not r or (not can_access_hotel(db, user, r.hotel_id)):
        raise HTTPException(404, "预订不存在")
    if r.status not in ("pending", "confirmed"):
        raise HTTPException(400, "仅待确认 / 已确认的预订可标记未到店")
    if r.check_in > date.today():
        raise HTTPException(400, f"入住日期为 {r.check_in:%m/%d}，尚未到店日期，不可标记未到店")
    r.status = "no_show"
    # 清除原房费账目（不虚增未结欠款）；若已收定金，自动转为一条「未到店违约金」其他收入账目，
    # 使账单结清且精确计入经营报表「其他收入」（不虚增间夜与入住率）
    for item in (
        db.query(FolioItem)
        .filter(FolioItem.reservation_id == r.id, FolioItem.category == "room_charge")
        .all()
    ):
        db.delete(item)
    paid_total = folio_totals(db, r.id)[1]
    if paid_total > 0:
        db.add(FolioItem(
            hotel_id=r.hotel_id,
            reservation_id=r.id,
            category="other",
            description="未到店违约金（定金转收入）",
            amount=paid_total,
            created_by=user.id,
        ))
    db.flush()
    g = db.get(Guest, r.guest_id)
    log_op(db, r.hotel_id, user, "reservation_no_show", "reservation", r.id,
           f"标记未到店 {r.code}（{g.name if g else ''}）· 释放房态"
           + (f" · 已收定金 ¥{fmt_money(paid_total)} 转为违约金收入" if paid_total > 0 else ""))
    db.commit()
    return res_out(db, r)


# ---------- 撤销未到店（恢复已确认，撤销违约金并还原房费账目，带冲突校验） ----------
@router.post("/{res_id}/undo-no-show")
def undo_no_show(res_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _FRONT_ROLES, "无权限撤销未到店")
    r = lock_reservation_with_rooms(db, res_id, lock_room_type=True)
    if not r or (not can_access_hotel(db, user, r.hotel_id)):
        raise HTTPException(404, "预订不存在")
    if r.status != "no_show":
        raise HTTPException(400, "仅「未到店」预订可撤销")
    if r.room_id is not None:
        room = db.get(Room, r.room_id)
        if room and room.status == "maintenance":
            raise HTTPException(400, f"{room.room_number} 当前维修中，无法恢复该房预订")
        if blocking_ids(db, r.hotel_id, r.room_id, r.check_in, r.check_out, exclude=r.id):
            raise HTTPException(409, f"{room.room_number if room else '原客房'} 在该时段已被其他预订占用，无法撤销未到店")
    else:
        if not free_rooms(db, r.hotel_id, r.room_type_id, r.check_in, r.check_out, exclude_res_id=r.id):
            raise HTTPException(409, "所选房型该时段已满房，无法撤销未到店")

    r.status = "confirmed"
    for item in (
        db.query(FolioItem)
        .filter(
            FolioItem.reservation_id == r.id,
            FolioItem.category == "other",
            FolioItem.description == "未到店违约金（定金转收入）",
        )
        .all()
    ):
        db.delete(item)
    has_rc = (
        db.query(FolioItem)
        .filter(FolioItem.reservation_id == r.id, FolioItem.category == "room_charge")
        .first()
    )
    if not has_rc:
        if r.stay_type == "hourly":
            fee_amt = money(r.hours * r.rate)
            desc = _room_charge_desc("钟点房费", "hourly", r.hours, r.rate, fee_amt)
        else:
            nights = max(1, (r.check_out - r.check_in).days)
            fee_amt = money(nights * r.rate)
            desc = _room_charge_desc("房费", "normal", nights, r.rate, fee_amt)
        db.add(FolioItem(
            hotel_id=r.hotel_id,
            reservation_id=r.id,
            category="room_charge",
            description=desc,
            amount=fee_amt,
            created_by=user.id,
        ))
    db.flush()
    g = db.get(Guest, r.guest_id)
    log_op(db, r.hotel_id, user, "reservation_no_show_undo", "reservation", r.id,
           f"撤销未到店 {r.code}（{g.name if g else ''}）· 恢复已确认并还原房费")
    db.commit()
    return res_out(db, r)


# ---------- 钟点房到时列表（右下角提醒卡轮询源） ----------
@router.get("/overtime")
def hourly_overtime(user: User = Depends(get_current_user), db: Session = Depends(get_db),
                    hotel_id: int | None = Query(default=None)):
    """本店当前已到时的在住钟点房（now > 实际入住时刻 + 购买小时数），按超时降序。"""
    require_roles(user, _FRONT_ROLES, "无权限查看超时钟点房")
    hid = resolve_hotel_id(db, user, hotel_id)
    if hid is None:
        return []
    rows = (db.query(Reservation)
            .filter(Reservation.hotel_id == hid,
                    Reservation.stay_type == "hourly",
                    Reservation.status == "checked_in",
                    Reservation.actual_check_in.isnot(None))
            .all())
    now = datetime.now()
    overdue: list[tuple[Reservation, datetime, int]] = []
    for r in rows:
        due = r.actual_check_in + timedelta(hours=r.hours)
        over_min = int((now - due).total_seconds() // 60)
        if over_min > 0:
            overdue.append((r, due, over_min))
    if not overdue:
        return []
    ov_ids = [r.id for r, _, _ in overdue]
    rooms = {rm.id: rm for rm in db.query(Room).filter(Room.id.in_({r.room_id for r, _, _ in overdue if r.room_id})).all()}
    guests = {g.id: g for g in db.query(Guest).filter(Guest.id.in_({r.guest_id for r, _, _ in overdue})).all()}
    channels = {c.id: c for c in db.query(Channel).filter(Channel.id.in_({r.channel_id for r, _, _ in overdue if r.channel_id})).all()}
    chg_map = dict(db.query(FolioItem.reservation_id, sa_func.sum(FolioItem.amount))
                   .filter(FolioItem.reservation_id.in_(ov_ids)).group_by(FolioItem.reservation_id).all())
    pay_map = dict(db.query(Payment.reservation_id, sa_func.sum(Payment.amount))
                   .filter(Payment.reservation_id.in_(ov_ids)).group_by(Payment.reservation_id).all())
    out = []
    for r, due, over_min in overdue:
        room = rooms.get(r.room_id) if r.room_id else None
        g = guests.get(r.guest_id)
        ch = channels.get(r.channel_id) if r.channel_id else None
        items_total = money(chg_map.get(r.id) or 0)
        paid_total = money(pay_map.get(r.id) or 0)
        out.append({
            "reservation_id": r.id,
            "code": r.code,
            "room_number": room.room_number if room else "",
            "guest_name": g.name if g else "",
            "channel_name": ch.name if ch else "",
            "hours": r.hours,
            "check_in_at": r.actual_check_in.isoformat(),
            "due_at": due.isoformat(),
            "overtime_minutes": over_min,
            "balance_due": max(0.0, money(items_total - paid_total)),
        })
    out.sort(key=lambda x: -x["overtime_minutes"])
    return out


# ---------- 入住 ----------
@router.post("/{res_id}/check-in")
def check_in(res_id: int, body: CheckInBody, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _FRONT_ROLES, "无权限办理入住")
    r = lock_reservation_with_rooms(db, res_id, extra_room_id=body.room_id)
    if not r or (not can_access_hotel(db, user, r.hotel_id)):
        raise HTTPException(404, "预订不存在")
    assert_hotel_active(db, r.hotel_id)
    if r.status not in ("pending", "confirmed"):
        raise HTTPException(400, "仅待确认 / 已确认的预订可办理入住")
    if r.check_in > date.today():
        raise HTTPException(400, f"入住日期为 {r.check_in:%m/%d}，尚未到店，当前只能预订，入住日当天方可办理入住")
    lock_rooms_for_write(db, r.hotel_id, room_id=body.room_id)
    room = db.get(Room, body.room_id)
    if not room or room.hotel_id != r.hotel_id:
        raise HTTPException(400, "客房不存在")
    if room.status == "maintenance":
        raise HTTPException(400, f"{room.room_number} 维修中，不可入住")
    # 直接预订已锁定本房时允许房型差异；改派其他房间时房型必须一致
    if body.room_id != r.room_id and room.room_type_id != r.room_type_id:
        raise HTTPException(400, f"{room.room_number} 房型与预订不符")
    # 业务放宽：脏房、前客未退均可入住——冲突只按未到店预订计（checked_in 不阻挡）
    if blocking_ids(db, r.hotel_id, room.id, r.check_in, r.check_out,
                    exclude=r.id, include_checked_in=False):
        raise HTTPException(409, f"{room.room_number} 所选时段已被其他预订占用")

    # 若原预留了其他空房，不释放（预订记录仍挂最终房号）
    prev_status = room.status  # 覆盖前留档：脏房/前客在住要写进日志
    r.room_id = room.id
    r.status = "checked_in"
    # 实际入住时刻：钟点房到时提醒的口径（到时 = actual_check_in + hours）；撤销入住清空，
    # 撤销后再入住自然覆盖（多次重办取最后一次）
    r.actual_check_in = datetime.now()
    room.status = "occupied"

    if body.amount_received > 0:
        assert_method_usable(db, r.hotel_id, body.payment_method)
        db.add(Payment(hotel_id=r.hotel_id, reservation_id=r.id,
                       method=body.payment_method, amount=money(body.amount_received),
                       created_by=user.id))
        log_op(db, r.hotel_id, user, "payment", "payment", r.id,
               f"入住实收 ¥{fmt_money(body.amount_received)} · {pay_method_label(db, r.hotel_id, body.payment_method)}")
    g = db.get(Guest, r.guest_id)
    rt = db.get(RoomType, r.room_type_id)
    tag = "（前客未退）" if prev_status == "occupied" else ("（脏房入住）" if prev_status == "vacant_dirty" else "")
    log_op(db, r.hotel_id, user, "check_in", "reservation", r.id,
           f"办理入住 {g.name if g else ''} · {r.code} · 分配 {room.room_number} {rt.name if rt else ''}{tag}")
    db.commit()
    return res_out(db, r)


# ---------- 编辑在住登记信息（更正姓名 / 手机号 / 房价 / 来源 / 备注） ----------
@router.patch("/{res_id}/registration")
def edit_registration(res_id: int, body: RegistrationBody,
                      user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _FRONT_ROLES, "无权限编辑在住登记")
    r = lock_reservation_with_rooms(db, res_id)
    if not r or (not can_access_hotel(db, user, r.hotel_id)):
        raise HTTPException(404, "预订不存在")
    if r.status != "checked_in":
        raise HTTPException(400, "仅「在住」预订可编辑登记信息")

    g = db.get(Guest, r.guest_id)
    changes: list[str] = []

    new_name = body.guest_name.strip() if body.guest_name is not None else None
    new_phone = body.guest_phone.strip() if body.guest_phone is not None else None
    apply_guest_identity_changes(db, r, g, new_name, new_phone, changes)

    nights_changed = False
    if body.nights is not None:
        if r.stay_type == "hourly":
            raise HTTPException(400, "钟点房按小时计，请用「延住」调整时长")
        if not (1 <= body.nights <= _MAX_STAY_NIGHTS):
            raise HTTPException(400, f"入住天数需在 1–{_MAX_STAY_NIGHTS} 晚之间")
        new_out = r.check_in + timedelta(days=body.nights)
        if new_out != r.check_out:
            if r.room_id:
                lock_rooms_for_write(db, r.hotel_id, room_id=r.room_id)
                conflict = blocking_ids(db, r.hotel_id, r.room_id, r.check_in, new_out,
                                        exclude=r.id, include_checked_in=False)
                if conflict:
                    room = db.get(Room, r.room_id)
                    raise HTTPException(409, f"{room.room_number if room else '客房'} 新住期已被其他预订占用")
            changes.append(f"住期 {r.check_out:%m/%d}→{new_out:%m/%d}（{body.nights} 晚）")
            r.check_out = new_out
            nights_changed = True

    if body.rate is not None and body.rate < 0:
        raise HTTPException(400, "房价不能为负数")
    if body.total_amount is not None and body.total_amount < 0:
        raise HTTPException(400, "房价不能为负数")
    if body.total_amount is not None:
        units = r.hours if r.stay_type == "hourly" else (r.check_out - r.check_in).days
        old_rc_total = room_charge_total_of(db, r.id)
        new_rate = money(body.total_amount / max(1, units))
        rate_changed = abs(body.total_amount - old_rc_total) >= 0.005 or new_rate != r.rate
        if rate_changed:
            changes.append(f"房费 ¥{fmt_money(old_rc_total)}→¥{fmt_money(body.total_amount)}")
            r.rate = new_rate
    else:
        rate_changed = body.rate is not None and body.rate != r.rate
        if rate_changed:
            changes.append(f"房价 ¥{fmt_money(r.rate)}→¥{fmt_money(body.rate)}")
            r.rate = body.rate
    if rate_changed or nights_changed:
        recalc_room_charge(db, r, total_override=body.total_amount)

    apply_channel_and_notes_changes(db, r, body.channel_id, body.notes, changes)

    if not changes:
        return res_out(db, r)

    log_op(db, r.hotel_id, user, "reservation_edit", "reservation", r.id,
           f"编辑在住登记 {r.code}（{g.name if g else ''}）：{' · '.join(changes)}")
    db.commit()
    return res_out(db, r)


# ---------- 撤销入住（入住反向：退回已确认、房态转空脏，已收款保留） ----------
@router.post("/{res_id}/undo-check-in")
def undo_check_in(res_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _FRONT_ROLES, "无权限撤销入住")
    r = lock_reservation_with_rooms(db, res_id)
    if not r or (not can_access_hotel(db, user, r.hotel_id)):
        raise HTTPException(404, "预订不存在")
    if r.status != "checked_in":
        raise HTTPException(400, "仅「在住」预订可撤销入住")

    g = db.get(Guest, r.guest_id)
    room = db.get(Room, r.room_id) if r.room_id else None
    paid_total = money(sum(p.amount for p in db.query(Payment).filter(Payment.reservation_id == r.id).all()))

    r.status = "confirmed"
    r.actual_check_in = None

    other_guests = []
    if room:
        other_guests = (db.query(Reservation)
                        .filter(Reservation.hotel_id == r.hotel_id,
                                Reservation.room_id == room.id,
                                Reservation.status == "checked_in",
                                Reservation.id != r.id)
                        .all())
    if room and not other_guests and room.status != "maintenance":
        room.status = "vacant_dirty"

    log_op(db, r.hotel_id, user, "check_in_undo", "reservation", r.id,
           f"撤销入住 {g.name if g else ''} · {r.code} · {room.room_number if room else '未分配'} · "
           f"退回已确认"
           + (" · 房间维修中，房态不变" if room and room.status == "maintenance"
              else (" · 房态转空脏" if room and not other_guests else " · 同房仍有在住客人，房态不变"))
           + (f" · 已收款 ¥{fmt_money(paid_total)} 保留" if paid_total > 0 else ""))
    db.commit()
    return res_out(db, r)


# ---------- 撤销退房（退房反向：回到在住，已收款保留） ----------
@router.post("/{res_id}/undo-check-out")
def undo_check_out(res_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _FRONT_ROLES, "无权限撤销退房")
    r = lock_reservation_with_rooms(db, res_id)
    if not r or (not can_access_hotel(db, user, r.hotel_id)):
        raise HTTPException(404, "预订不存在")
    if r.status != "checked_out":
        raise HTTPException(400, "仅「已退房」预订可撤销退房")
    ref_out = r.actual_check_out or r.check_out
    if (date.today() - ref_out).days > 7:
        raise HTTPException(400, "离店已超过 7 天的历史订单不可撤销退房")

    g = db.get(Guest, r.guest_id)
    room = db.get(Room, r.room_id) if r.room_id else None
    paid_total = money(sum(p.amount for p in db.query(Payment).filter(Payment.reservation_id == r.id).all()))

    if room:
        lock_rooms_for_write(db, r.hotel_id, room_id=room.id)
        today = date.today()
        check_end = max(r.check_out, today + timedelta(days=1))
        conflicts = (db.query(Reservation)
                    .filter(Reservation.hotel_id == r.hotel_id,
                            Reservation.room_id == room.id,
                            Reservation.status.in_(["pending", "confirmed", "checked_in"]),
                            Reservation.check_in < check_end,
                            Reservation.check_out > r.check_in,
                            Reservation.id != r.id)
                    .all())
        if conflicts:
            detail = "、".join(f"{c.code} {c.check_in:%m/%d}–{c.check_out:%m/%d}" for c in conflicts)
            raise HTTPException(409, detail={
                "message": f"撤销退房后 {room.room_number} 在原住期或当前已有其他预订（{detail}），请先调整或取消新预订",
                "conflicts": [c.id for c in conflicts],
            })

    r.status = "checked_in"
    r.actual_check_out = None
    room_kept_maint = False
    if room:
        if room.status == "maintenance":
            room_kept_maint = True
        else:
            room.status = "occupied"

    log_op(db, r.hotel_id, user, "check_out_undo", "reservation", r.id,
           f"撤销退房 {g.name if g else ''} · {r.code} · {room.room_number if room else '未分配'} · 回到在住"
           + (" · 房间维修中，房态保持维修" if room_kept_maint else " · 房态恢复在住")
           + (f" · 已收款 ¥{fmt_money(paid_total)} 保留" if paid_total > 0 else ""))
    db.commit()
    return res_out(db, r)


# ---------- 更正实收（把整单已收金额调整到目标总额） ----------
@router.patch("/{res_id}/paid-total")
def adjust_paid_total(res_id: int, body: PaidTotalBody,
                      user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _FRONT_ROLES, "无权限更正实收")
    r = lock_reservation(db, res_id)
    if not r or (not can_access_hotel(db, user, r.hotel_id)):
        raise HTTPException(404, "预订不存在")
    if r.status not in ("checked_in", "checked_out"):
        raise HTTPException(400, "仅「在住 / 已退房」预订可更正实收")
    if body.amount < 0:
        raise HTTPException(400, "实收金额不能为负数")

    pays = (db.query(Payment)
            .filter(Payment.reservation_id == r.id)
            .order_by(Payment.id)
            .all())
    cur = money(sum(p.amount for p in pays))
    target = body.amount
    if target == cur:
        return res_out(db, r)

    if target > cur:
        assert_method_usable(db, r.hotel_id, body.method)
        diff = money(target - cur)
        db.add(Payment(hotel_id=r.hotel_id, reservation_id=r.id,
                       method=body.method, amount=diff, created_by=user.id))
        summary = (f"更正实收 ¥{fmt_money(cur)}→¥{fmt_money(target)}"
                   f"（补收 ¥{fmt_money(diff)} · {pay_method_label(db, r.hotel_id, body.method)}）")
    else:
        remain = money(cur - target)
        for p in reversed(pays):
            if remain <= 0:
                break
            if p.amount <= remain:
                remain = money(remain - p.amount)
                db.delete(p)
            else:
                p.amount = money(p.amount - remain)
                remain = 0
        summary = (f"更正实收 ¥{fmt_money(cur)}→¥{fmt_money(target)}"
                   f"（冲减 ¥{fmt_money(cur - target)}，无退款凭证）")

    log_op(db, r.hotel_id, user, "payment_adjust", "payment", r.id, summary)
    db.commit()
    return res_out(db, r)


# ---------- 退房结算 ----------
@router.post("/{res_id}/check-out")
def check_out(res_id: int, body: CheckOutBody, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _FRONT_ROLES, "无权限办理退房")
    r = lock_reservation_with_rooms(db, res_id)
    if not r or (not can_access_hotel(db, user, r.hotel_id)):
        raise HTTPException(404, "预订不存在")
    if r.status != "checked_in":
        raise HTTPException(400, "仅「在住」预订可办理退房")
    if r.check_in > date.today():
        raise HTTPException(400, f"入住日期为 {r.check_in:%m/%d}，尚未到店，不可办理退房")

    for p in body.payments:
        if p.amount < 0:
            raise HTTPException(400, "收款金额不能为负数")
        if p.amount > 0:
            if len((p.remark or "").strip()) > 120:
                raise HTTPException(400, "收款备注最多 120 字")
            assert_method_usable(db, r.hotel_id, p.method)
    paid_now = money(sum(p.amount for p in body.payments if p.amount > 0))
    bal = money(balance_of(db, r.id) - paid_now)
    if bal > 0 and not body.force:
        raise HTTPException(409, detail={
            "message": "存在未结清账款，请先收款或强制退房",
            "balance_due": bal,
        })

    for p in body.payments:
        if p.amount <= 0:
            continue
        db.add(Payment(hotel_id=r.hotel_id, reservation_id=r.id,
                       method=p.method, amount=money(p.amount), remark=(p.remark or "").strip(),
                       created_by=user.id))
        log_op(db, r.hotel_id, user, "payment", "payment", r.id,
               f"收款 ¥{fmt_money(p.amount)} · {pay_method_label(db, r.hotel_id, p.method)}{_remark_suffix(p.remark)}")
    if paid_now > 0:
        db.flush()

    r.status = "checked_out"
    r.actual_check_out = date.today()
    room = db.get(Room, r.room_id) if r.room_id else None
    other_guests = []
    if room:
        other_guests = (db.query(Reservation)
                        .filter(Reservation.hotel_id == r.hotel_id,
                                Reservation.room_id == room.id,
                                Reservation.status == "checked_in",
                                Reservation.id != r.id)
                        .all())
    if room and not other_guests and room.status != "maintenance":
        room.status = "vacant_dirty"
    g = db.get(Guest, r.guest_id)
    bal_after = balance_of(db, r.id)
    bal_label = (
        f"未结清 ¥{fmt_money(bal_after)}"
        if bal_after > 0
        else (f"多收待退 ¥{fmt_money(-bal_after)}" if bal_after < 0 else "结清")
    )
    log_op(db, r.hotel_id, user, "check_out", "reservation", r.id,
           f"退房结算 {g.name if g else ''} · {room.room_number if room else ''} · {bal_label}"
           + (" · 房间维修中，房态不变" if room and room.status == "maintenance"
              else (" · 房态转空脏" if room and not other_guests else " · 同房仍有在住客人，房态不变")))
    db.commit()
    return res_out(db, r)


# ---------- 延住（自定义天数/价格，追加账目不改原房费） ----------
@router.post("/{res_id}/extend")
def extend_reservation(res_id: int, body: ExtendBody,
                       user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _FRONT_ROLES, "无权限办理延住")
    r = lock_reservation_with_rooms(db, res_id)
    if not r or (not can_access_hotel(db, user, r.hotel_id)):
        raise HTTPException(404, "预订不存在")
    assert_hotel_active(db, r.hotel_id)
    if r.status != "checked_in":
        raise HTTPException(400, "仅「在住」预订可延住")
    if body.nights < 0 or body.hours < 0:
        raise HTTPException(400, "延住晚数/小时数不能为负")
    if body.total_amount is not None and body.total_amount < 0:
        raise HTTPException(400, "延住价格不能为负数")
    rate = body.rate if body.rate is not None else r.rate
    if rate < 0:
        raise HTTPException(400, "延住价格不能为负数")

    if r.stay_type == "hourly":
        if body.hours <= 0:
            raise HTTPException(400, "请输入延住小时数")
        new_hours = r.hours + body.hours
        if new_hours > 12:
            raise HTTPException(400, "钟点房时长累计不可超过 12 小时")
        r.hours = new_hours
        if body.total_amount is not None:
            amount = money(body.total_amount)
            rate = money(amount / body.hours)
        else:
            amount = money(body.hours * rate)
        desc = _room_charge_desc("延住房费", "hourly", body.hours, rate, amount)
    else:
        if body.hours:
            raise HTTPException(400, "仅钟点房可按小时延住")
        if not (1 <= body.nights <= _MAX_STAY_NIGHTS):
            raise HTTPException(400, f"延住晚数需在 1–{_MAX_STAY_NIGHTS} 晚之间")
        new_out = r.check_out + timedelta(days=body.nights)
        if r.room_id:
            lock_rooms_for_write(db, r.hotel_id, room_id=r.room_id)
            conflict = blocking_ids(db, r.hotel_id, r.room_id, r.check_in, new_out,
                                    exclude=r.id, include_checked_in=False)
            if conflict:
                room = db.get(Room, r.room_id)
                raise HTTPException(409, f"{room.room_number if room else '客房'} 延住时段已被其他预订占用")
        r.check_out = new_out
        if body.total_amount is not None:
            amount = money(body.total_amount)
            rate = money(amount / body.nights)
        else:
            amount = money(body.nights * rate)
        desc = _room_charge_desc("延住房费", "normal", body.nights, rate, amount)

    db.add(FolioItem(hotel_id=r.hotel_id, reservation_id=r.id,
                     category="room_charge", description=desc,
                     amount=amount, created_by=user.id))
    db.flush()
    g = db.get(Guest, r.guest_id)
    unit = f"{body.hours} 小时" if r.stay_type == "hourly" else f"{body.nights} 晚"
    log_op(db, r.hotel_id, user, "reservation_extend", "reservation", r.id,
           f"延住 {g.name if g else ''} · {r.code}：+{unit} × ¥{fmt_money(rate)}，应收 ¥{fmt_money(amount)}，"
           f"{'时长 ' + str(r.hours) + ' 小时' if r.stay_type == 'hourly' else '新离店 ' + format(r.check_out, '%m/%d')}")
    db.commit()
    return res_out(db, r)


# ---------- 存量连住手动合并（把逐笔开的单并成一笔普通多晚订单） ----------
@router.post("/merge-chain")
def merge_chain(body: MergeChainBody,
                user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _FRONT_ROLES, "无权限合并连住预订")
    ids = sorted(dict.fromkeys(body.ids))     # 排序防并发加锁死锁
    if len(ids) < 2:
        raise HTTPException(400, "至少选择两笔预订才能合并")
    rows: list[Reservation] = []
    for rid in ids:
        r = lock_reservation(db, rid)
        if not r or (not can_access_hotel(db, user, r.hotel_id)):
            raise HTTPException(404, "预订不存在")
        rows.append(r)

    hotel_id = rows[0].hotel_id
    if any(r.hotel_id != hotel_id for r in rows):
        raise HTTPException(400, "不同酒店的预订不可合并")
    if any(r.external_ref is not None for r in rows):
        raise HTTPException(400, "OTA 同步订单不可与其他预订合并")
    if any(r.room_id is None for r in rows):
        raise HTTPException(400, "未分配客房的预订不可合并")
    if any(r.stay_type != "normal" for r in rows):
        raise HTTPException(400, "钟点房按小时计，不可与整晚订单合并")
    if any(r.status not in ("pending", "confirmed", "checked_in") for r in rows):
        raise HTTPException(400, "仅待确认 / 已确认 / 在住的预订可合并（已退房订单已结清，不可合并）")
    if len({r.status for r in rows}) > 1:
        raise HTTPException(400, "状态不一致的预订不可合并（请先统一为同一种状态）")
    if len({r.guest_id for r in rows}) > 1:
        raise HTTPException(400, "不同客人的预订不可合并")
    if len({r.room_id for r in rows}) > 1:
        raise HTTPException(400, "不同客房的预订不可合并")
    if len({r.channel_id for r in rows}) > 1:
        raise HTTPException(400, "来源不同的预订不可合并")
    if len({r.room_type_id for r in rows}) > 1:
        raise HTTPException(400, "房型不同的预订不可合并")

    rows.sort(key=lambda x: (x.check_in, x.id))
    for prev, nxt in zip(rows, rows[1:]):
        if prev.check_out != nxt.check_in:
            raise HTTPException(
                400, f"预订不连续：{prev.check_out:%m/%d} 与 {nxt.check_in:%m/%d} 之间有断档")
    # 在住单并进来时，房间必须确实在住着——否则整单变成在住却没客人（口径兜底）
    if rows[0].status == "checked_in" and rows[0].room_id:
        other_in = (db.query(Reservation)
                    .filter(Reservation.hotel_id == hotel_id,
                            Reservation.room_id == rows[0].room_id,
                            Reservation.status == "checked_in",
                            Reservation.id.notin_([r.id for r in rows]))
                    .count())
        if other_in:
            raise HTTPException(400, "该房还有其他在住预订，请先处理后再合并")

    keep, rest = rows[0], rows[1:]
    keep.check_out = rows[-1].check_out
    moved_paid = 0.0
    moved_charge = 0.0
    codes: list[str] = []
    for r in rest:
        codes.append(r.code)
        moved_charge += room_charge_total_of(db, r.id)
        for p in db.query(Payment).filter(Payment.reservation_id == r.id).all():
            moved_paid += p.amount
            p.reservation_id = keep.id
        db.query(FolioItem).filter(FolioItem.reservation_id == r.id) \
            .update({FolioItem.reservation_id: keep.id}, synchronize_session=False)
        # 操作留痕跟着走：payment 类日志的 object_id 存的也是预订 id
        db.query(OperationLog) \
            .filter(OperationLog.hotel_id == hotel_id,
                    OperationLog.object_id == r.id,
                    OperationLog.object_type.in_(["reservation", "payment"])) \
            .update({OperationLog.object_id: keep.id}, synchronize_session=False)
        keep.notes = _notes_append(keep.notes, r.notes)
        db.delete(r)
    db.flush()

    g = db.get(Guest, keep.guest_id)
    log_op(db, hotel_id, user, "reservation_merge", "reservation", keep.id,
           f"合并连住 {g.name if g else ''} · {keep.code}：并入 {'、'.join(codes)}，"
           f"住期 {keep.check_in:%m/%d}–{keep.check_out:%m/%d}，"
           f"房费合计 ¥{fmt_money(room_charge_total_of(db, keep.id))}（含并入 ¥{fmt_money(moved_charge)}）"
           + (f"，迁移收款 ¥{fmt_money(moved_paid)}" if moved_paid > 0 else ""))
    db.commit()
    return res_out(db, keep, merged=True)


# ---------- 预订操作日志（详情弹层展开区） ----------
@router.get("/{res_id}/logs")
def reservation_logs(res_id: int,
                     user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _FRONT_ROLES, "无权限查看预订日志")
    r = db.get(Reservation, res_id)
    if not r or (not can_access_hotel(db, user, r.hotel_id)):
        raise HTTPException(404, "预订不存在")
    ops = (db.query(OperationLog)
           .filter(OperationLog.hotel_id == r.hotel_id,
                   OperationLog.object_id == r.id,
                   OperationLog.object_type.in_(["reservation", "payment"]))
           .order_by(OperationLog.created_at.desc(), OperationLog.id.desc())
           .limit(100)
           .all())
    return [{
        "id": o.id,
        "time": o.created_at.strftime("%m-%d %H:%M"),
        "action": o.action,
        "summary": o.summary,
        "operator": o.operator_name or "系统",
    } for o in ops]


# ---------- 详情（房态盘 / 前台弹层依赖） ----------
@router.get("/{res_id}")
def get_reservation(res_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _FRONT_ROLES, "无权限查看预订详情")
    r = db.get(Reservation, res_id)
    if not r or (not can_access_hotel(db, user, r.hotel_id)):
        raise HTTPException(404, "预订不存在")
    return res_out(db, r)


# ---------- 账目 / 收款 ----------
@router.get("/{res_id}/folio")
def get_folio(res_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _FRONT_ROLES, "无权限查看账单")
    r = db.get(Reservation, res_id)
    if not r or (not can_access_hotel(db, user, r.hotel_id)):
        raise HTTPException(404, "预订不存在")
    items = db.query(FolioItem).filter(FolioItem.reservation_id == res_id).order_by(FolioItem.created_at, FolioItem.id).all()
    pays = db.query(Payment).filter(Payment.reservation_id == res_id).order_by(Payment.created_at, Payment.id).all()
    uids = {x.created_by for x in items if x.created_by} | {p.created_by for p in pays if p.created_by}
    users = {u.id: u.name for u in db.query(User).filter(User.id.in_(uids)).all()} if uids else {}
    return {
        "items": [{
            "id": x.id, "category": x.category, "description": x.description,
            "amount": x.amount, "created_at": x.created_at.isoformat(),
            "operator": users.get(x.created_by, ""),
        } for x in items],
        "payments": [{
            "id": x.id, "method": x.method, "amount": x.amount, "remark": x.remark,
            "created_at": x.created_at.isoformat(), "operator": users.get(x.created_by, ""),
        } for x in pays],
        "total_charge": money(sum(x.amount for x in items)),
        "total_paid": money(sum(x.amount for x in pays)),
        "balance_due": balance_of(db, res_id),
    }


@router.post("/{res_id}/folio-items")
def add_folio_item(res_id: int, body: FolioItemBody,
                   user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _FRONT_ROLES, "无权限加收费用")
    r = lock_reservation(db, res_id)
    if not r or (not can_access_hotel(db, user, r.hotel_id)):
        raise HTTPException(404, "预订不存在")
    if r.status not in ("checked_in", "confirmed", "pending"):
        raise HTTPException(400, "当前状态不可加收费用")
    if body.amount <= 0:
        raise HTTPException(400, "费用金额需大于 0")
    desc = (body.description or "").strip()
    if not desc or len(desc) > 120:
        raise HTTPException(400, "费用说明需为 1–120 个字符")
    item = FolioItem(hotel_id=r.hotel_id, reservation_id=r.id,
                     category=body.category, description=desc,
                     amount=money(body.amount), created_by=user.id)
    db.add(item)
    db.flush()
    log_op(db, r.hotel_id, user, "folio_add", "reservation", r.id,
           f"加收{dict(room_charge='房费', other='杂费')[body.category]} {desc} ¥{fmt_money(body.amount)}")
    db.commit()
    return {"ok": True, "balance_due": balance_of(db, res_id)}


@router.post("/{res_id}/payments")
def add_payment(res_id: int, body: PaymentBody,
                user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _FRONT_ROLES, "无权限登记收款")
    r = lock_reservation(db, res_id)
    if not r or (not can_access_hotel(db, user, r.hotel_id)):
        raise HTTPException(404, "预订不存在")
    if r.status in ("cancelled", "no_show"):
        raise HTTPException(400, "已取消或未到店的预订不可登记收款")
    if body.amount <= 0:
        raise HTTPException(400, "收款金额需大于 0")
    remark = (body.remark or "").strip()
    if len(remark) > 120:
        raise HTTPException(400, "备注最多 120 字")
    assert_method_usable(db, r.hotel_id, body.method)
    pay = Payment(hotel_id=r.hotel_id, reservation_id=r.id,
                  method=body.method, amount=money(body.amount), remark=remark, created_by=user.id)
    db.add(pay)
    db.flush()
    log_op(db, r.hotel_id, user, "payment", "payment", r.id,
           f"收款 ¥{fmt_money(body.amount)} · {pay_method_label(db, r.hotel_id, body.method)}{_remark_suffix(remark)}")
    db.commit()
    return {"ok": True, "balance_due": balance_of(db, res_id)}


@router.delete("/{res_id}/payments/{payment_id}")
def delete_payment(res_id: int, payment_id: int,
                   user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _FRONT_ROLES, "无权限删除收款")
    r = lock_reservation(db, res_id)
    if not r or (not can_access_hotel(db, user, r.hotel_id)):
        raise HTTPException(404, "预订不存在")
    if r.status == "cancelled":
        raise HTTPException(400, "已取消预订的款项不可单独删除（取消时已统一清除）")
    if r.status == "checked_out":
        raise HTTPException(400, "已退房订单不可直接删除收款，请使用「更正实收」或先撤销退房")
    pay = db.get(Payment, payment_id)
    if not pay or pay.reservation_id != res_id:
        raise HTTPException(404, "收款记录不存在")
    amount, method, remark = pay.amount, pay.method, pay.remark
    db.delete(pay)
    log_op(db, r.hotel_id, user, "payment_delete", "payment", r.id,
           f"删除收款 ¥{fmt_money(amount)} · {pay_method_label(db, r.hotel_id, method)}{_remark_suffix(remark)}")
    db.commit()
    return {"ok": True, "balance_due": balance_of(db, res_id)}
