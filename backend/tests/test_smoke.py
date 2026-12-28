"""冒烟测试：登录 / 建订 / 冲突 / 入住 / 退房 / 设净全链路"""
import os
import tempfile

# 测试库默认走临时 SQLite 文件；shell 里 export DB_ENGINE=mysql + DB_* 可让全套冒烟直打 MySQL
# （跑前需先 drop/create 独立 *_test 空库——测试假定空库起步，重跑会撞种子幂等）
os.environ.setdefault("DB_ENGINE", "sqlite")
os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "test-pms.db")
# 冒烟测试默认不要求滑块验证码（验证码专项用例里用 captcha.set_enabled 单独开关）
os.environ["CAPTCHA"] = "off"

from fastapi.testclient import TestClient  # noqa: E402

from app.db import Base, SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Hotel  # noqa: E402
from app.routers.payment_methods import ensure_default_methods  # noqa: E402
from app.seed import backfill_hourly_tiers, ensure_seed  # noqa: E402

Base.metadata.create_all(bind=engine)
_seed_db = SessionLocal()
ensure_seed(_seed_db)
backfill_hourly_tiers(_seed_db)  # 与 main.lifespan 对齐：存量单值钟点价 → 多档位（幂等）
# 与 main.lifespan 对齐：每家酒店补种默认收款方式（测试不走 lifespan）
for _h in _seed_db.query(Hotel).all():
    ensure_default_methods(_seed_db, _h.id)
_seed_db.commit()
_seed_db.close()

client = TestClient(app)


def _login(username="zhouqi"):
    """账号密码直登（不再传 hotel_id：登录页免选店，员工默认主店）"""
    r = client.post("/api/auth/login", json={"username": username, "password": "123456"})
    assert r.status_code == 200, r.text
    return r.json()


def _headers(token):
    return {"Authorization": f"Bearer {token}"}


def test_login_hotel_staff_and_platform_admin():
    # 员工：不选酒店直接登录（免选店直登）→ 200，默认主店
    r = client.post("/api/auth/login", json={"username": "zhouqi", "password": "123456"})
    assert r.status_code == 200
    assert r.json()["user"]["hotel_name"].endswith("西湖店")
    assert r.json()["user"]["hotel_ids"] == [1]
    # 员工：传了 hotel_id（含错值）也被忽略（历史客户端/dev-login 兼容）→ 200
    r = client.post("/api/auth/login", json={"username": "zhouqi", "password": "123456", "hotel_id": 999})
    assert r.status_code == 200
    assert r.json()["user"]["hotel_name"].endswith("西湖店")
    # 超级管理员：角色与文案（登录页无独立管理员入口，同一个表单进）
    r = client.post("/api/auth/login", json={"username": "admin", "password": "123456"})
    assert r.status_code == 200
    admin = r.json()
    assert admin["user"]["role"] == "platform_admin"
    assert admin["user"]["role_label"] == "超级管理员"
    assert admin["user"]["hotel_ids"] == []
    # 超级管理员看全部酒店；员工只看绑定集合
    r = client.get("/api/hotels", headers=_headers(admin["token"]))
    assert r.status_code == 200
    assert len(r.json()) >= 3
    tok = _headers(_login("zhouqi")["token"])
    r = client.get("/api/hotels", headers=tok)
    assert r.status_code == 200
    assert [h["id"] for h in r.json()] == [1]


def test_board_contains_seed_blocks():
    tok = _login("zhouqi")["token"]
    r = client.get("/api/rooms/board?days=14", headers=_headers(tok))
    assert r.status_code == 200
    data = r.json()
    assert len(data["day_list"]) == 14
    assert len(data["groups"]) >= 4
    all_blocks = [b for g in data["groups"] for rm in g["rooms"] for b in rm["blocks"]]
    assert len(all_blocks) >= 20
    li = next(b for b in all_blocks if b["guest_name"] == "李强")
    assert li["channel_name"] == "美团"
    assert li["col_start"] == 0


def test_create_direct_booking_and_conflict():
    tok = _login("zhouqi")["token"]
    h = _headers(tok)
    r = client.get("/api/rooms", headers=h)
    room_204 = next(x for x in r.json() if x["room_number"] == "204")
    from datetime import date, timedelta
    cin = (date.today() + timedelta(days=20)).isoformat()
    cout = (date.today() + timedelta(days=22)).isoformat()
    r = client.post("/api/reservations", headers=h, json={
        "guest_name": "测试客", "check_in": cin, "check_out": cout,
        "room_id": room_204["id"], "notes": "直接预订",
    })
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["room_number"] == "204"
    assert res["status"] == "confirmed"
    # 同房同时段再订 → 冲突
    r2 = client.post("/api/reservations", headers=h, json={
        "guest_name": "测试客2", "check_in": cin, "check_out": cout,
        "room_id": room_204["id"],
    })
    assert r2.status_code == 409
    # 拖动改期（改入住日 +1）
    r3 = client.patch(f"/api/reservations/{res['id']}", headers=h,
                      json={"check_in": (date.today() + timedelta(days=21)).isoformat(),
                            "check_out": (date.today() + timedelta(days=23)).isoformat()})
    assert r3.status_code == 200
    assert r3.json()["check_in"] == (date.today() + timedelta(days=21)).isoformat()


def test_checkin_checkout_flow():
    tok = _login("zhouqi")["token"]
    h = _headers(tok)
    from datetime import date, timedelta
    rooms = client.get("/api/rooms", headers=h).json()
    room_403 = next(x for x in rooms if x["room_number"] == "403")
    assert room_403["status"] == "vacant_dirty"
    cin = date.today().isoformat()
    cout = (date.today() + timedelta(days=1)).isoformat()
    r = client.post("/api/reservations", headers=h, json={
        "guest_name": "入住测试客", "check_in": cin, "check_out": cout,
        "room_id": room_403["id"], "status": "confirmed",
    })
    assert r.status_code == 200
    rid = r.json()["id"]
    # 业务放宽：脏房可直接入住（不再强制空净）
    r = client.post(f"/api/reservations/{rid}/check-in", headers=h,
                    json={"room_id": room_403["id"], "amount_received": 500, "payment_method": "wechat"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "checked_in"
    # 加收杂费 → 产生未结清
    r = client.post(f"/api/reservations/{rid}/folio-items", headers=h,
                    json={"category": "other", "description": "迷你吧", "amount": 58})
    assert r.status_code == 200
    # 退房：未结清 → 409；强制 → 成功且房态转空脏
    r = client.post(f"/api/reservations/{rid}/check-out", headers=h, json={"force": False, "payments": []})
    assert r.status_code == 409
    r = client.post(f"/api/reservations/{rid}/check-out", headers=h,
                    json={"force": True, "payments": [{"method": "cash", "amount": 58}]})
    assert r.status_code == 200
    assert r.json()["status"] == "checked_out"
    rooms = client.get("/api/rooms", headers=h).json()
    assert next(x for x in rooms if x["room_number"] == "403")["status"] == "vacant_dirty"
    # 详情接口带出房态（前端据此显示「转为净房」）
    detail = client.get(f"/api/reservations/{rid}", headers=h).json()
    assert detail["room_status"] == "vacant_dirty"
    # 日历一键设净：房态转空净
    r = client.patch(f"/api/rooms/{room_403['id']}", headers=h, json={"status": "vacant_clean"})
    assert r.status_code == 200
    rooms = client.get("/api/rooms", headers=h).json()
    assert next(x for x in rooms if x["room_number"] == "403")["status"] == "vacant_clean"
    # 已退房预订的房态同步为净房（「转为净房」按钮随之隐藏）
    detail = client.get(f"/api/reservations/{rid}", headers=h).json()
    assert detail["room_status"] == "vacant_clean"
    # 操作日志应有记录
    day = client.get(f"/api/reports/day?day={date.today().isoformat()}", headers=h).json()
    actions = [o["action"] for o in day["operations"]]
    assert "check_in" in actions and "check_out" in actions
    assert all(o["operator"] for o in day["operations"])


def test_multi_hotel_isolation():
    admin = _login("admin")
    h = _headers(admin["token"])
    hotels = client.get("/api/hotels", headers=h).json()
    west = next(x for x in hotels if "西湖店" in x["name"])
    mogan = next(x for x in hotels if "莫干山店" in x["name"])
    # 西湖店有在住，莫干山店无
    w_rooms = client.get(f"/api/rooms?hotel_id={west['id']}", headers=h).json()
    m_rooms = client.get(f"/api/rooms?hotel_id={mogan['id']}", headers=h).json()
    assert any(x["status"] == "occupied" for x in w_rooms)
    assert all(x["status"] == "vacant_clean" for x in m_rooms)
    # 员工只能看本店：周琪显式传未绑定酒店 hotel_id=莫干山 → 403 拒绝（不再静默回落防错写），不传则返回本店
    tok = _login("zhouqi")["token"]
    hh = _headers(tok)
    r_deny = client.get(f"/api/rooms?hotel_id={mogan['id']}", headers=hh)
    assert r_deny.status_code == 403
    w2 = client.get("/api/rooms", headers=hh).json()
    assert any(x["status"] == "occupied" for x in w2)


def test_channel_config_and_reports():
    from datetime import date
    from app.routers.auth import _login_attempts
    _login_attempts.clear()
    h_staff = _headers(_login("zhouqi")["token"])
    h = _headers(_login("wanglin")["token"])  # 渠道写操作限管理员
    chs = client.get("/api/channels", headers=h_staff).json()
    assert len(chs) == 6
    meituan = next(c for c in chs if c["name"] == "美团")
    assert meituan["color"] == "#F7B500"
    assert client.patch(f"/api/channels/{meituan['id']}", headers=h_staff,
                        json={"color": "#FFAA00", "sort_order": 1}).status_code == 403
    r = client.patch(f"/api/channels/{meituan['id']}", headers=h,
                     json={"color": "#FFAA00", "sort_order": 1})
    assert r.status_code == 200
    assert r.json()["color"] == "#FFAA00"
    frm = date.today().isoformat()
    s = client.get(f"/api/reports/summary?from_date={frm}&to_date={frm}", headers=h_staff).json()
    assert s["revenue_total"] > 0
    t = client.get(f"/api/reports/trends?from_date={frm}&to_date={frm}", headers=h_staff).json()
    assert len(t) == 1


def test_board_direct_booking_checkin_flow():
    """回归：房态盘直接预订 → 选房接口可见锁定房 → 入住 → 退房全链路"""
    from app.routers.auth import _login_attempts
    _login_attempts.clear()  # 测试共用 client IP，避免触发每分钟 10 次的登录限流
    from datetime import date, timedelta
    tok = _login("zhouqi")["token"]
    h = _headers(tok)
    rooms = client.get("/api/rooms", headers=h).json()
    room = next(x for x in rooms if x["status"] == "vacant_clean")
    cin = date.today().isoformat()
    cout = (date.today() + timedelta(days=1)).isoformat()
    # 房态盘直接预订（锁定房号，1 晚）
    r = client.post("/api/reservations", headers=h, json={
        "guest_name": "房态盘客", "check_in": cin, "check_out": cout,
        "room_id": room["id"], "notes": "直接预订",
    })
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["room_number"] == room["room_number"]
    assert res["balance_due"] > 0  # 房费预入账，余额为正
    # 详情接口（房态盘详情弹层依赖 GET 单条）
    r = client.get(f"/api/reservations/{res['id']}", headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["code"] == res["code"]
    # 选房接口默认排除被本预订占用的房；带 exclude_res_id 后锁定房可见且只返回空净
    base = f"/api/rooms/available?room_type_id={room['room_type_id']}&check_in={cin}&check_out={cout}"
    av = client.get(base, headers=h).json()
    assert room["id"] not in {x["id"] for x in av}
    av2 = client.get(f"{base}&exclude_res_id={res['id']}", headers=h).json()
    ids2 = {x["id"] for x in av2}
    assert room["id"] in ids2
    assert all(x["status"] == "vacant_clean" for x in av2)
    # 放宽参数：include_dirty 带入空脏房（如 303）；预离店（check_out=今天）的占房也会出现
    av3 = client.get(f"{base}&exclude_res_id={res['id']}&include_dirty=1", headers=h).json()
    assert {x["id"] for x in av3} >= ids2
    assert any(x["status"] == "vacant_dirty" for x in av3)
    assert all(x["status"] in ("vacant_clean", "vacant_dirty", "occupied") for x in av3)
    # 锁定房办理入住 → 退房
    r = client.post(f"/api/reservations/{res['id']}/check-in", headers=h,
                    json={"room_id": room["id"], "amount_received": 0})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "checked_in"
    r = client.post(f"/api/reservations/{res['id']}/check-out", headers=h,
                    json={"force": False,
                          "payments": [{"method": "wechat", "amount": res["balance_due"]}]})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "checked_out"
    assert r.json()["balance_due"] == 0


def test_hourly_booking_flow():
    """钟点房全链路：建单→账目→详情→入住→退房；冲突与校验"""
    from datetime import date, timedelta
    tok = _login("zhouqi")["token"]
    h = _headers(tok)
    types = {t["name"]: t for t in client.get("/api/room-types", headers=h).json()}
    rooms = client.get("/api/rooms", headers=h).json()
    # 入住要过「入住日当天」门槛：钟点房用今天，从可售接口挑空房（放宽到脏房/前客未退）
    cin = date.today().isoformat()
    cout = (date.today() + timedelta(days=1)).isoformat()

    def pick(type_name):
        t = types[type_name]
        av = client.get(
            f"/api/rooms/available?room_type_id={t['id']}&check_in={cin}&check_out={cout}"
            f"&include_dirty=1&allow_prev_guest=1", headers=h).json()
        # 优先空房（在住占用房在 create 时会撞 checked_in 冲突）
        idle = [x for x in av if x["status"] in ("vacant_clean", "vacant_dirty")]
        assert idle, f"{type_name} 无可用空房"
        return idle[0]

    room = pick("大床房")  # 大床房已配钟点价 45；未配钟点价的观景大床房/亲子房留到后面做拒绝断言
    # 时长越界
    r = client.post("/api/reservations", headers=h, json={
        "guest_name": "钟点客", "check_in": cin, "check_out": cout,
        "room_id": room["id"], "stay_type": "hourly", "hours": 20,
    })
    assert r.status_code == 400
    # 正常创建：房型已配钟点价，手动传价 45（协议价）放行
    r = client.post("/api/reservations", headers=h, json={
        "guest_name": "钟点客", "check_in": cin, "check_out": cout,
        "room_id": room["id"], "stay_type": "hourly", "hours": 4, "status": "confirmed", "rate": 45,
    })
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["stay_type"] == "hourly" and res["hours"] == 4
    assert res["rate"] == 45
    assert res["nights"] == 1
    # 同房同时段再订 → 冲突（钟点占整日）
    r = client.post("/api/reservations", headers=h, json={
        "guest_name": "钟点客2", "check_in": cin, "check_out": cout,
        "room_id": room["id"],
    })
    assert r.status_code == 409
    # 钟点房不可拖动改期
    r = client.patch(f"/api/reservations/{res['id']}", headers=h,
                     json={"check_in": (date.today() + timedelta(days=1)).isoformat(),
                           "check_out": (date.today() + timedelta(days=2)).isoformat()})
    assert r.status_code == 400
    # 账目：钟点房费 4 × 45 = 180
    folio = client.get(f"/api/reservations/{res['id']}/folio", headers=h).json()
    assert folio["items"][0]["description"] == "钟点房费 · 4 小时 × ¥45.00"
    assert folio["total_charge"] == 180
    # 入住 → 退房
    r = client.post(f"/api/reservations/{res['id']}/check-in", headers=h,
                    json={"room_id": room["id"], "amount_received": 180, "payment_method": "cash"})
    assert r.status_code == 200, r.text
    r = client.post(f"/api/reservations/{res['id']}/check-out", headers=h,
                    json={"force": False, "payments": []})
    assert r.status_code == 200, r.text
    assert r.json()["balance_due"] == 0
    # 未配钟点价的房型：不传价、显式传价都 → 400（观景大床房 / 亲子房 hourly_price=0）
    for tname in ("观景大床房", "亲子房"):
        room2 = pick(tname)
        for extra in ({}, {"rate": 45}):
            r = client.post("/api/reservations", headers=h, json={
                "guest_name": "钟点客3", "check_in": cin, "check_out": cout,
                "room_id": room2["id"], "stay_type": "hourly", "hours": 3, **extra,
            })
            assert r.status_code == 400, f"{tname} extra={extra}: {r.text}"
    # 大床房空净房按房型自动取档位价：3 小时精确命中档位（3h ¥90 整单总价）→ rate = 90 ÷ 3 = 30/小时
    big = pick("大床房")
    r = client.post("/api/reservations", headers=h, json={
        "guest_name": "钟点客4", "check_in": cin, "check_out": cout,
        "room_id": big["id"], "stay_type": "hourly", "hours": 3,
    })
    assert r.status_code == 200, r.text
    assert r.json()["rate"] == 30.0
    folio3 = client.get(f"/api/reservations/{r.json()['id']}/folio", headers=h).json()
    assert folio3["items"][0]["description"] == "钟点房费 · 3 小时 × ¥30.00"
    assert folio3["total_charge"] == 90.0
    # 房态盘 block 输出 stay_type/hours
    board = client.get("/api/rooms/board?days=45", headers=h).json()
    blk = next(b for g in board["groups"] for rm in g["rooms"] for b in rm["blocks"] if b["id"] == res["id"])
    assert blk["stay_type"] == "hourly" and blk["hours"] == 4
    # board 每房输出钟点档位（大床房 5 档）
    broom = next(rm for g in board["groups"] for rm in g["rooms"] if rm["id"] == room["id"])
    assert [t["hours"] for t in broom["hourly_tiers"]] == [2, 3, 4, 6, 8]
    assert broom["hourly_tiers"][0]["price"] == 80.0


def test_extend_reservation():
    """延住：自定义天数+价格→增量账目；冲突 409；日志；钟点按小时延"""
    from app.routers.auth import _login_attempts
    _login_attempts.clear()
    from datetime import date, timedelta
    tok = _login("zhouqi")["token"]
    h = _headers(tok)
    rooms = client.get("/api/rooms", headers=h).json()
    room = next(x for x in rooms if x["room_type_name"] == "大床房" and x["status"] == "vacant_clean")
    cin = date.today().isoformat()
    cout = (date.today() + timedelta(days=2)).isoformat()
    r = client.post("/api/reservations", headers=h, json={
        "guest_name": "延住客", "check_in": cin, "check_out": cout,
        "room_id": room["id"], "status": "confirmed", "rate": 400,
    })
    assert r.status_code == 200, r.text
    res = r.json()
    rid = res["id"]
    r = client.post(f"/api/reservations/{rid}/check-in", headers=h,
                    json={"room_id": room["id"], "amount_received": 800})
    assert r.status_code == 200, r.text
    # 住期 [今天, +2)：挡路客订 [+4, +6)（与当前住期不重叠，可建单）
    r2 = client.post("/api/reservations", headers=h, json={
        "guest_name": "挡路客", "check_in": (date.today() + timedelta(days=4)).isoformat(),
        "check_out": (date.today() + timedelta(days=6)).isoformat(),
        "room_id": room["id"], "status": "confirmed",
    })
    assert r2.status_code == 200, r2.text
    # 延住 2 晚 × ¥450（自定义价）→ 新离店 +4，不与挡路客冲突
    r = client.post(f"/api/reservations/{rid}/extend", headers=h,
                    json={"nights": 2, "rate": 450})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["check_out"] == (date.today() + timedelta(days=4)).isoformat()
    folio = client.get(f"/api/reservations/{rid}/folio", headers=h).json()
    ext = [x for x in folio["items"] if "延住" in x["description"]]
    assert len(ext) == 1
    assert ext[0]["amount"] == 900
    assert folio["total_charge"] == 800 + 900  # 原房费不动，追加增量
    # 再延 1 晚 → 撞上挡路客 [+4, +6) → 409
    r = client.post(f"/api/reservations/{rid}/extend", headers=h,
                    json={"nights": 1, "rate": 450})
    assert r.status_code == 409
    # 日志：reservation_extend 已落
    logs = client.get(f"/api/reservations/{rid}/logs", headers=h).json()
    actions = [o["action"] for o in logs]
    assert "reservation_extend" in actions
    assert "reservation_create" in actions and "check_in" in actions
    assert all(o["operator"] for o in logs)
    # 钟点房按小时延住（入住要过「入住日当天」门槛，用今天）
    hcin = date.today().isoformat()
    hcout = (date.today() + timedelta(days=1)).isoformat()
    ht = {t["name"]: t for t in client.get("/api/room-types", headers=h).json()}["双床房"]
    hav = client.get(
        f"/api/rooms/available?room_type_id={ht['id']}&check_in={hcin}&check_out={hcout}"
        f"&include_dirty=1&allow_prev_guest=1", headers=h).json()
    idle_h = [x for x in hav if x["status"] in ("vacant_clean", "vacant_dirty")]
    assert idle_h, "双床房无可用空房"
    hroom = idle_h[0]
    r = client.post("/api/reservations", headers=h, json={
        "guest_name": "钟点延客", "check_in": hcin, "check_out": hcout,
        "room_id": hroom["id"], "stay_type": "hourly", "hours": 2, "status": "confirmed",
    })
    assert r.status_code == 200, r.text
    hres = r.json()
    r = client.post(f"/api/reservations/{hres['id']}/check-in", headers=h,
                    json={"room_id": hroom["id"], "amount_received": 0})
    assert r.status_code == 200, r.text
    r = client.post(f"/api/reservations/{hres['id']}/extend", headers=h,
                    json={"hours": 2, "rate": 55})
    assert r.status_code == 200, r.text
    assert r.json()["hours"] == 4
    assert r.json()["check_out"] == hres["check_out"]  # 离店日不变
    folio = client.get(f"/api/reservations/{hres['id']}/folio", headers=h).json()
    ext = [x for x in folio["items"] if "延住" in x["description"]]
    assert ext and ext[0]["amount"] == 110  # 2 小时 × 55
    # 在住预订退房后不可再延
    r = client.post(f"/api/reservations/{rid}/check-out", headers=h,
                    json={"force": True, "payments": []})
    assert r.status_code == 200
    r = client.post(f"/api/reservations/{rid}/extend", headers=h, json={"nights": 1})
    assert r.status_code == 400


def test_reservation_logs_endpoint():
    """预订日志端点：按预订聚合操作留痕，含收款类"""
    from datetime import date, timedelta
    tok = _login("zhouqi")["token"]
    h = _headers(tok)
    rooms = client.get("/api/rooms", headers=h).json()
    room = next(x for x in rooms if x["status"] == "vacant_clean")
    cin = (date.today() + timedelta(days=50)).isoformat()
    cout = (date.today() + timedelta(days=51)).isoformat()
    r = client.post("/api/reservations", headers=h, json={
        "guest_name": "日志客", "check_in": cin, "check_out": cout,
        "room_id": room["id"], "status": "confirmed",
    })
    assert r.status_code == 200, r.text
    rid = r.json()["id"]
    # 产生一条收款日志（带备注：folio 返回 remark，摘要追加备注原文）
    r = client.post(f"/api/reservations/{rid}/payments", headers=h,
                    json={"method": "wechat", "amount": 100, "remark": "代收押金"})
    assert r.status_code == 200
    folio = client.get(f"/api/reservations/{rid}/folio", headers=h).json()
    assert folio["payments"][0]["remark"] == "代收押金"
    r = client.get(f"/api/reservations/{rid}/logs", headers=h)
    assert r.status_code == 200
    logs = r.json()
    actions = [o["action"] for o in logs]
    assert "reservation_create" in actions and "payment" in actions
    assert all(set(o) >= {"time", "action", "summary", "operator"} for o in logs)
    # 倒序：最新在前
    assert logs[0]["action"] == "payment"
    assert "备注「代收押金」" in logs[0]["summary"]
    # 他人酒店不可见
    r = client.get(f"/api/reservations/{rid}/logs", headers=_headers(_login("admin")["token"]))
    assert r.status_code == 200  # 平台管理员可查


def test_edit_registration_and_undo_check_in():
    """在住登记信息更正（含改天数）+ 撤销入住（保留收款）+ 取消预订（清除收款）"""
    from app.routers.auth import _login_attempts
    _login_attempts.clear()
    from datetime import date, timedelta
    tok = _login("zhouqi")["token"]
    h = _headers(tok)
    cin = date.today().isoformat()
    cout = (date.today() + timedelta(days=2)).isoformat()
    # 用「当前可售且本身无在住客人」的房：撤销入住后房态才能干净地回到空脏
    all_rooms = client.get("/api/rooms", headers=h).json()
    idle_ids = {x["id"] for x in all_rooms if x["status"] in ("vacant_clean", "vacant_dirty")}
    avail = client.get(
        f"/api/rooms/available?room_type_id=1&check_in={cin}&check_out={cout}&include_dirty=1",
        headers=h).json()
    room = next(x for x in avail if x["id"] in idle_ids)
    ch = client.get("/api/channels", headers=h).json()[0]
    r = client.post("/api/reservations", headers=h, json={
        "guest_name": "登记原名", "guest_phone": "13900001111",
        "check_in": cin, "check_out": cout, "room_id": room["id"], "room_type_id": room.get("room_type_id", 1),
    })
    assert r.status_code == 200, r.text
    res = r.json()
    rid = res["id"]
    fee_before = res["balance_due"]
    assert fee_before == 2 * res["rate"]  # 2 晚房费

    # 未来入住日的预订：只能保持预订，不可办理入住 / 退房
    r = client.post("/api/reservations", headers=h, json={
        "guest_name": "未来客", "check_in": (date.today() + timedelta(days=60)).isoformat(),
        "check_out": (date.today() + timedelta(days=62)).isoformat(),
        "room_id": room["id"],
    })
    assert r.status_code in (200, 409), r.text
    if r.status_code == 200:
        future = r.json()
        r = client.post(f"/api/reservations/{future['id']}/check-in", headers=h,
                        json={"room_id": room["id"]})
        assert r.status_code == 400
        assert "只能预订" in r.json()["detail"]
        r = client.post(f"/api/reservations/{future['id']}/check-out", headers=h, json={"force": True})
        assert r.status_code == 400
        r = client.post(f"/api/reservations/{future['id']}/cancel", headers=h)
        assert r.status_code == 200

    # 未入住 → 不可编辑登记 / 不可撤销
    r = client.patch(f"/api/reservations/{rid}/registration", headers=h, json={"guest_name": "改名"})
    assert r.status_code == 400
    r = client.post(f"/api/reservations/{rid}/undo-check-in", headers=h)
    assert r.status_code == 400

    # 入住并收取部分款项
    paid = 100
    r = client.post(f"/api/reservations/{rid}/check-in", headers=h,
                    json={"room_id": room["id"], "amount_received": paid, "payment_method": "cash"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "checked_in"

    # ---- 编辑登记：姓名 / 手机号 / 房价 / 来源 / 备注 ----
    new_rate = res["rate"] + 20
    r = client.patch(f"/api/reservations/{rid}/registration", headers=h, json={
        "guest_name": "登记改名", "guest_phone": "13900002222",
        "rate": new_rate, "channel_id": ch["id"], "notes": "改到高楼层",
    })
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["guest_name"] == "登记改名"
    assert out["guest_phone"] == "13900002222"
    assert out["rate"] == new_rate
    assert out["channel_id"] == ch["id"]
    assert out["notes"] == "改到高楼层"
    # 房费账目按新单价重算：2 晚 × 新价，且只重算首条房费行
    folio = client.get(f"/api/reservations/{rid}/folio", headers=h).json()
    room_rows = [x for x in folio["items"] if x["category"] == "room_charge"]
    assert len(room_rows) == 1
    assert room_rows[0]["amount"] == 2 * new_rate
    assert folio["total_charge"] == 2 * new_rate
    assert folio["balance_due"] == 2 * new_rate - paid

    # ---- 编辑登记：改入住天数 → 离店日与首条房费同步重算 ----
    r = client.patch(f"/api/reservations/{rid}/registration", headers=h, json={"nights": 3})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["nights"] == 3
    assert out["check_out"] == (date.today() + timedelta(days=3)).isoformat()
    folio = client.get(f"/api/reservations/{rid}/folio", headers=h).json()
    room_rows = [x for x in folio["items"] if x["category"] == "room_charge"]
    assert len(room_rows) == 1
    assert room_rows[0]["amount"] == 3 * new_rate
    assert folio["total_charge"] == 3 * new_rate
    # 天数非法
    r = client.patch(f"/api/reservations/{rid}/registration", headers=h, json={"nights": 0})
    assert r.status_code == 400

    # 姓名为空 → 400；房价为负 → 400
    r = client.patch(f"/api/reservations/{rid}/registration", headers=h, json={"guest_name": "  "})
    assert r.status_code == 400
    r = client.patch(f"/api/reservations/{rid}/registration", headers=h, json={"rate": -1})
    assert r.status_code == 400

    # ---- 更正实收：调整到 500（补收），再冲减到 200 ----
    r = client.patch(f"/api/reservations/{rid}/paid-total", headers=h,
                     json={"amount": 500, "method": "wechat"})
    assert r.status_code == 200, r.text
    folio = client.get(f"/api/reservations/{rid}/folio", headers=h).json()
    assert folio["total_paid"] == 500
    assert sum(p["amount"] for p in folio["payments"]) == 500
    r = client.patch(f"/api/reservations/{rid}/paid-total", headers=h, json={"amount": 200})
    assert r.status_code == 200, r.text
    folio = client.get(f"/api/reservations/{rid}/folio", headers=h).json()
    assert folio["total_paid"] == 200
    assert sum(p["amount"] for p in folio["payments"]) == 200
    assert folio["balance_due"] == 3 * new_rate - 200
    # 实收为负 → 400
    r = client.patch(f"/api/reservations/{rid}/paid-total", headers=h, json={"amount": -5})
    assert r.status_code == 400

    # ---- 撤销入住：退回已确认，收款保留 ----
    room_before = next(x for x in client.get("/api/rooms", headers=h).json() if x["id"] == room["id"])
    r = client.post(f"/api/reservations/{rid}/undo-check-in", headers=h)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["status"] == "confirmed"
    assert out["room_id"] == room["id"]  # 原锁定房号保留
    folio = client.get(f"/api/reservations/{rid}/folio", headers=h).json()
    assert folio["total_paid"] == 200  # 撤销入住不再清除收款
    assert folio["balance_due"] == 3 * new_rate - 200
    # 房态退回空脏
    room_after = next(x for x in client.get("/api/rooms", headers=h).json() if x["id"] == room["id"])
    assert room_after["status"] == "vacant_dirty"
    # 撤销后不可再次撤销；可重新办理入住
    r = client.post(f"/api/reservations/{rid}/undo-check-in", headers=h)
    assert r.status_code == 400
    r = client.post(f"/api/reservations/{rid}/check-in", headers=h,
                    json={"room_id": room["id"], "amount_received": 0})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "checked_in"
    # 操作日志留痕：编辑 / 撤销
    logs = client.get(f"/api/reservations/{rid}/logs", headers=h).json()
    actions = [o["action"] for o in logs]
    assert "reservation_edit" in actions
    assert "check_in_undo" in actions
    assert "payment_adjust" in actions

    # ---- 已退房 → 撤销退房回到在住；收款保留；退房→撤销链完整 ----
    r = client.post(f"/api/reservations/{rid}/check-out", headers=h,
                    json={"force": True, "payments": []})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "checked_out"
    paid_before_undo = client.get(f"/api/reservations/{rid}/folio", headers=h).json()["total_paid"]
    r = client.post(f"/api/reservations/{rid}/undo-check-out", headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "checked_in"
    assert r.json()["check_out"] != cin  # 日期不变（3 晚）
    folio = client.get(f"/api/reservations/{rid}/folio", headers=h).json()
    assert folio["total_paid"] == paid_before_undo  # 撤销退房不退款
    room_now = next(x for x in client.get("/api/rooms", headers=h).json() if x["id"] == room["id"])
    assert room_now["status"] == "occupied"
    assert "check_out_undo" in [o["action"] for o in client.get(f"/api/reservations/{rid}/logs", headers=h).json()]
    # 已退房状态才可撤销退房
    r = client.post(f"/api/reservations/{rid}/undo-check-out", headers=h)
    assert r.status_code == 400

    # ---- 取消预订：唯一清除已收款的环节 ----
    r = client.post(f"/api/reservations/{rid}/undo-check-in", headers=h)
    assert r.status_code == 200, r.text
    assert client.get(f"/api/reservations/{rid}/folio", headers=h).json()["total_paid"] == paid_before_undo
    r = client.post(f"/api/reservations/{rid}/cancel", headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "cancelled"
    folio = client.get(f"/api/reservations/{rid}/folio", headers=h).json()
    assert folio["payments"] == []
    assert folio["total_paid"] == 0
    assert folio["balance_due"] == 3 * new_rate
    logs = client.get(f"/api/reservations/{rid}/logs", headers=h).json()
    assert "reservation_cancel" in [o["action"] for o in logs]
    assert any("清除已收款" in o["summary"] for o in logs)


def test_early_checkout_resale():
    """回归：提前退房（actual_check_out 早于 check_out）→ 房态盘灰块截断 + 尾段可再售 + 撤销退房恢复"""
    tok = _login("zhouqi")["token"]
    h = _headers(tok)
    from datetime import date, timedelta
    rooms = client.get("/api/rooms", headers=h).json()
    room = next(x for x in rooms if x["room_number"] == "503")
    cin = (date.today() - timedelta(days=1)).isoformat()
    cout = (date.today() + timedelta(days=2)).isoformat()  # 原订 3 晚，今天尚未到期
    r = client.post("/api/reservations", headers=h, json={
        "guest_name": "提前退房客", "check_in": cin, "check_out": cout,
        "room_id": room["id"],
    })
    assert r.status_code == 200, r.text
    rid = r.json()["id"]
    r = client.post(f"/api/reservations/{rid}/check-in", headers=h,
                    json={"room_id": room["id"], "amount_received": 0})
    assert r.status_code == 200, r.text
    # 今天提前退房（原订还剩 2 晚）
    r = client.post(f"/api/reservations/{rid}/check-out", headers=h, json={"force": True, "payments": []})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "checked_out"
    assert r.json()["actual_check_out"] == date.today().isoformat()

    # 正常退房（actual == check_out）不截断：同房再造一笔住满退房的对照（505 房）
    cin2 = (date.today() - timedelta(days=1)).isoformat()
    cout2 = date.today().isoformat()
    room2 = next(x for x in client.get("/api/rooms", headers=h).json() if x["room_number"] == "505")
    r = client.post("/api/reservations", headers=h, json={
        "guest_name": "正常退房客", "check_in": cin2, "check_out": cout2, "room_id": room2["id"],
    })
    assert r.status_code == 200, r.text
    rid2 = r.json()["id"]
    r = client.post(f"/api/reservations/{rid2}/check-in", headers=h,
                    json={"room_id": room2["id"], "amount_received": 0})
    assert r.status_code == 200, r.text
    r = client.post(f"/api/reservations/{rid2}/check-out", headers=h, json={"force": True, "payments": []})
    assert r.status_code == 200, r.text
    assert r.json()["actual_check_out"] == cout2  # 按期退房 = 原订离店日
    board = client.get("/api/rooms/board?days=14", headers=h).json()
    blk2 = next(b for g in board["groups"] for rm in g["rooms"] if rm["id"] == room2["id"]
                for b in rm["blocks"] if b["id"] == rid2)
    assert blk2["truncated"] is False
    assert "stub_nights" not in blk2 and "resale_nights" not in blk2

    # 当天入住、当天退房（1 晚房）：不允许被「未来住期」门槛挡住——当天即可退，且当晚放出续售
    room4 = next(x for x in client.get("/api/rooms", headers=h).json() if x["room_number"] == "506")
    r = client.post("/api/reservations", headers=h, json={
        "guest_name": "当天来当天走", "check_in": date.today().isoformat(),
        "check_out": (date.today() + timedelta(days=1)).isoformat(), "room_id": room4["id"],
    })
    assert r.status_code == 200, r.text
    rid4 = r.json()["id"]
    r = client.post(f"/api/reservations/{rid4}/check-in", headers=h,
                    json={"room_id": room4["id"], "amount_received": 0})
    assert r.status_code == 200, r.text
    r = client.post(f"/api/reservations/{rid4}/check-out", headers=h, json={"force": True, "payments": []})
    assert r.status_code == 200, r.text
    assert r.json()["actual_check_out"] == date.today().isoformat()
    # 日历上按「提前退房」截断：当天白天占房（存根 1 格压左 1/3）；当日往返存根
    # （stub_nights==1 + checked_out）由前端聚合为格角「退房」角标，「可售」虚纹已退役
    board = client.get("/api/rooms/board?days=14", headers=h).json()
    blk4 = next(b for g in board["groups"] for rm in g["rooms"] if rm["id"] == room4["id"]
                for b in rm["blocks"] if b["id"] == rid4)
    assert blk4["truncated"] is True
    assert blk4["stub_nights"] == 1 and blk4["stub_cut"] is True
    assert "resale_nights" not in blk4 and "resale_mid" not in blk4
    assert blk4["items_total"] >= 0 and blk4["paid_total"] >= 0   # 角标明细卡的金额分列

    # 存根整段窗外（实际离店日早于窗口起点）：灰块 nights=0 不渲染，只留「可售」虚纹
    cin3 = (date.today() - timedelta(days=6)).isoformat()
    cout3 = (date.today() + timedelta(days=1)).isoformat()
    room3 = next(x for x in client.get("/api/rooms", headers=h).json() if x["room_number"] == "508")
    r = client.post("/api/reservations", headers=h, json={
        "guest_name": "昨日已走客", "check_in": cin3, "check_out": cout3, "room_id": room3["id"],
    })
    assert r.status_code == 200, r.text
    rid3 = r.json()["id"]
    r = client.post(f"/api/reservations/{rid3}/check-in", headers=h,
                    json={"room_id": room3["id"], "amount_received": 0})
    assert r.status_code == 200, r.text
    # 直接把实际离店日改到 4 天前（窗口 start=今天-2 之前），模拟「人早就走了但订单没收尾」
    r = client.post(f"/api/reservations/{rid3}/check-out", headers=h, json={"force": True, "payments": []})
    assert r.status_code == 200, r.text
    from app.models import Reservation as _Res
    db = SessionLocal()
    _r = db.get(_Res, rid3)
    _r.actual_check_out = date.today() - timedelta(days=4)
    db.commit(); db.close()
    board = client.get("/api/rooms/board?days=14", headers=h).json()
    blk3 = next(b for g in board["groups"] for rm in g["rooms"] if rm["id"] == room3["id"]
                for b in rm["blocks"] if b["id"] == rid3)
    assert blk3["truncated"] is True
    assert blk3["nights"] == 0                # 前端按此跳过渲染（虚纹退役后无可视部分）
    assert "stub_nights" not in blk3
    assert "resale_nights" not in blk3

    # 房态盘：灰块截断——实际离店日存根 + 可售区间
    board = client.get("/api/rooms/board?days=14", headers=h).json()
    blocks = [b for g in board["groups"] for rm in g["rooms"] if rm["id"] == room["id"] for b in rm["blocks"]]
    blk = next(b for b in blocks if b["id"] == rid)
    assert blk["truncated"] is True
    assert blk["stub_nights"] == 2            # 昨天 + 今天（存根含实际离店日）
    assert blk["stub_cut"] is True            # 存根末日 = 今天 → 压左 1/3
    assert "resale_nights" not in blk and "resale_mid" not in blk
    # 同房同时段再订（今天起 2 晚）→ 不再 409，创建成功
    r = client.post("/api/reservations", headers=h, json={
        "guest_name": "续售新客", "check_in": date.today().isoformat(),
        "check_out": (date.today() + timedelta(days=2)).isoformat(),
        "room_id": room["id"],
    })
    assert r.status_code == 200, r.text
    resold_id = r.json()["id"]

    # 尾段已售出时撤销退房 → 409（回到在住会与新订单双重占房）
    r = client.post(f"/api/reservations/{rid}/undo-check-out", headers=h)
    assert r.status_code == 409, r.text
    assert "conflicts" in r.json()["detail"]

    # 取消续售新单后再撤销退房：actual_check_out 清空，方块恢复原订跨度
    r = client.post(f"/api/reservations/{resold_id}/cancel", headers=h)
    assert r.status_code == 200, r.text
    r = client.post(f"/api/reservations/{rid}/undo-check-out", headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "checked_in"
    assert r.json()["actual_check_out"] is None
    board = client.get("/api/rooms/board?days=14", headers=h).json()
    blk = next(b for g in board["groups"] for rm in g["rooms"] if rm["id"] == room["id"]
               for b in rm["blocks"] if b["id"] == rid)
    assert blk["truncated"] is False
    assert blk["nights"] == 3                 # 恢复原订 3 晚
    assert "stub_nights" not in blk and "resale_nights" not in blk


def _human_trail(target_x: int, duration_ms: int = 780) -> list[list[int]]:
    """生成带真实加减速与微抖动的人机轨迹 [[t, x, dy], ...]"""
    steps = [
        (0, 0.00, 0),
        (55, 0.04, 0),
        (125, 0.16, 1),
        (205, 0.36, 1),
        (295, 0.59, 0),
        (395, 0.78, -1),
        (505, 0.91, -1),
        (615, 0.97, 0),
        (705, 1.01, 0),
        (duration_ms, 1.00, 0),
    ]
    return [[t, round(target_x * frac), dy] for t, frac, dy in steps]


def test_captcha_login_flow():
    """新版滑块验证码：PNG 位图 → 拦截无轨迹/瞬移/匀速脚本 → 连续失败升阶 → 人类轨迹通过 → 指纹防重放 → 校验限流"""
    import base64
    import app.captcha as captcha
    from app.routers.auth import _captcha_hits, _captcha_verify_hits, _login_attempts

    _login_attempts.clear()
    _captcha_hits.clear()
    _captcha_verify_hits.clear()
    captcha.reset_state()
    captcha.set_enabled(True)
    ua_main = {"User-Agent": "YunqiTestBrowser/1.0"}
    ua_other = {"User-Agent": "AttackerReplay/2.0"}
    try:
        # 1. 配置探测接口
        cfg = client.get("/api/auth/captcha/config")
        assert cfg.status_code == 200 and cfg.json() == {"enabled": True}

        # 2. 出图必须是真位图（JPEG 背景 + PNG 拼图块，禁止 SVG 明文坐标泄露）
        r = client.get("/api/auth/captcha", headers=ua_main)
        assert r.status_code == 200, r.text
        q = r.json()
        assert q["enabled"] is True and q["escalated"] is False
        assert q["bg"].startswith("data:image/jpeg;base64,")
        assert q["piece"].startswith("data:image/png;base64,")
        bg_bytes = base64.b64decode(q["bg"].split(",", 1)[1])
        piece_bytes = base64.b64decode(q["piece"].split(",", 1)[1])
        assert bg_bytes[:3] == b"\xff\xd8\xff"
        assert piece_bytes[:8] == b"\x89PNG\r\n\x1a\n"

        # 3. 瞬移攻击（出图后 <0.35s 立即提交正确坐标 + 合法轨迹）→ 400 且题目作废
        answer = captcha._challenges[q["id"]]["x"]
        r = client.post(
            "/api/auth/captcha/verify",
            json={"id": q["id"], "x": answer, "duration_ms": 780, "trail": _human_trail(answer)},
            headers=ua_main,
        )
        assert r.status_code == 400, r.text
        assert q["id"] not in captcha._challenges

        # 4. 缺轨迹 / 匀速直线机器人攻击（即使服务端间隔充足且 x 完全准确）→ 400
        q2 = client.get("/api/auth/captcha", headers=ua_main).json()
        captcha._challenges[q2["id"]]["created"] -= 2.0
        ans2 = captcha._challenges[q2["id"]]["x"]
        linear_trail = [[i * 80, round(ans2 * i / 10), 0] for i in range(11)]
        r = client.post(
            "/api/auth/captcha/verify",
            json={"id": q2["id"], "x": ans2, "duration_ms": 800, "trail": linear_trail},
            headers=ua_main,
        )
        assert r.status_code == 400, r.text

        # 5. 连续失败 2 次后自动触发「强化验证」（escalated=True，容差收紧至 ±4px）
        q3 = client.get("/api/auth/captcha", headers=ua_main).json()
        assert q3["escalated"] is True
        assert captcha._challenges[q3["id"]]["tol"] == captcha.ESCALATED_TOLERANCE
        captcha._challenges[q3["id"]]["created"] -= 2.0
        ans3 = captcha._challenges[q3["id"]]["x"]

        # 6. 合法人类变速轨迹（误差 3px ≤ 4px）→ 200 拿到一次性票据，且重置升阶计数
        r = client.post(
            "/api/auth/captcha/verify",
            json={"id": q3["id"], "x": ans3 + 3, "duration_ms": 780, "trail": _human_trail(ans3 + 3)},
            headers=ua_main,
        )
        assert r.status_code == 200, r.text
        ticket = r.json()["captcha_token"]
        assert client.get("/api/auth/captcha", headers=ua_main).json()["escalated"] is False

        # 7. 不带票据登录 → 400「请先完成滑块验证」
        r = client.post("/api/auth/login", json={"username": "zhouqi", "password": "123456"}, headers=ua_main)
        assert r.status_code == 400, r.text
        assert "滑块验证" in r.json()["detail"]

        # 8. 跨客户端指纹（不同 UA）中继重放票据 → 400 且票据作废
        r = client.post(
            "/api/auth/login",
            json={"username": "zhouqi", "password": "123456", "captcha_token": ticket},
            headers=ua_other,
        )
        assert r.status_code == 400, r.text

        # 9. 同客户端正常验证 + 登录 → 200；票据一次性复用 → 400
        q4 = client.get("/api/auth/captcha", headers=ua_main).json()
        captcha._challenges[q4["id"]]["created"] -= 2.0
        ans4 = captcha._challenges[q4["id"]]["x"]
        ticket2 = client.post(
            "/api/auth/captcha/verify",
            json={"id": q4["id"], "x": ans4, "duration_ms": 780, "trail": _human_trail(ans4)},
            headers=ua_main,
        ).json()["captcha_token"]

        r = client.post(
            "/api/auth/login",
            json={"username": "zhouqi", "password": "123456", "captcha_token": ticket2},
            headers=ua_main,
        )
        assert r.status_code == 200, r.text
        assert r.json()["refresh_token"] and r.json()["expires_in"] > 0

        r = client.post(
            "/api/auth/login",
            json={"username": "zhouqi", "password": "123456", "captcha_token": ticket2},
            headers=ua_main,
        )
        assert r.status_code == 400, r.text

        # 10. /captcha/verify 独立限流（每分钟 20 次）→ 超限返回 429
        _captcha_verify_hits.clear()
        for _ in range(20):
            rr = client.post("/api/auth/captcha/verify", json={"id": "bad", "x": 10}, headers=ua_main)
            assert rr.status_code == 400
        rr = client.post("/api/auth/captcha/verify", json={"id": "bad", "x": 10}, headers=ua_main)
        assert rr.status_code == 429
    finally:
        captcha.set_enabled(False)
        captcha.reset_state()
        _login_attempts.clear()
        _captcha_hits.clear()
        _captcha_verify_hits.clear()


def test_refresh_rotation_and_logout():
    """刷新令牌：轮换 → 新访问令牌可用 → 旧令牌宽限期后复用判定泄露 → 登出后 401"""
    from datetime import datetime, timedelta
    from app.models import RefreshToken
    from app.routers.auth import _login_attempts
    from app.security import hash_token
    _login_attempts.clear()

    login = _login("zhouqi")
    rt1 = login["refresh_token"]

    # 轮换：拿到新访问令牌与新刷新令牌
    r = client.post("/api/auth/refresh", json={"refresh_token": rt1})
    assert r.status_code == 200, r.text
    rt2 = r.json()["refresh_token"]
    assert rt2 and rt2 != rt1
    r = client.get("/api/auth/me", headers=_headers(r.json()["token"]))
    assert r.status_code == 200 and r.json()["username"] == "zhouqi"

    # 宽限期内：旧令牌仍可续一次（多标签页并发）
    r = client.post("/api/auth/refresh", json={"refresh_token": rt1})
    assert r.status_code == 200, r.text
    rt3 = r.json()["refresh_token"]

    # 超宽限（把旧记录的 revoked_at 拨回 2 分钟前）再复用 → 401 并吊销该用户全部令牌
    db = SessionLocal()
    rec = db.query(RefreshToken).filter(RefreshToken.token_hash == hash_token(rt1)).first()
    rec.revoked_at = datetime.now() - timedelta(minutes=2)
    db.commit(); db.close()
    r = client.post("/api/auth/refresh", json={"refresh_token": rt1})
    assert r.status_code == 401, r.text
    r = client.post("/api/auth/refresh", json={"refresh_token": rt3})
    assert r.status_code == 401, r.text  # 全量吊销生效

    # 登出：吊销后 refresh 401；重复登出仍 200（不探测令牌是否存在）
    fresh = _login("zhouqi")["refresh_token"]
    r = client.post("/api/auth/logout", json={"refresh_token": fresh})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert client.post("/api/auth/refresh", json={"refresh_token": fresh}).status_code == 401
    assert client.post("/api/auth/logout", json={"refresh_token": fresh}).status_code == 200

    _login_attempts.clear()


def test_pay_methods_config_and_payment_validation():
    """收款方式配置：默认项 / 重名拦截 / 改名 / 停用拦截收款 / 删除保护转停用 / 日志留痕"""
    from datetime import date, timedelta

    tok = _login("wanglin")["token"]
    h = _headers(tok)

    # 启动补种：默认 4 项齐全（code 与存量 payments.method 对齐）
    ms = client.get("/api/payment-methods", headers=h).json()
    assert {"cash", "wechat", "alipay", "card"} <= {m["code"] for m in ms}

    # 新增自定义方式 → 生成 pm_ 前缀 code；同店重名 → 400
    r = client.post("/api/payment-methods", headers=h, json={"name": "协议挂账", "remark": "月末统一结算"})
    assert r.status_code == 200, r.text
    pm = r.json()
    assert pm["code"].startswith("pm_") and pm["is_active"]
    r = client.post("/api/payment-methods", headers=h, json={"name": "协议挂账"})
    assert r.status_code == 400

    # 改名生效（历史收款不受影响：payments 存的是 code）
    r = client.patch(f"/api/payment-methods/{pm['id']}", headers=h, json={"name": "协议挂账（月结）"})
    assert r.status_code == 200 and r.json()["name"] == "协议挂账（月结）"

    # 一单在住预订：动态挑空净房，避开其他用例占用的房号
    rooms = client.get("/api/rooms", headers=h).json()
    rid = None
    for room in [x for x in rooms if x["status"] == "vacant_clean"]:
        r = client.post("/api/reservations", headers=h, json={
            "guest_name": "收款方式测试客", "check_in": date.today().isoformat(),
            "check_out": (date.today() + timedelta(days=1)).isoformat(),
            "room_id": room["id"], "status": "confirmed",
        })
        if r.status_code == 200:
            rid = r.json()["id"]
            break
    assert rid, "没有可用的空净房"
    r = client.post(f"/api/reservations/{rid}/check-in", headers=h, json={"room_id": room["id"]})
    assert r.status_code == 200, r.text

    # 未配置的 code → 400；自定义方式 → 200
    r = client.post(f"/api/reservations/{rid}/payments", headers=h, json={"method": "gold", "amount": 100})
    assert r.status_code == 400
    r = client.post(f"/api/reservations/{rid}/payments", headers=h, json={"method": pm["code"], "amount": 100})
    assert r.status_code == 200, r.text

    # 停用后不可再用于收款，启用后恢复
    r = client.patch(f"/api/payment-methods/{pm['id']}", headers=h, json={"is_active": False})
    assert r.status_code == 200
    r = client.post(f"/api/reservations/{rid}/payments", headers=h, json={"method": pm["code"], "amount": 50})
    assert r.status_code == 400
    client.patch(f"/api/payment-methods/{pm['id']}", headers=h, json={"is_active": True})

    # 删除保护：有收款记录 → 转停用不物理删
    r = client.delete(f"/api/payment-methods/{pm['id']}", headers=h)
    assert r.status_code == 200 and r.json()["disabled"] is True
    ms = client.get("/api/payment-methods", headers=h, params={"include_inactive": "true"}).json()
    assert any(m["id"] == pm["id"] and not m["is_active"] for m in ms)

    # 操作留痕：paymethod_* 动作进报表单日明细
    day = client.get(f"/api/reports/day?day={date.today().isoformat()}", headers=h).json()
    actions = [o["action"] for o in day["operations"]]
    assert {"paymethod_create", "paymethod_update", "paymethod_disable"} <= set(actions)


def test_guest_notes_edit():
    """客户备注编辑：PATCH 更新 + 名单/详情可见"""
    tok = _login("zhouqi")["token"]
    h = _headers(tok)
    r = client.post("/api/guests", headers=h, json={"name": "备注客", "phone": "13700009999"})
    assert r.status_code == 200, r.text
    gid = r.json()["id"]
    r = client.patch(f"/api/guests/{gid}", headers=h, json={"notes": "喜欢高楼层，忌辣"})
    assert r.status_code == 200, r.text
    out = client.get(f"/api/guests/{gid}", headers=h).json()
    assert out["notes"] == "喜欢高楼层，忌辣"
    lst = client.get("/api/guests?q=备注客", headers=h).json()
    assert any(g["id"] == gid and g["notes"] == "喜欢高楼层，忌辣" for g in lst)
    # 非本店员工不可改（莫干山店员工改西湖店客户 → 404）
    hotels = client.get("/api/hotels", headers=_headers(_login("admin")["token"])).json()
    mogan = next(x["id"] for x in hotels if "莫干山店" in x["name"])
    tok2 = _login("xumin")["token"]
    r = client.patch(f"/api/guests/{gid}", headers=_headers(tok2), json={"notes": "x"})
    assert r.status_code == 404


def test_guest_profile_and_dup():
    """客户档案查重与编辑：手机号/证件号同店撞档 400；编辑排除自身；q 支持证件号；跨店同号放行"""
    tok = _login("zhouqi")["token"]
    h = _headers(tok)
    r = client.post("/api/guests", headers=h, json={
        "name": "查重甲", "phone": "13788880001", "id_number": "330106199001010011"})
    assert r.status_code == 200, r.text
    gid_a = r.json()["id"]
    # 建档：手机号/证件号撞已有档案 → 400 报出档案名
    r = client.post("/api/guests", headers=h, json={"name": "查重乙", "phone": "13788880001"})
    assert r.status_code == 400 and "手机号已属于客户档案" in r.json()["detail"]
    r = client.post("/api/guests", headers=h, json={
        "name": "查重丙", "id_number": "330106199001010011"})
    assert r.status_code == 400 and "证件号已属于客户档案" in r.json()["detail"]
    # 编辑：改成 A 占用的手机号/证件号 → 400
    r = client.post("/api/guests", headers=h, json={"name": "查重丁", "phone": "13788880002"})
    assert r.status_code == 200, r.text
    gid_b = r.json()["id"]
    r = client.patch(f"/api/guests/{gid_b}", headers=h,
                     json={"phone": "13788880001", "id_number": "330106199001010011"})
    assert r.status_code == 400 and "手机号已属于客户档案" in r.json()["detail"]
    r = client.patch(f"/api/guests/{gid_b}", headers=h,
                     json={"id_number": "330106199001010011"})
    assert r.status_code == 400 and "证件号已属于客户档案" in r.json()["detail"]
    # 编辑：排除自身（A 手机号不变 + 证件号换新值）→ 成功且 q 可按证件号搜、详情可见
    r = client.patch(f"/api/guests/{gid_a}", headers=h,
                     json={"phone": "13788880001", "id_number": "330106199001012345"})
    assert r.status_code == 200, r.text
    lst = client.get("/api/guests?q=330106199001012345", headers=h).json()
    assert any(g["id"] == gid_a for g in lst)
    detail = client.get(f"/api/guests/{gid_a}", headers=h).json()
    assert detail["id_number"] == "330106199001012345"
    # 空 PATCH（无变更）→ ok；姓名清空 → 400
    assert client.patch(f"/api/guests/{gid_a}", headers=h, json={}).status_code == 200
    r = client.patch(f"/api/guests/{gid_a}", headers=h, json={"name": "   "})
    assert r.status_code == 400
    # 跨店同号放行（查重是同店口径）：莫干山店建同手机号/证件号档案 → 成功
    hotels = client.get("/api/hotels", headers=_headers(_login("admin")["token"])).json()
    mogan = next(x["id"] for x in hotels if "莫干山店" in x["name"])
    tok2 = _login("xumin")["token"]
    r = client.post("/api/guests", headers=_headers(tok2), json={
        "name": "莫干查重客", "phone": "13788880001", "id_number": "330106199001010011"})
    assert r.status_code == 200, r.text
    # 预订带新客人档案：证件号撞本店已有档案（查重甲现用 …12345）→ 400 引导走客人联想
    r = client.post("/api/reservations", headers=h, json={
        "room_type_id": 1, "guest_name": "新客戊", "guest_phone": "13788880009",
        "guest_id_number": "330106199001012345",
        "check_in": "2026-12-01", "check_out": "2026-12-02"})
    assert r.status_code == 400 and "请在客人联想中选择该档案" in r.json()["detail"]


def test_delete_payment():
    """订单详情收款表行内删除：仅 checked_in/checked_out 可删；物理删除 + payment_delete 日志 + 余额重算"""
    from datetime import date, timedelta
    tok = _login("zhouqi")["token"]
    h = _headers(tok)
    rooms = client.get("/api/rooms", headers=h).json()
    rid = None
    for room in [x for x in rooms if x["status"] == "vacant_clean"]:
        r = client.post("/api/reservations", headers=h, json={
            "guest_name": "删款测试客", "check_in": date.today().isoformat(),
            "check_out": (date.today() + timedelta(days=1)).isoformat(),
            "room_id": room["id"], "status": "confirmed",
        })
        if r.status_code == 200:
            rid = r.json()["id"]
            break
    assert rid, "没有可用的空净房"
    r = client.post(f"/api/reservations/{rid}/check-in", headers=h, json={"room_id": room["id"]})
    assert r.status_code == 200, r.text

    # 两笔收款（现金 100 带备注 + 微信 50）
    r = client.post(f"/api/reservations/{rid}/payments", headers=h,
                    json={"method": "cash", "amount": 100, "remark": "现金押金"})
    assert r.status_code == 200
    r = client.post(f"/api/reservations/{rid}/payments", headers=h, json={"method": "wechat", "amount": 50})
    assert r.status_code == 200
    folio = client.get(f"/api/reservations/{rid}/folio", headers=h).json()
    assert folio["total_paid"] == 150
    assert folio["payments"][0]["remark"] == "现金押金"
    assert folio["payments"][1]["remark"] == ""
    p1, p2 = folio["payments"][0], folio["payments"][1]

    # 删除第二笔 → 物理删除 + 余额重算
    r = client.delete(f"/api/reservations/{rid}/payments/{p2['id']}", headers=h)
    assert r.status_code == 200, r.text
    bal = r.json()["balance_due"]
    folio = client.get(f"/api/reservations/{rid}/folio", headers=h).json()
    assert folio["total_paid"] == 100
    assert folio["balance_due"] == bal
    assert all(p["id"] != p2["id"] for p in folio["payments"])

    # 日志：payment_delete 聚合进预订日志，摘要含金额；收款日志带备注原文
    logs = client.get(f"/api/reservations/{rid}/logs", headers=h).json()
    actions = [o["action"] for o in logs]
    assert "payment_delete" in actions
    latest = next(o for o in logs if o["action"] == "payment_delete")
    assert "¥50" in latest["summary"]
    pay_log = next(o for o in logs if o["action"] == "payment" and "¥100" in o["summary"])
    assert "备注「现金押金」" in pay_log["summary"]

    # 备注超 120 字 → 400
    r = client.post(f"/api/reservations/{rid}/payments", headers=h,
                    json={"method": "cash", "amount": 10, "remark": "字" * 121})
    assert r.status_code == 400

    # 不存在的收款 → 404；他人酒店员工跨店删 → 404
    r = client.delete(f"/api/reservations/{rid}/payments/999999", headers=h)
    assert r.status_code == 404
    hotels = client.get("/api/hotels", headers=_headers(_login("admin")["token"])).json()
    mogan = next(x["id"] for x in hotels if "莫干山店" in x["name"])
    tok2 = _login("xumin")["token"]
    r = client.delete(f"/api/reservations/{rid}/payments/{p1['id']}", headers=_headers(tok2))
    assert r.status_code == 404

    # 未来 confirmed 预订（定金场景）：删款全状态放行（预订阶段收错款可直接删，2026-11-25 起）
    rooms2 = client.get("/api/rooms", headers=h).json()
    avail_room = next(x for x in rooms2 if x["status"] == "vacant_clean")
    r = client.post("/api/reservations", headers=h, json={
        "guest_name": "删款预订客", "check_in": (date.today() + timedelta(days=70)).isoformat(),
        "check_out": (date.today() + timedelta(days=71)).isoformat(),
        "room_id": avail_room["id"], "status": "confirmed",
    })
    assert r.status_code == 200, r.text
    rid2 = r.json()["id"]
    r = client.post(f"/api/reservations/{rid2}/payments", headers=h, json={"method": "cash", "amount": 80})
    assert r.status_code == 200
    pid2 = client.get(f"/api/reservations/{rid2}/folio", headers=h).json()["payments"][0]["id"]
    r = client.delete(f"/api/reservations/{rid2}/payments/{pid2}", headers=h)
    assert r.status_code == 200, r.text  # 预订态删款已放行（守卫仅拦 cancelled，而 cancelled 的款项取消时已清空）
    assert client.get(f"/api/reservations/{rid2}/folio", headers=h).json()["total_paid"] == 0


def test_room_edit_and_duplicate_guard():
    from app.routers.auth import _login_attempts
    _login_attempts.clear()  # 测试共用 client IP，避免触发每分钟 10 次的登录限流
    tok = _login("wanglin")["token"]
    h = _headers(tok)
    types = client.get("/api/room-types", headers=h).json()
    assert len(types) >= 2
    r = client.post("/api/rooms", headers=h, json={"room_number": "9901", "floor": 9, "room_type_id": types[0]["id"]})
    assert r.status_code == 200, r.text
    room = r.json()
    r = client.post("/api/rooms", headers=h, json={"room_number": "9902", "floor": 9, "room_type_id": types[0]["id"]})
    assert r.status_code == 200, r.text

    # 编辑：房号/楼层/房型/备注一次改齐
    other_type = next(t for t in types if t["id"] != types[0]["id"])
    r = client.patch(f"/api/rooms/{room['id']}", headers=h, json={
        "room_number": "9903", "floor": 3, "room_type_id": other_type["id"], "notes": "空调检修"})
    assert r.status_code == 200, r.text
    data = r.json()
    assert (data["room_number"], data["floor"], data["room_type_id"], data["notes"]) == \
        ("9903", 3, other_type["id"], "空调检修")

    # 房号撞同店其他客房 → 400；提交自身原房号（排除自身）→ 200 不打日志
    r = client.patch(f"/api/rooms/{room['id']}", headers=h, json={"room_number": "9902"})
    assert r.status_code == 400
    r = client.patch(f"/api/rooms/{room['id']}", headers=h, json={"room_number": "9903"})
    assert r.status_code == 200

    # 空房号 → 400；房型不存在 → 400
    r = client.patch(f"/api/rooms/{room['id']}", headers=h, json={"room_number": "  "})
    assert r.status_code == 400
    r = client.patch(f"/api/rooms/{room['id']}", headers=h, json={"room_type_id": 999999})
    assert r.status_code == 400

    # 纯房态切换口径不变（操作列下拉走 status-only PATCH）
    r = client.patch(f"/api/rooms/{room['id']}", headers=h, json={"status": "vacant_dirty"})
    assert r.status_code == 200 and r.json()["status"] == "vacant_dirty"

    # 跨店隔离：莫干山店员工改西湖店客房 → 404
    hotels = client.get("/api/hotels", headers=_headers(_login("admin")["token"])).json()
    mogan = next(x["id"] for x in hotels if "莫干山店" in x["name"])
    tok2 = _login("xumin")["token"]
    r = client.patch(f"/api/rooms/{room['id']}", headers=_headers(tok2), json={"notes": "跨店"})
    assert r.status_code == 404


def test_room_delete_guard():
    """客房删除：无预订可删（记 room_delete 日志）+ 有预订记录（含已取消历史）拒绝 + 再删 404 + 跨店 404"""
    from app.routers.auth import _login_attempts
    _login_attempts.clear()  # 测试共用 client IP，避免触发每分钟 10 次的登录限流
    tok = _login("wanglin")["token"]
    h = _headers(tok)
    types = client.get("/api/room-types", headers=h).json()
    r = client.post("/api/rooms", headers=h, json={"room_number": "9905", "floor": 9, "room_type_id": types[0]["id"]})
    assert r.status_code == 200, r.text
    room = r.json()

    # 有预订记录（未到店）→ 400；取消后仍是历史记录 → 依旧拒绝（历史完整性口径）
    from datetime import date, timedelta
    cin = (date.today() + timedelta(days=30)).isoformat()
    cout = (date.today() + timedelta(days=31)).isoformat()
    r = client.post("/api/reservations", headers=h, json={
        "guest_name": "删房测试客", "check_in": cin, "check_out": cout,
        "room_id": room["id"], "notes": "占住防删",
    })
    assert r.status_code == 200, r.text
    res_id = r.json()["id"]
    r = client.delete(f"/api/rooms/{room['id']}", headers=h)
    assert r.status_code == 400
    r = client.post(f"/api/reservations/{res_id}/cancel", headers=h)
    assert r.status_code == 200, r.text
    r = client.delete(f"/api/rooms/{room['id']}", headers=h)
    assert r.status_code == 400

    # 无任何预订记录的客房：可删除；再删 → 404
    r = client.post("/api/rooms", headers=h, json={"room_number": "9906", "floor": 9, "room_type_id": types[0]["id"]})
    assert r.status_code == 200, r.text
    room2 = r.json()
    r = client.delete(f"/api/rooms/{room2['id']}", headers=h)
    assert r.status_code == 200 and r.json()["ok"] is True
    r = client.delete(f"/api/rooms/{room2['id']}", headers=h)
    assert r.status_code == 404

    # 跨店隔离：莫干山店员工删西湖店客房 → 404
    hotels = client.get("/api/hotels", headers=_headers(_login("admin")["token"])).json()
    mogan = next(x["id"] for x in hotels if "莫干山店" in x["name"])
    tok2 = _login("xumin")["token"]
    r = client.delete(f"/api/rooms/{room['id']}", headers=_headers(tok2))
    assert r.status_code == 404


def test_hotel_edit_and_toggle():
    """酒店编辑：局部更新 null=不改 + 空名 400 + 非超级管理员 403"""
    from app.routers.auth import _login_attempts
    _login_attempts.clear()  # 测试共用 client IP，避免触发每分钟 10 次的登录限流
    h = _headers(_login("admin")["token"])  # 超级管理员不选酒店
    hotels = client.get("/api/hotels", headers=h).json()
    west = next(x for x in hotels if "西湖店" in x["name"])

    # 编辑四字段一次改齐 + 停用（筹备中）
    r = client.patch(f"/api/hotels/{west['id']}", headers=h, json={
        "name": "云栖酒店 · 西湖店", "city": "杭州", "address": "西湖区龙井路 99 号",
        "contact_name": "王琳", "is_active": False})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["address"] == "西湖区龙井路 99 号" and data["is_active"] is False

    # 登录页酒店下拉已退役（/api/hotels/public 端点随之删除）：停用店不再影响任何登录路径
    r = client.post("/api/auth/login", json={"username": "zhouqi", "password": "123456"})
    assert r.status_code == 200

    # 局部更新口径：只传 is_active，其余字段不动（null=不改）
    r = client.patch(f"/api/hotels/{west['id']}", headers=h, json={"is_active": True})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["is_active"] is True and data["name"] == "云栖酒店 · 西湖店" \
        and data["address"] == "西湖区龙井路 99 号"

    # 空名 → 400；酒店管理员非超级管理员 → 403
    r = client.patch(f"/api/hotels/{west['id']}", headers=h, json={"name": "  "})
    assert r.status_code == 400
    tok2 = _login("wanglin")["token"]
    r = client.patch(f"/api/hotels/{west['id']}", headers=_headers(tok2), json={"name": "越权改名"})
    assert r.status_code == 403


def test_pii_field_encryption_and_masking():
    """PII 静态加密：证件号库内密文不可读（含存量明文回填）+ 搜索/查重/详情照常 + 日志摘要掩码 + 密码哈希形态"""
    from app.db import backfill_encrypted_fields
    from app.models import Guest, OperationLog, User
    from app.routers.auth import _login_attempts
    from app.security import decrypt_field

    _login_attempts.clear()
    tok = _headers(_login("zhouqi")["token"])

    # 建档（API 收明文）→ 库内是 enc1: 密文，不含明文片段，解密往返一致
    r = client.post("/api/guests", headers=tok, json={
        "name": "加密验证客", "phone": "13900009999", "id_number": "330106199001011234"})
    assert r.status_code == 200, r.text
    gid = r.json()["id"]
    db = SessionLocal()
    g = db.get(Guest, gid)
    assert g.id_number.startswith("enc1:")
    assert "199001011234" not in g.id_number
    assert decrypt_field(g.id_number) == "330106199001011234"

    # 存量明文回填：手工改回明文 → backfill 一次加密（幂等，enc1: 前缀视为已加密跳过）
    g.id_number = "330106199001011234"
    db.commit()
    backfill_encrypted_fields(db)
    backfill_encrypted_fields(db)  # 连跑两次验证幂等
    db.expire_all()
    g2 = db.get(Guest, gid)
    assert g2.id_number.startswith("enc1:") and "199001011234" not in g2.id_number
    assert decrypt_field(g2.id_number) == "330106199001011234"
    db.close()

    # API 仍返回明文（客户页明文口径不变）；q 支持完整证件号与后 4 位盲索引搜索（不扫全表解密）
    r = client.get(f"/api/guests/{gid}", headers=tok)
    assert r.status_code == 200 and r.json()["id_number"] == "330106199001011234"
    r_full = client.get("/api/guests", params={"q": "330106199001011234"}, headers=tok)
    assert r_full.status_code == 200 and any(x["id"] == gid for x in r_full.json())
    r_last4 = client.get("/api/guests", params={"q": "1234"}, headers=tok)
    assert r_last4.status_code == 200 and any(x["id"] == gid for x in r_last4.json())

    # 同店撞证件号 → 400（内存解密查重）
    r = client.post("/api/guests", headers=tok, json={
        "name": "撞证号客", "phone": "13900009998", "id_number": "330106199001011234"})
    assert r.status_code == 400 and "客户档案" in r.json()["detail"]

    # 编辑证件号 → 日志摘要只落掩码（前3+***+后4），不落明文 A→B
    r = client.patch(f"/api/guests/{gid}", headers=tok, json={"id_number": "330106199202022345"})
    assert r.status_code == 200, r.text
    db = SessionLocal()
    log = (db.query(OperationLog)
           .filter(OperationLog.action == "guest_update", OperationLog.object_id == gid)
           .order_by(OperationLog.id.desc()).first())
    db.close()
    assert log is not None
    assert "证件号 330***1234→330***2345" in log.summary
    assert "199001011234" not in log.summary and "199202022345" not in log.summary

    # 密码：库内只有加盐 PBKDF2（salt$digest = 32hex$64hex），无明文
    db = SessionLocal()
    u = db.query(User).filter(User.username == "zhouqi").first()
    db.close()
    salt, digest = u.password_hash.split("$", 1)
    assert len(salt) == 32 and len(digest) == 64
    assert "123456" not in u.password_hash


def test_decimal_amounts():
    """金额支持到分：房价/房费/收款两位小数全链路 + 入参规整到分 + 日志金额格式"""
    from datetime import date, timedelta

    from app.routers.auth import _login_attempts

    _login_attempts.clear()
    tok = _headers(_login("zhouqi")["token"])
    cin = date.today().isoformat()
    cout = (date.today() + timedelta(days=2)).isoformat()

    types = client.get("/api/room-types", headers=tok).json()

    # 房型价格支持小数：新建 288.6 / 钟点 45.5 → 读回一致（房型配置限管理员）
    h_adm = _headers(_login("wanglin")["token"])
    r = client.post("/api/room-types", headers=h_adm, json={
        "name": "小数价房型", "base_price": 288.6, "hourly_price": 45.5})
    assert r.status_code == 200, r.text
    assert r.json()["base_price"] == 288.6 and r.json()["hourly_price"] == 45.5

    # 建订：单价 299.99 × 2 晚 = 599.98（协议价带小数）
    t = next(x for x in types if x["name"] == "双床房")
    av = client.get(
        f"/api/rooms/available?room_type_id={t['id']}&check_in={cin}&check_out={cout}"
        f"&include_dirty=1&allow_prev_guest=1", headers=tok).json()
    idle = [x for x in av if x["status"] in ("vacant_clean", "vacant_dirty")]
    assert idle, "双床房无可用空房"
    room = idle[0]
    r = client.post("/api/reservations", headers=tok, json={
        "guest_name": "小数客", "check_in": cin, "check_out": cout,
        "room_id": room["id"], "rate": 299.99, "status": "confirmed"})
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["rate"] == 299.99
    assert res["balance_due"] == 599.98
    folio = client.get(f"/api/reservations/{res['id']}/folio", headers=tok).json()
    assert folio["items"][0]["description"] == "房费 · 2 晚 × ¥299.99"
    assert folio["total_charge"] == 599.98

    # 入住实收小数 100.55 → 余额 499.43
    r = client.post(f"/api/reservations/{res['id']}/check-in", headers=tok,
                    json={"room_id": room["id"], "amount_received": 100.55,
                          "payment_method": "wechat"})
    assert r.status_code == 200, r.text
    folio = client.get(f"/api/reservations/{res['id']}/folio", headers=tok).json()
    assert folio["total_paid"] == 100.55
    assert folio["balance_due"] == 499.43

    # 入参 10.005 规整到 10.01（half-up 到分）：加收杂费
    r = client.post(f"/api/reservations/{res['id']}/folio-items", headers=tok,
                    json={"category": "other", "description": "洗衣费", "amount": 10.005})
    assert r.status_code == 200, r.text
    folio = client.get(f"/api/reservations/{res['id']}/folio", headers=tok).json()
    assert folio["items"][-1]["amount"] == 10.01
    assert folio["total_charge"] == 609.99  # 599.98 + 10.01

    # 未结清退房 → 409（余额带分值）
    r = client.post(f"/api/reservations/{res['id']}/check-out", headers=tok,
                    json={"payments": []})
    assert r.status_code == 409
    assert r.json()["detail"]["balance_due"] == 509.44  # 609.99 - 100.55

    # 随退房收款 509.44 结清
    r = client.post(f"/api/reservations/{res['id']}/check-out", headers=tok, json={
        "payments": [{"method": "cash", "amount": 509.44}]})
    assert r.status_code == 200, r.text
    assert r.json()["balance_due"] == 0
    folio = client.get(f"/api/reservations/{res['id']}/folio", headers=tok).json()
    assert folio["total_paid"] == 609.99

    # 更正实收（已退房可操作）：目标 700.50 → 补收 90.51；再改回 609.99 → 整笔冲减 90.51
    r = client.patch(f"/api/reservations/{res['id']}/paid-total", headers=tok,
                     json={"amount": 700.5, "method": "cash"})
    assert r.status_code == 200, r.text
    folio = client.get(f"/api/reservations/{res['id']}/folio", headers=tok).json()
    assert folio["total_paid"] == 700.5
    assert folio["balance_due"] == -90.51  # 超付（负余额原样返回）
    r = client.patch(f"/api/reservations/{res['id']}/paid-total", headers=tok,
                     json={"amount": 609.99, "method": "cash"})
    assert r.status_code == 200, r.text
    folio = client.get(f"/api/reservations/{res['id']}/folio", headers=tok).json()
    assert folio["total_paid"] == 609.99

    # 日志金额统一两位小数格式
    logs = client.get(f"/api/reservations/{res['id']}/logs", headers=tok).json()
    summaries = [x["summary"] for x in logs]
    assert any("入住实收 ¥100.55" in s for s in summaries)
    assert any("收款 ¥509.44" in s for s in summaries)
    assert any("更正实收 ¥609.99→¥700.50（补收 ¥90.51" in s for s in summaries)
    assert any("更正实收 ¥700.50→¥609.99（冲减 ¥90.51，无退款凭证）" in s for s in summaries)

    # 钟点房：单价 45.5 × 4 小时 = 182.00（显式传协议价放行）
    t2 = next(x for x in types if x["name"] == "大床房")
    av2 = client.get(
        f"/api/rooms/available?room_type_id={t2['id']}&check_in={cin}&check_out={cout}"
        f"&include_dirty=1&allow_prev_guest=1", headers=tok).json()
    idle2 = [x for x in av2 if x["status"] in ("vacant_clean", "vacant_dirty")]
    assert idle2, "大床房无可用空房"
    room2 = idle2[0]
    r = client.post("/api/reservations", headers=tok, json={
        "guest_name": "小数钟点客", "check_in": cin, "check_out": cout,
        "room_id": room2["id"], "stay_type": "hourly", "hours": 4, "rate": 45.5,
        "status": "confirmed"})
    assert r.status_code == 200, r.text
    res2 = r.json()
    assert res2["rate"] == 45.5
    folio2 = client.get(f"/api/reservations/{res2['id']}/folio", headers=tok).json()
    assert folio2["items"][0]["description"] == "钟点房费 · 4 小时 × ¥45.50"
    assert folio2["total_charge"] == 182.0


def test_hourly_price_is_editable():
    """钟点房价可议价：reservations.rate 是「每小时单价」，账目 = hours × rate。
    前端把「整单总额 ÷ 小时数」折算成 rate 提交（曾按天数折算导致 4h ¥200 记成 ¥800）。"""
    from datetime import date, timedelta

    from app.routers.auth import _login_attempts

    _login_attempts.clear()
    h = _headers(_login("wanglin")["token"])  # 房型管理限管理员
    cin = date.today().isoformat()
    cout = (date.today() + timedelta(days=1)).isoformat()
    types = {t["name"]: t for t in client.get("/api/room-types", headers=h).json()}

    def pick(type_name):
        t = types[type_name]
        av = client.get(
            f"/api/rooms/available?room_type_id={t['id']}&check_in={cin}&check_out={cout}"
            f"&include_dirty=1&allow_prev_guest=1", headers=h).json()
        idle = [x for x in av if x["status"] in ("vacant_clean", "vacant_dirty")]
        assert idle, f"{type_name} 无可用空房"
        # 依次取用，避免本测试内两单抢同一间房
        pick.used = getattr(pick, "used", set())
        for x in idle:
            if x["id"] not in pick.used:
                pick.used.add(x["id"])
                return x
        raise AssertionError("可用房已耗尽")

    # 房型基准钟点价 45/小时；议价到 50/小时（4 小时整单 ¥200 → rate = 200 ÷ 4 = 50）
    room = pick("大床房")
    assert types["大床房"]["hourly_price"] == 45.0
    # 档位读回：大床房 5 档（price = 该时长整单总价）
    assert [t["hours"] for t in types["大床房"]["hourly_rates"]] == [2, 3, 4, 6, 8]
    assert types["大床房"]["hourly_rates"][0] == {"id": types["大床房"]["hourly_rates"][0]["id"], "hours": 2, "price": 80.0}
    r = client.post("/api/reservations", headers=h, json={
        "guest_name": "议价钟点客", "check_in": cin, "check_out": cout,
        "room_id": room["id"], "stay_type": "hourly", "hours": 4, "rate": 50,
        "status": "confirmed",
    })
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["stay_type"] == "hourly" and res["hours"] == 4
    assert res["rate"] == 50.0           # 存的是每小时单价，不是整单总额
    folio = client.get(f"/api/reservations/{res['id']}/folio", headers=h).json()
    assert folio["items"][0]["description"] == "钟点房费 · 4 小时 × ¥50.00"
    assert folio["total_charge"] == 200.0   # 用户填的整单总额原样入账

    # 议价低于系统价同样放行（钟点价可下调，如协议客）
    room2 = pick("大床房")
    r = client.post("/api/reservations", headers=h, json={
        "guest_name": "协议钟点客", "check_in": cin, "check_out": cout,
        "room_id": room2["id"], "stay_type": "hourly", "hours": 2, "rate": 30,
        "status": "confirmed",
    })
    assert r.status_code == 200, r.text
    res2 = r.json()
    assert res2["rate"] == 30.0
    folio2 = client.get(f"/api/reservations/{res2['id']}/folio", headers=h).json()
    assert folio2["total_charge"] == 60.0    # 2 小时 × 30

    # 未配钟点价的房型仍不可按钟点售卖（铁律不因议价放开）
    room3 = pick("观景大床房")
    r = client.post("/api/reservations", headers=h, json={
        "guest_name": "无钟点价客", "check_in": cin, "check_out": cout,
        "room_id": room3["id"], "stay_type": "hourly", "hours": 4, "rate": 50,
        "status": "confirmed",
    })
    assert r.status_code == 400
    assert "未配置钟点价" in r.json()["detail"]


def test_room_type_hourly_tiers_crud():
    """房型多档钟点价：CRUD 读回 + PATCH 全量替换（整表 delete+insert）+ 校验守卫 + 删除级联（冒烟 26 项）。"""
    from app.routers.auth import _login_attempts

    _login_attempts.clear()
    h = _headers(_login("wanglin")["token"])  # 房型管理限管理员

    # ① 建房型带 3 档 → 读回一致
    r = client.post("/api/room-types", headers=h, json={
        "name": "档位测试房", "base_price": 300,
        "hourly_rates": [{"hours": 2, "price": 80}, {"hours": 3, "price": 90}, {"hours": 5, "price": 140}]})
    assert r.status_code == 200, r.text
    t = r.json()
    assert [(x["hours"], x["price"]) for x in t["hourly_rates"]] == [(2, 80.0), (3, 90.0), (5, 140.0)]
    tid = t["id"]

    # ② PATCH 全量替换档位（2 档替 3 档）：旧档删、新档在
    r = client.patch(f"/api/room-types/{tid}", headers=h, json={
        "name": "档位测试房", "base_price": 300,
        "hourly_rates": [{"hours": 4, "price": 120}, {"hours": 8, "price": 200}]})
    assert r.status_code == 200, r.text
    assert sorted((x["hours"], x["price"]) for x in r.json()["hourly_rates"]) == [(4, 120.0), (8, 200.0)]

    # ③ 守卫：同房型小时重复 → 400；hours 越界 → 400；price ≤ 0 → 400
    r = client.patch(f"/api/room-types/{tid}", headers=h, json={
        "name": "档位测试房", "base_price": 300,
        "hourly_rates": [{"hours": 4, "price": 120}, {"hours": 4, "price": 150}]})
    assert r.status_code == 400 and "重复" in r.json()["detail"]
    r = client.patch(f"/api/room-types/{tid}", headers=h, json={
        "name": "档位测试房", "base_price": 300,
        "hourly_rates": [{"hours": 13, "price": 120}]})
    assert r.status_code == 400 and "1–12" in r.json()["detail"]
    r = client.patch(f"/api/room-types/{tid}", headers=h, json={
        "name": "档位测试房", "base_price": 300,
        "hourly_rates": [{"hours": 3, "price": 0}]})
    assert r.status_code == 400 and "大于 0" in r.json()["detail"]

    # ④ 开单默认价命中档位：4 小时精确档 ¥120 → rate = 120 ÷ 4 = 30；5 小时未命中回落最大档折合 200÷8×5 = 125
    # 先给该房型建一间客房（新建房型默认无房）
    r = client.post("/api/rooms", headers=h, json={
        "room_number": "99701", "floor": 9, "room_type_id": tid})
    assert r.status_code == 200, r.text
    rid = r.json()["id"]
    from datetime import date, timedelta
    cin = date.today().isoformat()
    cout = (date.today() + timedelta(days=1)).isoformat()
    r = client.post("/api/reservations", headers=h, json={
        "guest_name": "档位客", "check_in": cin, "check_out": cout,
        "room_id": rid, "stay_type": "hourly", "hours": 4, "status": "confirmed"})
    assert r.status_code == 200, r.text
    assert r.json()["rate"] == 30.0
    folio = client.get(f"/api/reservations/{r.json()['id']}/folio", headers=h).json()
    assert folio["items"][0]["description"] == "钟点房费 · 4 小时 × ¥30.00"
    assert folio["total_charge"] == 120.0
    r = client.post("/api/rooms", headers=h, json={
        "room_number": "99702", "floor": 9, "room_type_id": tid})
    assert r.status_code == 200, r.text
    rid2 = r.json()["id"]
    r = client.post("/api/reservations", headers=h, json={
        "guest_name": "档位客2", "check_in": cin, "check_out": cout,
        "room_id": rid2, "stay_type": "hourly", "hours": 5, "status": "confirmed"})
    assert r.status_code == 200, r.text
    assert r.json()["rate"] == 25.0  # 未命中 → 最大档(8h ¥200)折合 25/h，5 小时总价 = 5 × 25 = 125
    folio2 = client.get(f"/api/reservations/{r.json()['id']}/folio", headers=h).json()
    assert folio2["total_charge"] == 125.0

    # ⑤ 档位全删 = 不支持钟点：显式传价也 400（新房间，避开前两单的整日占用）
    r = client.patch(f"/api/room-types/{tid}", headers=h, json={
        "name": "档位测试房", "base_price": 300, "hourly_rates": []})
    assert r.status_code == 200, r.text
    assert r.json()["hourly_rates"] == []
    r = client.post("/api/rooms", headers=h, json={
        "room_number": "99703", "floor": 9, "room_type_id": tid})
    assert r.status_code == 200, r.text
    rid3 = r.json()["id"]
    r = client.post("/api/reservations", headers=h, json={
        "guest_name": "档位客3", "check_in": cin, "check_out": cout,
        "room_id": rid3, "stay_type": "hourly", "hours": 4, "rate": 50, "status": "confirmed"})
    assert r.status_code == 400 and "未配置钟点价" in r.json()["detail"]

    # ⑥ 删除房型：档位随级联清掉。房型下有客房（9901，有预订历史）会 400，先走「档位清空 = 不支持」
    # 的兜底验证（⑤ 已覆盖），这里直接删 9901 会因预订历史被拒——改用「删档位后房型仍可正常删」
    # 的路径：删掉 9901 的预订（cancelled 不上房态盘）→ 删客房 → 删房型 → 库内档位应为 0
    res_list = client.get("/api/reservations", headers=h).json()
    for rr in res_list:
        if rr.get("room_id") in (rid, rid2, rid3) and rr["status"] in ("pending", "confirmed"):
            client.post(f"/api/reservations/{rr['id']}/cancel", headers=h)
    from app.models import FolioItem, HourlyRate, Payment, Reservation as ResM, Room as RoomM
    from app.db import SessionLocal
    db = SessionLocal()
    try:
        # 客房 9901/9902 已有预订历史（cancelled 也算），SQLite 开启 FK 后需按外键顺序清理测试记录
        test_rids = [row[0] for row in db.query(ResM.id).filter(ResM.room_type_id == tid).all()]
        if test_rids:
            db.query(FolioItem).filter(FolioItem.reservation_id.in_(test_rids)).delete(synchronize_session=False)
            db.query(Payment).filter(Payment.reservation_id.in_(test_rids)).delete(synchronize_session=False)
            db.query(ResM).filter(ResM.id.in_(test_rids)).delete(synchronize_session=False)
        db.query(RoomM).filter(RoomM.id.in_([rid, rid2, rid3])).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()
    r = client.delete(f"/api/room-types/{tid}", headers=h)
    assert r.status_code == 200
    db = SessionLocal()
    try:
        assert db.query(HourlyRate).filter(HourlyRate.room_type_id == tid).count() == 0
    finally:
        db.close()


def test_chain_merge():
    """连住合并：开单自动并入 + 存量手动合并 + 房费行收拢（冒烟 25 项）。

    自动并入：同客/同来源/同房/日期首尾相接 → 不新建订单，扩住期并追加房费（原价保留）。
    守卫：不同客人 / 不同来源 / 有断档 / 钟点房 / 已退房 → 仍各自建单。
    手动合并：保留最早那笔，房费/收款/日志迁移后删除其余；不连续、重复合并、已退房 → 400。
    改期收拢：合并单拖动改期后 room_charge 只剩一条且 = 新 rate × 晚数（不双计）。"""
    from datetime import date, timedelta

    from app.routers.auth import _login_attempts

    _login_attempts.clear()
    h = _headers(_login("wanglin")["token"])  # 房型管理限管理员
    d0 = date.today() + timedelta(days=40)          # 远离种子数据，避免撞占房
    iso = lambda n: (d0 + timedelta(days=n)).isoformat()
    types = {t["name"]: t for t in client.get("/api/room-types", headers=h).json()}
    channels = {c["name"]: c["id"] for c in client.get("/api/channels", headers=h).json()}
    mt = channels["美团"]

    def free_room(type_id, cin, cout):
        av = client.get(
            f"/api/rooms/available?room_type_id={type_id}&check_in={cin}&check_out={cout}"
            f"&include_dirty=1&allow_prev_guest=1", headers=h).json()
        idle = [x for x in av if x["status"] in ("vacant_clean", "vacant_dirty")]
        assert idle, "无可用空房"
        return idle[0]

    def book(name, cin, cout, room_id, rate=None, channel_id=None, stay_type="normal", hours=0):
        body = {"guest_name": name, "check_in": cin, "check_out": cout,
                "room_id": room_id, "status": "confirmed", "stay_type": stay_type}
        if rate is not None:
            body["rate"] = rate
        if channel_id:
            body["channel_id"] = channel_id
        if hours:
            body["hours"] = hours
        return client.post("/api/reservations", headers=h, json=body)

    def count(name):
        rows = client.get(f"/api/reservations?q={name}", headers=h).json()
        return [x for x in rows if x["guest_name"] == name]

    # ---------- ① 自动并入（接在后面）：两晚不同价也照并 ----------
    room = free_room(types["大床房"]["id"], iso(0), iso(1))
    r1 = book("连住甲", iso(0), iso(1), room["id"], rate=150, channel_id=mt)
    assert r1.status_code == 200, r1.text
    first = r1.json()
    assert first["merged"] is False and first["room_charge_total"] == 150.0
    assert len(count("连住甲")) == 1

    r2 = book("连住甲", iso(1), iso(2), room["id"], rate=180, channel_id=mt)
    assert r2.status_code == 200, r2.text
    merged = r2.json()
    assert merged["merged"] is True
    assert merged["id"] == first["id"]              # 没有新建订单，沿用它
    assert merged["code"] == first["code"]
    assert merged["check_out"] == iso(2)
    assert merged["nights"] == 2
    assert merged["room_charge_total"] == 330.0     # 150 + 180（两段原价相加）
    assert len(count("连住甲")) == 1
    folio = client.get(f"/api/reservations/{first['id']}/folio", headers=h).json()
    descs = [x["description"] for x in folio["items"] if x["category"] == "room_charge"]
    assert len(descs) == 2 and descs[0].startswith("房费") and descs[1].startswith("续住房费")
    logs = client.get(f"/api/reservations/{first['id']}/logs", headers=h).json()
    assert any(o["action"] == "reservation_merge" for o in logs)

    # ---------- ② 已入住后开相邻一晚：按延住并入 ----------
    # 入住有「入住日当天方可办理」门槛（规则 9）→ 在住场景必须用今天的日期
    t0 = date.today()
    t = lambda n: (t0 + timedelta(days=n)).isoformat()
    room_b = free_room(types["大床房"]["id"], t(0), t(1))
    rb = book("连住乙", t(0), t(1), room_b["id"], rate=200, channel_id=mt)
    bid = rb.json()["id"]
    r = client.post(f"/api/reservations/{bid}/check-in", headers=h,
                    json={"room_id": room_b["id"], "amount_received": 200})
    assert r.status_code == 200, r.text
    rb2 = book("连住乙", t(1), t(2), room_b["id"], rate=200, channel_id=mt)
    assert rb2.status_code == 200, rb2.text
    assert rb2.json()["merged"] is True
    assert rb2.json()["id"] == bid
    assert rb2.json()["status"] == "checked_in"     # 不被降级
    assert rb2.json()["check_out"] == t(2)
    folio_b = client.get(f"/api/reservations/{bid}/folio", headers=h).json()
    assert any(x["description"].startswith("延住房费") for x in folio_b["items"])
    assert folio_b["total_charge"] == 400.0          # 200 + 200

    # ---------- ③ 守卫：不同来源 / 不同客人 / 有断档 → 仍各自建单 ----------
    room_c = free_room(types["大床房"]["id"], iso(0), iso(1))
    c1 = book("连住丙", iso(0), iso(1), room_c["id"], rate=120, channel_id=mt).json()
    c2 = book("连住丙", iso(1), iso(2), room_c["id"], rate=120,
              channel_id=channels["携程"])
    assert c2.status_code == 200 and c2.json()["merged"] is False
    assert c2.json()["id"] != c1["id"]
    c3 = book("连住丁", iso(2), iso(3), room_c["id"], rate=120, channel_id=mt)
    assert c3.status_code == 200 and c3.json()["merged"] is False
    # 有断档（iso(3)–iso(4) 与丙的 iso(0)–iso(2) 不接）
    room_d = free_room(types["大床房"]["id"], iso(5), iso(6))
    d1 = book("连住戊", iso(5), iso(6), room_d["id"], rate=120, channel_id=mt).json()
    d2 = book("连住戊", iso(7), iso(8), room_d["id"], rate=120, channel_id=mt)
    assert d2.status_code == 200 and d2.json()["merged"] is False
    assert d2.json()["id"] != d1["id"]
    # 钟点房不参与并入（同客同房相邻也不并）
    room_e = free_room(types["大床房"]["id"], iso(10), iso(11))
    e1 = book("连住己", iso(10), iso(11), room_e["id"], channel_id=mt,
              stay_type="hourly", hours=2).json()
    e2 = book("连住己", iso(11), iso(12), room_e["id"], channel_id=mt,
              stay_type="hourly", hours=2)
    assert e2.status_code == 200 and e2.json()["merged"] is False
    assert e2.json()["id"] != e1["id"]
    # 已退房的单不再吸收新人（历史账目口径不动）
    room_f = free_room(types["双床房"]["id"], t(0), t(1))
    f1 = book("连住庚", t(0), t(1), room_f["id"], rate=100, channel_id=mt).json()  # noqa: F841
    r = client.post(f"/api/reservations/{f1['id']}/check-in", headers=h,
                    json={"room_id": room_f["id"], "amount_received": 0})
    assert r.status_code == 200, r.text
    r = client.post(f"/api/reservations/{f1['id']}/check-out", headers=h,
                    json={"force": True, "payments": []})
    assert r.status_code == 200, r.text
    f2_resp = book("连住庚", t(1), t(2), room_f["id"], rate=100, channel_id=mt)
    assert f2_resp.status_code == 200, f2_resp.text
    f2 = f2_resp.json()
    assert f2["merged"] is False and f2["id"] != f1["id"]

    # ---------- ④ 手动合并存量：逐笔三晚（PATCH 把日期错开，绕开自动并入） ----------
    room_g = free_room(types["双床房"]["id"], iso(20), iso(21))
    g1 = book("连住辛", iso(20), iso(21), room_g["id"], rate=110, channel_id=mt).json()
    g2 = book("连住辛", iso(22), iso(23), room_g["id"], rate=110, channel_id=mt).json()
    g3 = book("连住辛", iso(24), iso(25), room_g["id"], rate=140, channel_id=mt).json()
    assert len({g1["id"], g2["id"], g3["id"]}) == 3
    # 先给 g2 收一笔款，验证款项迁移
    r = client.post(f"/api/reservations/{g2['id']}/payments", headers=h,
                    json={"method": "cash", "amount": 50, "remark": "合并前预收"})
    assert r.status_code == 200, r.text
    # 改成首尾相接（PATCH 不触发自动并入）
    r = client.patch(f"/api/reservations/{g1['id']}", headers=h,
                     json={"check_in": iso(20), "check_out": iso(21)})
    assert r.status_code == 200, r.text
    r = client.patch(f"/api/reservations/{g2['id']}", headers=h,
                     json={"check_in": iso(21), "check_out": iso(22)})
    assert r.status_code == 200, r.text
    r = client.patch(f"/api/reservations/{g3['id']}", headers=h,
                     json={"check_in": iso(22), "check_out": iso(23)})
    assert r.status_code == 200, r.text
    # 断档守卫：只并前两笔 + 第三笔（工单 20–22 与 22–23 相邻，先验证不连续场景）
    r = client.post("/api/reservations/merge-chain", headers=h,
                    json={"ids": [g1["id"], g3["id"]]})
    assert r.status_code == 400 and "不连续" in r.json()["detail"]
    # 正常合并三笔
    r = client.post("/api/reservations/merge-chain", headers=h,
                    json={"ids": [g3["id"], g1["id"], g2["id"]]})   # 乱序传入也应正确排序
    assert r.status_code == 200, r.text
    keep = r.json()
    assert keep["id"] == g1["id"] and keep["code"] == g1["code"]
    assert keep["check_in"] == iso(20) and keep["check_out"] == iso(23)
    assert keep["nights"] == 3
    assert keep["room_charge_total"] == 360.0        # 110 + 110 + 140
    assert keep["merged"] is True
    folio = client.get(f"/api/reservations/{g1['id']}/folio", headers=h).json()
    assert len([x for x in folio["items"] if x["category"] == "room_charge"]) == 3
    assert folio["total_paid"] == 50.0               # 收款已迁到存活单
    for gone in (g2, g3):
        assert client.get(f"/api/reservations/{gone['id']}", headers=h).status_code == 404
    logs = client.get(f"/api/reservations/{g1['id']}/logs", headers=h).json()
    merge_logs = [o for o in logs if o["action"] == "reservation_merge"]
    assert len(merge_logs) == 1 and g2["code"] in merge_logs[0]["summary"]
    # 日志也迁移了：被并单的创建日志现在挂在存活单下
    assert any("创建预订" in o["summary"] for o in logs)
    assert any(o["action"] == "payment" for o in logs)
    # 重复合并：只剩一笔 → 400
    r = client.post("/api/reservations/merge-chain", headers=h,
                    json={"ids": [g1["id"]]})
    assert r.status_code == 400
    # 已退房的链不可合并
    assert client.post("/api/reservations/merge-chain", headers=h,
                       json={"ids": [f1["id"], f2["id"]]}).status_code == 400

    # ---------- ⑤ 合并单改期：房费行收拢为一条，不双计 ----------
    r = client.patch(f"/api/reservations/{g1['id']}", headers=h,
                     json={"check_in": iso(20), "check_out": iso(22)})
    assert r.status_code == 200, r.text
    folio = client.get(f"/api/reservations/{g1['id']}/folio", headers=h).json()
    fees = [x for x in folio["items"] if x["category"] == "room_charge"]
    assert len(fees) == 1, f"房费行应收拢为一条，实际 {len(fees)} 条"
    assert fees[0]["amount"] == 220.0                # 2 晚 × 110（rate 未改）
    assert folio["total_charge"] == 220.0

    # ---------- ⑥ 跨店隔离：另一家店的员工看不到 / 合不了本店的单（404） ----------
    hotels = client.get("/api/hotels", headers=_headers(_login("admin")["token"])).json()
    mogan = next(x for x in hotels if "莫干山店" in x["name"])
    h2 = _headers(_login("xumin")["token"])
    assert client.post("/api/reservations/merge-chain", headers=h2,
                       json={"ids": [g1["id"], g2["id"]]}).status_code == 404


def test_hourly_overtime_alert():
    """钟点房到时提醒：actual_check_in 生命周期 + board 超时字段 + /overtime 端点"""
    from datetime import date, datetime, timedelta

    from app.models import Reservation

    tok = _login("zhouqi")["token"]
    h = _headers(tok)
    types = {t["name"]: t for t in client.get("/api/room-types", headers=h).json()}
    cin = date.today().isoformat()
    cout = (date.today() + timedelta(days=1)).isoformat()

    def pick(type_name):
        t = types[type_name]
        av = client.get(
            f"/api/rooms/available?room_type_id={t['id']}&check_in={cin}&check_out={cout}"
            f"&include_dirty=1&allow_prev_guest=1", headers=h).json()
        idle = [x for x in av if x["status"] in ("vacant_clean", "vacant_dirty")]
        assert idle, f"{type_name} 无可用空房"
        return idle[0]

    room = pick("双床房")  # 大床房空位被前面的测试耗尽，双床房同样配了钟点档位
    r = client.post("/api/reservations", headers=h, json={
        "guest_name": "到时客", "check_in": cin, "check_out": cout,
        "room_id": room["id"], "stay_type": "hourly", "hours": 3, "status": "confirmed",
    })
    assert r.status_code == 200, r.text
    res_id = r.json()["id"]

    # 入住 → actual_check_in 写入 = now，此时未超时
    assert client.post(f"/api/reservations/{res_id}/check-in", headers=h,
                       json={"room_id": room["id"]}).status_code == 200
    board = client.get(f"/api/rooms/board?start={cin}&days=1", headers=h).json()
    blk = next(b for grp in board["groups"] for room_ in grp["rooms"]
               for b in room_["blocks"] if b["id"] == res_id)
    assert blk["overtime_minutes"] == 0
    # 应退时刻 = 入住时刻 + 购买小时数（不用 startswith(cin) 锚定：晚间入住 +3h 会跨过午夜）
    due_dt = datetime.fromisoformat(blk["due_at"])
    checkin_dt = datetime.fromisoformat(blk["check_in_at"])
    assert (due_dt - checkin_dt).total_seconds() == 3 * 3600

    # 回拨入住时刻 4 小时 → 超时约 60 分钟：board 超时字段 + /overtime 端点命中
    db = SessionLocal()
    db.query(Reservation).filter(Reservation.id == res_id).update(
        {"actual_check_in": datetime.now() - timedelta(hours=4)})
    db.commit()
    db.close()
    board = client.get(f"/api/rooms/board?start={cin}&days=1", headers=h).json()
    blk = next(b for grp in board["groups"] for room_ in grp["rooms"]
               for b in room_["blocks"] if b["id"] == res_id)
    assert 55 <= blk["overtime_minutes"] <= 70
    ot = client.get("/api/reservations/overtime", headers=h).json()
    hit = next((x for x in ot if x["reservation_id"] == res_id), None)
    assert hit is not None
    assert hit["room_number"] == room["room_number"] and hit["hours"] == 3
    assert 55 <= hit["overtime_minutes"] <= 70
    assert hit["due_at"].startswith(cin)

    # 撤销入住 → 时刻清空，退出超时列表
    assert client.post(f"/api/reservations/{res_id}/undo-check-in", headers=h).status_code == 200
    ot = client.get("/api/reservations/overtime", headers=h).json()
    assert all(x["reservation_id"] != res_id for x in ot)
    db = SessionLocal()
    assert db.get(Reservation, res_id).actual_check_in is None
    db.close()

    # 再入住 → 时刻重新写入（= now，未超时）；再退房 → 退出列表
    assert client.post(f"/api/reservations/{res_id}/check-in", headers=h,
                       json={"room_id": room["id"]}).status_code == 200
    ot = client.get("/api/reservations/overtime", headers=h).json()
    assert all(x["reservation_id"] != res_id for x in ot)
    assert client.post(f"/api/reservations/{res_id}/check-out", headers=h,
                       json={"force": True}).status_code == 200
    ot = client.get("/api/reservations/overtime", headers=h).json()
    assert all(x["reservation_id"] != res_id for x in ot)

    # 种子的超时演示单（301）应出现在超时列表里（seed 相对 now 回溯 140 分钟）
    seeded = [x for x in client.get("/api/reservations/overtime", headers=h).json()]
    assert any(x["room_number"] == "301" for x in seeded)


def test_pending_reservation_edit():
    """编辑预订（pending/confirmed）：姓名/手机号/来源/备注 + 天数混合提交；
    姓名电话同步客户档案（历史跟随）、手机号同店撞档 400、checked_out 仍 400"""
    from datetime import date, timedelta

    tok = _login("zhouqi")["token"]
    h = _headers(tok)
    cin = (date.today() + timedelta(days=30)).isoformat()

    # 建一张待确认单（按房型，不锁房号；13900003 号段未被他测占用）
    r = client.post("/api/reservations", headers=h, json={
        "guest_name": "编辑客甲", "guest_phone": "13900003111",
        "check_in": cin, "check_out": (date.today() + timedelta(days=32)).isoformat(),
        "room_type_id": 1, "status": "pending"})
    assert r.status_code == 200, r.text
    res = r.json()
    res_id = res["id"]
    assert res["status"] == "pending"

    # 建另一张老客档案占住手机号（同店撞档用）
    r = client.post("/api/guests", headers=h, json={"name": "编辑老客", "phone": "13900003222"})
    assert r.status_code == 200, r.text

    # pending 一次提交：姓名 / 手机号（撞档 → 400）
    r = client.patch(f"/api/reservations/{res_id}", headers=h,
                     json={"guest_phone": "13900003222"})
    assert r.status_code == 400 and "手机号已属于客户档案" in r.json()["detail"]
    r = client.patch(f"/api/reservations/{res_id}", headers=h,
                     json={"guest_name": "  "})
    assert r.status_code == 400 and "客人姓名不能为空" in r.json()["detail"]
    # 渠道不存在 → 400
    r = client.patch(f"/api/reservations/{res_id}", headers=h, json={"channel_id": 99999})
    assert r.status_code == 400 and "来源渠道不存在" in r.json()["detail"]

    # 混合提交：姓名 / 手机号 / 天数 / 备注 / 来源（改动都生效，档案同步）
    chans = client.get("/api/channels", headers=h).json()
    ch_id = chans[0]["id"]
    new_out = (date.today() + timedelta(days=33)).isoformat()
    r = client.patch(f"/api/reservations/{res_id}", headers=h, json={
        "guest_name": "编辑客甲改", "guest_phone": "13900003112",
        "check_out": new_out, "notes": "改签：高楼层", "channel_id": ch_id})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["guest_name"] == "编辑客甲改" and out["guest_phone"] == "13900003112"
    assert out["check_out"] == new_out and out["nights"] == 3
    assert out["notes"] == "改签：高楼层" and out["channel_id"] == ch_id
    # 档案同步：按新手机号能搜到改名后的档案（历史跟随）
    g = client.get("/api/guests?q=13900003112", headers=h).json()
    assert any(x["name"] == "编辑客甲改" for x in g)
    # 房费账目按新晚数重算为一条（2 晚 → 3 晚）
    folio = client.get(f"/api/reservations/{res_id}/folio", headers=h).json()
    fees = [x for x in folio["items"] if x["category"] == "room_charge"]
    assert len(fees) == 1 and fees[0]["amount"] == out["room_charge_total"]

    # 操作日志：编辑预订 + 变更摘要
    logs = client.get(f"/api/reservations/{res_id}/logs", headers=h).json()
    assert any(l["action"] == "reservation_move" and "姓名 编辑客甲→编辑客甲改" in l["summary"]
               and "手机号 13900003111→13900003112" in l["summary"] for l in logs)

    # confirmed 状态同样可编辑
    r = client.post(f"/api/reservations/{res_id}/confirm", headers=h)
    assert r.status_code == 200, r.text
    r = client.patch(f"/api/reservations/{res_id}", headers=h, json={"notes": "已确认后补充备注"})
    assert r.status_code == 200 and r.json()["notes"] == "已确认后补充备注"

    # checked_out 仍不可调整
    r = client.post(f"/api/reservations/{res_id}/cancel", headers=h)
    assert r.status_code == 200, r.text  # cancelled 也不可
    r = client.patch(f"/api/reservations/{res_id}", headers=h, json={"notes": "x"})
    assert r.status_code == 400 and "当前状态不可调整" in r.json()["detail"]


def test_multi_hotel_staff_binding():
    """多店绑定：建号绑 2 店 → 直登默认主店 → 切店访问 B 店（resolve + can_access_hotel）
    → 减绑后 B 店 404 → 酒店 admin 越权绑他店 400"""
    from datetime import date

    from app.routers.auth import _login_attempts
    _login_attempts.clear()
    admin = _headers(_login("admin")["token"])
    hotels = client.get("/api/hotels", headers=admin).json()
    west = next(x for x in hotels if "西湖店" in x["name"])
    mogan = next(x for x in hotels if "莫干山店" in x["name"])

    # 超级管理员建号：绑定 2 店（第一个 = 主店西湖）
    r = client.post("/api/users", headers=admin, json={
        "name": "多店客", "username": "duodian", "password": "123456",
        "role": "receptionist", "hotel_ids": [west["id"], mogan["id"]]})
    assert r.status_code == 200, r.text
    u = r.json()
    assert [x["id"] for x in u["hotels"]] == [west["id"], mogan["id"]]
    assert u["hotel_id"] == west["id"]  # 主店 = 第一个

    # 直登：默认主店，hotel_ids 含两店
    d = _login("duodian")
    assert d["user"]["hotel_id"] == west["id"]
    assert d["user"]["hotel_ids"] == [west["id"], mogan["id"]]
    h2 = _headers(d["token"])

    # GET /api/hotels 恰好两家（绑定集合过滤）
    r = client.get("/api/hotels", headers=h2)
    assert sorted(x["id"] for x in r.json()) == sorted([west["id"], mogan["id"]])

    # 显式切店访问 B 店 board（resolve_hotel_id 放行绑定集合内的店）
    cin = date.today().isoformat()
    r = client.get(f"/api/rooms/board?start={cin}&days=1&hotel_id={mogan['id']}", headers=h2)
    assert r.status_code == 200, r.text

    # 切店后 B 店详情类端点可访问（can_access_hotel 放行）——先由 B 店管理员建一笔预订
    tok_m = _headers(_login("xumin")["token"])  # B 店（莫干山）酒店管理员
    from datetime import timedelta
    types_m = client.get("/api/room-types", headers=tok_m).json()
    t_big = next(t for t in types_m if t["name"] == "大床房")
    r = client.post("/api/reservations", headers=tok_m, json={
        "guest_name": "莫干客", "guest_phone": "13755556666",
        "check_in": cin, "check_out": (date.today() + timedelta(days=1)).isoformat(),
        "room_type_id": t_big["id"], "status": "confirmed",
    })
    assert r.status_code == 200, r.text
    rid = r.json()["id"]
    r = client.get(f"/api/reservations/{rid}", headers=h2)
    assert r.status_code == 200, r.text

    # 越权店（千岛湖）：筹备中（is_active=False）默认拦建单 400；启用后建一笔预订，越权员工取详情应 404
    qiandao = next(x for x in hotels if "千岛湖店" in x["name"])
    types_q = client.get(f"/api/room-types?hotel_id={qiandao['id']}", headers=admin).json()
    t_big_q = next(t for t in types_q if t["name"] == "大床房")
    r_prep = client.post(f"/api/reservations?hotel_id={qiandao['id']}", headers=admin, json={
        "guest_name": "千岛客", "guest_phone": "13755557777",
        "check_in": cin, "check_out": (date.today() + timedelta(days=1)).isoformat(),
        "room_type_id": t_big_q["id"], "status": "confirmed",
    })
    assert r_prep.status_code == 400
    assert client.patch(f"/api/hotels/{qiandao['id']}", headers=admin, json={"is_active": True}).status_code == 200
    r = client.post(f"/api/reservations?hotel_id={qiandao['id']}", headers=admin, json={
        "guest_name": "千岛客", "guest_phone": "13755557777",
        "check_in": cin, "check_out": (date.today() + timedelta(days=1)).isoformat(),
        "room_type_id": t_big_q["id"], "status": "confirmed",
    })
    assert r.status_code == 200, r.text
    rid_q = r.json()["id"]
    assert client.patch(f"/api/hotels/{qiandao['id']}", headers=admin, json={"is_active": False}).status_code == 200
    r = client.get(f"/api/reservations/{rid_q}", headers=h2)
    assert r.status_code == 404  # 未绑定的店 → can_access_hotel 拒绝

    # 减绑到单店：B 店下线
    r = client.patch(f"/api/users/{u['id']}", headers=admin, json={"hotel_ids": [west["id"]]})
    assert r.status_code == 200, r.text
    assert [x["id"] for x in r.json()["hotels"]] == [west["id"]]
    r = client.get(f"/api/reservations/{rid}", headers=h2)
    assert r.status_code == 404  # 原本可访问的莫干山预订，减绑后 404

    # 主店顺延：把西湖从集合里拿掉 → 主店变莫干山
    r = client.patch(f"/api/users/{u['id']}", headers=admin, json={"hotel_ids": [mogan["id"]]})
    assert r.status_code == 200, r.text
    assert r.json()["hotel_id"] == mogan["id"]
    d2 = _login("duodian")
    assert d2["user"]["hotel_name"].endswith("莫干山店")

    # 酒店 admin 建号越权绑他店 → 400；员工列表带绑定集合
    wanglin = _headers(_login("wanglin")["token"])
    r = client.post("/api/users", headers=wanglin, json={
        "name": "越权客", "username": "yuequan", "password": "123456",
        "role": "receptionist", "hotel_ids": [west["id"], mogan["id"]]})
    assert r.status_code == 400
    users = client.get("/api/users", headers=admin).json()
    duodian = next(x for x in users if x["username"] == "duodian")
    assert [x["id"] for x in duodian["hotels"]] == [mogan["id"]]


def test_advance_payment():
    """预订阶段提前收款（押金/预付款）：创建时随单收款 + 事后收款 + paid_total 外显
    + 删款全状态放行 + 取消清除亮金额；confirmed 同验"""
    from datetime import date, timedelta

    tok = _login("zhouqi")["token"]
    h = _headers(tok)
    cin = (date.today() + timedelta(days=40)).isoformat()
    cout = (date.today() + timedelta(days=42)).isoformat()

    # 1) 创建时随单收押金 500（现金）：Payment 落账 + paid_total 外显 + 创建日志注明预收款
    r = client.post("/api/reservations", headers=h, json={
        "guest_name": "押金客", "guest_phone": "13900004111",
        "check_in": cin, "check_out": cout,
        "room_type_id": 1, "status": "pending",
        "deposit_amount": 500, "deposit_method": "cash", "deposit_remark": "代收押金"})
    assert r.status_code == 200, r.text
    res = r.json()
    rid = res["id"]
    assert res["status"] == "pending"
    assert res["paid_total"] == 500
    # balance_due = 应收 960（房型 1 · 2 晚 × 480）− 已收 500 = 460（res_out 钳 0 只对负值超收生效）
    assert res["balance_due"] == 460
    folio = client.get(f"/api/reservations/{rid}/folio", headers=h).json()
    assert folio["total_charge"] == 960 and folio["total_paid"] == 500
    assert folio["balance_due"] == 460
    assert len(folio["payments"]) == 1
    assert folio["payments"][0]["remark"] == "代收押金" and folio["payments"][0]["method"] == "cash"
    logs = client.get(f"/api/reservations/{rid}/logs", headers=h).json()
    assert any(l["action"] == "payment" and "预收款 ¥500.00" in l["summary"] and "代收押金" in l["summary"] for l in logs)
    assert any(l["action"] == "reservation_create" and "预收款 ¥500.00" in l["summary"] for l in logs)

    # 2) 事后再补收 300（微信）：＋收款端点对 pending 本就放行，paid_total 累加
    r = client.post(f"/api/reservations/{rid}/payments", headers=h,
                    json={"amount": 300, "method": "wechat", "remark": "补收订金"})
    assert r.status_code == 200, r.text
    assert r.json()["balance_due"] == 160
    r = client.get(f"/api/reservations/{rid}", headers=h)
    assert r.json()["paid_total"] == 800

    # 3) 删款全状态放行（pending 收错可直接删）：删掉 300 那笔
    pays = client.get(f"/api/reservations/{rid}/folio", headers=h).json()["payments"]
    pid = next(p["id"] for p in pays if p["amount"] == 300)
    r = client.delete(f"/api/reservations/{rid}/payments/{pid}", headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["balance_due"] == 460
    logs = client.get(f"/api/reservations/{rid}/logs", headers=h).json()
    assert any(l["action"] == "payment_delete" and "¥300.00" in l["summary"] and "补收订金" in l["summary"] for l in logs)

    # 4) 未启用收款方式 → 400
    r = client.post("/api/reservations", headers=h, json={
        "guest_name": "押金客二", "guest_phone": "13900004112",
        "check_in": cin, "check_out": cout, "room_type_id": 1,
        "deposit_amount": 100, "deposit_method": "nope"})
    assert r.status_code == 400

    # 5) deposit_amount<=0 视为未填：不写 Payment 也不打日志
    r = client.post("/api/reservations", headers=h, json={
        "guest_name": "押金客三", "guest_phone": "13900004113",
        "check_in": cin, "check_out": cout, "room_type_id": 1,
        "deposit_amount": 0})
    assert r.status_code == 200, r.text
    rid3 = r.json()["id"]
    assert r.json()["paid_total"] == 0
    folio3 = client.get(f"/api/reservations/{rid3}/folio", headers=h).json()
    assert folio3["payments"] == []

    # 6) confirmed 同验：创建时收全款 → 取消清除（日志亮金额）
    r = client.post("/api/reservations", headers=h, json={
        "guest_name": "预付客", "guest_phone": "13900004114",
        "check_in": cin, "check_out": cout,
        "room_type_id": 1, "status": "confirmed",
        "deposit_amount": 960, "deposit_method": "alipay", "deposit_remark": "预付全款"})
    assert r.status_code == 200, r.text
    rid4 = r.json()["id"]
    assert r.json()["paid_total"] == 960
    assert r.json()["balance_due"] == 0  # 960 − 960 = 0
    r = client.post(f"/api/reservations/{rid4}/cancel", headers=h)
    assert r.status_code == 200, r.text
    logs = client.get(f"/api/reservations/{rid4}/logs", headers=h).json()
    assert any(l["action"] == "reservation_cancel" and "清除已收款 ¥960.00" in l["summary"] for l in logs)
    folio4 = client.get(f"/api/reservations/{rid4}/folio", headers=h).json()
    assert folio4["total_paid"] == 0  # 取消清空全部款项

    # 清理：取消不影响（该测试只建了账号，没建预订）


def test_ota_order_sync():
    """美团插件同步：幂等建单、整段排房、多间均摊结算价、无房提醒、取消三态、取消后重推不复活"""
    from datetime import date, timedelta
    h = _headers(_login()["token"])
    meituan = next(c for c in client.get("/api/channels", headers=h).json() if c["name"] == "美团")
    rt = next(t for t in client.get("/api/room-types", headers=h).json() if t["name"] == "亲子房")
    cin = date.today() + timedelta(days=200)
    cout = cin + timedelta(days=2)
    body = {"channel_id": meituan["id"], "external_ref": "5044043434093207958", "guest_name": "刘新",
            "room_type_id": rt["id"], "room_count": 1, "check_in": cin.isoformat(),
            "check_out": cout.isoformat(), "settle_total": 229.74}

    # 连住 2 晚 → 一笔多晚预订，已确认，结算价落账，备注带单号
    r = client.post("/api/ota/orders", headers=h, json=body)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["short"] == 0 and len(out["created"]) == 1 and out["alert_id"] is None
    res = out["created"][0]
    assert res["status"] == "confirmed" and res["nights"] == 2 and res["room_id"]
    assert res["external_ref"] == "5044043434093207958#1"
    assert res["room_charge_total"] == 229.74 and res["channel_id"] == meituan["id"]
    assert "5044043434093207958" in res["notes"]

    # 重复推送 → 不新建
    r = client.post("/api/ota/orders", headers=h, json=body)
    assert r.status_code == 200 and r.json()["created"] == [] and len(r.json()["duplicated"]) == 1

    # 同客同来源首尾相接的新单不被并入（独立建单、另有单号）
    nxt = {**body, "external_ref": "900001", "check_in": cout.isoformat(),
           "check_out": (cout + timedelta(days=1)).isoformat(), "settle_total": 100}
    r = client.post("/api/ota/orders", headers=h, json=nxt)
    assert r.status_code == 200, r.text
    assert len(r.json()["created"]) == 1 and r.json()["created"][0]["id"] != res["id"]
    assert client.get(f"/api/reservations/{res['id']}", headers=h).json()["nights"] == 2

    # 多间单：同房型全部占满 → 排得下的照建，排不下的写 no_room 提醒；结算价按间均摊（分精确）
    big = {**body, "external_ref": "900002", "room_count": 20, "settle_total": 1000.01}
    r = client.post("/api/ota/orders", headers=h, json=big)
    assert r.status_code == 200, r.text
    big_out = r.json()
    placed = len(big_out["created"])
    assert big_out["short"] == 20 - placed > 0 and big_out["alert_id"]
    rooms = {x["room_id"] for x in big_out["created"]} | {res["room_id"]}
    assert len(rooms) == placed + 1  # 每间不同房，也没挤占刘新那间
    # 再来一单同房型同时段 → 一间都排不下，不建单
    r = client.post("/api/ota/orders", headers=h, json={**body, "external_ref": "900003"})
    assert r.status_code == 200 and r.json()["created"] == [] and r.json()["short"] == 1
    alerts = client.get("/api/ota/alerts", headers=h).json()
    kinds = {(a["external_ref"], a["kind"]) for a in alerts}
    assert ("900002", "no_room") in kinds and ("900003", "no_room") in kinds
    # 重推同一单不刷屏：未处理提醒仍只有一条
    client.post("/api/ota/orders", headers=h, json={**body, "external_ref": "900003"})
    assert sum(1 for a in client.get("/api/ota/alerts", headers=h).json()
               if a["external_ref"] == "900003") == 1

    # 取消：已确认 → 自动取消；重复取消幂等；未知单号 404
    r = client.post("/api/ota/orders/cancel", headers=h, json={"channel_id": meituan["id"], "external_ref": "900002"})
    assert r.status_code == 200 and len(r.json()["cancelled"]) == placed and r.json()["manual"] == []
    r = client.post("/api/ota/orders/cancel", headers=h, json={"channel_id": meituan["id"], "external_ref": "900002"})
    assert r.status_code == 200 and r.json()["cancelled"] == [] and len(r.json()["already"]) == placed
    r = client.post("/api/ota/orders/cancel", headers=h, json={"channel_id": meituan["id"], "external_ref": "404404"})
    assert r.status_code == 404
    # 取消后重推不复活
    r = client.post("/api/ota/orders", headers=h, json={**big, "room_count": 1})
    assert r.json()["created"] == [] and r.json()["duplicated"][0]["status"] == "cancelled"

    # 已入住 → 不动，写 cancel_manual 提醒
    today = date.today()
    t = {**body, "external_ref": "900004", "check_in": today.isoformat(),
         "check_out": (today + timedelta(days=1)).isoformat(), "settle_total": 120}
    r = client.post("/api/ota/orders", headers=h, json=t)
    assert r.status_code == 200, r.text
    tr = r.json()["created"][0]
    r = client.post(f"/api/reservations/{tr['id']}/check-in", headers=h, json={"room_id": tr["room_id"]})
    assert r.status_code == 200, r.text
    r = client.post("/api/ota/orders/cancel", headers=h, json={"channel_id": meituan["id"], "external_ref": "900004"})
    assert r.status_code == 200 and r.json()["cancelled"] == [] and r.json()["manual"] == [tr["code"]]
    assert client.get(f"/api/reservations/{tr['id']}", headers=h).json()["status"] == "checked_in"
    alert = next(a for a in client.get("/api/ota/alerts", headers=h).json()
                 if a["external_ref"] == "900004" and a["kind"] == "cancel_manual")
    assert alert["reservations"][0]["code"] == tr["code"]

    # 插件上报提醒 + 处理
    r = client.post("/api/ota/alerts", headers=h, json={"channel_id": meituan["id"], "external_ref": "900005",
                                                        "kind": "unmapped", "title": "美团房型未映射：兰朵丨特价房"})
    assert r.status_code == 200, r.text
    r = client.post(f"/api/ota/alerts/{r.json()['id']}/resolve", headers=h)
    assert r.status_code == 200 and r.json()["resolved_at"] and r.json()["resolved_by_name"]
    assert all(a["external_ref"] != "900005" for a in client.get("/api/ota/alerts", headers=h).json())

    # 多渠道隔离：携程渠道用与美团相同的 external_ref 独立建单，互不串单，取消互不影响
    ctrip = next(c for c in client.get("/api/channels", headers=h).json() if c["name"] == "携程")
    ct_body = {**body, "channel_id": ctrip["id"], "guest_name": "携程测试客", "settle_total": 318.5}
    r = client.post("/api/ota/orders", headers=h, json=ct_body)
    assert r.status_code == 200, r.text
    ct_res = r.json()["created"][0]
    assert ct_res["id"] != res["id"] and ct_res["channel_id"] == ctrip["id"]
    assert ct_res["room_charge_total"] == 318.5 and "携程单号 5044043434093207958" in ct_res["notes"]

    # 跨店隔离：别店账号看不到、也处理不了本店提醒
    other = _headers(_login("xumin")["token"])
    assert all(a["id"] != alert["id"] for a in client.get("/api/ota/alerts", headers=other).json())
    assert client.post(f"/api/ota/alerts/{alert['id']}/resolve", headers=other).status_code == 404

    # 清理：撤销入住后取消，其余未来单取消，避免影响其他用例
    client.post(f"/api/reservations/{tr['id']}/undo-check-in", headers=h)
    for ref in ("900004", "5044043434093207958", "900001"):
        client.post("/api/ota/orders/cancel", headers=h, json={"channel_id": meituan["id"], "external_ref": ref})
    # 美团同单号取消不影响携程单，再单独取消携程单
    assert client.get(f"/api/reservations/{ct_res['id']}", headers=h).json()["status"] == "confirmed"
    r = client.post("/api/ota/orders/cancel", headers=h, json={"channel_id": ctrip["id"], "external_ref": "5044043434093207958"})
    assert r.status_code == 200 and r.json()["cancelled"] == [ct_res["code"]]


def test_ota_guest_name_fix():
    """美团建单时只给打码名：读到全名后更正，只改本单、不改共用的打码档案、不覆盖前台手改的名字"""
    from datetime import date, timedelta
    h = _headers(_login()["token"])
    meituan = next(c for c in client.get("/api/channels", headers=h).json() if c["name"] == "美团")
    rt = next(t for t in client.get("/api/room-types", headers=h).json() if t["name"] == "大床房")
    cin = date.today() + timedelta(days=230)
    base = {"channel_id": meituan["id"], "guest_name": "刘*", "room_type_id": rt["id"],
            "check_in": cin.isoformat(), "check_out": (cin + timedelta(days=1)).isoformat(), "settle_total": 100}
    a = client.post("/api/ota/orders", headers=h, json={**base, "external_ref": "910001"}).json()["created"][0]
    b = client.post("/api/ota/orders", headers=h, json={**base, "external_ref": "910002"}).json()["created"][0]
    assert a["guest_name"] == b["guest_name"] == "刘*"

    fix = {"channel_id": meituan["id"], "external_ref": "910001", "guest_name": "刘新"}
    r = client.post("/api/ota/orders/guest", headers=h, json=fix)
    assert r.status_code == 200 and r.json()["updated"] == [a["code"]], r.text
    assert client.get(f"/api/reservations/{a['id']}", headers=h).json()["guest_name"] == "刘新"
    assert client.get(f"/api/reservations/{b['id']}", headers=h).json()["guest_name"] == "刘*"
    # 重复更正幂等
    assert client.post("/api/ota/orders/guest", headers=h, json=fix).json()["updated"] == []
    # 打码名 / 空名 400；未知单号 404
    assert client.post("/api/ota/orders/guest", headers=h, json={**fix, "guest_name": "刘**"}).status_code == 400
    assert client.post("/api/ota/orders/guest", headers=h, json={**fix, "external_ref": "404405"}).status_code == 404
    # 前台已把名字改成全名的不覆盖
    r = client.post("/api/ota/orders/guest", headers=h, json={**fix, "guest_name": "刘欣"})
    assert r.json()["updated"] == [] and r.json()["skipped"] == [a["code"]]

    for ref in ("910001", "910002"):
        client.post("/api/ota/orders/cancel", headers=h, json={"channel_id": meituan["id"], "external_ref": ref})


def test_ota_order_modify():
    """美团改签：原地改期改价（空着就不换房）、幂等、新单号改挂、间数增减、已入住 / 无房 → modify_manual 提醒"""
    from datetime import date, timedelta
    h = _headers(_login()["token"])
    meituan = next(c for c in client.get("/api/channels", headers=h).json() if c["name"] == "美团")
    rt = next(t for t in client.get("/api/room-types", headers=h).json() if t["name"] == "大床房")
    cin = date.today() + timedelta(days=240)
    base = {"channel_id": meituan["id"], "guest_name": "徐庆先", "room_type_id": rt["id"],
            "check_in": cin.isoformat(), "check_out": (cin + timedelta(days=1)).isoformat(), "settle_total": 130.59}
    a = client.post("/api/ota/orders", headers=h, json={**base, "external_ref": "920001"}).json()["created"][0]
    mod = {"channel_id": meituan["id"], "external_ref": "920001", "room_type_id": rt["id"],
           "check_in": (cin - timedelta(days=1)).isoformat(), "check_out": cin.isoformat(), "settle_total": 140.18}

    # 明天 → 今天（这里用提前一天模拟）：同一笔预订原地改期改价，原房空着就不换
    r = client.post("/api/ota/orders/modify", headers=h, json=mod)
    assert r.status_code == 200, r.text
    assert r.json()["updated"] == [a["code"]] and r.json()["alert_id"] is None
    got = client.get(f"/api/reservations/{a['id']}", headers=h).json()
    assert got["check_in"] == mod["check_in"] and got["room_id"] == a["room_id"]
    assert got["room_charge_total"] == 140.18 and got["status"] == "confirmed"
    folio = client.get(f"/api/reservations/{a['id']}/folio", headers=h).json()
    assert sum(1 for x in folio["items"] if x["category"] == "room_charge") == 1
    logs = client.get(f"/api/reservations/{a['id']}/logs", headers=h).json()
    assert any("美团改签" in l["summary"] and "¥140.18" in l["summary"] for l in logs)
    # 重复推送幂等
    r = client.post("/api/ota/orders/modify", headers=h, json=mod)
    assert r.json()["updated"] == [] and r.json()["unchanged"] == [a["code"]]
    # 未知单号 404
    assert client.post("/api/ota/orders/modify", headers=h, json={**mod, "external_ref": "404406"}).status_code == 404

    # 改签生成新单号：预订改挂新单号，原单号随后的取消不再撤掉它
    r = client.post("/api/ota/orders/modify", headers=h, json={**mod, "new_external_ref": "920002"})
    assert r.status_code == 200, r.text
    got = client.get(f"/api/reservations/{a['id']}", headers=h).json()
    assert got["external_ref"] == "920002#1" and "920002" in got["notes"] and "920001" not in got["notes"]
    assert client.post("/api/ota/orders/cancel", headers=h,
                       json={"channel_id": meituan["id"], "external_ref": "920001"}).status_code == 404
    assert client.get(f"/api/reservations/{a['id']}", headers=h).json()["status"] == "confirmed"
    # 新单号已登记过 → 409
    client.post("/api/ota/orders", headers=h, json={**base, "external_ref": "920003"})
    assert client.post("/api/ota/orders/modify", headers=h,
                       json={**mod, "external_ref": "920002", "new_external_ref": "920003"}).status_code == 409

    # 间数 1 → 2 补排一间；2 → 1 取消多出的那间
    two = {**mod, "external_ref": "920002", "room_count": 2, "settle_total": 280.37}
    r = client.post("/api/ota/orders/modify", headers=h, json=two)
    assert r.status_code == 200 and len(r.json()["created"]) == 1, r.text
    added = r.json()["created"][0]
    assert client.get(f"/api/reservations/{a['id']}", headers=h).json()["room_charge_total"] == 140.19
    r = client.post("/api/ota/orders/modify", headers=h, json={**two, "room_count": 1, "settle_total": 140.18})
    assert r.json()["removed"] == [added] and r.json()["updated"] == [a["code"]]

    # 已入住 → 不动，写 modify_manual 提醒
    today = date.today()
    t = {**base, "external_ref": "920004", "check_in": today.isoformat(),
         "check_out": (today + timedelta(days=1)).isoformat()}
    tr = client.post("/api/ota/orders", headers=h, json=t).json()["created"][0]
    assert client.post(f"/api/reservations/{tr['id']}/check-in", headers=h,
                       json={"room_id": tr["room_id"]}).status_code == 200
    r = client.post("/api/ota/orders/modify", headers=h,
                    json={**mod, "external_ref": "920004", "check_in": today.isoformat(),
                          "check_out": (today + timedelta(days=2)).isoformat()})
    assert r.status_code == 200 and r.json()["manual"] == [tr["code"]] and r.json()["alert_id"]
    assert client.get(f"/api/reservations/{tr['id']}", headers=h).json()["check_out"] == t["check_out"]
    assert any(x["kind"] == "modify_manual" and x["external_ref"] == "920004"
               for x in client.get("/api/ota/alerts", headers=h).json())

    client.post(f"/api/reservations/{tr['id']}/undo-check-in", headers=h)
    for ref in ("920002", "920003", "920004"):
        client.post("/api/ota/orders/cancel", headers=h, json={"channel_id": meituan["id"], "external_ref": ref})


def test_security_and_audit_fixes():
    """安全与代码审查综合回归：提权拦截、跨店建号拦截、RBAC、OTA LIKE 注入、enc1 毒化防护、财务与日志修复。"""
    from datetime import date, timedelta
    from app.routers.auth import _login_attempts

    _login_attempts.clear()
    admin_tok = _login("admin")
    h_admin = _headers(admin_tok["token"])
    hotels = client.get("/api/hotels", headers=h_admin).json()
    west = next(x for x in hotels if "西湖店" in x["name"])
    mogan = next(x for x in hotels if "莫干山店" in x["name"])

    # 1) C-1: 普通前台尝试调用 PATCH /api/users/{self.id} 提权为 admin 并跨全平台绑店 → 403
    zhou = _login("zhouqi")
    h_staff = _headers(zhou["token"])
    r = client.patch(f"/api/users/{zhou['user']['id']}", headers=h_staff, json={
        "role": "admin", "hotel_ids": [west["id"], mogan["id"]]})
    assert r.status_code == 403, r.text

    # 2) C-2: 西湖店 admin 省略 hotel_ids 传跨店 hotel_id 建号 → 400 拒绝；且不可建 platform_admin → 403
    h_west_adm = _headers(_login("wanglin")["token"])
    r = client.post("/api/users", headers=h_west_adm, json={
        "name": "跨店冒充", "username": "cross_admin_try", "password": "password123",
        "role": "admin", "hotel_id": mogan["id"]})
    assert r.status_code == 400, r.text
    r = client.post("/api/users", headers=h_west_adm, json={
        "name": "越权超管", "username": "fake_super", "password": "password123",
        "role": "platform_admin", "hotel_id": west["id"]})
    assert r.status_code in (403, 422), r.text

    # 3) H-1: housekeeper 最小权限校验（不可读客户 PII / 预订 / 报表 / OTA / 改房号，但可切空净/空脏）
    r = client.post("/api/users", headers=h_west_adm, json={
        "name": "保洁测试", "username": "hk_audit_1", "password": "password123",
        "role": "housekeeper", "hotel_ids": [west["id"]]})
    assert r.status_code == 200, r.text
    _login_attempts.clear()
    hk_login = client.post("/api/auth/login", json={"username": "hk_audit_1", "password": "password123"}).json()
    h_hk = _headers(hk_login["token"])
    assert client.get("/api/guests", headers=h_hk).status_code == 403
    assert client.get("/api/reservations", headers=h_hk).status_code == 403
    assert client.get("/api/reports/summary", headers=h_hk).status_code == 403
    assert client.get("/api/ota/alerts", headers=h_hk).status_code == 403
    assert client.get("/api/users", headers=h_hk).status_code == 403
    rooms = client.get("/api/rooms", headers=h_hk).json()
    clean_room = next(x for x in rooms if x["status"] == "vacant_clean")
    assert client.patch(f"/api/rooms/{clean_room['id']}", headers=h_hk, json={"status": "vacant_dirty"}).status_code == 200
    assert client.patch(f"/api/rooms/{clean_room['id']}", headers=h_hk, json={"status": "vacant_clean"}).status_code == 200
    assert client.patch(f"/api/rooms/{clean_room['id']}", headers=h_hk, json={"room_number": "HACK"}).status_code == 403

    # 4) C-3: OTA SQL LIKE 通配符注入拦截
    chs = client.get("/api/channels", headers=h_staff).json()
    meituan = next(c for c in chs if c["name"] == "美团")
    for bad_ref in ("%", "order_1", "abc\\def"):
        r = client.post("/api/ota/orders/cancel", headers=h_staff,
                        json={"channel_id": meituan["id"], "external_ref": bad_ref})
        assert r.status_code == 400, f"expected 400 for {bad_ref}, got {r.status_code}"

    # 5) H-3: enc1: 前缀输入毒化防护（写入后全店客户列表正常 200 且解密还原原文）
    r = client.post("/api/guests", headers=h_staff, json={
        "name": "前缀测试客", "phone": "13900098877", "id_number": "enc1:not-valid-base64"})
    assert r.status_code == 200, r.text
    glist = client.get("/api/guests?q=前缀测试客", headers=h_staff)
    assert glist.status_code == 200 and glist.json()[0]["id_number"] == "enc1:not-valid-base64"

    # 6) 财务 & 状态机 & 审计日志修复：
    #    - 负数加费被拒 400；取消单收款被拒 400；取消单房费不计入报表营收
    #    - 退房随单结清后日志记「结清」而非「未结清」；延住后仅改备注不摧毁分段房费
    today = date.today()
    cin = today.isoformat()
    cout = (today + timedelta(days=1)).isoformat()
    r_c = client.post("/api/reservations", headers=h_staff, json={
        "guest_name": "取消报表测试客", "guest_phone": "13900098866",
        "check_in": cin, "check_out": cout, "room_id": clean_room["id"], "rate": 999.0, "status": "confirmed"})
    assert r_c.status_code == 200, r_c.text
    cid = r_c.json()["id"]
    assert client.post(f"/api/reservations/{cid}/folio-items", headers=h_staff,
                       json={"category": "other", "description": "负费绕过", "amount": -500}).status_code == 400
    assert client.post(f"/api/reservations/{cid}/cancel", headers=h_staff).status_code == 200
    assert client.post(f"/api/reservations/{cid}/payments", headers=h_staff,
                       json={"method": "cash", "amount": 100}).status_code == 400
    rev_before = client.get(f"/api/reports/summary?from_date={cin}&to_date={cin}", headers=h_staff).json()["revenue_room"]

    # 创建正常单入住 → 延住高价 1 晚 → 只改备注（保留分段价） → 随退房一次结清（日志记结清）
    r_ok = client.post("/api/reservations", headers=h_staff, json={
        "guest_name": "财务测试客", "guest_phone": "13900098855",
        "check_in": cin, "check_out": cout, "room_id": clean_room["id"], "rate": 200.0, "status": "confirmed"})
    assert r_ok.status_code == 200, r_ok.text
    oid = r_ok.json()["id"]
    assert client.post(f"/api/reservations/{oid}/check-in", headers=h_staff,
                       json={"room_id": clean_room["id"]}).status_code == 200
    assert client.post(f"/api/reservations/{oid}/extend", headers=h_staff,
                       json={"nights": 1, "rate": 350.0}).status_code == 200
    # 此时总房费 = 200 + 350 = 550；仅修改备注同时传入原 nights=2，绝不能把分段价压成 2×200=400
    r_ed = client.patch(f"/api/reservations/{oid}/registration", headers=h_staff,
                        json={"nights": 2, "notes": "仅改备注不改房费"})
    assert r_ed.status_code == 200 and r_ed.json()["room_charge_total"] == 550.0
    # 随退房一次性付清 550，审计日志必须写「结清」而非「未结清」
    r_out = client.post(f"/api/reservations/{oid}/check-out", headers=h_staff,
                        json={"force": False, "payments": [{"method": "cash", "amount": 550.0}]})
    assert r_out.status_code == 200, r_out.text
    logs = client.get(f"/api/reservations/{oid}/logs", headers=h_staff).json()
    co_log = next(x for x in logs if x["action"] == "check_out")
    assert "结清" in co_log["summary"] and "未结清" not in co_log["summary"]
    rev_after = client.get(f"/api/reports/summary?from_date={cin}&to_date={cin}", headers=h_staff).json()["revenue_room"]
    assert round(rev_after - rev_before, 2) == 550.0

    # 7) M-1: 登出后旧 JWT 立即 401 失效（token_version 递增生效）
    r_logout = client.post("/api/auth/logout", json={"refresh_token": hk_login["refresh_token"]})
    assert r_logout.status_code == 200
    assert client.get("/api/auth/me", headers=h_hk).status_code == 401


def test_revenue_reconciliation_and_total_amount():
    """营收对账修复回归：房费按住期分摊、confirmed 计入/pending+cancelled 排除、钟点 0.5 间夜、整单总价防 1 分尾差。"""
    from datetime import date, timedelta
    from app.routers.auth import _login_attempts

    _login_attempts.clear()
    h = _headers(_login("zhouqi")["token"])
    rooms = client.get("/api/rooms", headers=h).json()
    rt_list = client.get("/api/room-types", headers=h).json()
    big_rt = next(t for t in rt_list if t["name"] == "大床房")
    big_rooms = [rm for rm in rooms if rm["room_type_id"] == big_rt["id"]]
    assert len(big_rooms) >= 2
    rm1, rm2 = big_rooms[0], big_rooms[1]

    # 选远期 3 天空白窗口 [d0, d2]（避免受既有测试或种子数据干扰）
    today = date.today()
    d0 = today + timedelta(days=270)
    d1 = d0 + timedelta(days=1)
    d2 = d0 + timedelta(days=2)
    d3 = d0 + timedelta(days=3)

    # 1) 提前预订的 3 晚 confirmed 订单：3 晚总价 ¥379.53（每日精确 ¥126.51），不应算入下单当天 today
    dash_before = client.get("/api/dashboard", headers=h).json()
    sum_today_before = client.get(
        f"/api/reports/summary?from_date={today.isoformat()}&to_date={today.isoformat()}", headers=h).json()
    assert dash_before["revenue_today"] == sum_today_before["revenue_total"]

    r_multi = client.post("/api/reservations", headers=h, json={
        "guest_name": "分摊测试客", "guest_phone": "13900097701",
        "room_id": rm1["id"], "check_in": d0.isoformat(), "check_out": d3.isoformat(),
        "rate": 126.51, "total_amount": 379.53, "status": "confirmed",
    })
    assert r_multi.status_code == 200, r_multi.text
    rid_multi = r_multi.json()["id"]
    assert r_multi.json()["room_charge_total"] == 379.53

    # 下单当天（今天）营收不受远期预订影响
    sum_today_after = client.get(
        f"/api/reports/summary?from_date={today.isoformat()}&to_date={today.isoformat()}", headers=h).json()
    assert sum_today_after["revenue_room"] == sum_today_before["revenue_room"]

    # 2) pending（待确认）订单不应计入报表营收
    r_pend = client.post("/api/reservations", headers=h, json={
        "guest_name": "待确认客", "guest_phone": "13900097702",
        "room_id": rm2["id"], "check_in": d0.isoformat(), "check_out": d1.isoformat(),
        "rate": 500.0, "status": "pending",
    })
    assert r_pend.status_code == 200, r_pend.text
    rid_pend = r_pend.json()["id"]

    # 校验 d0/d1/d2 每日精确分摊 ¥126.51，且 summary / trends / room-types / day 四处口径 100% 一致
    tr = client.get(f"/api/reports/trends?from_date={d0.isoformat()}&to_date={d2.isoformat()}", headers=h).json()
    assert [x["revenue_room"] for x in tr] == [126.51, 126.51, 126.51]
    sm = client.get(f"/api/reports/summary?from_date={d0.isoformat()}&to_date={d2.isoformat()}", headers=h).json()
    assert sm["revenue_room"] == 379.53 and sm["sold_nights"] == 3.0
    rt_rows = client.get(f"/api/reports/room-types?from_date={d0.isoformat()}&to_date={d2.isoformat()}", headers=h).json()
    assert round(sum(x["revenue"] for x in rt_rows), 2) == sm["revenue_room"]
    day0 = client.get(f"/api/reports/day?day={d0.isoformat()}", headers=h).json()
    assert day0["revenue_room"] == 126.51 and day0["occupancy"] == tr[0]["occupancy"]

    # 3) 整单总额除不尽（3 晚 ¥100.00）：PATCH 编辑预订直传 total_amount=100.00 → 不丢 1 分且按分均摊 33.34+33.33+33.33
    r_ed = client.patch(f"/api/reservations/{rid_multi}", headers=h, json={"rate": 33.33, "total_amount": 100.0})
    assert r_ed.status_code == 200 and r_ed.json()["room_charge_total"] == 100.0, r_ed.text
    tr_odd = client.get(f"/api/reports/trends?from_date={d0.isoformat()}&to_date={d2.isoformat()}", headers=h).json()
    assert [x["revenue_room"] for x in tr_odd] == [33.34, 33.33, 33.33]
    sm_odd = client.get(f"/api/reports/summary?from_date={d0.isoformat()}&to_date={d2.isoformat()}", headers=h).json()
    assert sm_odd["revenue_room"] == 100.0

    # 4) 手工开钟点房 3 小时 ¥78.40（rate=26.13 除不尽）→ 账目精确落 ¥78.40，占 0.5 间夜
    r_h1 = client.post("/api/reservations", headers=h, json={
        "guest_name": "钟点尾差客", "guest_phone": "13900097703",
        "room_id": rm2["id"], "check_in": d1.isoformat(), "check_out": d2.isoformat(),
        "stay_type": "hourly", "hours": 3, "rate": 26.13, "total_amount": 78.40, "status": "confirmed",
    })
    assert r_h1.status_code == 200, r_h1.text
    rid_h1 = r_h1.json()["id"]
    assert r_h1.json()["room_charge_total"] == 78.40
    folio_h1 = client.get(f"/api/reservations/{rid_h1}/folio", headers=h).json()
    assert folio_h1["items"][0]["amount"] == 78.40
    assert "78.40" in folio_h1["items"][0]["description"]

    # d1 当天：rm1 全日房（1.0 间夜，¥33.33）+ rm2 钟点房（0.5 间夜，¥78.40）= 1.5 间夜，¥111.73
    sm_d1 = client.get(f"/api/reports/summary?from_date={d1.isoformat()}&to_date={d1.isoformat()}", headers=h).json()
    tr_d1 = client.get(f"/api/reports/trends?from_date={d1.isoformat()}&to_date={d1.isoformat()}", headers=h).json()
    rt_d1 = client.get(f"/api/reports/room-types?from_date={d1.isoformat()}&to_date={d1.isoformat()}", headers=h).json()
    assert sm_d1["revenue_room"] == 111.73
    assert sm_d1["sold_nights"] == 1.5
    assert sm_d1["occupancy"] == tr_d1[0]["occupancy"]
    assert sm_d1["adr"] == round(111.73 / 1.5, 2)
    assert round(sum(x["revenue"] for x in rt_d1), 2) == 111.73

    # 5) 当日钟点房入住后：编辑在住登记 & 延住均支持 total_amount 精确落账不丢分
    # 按房型自动挑一间今日可售大床房做钟点入住 + 编辑 + 延住测试，测完退房保持干净
    r_h2 = client.post("/api/reservations", headers=h, json={
        "guest_name": "钟点在住尾差客", "guest_phone": "13900097704",
        "room_type_id": big_rt["id"], "check_in": today.isoformat(),
        "check_out": (today + timedelta(days=1)).isoformat(),
        "stay_type": "hourly", "hours": 3, "rate": 26.13, "total_amount": 78.40, "status": "confirmed",
    })
    assert r_h2.status_code == 200, r_h2.text
    rid_h2 = r_h2.json()["id"]
    h2_room_id = r_h2.json()["room_id"]
    assert client.post(f"/api/reservations/{rid_h2}/check-in", headers=h,
                       json={"room_id": h2_room_id}).status_code == 200
    r_reg = client.patch(f"/api/reservations/{rid_h2}/registration", headers=h,
                         json={"rate": 26.14, "total_amount": 78.41})
    assert r_reg.status_code == 200 and r_reg.json()["room_charge_total"] == 78.41, r_reg.text
    r_ext = client.post(f"/api/reservations/{rid_h2}/extend", headers=h,
                        json={"nights": 0, "hours": 3, "rate": 26.13, "total_amount": 78.40})
    assert r_ext.status_code == 200 and r_ext.json()["room_charge_total"] == 156.81, r_ext.text
    assert client.post(f"/api/reservations/{rid_h2}/check-out", headers=h,
                       json={"force": True, "payments": []}).status_code == 200

    # 清理远期测试预订
    for rid in (rid_multi, rid_pend, rid_h1):
        client.post(f"/api/reservations/{rid}/cancel", headers=h)


def test_audit_report_fixes_2026_12_24():
    """2026-12-24 全面审查修复回归测试：
    - 钟点房换房（仅传 room_id 或日期未变均放行；改日期仍 400）& 钟点房建单可省略 check_out
    - 已退房禁止直接删除收款 + 多收退房 409 提示应退款 + 仪表盘/列表暴露 refund_due & refund_count
    - 房态盘 remain 把 pending 算作占房
    - 已停用渠道手工建单/改渠道 400
    - 未到店（no_show）接口释放占房并保留预收款
    - 筹备中酒店（is_active=False）拦截建单与 OTA 同步
    - 预订 / 客户列表支持 limit/offset 分页与 X-Total-Count 响应头
    """
    from datetime import date, timedelta
    from app.routers.auth import _login_attempts
    _login_attempts.clear()

    admin_h = _headers(_login("admin")["token"])
    staff_h = _headers(_login("wanglin")["token"])
    today = date.today()
    far_day = today + timedelta(days=120)
    far_next = far_day + timedelta(days=1)

    types = client.get("/api/room-types", headers=staff_h).json()
    big_rt = next(t for t in types if t["hourly_rates"])
    rooms = [rm for rm in client.get("/api/rooms", headers=staff_h).json()
             if rm["room_type_id"] == big_rt["id"] and rm["status"] != "maintenance"]
    assert len(rooms) >= 3
    r_a, r_b, r_c = rooms[0], rooms[1], rooms[2]

    # 1) 钟点房建单可省略 check_out；全日房省略 check_out → 400
    r_norm_no_out = client.post("/api/reservations", headers=staff_h, json={
        "guest_name": "缺离店日客", "room_id": r_a["id"],
        "check_in": far_day.isoformat(), "stay_type": "normal", "status": "confirmed",
    })
    assert r_norm_no_out.status_code == 400

    r_hr = client.post("/api/reservations", headers=staff_h, json={
        "guest_name": "钟点换房客", "guest_phone": "13988881111",
        "room_id": r_a["id"], "check_in": far_day.isoformat(),
        "stay_type": "hourly", "hours": 3, "status": "confirmed",
    })
    assert r_hr.status_code == 200, r_hr.text
    hr_id = r_hr.json()["id"]
    assert r_hr.json()["check_out"] == far_next.isoformat()

    # 2) 钟点房纯换房：只传 room_id 成功；传未变日期也成功；改日期仍 400
    r_sw1 = client.patch(f"/api/reservations/{hr_id}", headers=staff_h, json={"room_id": r_b["id"]})
    assert r_sw1.status_code == 200 and r_sw1.json()["room_id"] == r_b["id"], r_sw1.text
    r_sw2 = client.patch(f"/api/reservations/{hr_id}", headers=staff_h, json={
        "room_id": r_a["id"], "check_in": far_day.isoformat(), "check_out": far_next.isoformat(),
    })
    assert r_sw2.status_code == 200 and r_sw2.json()["room_id"] == r_a["id"], r_sw2.text
    r_sw_bad = client.patch(f"/api/reservations/{hr_id}", headers=staff_h, json={
        "room_id": r_b["id"], "check_in": far_next.isoformat(),
        "check_out": (far_next + timedelta(days=1)).isoformat(),
    })
    assert r_sw_bad.status_code == 400

    # 3) 房态盘 remain 将 pending 计入占房
    bd_before = client.get(f"/api/rooms/board?start={far_day.isoformat()}&days=1", headers=staff_h).json()
    rem_before = bd_before["remain"][0]
    r_pend = client.post("/api/reservations", headers=staff_h, json={
        "guest_name": "待确认占房客", "room_id": r_b["id"],
        "check_in": far_day.isoformat(), "check_out": far_next.isoformat(),
        "status": "pending",
    })
    assert r_pend.status_code == 200, r_pend.text
    bd_after = client.get(f"/api/rooms/board?start={far_day.isoformat()}&days=1", headers=staff_h).json()
    assert bd_after["remain"][0] == rem_before - 1

    # 4) 已停用渠道：手工建单与编辑切换渠道均 400
    ch_new = client.post("/api/channels", headers=staff_h, json={"name": "临时停用渠道", "color": "#123456"}).json()
    assert client.patch(f"/api/channels/{ch_new['id']}", headers=staff_h, json={"is_active": False}).status_code == 200
    r_ch_bad = client.post("/api/reservations", headers=staff_h, json={
        "guest_name": "停用渠道客", "room_id": r_c["id"],
        "check_in": far_day.isoformat(), "check_out": far_next.isoformat(),
        "channel_id": ch_new["id"], "status": "confirmed",
    })
    assert r_ch_bad.status_code == 400
    r_ch_edit = client.patch(f"/api/reservations/{r_pend.json()['id']}", headers=staff_h,
                             json={"channel_id": ch_new["id"]})
    assert r_ch_edit.status_code == 400

    # 5) 未到店（no_show 方案 A）：未来单不可标记 400；当日单标记后释放房间、原房费清零、定金转其他收入违约金（不虚增间夜）且支持撤销
    assert client.post(f"/api/reservations/{r_pend.json()['id']}/no-show", headers=staff_h).status_code == 400
    ns_room = client.post("/api/rooms", headers=staff_h, json={
        "room_number": "8801", "floor": 8, "room_type_id": big_rt["id"],
    }).json()
    ov_room = client.post("/api/rooms", headers=staff_h, json={
        "room_number": "8802", "floor": 8, "room_type_id": big_rt["id"],
    }).json()
    sm_before_ns = client.get(
        f"/api/reports/summary?from_date={today.isoformat()}&to_date={today.isoformat()}", headers=staff_h
    ).json()
    r_ns = client.post("/api/reservations", headers=staff_h, json={
        "guest_name": "爽约测试客", "room_id": ns_room["id"],
        "check_in": today.isoformat(), "check_out": (today + timedelta(days=1)).isoformat(),
        "status": "confirmed", "deposit_amount": 100, "deposit_method": "cash", "deposit_remark": "订金",
    })
    assert r_ns.status_code == 200, r_ns.text
    ns_id = r_ns.json()["id"]
    r_ns_act = client.post(f"/api/reservations/{ns_id}/no-show", headers=staff_h)
    assert r_ns_act.status_code == 200 and r_ns_act.json()["status"] == "no_show", r_ns_act.text
    assert r_ns_act.json()["paid_total"] == 100
    assert r_ns_act.json()["room_charge_total"] == 0
    assert r_ns_act.json()["balance_due"] == 0 and r_ns_act.json()["refund_due"] == 0
    # 报表：违约金 ¥100 计入其他收入，不虚增已售间夜
    sm_after_ns = client.get(
        f"/api/reports/summary?from_date={today.isoformat()}&to_date={today.isoformat()}", headers=staff_h
    ).json()
    assert round(sm_after_ns["revenue_other"] - sm_before_ns["revenue_other"], 2) == 100.0
    assert sm_after_ns["sold_nights"] == sm_before_ns["sold_nights"]
    # 撤销未到店 → 恢复 confirmed 与原房费并撤掉违约金；再标未到店后房被新客占用时撤销返回 409
    r_undo_ns = client.post(f"/api/reservations/{ns_id}/undo-no-show", headers=staff_h)
    assert r_undo_ns.status_code == 200 and r_undo_ns.json()["status"] == "confirmed", r_undo_ns.text
    assert r_undo_ns.json()["room_charge_total"] > 0
    assert client.post(f"/api/reservations/{ns_id}/no-show", headers=staff_h).status_code == 200
    # 房间已释放，可立即再订；再订后撤销未到店因冲突返回 409
    r_rebook = client.post("/api/reservations", headers=staff_h, json={
        "guest_name": "续订测试客", "room_id": ns_room["id"],
        "check_in": today.isoformat(), "check_out": (today + timedelta(days=1)).isoformat(),
        "status": "confirmed",
    })
    assert r_rebook.status_code == 200, r_rebook.text
    assert client.post(f"/api/reservations/{ns_id}/undo-no-show", headers=staff_h).status_code == 409

    # 6) 已退房禁止直接删款 + 多收押金正常退房不拦 409 + refund_due / dashboard refund_count
    r_ov = client.post("/api/reservations", headers=staff_h, json={
        "guest_name": "多收退房客", "room_id": ov_room["id"],
        "check_in": today.isoformat(), "check_out": (today + timedelta(days=1)).isoformat(),
        "rate": 480, "status": "confirmed",
    })
    assert r_ov.status_code == 200, r_ov.text
    ov_id = r_ov.json()["id"]
    assert client.post(f"/api/reservations/{ov_id}/check-in", headers=staff_h,
                       json={"room_id": ov_room["id"], "amount_received": 600, "payment_method": "cash"}).status_code == 200
    # 多收 ¥120，退房正常放行（不阻断），返回 refund_due=120 且 dashboard 暴露待退款统计
    r_co_ok = client.post(f"/api/reservations/{ov_id}/check-out", headers=staff_h,
                          json={"force": False, "payments": []})
    assert r_co_ok.status_code == 200 and r_co_ok.json()["refund_due"] == 120.0, r_co_ok.text
    dash = client.get("/api/dashboard", headers=staff_h).json()
    assert dash["refund_count"] >= 1 and dash["refund_amount"] >= 120.0
    assert "overdue_departures" in dash
    # 已退房订单禁止直接 DELETE 收款（必须走更正实收或撤销退房）
    ov_folio = client.get(f"/api/reservations/{ov_id}/folio", headers=staff_h).json()
    ov_pid = ov_folio["payments"][0]["id"]
    assert client.delete(f"/api/reservations/{ov_id}/payments/{ov_pid}", headers=staff_h).status_code == 400

    # 7) 筹备中酒店（千岛湖店 is_active=False）拦截 OTA 新单 400，但放行 OTA 取消（404 未找到单而非 400 筹备中拦截）
    hotels = client.get("/api/hotels", headers=admin_h).json()
    qiandao = next(x for x in hotels if "千岛湖店" in x["name"])
    q_ch = client.get(f"/api/channels?hotel_id={qiandao['id']}", headers=admin_h).json()[0]
    q_rt = client.get(f"/api/room-types?hotel_id={qiandao['id']}", headers=admin_h).json()[0]
    r_ota_prep = client.post(f"/api/ota/orders?hotel_id={qiandao['id']}", headers=admin_h, json={
        "channel_id": q_ch["id"], "external_ref": "PREP-OTA-001", "guest_name": "筹备OTA客",
        "room_type_id": q_rt["id"], "room_count": 1,
        "check_in": far_day.isoformat(), "check_out": far_next.isoformat(), "settle_total": 300,
    })
    assert r_ota_prep.status_code == 400
    r_ota_cancel_prep = client.post(f"/api/ota/orders/cancel?hotel_id={qiandao['id']}", headers=admin_h, json={
        "channel_id": q_ch["id"], "external_ref": "PREP-OTA-NOT-EXIST",
    })
    assert r_ota_cancel_prep.status_code == 404

    # 8) 分页与 X-Total-Count + SQL 搜索（含 % / _ 转义防通配符匹配全量）
    r_page = client.get("/api/reservations?limit=2&offset=0", headers=staff_h)
    assert r_page.status_code == 200
    assert len(r_page.json()) <= 2
    assert int(r_page.headers["X-Total-Count"]) >= len(r_page.json())
    r_search = client.get("/api/reservations?q=钟点换房客", headers=staff_h)
    assert r_search.status_code == 200 and any(x["id"] == hr_id for x in r_search.json())
    r_wild = client.get("/api/reservations?q=%25", headers=staff_h)
    assert r_wild.status_code == 200 and len(r_wild.json()) == 0
    r_gpage = client.get("/api/guests?limit=2&offset=0", headers=staff_h)
    assert r_gpage.status_code == 200 and len(r_gpage.json()) <= 2
    assert int(r_gpage.headers["X-Total-Count"]) >= len(r_gpage.json())


def test_rooms_board_remain_checked_out_and_hourly():
    """房态盘 remain 对齐「订单来了」口径：
    - 正常已退房（checked_out）过夜单仍计入 [check_in, check_out) 占用（防止历史日期虚高）
    - 提前退房（actual_check_out < check_out）仅计入 [check_in, actual_check_out)，尾夜释放可售
    - 已退房钟点房（stay_type='hourly'）不占用过夜库存
    """
    from datetime import date, timedelta
    from app.db import SessionLocal
    from app.models import Reservation
    from app.routers.auth import _login_attempts
    _login_attempts.clear()

    staff_h = _headers(_login("wanglin")["token"])
    d0 = date.today() + timedelta(days=200)
    d1 = d0 + timedelta(days=1)
    d2 = d0 + timedelta(days=2)

    types = client.get("/api/room-types", headers=staff_h).json()
    big_rt = next(t for t in types if t["hourly_rates"])
    rooms = [rm for rm in client.get("/api/rooms", headers=staff_h).json()
             if rm["room_type_id"] == big_rt["id"] and rm["status"] != "maintenance"]
    assert len(rooms) >= 3
    r_norm, r_early, r_hr = rooms[0], rooms[1], rooms[2]

    bd0 = client.get(f"/api/rooms/board?start={d0.isoformat()}&days=2", headers=staff_h).json()
    base_d0, base_d1 = bd0["remain"][0], bd0["remain"][1]

    # 1) 正常已退房过夜单（2 晚）
    res_norm = client.post("/api/reservations", headers=staff_h, json={
        "guest_name": "已退正常客", "room_id": r_norm["id"],
        "check_in": d0.isoformat(), "check_out": d2.isoformat(), "status": "confirmed",
    }).json()["id"]
    # 2) 提前退房过夜单（原订 2 晚，实住 1 晚 d0~d1）
    res_early = client.post("/api/reservations", headers=staff_h, json={
        "guest_name": "已退提前客", "room_id": r_early["id"],
        "check_in": d0.isoformat(), "check_out": d2.isoformat(), "status": "confirmed",
    }).json()["id"]
    # 3) 已退房钟点房（d0 当日）
    res_hr = client.post("/api/reservations", headers=staff_h, json={
        "guest_name": "已退钟点客", "room_id": r_hr["id"],
        "check_in": d0.isoformat(), "stay_type": "hourly", "hours": 3, "status": "confirmed",
    }).json()["id"]

    with SessionLocal() as db:
        rn = db.get(Reservation, res_norm)
        rn.status = "checked_out"
        rn.actual_check_out = d2
        re_ = db.get(Reservation, res_early)
        re_.status = "checked_out"
        re_.actual_check_out = d1
        rh = db.get(Reservation, res_hr)
        rh.status = "checked_out"
        rh.actual_check_out = d0
        db.commit()

    bd1 = client.get(f"/api/rooms/board?start={d0.isoformat()}&days=2", headers=staff_h).json()
    # d0：正常已退(1) + 提前已退(1) 占 2 间，钟点已退不占过夜
    assert bd1["remain"][0] == base_d0 - 2
    # d1：仅正常已退(1) 占 1 间，提前退房尾夜已释放可售
    assert bd1["remain"][1] == base_d1 - 1


def test_rooms_board_hover_summary_fields():
    """房态盘方块返回悬浮概要所需字段（手机号/VIP/备注/实际离店），且对 housekeeper 隐藏手机号 PII"""
    from datetime import date, timedelta
    from app.routers.auth import _login_attempts
    _login_attempts.clear()

    staff_h = _headers(_login("wanglin")["token"])
    hk_h = _headers(_login("zhanggf")["token"])
    d0 = date.today() + timedelta(days=210)
    d2 = d0 + timedelta(days=2)

    rooms = [rm for rm in client.get("/api/rooms", headers=staff_h).json() if rm["status"] != "maintenance"]
    rm = rooms[0]
    created = client.post("/api/reservations", headers=staff_h, json={
        "guest_name": "悬浮概要测试客", "guest_phone": "13800138899",
        "room_id": rm["id"], "check_in": d0.isoformat(), "check_out": d2.isoformat(),
        "notes": "高楼层无烟房", "status": "confirmed",
    }).json()
    rid = created["id"]

    def _find_block(headers):
        bd = client.get(f"/api/rooms/board?start={d0.isoformat()}&days=3", headers=headers).json()
        for g in bd["groups"]:
            for r in g["rooms"]:
                for b in r["blocks"]:
                    if b["id"] == rid:
                        return b
        return None

    blk_staff = _find_block(staff_h)
    assert blk_staff is not None
    assert blk_staff["guest_phone"] == "13800138899"
    assert blk_staff["notes"] == "高楼层无烟房"
    assert blk_staff["check_in"] == d0.isoformat()
    assert blk_staff["check_out"] == d2.isoformat()
    assert "guest_vip" in blk_staff and "actual_check_out" in blk_staff

    blk_hk = _find_block(hk_h)
    assert blk_hk is not None
    assert blk_hk["guest_phone"] == ""


def test_performance_pagination_aggregates_and_cleanup():
    """性能改造回归：
    - GET /api/reservations 默认分页上限 50 + /status-counts + /billing SQL 下推汇总与分页
    - GET /api/guests 盲索引（完整 + 后4位）与 SQL 分页 + backfill_guest_id_hashes 幂等
    - GET /api/reports/overview 与独立三接口数值严格一致
    - GET /api/users 分页 + X-Total-Count + 批量预加载
    - CORS expose_headers 暴露 X-Total-Count
    - refresh_tokens 登录/续期顺手清理过期与超 24h 吊销旧记录
    """
    from datetime import date, datetime, timedelta
    from app.db import SessionLocal, backfill_guest_id_hashes
    from app.models import Guest, RefreshToken, User
    from app.routers.auth import _login_attempts
    from app.security import hash_token

    _login_attempts.clear()
    staff_h = _headers(_login("zhouqi")["token"])
    admin_h = _headers(_login("admin")["token"])

    # 1) /api/reservations 默认 limit=50 与 X-Total-Count + CORS 暴露头
    r_list = client.get("/api/reservations", headers={**staff_h, "Origin": "http://localhost:5173"})
    assert r_list.status_code == 200
    assert len(r_list.json()) <= 50
    total_res = int(r_list.headers["X-Total-Count"])
    assert total_res >= len(r_list.json())
    assert "X-Total-Count" in r_list.headers.get("access-control-expose-headers", "")

    # 2) /api/reservations/status-counts 与 X-Total-Count 严格一致
    r_sc = client.get("/api/reservations/status-counts", headers=staff_h)
    assert r_sc.status_code == 200
    sc = r_sc.json()
    assert sc["all"] == total_res
    assert sum(sc[k] for k in ("pending", "confirmed", "checked_in", "checked_out", "no_show", "cancelled")) == sc["all"]

    # 3) /api/reservations/billing 各 tab 过滤与 summary 一致
    r_bill_active = client.get("/api/reservations/billing?tab=active&limit=10&offset=0", headers=staff_h)
    assert r_bill_active.status_code == 200
    b_active = r_bill_active.json()
    assert "summary" in b_active and "items" in b_active and "total" in b_active
    assert int(r_bill_active.headers["X-Total-Count"]) == b_active["total"]
    assert len(b_active["items"]) <= 10
    r_bill_unpaid = client.get("/api/reservations/billing?tab=unpaid&limit=50", headers=staff_h)
    assert r_bill_unpaid.status_code == 200
    b_unpaid = r_bill_unpaid.json()
    assert b_unpaid["total"] == b_active["summary"]["unpaid_count"]
    assert all(x["balance_due"] > 0 for x in b_unpaid["items"])
    r_bill_bad = client.get("/api/reservations/billing?tab=invalid", headers=staff_h)
    assert r_bill_bad.status_code == 400

    # 4) /api/guests 盲索引回填 + 大小写不敏感完整/尾4位匹配 + SQL 分页
    r_cg = client.post("/api/guests", headers=staff_h, json={
        "name": "盲索引测试客", "phone": "13911112222", "id_number": "11010119910101987x",
    })
    assert r_cg.status_code == 200, r_cg.text
    gid = r_cg.json()["id"]
    db = SessionLocal()
    g_row = db.get(Guest, gid)
    assert g_row.id_number_hash and g_row.id_number_last4_hash
    # 清空哈希验证幂等回填
    g_row.id_number_hash = ""
    g_row.id_number_last4_hash = ""
    db.commit()
    backfill_guest_id_hashes(db)
    db.expire_all()
    g_row = db.get(Guest, gid)
    assert g_row.id_number_hash and g_row.id_number_last4_hash
    db.close()

    r_g_full = client.get("/api/guests", params={"q": "11010119910101987X"}, headers=staff_h)
    assert r_g_full.status_code == 200 and any(x["id"] == gid for x in r_g_full.json())
    r_g_last4 = client.get("/api/guests", params={"q": "987X"}, headers=staff_h)
    assert r_g_last4.status_code == 200 and any(x["id"] == gid for x in r_g_last4.json())

    # 5) /api/reports/overview 与 /summary + /trends + /room-types 完全一致
    today = date.today()
    frm = (today - timedelta(days=6)).isoformat()
    to = today.isoformat()
    ov = client.get(f"/api/reports/overview?from_date={frm}&to_date={to}", headers=staff_h).json()
    sm = client.get(f"/api/reports/summary?from_date={frm}&to_date={to}", headers=staff_h).json()
    tr = client.get(f"/api/reports/trends?from_date={frm}&to_date={to}", headers=staff_h).json()
    rt = client.get(f"/api/reports/room-types?from_date={frm}&to_date={to}", headers=staff_h).json()
    assert ov["summary"] == sm
    assert ov["trends"] == tr
    assert ov["room_types"] == rt

    # 6) /api/users 分页 + /api/hotels + /api/room-types 批量查询正常
    r_users = client.get("/api/users?limit=2&offset=0", headers=admin_h)
    assert r_users.status_code == 200
    assert len(r_users.json()) <= 2
    assert int(r_users.headers["X-Total-Count"]) >= len(r_users.json())
    assert client.get("/api/hotels", headers=admin_h).status_code == 200
    assert client.get("/api/room-types", headers=staff_h).status_code == 200

    # 7) refresh_tokens 过期/超 24h 吊销记录在登录时自动清理
    db = SessionLocal()
    u = db.query(User).filter(User.username == "zhouqi").first()
    expired_hash = hash_token("stale-expired-token-for-test")
    old_revoked_hash = hash_token("stale-revoked-token-for-test")
    db.add(RefreshToken(user_id=u.id, token_hash=expired_hash,
                        expires_at=datetime.now() - timedelta(minutes=1)))
    db.add(RefreshToken(user_id=u.id, token_hash=old_revoked_hash,
                        expires_at=datetime.now() + timedelta(days=5),
                        revoked_at=datetime.now() - timedelta(hours=25)))
    db.commit()
    db.close()

    _login("zhouqi")
    db = SessionLocal()
    assert db.query(RefreshToken).filter(RefreshToken.token_hash == expired_hash).first() is None
    assert db.query(RefreshToken).filter(RefreshToken.token_hash == old_revoked_hash).first() is None
    db.close()


def test_dashboard_today_yesterday_occupancy_and_room_types():
    """仪表盘今日/昨日入住率口径修复与各房型售卖间数统计回归：
    - 昨日入住、今日退房但尚未办理退房（物理 Room.status=='occupied'）的订单只计入昨日入住率，绝不误计入今日；
    - 今日确认预订（全日 +1.0、钟点 +0.5）计入今日入住率与对应房型售卖间数；
    - 仪表盘今日/昨日入住率、已售间数、今日营收与 /api/reports/summary 100% 一致，且各房型售卖之和等于当日总已售。
    """
    from datetime import date, timedelta
    from app.routers.auth import _login_attempts

    _login_attempts.clear()
    h = _headers(_login("zhouqi")["token"])
    today = date.today()
    yesterday = today - timedelta(days=1)
    tomorrow = today + timedelta(days=1)

    rt_list = client.get("/api/room-types", headers=h).json()
    assert len(rt_list) >= 2
    rt_a, rt_b = rt_list[0], rt_list[1]

    # 选出昨日->今日空闲房（用于验证「昨日入住尚未退房但物理 occupied 不应污染今日」）
    avail_yest = client.get(
        "/api/rooms/available",
        params={"room_type_id": rt_a["id"], "check_in": yesterday.isoformat(), "check_out": today.isoformat(),
                "include_dirty": 1},
        headers=h,
    ).json()
    avail_today_a = client.get(
        "/api/rooms/available",
        params={"room_type_id": rt_a["id"], "check_in": today.isoformat(), "check_out": tomorrow.isoformat(),
                "include_dirty": 1},
        headers=h,
    ).json()
    avail_today_b = client.get(
        "/api/rooms/available",
        params={"room_type_id": rt_b["id"], "check_in": today.isoformat(), "check_out": tomorrow.isoformat(),
                "include_dirty": 1},
        headers=h,
    ).json()
    assert avail_yest and avail_today_a and avail_today_b

    rm_yest = avail_yest[0]
    rm_today_a = next((x for x in avail_today_a if x["id"] != rm_yest["id"]), avail_today_a[0])
    rm_today_b = avail_today_b[0]

    dash_before = client.get("/api/dashboard", headers=h).json()
    rt_today_before = {x["room_type_id"]: x for x in dash_before["room_type_sales_today"]}
    rt_yest_before = {x["room_type_id"]: x for x in dash_before["room_type_sales_yesterday"]}

    # 1) 昨日入住、今日预离且保持 checked_in（物理 Room.status='occupied'）
    r_y = client.post("/api/reservations", headers=h, json={
        "guest_name": "昨住未退客", "guest_phone": "13900098801",
        "room_id": rm_yest["id"], "check_in": yesterday.isoformat(), "check_out": today.isoformat(),
        "rate": 200.0, "status": "confirmed",
    })
    assert r_y.status_code == 200, r_y.text
    rid_y = r_y.json()["id"]
    ci_y = client.post(f"/api/reservations/{rid_y}/check-in", headers=h, json={"room_id": rm_yest["id"]})
    assert ci_y.status_code == 200, ci_y.text

    dash_mid = client.get("/api/dashboard", headers=h).json()
    # 关键断言：昨日已售 +1.0，而今日已售与今日入住率保持不变（不再被物理 occupied 误算！）
    assert dash_mid["sold_yesterday"] == dash_before["sold_yesterday"] + 1.0
    assert dash_mid["sold_today"] == dash_before["sold_today"]
    assert dash_mid["occupancy_today"] == dash_before["occupancy_today"]
    assert dash_mid["revenue_today"] == dash_before["revenue_today"]
    rt_yest_mid = {x["room_type_id"]: x for x in dash_mid["room_type_sales_yesterday"]}
    assert rt_yest_mid[rt_a["id"]]["sold"] == rt_yest_before[rt_a["id"]]["sold"] + 1.0
    assert rt_yest_mid[rt_a["id"]]["overnight"] == rt_yest_before[rt_a["id"]]["overnight"] + 1

    # 2) 今日全日房 +1.0（rt_a）与今日钟点房 +0.5（rt_b）
    r_ta = client.post("/api/reservations", headers=h, json={
        "guest_name": "今日全日客", "guest_phone": "13900098802",
        "room_id": rm_today_a["id"], "check_in": today.isoformat(), "check_out": tomorrow.isoformat(),
        "rate": 220.0, "status": "confirmed",
    })
    assert r_ta.status_code == 200, r_ta.text
    rid_ta = r_ta.json()["id"]

    r_tb = client.post("/api/reservations", headers=h, json={
        "guest_name": "今日钟点客", "guest_phone": "13900098803",
        "room_id": rm_today_b["id"], "check_in": today.isoformat(),
        "stay_type": "hourly", "hours": 3, "rate": 30.0, "total_amount": 90.0, "status": "confirmed",
    })
    assert r_tb.status_code == 200, r_tb.text
    rid_tb = r_tb.json()["id"]

    dash_after = client.get("/api/dashboard", headers=h).json()
    sm_today = client.get(
        f"/api/reports/summary?from_date={today.isoformat()}&to_date={today.isoformat()}", headers=h
    ).json()
    sm_yest = client.get(
        f"/api/reports/summary?from_date={yesterday.isoformat()}&to_date={yesterday.isoformat()}", headers=h
    ).json()

    assert dash_after["sold_today"] == dash_before["sold_today"] + 1.5
    assert dash_after["occupancy_today"] == sm_today["occupancy"]
    assert dash_after["sold_today"] == sm_today["sold_nights"]
    assert dash_after["revenue_today"] == sm_today["revenue_total"]
    assert dash_after["occupancy_yesterday"] == sm_yest["occupancy"]
    assert dash_after["sold_yesterday"] == sm_yest["sold_nights"]

    rt_today_after = {x["room_type_id"]: x for x in dash_after["room_type_sales_today"]}
    assert rt_today_after[rt_a["id"]]["sold"] == rt_today_before[rt_a["id"]]["sold"] + 1.0
    assert rt_today_after[rt_a["id"]]["overnight"] == rt_today_before[rt_a["id"]]["overnight"] + 1
    assert rt_today_after[rt_b["id"]]["sold"] == rt_today_before[rt_b["id"]]["sold"] + 0.5
    assert rt_today_after[rt_b["id"]]["hourly"] == rt_today_before[rt_b["id"]]["hourly"] + 1
    assert round(sum(x["sold"] for x in dash_after["room_type_sales_today"]), 2) == dash_after["sold_today"]
    assert round(sum(x["sold"] for x in dash_after["room_type_sales_yesterday"]), 2) == dash_after["sold_yesterday"]

    # 清理测试数据
    assert client.post(f"/api/reservations/{rid_y}/check-out", headers=h,
                       json={"force": True, "payments": []}).status_code == 200
    assert client.post(f"/api/reservations/{rid_ta}/cancel", headers=h).status_code == 200
    assert client.post(f"/api/reservations/{rid_tb}/cancel", headers=h).status_code == 200


def test_report_insights_rbac_rule_and_llm_hybrid(monkeypatch):
    """经营解读与指导回归：仅管理员/超管权限 + 口径同源 + 空周期拦截 + 大模型脱敏/缓存/降级"""
    import json as _json
    from datetime import date, timedelta
    import httpx
    from app import config as app_config
    from app.routers.auth import _login_attempts
    from app.services.report_insights import clear_insight_caches

    _login_attempts.clear()
    clear_insight_caches()

    h_staff = _headers(_login("zhouqi")["token"])
    h_admin = _headers(_login("wanglin")["token"])
    h_super = _headers(_login("admin")["token"])

    today = date.today()
    frm = (today - timedelta(days=6)).isoformat()
    to = today.isoformat()

    # 1) RBAC：前台被 403 拦截，管理员与超管可访问
    assert client.get(
        f"/api/reports/insights/snapshot?from_date={frm}&to_date={to}", headers=h_staff
    ).status_code == 403
    assert client.post(
        "/api/reports/insights/enhance", headers=h_staff, json={"from_date": frm, "to_date": to}
    ).status_code == 403

    # 2) 未配置大模型时：毫秒级规则诊断，且当期核心口径与 /api/reports/summary 100% 同源
    monkeypatch.setattr(app_config, "LLM_BASE_URL", "")
    monkeypatch.setattr(app_config, "LLM_API_KEY", "")
    monkeypatch.setattr(app_config, "LLM_MODEL", "")

    snap_r = client.get(
        f"/api/reports/insights/snapshot?from_date={frm}&to_date={to}", headers=h_admin
    )
    assert snap_r.status_code == 200, snap_r.text
    snap_data = snap_r.json()
    summary = client.get(f"/api/reports/summary?from_date={frm}&to_date={to}", headers=h_admin).json()
    assert snap_data["source"] == "rule"
    assert snap_data["llm_enabled"] is False
    assert snap_data["can_enhance"] is False
    assert snap_data["snapshot"]["current"]["occupancy"] == summary["occupancy"]
    assert snap_data["snapshot"]["current"]["adr"] == summary["adr"]
    assert snap_data["snapshot"]["current"]["revpar"] == summary["revpar"]
    assert snap_data["snapshot"]["current"]["revenue_total"] == summary["revenue_total"]
    assert len(snap_data["report"]["kpi_explainers"]) == 4
    assert 1 <= len(snap_data["report"]["highlights"]) <= 3
    assert 1 <= len(snap_data["report"]["actions"]) <= 3
    assert "经营解读" in snap_data["report"]["copy_text"]

    # 单日（今天）自动带出 baseline_7d 与 baseline_30d
    one_r = client.get(
        f"/api/reports/insights/snapshot?from_date={to}&to_date={to}", headers=h_admin
    )
    assert one_r.status_code == 200
    assert one_r.json()["snapshot"]["context"]["is_single_day"] is True
    assert one_r.json()["snapshot"]["baseline_7d"] is not None
    assert one_r.json()["snapshot"]["baseline_30d"] is not None

    # 超管可指定 hotel_id 跨店解读
    super_r = client.get(
        f"/api/reports/insights/snapshot?from_date={frm}&to_date={to}&hotel_id=1", headers=h_super
    )
    assert super_r.status_code == 200

    # 3) 无数据未来周期：返回 empty，且即便配了大模型也不触发 can_enhance / 不发外部请求
    monkeypatch.setattr(app_config, "LLM_BASE_URL", "https://mock-llm.local/v1")
    monkeypatch.setattr(app_config, "LLM_API_KEY", "sk-test-secret")
    monkeypatch.setattr(app_config, "LLM_MODEL", "mock-model")
    monkeypatch.setattr(app_config, "LLM_REGEN_COOLDOWN_SECONDS", 15)
    monkeypatch.setattr(app_config, "LLM_RATE_LIMIT_PER_HOUR", 20)

    empty_day = (today + timedelta(days=180)).isoformat()
    empty_r = client.get(
        f"/api/reports/insights/snapshot?from_date={empty_day}&to_date={empty_day}", headers=h_admin
    )
    assert empty_r.status_code == 200
    assert empty_r.json()["report"]["health"] == "empty"
    assert empty_r.json()["can_enhance"] is False

    # 4) 混合大模型流：脱敏校验 + 锁死真实 KPI 数字 + 指纹缓存 + 冷却 + 故障降级
    calls: list[dict] = []

    class _FakeResp:
        def __init__(self, payload: dict):
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    orig_post = httpx.Client.post

    def _fake_post(self, url, headers=None, json=None, **kwargs):
        if not str(url).startswith("https://mock-llm.local"):
            return orig_post(self, url, headers=headers, json=json, **kwargs)
        calls.append({"url": url, "headers": headers, "json": json})
        ai_json = {
            "health": "good",
            "health_label": "经营良好",
            "headline": "AI 测试结论：近 7 天出租率稳健，爆款房型有提价空间。",
            "summary": "整体量价表现健康，建议周末小幅提价。",
            "kpi_explainers": [
                {"key": "occupancy", "status": "good", "plain_meaning": "卖房比例高", "diagnosis": "表现不错"},
                {"key": "adr", "status": "good", "plain_meaning": "成交均价", "diagnosis": "价格合理"},
                {"key": "revpar", "status": "good", "plain_meaning": "单房真实产出", "diagnosis": "效率稳健"},
                {"key": "revenue", "status": "good", "plain_meaning": "总营业额", "diagnosis": "入账稳定"},
            ],
            "highlights": [{"type": "positive", "title": "出租稳定", "detail": "核心房型表现突出"}],
            "actions": [{
                "priority": "high",
                "category": "定价调价",
                "title": "周末小幅试探提价 ¥15",
                "detail": "周五周六余房紧张时上调 ¥15。",
                "expected_impact": "直接提升单房毛利。",
            }],
        }
        return _FakeResp({"choices": [{"message": {"content": _json.dumps(ai_json, ensure_ascii=False)}}]})

    monkeypatch.setattr(httpx.Client, "post", _fake_post)

    # 阶段一：未命中缓存 → 返回规则版且 can_enhance=True
    s1 = client.get(
        f"/api/reports/insights/snapshot?from_date={frm}&to_date={to}", headers=h_admin
    ).json()
    assert s1["source"] == "rule"
    assert s1["can_enhance"] is True

    # 阶段二：调大模型增强 → 返回 AI 版
    e1 = client.post(
        "/api/reports/insights/enhance", headers=h_admin, json={"from_date": frm, "to_date": to, "force": False}
    )
    assert e1.status_code == 200, e1.text
    e1_data = e1.json()
    assert e1_data["source"] == "ai"
    assert e1_data["cached"] is False
    assert e1_data["model"] == "mock-model"
    assert e1_data["report"]["headline"].startswith("AI 测试结论")
    # 锁定真实 KPI 展示值不被模型改写
    occ_kpi = next(k for k in e1_data["report"]["kpi_explainers"] if k["key"] == "occupancy")
    assert occ_kpi["value_text"] == f"{summary['occupancy']}%"
    assert len(calls) == 1
    # 严禁向外部大模型透传客人姓名或手机号等 PII
    sent_text = _json.dumps(calls[0]["json"], ensure_ascii=False)
    assert "李强" not in sent_text
    assert "138" not in sent_text

    # 再次访问阶段一：直接命中 AI 缓存（不重复调用大模型）
    s2 = client.get(
        f"/api/reports/insights/snapshot?from_date={frm}&to_date={to}", headers=h_admin
    ).json()
    assert s2["source"] == "ai"
    assert s2["cached"] is True
    assert s2["can_enhance"] is False
    assert len(calls) == 1

    # 强制重生成连续触发冷却：第 1 次放行，紧接着第 2 次命中冷却并保住缓存
    e_force1 = client.post(
        "/api/reports/insights/enhance", headers=h_admin, json={"from_date": frm, "to_date": to, "force": True}
    ).json()
    assert e_force1["source"] == "ai"
    assert len(calls) == 2

    e_force2 = client.post(
        "/api/reports/insights/enhance", headers=h_admin, json={"from_date": frm, "to_date": to, "force": True}
    ).json()
    assert e_force2["source"] == "ai"
    assert e_force2["cached"] is True
    assert "频繁" in (e_force2["fallback_reason"] or "")
    assert len(calls) == 2

    # 大模型异常时自动平滑降级为内置规则诊断（不抛 500）
    clear_insight_caches()

    def _boom_post(self, url, **kwargs):
        if not str(url).startswith("https://mock-llm.local"):
            return orig_post(self, url, **kwargs)
        raise httpx.TimeoutException("timeout")

    monkeypatch.setattr(httpx.Client, "post", _boom_post)
    e_fail = client.post(
        "/api/reports/insights/enhance", headers=h_admin, json={"from_date": frm, "to_date": to, "force": False}
    )
    assert e_fail.status_code == 200
    assert e_fail.json()["source"] == "rule"
    assert "降级" in (e_fail.json()["fallback_reason"] or "") or "切换" in (e_fail.json()["fallback_reason"] or "")
    clear_insight_caches()




