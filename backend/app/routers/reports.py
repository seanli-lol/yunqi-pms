"""经营报表与仪表盘：自定义时间范围、趋势、单日明细（含操作人）"""
from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import case as sa_case, func as sa_func, or_
from sqlalchemy.orm import Session

from app.db import get_db
from app.deps import can_access_hotel, get_current_user, money, require_roles, resolve_hotel_id
from app.models import (Channel, FolioItem, Guest, OperationLog,
                        Payment, Reservation, Room, RoomType, User)
from app.services.report_insights import enhance_insight_response, get_insight_snapshot_response

router = APIRouter(prefix="/api", tags=["reports"])
_REPORT_ROLES = ("platform_admin", "admin", "receptionist")
_INSIGHT_ROLES = ("platform_admin", "admin")
_MAX_RANGE_DAYS = 366
# 经营报表有效订单状态（与行业 PMS / 订单来了对齐：统计已确认预订、在住、已离店，排除待确认/已取消/未到店）
_REPORT_STATUSES = ("confirmed", "checked_in", "checked_out")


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
    """实际占用截止日：钟点房固定占入住当日；全日房提前退房后尾段不再计入已售间夜与房费分摊（当日入住当日退至少记入入住当日 1 晚）。"""
    if r.stay_type == "hourly":
        return r.check_in + timedelta(days=1)
    if r.status == "checked_out" and r.actual_check_out and r.actual_check_out < r.check_out:
        return max(r.actual_check_out, r.check_in + timedelta(days=1))
    return r.check_out


def _split_room_charge_by_day(r: Reservation, rc_items: list[FolioItem]) -> dict[date, int]:
    """将订单的房费账目（room_charge）按有效住期 [check_in, eff_out) 精确分摊到每日（单位：分）。

    口径：
    - 钟点房 / 单晚房：整笔房费归属 check_in 当日；
    - 多晚全日房：若已有与每个有效住宿日一一对应的逐日房费记录（如逐日延住、分日定价导入单），
      则按各日对应记录金额归日；否则（如建单/改期生成的整单单条房费或跨日合算记录），
      按有效住期晚数以「分」为单位均摊（余数分摊给前几晚），保证各日之和与整单房费分毫不差。
    """
    eff_out = _effective_out(r)
    total_span = max(1, (eff_out - r.check_in).days)
    if rc_items:
        total_cents = sum(round(float(x.amount) * 100) for x in rc_items)
    elif r.stay_type == "hourly":
        total_cents = round(float(r.hours * r.rate) * 100)
    else:
        total_cents = round(float(max(1, (r.check_out - r.check_in).days) * r.rate) * 100)

    if r.stay_type == "hourly" or total_span == 1:
        return {r.check_in: total_cents}

    stay_dates = [r.check_in + timedelta(days=i) for i in range(total_span)]
    if len(rc_items) == total_span:
        item_dates = [x.created_at.date() for x in rc_items]
        if set(item_dates) == set(stay_dates):
            return {x.created_at.date(): round(float(x.amount) * 100) for x in rc_items}

    base_cents, rem = divmod(total_cents, total_span)
    return {d: base_cents + (1 if i < rem else 0) for i, d in enumerate(stay_dates)}


def _aggregate_report(db: Session, hotel_id: int, frm: date, to: date):
    """经营报表唯一聚合源：统一计算 [frm, to] 每日/分房型的房费营收、其他收入与已售间夜。

    - 有效订单：confirmed / checked_in / checked_out（排除 pending / cancelled / no_show）
    - 房费营收：按订单有效住期 [check_in, _effective_out) 逐日分摊（不按 FolioItem.created_at 归日）
    - 其他收入（杂费）：按发生/创建时间（FolioItem.created_at）归日
    - 已售间夜：全日房每晚 1.0 间夜，钟点房每单 0.5 间夜（内部用半间夜整数计数防浮点误差）
    """
    end_excl = to + timedelta(days=1)
    dates = [frm + timedelta(days=i) for i in range((to - frm).days + 1)]
    day_room_cents: dict[date, int] = {d: 0 for d in dates}
    day_other_cents: dict[date, int] = {d: 0 for d in dates}
    day_half_nights: dict[date, int] = {d: 0 for d in dates}
    day_type_half_nights: dict[date, dict[int, int]] = {d: {} for d in dates}
    day_type_overnight: dict[date, dict[int, int]] = {d: {} for d in dates}
    day_type_hourly: dict[date, dict[int, int]] = {d: {} for d in dates}
    type_room_cents: dict[int, int] = {}
    type_half_nights: dict[int, int] = {}

    res_list = (
        db.query(
            Reservation.id,
            Reservation.check_in,
            Reservation.check_out,
            Reservation.actual_check_out,
            Reservation.status,
            Reservation.stay_type,
            Reservation.hours,
            Reservation.rate,
            Reservation.room_type_id,
        )
        .filter(
            Reservation.hotel_id == hotel_id,
            Reservation.status.in_(_REPORT_STATUSES),
            Reservation.check_in < end_excl,
            Reservation.check_out > frm,
        )
        .all()
    )
    res_ids = [r.id for r in res_list]
    rc_by_res: dict[int, list] = {}
    if res_ids:
        # 分块查询避免跨年大查询 IN (...) 触碰参数上限
        chunk_size = 1000
        for i in range(0, len(res_ids), chunk_size):
            chunk = res_ids[i:i + chunk_size]
            rc_rows = (
                db.query(FolioItem.reservation_id, FolioItem.amount, FolioItem.created_at)
                .filter(FolioItem.reservation_id.in_(chunk), FolioItem.category == "room_charge")
                .order_by(FolioItem.created_at, FolioItem.id)
                .all()
            )
            for item in rc_rows:
                rc_by_res.setdefault(item.reservation_id, []).append(item)

    for r in res_list:
        eff_out = _effective_out(r)
        if eff_out <= frm or r.check_in >= end_excl:
            continue
        daily_cents = _split_room_charge_by_day(r, rc_by_res.get(r.id, []))
        is_hourly = r.stay_type == "hourly"
        weight_half = 1 if is_hourly else 2
        for d, cents in daily_cents.items():
            if frm <= d <= to:
                day_room_cents[d] += cents
                day_half_nights[d] += weight_half
                type_room_cents[r.room_type_id] = type_room_cents.get(r.room_type_id, 0) + cents
                type_half_nights[r.room_type_id] = type_half_nights.get(r.room_type_id, 0) + weight_half
                dt_half = day_type_half_nights[d]
                dt_half[r.room_type_id] = dt_half.get(r.room_type_id, 0) + weight_half
                if is_hourly:
                    dt_hr = day_type_hourly[d]
                    dt_hr[r.room_type_id] = dt_hr.get(r.room_type_id, 0) + 1
                else:
                    dt_ov = day_type_overnight[d]
                    dt_ov[r.room_type_id] = dt_ov.get(r.room_type_id, 0) + 1

    start_dt = datetime.combine(frm, datetime.min.time())
    end_dt = datetime.combine(end_excl, datetime.min.time())
    # 杂费在 SQL 层按日聚合（最多返回 366 行），不再把整年明细行拉入 Python 内存
    other_day_expr = sa_func.date(FolioItem.created_at)
    other_rows = (
        db.query(other_day_expr, sa_func.sum(FolioItem.amount))
        .join(Reservation, FolioItem.reservation_id == Reservation.id)
        .filter(
            FolioItem.hotel_id == hotel_id,
            FolioItem.category != "room_charge",
            # 未到店（no_show）定金转违约金计入「其他收入」，但不计入间夜与房费
            Reservation.status.in_((*_REPORT_STATUSES, "no_show")),
            FolioItem.created_at >= start_dt,
            FolioItem.created_at < end_dt,
        )
        .group_by(other_day_expr)
        .all()
    )
    for raw_d, total_amt in other_rows:
        if raw_d is None:
            continue
        d = raw_d if isinstance(raw_d, date) else date.fromisoformat(str(raw_d)[:10])
        if d in day_other_cents:
            day_other_cents[d] += round(float(total_amt or 0) * 100)

    return {
        "dates": dates,
        "day_room_cents": day_room_cents,
        "day_other_cents": day_other_cents,
        "day_half_nights": day_half_nights,
        "day_type_half_nights": day_type_half_nights,
        "day_type_overnight": day_type_overnight,
        "day_type_hourly": day_type_hourly,
        "type_room_cents": type_room_cents,
        "type_half_nights": type_half_nights,
        "room_total": money(sum(day_room_cents.values()) / 100),
        "other_total": money(sum(day_other_cents.values()) / 100),
        "sold_nights": sum(day_half_nights.values()) / 2,
    }


def _build_summary(agg: dict, total_rooms: int, days: int) -> dict:
    available = total_rooms * days
    sold = agg["sold_nights"]
    room_total = agg["room_total"]
    other_total = agg["other_total"]
    occupancy = round(sold / available * 100, 1) if available else 0
    adr = round(room_total / sold, 2) if sold else 0
    revpar = round(room_total / available, 2) if available else 0
    return {
        "occupancy": occupancy, "adr": adr, "revpar": revpar,
        "revenue_total": money(room_total + other_total),
        "revenue_room": room_total, "revenue_other": other_total,
        "sold_nights": sold,
        "days": days, "rooms": total_rooms,
    }


def _build_trends(agg: dict, total_rooms: int) -> list[dict]:
    out = []
    for d in agg["dates"]:
        sold = agg["day_half_nights"][d] / 2
        rev_room = money(agg["day_room_cents"][d] / 100)
        rev_other = money(agg["day_other_cents"][d] / 100)
        out.append({
            "date": d.isoformat(),
            "occupancy": round(sold / total_rooms * 100, 1) if total_rooms else 0,
            "revenue": money(rev_room + rev_other),
            "revenue_room": rev_room,
            "revenue_other": rev_other,
        })
    return out


def _build_room_types(db: Session, hid: int, agg: dict, days: int) -> list[dict]:
    types = db.query(RoomType).filter(RoomType.hotel_id == hid).all()
    room_counts = dict(
        db.query(Room.room_type_id, sa_func.count(Room.id))
        .filter(Room.hotel_id == hid).group_by(Room.room_type_id).all()
    )
    out = []
    for t in types:
        rooms = room_counts.get(t.id, 0)
        sold = agg["type_half_nights"].get(t.id, 0) / 2
        revenue = money(agg["type_room_cents"].get(t.id, 0) / 100)
        available = rooms * days
        out.append({
            "room_type_id": t.id, "name": t.name, "rooms": rooms,
            "occupancy": round(sold / available * 100, 1) if available else 0,
            "adr": round(revenue / sold, 2) if sold else 0,
            "revenue": revenue,
        })
    return out


@router.get("/reports/overview")
def reports_overview(from_date: str | None = None, to_date: str | None = None,
                     hotel_id: int | None = None,
                     user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """经营报表合一接口：单次 _aggregate_report 返回 summary + trends + room_types，消除三连发重复计算。"""
    require_roles(user, _REPORT_ROLES, "无权限查看经营报表")
    hid = resolve_hotel_id(db, user, hotel_id)
    frm, to = _range_params(from_date, to_date)
    days = (to - frm).days + 1
    total_rooms = db.query(Room).filter(Room.hotel_id == hid).count()
    agg = _aggregate_report(db, hid, frm, to)
    return {
        "summary": _build_summary(agg, total_rooms, days),
        "trends": _build_trends(agg, total_rooms),
        "room_types": _build_room_types(db, hid, agg, days),
    }


@router.get("/reports/summary")
def reports_summary(from_date: str | None = None, to_date: str | None = None,
                    hotel_id: int | None = None,
                    user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _REPORT_ROLES, "无权限查看经营报表")
    hid = resolve_hotel_id(db, user, hotel_id)
    frm, to = _range_params(from_date, to_date)
    days = (to - frm).days + 1
    total_rooms = db.query(Room).filter(Room.hotel_id == hid).count()
    agg = _aggregate_report(db, hid, frm, to)
    return _build_summary(agg, total_rooms, days)


@router.get("/reports/trends")
def reports_trends(from_date: str | None = None, to_date: str | None = None,
                   hotel_id: int | None = None,
                   user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _REPORT_ROLES, "无权限查看经营报表")
    hid = resolve_hotel_id(db, user, hotel_id)
    frm, to = _range_params(from_date, to_date)
    total_rooms = db.query(Room).filter(Room.hotel_id == hid).count()
    agg = _aggregate_report(db, hid, frm, to)
    return _build_trends(agg, total_rooms)


@router.get("/reports/room-types")
def reports_room_types(from_date: str | None = None, to_date: str | None = None,
                       hotel_id: int | None = None,
                       user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _REPORT_ROLES, "无权限查看经营报表")
    hid = resolve_hotel_id(db, user, hotel_id)
    frm, to = _range_params(from_date, to_date)
    days = (to - frm).days + 1
    agg = _aggregate_report(db, hid, frm, to)
    return _build_room_types(db, hid, agg, days)


class InsightEnhanceBody(BaseModel):
    from_date: str | None = None
    to_date: str | None = None
    force: bool = False
    hotel_id: int | None = None


@router.get("/reports/insights/snapshot")
def reports_insights_snapshot(
    from_date: str | None = None,
    to_date: str | None = None,
    hotel_id: int | None = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """经营解读阶段一（秒开）：仅限管理员/超管；返回全维度体检数据 + 规则初诊（或命中的 AI 缓存）。"""
    require_roles(user, _INSIGHT_ROLES, "仅管理员可查看经营解读与指导")
    hid = resolve_hotel_id(db, user, hotel_id)
    frm, to = _range_params(from_date, to_date)
    return get_insight_snapshot_response(db, hid, frm, to)


@router.post("/reports/insights/enhance")
def reports_insights_enhance(
    body: InsightEnhanceBody,
    hotel_id: int | None = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """经营解读阶段二（AI 增强 / 强制重生成）：仅限管理员/超管；超时或未配置自动降级内置规则。"""
    require_roles(user, _INSIGHT_ROLES, "仅管理员可查看经营解读与指导")
    target_hid = body.hotel_id if body.hotel_id is not None else hotel_id
    hid = resolve_hotel_id(db, user, target_hid)
    frm, to = _range_params(body.from_date, body.to_date)
    return enhance_insight_response(db, hid, frm, to, force=body.force)


@router.get("/reports/day")
def reports_day(day: str, hotel_id: int | None = None,
                limit: int = Query(200, ge=1, le=500),
                user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_roles(user, _REPORT_ROLES, "无权限查看经营报表")
    hid = resolve_hotel_id(db, user, hotel_id)
    try:
        d = date.fromisoformat(day)
    except ValueError:
        raise HTTPException(400, "日期格式应为 YYYY-MM-DD")
    total_rooms = db.query(Room).filter(Room.hotel_id == hid).count()
    agg = _aggregate_report(db, hid, d, d)
    sold = agg["sold_nights"]
    occupancy = round(sold / total_rooms * 100, 1) if total_rooms else 0
    rev_room = agg["room_total"]
    rev_other = agg["other_total"]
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
           .order_by(OperationLog.created_at)
           .limit(limit)
           .all())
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
        "revenue": money(rev_room + rev_other),
        "revenue_room": rev_room,
        "revenue_other": rev_other,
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
    yesterday = today - timedelta(days=1)
    rooms = db.query(Room).filter(Room.hotel_id == hid).all()
    total = len(rooms)
    maintenance = len([r for r in rooms if r.status == "maintenance"])

    arrivals = db.query(Reservation).filter(
        Reservation.hotel_id == hid, Reservation.check_in == today,
        Reservation.status.in_(["pending", "confirmed"])).all()
    departures = (
        db.query(Reservation)
        .filter(
            Reservation.hotel_id == hid,
            Reservation.check_out <= today,
            Reservation.status == "checked_in",
        )
        .order_by(Reservation.check_out.asc(), Reservation.id.asc())
        .all()
    )
    departures_today_count = sum(1 for r in departures if r.check_out == today)
    overdue_departures_count = sum(1 for r in departures if r.check_out < today)
    pending_count = db.query(Reservation).filter(
        Reservation.hotel_id == hid, Reservation.status == "pending").count()

    # 今日/昨日入住率、各房型售卖间数与今日营收（与经营报表唯一聚合源 100% 同源：
    # 统计 confirmed/checked_in/checked_out 在有效住期 [check_in, _effective_out) 的售卖间夜，
    # 彻底修复此前按物理 Room.status=='occupied' 误将昨日未退房客计入今日入住率的 Bug）
    agg = _aggregate_report(db, hid, yesterday, today)
    room_rev = money(agg["day_room_cents"][today] / 100)
    other_rev = money(agg["day_other_cents"][today] / 100)
    revenue_today = money(room_rev + other_rev)
    sold_today = agg["day_half_nights"][today] / 2
    sold_yesterday = agg["day_half_nights"][yesterday] / 2
    occupancy_today = round(sold_today / total * 100, 1) if total else 0
    occupancy_yesterday = round(sold_yesterday / total * 100, 1) if total else 0
    overnight_today = sum(agg["day_type_overnight"][today].values())
    hourly_today = sum(agg["day_type_hourly"][today].values())
    overnight_yesterday = sum(agg["day_type_overnight"][yesterday].values())
    hourly_yesterday = sum(agg["day_type_hourly"][yesterday].values())

    # 未结清账单（SQL 下推过滤：汇总只返回 1 行数字，卡片列表 LIMIT 3，不再把全部历史已结清订单拉入 Python）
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
            sa_func.sum(sa_case((bal_expr >= 0.005, 1), else_=0)),
            sa_func.sum(sa_case((bal_expr >= 0.005, bal_expr), else_=0)),
            sa_func.sum(sa_case((bal_expr <= -0.005, 1), else_=0)),
            sa_func.sum(sa_case((bal_expr <= -0.005, -bal_expr), else_=0)),
        )
        .select_from(Reservation)
        .outerjoin(charge_sq, Reservation.id == charge_sq.c.rid)
        .outerjoin(pay_sq, Reservation.id == pay_sq.c.rid)
        .filter(
            Reservation.hotel_id == hid,
            Reservation.status.in_(["checked_in", "checked_out"]),
            or_(bal_expr >= 0.005, bal_expr <= -0.005),
        )
        .one()
    )
    unpaid_count = int(stat_row[0] or 0)
    unpaid_amount = money(stat_row[1] or 0)
    refund_count = int(stat_row[2] or 0)
    refund_amount = money(stat_row[3] or 0)

    unpaid_top_rows = (
        db.query(Reservation, bal_expr.label("bal"))
        .outerjoin(charge_sq, Reservation.id == charge_sq.c.rid)
        .outerjoin(pay_sq, Reservation.id == pay_sq.c.rid)
        .filter(
            Reservation.hotel_id == hid,
            Reservation.status.in_(["checked_in", "checked_out"]),
            bal_expr >= 0.005,
        )
        .order_by(bal_expr.desc(), Reservation.id.desc())
        .limit(3)
        .all()
    )
    unpaid_top: list[Reservation] = []
    bal_map: dict[int, float] = {}
    for r, raw_bal in unpaid_top_rows:
        unpaid_top.append(r)
        bal_map[r.id] = money(raw_bal or 0)

    # 抵店列表（前 4 条）与离店列表（前 3 条）与未结清（前 3 条）：仅按需查关联 Guest 与余额
    display_res = arrivals[:4] + departures[:3] + unpaid_top
    need_bal_ids = list({r.id for r in display_res if r.id not in bal_map})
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
    types_list = db.query(RoomType).filter(RoomType.hotel_id == hid).order_by(RoomType.id).all()
    types_map = {t.id: t for t in types_list}
    type_room_counts: dict[int, int] = {}
    for rm in rooms:
        type_room_counts[rm.room_type_id] = type_room_counts.get(rm.room_type_id, 0) + 1
    channels = {c.id: c for c in db.query(Channel).filter(Channel.hotel_id == hid).all()}

    def _day_room_type_sales(d: date) -> list[dict]:
        dt_half = agg["day_type_half_nights"][d]
        dt_ov = agg["day_type_overnight"][d]
        dt_hr = agg["day_type_hourly"][d]
        return [
            {
                "room_type_id": t.id,
                "name": t.name,
                "total_rooms": type_room_counts.get(t.id, 0),
                "sold": dt_half.get(t.id, 0) / 2,
                "overnight": dt_ov.get(t.id, 0),
                "hourly": dt_hr.get(t.id, 0),
            }
            for t in types_list
            if type_room_counts.get(t.id, 0) > 0 or dt_half.get(t.id, 0) > 0
        ]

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
            "refund_due": max(0.0, money(-bal_map.get(r.id, 0.0))),
        }

    arrival_items = [res_brief(r) for r in arrivals[:4]]
    departure_items = [res_brief(r) for r in departures[:3]]

    return {
        "occupancy_today": occupancy_today,
        "sold_today": sold_today,
        "overnight_today": overnight_today,
        "hourly_today": hourly_today,
        "room_type_sales_today": _day_room_type_sales(today),
        "occupancy_yesterday": occupancy_yesterday,
        "sold_yesterday": sold_yesterday,
        "overnight_yesterday": overnight_yesterday,
        "hourly_yesterday": hourly_yesterday,
        "room_type_sales_yesterday": _day_room_type_sales(yesterday),
        "occupied": sold_today, "total_rooms": total,
        "arrivals": len(arrivals), "arrivals_ready": len(arrivals),
        "departures": departures_today_count,
        "overdue_departures": overdue_departures_count,
        "unpaid_count": unpaid_count, "unpaid_amount": unpaid_amount,
        "refund_count": refund_count, "refund_amount": refund_amount,
        "pending_confirm": pending_count,
        "maintenance_count": maintenance,
        "revenue_today": revenue_today,
        "revenue_room": room_rev,
        "revenue_other": other_rev,
        "arrival_items": arrival_items,
        "departure_items": departure_items,
        "unpaid_items": [res_brief(r) for r in unpaid_top],
        "today_label": f"{today.month}月{today.day}日",
        "yesterday_label": f"{yesterday.month}月{yesterday.day}日",
    }
