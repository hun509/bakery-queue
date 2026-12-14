"""빵집 대기·예약 서비스 API (Flask + MySQL)"""
import os
import time
from datetime import datetime, timezone, timedelta
from functools import wraps

import pymysql
from flask import Flask, jsonify, request, session
from werkzeug.security import generate_password_hash, check_password_hash

KST = timezone(timedelta(hours=9))
STATUSES = ["waiting", "called", "done"]  # 대기 → 호출 → 수령 완료
STATUS_KO = {"waiting": "대기", "called": "호출", "done": "수령 완료"}

app = Flask(__name__)
app.json.ensure_ascii = False
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-change-me")

ADMIN_ID = os.environ.get("ADMIN_ID", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "1234")
S3_BASE_URL = os.environ.get("S3_BASE_URL", "").rstrip("/")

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
            CHECK (remaining >= 0))""")
        cur.execute("""CREATE TABLE IF NOT EXISTS productions (
            id INT AUTO_INCREMENT PRIMARY KEY,
            bread_id INT NOT NULL,
            qty INT NOT NULL,
            biz_date DATE NOT NULL,
            created_at DATETIME NOT NULL,
            FOREIGN KEY (bread_id) REFERENCES breads(id))""")
        cur.execute("""CREATE TABLE IF NOT EXISTS tickets (
            id INT AUTO_INCREMENT PRIMARY KEY,
            source ENUM('mobile','onsite') NOT NULL,
            name VARCHAR(50),
            phone VARCHAR(20),
            pin_hash VARCHAR(255),
            status ENUM('waiting','called','done') NOT NULL DEFAULT 'waiting',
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
            FOREIGN KEY (ticket_id) REFERENCES tickets(id),
            FOREIGN KEY (bread_id) REFERENCES breads(id))""")
        cur.execute("SELECT COUNT(*) AS c FROM breads")
        if cur.fetchone()["c"] == 0:
            cur.executemany(
                "INSERT INTO breads (name, price, image_file, remaining) VALUES (%s,%s,%s,0)",
                SEED_BREADS)
    conn.commit()
    conn.close()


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
        "remaining": b["remaining"], "sold_out": b["remaining"] <= 0,
        "image_url": f"{S3_BASE_URL}/{b['image_file']}" if S3_BASE_URL and b["image_file"] else None,
    }


def load_items(cur, ticket_ids):
    if not ticket_ids:
        return {}
    marks = ",".join(["%s"] * len(ticket_ids))
    cur.execute(f"""SELECT r.ticket_id, b.name, b.price, r.qty FROM reservations r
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
                cur.execute("UPDATE breads SET remaining = remaining - %s WHERE id=%s AND remaining >= %s",
                            (qty, bid, qty))
                if cur.rowcount == 0:
                    cur.execute("SELECT name, remaining FROM breads WHERE id=%s", (bid,))
                    b = cur.fetchone()
                    conn.rollback()
                    if not b:
                        return err("존재하지 않는 빵입니다", 404)
                    if b["remaining"] == 0:
                        return err(f"{b['name']}은(는) 품절입니다", 409)
                    return err(f"{b['name']}의 남은 수량({b['remaining']}개)보다 많이 예약할 수 없습니다", 409)
            # 2) 대기번호 발급 + 예약 내역 저장
            cur.execute("""INSERT INTO tickets (source, name, phone, pin_hash, biz_date, created_at, updated_at)
                           VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                        (source, name, phone or None, pin_hash, today(), now, now))
            ticket_id = cur.lastrowid
            cur.executemany("INSERT INTO reservations (ticket_id, bread_id, qty) VALUES (%s,%s,%s)",
                            [(ticket_id, int(i["bread_id"]), int(i["qty"])) for i in items])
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
        cur.execute("SELECT * FROM breads ORDER BY id")
        rows = cur.fetchall()
    conn.close()
    return jsonify([bread_json(b) for b in rows])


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


@app.post("/api/tickets/<int:no>/pay")
def pay(no):
    """결제 흐름(모의 결제): 실제 PG 연동 없이 PIN 확인 후 결제 완료로 표시."""
    pin = ((request.get_json(force=True, silent=True) or {}).get("pin") or "").strip()
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pin_hash, paid FROM tickets WHERE id=%s", (no,))
            t = cur.fetchone()
            if not t:
                return err("존재하지 않는 대기번호입니다", 404)
            if not t["pin_hash"] or not check_password_hash(t["pin_hash"], pin):
                return err("PIN이 일치하지 않습니다", 403)
            if t["paid"]:
                return err("이미 결제가 완료되었습니다", 409)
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
    """이번 회차 생산 수량 등록 → 남은 수량에 더함."""
    try:
        qty = int((request.get_json(force=True, silent=True) or {}).get("qty"))
    except (TypeError, ValueError):
        return err("수량은 숫자로 입력하세요")
    if not 1 <= qty <= 500:
        return err("생산 수량은 1~500 사이로 입력하세요")
    now = datetime.now(KST).replace(tzinfo=None)
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE breads SET remaining = remaining + %s WHERE id=%s", (qty, bid))
            if cur.rowcount == 0:
                conn.rollback()
                return err("존재하지 않는 빵입니다", 404)
            cur.execute("INSERT INTO productions (bread_id, qty, biz_date, created_at) VALUES (%s,%s,%s,%s)",
                        (bid, qty, today(), now))
            cur.execute("SELECT * FROM breads WHERE id=%s", (bid,))
            b = cur.fetchone()
        conn.commit()
        return jsonify(bread_json(b))
    finally:
        conn.close()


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
            if STATUSES.index(new) != STATUSES.index(t["status"]) + 1:
                return err(f"'{STATUS_KO[t['status']]}' 상태에서 '{STATUS_KO[new]}'(으)로 바꿀 수 없습니다 "
                           "(대기 → 호출 → 수령 완료 순서)", 409)
            cur.execute("UPDATE tickets SET status=%s, updated_at=%s WHERE id=%s",
                        (new, datetime.now(KST).replace(tzinfo=None), no))
        conn.commit()
        return {"ok": True, "status": new, "status_ko": STATUS_KO[new]}
    finally:
        conn.close()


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
        cur.execute("""SELECT b.id, b.name, b.price,
                COALESCE((SELECT SUM(p.qty) FROM productions p WHERE p.bread_id=b.id AND p.biz_date=%s),0) AS produced,
                COALESCE((SELECT SUM(r.qty) FROM reservations r JOIN tickets t ON t.id=r.ticket_id
                          WHERE r.bread_id=b.id AND t.biz_date=%s),0) AS reserved
                FROM breads b ORDER BY b.id""", (date, date))
        breads = [{"name": r["name"], "produced": int(r["produced"]), "reserved": int(r["reserved"]),
                   "sales": int(r["reserved"]) * r["price"]} for r in cur.fetchall()]
        cur.execute("SELECT id, source, name, status, paid FROM tickets WHERE biz_date=%s ORDER BY id", (date,))
        rows = cur.fetchall()
        items = load_items(cur, [r["id"] for r in rows])
    conn.close()
    tickets = [{"ticket_no": r["id"], "source": r["source"], "name": r["name"],
                "status": r["status"], "status_ko": STATUS_KO[r["status"]], "paid": bool(r["paid"]),
                "items": items.get(r["id"], [])} for r in rows]
    summary = {s: sum(1 for t in tickets if t["status"] == s) for s in STATUSES}
    return jsonify({"date": date, "breads": breads, "tickets": tickets, "summary": summary})


init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
