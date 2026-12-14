"""빵집 대기·예약 서비스 API (Flask + MySQL)"""
import os
import re
import time
import uuid
from datetime import datetime, timezone, timedelta
from functools import wraps

import pymysql
from flask import Flask, jsonify, request, session
from werkzeug.security import generate_password_hash, check_password_hash

KST = timezone(timedelta(hours=9))
STATUSES = ["waiting", "called", "done"]  # 대기 → 호출 → 수령 완료 (취소는 별도)
STATUS_KO = {"waiting": "대기", "called": "호출", "done": "수령 완료", "cancelled": "취소"}
ALLOWED_IMG = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp", "gif": "image/gif"}

app = Flask(__name__)
app.json.ensure_ascii = False
app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024  # 이미지 업로드 최대 10MB
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-change-me")

ADMIN_ID = os.environ.get("ADMIN_ID", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "1234")
S3_BASE_URL = os.environ.get("S3_BASE_URL", "").rstrip("/")
# 예: https://버킷.s3.ap-southeast-2.amazonaws.com/images → 버킷, 리전, 경로(images)
_m = re.match(r"https://([^.]+)\.s3[.-]([a-z0-9-]+)\.amazonaws\.com/?(.*)$", S3_BASE_URL)
S3_BUCKET, S3_REGION, S3_PREFIX = (_m.group(1), _m.group(2), _m.group(3).strip("/")) if _m else (None, None, "")

SEED_BREADS = [
    ("소보로빵", 2000, "bread1.jpg"),
    ("단팥빵", 1800, "bread2.jpg"),
    ("크루아상", 3500, "bread3.jpg"),
    ("소금빵", 3000, "bread4.jpg"),
    ("바게트", 4000, "bread5.jpg"),
]


def today():
    return datetime.now(KST).date()


def get_db():
    return pymysql.connect(
        host=os.environ.get("DB_HOST", "db"),
        user=os.environ.get("DB_USER", "bakery"),
        password=os.environ.get("DB_PASSWORD", "bakery"),
        database=os.environ.get("DB_NAME", "bakery"),
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=False,
    )


def init_db():
    """MySQL이 준비될 때까지 기다린 뒤 테이블 생성, 빵 기본 데이터 입력."""
    for i in range(60):
        try:
            conn = get_db()
            break
        except pymysql.err.OperationalError:
            print(f"DB 연결 대기 중... ({i + 1})", flush=True)
            time.sleep(2)
    else:
        raise RuntimeError("DB에 연결할 수 없습니다")
    with conn.cursor() as cur:
        cur.execute("""CREATE TABLE IF NOT EXISTS breads (
            id INT AUTO_INCREMENT PRIMARY KEY,
            name VARCHAR(50) NOT NULL,
            price INT NOT NULL,
            image_file VARCHAR(200),
            remaining INT NOT NULL DEFAULT 0,
            active TINYINT(1) NOT NULL DEFAULT 1,
            onsite_reserve INT NOT NULL DEFAULT 0,
            CHECK (remaining >= 0))""")
        cur.execute("""CREATE TABLE IF NOT EXISTS productions (
            id INT AUTO_INCREMENT PRIMARY KEY,
            bread_id INT NOT NULL,
            qty INT NOT NULL,
            mode ENUM('set','add') NOT NULL DEFAULT 'add',
            biz_date DATE NOT NULL,
            created_at DATETIME NOT NULL,
            FOREIGN KEY (bread_id) REFERENCES breads(id))""")
        cur.execute("""CREATE TABLE IF NOT EXISTS tickets (
            id INT AUTO_INCREMENT PRIMARY KEY,
            source ENUM('mobile','onsite') NOT NULL,
            name VARCHAR(50),
            phone VARCHAR(20),
            pin_hash VARCHAR(255),
            status ENUM('waiting','called','done','cancelled') NOT NULL DEFAULT 'waiting',
            paid TINYINT(1) NOT NULL DEFAULT 0,
            biz_date DATE NOT NULL,
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL,
            INDEX (biz_date, status))""")
        cur.execute("""CREATE TABLE IF NOT EXISTS reservations (
            id INT AUTO_INCREMENT PRIMARY KEY,
            ticket_id INT NOT NULL,
            bread_id INT NOT NULL,
            qty INT NOT NULL,
            unit_price INT NOT NULL DEFAULT 0,
            FOREIGN KEY (ticket_id) REFERENCES tickets(id),
            FOREIGN KEY (bread_id) REFERENCES breads(id))""")
        migrate(cur)
        cur.execute("SELECT COUNT(*) AS c FROM breads")
        if cur.fetchone()["c"] == 0:
            cur.executemany(
                "INSERT INTO breads (name, price, image_file, remaining) VALUES (%s,%s,%s,0)",
                SEED_BREADS)
    conn.commit()
    conn.close()


def migrate(cur):
    """이전 버전으로 만든 DB에 새 컬럼 추가 (데이터는 그대로 유지)."""
    def has_col(table, col):
        cur.execute("""SELECT COUNT(*) AS c FROM information_schema.COLUMNS
                       WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND COLUMN_NAME=%s""", (table, col))
        return cur.fetchone()["c"] > 0
    if not has_col("breads", "active"):
        cur.execute("ALTER TABLE breads ADD COLUMN active TINYINT(1) NOT NULL DEFAULT 1")
    if not has_col("breads", "onsite_reserve"):
        cur.execute("ALTER TABLE breads ADD COLUMN onsite_reserve INT NOT NULL DEFAULT 0")
    if not has_col("productions", "mode"):
        cur.execute("ALTER TABLE productions ADD COLUMN mode ENUM('set','add') NOT NULL DEFAULT 'add'")
    if not has_col("reservations", "unit_price"):
        cur.execute("ALTER TABLE reservations ADD COLUMN unit_price INT NOT NULL DEFAULT 0")
        cur.execute("""UPDATE reservations r JOIN breads b ON b.id=r.bread_id SET r.unit_price=b.price""")
    cur.execute("""ALTER TABLE tickets MODIFY status ENUM('waiting','called','done','cancelled')
                   NOT NULL DEFAULT 'waiting'""")


def err(msg, code=400):
    return jsonify({"error": msg}), code


def admin_required(f):
    @wraps(f)
    def wrapper(*a, **kw):
        if not session.get("admin"):
            return err("운영자 로그인이 필요합니다", 401)
        return f(*a, **kw)
    return wrapper


def bread_json(b):
    return {
        "id": b["id"], "name": b["name"], "price": b["price"],
        "remaining": b["remaining"], "sold_out": b["remaining"] <= 0, "active": bool(b["active"]),
        "onsite_reserve": b["onsite_reserve"],
        # 모바일 예약 가능 수량 = 남은 수량 - 현장 확보 수량
        "mobile_available": max(0, b["remaining"] - b["onsite_reserve"]),
        "image_url": f"{S3_BASE_URL}/{b['image_file']}" if S3_BASE_URL and b["image_file"] else None,
    }


def load_items(cur, ticket_ids):
    if not ticket_ids:
        return {}
    marks = ",".join(["%s"] * len(ticket_ids))
    cur.execute(f"""SELECT r.ticket_id, b.name, r.unit_price AS price, r.qty FROM reservations r
                   JOIN breads b ON b.id = r.bread_id WHERE r.ticket_id IN ({marks})
                   ORDER BY r.id""", ticket_ids)
    items = {}
    for r in cur.fetchall():
        items.setdefault(r["ticket_id"], []).append(
            {"name": r["name"], "qty": r["qty"], "price": r["price"]})
    return items


def create_ticket(source, data):
    """대기 등록 + 빵 예약(남은 수량 차감)을 하나의 트랜잭션으로 처리."""
    try:
        items = [{"bread_id": int(i["bread_id"]), "qty": int(i.get("qty") or 0)}
                 for i in (data.get("items") or [])]
    except (TypeError, ValueError, KeyError):
        return err("예약 정보가 올바르지 않습니다")
    items = [i for i in items if i["qty"] > 0]
    if not items:
        return err("예약할 빵을 1개 이상 선택하세요")
    for i in items:
        if int(i["qty"]) > 10:
            return err("빵 1종류당 최대 10개까지 예약할 수 있습니다")
    phone = (data.get("phone") or "").replace("-", "").strip()
    name = (data.get("name") or "").strip()[:50] or None
    pin = (data.get("pin") or "").strip()
    pin_hash = None
    if source == "mobile":
        if not (phone.isdigit() and 10 <= len(phone) <= 11):
            return err("전화번호를 정확히 입력하세요 (숫자 10~11자리)")
        if not (pin.isdigit() and len(pin) == 4):
            return err("PIN은 숫자 4자리입니다")
        pin_hash = generate_password_hash(pin)
    elif phone and not (phone.isdigit() and 10 <= len(phone) <= 11):
        return err("전화번호를 정확히 입력하세요 (숫자 10~11자리)")

    now = datetime.now(KST).replace(tzinfo=None)
    conn = get_db()
    try:
        with conn.cursor() as cur:
            if phone:
                cur.execute("""SELECT id FROM tickets WHERE phone=%s AND biz_date=%s
                               AND status IN ('waiting','called')""", (phone, today()))
                dup = cur.fetchone()
                if dup:
                    conn.rollback()
                    return err(f"이미 대기 중인 번호입니다 (대기번호 {dup['id']}번)", 409)
            # 1) 남은 수량부터 차감 (실패하면 대기번호를 발급하지 않음 → 번호가 건너뛰지 않음)
            for i in items:
                bid, qty = int(i["bread_id"]), int(i["qty"])
                # 조건부 UPDATE 한 문장으로 차감 → 동시 예약 시에도 음수가 되지 않음
                # 모바일 예약은 현장 확보 수량을 남겨둬야 함, 현장(직원) 등록은 남은 수량 전체 사용 가능
                cur.execute("""UPDATE breads SET remaining = remaining - %s
                               WHERE id=%s AND active=1 AND remaining - %s >= IF(%s='mobile', onsite_reserve, 0)""",
                            (qty, bid, qty, source))
                if cur.rowcount == 0:
                    cur.execute("SELECT name, remaining, active, onsite_reserve FROM breads WHERE id=%s", (bid,))
                    b = cur.fetchone()
                    conn.rollback()
                    if not b or not b["active"]:
                        return err("존재하지 않는 빵입니다", 404)
                    avail = b["remaining"] - (b["onsite_reserve"] if source == "mobile" else 0)
                    if avail <= 0:
                        return err(f"{b['name']}은(는) " + ("모바일 예약이 마감되었습니다 (남은 빵은 현장 손님용)" if source == "mobile" and b["remaining"] > 0 else "품절입니다"), 409)
                    return err(f"{b['name']}의 예약 가능 수량({avail}개)보다 많이 예약할 수 없습니다", 409)
            # 2) 대기번호 발급 + 예약 내역 저장
            cur.execute("""INSERT INTO tickets (source, name, phone, pin_hash, biz_date, created_at, updated_at)
                           VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                        (source, name, phone or None, pin_hash, today(), now, now))
            ticket_id = cur.lastrowid
            # 예약 시점의 가격을 함께 저장 → 나중에 가격이 바뀌어도 예약 금액·내역은 그대로
            cur.executemany("""INSERT INTO reservations (ticket_id, bread_id, qty, unit_price)
                               SELECT %s, id, %s, price FROM breads WHERE id=%s""",
                            [(ticket_id, i["qty"], i["bread_id"]) for i in items])
            conn.commit()
            total = 0
            for it in load_items(cur, [ticket_id]).get(ticket_id, []):
                total += it["price"] * it["qty"]
        return jsonify({"ticket_no": ticket_id, "total": total}), 201
    finally:
        conn.close()


# ---------------- 손님 API ----------------
@app.get("/api/health")
def health():
    return {"status": "ok"}


@app.get("/api/breads")
def list_breads():
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM breads WHERE active=1 ORDER BY id")
        rows = cur.fetchall()
    conn.close()
    return jsonify([bread_json(b) for b in rows])


@app.get("/api/board")
def board():
    """손님용 현황판: 준비 중(대기) 앞쪽 번호 몇 개 + 호출(준비 완료)된 번호."""
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("""SELECT id FROM tickets WHERE biz_date=%s AND status='waiting' ORDER BY id LIMIT 8""", (today(),))
        waiting = [r["id"] for r in cur.fetchall()]
        cur.execute("""SELECT COUNT(*) AS c FROM tickets WHERE biz_date=%s AND status='waiting'""", (today(),))
        total = cur.fetchone()["c"]
        cur.execute("""SELECT id FROM tickets WHERE biz_date=%s AND status='called' ORDER BY updated_at DESC""", (today(),))
        called = [r["id"] for r in cur.fetchall()]
    conn.close()
    return jsonify({"waiting": waiting, "waiting_total": total, "called": called})


@app.post("/api/tickets")
def register_mobile():
    return create_ticket("mobile", request.get_json(force=True, silent=True) or {})


@app.get("/api/tickets/<int:no>")
def ticket_status(no):
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM tickets WHERE id=%s", (no,))
        t = cur.fetchone()
        if not t:
            conn.close()
            return err("존재하지 않는 대기번호입니다", 404)
        ahead = 0
        if t["status"] == "waiting":
            cur.execute("""SELECT COUNT(*) AS c FROM tickets WHERE biz_date=%s
                           AND status='waiting' AND id < %s""", (t["biz_date"], no))
            ahead = cur.fetchone()["c"]
        items = load_items(cur, [no]).get(no, [])
    conn.close()
    return jsonify({
        "ticket_no": no, "status": t["status"], "status_ko": STATUS_KO[t["status"]],
        "ahead": ahead, "paid": bool(t["paid"]), "items": items,
        "total": sum(i["price"] * i["qty"] for i in items),
        "date": t["biz_date"].isoformat(),
    })


def cancel_ticket(no, check_pin=None):
    """예약 취소: 상태를 '취소'로 바꾸고 예약한 빵 수량을 남은 수량에 되돌림."""
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM tickets WHERE id=%s FOR UPDATE", (no,))
            t = cur.fetchone()
            if not t:
                return err("존재하지 않는 대기번호입니다", 404)
            if check_pin is not None:
                if not t["pin_hash"]:
                    return err("현장 등록 손님은 직원에게 취소를 요청하세요", 403)
                if not check_password_hash(t["pin_hash"], check_pin):
                    return err("PIN이 일치하지 않습니다", 403)
            if t["status"] not in ("waiting", "called"):
                return err(f"'{STATUS_KO[t['status']]}' 상태는 취소할 수 없습니다", 409)
            cur.execute("""UPDATE breads b JOIN reservations r ON r.bread_id=b.id
                           SET b.remaining = b.remaining + r.qty WHERE r.ticket_id=%s""", (no,))
            cur.execute("UPDATE tickets SET status='cancelled', updated_at=%s WHERE id=%s",
                        (datetime.now(KST).replace(tzinfo=None), no))
        conn.commit()
        msg = "예약이 취소되었습니다"
        if t["paid"]:
            msg += " (결제 금액은 환불 처리됩니다 - 모의)"
        return {"ok": True, "message": msg}
    finally:
        conn.close()


@app.post("/api/tickets/<int:no>/cancel")
def cancel_by_customer(no):
    pin = ((request.get_json(force=True, silent=True) or {}).get("pin") or "").strip()
    return cancel_ticket(no, check_pin=pin)


@app.post("/api/tickets/<int:no>/pay")
def pay(no):
    """결제 흐름(모의 결제): 실제 PG 연동 없이 PIN 확인 후 결제 완료로 표시."""
    pin = ((request.get_json(force=True, silent=True) or {}).get("pin") or "").strip()
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pin_hash, paid, status FROM tickets WHERE id=%s", (no,))
            t = cur.fetchone()
            if not t:
                return err("존재하지 않는 대기번호입니다", 404)
            if not t["pin_hash"] or not check_password_hash(t["pin_hash"], pin):
                return err("PIN이 일치하지 않습니다", 403)
            if t["paid"]:
                return err("이미 결제가 완료되었습니다", 409)
            if t["status"] == "cancelled":
                return err("취소된 예약은 결제할 수 없습니다", 409)
            cur.execute("UPDATE tickets SET paid=1 WHERE id=%s", (no,))
        conn.commit()
        return {"ok": True, "message": "결제가 완료되었습니다 (모의 결제)"}
    finally:
        conn.close()


# ---------------- 운영자 API ----------------
@app.post("/api/admin/login")
def admin_login():
    d = request.get_json(force=True, silent=True) or {}
    if d.get("id") == ADMIN_ID and d.get("password") == ADMIN_PASSWORD:
        session["admin"] = True
        return {"ok": True}
    return err("아이디 또는 비밀번호가 올바르지 않습니다", 401)


@app.post("/api/admin/logout")
def admin_logout():
    session.clear()
    return {"ok": True}


@app.get("/api/admin/me")
def admin_me():
    return {"admin": bool(session.get("admin"))}


@app.post("/api/admin/breads/<int:bid>/produce")
@admin_required
def produce(bid):
    """회차 생산 수량. mode=set: 남은 수량을 입력값으로 덮어쓰기(등록), mode=add: 남은 수량에 더하기(추가)."""
    d = request.get_json(force=True, silent=True) or {}
    mode = d.get("mode", "add")
    if mode not in ("set", "add"):
        return err("mode는 set 또는 add 입니다")
    try:
        qty = int(d.get("qty"))
    except (TypeError, ValueError):
        return err("수량은 숫자로 입력하세요")
    low = 0 if mode == "set" else 1
    if not low <= qty <= 500:
        return err(f"수량은 {low}~500 사이로 입력하세요")
    try:
        reserve = int(d.get("reserve") or 0)  # 이번 생산분 중 현장 확보 수량 (생산과 한 번에 반영)
    except (TypeError, ValueError):
        return err("현장 확보 수량은 숫자로 입력하세요")
    if not 0 <= reserve <= qty:
        return err("현장 확보 수량은 0 이상, 생산 수량 이하로 입력하세요")
    now = datetime.now(KST).replace(tzinfo=None)
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM breads WHERE id=%s AND active=1 FOR UPDATE", (bid,))
            if not cur.fetchone():
                conn.rollback()
                return err("존재하지 않는 빵입니다", 404)
            if mode == "set":
                cur.execute("UPDATE breads SET remaining = %s, onsite_reserve = %s WHERE id=%s", (qty, reserve, bid))
            else:
                cur.execute("""UPDATE breads SET remaining = remaining + %s,
                               onsite_reserve = LEAST(onsite_reserve + %s, remaining) WHERE id=%s""", (qty, reserve, bid))
            cur.execute("INSERT INTO productions (bread_id, qty, mode, biz_date, created_at) VALUES (%s,%s,%s,%s,%s)",
                        (bid, qty, mode, today(), now))
            cur.execute("SELECT * FROM breads WHERE id=%s", (bid,))
            b = cur.fetchone()
        conn.commit()
        return jsonify(bread_json(b))
    finally:
        conn.close()


@app.post("/api/admin/breads/<int:bid>/reserve")
@admin_required
def set_reserve(bid):
    """현장 확보 수량 설정: 모바일 예약은 이 수량을 남겨두고만 가능."""
    try:
        n = int((request.get_json(force=True, silent=True) or {}).get("qty"))
    except (TypeError, ValueError):
        return err("수량은 숫자로 입력하세요")
    if not 0 <= n <= 500:
        return err("현장 확보 수량은 0~500 사이로 입력하세요")
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("UPDATE breads SET onsite_reserve=%s WHERE id=%s AND active=1", (n, bid))
        cur.execute("SELECT * FROM breads WHERE id=%s AND active=1", (bid,))
        b = cur.fetchone()
    conn.commit()
    conn.close()
    if not b:
        return err("존재하지 않는 빵입니다", 404)
    return jsonify(bread_json(b))


@app.get("/api/admin/breads")
@admin_required
def admin_breads():
    """운영자용 빵 목록."""
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM breads WHERE active=1 ORDER BY id")
        rows = cur.fetchall()
    conn.close()
    return jsonify([bread_json(b) for b in rows])


def upload_image_to_s3(file):
    """운영자가 올린 이미지를 S3(images/ 경로)에 저장하고 파일 이름을 돌려줌. EC2의 IAM 역할 권한 사용."""
    if not S3_BUCKET:
        raise ValueError("S3_BASE_URL이 설정되지 않아 이미지를 올릴 수 없습니다 (.env 확인)")
    ext = (file.filename or "").rsplit(".", 1)[-1].lower()
    if ext not in ALLOWED_IMG:
        raise ValueError("이미지는 jpg, png, webp, gif 파일만 올릴 수 있습니다")
    import boto3  # 필요할 때만 불러옴
    name = f"{uuid.uuid4().hex[:12]}.{ext}"
    key = f"{S3_PREFIX}/{name}" if S3_PREFIX else name
    boto3.client("s3", region_name=S3_REGION).upload_fileobj(
        file.stream, S3_BUCKET, key, ExtraArgs={"ContentType": ALLOWED_IMG[ext]})
    return name


def parse_name_price(d, required):
    out = {}
    if "name" in d or required:
        name = (d.get("name") or "").strip()
        if not 1 <= len(name) <= 50:
            raise ValueError("빵 이름은 1~50자로 입력하세요")
        out["name"] = name
    if "price" in d or required:
        try:
            price = int(d.get("price"))
        except (TypeError, ValueError):
            raise ValueError("가격은 숫자로 입력하세요")
        if not 100 <= price <= 100000:
            raise ValueError("가격은 100~100,000원 사이로 입력하세요")
        out["price"] = price
    return out


@app.post("/api/admin/breads")
@admin_required
def add_bread():
    """빵 추가 (multipart: name, price, image 선택)."""
    try:
        f = parse_name_price(request.form, required=True)
        img = request.files.get("image")
        image_file = upload_image_to_s3(img) if img and img.filename else None
    except ValueError as e:
        return err(str(e))
    except Exception as e:
        return err(f"S3 업로드 실패: {e}", 500)
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("INSERT INTO breads (name, price, image_file, remaining) VALUES (%s,%s,%s,0)",
                    (f["name"], f["price"], image_file))
        cur.execute("SELECT * FROM breads WHERE id=%s", (cur.lastrowid,))
        b = cur.fetchone()
    conn.commit()
    conn.close()
    return jsonify(bread_json(b)), 201


@app.patch("/api/admin/breads/<int:bid>")
@admin_required
def rename_bread(bid):
    """빵 이름 수정. 가격은 수정하지 않음 (가격을 바꾸려면 삭제 후 새 빵으로 추가)."""
    d = request.get_json(force=True, silent=True) or {}
    if "price" in d:
        return err("가격은 수정할 수 없습니다. 빵을 삭제하고 새 가격으로 다시 추가하세요")
    try:
        f = parse_name_price({"name": d.get("name")}, required=False)
    except ValueError as e:
        return err(str(e))
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("UPDATE breads SET name=%s WHERE id=%s AND active=1", (f["name"], bid))
        cur.execute("SELECT * FROM breads WHERE id=%s AND active=1", (bid,))
        b = cur.fetchone()
    conn.commit()
    conn.close()
    if not b:
        return err("존재하지 않는 빵입니다", 404)
    return jsonify(bread_json(b))


@app.delete("/api/admin/breads/<int:bid>")
@admin_required
def delete_bread(bid):
    """빵 삭제. 지난 예약 내역을 보존하기 위해 실제 행은 지우지 않고 목록에서만 숨김."""
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("SELECT name FROM breads WHERE id=%s AND active=1", (bid,))
        b = cur.fetchone()
        if not b:
            conn.close()
            return err("존재하지 않는 빵입니다", 404)
        cur.execute("UPDATE breads SET active=0, remaining=0 WHERE id=%s", (bid,))
    conn.commit()
    conn.close()
    return {"ok": True, "message": f"{b['name']}을(를) 삭제했습니다"}


@app.post("/api/admin/breads/<int:bid>/image")
@admin_required
def change_image(bid):
    img = request.files.get("image")
    if not img or not img.filename:
        return err("이미지 파일을 선택하세요")
    try:
        name = upload_image_to_s3(img)
    except ValueError as e:
        return err(str(e))
    except Exception as e:
        return err(f"S3 업로드 실패: {e}", 500)
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("UPDATE breads SET image_file=%s WHERE id=%s AND active=1", (name, bid))
        cur.execute("SELECT * FROM breads WHERE id=%s", (bid,))
        b = cur.fetchone()
    conn.commit()
    conn.close()
    if not b:
        return err("존재하지 않는 빵입니다", 404)
    return jsonify(bread_json(b))


@app.post("/api/admin/tickets")
@admin_required
def register_onsite():
    return create_ticket("onsite", request.get_json(force=True, silent=True) or {})


@app.get("/api/admin/queue")
@admin_required
def queue():
    """두 경로(모바일·현장) 손님을 한 목록에서 등록 순서대로."""
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM tickets WHERE biz_date=%s ORDER BY id", (today(),))
        rows = cur.fetchall()
        items = load_items(cur, [r["id"] for r in rows])
    conn.close()
    return jsonify([{
        "ticket_no": r["id"], "source": r["source"], "name": r["name"],
        "phone_tail": r["phone"][-4:] if r["phone"] else None,
        "status": r["status"], "status_ko": STATUS_KO[r["status"]], "paid": bool(r["paid"]),
        "created_at": r["created_at"].strftime("%H:%M"), "items": items.get(r["id"], []),
    } for r in rows])


@app.post("/api/admin/tickets/<int:no>/status")
@admin_required
def change_status(no):
    new = (request.get_json(force=True, silent=True) or {}).get("status")
    if new not in STATUSES:
        return err("상태 값이 올바르지 않습니다")
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT status FROM tickets WHERE id=%s FOR UPDATE", (no,))
            t = cur.fetchone()
            if not t:
                return err("존재하지 않는 대기번호입니다", 404)
            if t["status"] == "cancelled" or STATUSES.index(new) != STATUSES.index(t["status"]) + 1:
                return err(f"'{STATUS_KO[t['status']]}' 상태에서 '{STATUS_KO[new]}'(으)로 바꿀 수 없습니다 "
                           "(대기 → 호출 → 수령 완료 순서)", 409)
            cur.execute("UPDATE tickets SET status=%s, updated_at=%s WHERE id=%s",
                        (new, datetime.now(KST).replace(tzinfo=None), no))
        conn.commit()
        return {"ok": True, "status": new, "status_ko": STATUS_KO[new]}
    finally:
        conn.close()


@app.post("/api/admin/tickets/<int:no>/cancel")
@admin_required
def cancel_by_admin(no):
    return cancel_ticket(no)


@app.get("/api/admin/report")
@admin_required
def report():
    """영업 종료 후 내역: 빵별 예약 수량 + 각 대기번호의 최종 상태."""
    date = request.args.get("date") or today().isoformat()
    try:
        datetime.strptime(date, "%Y-%m-%d")
    except ValueError:
        return err("날짜 형식은 YYYY-MM-DD 입니다")
    conn = get_db()
    with conn.cursor() as cur:
        # 취소된 예약은 제외, 금액은 예약 당시 가격(unit_price)으로 계산
        cur.execute("""SELECT b.id, b.name, b.active,
                COALESCE((SELECT SUM(p.qty) FROM productions p WHERE p.bread_id=b.id AND p.biz_date=%s),0) AS produced,
                COALESCE((SELECT SUM(r.qty) FROM reservations r JOIN tickets t ON t.id=r.ticket_id
                          WHERE r.bread_id=b.id AND t.biz_date=%s AND t.status<>'cancelled'),0) AS reserved,
                COALESCE((SELECT SUM(r.qty*r.unit_price) FROM reservations r JOIN tickets t ON t.id=r.ticket_id
                          WHERE r.bread_id=b.id AND t.biz_date=%s AND t.status<>'cancelled'),0) AS sales,
                COALESCE((SELECT SUM(r.qty) FROM reservations r JOIN tickets t ON t.id=r.ticket_id
                          WHERE r.bread_id=b.id AND t.biz_date=%s AND t.status='cancelled'),0) AS cancelled
                FROM breads b ORDER BY b.id""", (date, date, date, date))
        rows = [r for r in cur.fetchall() if r["active"] or r["produced"] or r["reserved"] or r["cancelled"]]  # 삭제된 빵은 그날 기록이 있을 때만
        breads = [{"name": r["name"], "produced": int(r["produced"]), "reserved": int(r["reserved"]),
                   "sales": int(r["sales"]), "cancelled": int(r["cancelled"])} for r in rows]
        cur.execute("""SELECT id, source, name, status, paid, created_at, updated_at
                       FROM tickets WHERE biz_date=%s ORDER BY id""", (date,))
        rows = cur.fetchall()
        items = load_items(cur, [r["id"] for r in rows])
    conn.close()
    tickets = [{"ticket_no": r["id"], "source": r["source"], "name": r["name"],
                "status": r["status"], "status_ko": STATUS_KO[r["status"]], "paid": bool(r["paid"]),
                "items": items.get(r["id"], [])} for r in rows]
    summary = {s: sum(1 for t in tickets if t["status"] == s) for s in STATUSES + ["cancelled"]}
    return jsonify({"date": date, "breads": breads, "tickets": tickets, "summary": summary})


init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
