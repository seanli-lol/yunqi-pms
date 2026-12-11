"""经营报表与仪表盘：自定义时间范围、趋势、单日明细（含操作人）"""
from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func as sa_func
from sqlalchemy.orm import Session

from app.db import get_db
from app.deps import can_access_hotel, get_current_user, money, require_roles, resolve_hotel_id
from app.models import (Channel, FolioItem, Guest, OperationLog,
                        Payment, Reservation, Room, RoomType, User)

router = APIRouter(prefix="/api", tags=["reports"])
_REPORT_ROLES = ("platform_admin", "admin", "receptionist")
_MAX_RANGE_DAYS = 366


def _range_params(from_date: str | None, to_date: str | None):
    today = date.today()
    try:
        to = date.fromisoformat(to_date) if to_date else today
        frm = date.fromisoformat(from_date) if from_date else to - timedelta(days=29)
    except ValueError:
        raise HTTPException(400, "日期格式应为 YYYY-MM-DD")
    if frm > to:
        raise HTTPException(400, "开始日期不能晚于结束日期")
    if (to - frm).days + 1 > _MAX_RANGE_DAYS:
        raise HTTPException(400, f"查询时间跨度不能超过 {_MAX_RANGE_DAYS} 天")
    return frm, to


def _effective_out(r: Reservation) -> date:
    """实际占用截止日：提前退房后尾段不再计入已售间夜（当日入住当日退至少记入入住当日 1 次）。"""
    if r.status == "checked_out" and r.actual_check_out and r.actual_check_out < r.check_out:
        return max(r.actual_check_out, r.check_in + timedelta(days=1))
    return r.check_out


def _sold_nights(db: Session, hotel_id: int, frm: date, to: date) -> int:
    """统计范围内被占用的间夜数（checked_in / checked_out，按实际离店日裁剪）"""
    res = db.query(Reservation).filter(
        Reservation.hotel_id == hotel_id,
        Reservation.status.in_(["checked_in", "checked_out"]),
        Reservation.check_in < to,
        Reservation.check_out > frm,
    ).all()
    nights = 0
    for r in res:
        s = max(r.check_in, frm)
        e = min(_effective_out(r), to)
        if e > s:
            nights += (e - s).days
    return nights


def _charges(db: Session, hotel_id: int, frm: date, to: date):
    """按日统计有效营收账目（仅统计已入住/已退房订单，排除已取消与未到店预订）"""
    start_dt = datetime.combine(frm, datetime.min.time())
    end_dt = datetime.combine(to + timedelta(days=1), datetime.min.time())
    rows = (db.query(FolioItem)
            .join(Reservation, FolioItem.reservation_id == Reservation.id)
            .filter(FolioItem.hotel_id == hotel_id,
                    Reservation.status.in_(["checked_in", "checked_out"]),
                    FolioItem.created_at >= start_dt,
                    FolioItem.created_at < end_dt)
            .all())
    per_day: dict[str, dict] = {}
    room_total = other_total = 0.0
    for x in rows:
        d = x.created_at.date().isoformat()
        slot = per_day.setdefault(d, {"revenue": 0.0, "room": 0.0, "other": 0.0})
        if x.category == "room_charge":
            slot["room"] += x.amount
            room_total += x.amount
        else:
            slot["other"] += x.amount
            other_total += x.amount
        slot["revenue"] += x.amount
    # 聚合出口统一规整到分（金额已是 DECIMAL(12,2)，此处兜浮点累加尾差）
    for slot in per_day.values():
        slot["revenue"] = money(slot["revenue"])
        slot["room"] = money(slot["room"])
        slot["other"] = money(slot["other"])
    return per_day, money(room_total), money(other_total)


@router.get("/reports/summary")
def reports_summary(from_date: str | None = None, to_date: str | None = None,
                    hotel_id: int | None = None,
                    user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _REPORT_ROLES, "无权限查看经营报表")
    hid = resolve_hotel_id(db, user, hotel_id)
    frm, to = _range_params(from_date, to_date)
    days = (to - frm).days + 1
    total_rooms = db.query(Room).filter(Room.hotel_id == hid).count()
    available = total_rooms * days
    sold = _sold_nights(db, hid, frm, to + timedelta(days=1))
    per_day, room_total, other_total = _charges(db, hid, frm, to)
    occupancy = round(sold / available * 100, 1) if available else 0
    adr = round(room_total / sold, 2) if sold else 0
    revpar = round(room_total / available, 2) if available else 0
    return {
        "occupancy": occupancy, "adr": adr, "revpar": revpar,
        "revenue_total": money(room_total + other_total),
        "revenue_room": room_total, "revenue_other": other_total,
        "days": days, "rooms": total_rooms,
    }


@router.get("/reports/trends")
def reports_trends(from_date: str | None = None, to_date: str | None = None,
                   hotel_id: int | None = None,
                   user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _REPORT_ROLES, "无权限查看经营报表")
    hid = resolve_hotel_id(db, user, hotel_id)
    frm, to = _range_params(from_date, to_date)
    total_rooms = db.query(Room).filter(Room.hotel_id == hid).count()
    per_day, _, _ = _charges(db, hid, frm, to)
    res = db.query(Reservation).filter(
        Reservation.hotel_id == hid,
        Reservation.status.in_(["checked_in", "checked_out"]),
        Reservation.check_in < to + timedelta(days=1),
        Reservation.check_out > frm,
    ).all()
    occ_by_day: dict[date, set[int]] = {frm + timedelta(days=i): set() for i in range((to - frm).days + 1)}
    for r in res:
        s = max(r.check_in, frm)
        e = min(_effective_out(r) - timedelta(days=1), to)
        while s <= e:
            occ_by_day[s].add(r.room_id or -r.id)
            s += timedelta(days=1)
    out = []
    for d in sorted(occ_by_day):
        ds = d.isoformat()
        occ = min(len(occ_by_day[d]), total_rooms)
        out.append({
            "date": ds,
            "occupancy": round(occ / total_rooms * 100, 1) if total_rooms else 0,
            "revenue": per_day.get(ds, {}).get("revenue", 0),
            "revenue_room": per_day.get(ds, {}).get("room", 0),
            "revenue_other": per_day.get(ds, {}).get("other", 0),
        })
    return out


@router.get("/reports/room-types")
def reports_room_types(from_date: str | None = None, to_date: str | None = None,
                       hotel_id: int | None = None,
                       user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _REPORT_ROLES, "无权限查看经营报表")
    hid = resolve_hotel_id(db, user, hotel_id)
    frm, to = _range_params(from_date, to_date)
    types = db.query(RoomType).filter(RoomType.hotel_id == hid).all()
    room_counts = dict(
        db.query(Room.room_type_id, sa_func.count(Room.id))
        .filter(Room.hotel_id == hid).group_by(Room.room_type_id).all()
    )
    all_res = db.query(Reservation).filter(
        Reservation.hotel_id == hid,
        Reservation.status.in_(["checked_in", "checked_out"]),
        Reservation.check_in < to + timedelta(days=1),
        Reservation.check_out > frm,
    ).all()
    res_ids = [r.id for r in all_res]
    rc_sums = (
        dict(db.query(FolioItem.reservation_id, sa_func.sum(FolioItem.amount))
             .filter(FolioItem.reservation_id.in_(res_ids), FolioItem.category == "room_charge")
             .group_by(FolioItem.reservation_id).all())
        if res_ids else {}
    )
    by_type: dict[int, list[Reservation]] = {}
    for r in all_res:
        by_type.setdefault(r.room_type_id, []).append(r)

    out = []
    for t in types:
        rooms = room_counts.get(t.id, 0)
        sold = 0
        revenue = 0.0
        for r in by_type.get(t.id, []):
            eff_out = _effective_out(r)
            s = max(r.check_in, frm)
            e = min(eff_out, to + timedelta(days=1))
            if e <= s:
                continue
            overlap_days = (e - s).days
            sold += overlap_days
            # 优先用实际 room_charge 账目合计（含延住/合并分段价），并按区间重叠晚数分摊跨期订单
            if r.id in rc_sums and rc_sums[r.id] is not None:
                order_room_rev = float(rc_sums[r.id])
            elif r.stay_type == "hourly":
                order_room_rev = r.hours * r.rate
            else:
                order_room_rev = max(1, (r.check_out - r.check_in).days) * r.rate
            total_span = max(1, (eff_out - r.check_in).days)
            revenue += order_room_rev * (overlap_days / total_span)
        available = rooms * ((to - frm).days + 1)
        out.append({
            "room_type_id": t.id, "name": t.name, "rooms": rooms,
            "occupancy": round(sold / available * 100, 1) if available else 0,
            "adr": round(revenue / sold, 2) if sold else 0,
            "revenue": money(revenue),
        })
    return out


@router.get("/reports/day")
def reports_day(day: str, hotel_id: int | None = None,
                user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _REPORT_ROLES, "无权限查看经营报表")
    hid = resolve_hotel_id(db, user, hotel_id)
    try:
        d = date.fromisoformat(day)
    except ValueError:
        raise HTTPException(400, "日期格式应为 YYYY-MM-DD")
    total_rooms = db.query(Room).filter(Room.hotel_id == hid).count()
    res = db.query(Reservation).filter(
        Reservation.hotel_id == hid,
        Reservation.status.in_(["checked_in", "checked_out"]),
        Reservation.check_in <= d,
        Reservation.check_out > d,
    ).all()
    occ_rooms = {r.room_id or -r.id for r in res if _effective_out(r) > d}
    occupancy = round(min(len(occ_rooms), total_rooms) / total_rooms * 100, 1) if total_rooms else 0
    per_day, _, _ = _charges(db, hid, d, d)
    day_slot = per_day.get(d.isoformat(), {"revenue": 0, "room": 0, "other": 0})
    arrivals = db.query(Reservation).filter(
        Reservation.hotel_id == hid, Reservation.check_in == d,
        Reservation.status.in_(["checked_in", "checked_out", "confirmed", "pending"])).count()
    departures = db.query(Reservation).filter(
        Reservation.hotel_id == hid, Reservation.check_out == d,
        Reservation.status.in_(["checked_in", "checked_out"])).count()
    day_start = datetime.combine(d, datetime.min.time())
    day_end = datetime.combine(d + timedelta(days=1), datetime.min.time())
    ops = (db.query(OperationLog)
           .filter(OperationLog.hotel_id == hid,
                   OperationLog.created_at >= day_start,
                   OperationLog.created_at < day_end)
           .order_by(OperationLog.created_at).all())
    operations = [{
        "time": o.created_at.strftime("%H:%M"),
        "action": o.action,
        "target": (o.object_type or ""),
        "summary": o.summary,
        "operator": o.operator_name or "系统",
    } for o in ops]
    return {
        "date": d.isoformat(),
        "occupancy": occupancy,
        "revenue": day_slot["revenue"],
        "revenue_room": day_slot["room"],
        "revenue_other": day_slot["other"],
        "arrivals": arrivals,
        "departures": departures,
        "operations": operations,
    }


@router.get("/dashboard")
def dashboard(hotel_id: int | None = None,
              user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _REPORT_ROLES, "无权限查看仪表盘")
    hid = resolve_hotel_id(db, user, hotel_id)
    today = date.today()
    rooms = db.query(Room).filter(Room.hotel_id == hid).all()
    total = len(rooms)
    occupied = len([r for r in rooms if r.status == "occupied"])
    maintenance = len([r for r in rooms if r.status == "maintenance"])

    arrivals = db.query(Reservation).filter(
        Reservation.hotel_id == hid, Reservation.check_in == today,
        Reservation.status.in_(["pending", "confirmed"])).all()
    departures = db.query(Reservation).filter(
        Reservation.hotel_id == hid, Reservation.check_out == today,
        Reservation.status == "checked_in").all()
    pending_count = db.query(Reservation).filter(
        Reservation.hotel_id == hid, Reservation.status == "pending").count()

    # 今日营收（按账目创建日期，仅统计有效入住/退房单）
    per_day, room_rev, other_rev = _charges(db, hid, today, today)
    today_slot = per_day.get(today.isoformat(), {"revenue": 0})
    revenue_today = today_slot.get("revenue", 0)

    # 未结清账单（SQL 聚合一次性计算余额，消除历史全量 N+1 查询）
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
    bal_rows = (
        db.query(
            Reservation,
            (sa_func.coalesce(charge_sq.c.chg, 0) - sa_func.coalesce(pay_sq.c.paid, 0)).label("bal"),
        )
        .outerjoin(charge_sq, Reservation.id == charge_sq.c.rid)
        .outerjoin(pay_sq, Reservation.id == pay_sq.c.rid)
        .filter(Reservation.hotel_id == hid, Reservation.status.in_(["checked_in", "checked_out"]))
        .all()
    )
    unpaid: list[tuple[Reservation, float]] = []
    bal_map: dict[int, float] = {}
    for r, raw_bal in bal_rows:
        b = money(raw_bal or 0)
        bal_map[r.id] = b
        if b > 0:
            unpaid.append((r, b))
    unpaid_amount = money(sum(b for _, b in unpaid))

    # 抵店列表（前 4 条）与离店列表（前 3 条）与未结清（前 3 条）：仅按需查关联 Guest 与余额
    display_res = arrivals[:4] + departures[:3] + [r for r, _ in unpaid[:3]]
    need_bal_ids = [r.id for r in display_res if r.id not in bal_map]
    if need_bal_ids:
        c_extra = dict(db.query(FolioItem.reservation_id, sa_func.sum(FolioItem.amount))
                       .filter(FolioItem.reservation_id.in_(need_bal_ids))
                       .group_by(FolioItem.reservation_id).all())
        p_extra = dict(db.query(Payment.reservation_id, sa_func.sum(Payment.amount))
                       .filter(Payment.reservation_id.in_(need_bal_ids))
                       .group_by(Payment.reservation_id).all())
        for rid in need_bal_ids:
            bal_map[rid] = money((c_extra.get(rid) or 0) - (p_extra.get(rid) or 0))

    guest_ids = {r.guest_id for r in display_res}
    guests = ({g.id: g for g in db.query(Guest).filter(Guest.id.in_(guest_ids)).all()}
              if guest_ids else {})
    rooms_map = {r.id: r for r in rooms}
    types_map = {t.id: t for t in db.query(RoomType).filter(RoomType.hotel_id == hid).all()}
    channels = {c.id: c for c in db.query(Channel).filter(Channel.hotel_id == hid).all()}

    def res_brief(r: Reservation):
        g = guests.get(r.guest_id)
        room = rooms_map.get(r.room_id) if r.room_id else None
        ch = channels.get(r.channel_id) if r.channel_id else None
        return {
            "id": r.id, "code": r.code,
            "guest_name": g.name if g else "",
            "vip_level": g.vip_level if g else "",
            "room_number": room.room_number if room else None,
            "room_type_name": (types_map.get(r.room_type_id).name if types_map.get(r.room_type_id) else ""),
            "check_in": r.check_in.isoformat(),
            "check_out": r.check_out.isoformat(),
            "nights": (r.check_out - r.check_in).days,
            "rate": r.rate,
            "status": r.status,
            "channel_name": ch.name if ch else "",
            "balance_due": max(0.0, bal_map.get(r.id, 0.0)),
        }

    arrival_items = [res_brief(r) for r in arrivals[:4]]
    departure_items = [res_brief(r) for r in departures[:3]]

    return {
        "occupancy_today": round(occupied / total * 100) if total else 0,
        "occupied": occupied, "total_rooms": total,
        "arrivals": len(arrivals), "arrivals_ready": len(arrivals),
        "departures": len(departures),
        "unpaid_count": len(unpaid), "unpaid_amount": unpaid_amount,
        "pending_confirm": pending_count,
        "maintenance_count": maintenance,
        "revenue_today": revenue_today,
        "revenue_room": room_rev,
        "revenue_other": other_rev,
        "arrival_items": arrival_items,
        "departure_items": departure_items,
        "unpaid_items": [res_brief(r) for r, _ in unpaid[:3]],
        "today_label": f"{today.month}月{today.day}日",
    }
