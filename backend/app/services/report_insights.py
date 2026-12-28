"""经营报表数据解读与经营指导：全维度体检聚合 + 规则诊断引擎 + 可选大模型增强 + 缓存限流"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from datetime import date, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import case as sa_case, func as sa_func, or_
from sqlalchemy.orm import Session

from app import config
from app.deps import money
from app.models import Channel, FolioItem, Hotel, Payment, Reservation, Room, RoomType

logger = logging.getLogger(__name__)

_OTA_KEYWORDS = (
    "美团", "携程", "飞猪", "去哪儿", "同程", "抖音", "途家",
    "爱彼迎", "airbnb", "booking", "agoda", "小猪", "木鸟", "艺龙", "高德", "ota",
)

# 进程内 AI 解读缓存（按 hotel_id + 起止日期 + 数据指纹隔离；数据变化自动失效）
_CACHE_TTL_SECONDS = 6 * 3600
_CACHE_MAX_ITEMS = 256
_CACHE_LOCK = threading.Lock()
_AI_CACHE: dict[tuple[int, str, str, str], dict[str, Any]] = {}

# 酒店级 AI 频控与强制重生成冷却
_RATE_LOCK = threading.Lock()
_HOTEL_CALL_TIMES: dict[int, list[float]] = {}
_REGEN_LAST_AT: dict[tuple[int, str, str], float] = {}


def clear_insight_caches() -> None:
    """清空缓存与频控状态（单测用）"""
    with _CACHE_LOCK:
        _AI_CACHE.clear()
    with _RATE_LOCK:
        _HOTEL_CALL_TIMES.clear()
        _REGEN_LAST_AT.clear()


def llm_configured() -> bool:
    """是否已配置完整的外部大模型接入参数"""
    return bool(
        (config.LLM_BASE_URL or "").strip()
        and (config.LLM_API_KEY or "").strip()
        and (config.LLM_MODEL or "").strip()
    )


def _pct_change(curr: float, prev: float) -> float | None:
    if prev <= 0:
        return None
    return round((curr - prev) / prev * 100, 1)


def _fmt_money(v: float) -> str:
    return f"¥{v:,.2f}"


def _fmt_signed(v: float | None, suffix: str = "") -> str:
    if v is None:
        return "—"
    sign = "+" if v > 0 else ""
    return f"{sign}{v:.1f}{suffix}"


def _is_ota_channel(name: str) -> bool:
    low = (name or "").strip().lower()
    return any(k in low for k in _OTA_KEYWORDS)


def _compute_week_pattern(agg: dict, total_rooms: int, source: str) -> dict[str, Any] | None:
    """按酒店行业口径拆分「周末夜（周五/周六）」与「平日夜（周日至周四）」。"""
    if total_rooms <= 0:
        return None
    wd_days = 0
    we_days = 0
    wd_half = 0
    we_half = 0
    wd_cents = 0
    we_cents = 0
    for d in agg["dates"]:
        if d.weekday() in (4, 5):  # 周五、周六夜为酒店周末高峰
            we_days += 1
            we_half += agg["day_half_nights"][d]
            we_cents += agg["day_room_cents"][d]
        else:
            wd_days += 1
            wd_half += agg["day_half_nights"][d]
            wd_cents += agg["day_room_cents"][d]
    if wd_days == 0 or we_days == 0:
        return None
    wd_sold = wd_half / 2
    we_sold = we_half / 2
    wd_occ = round(wd_sold / (total_rooms * wd_days) * 100, 1)
    we_occ = round(we_sold / (total_rooms * we_days) * 100, 1)
    wd_adr = round((wd_cents / 100) / wd_sold, 2) if wd_sold > 0 else 0.0
    we_adr = round((we_cents / 100) / we_sold, 2) if we_sold > 0 else 0.0
    return {
        "source": source,
        "weekday_days": wd_days,
        "weekend_days": we_days,
        "weekday_occ": wd_occ,
        "weekend_occ": we_occ,
        "occ_gap": round(we_occ - wd_occ, 1),
        "weekday_adr": wd_adr,
        "weekend_adr": we_adr,
        "adr_gap": round(we_adr - wd_adr, 2),
    }


def build_insight_snapshot(db: Session, hotel_id: int, frm: date, to: date) -> dict[str, Any]:
    """构建经营解读全维度数据底座（与经营报表唯一聚合源 100% 同源，不含任何客人 PII）。"""
    from app.routers.reports import (
        _REPORT_STATUSES,
        _aggregate_report,
        _build_summary,
        _effective_out,
        _split_room_charge_by_day,
    )

    days = (to - frm).days + 1
    end_excl = to + timedelta(days=1)

    hotel = db.query(Hotel).filter(Hotel.id == hotel_id).first()
    rooms = db.query(Room).filter(Room.hotel_id == hotel_id).all()
    total_rooms = len(rooms)
    maintenance_rooms = sum(1 for r in rooms if r.status == "maintenance")
    room_type_rows = (
        db.query(RoomType).filter(RoomType.hotel_id == hotel_id).order_by(RoomType.id).all()
    )
    type_map = {t.id: t for t in room_type_rows}
    type_room_counts: dict[int, int] = {}
    for rm in rooms:
        type_room_counts[rm.room_type_id] = type_room_counts.get(rm.room_type_id, 0) + 1

    # 1) 当期聚合
    agg_curr = _aggregate_report(db, hotel_id, frm, to)
    curr_summary = _build_summary(agg_curr, total_rooms, days)
    curr_summary["available_nights"] = total_rooms * days

    # 2) 上一等长周期（环比）
    prev_to = frm - timedelta(days=1)
    prev_from = frm - timedelta(days=days)
    agg_prev = _aggregate_report(db, hotel_id, prev_from, prev_to)
    prev_summary = _build_summary(agg_prev, total_rooms, days)
    vs_previous = {
        "from_date": prev_from.isoformat(),
        "to_date": prev_to.isoformat(),
        "occupancy": prev_summary["occupancy"],
        "adr": prev_summary["adr"],
        "revpar": prev_summary["revpar"],
        "revenue_total": prev_summary["revenue_total"],
        "sold_nights": prev_summary["sold_nights"],
        "occupancy_diff": round(curr_summary["occupancy"] - prev_summary["occupancy"], 1),
        "adr_pct": _pct_change(curr_summary["adr"], prev_summary["adr"]),
        "revpar_pct": _pct_change(curr_summary["revpar"], prev_summary["revpar"]),
        "revenue_pct": _pct_change(curr_summary["revenue_total"], prev_summary["revenue_total"]),
    }

    # 3) 近 30 天基线（锚定在 min(to, today)，单日/短周期时额外提供近 7 天基线）
    anchor = min(to, date.today())
    b30_from = anchor - timedelta(days=29)
    agg_30 = _aggregate_report(db, hotel_id, b30_from, anchor)
    s30 = _build_summary(agg_30, total_rooms, 30)
    baseline_30d = {
        "from_date": b30_from.isoformat(),
        "to_date": anchor.isoformat(),
        "occupancy": s30["occupancy"],
        "adr": s30["adr"],
        "revpar": s30["revpar"],
        "daily_avg_revenue": money(s30["revenue_total"] / 30),
        "occupancy_diff": round(curr_summary["occupancy"] - s30["occupancy"], 1),
        "adr_pct": _pct_change(curr_summary["adr"], s30["adr"]),
        "revpar_pct": _pct_change(curr_summary["revpar"], s30["revpar"]),
    }

    baseline_7d: dict[str, Any] | None = None
    if days <= 3:
        b7_from = anchor - timedelta(days=6)
        agg_7 = _aggregate_report(db, hotel_id, b7_from, anchor)
        s7 = _build_summary(agg_7, total_rooms, 7)
        baseline_7d = {
            "from_date": b7_from.isoformat(),
            "to_date": anchor.isoformat(),
            "occupancy": s7["occupancy"],
            "adr": s7["adr"],
            "revpar": s7["revpar"],
            "daily_avg_revenue": money(s7["revenue_total"] / 7),
            "occupancy_diff": round(curr_summary["occupancy"] - s7["occupancy"], 1),
            "adr_pct": _pct_change(curr_summary["adr"], s7["adr"]),
            "revpar_pct": _pct_change(curr_summary["revpar"], s7["revpar"]),
        }

    # 4) 分房型定价执行与收益结构
    room_types_out: list[dict[str, Any]] = []
    total_room_rev = curr_summary["revenue_room"]
    weighted_disc_num = 0.0
    weighted_disc_den = 0.0
    for t in room_type_rows:
        rc = type_room_counts.get(t.id, 0)
        sold = agg_curr["type_half_nights"].get(t.id, 0) / 2
        rev = money(agg_curr["type_room_cents"].get(t.id, 0) / 100)
        avail = rc * days
        occ = round(sold / avail * 100, 1) if avail else 0.0
        adr = round(rev / sold, 2) if sold > 0 else 0.0
        revpar = round(rev / avail, 2) if avail else 0.0
        base_price = money(t.base_price or 0)
        disc_rate = round(adr / base_price * 100, 1) if (base_price > 0 and sold > 0) else None
        if disc_rate is not None:
            weighted_disc_num += disc_rate * sold
            weighted_disc_den += sold
        room_types_out.append({
            "room_type_id": t.id,
            "name": t.name,
            "rooms": rc,
            "base_price": base_price,
            "sold_nights": sold,
            "occupancy": occ,
            "adr": adr,
            "revpar": revpar,
            "revenue": rev,
            "revenue_share_pct": round(rev / total_room_rev * 100, 1) if total_room_rev > 0 else 0.0,
            "discount_rate": disc_rate,
        })
    avg_discount_rate = round(weighted_disc_num / weighted_disc_den, 1) if weighted_disc_den > 0 else None

    # 5) 渠道结构 + 住型结构 + 客群行为（复用有效订单一次查询）
    res_list = (
        db.query(
            Reservation.id,
            Reservation.guest_id,
            Reservation.channel_id,
            Reservation.check_in,
            Reservation.check_out,
            Reservation.actual_check_out,
            Reservation.status,
            Reservation.stay_type,
            Reservation.hours,
            Reservation.rate,
            Reservation.created_at,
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
        for i in range(0, len(res_ids), 1000):
            chunk = res_ids[i:i + 1000]
            rows = (
                db.query(FolioItem.reservation_id, FolioItem.amount, FolioItem.created_at)
                .filter(FolioItem.reservation_id.in_(chunk), FolioItem.category == "room_charge")
                .order_by(FolioItem.created_at, FolioItem.id)
                .all()
            )
            for item in rows:
                rc_by_res.setdefault(item.reservation_id, []).append(item)

    ch_map = {
        c.id: c.name
        for c in db.query(Channel.id, Channel.name).filter(Channel.hotel_id == hotel_id).all()
    }
    ch_stats: dict[str, dict[str, Any]] = {}
    overnight_half = 0
    hourly_count = 0
    overnight_cents = 0
    hourly_cents = 0
    los_values: list[int] = []
    lead_days_values: list[int] = []
    active_guest_ids: set[int] = set()

    for r in res_list:
        eff_out = _effective_out(r)
        if eff_out <= frm or r.check_in >= end_excl:
            continue
        daily_cents = _split_room_charge_by_day(r, rc_by_res.get(r.id, []))
        in_range_cents = 0
        in_range_days = 0
        for d, cents in daily_cents.items():
            if frm <= d <= to:
                in_range_cents += cents
                in_range_days += 1
        if in_range_days == 0:
            continue

        active_guest_ids.add(r.guest_id)
        if r.created_at:
            lead = (r.check_in - r.created_at.date()).days
            lead_days_values.append(max(0, lead))

        is_hourly = r.stay_type == "hourly"
        weight_half = in_range_days if is_hourly else in_range_days * 2
        if is_hourly:
            hourly_count += 1
            hourly_cents += in_range_cents
        else:
            overnight_half += weight_half
            overnight_cents += in_range_cents
            los_values.append(max(1, (eff_out - r.check_in).days))

        ch_name = ch_map.get(r.channel_id, "未标记渠道") if r.channel_id else "未标记渠道"
        st = ch_stats.setdefault(ch_name, {
            "name": ch_name,
            "is_ota": _is_ota_channel(ch_name),
            "half_nights": 0,
            "cents": 0,
            "orders": 0,
        })
        st["half_nights"] += weight_half
        st["cents"] += in_range_cents
        st["orders"] += 1

    total_half = sum(x["half_nights"] for x in ch_stats.values())
    total_ch_cents = sum(x["cents"] for x in ch_stats.values())
    channels_out: list[dict[str, Any]] = []
    ota_half = 0
    ota_cents = 0
    for st in sorted(ch_stats.values(), key=lambda x: (-x["cents"], -x["half_nights"], x["name"])):
        sold = st["half_nights"] / 2
        rev = money(st["cents"] / 100)
        if st["is_ota"]:
            ota_half += st["half_nights"]
            ota_cents += st["cents"]
        channels_out.append({
            "name": st["name"],
            "is_ota": st["is_ota"],
            "orders": st["orders"],
            "sold_nights": sold,
            "revenue": rev,
            "adr": round(rev / sold, 2) if sold > 0 else 0.0,
            "nights_share_pct": round(st["half_nights"] / total_half * 100, 1) if total_half > 0 else 0.0,
            "revenue_share_pct": round(st["cents"] / total_ch_cents * 100, 1) if total_ch_cents > 0 else 0.0,
        })

    ota_share_pct = round(ota_half / total_half * 100, 1) if total_half > 0 else 0.0
    ota_revenue_share_pct = round(ota_cents / total_ch_cents * 100, 1) if total_ch_cents > 0 else 0.0

    # 老客复购率（历史上在该店有效入住/预订 >= 2 次的客人占比）
    repeat_guests = 0
    if active_guest_ids:
        g_list = list(active_guest_ids)
        for i in range(0, len(g_list), 1000):
            chunk = g_list[i:i + 1000]
            rows = (
                db.query(Reservation.guest_id, sa_func.count(Reservation.id))
                .filter(
                    Reservation.hotel_id == hotel_id,
                    Reservation.guest_id.in_(chunk),
                    Reservation.status.in_(_REPORT_STATUSES),
                )
                .group_by(Reservation.guest_id)
                .all()
            )
            repeat_guests += sum(1 for _, cnt in rows if cnt >= 2)
    unique_guests = len(active_guest_ids)
    repeat_rate_pct = round(repeat_guests / unique_guests * 100, 1) if unique_guests > 0 else 0.0

    hourly_rev = money(hourly_cents / 100)
    overnight_rev = money(overnight_cents / 100)
    stay_structure = {
        "overnight_nights": overnight_half / 2,
        "hourly_orders": hourly_count,
        "hourly_nights": hourly_count / 2,
        "overnight_revenue": overnight_rev,
        "hourly_revenue": hourly_rev,
        "hourly_revenue_share_pct": round(hourly_rev / total_room_rev * 100, 1) if total_room_rev > 0 else 0.0,
        "avg_los": round(sum(los_values) / len(los_values), 2) if los_values else 0.0,
        "avg_lead_days": round(sum(lead_days_values) / len(lead_days_values), 1) if lead_days_values else 0.0,
        "unique_guests": unique_guests,
        "repeat_guests": repeat_guests,
        "repeat_guest_rate_pct": repeat_rate_pct,
    }

    # 6) 周末/平日规律（周期 >= 7 天用当期，否则用近 30 天基线）
    week_pattern = (
        _compute_week_pattern(agg_curr, total_rooms, "period")
        if days >= 7
        else _compute_week_pattern(agg_30, total_rooms, "baseline_30d")
    )

    # 7) 取消/未到店 + 当前全店账务与维修风控
    status_rows = (
        db.query(Reservation.status, sa_func.count(Reservation.id))
        .filter(
            Reservation.hotel_id == hotel_id,
            Reservation.check_in >= frm,
            Reservation.check_in <= to,
        )
        .group_by(Reservation.status)
        .all()
    )
    status_cnt = {st: int(cnt) for st, cnt in status_rows}
    total_booked = sum(status_cnt.values())
    cancelled_count = status_cnt.get("cancelled", 0)
    no_show_count = status_cnt.get("no_show", 0)

    charge_sq = (
        db.query(FolioItem.reservation_id.label("rid"), sa_func.sum(FolioItem.amount).label("chg"))
        .filter(FolioItem.hotel_id == hotel_id)
        .group_by(FolioItem.reservation_id)
        .subquery()
    )
    pay_sq = (
        db.query(Payment.reservation_id.label("rid"), sa_func.sum(Payment.amount).label("paid"))
        .filter(Payment.hotel_id == hotel_id)
        .group_by(Payment.reservation_id)
        .subquery()
    )
    bal_expr = sa_func.coalesce(charge_sq.c.chg, 0) - sa_func.coalesce(pay_sq.c.paid, 0)
    bill_row = (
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
            Reservation.hotel_id == hotel_id,
            Reservation.status.in_(["checked_in", "checked_out"]),
            or_(bal_expr >= 0.005, bal_expr <= -0.005),
        )
        .one()
    )
    risks = {
        "total_booked": total_booked,
        "cancelled_count": cancelled_count,
        "cancel_rate_pct": round(cancelled_count / total_booked * 100, 1) if total_booked > 0 else 0.0,
        "no_show_count": no_show_count,
        "no_show_rate_pct": round(no_show_count / total_booked * 100, 1) if total_booked > 0 else 0.0,
        "unpaid_count": int(bill_row[0] or 0),
        "unpaid_amount": money(bill_row[1] or 0),
        "refund_count": int(bill_row[2] or 0),
        "refund_amount": money(bill_row[3] or 0),
        "maintenance_rooms": maintenance_rooms,
        "maintenance_pct": round(maintenance_rooms / total_rooms * 100, 1) if total_rooms > 0 else 0.0,
    }

    has_data = curr_summary["sold_nights"] > 0 or curr_summary["revenue_total"] > 0

    snapshot = {
        "context": {
            "hotel_name": hotel.name if hotel else "",
            "city": hotel.city if hotel else "",
            "total_rooms": total_rooms,
            "from_date": frm.isoformat(),
            "to_date": to.isoformat(),
            "days": days,
            "is_single_day": days == 1,
            "has_data": has_data,
        },
        "current": curr_summary,
        "vs_previous": vs_previous,
        "baseline_30d": baseline_30d,
        "baseline_7d": baseline_7d,
        "avg_discount_rate": avg_discount_rate,
        "room_types": room_types_out,
        "channels": channels_out,
        "ota_share_pct": ota_share_pct,
        "ota_revenue_share_pct": ota_revenue_share_pct,
        "stay_structure": stay_structure,
        "week_pattern": week_pattern,
        "risks": risks,
    }

    canonical = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    snapshot["fingerprint"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return snapshot


def _format_copy_text(snapshot: dict[str, Any], report: dict[str, Any], source: str) -> str:
    """精简版纯文本经营速览，一眼看清核心指标、重点结论与下一步动作，方便直接发微信。"""
    ctx = snapshot["context"]
    curr = snapshot["current"]
    period = ctx["from_date"] if ctx["is_single_day"] else f"{ctx['from_date']} 至 {ctx['to_date']}（{ctx['days']}天）"
    tag = "AI 解读" if source == "ai" else "规则解读"
    lines = [
        f"【{ctx['hotel_name'] or '酒店'} · 经营解读（{tag}）】{period}",
        f"{report['health_label']}｜{report['headline']}",
        f"📊 入住率 {curr['occupancy']}% · 均价 {_fmt_money(curr['adr'])} · RevPAR {_fmt_money(curr['revpar'])} · 营收 {_fmt_money(curr['revenue_total'])}",
    ]
    if report.get("highlights"):
        lines.append("")
        lines.append("重点发现")
        icon_map = {"positive": "✅", "warning": "⚠️", "risk": "🚨"}
        for item in report["highlights"][:3]:
            lines.append(f"{icon_map.get(item.get('type', ''), '•')} {item['title']}：{item['detail']}")
    if report.get("actions"):
        lines.append("")
        lines.append("接下来马上做")
        prio_map = {"high": "高优先", "medium": "建议做", "low": "可关注"}
        for idx, act in enumerate(report["actions"][:3], 1):
            p = prio_map.get(act.get("priority", ""), "建议")
            lines.append(f"{idx}. [{p}] {act['title']}：{act['detail']}")
    return "\n".join(lines)


def build_rule_report(snapshot: dict[str, Any]) -> dict[str, Any]:
    """内置规则诊断引擎：零外部依赖、毫秒级、口径 100% 严谨的大白话经营解读。"""
    ctx = snapshot["context"]
    curr = snapshot["current"]
    prev = snapshot["vs_previous"]
    b30 = snapshot["baseline_30d"]
    b7 = snapshot["baseline_7d"]
    room_types = snapshot["room_types"]
    channels = snapshot["channels"]
    stay = snapshot["stay_structure"]
    wp = snapshot["week_pattern"]
    risks = snapshot["risks"]
    avg_disc = snapshot["avg_discount_rate"]

    if not ctx["has_data"]:
        report = {
            "health": "empty",
            "health_label": "暂无有效数据",
            "headline": "所选时间范围内还没有产生有效房晚或营收记录。",
            "summary": (
                f"当前查看的周期（{ctx['from_date']} 至 {ctx['to_date']}）暂无已确认、在住或已离店订单。"
                + (
                    f"参考近 30 天，酒店平均入住率为 {b30['occupancy']}%、均价 {_fmt_money(b30['adr'])}。"
                    if b30["occupancy"] > 0
                    else "建议切换到「近 7 天」或「近 30 天」查看完整经营趋势。"
                )
            ),
            "kpi_explainers": [
                {
                    "key": "occupancy",
                    "label": "平均入住率",
                    "value_text": f"{curr['occupancy']}%",
                    "status": "neutral",
                    "plain_meaning": "卖出去的间夜占全部可售房间的比例，直观反映房子有没有空着。",
                    "diagnosis": "当前周期暂无售出记录。",
                },
                {
                    "key": "adr",
                    "label": "平均房价 (ADR)",
                    "value_text": _fmt_money(curr["adr"]),
                    "status": "neutral",
                    "plain_meaning": "每卖出一间夜实际拿到的房费均价，衡量价格卖得高不高。",
                    "diagnosis": "暂无已售间夜，暂不计算均价。",
                },
                {
                    "key": "revpar",
                    "label": "每间可售房收入 (RevPAR)",
                    "value_text": _fmt_money(curr["revpar"]),
                    "status": "neutral",
                    "plain_meaning": "把总房费平摊到全店每一间房（含空房）上的收入，最能代表真实赚钱效率。",
                    "diagnosis": "需要有有效入住订单后才能评估收益效率。",
                },
                {
                    "key": "revenue",
                    "label": "期内总营收",
                    "value_text": _fmt_money(curr["revenue_total"]),
                    "status": "neutral",
                    "plain_meaning": "期内房费与其他消费的总收入（多晚订单已自动按每天分摊）。",
                    "diagnosis": "当前周期暂无营收入账。",
                },
            ],
            "highlights": [
                {
                    "type": "warning",
                    "title": "样本不足",
                    "detail": "当前选择的时间段没有有效订单，建议切换到「近 7 天」或「近 30 天」获取经营诊断与调价建议。",
                }
            ],
            "actions": [
                {
                    "priority": "medium",
                    "category": "数据查看",
                    "title": "拉长统计周期查看经营规律",
                    "detail": "点击右上角切换至「近 7 天」或「近 30 天」，即可看到房型表现、渠道占比和周末/平日价格差分析。",
                    "expected_impact": "避免因单日或未来日期无数据导致误判。",
                }
            ],
        }
        report["copy_text"] = _format_copy_text(snapshot, report, "rule")
        return report

    occ = curr["occupancy"]
    adr = curr["adr"]
    revpar = curr["revpar"]
    rev_total = curr["revenue_total"]

    # ---- 健康度判定 ----
    score = 0
    if occ >= 75:
        score += 2
    elif occ >= 55:
        score += 1
    elif occ < 40:
        score -= 2
    else:
        score -= 1

    if b30["revpar_pct"] is not None:
        if b30["revpar_pct"] >= 5:
            score += 1
        elif b30["revpar_pct"] <= -15:
            score -= 1

    if avg_disc is not None:
        if avg_disc >= 90:
            score += 1
        elif avg_disc < 78:
            score -= 1

    if risks["unpaid_amount"] >= 1000 or risks["cancel_rate_pct"] >= 25:
        score -= 1

    if score >= 2:
        health, health_label = "good", "经营良好"
    elif score <= -2:
        health, health_label = "risk", "需重点关注"
    else:
        health, health_label = "warn", "有提升空间"

    # ---- 一句话总评与摘要 ----
    period_name = "昨天" if (ctx["is_single_day"] and ctx["from_date"] == (date.today() - timedelta(days=1)).isoformat()) else (
        "当天" if ctx["is_single_day"] else f"近 {ctx['days']} 天"
    )
    if occ >= 80 and avg_disc is not None and avg_disc < 85:
        headline = f"{period_name}入住率高达 {occ}%，房间卖得很旺，但成交均价仅门市价 {avg_disc}%，有明显提价增收空间。"
    elif occ >= 80:
        headline = f"{period_name}出租表现很亮眼（入住率 {occ}%，单房收益 {_fmt_money(revpar)}），当前处于量价健康区间。"
    elif occ < 45 and avg_disc is not None and avg_disc >= 93:
        headline = f"{period_name}空房偏多（入住率仅 {occ}%），而成交价紧贴门市价（{avg_disc}%），建议针对淡日做灵活促销拉动出租。"
    elif occ < 45:
        headline = f"{period_name}入住率偏低（{occ}%），单纯压价已难换来客流，重点需要检查线上曝光、渠道流量和淡日获客。"
    elif b30["revpar_pct"] is not None and b30["revpar_pct"] >= 8:
        headline = f"{period_name}整体赚钱效率高于近 30 天平均水平（RevPAR +{_fmt_signed(b30['revpar_pct'], '%').lstrip('+')}），经营稳步向好。"
    elif b30["revpar_pct"] is not None and b30["revpar_pct"] <= -12:
        headline = f"{period_name}单房收益较近 30 天均值回落 {abs(b30['revpar_pct']):.1f}%，建议重点排查客流下降或低价渠道拉低均价。"
    else:
        headline = f"{period_name}经营整体平稳（入住率 {occ}%，均价 {_fmt_money(adr)}），可从房型定价和渠道结构上进一步挖潜。"

    summary_parts = [
        f"本期共售出 {curr['sold_nights']:g} 间夜，实现总营收 {_fmt_money(rev_total)}，平摊到全店 {ctx['total_rooms']} 间房平均每间每天产出 {_fmt_money(revpar)}。",
    ]
    if prev["revenue_total"] > 0:
        rev_trend = "增长" if (prev["revenue_pct"] or 0) >= 0 else "下降"
        summary_parts.append(
            f"与上一等长周期相比，总营收{rev_trend} {abs(prev['revenue_pct'] or 0):.1f}%（入住率 {_fmt_signed(prev['occupancy_diff'], '个百分点')}）。"
        )
    if ctx["is_single_day"] and b7:
        summary_parts.append(
            f"单日数据天然容易波动，对照本店近 7 天均值（入住率 {b7['occupancy']}% / RevPAR {_fmt_money(b7['revpar'])}）与近 30 天均值（入住率 {b30['occupancy']}% / RevPAR {_fmt_money(b30['revpar'])}），可更准确判断当前处于旺日还是淡日。"
        )
    elif b30["revpar"] > 0:
        summary_parts.append(
            f"对照本店近 30 天均值（入住率 {b30['occupancy']}%、均价 {_fmt_money(b30['adr'])}），当前单房产出变化为 {_fmt_signed(b30['revpar_pct'], '%')}。"
        )
    summary = "".join(summary_parts)

    # ---- 四大指标白话翻译 ----
    occ_status = "good" if occ >= 75 else ("warn" if occ >= 50 else "risk")
    occ_diag = f"每 10 间房卖出约 {occ / 10:.1f} 间；"
    if b30["occupancy"] > 0:
        occ_diag += f"相比近 30 天均值（{b30['occupancy']}%）{_fmt_signed(b30['occupancy_diff'], ' 个百分点')}。"
    else:
        occ_diag += f"较上期 {_fmt_signed(prev['occupancy_diff'], ' 个百分点')}。"

    adr_status = "good" if (avg_disc is None or avg_disc >= 90) else ("warn" if avg_disc >= 80 else "risk")
    adr_diag = f"平均每卖出一间夜实收 {_fmt_money(adr)}；"
    if avg_disc is not None:
        adr_diag += f"相当于门市基准价的 {avg_disc}%"
        if avg_disc < 85:
            adr_diag += "（折扣偏大，利润空间被压缩）。"
        elif avg_disc > 102:
            adr_diag += "（溢价售卖，定价能力强）。"
        else:
            adr_diag += "（价格执行健康）。"
    elif b30["adr"] > 0:
        adr_diag += f"相比近 30 天均价（{_fmt_money(b30['adr'])}）{_fmt_signed(b30['adr_pct'], '%')}。"
    else:
        adr_diag += "建议持续观察不同房型与渠道的成交价差。"

    revpar_status = (
        "good" if (b30["revpar_pct"] is not None and b30["revpar_pct"] >= 3) or occ >= 75
        else ("risk" if (b30["revpar_pct"] is not None and b30["revpar_pct"] <= -15) or occ < 40 else "warn")
    )
    revpar_diag = f"公式是「入住率 × 平均房价」，把卖出去和空着的房一起算，每间房每天赚 {_fmt_money(revpar)}"
    if b30["revpar"] > 0:
        revpar_diag += f"（近 30 天均值 {_fmt_money(b30['revpar'])}，{_fmt_signed(b30['revpar_pct'], '%')}）。"
    else:
        revpar_diag += "。"

    rev_status = "good" if (prev["revenue_pct"] is not None and prev["revenue_pct"] >= 0) else "neutral"
    other_part = f"含其他消费 {_fmt_money(curr['revenue_other'])}" if curr["revenue_other"] > 0 else "全部来自房费收入，尚无杂费/商品增收"
    rev_diag = f"日均营收 {_fmt_money(rev_total / max(1, ctx['days']))}，其中{other_part}。"

    kpi_explainers = [
        {
            "key": "occupancy",
            "label": "平均入住率",
            "value_text": f"{occ}%",
            "status": occ_status,
            "plain_meaning": "房子有没有空着浪费：卖出的间夜 ÷ 全部可售间夜。",
            "diagnosis": occ_diag,
        },
        {
            "key": "adr",
            "label": "平均房价 (ADR)",
            "value_text": _fmt_money(adr),
            "status": adr_status,
            "plain_meaning": "房子卖得贵不贵：每卖出一间夜实际到手的平均房费。",
            "diagnosis": adr_diag,
        },
        {
            "key": "revpar",
            "label": "每间可售房收入 (RevPAR)",
            "value_text": _fmt_money(revpar),
            "status": revpar_status,
            "plain_meaning": "酒店真正的赚钱效率：把房费平摊到全店每一间房（包含空房）。",
            "diagnosis": revpar_diag,
        },
        {
            "key": "revenue",
            "label": "期内总营收",
            "value_text": _fmt_money(rev_total),
            "status": rev_status,
            "plain_meaning": "本期总共赚了多少营业额（多晚订单已按实际入住天数分摊）。",
            "diagnosis": rev_diag,
        },
    ]

    # ---- 深度体检发现 & 可落地经营建议 ----
    highlights: list[dict[str, str]] = []
    actions: list[dict[str, str]] = []

    # 1. 房型分化与定价
    active_types = [t for t in room_types if t["rooms"] > 0]
    hot_types = [t for t in active_types if t["occupancy"] >= 85]
    cold_types = [t for t in active_types if t["occupancy"] < 40 and t["rooms"] >= 2]
    deep_disc_types = [t for t in active_types if t["discount_rate"] is not None and t["discount_rate"] < 82]

    if hot_types:
        top_rt = max(hot_types, key=lambda x: (x["occupancy"], x["revenue"]))
        disc_txt = f"（当前均价 {_fmt_money(top_rt['adr'])}，约门市价 {top_rt['discount_rate']}%）" if top_rt["discount_rate"] else f"（均价 {_fmt_money(top_rt['adr'])}）"
        highlights.append({
            "type": "positive",
            "title": f"「{top_rt['name']}」供不应求，入住率达 {top_rt['occupancy']}%",
            "detail": f"该房型共 {top_rt['rooms']} 间，本期贡献营收 {_fmt_money(top_rt['revenue'])}{disc_txt}，是门店核心爆款。",
        })
        if top_rt["discount_rate"] is None or top_rt["discount_rate"] < 98:
            step = max(10, round(top_rt["adr"] * 0.08 / 5) * 5)
            actions.append({
                "priority": "high",
                "category": "定价调价",
                "title": f"对爆款「{top_rt['name']}」小幅试探提价 ¥{step}",
                "detail": f"「{top_rt['name']}」入住率已达 {top_rt['occupancy']}%，满房过早说明定价偏保守。建议在周五/周六或余房少于 2 间时上调 ¥{step}–¥{step + 10}，用更高单价直接拉升 RevPAR。",
                "expected_impact": f"单间每晚多赚 ¥{step}，在不增加保洁成本的情况下直接转为纯利润。",
            })

    if cold_types:
        slow_rt = min(cold_types, key=lambda x: x["occupancy"])
        highlights.append({
            "type": "warning",
            "title": f"「{slow_rt['name']}」闲置偏多，入住率仅 {slow_rt['occupancy']}%",
            "detail": f"共 {slow_rt['rooms']} 间房但本期仅售出 {slow_rt['sold_nights']:g} 间夜，拉低了全店整体出租率。",
        })
        actions.append({
            "priority": "high" if occ < 65 else "medium",
            "category": "房型运营",
            "title": f"盘活「{slow_rt['name']}」库存，减少空房浪费",
            "detail": f"排查该房型在美团/携程的首图、价格带是否缺乏性价比；若爆款房已满，可引导前台在客人到店时加 ¥20–¥30 付费升房到「{slow_rt['name']}」，或开放白天钟点房补营收。",
            "expected_impact": "把空置房转化为增量收入，平衡全店各房型负荷。",
        })

    if deep_disc_types and not (hot_types and hot_types[0]["room_type_id"] == deep_disc_types[0]["room_type_id"]):
        dt = min(deep_disc_types, key=lambda x: x["discount_rate"])
        highlights.append({
            "type": "warning",
            "title": f"「{dt['name']}」成交折扣偏大（仅门市价 {dt['discount_rate']}%）",
            "detail": f"门市基准价 {_fmt_money(dt['base_price'])}，实际成交均价仅 {_fmt_money(dt['adr'])}，需留意是否叠加了过多平台促销或底价设得过低。",
        })

    # 2. 渠道结构与 OTA 依赖度
    if channels:
        top_ch = channels[0]
        if snapshot["ota_share_pct"] >= 70 or top_ch["nights_share_pct"] >= 60:
            highlights.append({
                "type": "warning",
                "title": f"渠道偏集中：「{top_ch['name']}」占比 {top_ch['nights_share_pct']}%（OTA 合计 {snapshot['ota_share_pct']}%）",
                "detail": f"高度依赖单一或 OTA 平台不仅要持续付佣金，还容易受平台流量波动影响；当前老客复购率为 {stay['repeat_guest_rate_pct']}%。",
            })
            actions.append({
                "priority": "high" if snapshot["ota_share_pct"] >= 80 else "medium",
                "category": "渠道优化",
                "title": "把 OTA 客沉淀为微信直订老客，省下平台佣金",
                "detail": "客人办理入住或退房时，引导加店长/前台微信，承诺「下次微信直订立减 ¥10 或免费延迟退房至 14:00」——比给平台交 10%–15% 佣金更划算，也能稳住淡季底盘。",
                "expected_impact": "每转化 10% 的 OTA 订单为直订，即可直接省出可观的佣金毛利。",
            })
        elif len(channels) >= 2:
            hi_ch = max(channels, key=lambda x: x["adr"])
            lo_ch = min(channels, key=lambda x: x["adr"])
            if hi_ch["adr"] > 0 and lo_ch["adr"] > 0 and (hi_ch["adr"] - lo_ch["adr"]) / hi_ch["adr"] >= 0.15:
                highlights.append({
                    "type": "warning",
                    "title": f"不同渠道卖价差距较大（「{hi_ch['name']}」vs「{lo_ch['name']}」）",
                    "detail": f"「{hi_ch['name']}」均价 {_fmt_money(hi_ch['adr'])}，而「{lo_ch['name']}」均价仅 {_fmt_money(lo_ch['adr'])}，相差 {_fmt_money(hi_ch['adr'] - lo_ch['adr'])}。",
                })

    # 3. 周末与平日规律
    if wp and wp["occ_gap"] >= 15:
        src_lbl = "本期" if wp["source"] == "period" else "近 30 天"
        highlights.append({
            "type": "positive" if wp["weekend_occ"] >= 75 else "warning",
            "title": f"{src_lbl}周末与平日冷热分明（差 {wp['occ_gap']} 个百分点）",
            "detail": f"周五/周六夜平均入住率 {wp['weekend_occ']}%（均价 {_fmt_money(wp['weekend_adr'])}），周日至周四仅 {wp['weekday_occ']}%（均价 {_fmt_money(wp['weekday_adr'])}）。",
        })
        actions.append({
            "priority": "medium",
            "category": "淡日促单",
            "title": "实行「周末涨价 + 平日稳量」差异化定价",
            "detail": (
                f"周五/周六需求明显更旺，可提前把周末房价较平日拉开 ¥15–¥30 价差；"
                f"周日至周四空房较多时，主打连住 2 晚减免、晚间甩房特惠或本地钟点房来托底出租率。"
            ),
            "expected_impact": "旺日多赚利润、淡日补齐固定房租和人工成本。",
        })
    elif wp and wp["occ_gap"] <= -15:
        highlights.append({
            "type": "warning",
            "title": "商旅客特征明显：平日忙、周末闲",
            "detail": f"平日入住率 {wp['weekday_occ']}% 高于周末 {wp['weekend_occ']}%，建议周末重点在美团/抖音推本地休闲钟点房或情侣特惠套餐。",
        })

    # 4. 钟点房增收
    if stay["hourly_orders"] > 0:
        highlights.append({
            "type": "positive",
            "title": f"钟点房贡献 {stay['hourly_orders']} 单（{_fmt_money(stay['hourly_revenue'])}）",
            "detail": f"占房费营收的 {stay['hourly_revenue_share_pct']}%，在不占过夜库存的前提下有效提高了单房日产出。",
        })
    elif occ < 65:
        actions.append({
            "priority": "low",
            "category": "淡日促单",
            "title": "白天闲置时段推广 3–4 小时钟点房",
            "detail": "本期暂无钟点房收入。10:00–17:00 空净房闲置也是空着，建议在美团/携程和前台开启钟点房档位，赚取纯增量房费。",
            "expected_impact": "提升单房日均产出（RevPAR），补贴日常水电与保洁开支。",
        })

    # 5. 财务与运营风控（欠款 / 退费 / 取消 / 维修）
    if risks["unpaid_amount"] >= 100 or risks["refund_amount"] >= 100:
        parts = []
        if risks["unpaid_amount"] > 0:
            parts.append(f"未结清挂账 {risks['unpaid_count']} 笔共 {_fmt_money(risks['unpaid_amount'])}")
        if risks["refund_amount"] > 0:
            parts.append(f"多收待退款 {risks['refund_count']} 笔共 {_fmt_money(risks['refund_amount'])}")
        highlights.append({
            "type": "risk" if risks["unpaid_amount"] >= 500 else "warning",
            "title": "账务提醒：存在待处理挂账或退款",
            "detail": f"当前全店仍有{'、'.join(parts)}，建议去「账务」页及时核对催收或调平，避免坏账和客诉。",
        })
        actions.append({
            "priority": "high" if risks["unpaid_amount"] >= 500 else "medium",
            "category": "财务风控",
            "title": "今日核清未结挂账与多收押金",
            "detail": f"请安排前台打开「账务」页逐笔核对{'、'.join(parts)}，在住客及时补收房费押金，已离店未结单尽快联系结算。",
            "expected_impact": "回笼现金流，避免隔月对账遗漏造成呆账。",
        })

    if risks["total_booked"] >= 3 and (risks["cancel_rate_pct"] >= 20 or risks["no_show_count"] >= 2):
        highlights.append({
            "type": "warning",
            "title": f"退改/爽约偏高（取消 {risks['cancelled_count']} 单 / 未到店 {risks['no_show_count']} 单）",
            "detail": f"本期预订取消率 {risks['cancel_rate_pct']}%，旺季临时取消或未到店会直接造成房间空置损失。",
        })
        actions.append({
            "priority": "medium",
            "category": "渠道优化",
            "title": "高峰日期加强到店确认与预付担保",
            "detail": "对于满房率高于 80% 的日期，建议对未预付订单在当天 16:00 前电话确认到店时间，并在 OTA 后台收紧免费取消截止时间。",
            "expected_impact": "把临期爽约的空房提前释放出来二次售卖。",
        })

    if risks["maintenance_rooms"] > 0:
        est_loss = money(risks["maintenance_rooms"] * max(revpar, b30["revpar"]))
        highlights.append({
            "type": "risk" if risks["maintenance_pct"] >= 10 else "warning",
            "title": f"当前有 {risks['maintenance_rooms']} 间维修房停售（占总房量 {risks['maintenance_pct']}%）",
            "detail": f"按本店单房产出估算，每停售一天约少赚 {_fmt_money(est_loss)}，建议尽快检修恢复可售。",
        })

    # 兜底确保至少有 2 条亮点/发现和 3 条建议
    if not highlights:
        highlights.append({
            "type": "positive",
            "title": "各项核心指标运行平稳",
            "detail": f"入住率 {occ}%、均价 {_fmt_money(adr)}、RevPAR {_fmt_money(revpar)} 均无明显异常波动。",
        })

    if len(actions) < 3 and occ >= 50 and occ < 85:
        actions.append({
            "priority": "medium",
            "category": "复购留存",
            "title": "稳住口碑评分，提升复购与自然流量",
            "detail": f"当前平均连住 {stay['avg_los'] or 1:.1f} 晚、老客复购率 {stay['repeat_guest_rate_pct']}%。退房时主动提醒满意客人留好评（尤其美团/携程），既能提升免费排名也能带动复购。",
            "expected_impact": "免费获取更多平台自然曝光，降低推广和降价压力。",
        })

    if ctx["is_single_day"] and len(actions) < 3:
        actions.append({
            "priority": "low",
            "category": "经营复盘",
            "title": "每周固定复盘一次「近 7 天」数据",
            "detail": "单日波动容易受天气或散客偶然影响，建议每周一查看「近 7 天」和「近 30 天」解读，按周微调周末价和平日价最稳妥。",
            "expected_impact": "形成稳定的收益管理节奏，避免频繁瞎调价。",
        })

    prio_rank = {"high": 0, "medium": 1, "low": 2}
    actions_sorted = sorted(actions, key=lambda a: prio_rank.get(a.get("priority", "medium"), 1))[:3]

    # 精选最多 3 条最关键发现：优先保 1 条最紧迫风险/提醒 + 1 条亮点，再补最靠前的条目
    picked_highlights: list[dict[str, str]] = []
    for want in ("risk", "positive", "warning"):
        for h in highlights:
            if h["type"] == want and h not in picked_highlights:
                picked_highlights.append(h)
                break
    for h in highlights:
        if len(picked_highlights) >= 3:
            break
        if h not in picked_highlights:
            picked_highlights.append(h)

    report = {
        "health": health,
        "health_label": health_label,
        "headline": headline,
        "summary": summary,
        "kpi_explainers": kpi_explainers,
        "highlights": picked_highlights[:3],
        "actions": actions_sorted,
    }
    report["copy_text"] = _format_copy_text(snapshot, report, "rule")
    return report


_SYSTEM_PROMPT = """你是一位实战派酒店经营顾问，面向手机看报表的酒店老板输出「一图看懂」级极简解读。要求短平快、零废话，让老板 10 秒看完就能马上安排行动。

严格遵守以下规则：
1. 只用输入 JSON 里的真实数字，严禁编造任何未提供的数字。
2. 极度克制字数！每条只说最关键的一件事和核心数字，不重复背景、不写套话、不啰嗦。
3. 行动建议直给可落地动作（点出具体房型、渠道、调价区间或操作），只保留最值钱的 3 条。
4. 只输出一个合法 JSON 对象，不要附加任何解释文字，结构必须严格满足：
{
  "health": "good" | "warn" | "risk",
  "health_label": "经营良好" | "有提升空间" | "需重点关注",
  "headline": "不超过 26 字的一句话核心结论（直指最关键好坏与矛盾）",
  "summary": "1 句极简总评（不超过 45 字，补充与上期或近 30 天对比）",
  "kpi_explainers": [
    {
      "key": "occupancy",
      "status": "good" | "warn" | "risk" | "neutral",
      "plain_meaning": "大白话释义（14字内）",
      "diagnosis": "一句话数据判断（24字内）"
    },
    { "key": "adr", "status": "...", "plain_meaning": "...", "diagnosis": "..." },
    { "key": "revpar", "status": "...", "plain_meaning": "...", "diagnosis": "..." },
    { "key": "revenue", "status": "...", "plain_meaning": "...", "diagnosis": "..." }
  ],
  "highlights": [
    { "type": "positive" | "warning" | "risk", "title": "短标题（14字内）", "detail": "核心数字与结论（32字内）" }
  ],
  "actions": [
    {
      "priority": "high" | "medium" | "low",
      "category": "定价调价" | "渠道优化" | "房型运营" | "淡日促单" | "财务风控" | "复购留存",
      "title": "短动作标题（14字内）",
      "detail": "具体给谁做什么/调多少（38字内）",
      "expected_impact": "一句话预期效果（18字内）"
    }
  ]
}
highlights 严格输出 2-3 条（精选 1 亮点 + 1-2 最要紧问题），actions 严格输出 3 条（按 priority 从高到低排序）。"""


def _extract_json_object(raw: str) -> dict[str, Any]:
    text = (raw or "").strip()
    if not text:
        raise ValueError("模型返回为空")
    # 兼容模型把 JSON 包裹在 ```json ... ``` 中的情况
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.S)
    if fence:
        text = fence.group(1)
    else:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1 and end > start:
            text = text[start:end + 1]
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("模型返回的不是 JSON 对象")
    return data


def _merge_and_validate_ai_report(
    ai_raw: dict[str, Any], snapshot: dict[str, Any], rule_report: dict[str, Any]
) -> dict[str, Any]:
    """校验 AI 返回字段并强制锁定指标展示值来自后端真实快照（零数字幻觉）。"""
    health = ai_raw.get("health")
    if health not in ("good", "warn", "risk"):
        health = rule_report["health"]
    default_labels = {"good": "经营良好", "warn": "有提升空间", "risk": "需重点关注", "empty": "暂无有效数据"}
    health_label = str(ai_raw.get("health_label") or "").strip() or default_labels.get(health, "有提升空间")
    if len(health_label) > 12:
        health_label = default_labels.get(health, "有提升空间")

    headline = str(ai_raw.get("headline") or "").strip()
    summary = str(ai_raw.get("summary") or "").strip()
    if not headline or not summary:
        raise ValueError("模型返回缺少核心结论或总评")

    # 锁定 4 个 KPI 的 label 与 value_text 严格来自真实快照
    rule_kpis = {k["key"]: k for k in rule_report["kpi_explainers"]}
    ai_kpis_raw = ai_raw.get("kpi_explainers")
    ai_kpi_map: dict[str, dict[str, Any]] = {}
    if isinstance(ai_kpis_raw, list):
        for item in ai_kpis_raw:
            if isinstance(item, dict) and item.get("key") in rule_kpis:
                ai_kpi_map[item["key"]] = item

    kpi_explainers = []
    for key in ("occupancy", "adr", "revpar", "revenue"):
        base = dict(rule_kpis[key])
        ai_item = ai_kpi_map.get(key)
        if ai_item:
            st = ai_item.get("status")
            if st in ("good", "warn", "risk", "neutral"):
                base["status"] = st
            pm = str(ai_item.get("plain_meaning") or "").strip()
            dg = str(ai_item.get("diagnosis") or "").strip()
            if pm:
                base["plain_meaning"] = pm[:80]
            if dg:
                base["diagnosis"] = dg[:160]
        kpi_explainers.append(base)

    highlights: list[dict[str, str]] = []
    if isinstance(ai_raw.get("highlights"), list):
        for item in ai_raw["highlights"][:3]:
            if not isinstance(item, dict):
                continue
            t = str(item.get("title") or "").strip()
            d = str(item.get("detail") or "").strip()
            if not t or not d:
                continue
            tp = item.get("type") if item.get("type") in ("positive", "warning", "risk") else "warning"
            highlights.append({"type": tp, "title": t[:32], "detail": d[:80]})
    if not highlights:
        highlights = rule_report["highlights"]

    actions: list[dict[str, str]] = []
    if isinstance(ai_raw.get("actions"), list):
        for item in ai_raw["actions"][:3]:
            if not isinstance(item, dict):
                continue
            t = str(item.get("title") or "").strip()
            d = str(item.get("detail") or "").strip()
            if not t or not d:
                continue
            prio = item.get("priority") if item.get("priority") in ("high", "medium", "low") else "medium"
            cat = str(item.get("category") or "经营建议").strip()[:12]
            imp = str(item.get("expected_impact") or "").strip()[:50]
            actions.append({
                "priority": prio,
                "category": cat,
                "title": t[:32],
                "detail": d[:100],
                "expected_impact": imp,
            })
    if not actions:
        actions = rule_report["actions"]
    prio_rank = {"high": 0, "medium": 1, "low": 2}
    actions.sort(key=lambda a: prio_rank.get(a.get("priority", "medium"), 1))

    merged = {
        "health": health,
        "health_label": health_label,
        "headline": headline[:60],
        "summary": summary[:120],
        "kpi_explainers": kpi_explainers,
        "highlights": highlights[:3],
        "actions": actions[:3],
    }
    merged["copy_text"] = _format_copy_text(snapshot, merged, "ai")
    return merged


def _build_llm_user_payload(snapshot: dict[str, Any], rule_report: dict[str, Any]) -> dict[str, Any]:
    """构造严格脱敏（零 PII）的大模型输入包。"""
    return {
        "hotel": {
            "city": snapshot["context"]["city"],
            "total_rooms": snapshot["context"]["total_rooms"],
            "period": f"{snapshot['context']['from_date']} 至 {snapshot['context']['to_date']}",
            "days": snapshot["context"]["days"],
            "is_single_day": snapshot["context"]["is_single_day"],
        },
        "current": snapshot["current"],
        "vs_previous": snapshot["vs_previous"],
        "baseline_7d": snapshot["baseline_7d"],
        "baseline_30d": snapshot["baseline_30d"],
        "avg_discount_rate_pct": snapshot["avg_discount_rate"],
        "room_types": [
            {
                "name": t["name"],
                "rooms": t["rooms"],
                "base_price": t["base_price"],
                "occupancy": t["occupancy"],
                "adr": t["adr"],
                "revenue": t["revenue"],
                "discount_rate_pct": t["discount_rate"],
            }
            for t in snapshot["room_types"]
        ],
        "channels": [
            {
                "name": c["name"],
                "is_ota": c["is_ota"],
                "nights_share_pct": c["nights_share_pct"],
                "revenue_share_pct": c["revenue_share_pct"],
                "adr": c["adr"],
                "revenue": c["revenue"],
            }
            for c in snapshot["channels"]
        ],
        "ota_share_pct": snapshot["ota_share_pct"],
        "stay_structure": snapshot["stay_structure"],
        "week_pattern": snapshot["week_pattern"],
        "risks": snapshot["risks"],
        "rule_baseline_diagnosis": {
            "health": rule_report["health"],
            "headline": rule_report["headline"],
            "highlights": [h["title"] for h in rule_report["highlights"]],
        },
    }


def _call_llm(snapshot: dict[str, Any], rule_report: dict[str, Any]) -> dict[str, Any]:
    """调用 OpenAI 兼容 Chat Completions 接口，返回校验后的结构化报告。"""
    base_url = (config.LLM_BASE_URL or "").strip().rstrip("/")
    api_key = (config.LLM_API_KEY or "").strip()
    model = (config.LLM_MODEL or "").strip()
    endpoint = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"

    payload = _build_llm_user_payload(snapshot, rule_report)
    body = {
        "model": model,
        "temperature": 0.35,
        "messages": [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    "请基于以下脱敏经营统计数据，生成面向酒店老板的数据解读与经营指导 JSON：\n"
                    + json.dumps(payload, ensure_ascii=False)
                ),
            },
        ],
    }

    with httpx.Client(timeout=config.LLM_TIMEOUT_SECONDS) as client:
        resp = client.post(
            endpoint,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json=body,
        )
        resp.raise_for_status()
        data = resp.json()

    choices = data.get("choices") or []
    if not choices:
        raise ValueError("模型未返回 choices")
    content = (choices[0].get("message") or {}).get("content") or ""
    parsed = _extract_json_object(content)
    return _merge_and_validate_ai_report(parsed, snapshot, rule_report)


def _cache_get(key: tuple[int, str, str, str]) -> dict[str, Any] | None:
    now = time.time()
    with _CACHE_LOCK:
        entry = _AI_CACHE.get(key)
        if not entry:
            return None
        if now - entry["ts"] > _CACHE_TTL_SECONDS:
            _AI_CACHE.pop(key, None)
            return None
        return entry


def _cache_set(key: tuple[int, str, str, str], report: dict[str, Any], model: str) -> str:
    now = time.time()
    gen_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with _CACHE_LOCK:
        if len(_AI_CACHE) >= _CACHE_MAX_ITEMS and key not in _AI_CACHE:
            oldest_key = min(_AI_CACHE.items(), key=lambda kv: kv[1]["ts"])[0]
            _AI_CACHE.pop(oldest_key, None)
        _AI_CACHE[key] = {"report": report, "model": model, "generated_at": gen_at, "ts": now}
    return gen_at


def _check_and_record_rate_limit(hotel_id: int, frm: str, to: str, force: bool) -> str | None:
    """检查重生成冷却与每小时频控；超限时返回中文提示，否则记账并返回 None。"""
    now = time.time()
    with _RATE_LOCK:
        if force and config.LLM_REGEN_COOLDOWN_SECONDS > 0:
            rk = (hotel_id, frm, to)
            last = _REGEN_LAST_AT.get(rk, 0.0)
            remain = config.LLM_REGEN_COOLDOWN_SECONDS - (now - last)
            if remain > 0:
                return f"操作太频繁，请 {int(remain) + 1} 秒后再重新生成"

        cutoff = now - 3600.0
        times = [t for t in _HOTEL_CALL_TIMES.get(hotel_id, []) if t > cutoff]
        if len(times) >= config.LLM_RATE_LIMIT_PER_HOUR:
            _HOTEL_CALL_TIMES[hotel_id] = times
            return f"本小时 AI 解读调用已达上限（{config.LLM_RATE_LIMIT_PER_HOUR} 次），已为你保留内置规则诊断"

        times.append(now)
        _HOTEL_CALL_TIMES[hotel_id] = times
        if force:
            _REGEN_LAST_AT[(hotel_id, frm, to)] = now
    return None


def get_insight_snapshot_response(db: Session, hotel_id: int, frm: date, to: date) -> dict[str, Any]:
    """阶段一（秒开）：返回完整体检数据 + 规则初诊（若 AI 缓存命中则直接返回缓存 AI 报告）。"""
    snapshot = build_insight_snapshot(db, hotel_id, frm, to)
    llm_on = llm_configured()
    has_data = snapshot["context"]["has_data"]
    cache_key = (hotel_id, frm.isoformat(), to.isoformat(), snapshot["fingerprint"])

    if llm_on and has_data:
        cached = _cache_get(cache_key)
        if cached:
            return {
                "source": "ai",
                "cached": True,
                "llm_enabled": True,
                "can_enhance": False,
                "model": cached["model"],
                "generated_at": cached["generated_at"],
                "fallback_reason": None,
                "report": cached["report"],
                "snapshot": snapshot,
            }

    rule_report = build_rule_report(snapshot)
    return {
        "source": "rule",
        "cached": False,
        "llm_enabled": llm_on,
        "can_enhance": bool(llm_on and has_data),
        "model": None,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "fallback_reason": None,
        "report": rule_report,
        "snapshot": snapshot,
    }


def enhance_insight_response(
    db: Session, hotel_id: int, frm: date, to: date, force: bool = False
) -> dict[str, Any]:
    """阶段二（AI 增强 / 强制重生成）：缓存命中直接返回，否则调大模型并兜底降级规则报告。"""
    snapshot = build_insight_snapshot(db, hotel_id, frm, to)
    rule_report = build_rule_report(snapshot)
    llm_on = llm_configured()
    has_data = snapshot["context"]["has_data"]
    cache_key = (hotel_id, frm.isoformat(), to.isoformat(), snapshot["fingerprint"])

    if not has_data:
        return {
            "source": "rule",
            "cached": False,
            "llm_enabled": llm_on,
            "can_enhance": False,
            "model": None,
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "fallback_reason": "当前周期暂无有效订单数据，未发起 AI 分析",
            "report": rule_report,
            "snapshot": snapshot,
        }

    if not llm_on:
        return {
            "source": "rule",
            "cached": False,
            "llm_enabled": False,
            "can_enhance": False,
            "model": None,
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "fallback_reason": "未配置大模型环境变量（LLM_BASE_URL / LLM_API_KEY / LLM_MODEL），已展示内置规则诊断",
            "report": rule_report,
            "snapshot": snapshot,
        }

    if not force:
        cached = _cache_get(cache_key)
        if cached:
            return {
                "source": "ai",
                "cached": True,
                "llm_enabled": True,
                "can_enhance": False,
                "model": cached["model"],
                "generated_at": cached["generated_at"],
                "fallback_reason": None,
                "report": cached["report"],
                "snapshot": snapshot,
            }

    limit_msg = _check_and_record_rate_limit(hotel_id, frm.isoformat(), to.isoformat(), force=force)
    if limit_msg:
        # 频控命中时若存在缓存则优先保住缓存内容，否则优雅返回规则版并附原因
        cached = _cache_get(cache_key)
        if cached:
            return {
                "source": "ai",
                "cached": True,
                "llm_enabled": True,
                "can_enhance": False,
                "model": cached["model"],
                "generated_at": cached["generated_at"],
                "fallback_reason": limit_msg,
                "report": cached["report"],
                "snapshot": snapshot,
            }
        return {
            "source": "rule",
            "cached": False,
            "llm_enabled": True,
            "can_enhance": False,
            "model": None,
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "fallback_reason": limit_msg,
            "report": rule_report,
            "snapshot": snapshot,
        }

    try:
        ai_report = _call_llm(snapshot, rule_report)
        gen_at = _cache_set(cache_key, ai_report, config.LLM_MODEL)
        return {
            "source": "ai",
            "cached": False,
            "llm_enabled": True,
            "can_enhance": False,
            "model": config.LLM_MODEL,
            "generated_at": gen_at,
            "fallback_reason": None,
            "report": ai_report,
            "snapshot": snapshot,
        }
    except Exception as exc:
        logger.warning("AI 经营解读调用失败，自动降级为内置规则诊断: %s", type(exc).__name__)
        return {
            "source": "rule",
            "cached": False,
            "llm_enabled": True,
            "can_enhance": False,
            "model": None,
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "fallback_reason": "AI 服务响应超时或暂时不可用，已自动切换为内置规则解读",
            "report": rule_report,
            "snapshot": snapshot,
        }
