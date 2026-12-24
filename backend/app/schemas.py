"""Pydantic 请求/响应模型"""
import math
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, Field

_MAX_MONEY = 999_999_999.99


def _to_money(v: float) -> float:
    """入参金额规整到分（四舍五入 half-up）：禁止 NaN/Inf/越界，超过两位小数的入参按分落账。"""
    if not math.isfinite(v):
        raise ValueError("金额必须是有效数值")
    if abs(v) > _MAX_MONEY:
        raise ValueError("金额超出允许范围")
    try:
        return float(Decimal(str(v)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    except InvalidOperation as exc:
        raise ValueError("金额格式无效") from exc


# 金额入参类型：float 基型（旧前端传 int 自动兼容）+ 规整到分
Money = Annotated[float, AfterValidator(_to_money)]


# ---------- auth ----------
class LoginBody(BaseModel):
    # hotel_id 已废弃：登录一律按账号密码识别，员工默认主店（历史客户端/dev-login 传入会被忽略）
    hotel_id: int | None = None
    username: str
    password: str
    # 滑块验证码通过后的一次性票据（验证码关闭时可为空）
    captcha_token: str | None = None


class LoginResult(BaseModel):
    token: str
    refresh_token: str
    expires_in: int  # 访问令牌剩余秒数（前端据此提前静默续期）
    user: "UserInfo"
    hotel_name: str | None = None


class RefreshBody(BaseModel):
    refresh_token: str


class RefreshResult(BaseModel):
    token: str
    refresh_token: str
    expires_in: int


class CaptchaConfigResult(BaseModel):
    enabled: bool


class CaptchaResult(BaseModel):
    enabled: bool
    id: str | None = None
    bg: str | None = None
    piece: str | None = None
    y: int | None = None
    width: int | None = None
    height: int | None = None
    size: int | None = None
    escalated: bool = False


class CaptchaVerifyBody(BaseModel):
    id: str
    x: int
    duration_ms: int = Field(default=0, ge=0, le=60000)
    trail: list[tuple[int, int, int]] = Field(default_factory=list, max_length=200)


class CaptchaVerifyResult(BaseModel):
    ok: bool
    captcha_token: str


class UserInfo(BaseModel):
    id: int
    name: str
    username: str
    role: str
    role_label: str
    hotel_id: int | None = None
    hotel_name: str | None = None
    # 员工可访问的酒店 id 集合（主店在前）；platform_admin 为空列表（恒可访问全部）
    hotel_ids: list[int] = []


# ---------- hotels ----------
class HotelBody(BaseModel):
    name: str
    city: str = ""
    address: str = ""
    contact_name: str = ""


class HotelOut(HotelBody):
    id: int
    is_active: bool
    room_count: int = 0
    staff_count: int = 0
    status: str = "营业中"


class HotelPatch(BaseModel):
    """编辑酒店（仅平台管理员）：局部更新 null=不改；is_active 切营业中/筹备中"""
    name: str | None = None
    city: str | None = None
    address: str | None = None
    contact_name: str | None = None
    is_active: bool | None = None


# ---------- users ----------
class UserBody(BaseModel):
    name: str
    username: str
    password: str
    role: Literal["admin", "receptionist", "housekeeper"]
    hotel_id: int | None = None  # 主店（未传时取 hotel_ids 第一个）
    # 绑定酒店集合（可多店；第一个 = 主店）。缺省时按单店语义 = [hotel_id]
    hotel_ids: list[int] | None = None


class UserPatch(BaseModel):
    name: str | None = None
    role: Literal["admin", "receptionist", "housekeeper"] | None = None
    is_active: bool | None = None
    hotel_ids: list[int] | None = None  # 传了则整体替换绑定集合（第一个 = 主店）


class HotelBrief(BaseModel):
    """员工绑定集合里的酒店摘要（员工列表「所属酒店」列展示）"""
    id: int
    name: str


class UserOut(BaseModel):
    id: int
    name: str
    username: str
    role: str
    role_label: str
    hotel_id: int | None
    hotel_name: str | None = None
    hotels: list[HotelBrief] = []  # 绑定集合（主店在前）；platform_admin 为空
    is_active: bool
    last_login_at: datetime | None = None


# ---------- channels ----------
class ChannelBody(BaseModel):
    name: str
    color: str = "#0071E3"
    sort_order: int | None = None


class ChannelPatch(BaseModel):
    name: str | None = None
    color: str | None = None
    sort_order: int | None = None
    is_active: bool | None = None


class ChannelOut(ChannelBody):
    id: int
    sort_order: int
    is_active: bool


# ---------- 收款方式 ----------
class PayMethodBody(BaseModel):
    name: str
    remark: str = ""
    sort_order: int | None = None


class PayMethodPatch(BaseModel):
    name: str | None = None
    remark: str | None = None
    sort_order: int | None = None
    is_active: bool | None = None


class PayMethodOut(PayMethodBody):
    id: int
    code: str  # 稳定标识（payments.method 存它）；默认项 cash/wechat/alipay/card，自定义 pm_ 前缀
    sort_order: int
    is_active: bool


# ---------- room types ----------
class HourlyRateBody(BaseModel):
    """房型钟点价档位：hours=时长（1–12 整小时），price=该时长的整单总价（如 2 小时/¥80）"""
    hours: int
    price: Money


class HourlyRateOut(HourlyRateBody):
    id: int


class RoomTypeBody(BaseModel):
    name: str
    base_price: Money
    hourly_price: Money = 0  # 兼容保留（存量前端/测试 gradual 退役）；业务口径一律走 hourly_rates 档位
    hourly_rates: list[HourlyRateBody] = []  # 钟点价档位；空列表 = 不支持钟点房
    capacity: int = 2
    description: str = ""


class RoomTypeOut(RoomTypeBody):
    id: int
    room_count: int = 0
    hourly_rates: list[HourlyRateOut] = []


# ---------- rooms ----------
class RoomBody(BaseModel):
    room_number: str
    floor: int = 1
    room_type_id: int
    notes: str = ""


class RoomPatch(BaseModel):
    status: Literal["vacant_clean", "vacant_dirty", "occupied", "maintenance"] | None = None
    room_number: str | None = None
    floor: int | None = None
    room_type_id: int | None = None
    notes: str | None = None


class RoomOut(BaseModel):
    id: int
    room_number: str
    floor: int
    status: str
    notes: str
    room_type_id: int
    room_type_name: str
    base_price: float


# ---------- reservations ----------
class ReservationBody(BaseModel):
    guest_name: str
    guest_phone: str = ""
    guest_id_number: str = ""
    check_in: date
    check_out: date | None = None    # 钟点房可省略（后端固定按入住当日占整日）
    room_type_id: int | None = None
    room_id: int | None = None        # 房态盘直接预订：锁定房号
    channel_id: int | None = None
    rate: Money | None = None
    # 整单房费总价（选填）：传入时房费账目直接按原值落账（避免钟点 3h ¥78.40 等除不尽场景先除后乘丢 1 分），
    # reservations.rate 自动按 total_amount ÷ 单位数 折算用于单价展示
    total_amount: Money | None = None
    stay_type: Literal["normal", "hourly"] = "normal"
    hours: int = 0                    # 钟点房：入住时长（小时）
    notes: str = ""
    status: Literal["pending", "confirmed"] = "confirmed"
    # 预收款（选填）：创建时同步收押金/订金/预付款，直接写一笔 Payment（amount<=0 视为未填）
    deposit_amount: Money | None = None
    deposit_method: str = "cash"       # 收款方式 code；写入时按本店 payment_methods 校验
    deposit_remark: str = ""           # 款项备注（同 PaymentBody.remark 口径，≤120 字）


class ReservationPatch(BaseModel):
    """编辑预订：换房 / 改期 / 房价 / 客人姓名手机号（同步客户档案）/ 来源 / 备注。

    字段为 None 表示不修改（口径同 RegistrationBody）。"""
    room_id: int | None = None
    check_in: date | None = None
    check_out: date | None = None
    rate: Money | None = None        # 房价单价（前端按整单总额折算）
    total_amount: Money | None = None  # 整单房费总价（传入时直接按原值重算首条房费，避免除不尽丢分）
    guest_name: str | None = None
    guest_phone: str | None = None
    channel_id: int | None = None
    notes: str | None = None


class RegistrationBody(BaseModel):
    """在住登记信息更正（姓名 / 手机号 / 天数 / 房价 / 来源 / 备注）。

    字段为 None 表示不修改；房价或天数改动会按新口径重算首条房费账目。"""
    guest_name: str | None = None
    guest_phone: str | None = None
    nights: int | None = None         # 普通房：改入住天数（离店日 = 入住日 + 天数）
    rate: Money | None = None
    total_amount: Money | None = None  # 整单房费总价（传入时直接按原值重算首条房费，避免除不尽丢分）
    channel_id: int | None = None
    notes: str | None = None


class PaidTotalBody(BaseModel):
    """更正实收：把该预订的已收款合计调整到目标整单总额。

    amount > 当前已收 → 补一笔收款（使用 method）；amount < 当前已收 → 从最新一笔起冲减。
    """
    amount: Money
    method: str = "cash"  # 收款方式 code；写入时按本店 payment_methods 校验


class ExtendBody(BaseModel):
    """延住：普通预订按晚数延长，钟点预订按小时延长"""
    nights: int = 1
    hours: int = 0
    rate: Money | None = None         # 应收单价（默认取预订当前 rate）
    total_amount: Money | None = None  # 延住整单总价（传入时直接按原值落账，避免除不尽丢分）


class MergeChainBody(BaseModel):
    """存量连住手动合并：把同一客人同房首尾相接的多笔并成一笔普通多晚订单。

    保留最早那笔（订单号不变），其余各笔的房费 / 收款 / 操作日志迁到存活单后删除。"""
    ids: list[int]


class CheckInBody(BaseModel):
    room_id: int
    amount_received: Money = 0
    payment_method: str = "cash"  # 收款方式 code；写入时按本店 payment_methods 校验


class CheckOutBody(BaseModel):
    force: bool = False
    payments: list["PaymentBody"] = []


class PaymentBody(BaseModel):
    method: str  # 收款方式 code；写入时按本店 payment_methods 校验
    amount: Money
    remark: str = ""  # 收款备注（选填；＋收款弹层录入，超 120 字 400）


class FolioItemBody(BaseModel):
    category: Literal["room_charge", "other"] = "other"
    description: str
    amount: Money


class ReservationOut(BaseModel):
    id: int
    code: str
    guest_id: int
    guest_name: str
    guest_phone: str
    vip_level: str
    room_type_id: int
    room_type_name: str
    room_id: int | None
    room_number: str | None
    # 房间当前房态（已离店预订据此决定是否提供「转为净房」）
    room_status: str | None = None
    check_in: date
    check_out: date
    # 实际离店日（提前退房时早于 check_out，供日历截断与「实住」展示）
    actual_check_out: date | None = None
    nights: int
    status: str
    channel_id: int | None
    channel_name: str | None
    channel_color: str | None
    rate: float
    stay_type: str
    hours: int
    notes: str
    balance_due: float
    # 多收应退款（max(0, 已收 - 应收)）：超付场景单独暴露，避免被 balance_due 归零吞掉
    refund_due: float = 0
    # 已收合计（Σ payments）：预订阶段提前收款（押金/预付款）后列表/徽章据此展示，取代前端推算
    paid_total: float = 0
    # 房费合计（Σ category='room_charge' 账目）：连住合并/分段计价后 ≠ rate × nights，
    # 前端所有「房费」展示与「房价总额」初值一律取它，不要用单价乘晚数推算
    room_charge_total: float = 0
    # 仅创建响应的提示位：本次开单被并入已有连住订单（未新建订单）
    merged: bool = False
    # OTA 同步写入的外部渠道单号（「单号#间序号」），手工开单为 None
    external_ref: str | None = None
    operator_name: str | None
    created_at: datetime


# ---------- OTA 同步（美团插件） ----------
class OtaOrderBody(BaseModel):
    """渠道新订单：按 external_ref 幂等，多间单逐间排房（间序号 #1..#n）"""
    channel_id: int
    external_ref: str                 # 渠道订单号（不含 #）
    guest_name: str
    guest_phone: str = ""
    room_type_id: int
    room_count: int = 1
    check_in: date
    check_out: date | None = None
    stay_type: Literal["normal", "hourly"] = "normal"
    hours: int = 0
    settle_total: Money               # 整单结算价合计（元），按间均摊、再按晚/小时折单价
    remark: str = ""


class OtaCancelBody(BaseModel):
    channel_id: int
    external_ref: str


class OtaModifyBody(BaseModel):
    """渠道改签：按新的住期 / 房型 / 间数 / 结算价原地更新已登记的预订。

    new_external_ref：改签生成了新单号时填新单号，预订改挂到新单号；同单号改期留空"""
    channel_id: int
    external_ref: str                 # 当前登记在 PMS 的渠道单号
    new_external_ref: str = ""
    room_type_id: int
    room_count: int = 1
    check_in: date
    check_out: date | None = None
    stay_type: Literal["normal", "hourly"] = "normal"
    hours: int = 0
    settle_total: Money


class OtaGuestBody(BaseModel):
    """更正渠道订单的客人姓名：建单时渠道只给了打码名（刘*），之后读到全名再补"""
    channel_id: int
    external_ref: str
    guest_name: str


class OtaAlertBody(BaseModel):
    """插件侧上报的提醒（房型未映射 / 解析或写入异常）"""
    channel_id: int
    external_ref: str = ""
    kind: Literal["unmapped", "sync_error"]
    title: str
    detail: str = ""


# ---------- guests ----------
class GuestBody(BaseModel):
    name: str
    phone: str = ""
    id_number: str = ""
    vip_level: str = ""
    notes: str = ""


class GuestOut(GuestBody):
    id: int
    stay_count: int = 0
    total_spend: float = 0
    last_stay: str | None = None


class GuestDetail(GuestOut):
    history: list[dict] = []


class GuestUpdateBody(BaseModel):
    """编辑客户档案：字段为 null 表示不改。"""
    name: str | None = None
    phone: str | None = None
    id_number: str | None = None
    notes: str | None = None


# ---------- reports ----------
class RangeQuery(BaseModel):
    from_date: date
    to_date: date


class SummaryOut(BaseModel):
    occupancy: float
    adr: float
    revpar: float
    revenue_total: float
    revenue_room: float
    revenue_other: float
    sold_nights: float = 0
    days: int
    rooms: int


class DayOut(BaseModel):
    date: date
    occupancy: float
    revenue: float
    revenue_room: float
    revenue_other: float
    arrivals: int
    departures: int
    operations: list[dict]


LoginResult.model_rebuild()
CheckOutBody.model_rebuild()
