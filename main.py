import sqlite3, time, random, csv, io, os, sys, tempfile, threading
from datetime import date, timedelta
from typing import List, Optional
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

DB = "shop.db"
app = FastAPI()

def db():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    return c

with db() as c:
    c.executescript("""
    CREATE TABLE IF NOT EXISTS products(
      id INTEGER PRIMARY KEY, name TEXT NOT NULL, category TEXT NOT NULL,
      condition TEXT DEFAULT 'new', barcode TEXT UNIQUE NOT NULL,
      cost REAL DEFAULT 0, price REAL DEFAULT 0, qty INTEGER DEFAULT 0, min_qty INTEGER DEFAULT 2);
    CREATE TABLE IF NOT EXISTS invoices(
      id INTEGER PRIMARY KEY, created_at TEXT DEFAULT (datetime('now','localtime')),
      customer TEXT, payment TEXT, discount REAL DEFAULT 0, total REAL, cost_total REAL);
    CREATE TABLE IF NOT EXISTS invoice_items(
      id INTEGER PRIMARY KEY, invoice_id INTEGER, product_id INTEGER, name TEXT,
      category TEXT, qty INTEGER, price REAL, cost REAL);
    CREATE TABLE IF NOT EXISTS customers(id INTEGER PRIMARY KEY, name TEXT NOT NULL, phone TEXT, note TEXT);
    CREATE TABLE IF NOT EXISTS payments(id INTEGER PRIMARY KEY, customer_id INTEGER, amount REAL,
      note TEXT, created_at TEXT DEFAULT (datetime('now','localtime')));
    CREATE TABLE IF NOT EXISTS installments(id INTEGER PRIMARY KEY, invoice_id INTEGER, customer_id INTEGER,
      due_date TEXT, amount REAL, paid REAL DEFAULT 0);
    """)
    c.executescript("""
    CREATE TABLE IF NOT EXISTS repairs(id INTEGER PRIMARY KEY, created_at TEXT DEFAULT (datetime('now','localtime')),
      customer_id INTEGER, customer TEXT, phone TEXT, device TEXT, imei TEXT, fault TEXT, deposit REAL DEFAULT 0,
      labor REAL DEFAULT 0, status TEXT DEFAULT 'received');
    CREATE TABLE IF NOT EXISTS repair_parts(id INTEGER PRIMARY KEY, repair_id INTEGER, product_id INTEGER,
      name TEXT, qty INTEGER, cost REAL, price REAL);
    CREATE TABLE IF NOT EXISTS wallets(id INTEGER PRIMARY KEY, name TEXT, balance REAL DEFAULT 0,
      fee_type TEXT DEFAULT 'percent', fee_value REAL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS wallet_tx(id INTEGER PRIMARY KEY, wallet_id INTEGER, kind TEXT, amount REAL, fee REAL,
      created_at TEXT DEFAULT (datetime('now','localtime')));
    CREATE TABLE IF NOT EXISTS suppliers(id INTEGER PRIMARY KEY, name TEXT, phone TEXT);
    CREATE TABLE IF NOT EXISTS supplier_tx(id INTEGER PRIMARY KEY, supplier_id INTEGER, kind TEXT, amount REAL, note TEXT,
      created_at TEXT DEFAULT (datetime('now','localtime')));
    CREATE TABLE IF NOT EXISTS expenses(id INTEGER PRIMARY KEY, title TEXT, category TEXT, amount REAL,
      created_at TEXT DEFAULT (datetime('now','localtime')));
    """)
    for stmt in ("ALTER TABLE products ADD COLUMN seller_name TEXT DEFAULT ''",
                 "ALTER TABLE products ADD COLUMN seller_phone TEXT DEFAULT ''",
                 "ALTER TABLE products ADD COLUMN seller_note TEXT DEFAULT ''",
                 "ALTER TABLE products ADD COLUMN archived INTEGER DEFAULT 0",
                 "ALTER TABLE invoices ADD COLUMN customer_id INTEGER",
                 "ALTER TABLE invoices ADD COLUMN paid REAL DEFAULT 0",
                 "ALTER TABLE invoices ADD COLUMN cancelled INTEGER DEFAULT 0",
                 "ALTER TABLE invoices ADD COLUMN orig_total REAL"):
        try:
            c.execute(stmt)
        except sqlite3.OperationalError:
            pass

class Product(BaseModel):
    name: str
    category: str
    condition: str = "new"
    barcode: Optional[str] = ""
    cost: float = 0
    price: float = 0
    qty: int = 0
    min_qty: int = 2
    seller_name: str = ""
    seller_phone: str = ""
    seller_note: str = ""

class Item(BaseModel):
    product_id: int
    qty: int
    price: float

class Invoice(BaseModel):
    customer_id: Optional[int] = None
    customer: str = "عميل نقدي"
    payment: str = "نقدي"
    discount: float = 0
    paid: Optional[float] = None
    installments: int = 0
    items: List[Item]

class Customer(BaseModel):
    name: str
    phone: str = ""
    note: str = ""

class Pay(BaseModel):
    amount: float
    note: str = ""

def new_barcode(c):
    while True:
        code = "2" + str(int(time.time()))[-7:] + str(random.randint(1000, 9999))
        if not c.execute("SELECT 1 FROM products WHERE barcode=?", (code,)).fetchone():
            return code

@app.get("/api/products")
def products(q: str = "", limit: int = 300):
    with db() as c:
        rows = c.execute(
            "SELECT * FROM products WHERE COALESCE(archived,0)=0 AND (name LIKE ? OR barcode LIKE ?) ORDER BY id DESC LIMIT ?",
            (f"%{q}%", f"%{q}%", limit)
        ).fetchall()
    return [dict(r) for r in rows]

@app.get("/api/products/barcode/{code}")
def by_barcode(code: str):
    with db() as c:
        r = c.execute("SELECT * FROM products WHERE COALESCE(archived,0)=0 AND barcode=?", (code,)).fetchone()
    if not r:
        raise HTTPException(404, "المنتج غير موجود")
    return dict(r)

@app.post("/api/products")
def add_product(p: Product):
    with db() as c:
        code = p.barcode.strip() or new_barcode(c)
        try:
            cur = c.execute(
                "INSERT INTO products(name,category,condition,barcode,cost,price,qty,min_qty,seller_name,seller_phone,seller_note,archived) VALUES(?,?,?,?,?,?,?,?,?,?,?,0)",
                (p.name, p.category, p.condition, code, p.cost, p.price, p.qty, p.min_qty, p.seller_name, p.seller_phone, p.seller_note)
            )
        except sqlite3.IntegrityError:
            raise HTTPException(400, "الباركود أو IMEI مسجل من قبل")
        return {"id": cur.lastrowid, "barcode": code}

@app.put("/api/products/{pid}")
def edit_product(pid: int, p: Product):
    with db() as c:
        try:
            c.execute(
                "UPDATE products SET name=?,category=?,condition=?,barcode=?,cost=?,price=?,qty=?,min_qty=?,seller_name=?,seller_phone=?,seller_note=? WHERE id=?",
                (p.name, p.category, p.condition, p.barcode, p.cost, p.price, p.qty, p.min_qty, p.seller_name, p.seller_phone, p.seller_note, pid)
            )
        except sqlite3.IntegrityError:
            raise HTTPException(400, "الباركود مسجل من قبل")
    return {"ok": True}

@app.post("/api/invoices")
def add_invoice(inv: Invoice):
    if not inv.items:
        raise HTTPException(400, "الفاتورة فارغة")
    credit = inv.payment in ("آجل", "تقسيط")
    if credit and not inv.customer_id:
        raise HTTPException(400, "اختار العميل للبيع الآجل أو التقسيط")
    if inv.payment == "تقسيط" and inv.installments < 1:
        raise HTTPException(400, "اكتب عدد الأقساط")
    with db() as c:
        lines, total, cost_total = [], 0, 0
        for it in inv.items:
            p = c.execute("SELECT * FROM products WHERE id=? AND COALESCE(archived,0)=0", (it.product_id,)).fetchone()
            if not p or p["qty"] < it.qty:
                raise HTTPException(400, f"الكمية غير كافية: {p['name'] if p else it.product_id}")
            lines.append((p, it))
            total += it.price * it.qty
            cost_total += p["cost"] * it.qty
        total = max(0.0, total - inv.discount)
        paid = min(max(inv.paid or 0, 0), total) if credit else total
        cur = c.execute(
            "INSERT INTO invoices(customer_id,customer,payment,discount,total,cost_total,paid) VALUES(?,?,?,?,?,?,?)",
            (inv.customer_id, inv.customer, inv.payment, inv.discount, total, cost_total, paid)
        )
        iid = cur.lastrowid
        for p, it in lines:
            c.execute(
                "INSERT INTO invoice_items(invoice_id,product_id,name,category,qty,price,cost) VALUES(?,?,?,?,?,?,?)",
                (iid, p["id"], p["name"], p["category"], it.qty, it.price, p["cost"])
            )
            c.execute("UPDATE products SET qty=qty-? WHERE id=?", (it.qty, p["id"]))
        if inv.payment == "تقسيط" and total - paid > 0:
            n, rem = inv.installments, total - paid
            each = round(rem / n, 2)
            for k in range(n):
                amt = each if k < n - 1 else round(rem - each * (n - 1), 2)
                due = (date.today() + timedelta(days=30 * (k + 1))).isoformat()
                c.execute(
                    "INSERT INTO installments(invoice_id,customer_id,due_date,amount) VALUES(?,?,?,?)",
                    (iid, inv.customer_id, due, amt)
                )
    return {"id": iid, "total": total, "paid": paid}

def balance(c, cid):
    a = c.execute("SELECT COALESCE(SUM(total-paid),0) FROM invoices WHERE customer_id=? AND COALESCE(cancelled,0)=0", (cid,)).fetchone()[0]
    b = c.execute("SELECT COALESCE(SUM(amount),0) FROM payments WHERE customer_id=?", (cid,)).fetchone()[0]
    return round(a - b, 2)

@app.get("/api/customers")
def customers():
    with db() as c:
        out = []
        for r in c.execute("SELECT * FROM customers ORDER BY name").fetchall():
            d = dict(r)
            d["balance"] = balance(c, r["id"])
            d["overdue"] = c.execute(
                "SELECT COALESCE(SUM(amount-paid),0) FROM installments WHERE customer_id=? AND paid<amount AND due_date<date('now','localtime')",
                (r["id"],)
            ).fetchone()[0]
            out.append(d)
    return out

@app.post("/api/customers")
def add_customer(cu: Customer):
    with db() as c:
        cur = c.execute("INSERT INTO customers(name,phone,note) VALUES(?,?,?)", (cu.name, cu.phone, cu.note))
    return {"id": cur.lastrowid}

@app.get("/api/customers/{cid}")
def customer(cid: int):
    with db() as c:
        cu = c.execute("SELECT * FROM customers WHERE id=?", (cid,)).fetchone()
        if not cu:
            raise HTTPException(404, "العميل غير موجود")
        ins = c.execute(
            "SELECT *, (paid<amount AND due_date<date('now','localtime')) late FROM installments WHERE customer_id=? ORDER BY due_date",
            (cid,)
        ).fetchall()
        pays = c.execute("SELECT * FROM payments WHERE customer_id=? ORDER BY id DESC LIMIT 20", (cid,)).fetchall()
        return {"customer": dict(cu), "balance": balance(c, cid), "installments": [dict(r) for r in ins], "payments": [dict(r) for r in pays]}

@app.post("/api/customers/{cid}/pay")
def pay(cid: int, p: Pay):
    with db() as c:
        if p.amount <= 0 or p.amount > balance(c, cid) + 0.001:
            raise HTTPException(400, "المبلغ غير صحيح أو أكبر من المديونية")
        c.execute("INSERT INTO payments(customer_id,amount,note) VALUES(?,?,?)", (cid, p.amount, p.note))
        left = p.amount
        for r in c.execute("SELECT * FROM installments WHERE customer_id=? AND paid<amount ORDER BY due_date", (cid,)).fetchall():
            take = min(left, r["amount"] - r["paid"])
            c.execute("UPDATE installments SET paid=paid+? WHERE id=?", (take, r["id"]))
            left -= take
            if left <= 0:
                break
    return {"ok": True}

@app.get("/api/dashboard")
def dashboard(period: str = "today"):
    start = {"today": "date('now','localtime')", "week": "date('now','localtime','-6 days')",
             "month": "date('now','localtime','-29 days')"}.get(period, "date('now','localtime')")
    with db() as c:
        s = c.execute(
            f"SELECT COUNT(*) n, COALESCE(SUM(total),0) t, COALESCE(SUM(total-cost_total),0) p FROM invoices WHERE COALESCE(cancelled,0)=0 AND date(created_at)>={start}"
        ).fetchone()
        cats = c.execute(
            f"""SELECT i.category, SUM(i.qty*i.price) t FROM invoice_items i JOIN invoices v ON v.id=i.invoice_id
                WHERE COALESCE(v.cancelled,0)=0 AND date(v.created_at)>={start} GROUP BY i.category"""
        ).fetchall()
        low = c.execute("SELECT name, qty FROM products WHERE COALESCE(archived,0)=0 AND qty<=min_qty AND category!='phone' ORDER BY qty LIMIT 8").fetchall()
        due = c.execute(
            """SELECT c.name, i.due_date, i.amount-i.paid rem, (i.due_date<date('now','localtime')) late
               FROM installments i JOIN customers c ON c.id=i.customer_id
               WHERE i.paid<i.amount AND i.due_date<=date('now','localtime','+7 days') ORDER BY i.due_date LIMIT 8"""
        ).fetchall()
        c2 = c.execute(f"SELECT COALESCE(SUM(amount),0) FROM expenses WHERE date(created_at)>={start}").fetchone()[0]
        wk = {r["d"]: r["t"] for r in c.execute(
            "SELECT date(created_at) d, SUM(total) t FROM invoices WHERE COALESCE(cancelled,0)=0 AND date(created_at)>=date('now','localtime','-6 days') GROUP BY d"
        ).fetchall()}
        week = [{"d": (date.today() - timedelta(days=i)).isoformat(), "t": wk.get((date.today() - timedelta(days=i)).isoformat(), 0)} for i in range(6, -1, -1)]
        owed = c.execute("SELECT COALESCE(SUM(total-paid),0) FROM invoices WHERE COALESCE(cancelled,0)=0").fetchone()[0] - c.execute("SELECT COALESCE(SUM(amount),0) FROM payments").fetchone()[0]
    return {"count": s["n"], "sales": s["t"], "profit": s["p"], "owed": round(owed, 2), "expenses": c2, "week": week,
            "categories": [dict(r) for r in cats], "low": [dict(r) for r in low], "due": [dict(r) for r in due]}


# ---------- المرحلة 3 ----------
class Repair(BaseModel):
    customer_id: Optional[int] = None
    customer: str
    phone: str = ""
    device: str
    imei: str = ""
    fault: str = ""
    deposit: float = 0

class RepairEdit(BaseModel):
    labor: float = 0
    status: Optional[str] = None

class Part(BaseModel):
    product_id: int
    qty: int = 1

class Wallet(BaseModel):
    name: str
    balance: float = 0
    fee_type: str = "percent"
    fee_value: float = 0

class Tx(BaseModel):
    kind: str
    amount: float
    note: str = ""

class Expense(BaseModel):
    title: str
    category: str = "أخرى"
    amount: float

def repair_totals(c, rid):
    r = c.execute("SELECT * FROM repairs WHERE id=?", (rid,)).fetchone()
    if not r:
        raise HTTPException(404, "الطلب غير موجود")
    parts = [dict(x) for x in c.execute("SELECT * FROM repair_parts WHERE repair_id=?", (rid,)).fetchall()]
    pp = sum(x["price"] * x["qty"] for x in parts)
    pc = sum(x["cost"] * x["qty"] for x in parts)
    d = dict(r)
    d.update(parts=parts, parts_price=pp, parts_cost=pc, total=r["labor"] + pp, remaining=r["labor"] + pp - r["deposit"])
    return d

@app.get("/api/repairs")
def repairs():
    with db() as c:
        ids = [r["id"] for r in c.execute("SELECT id FROM repairs ORDER BY (status='delivered'), id DESC LIMIT 200").fetchall()]
        return [repair_totals(c, i) for i in ids]

@app.post("/api/repairs")
def add_repair(r: Repair):
    with db() as c:
        cur = c.execute(
            "INSERT INTO repairs(customer_id,customer,phone,device,imei,fault,deposit) VALUES(?,?,?,?,?,?,?)",
            (r.customer_id, r.customer, r.phone, r.device, r.imei, r.fault, r.deposit)
        )
        return repair_totals(c, cur.lastrowid)

@app.put("/api/repairs/{rid}")
def edit_repair(rid: int, e: RepairEdit):
    with db() as c:
        c.execute("UPDATE repairs SET labor=? WHERE id=? AND status!='delivered'", (e.labor, rid))
        if e.status in ("received", "working", "ready"):
            c.execute("UPDATE repairs SET status=? WHERE id=? AND status!='delivered'", (e.status, rid))
        return repair_totals(c, rid)

@app.post("/api/repairs/{rid}/parts")
def repair_part(rid: int, pt: Part):
    with db() as c:
        t = repair_totals(c, rid)
        if t["status"] == "delivered":
            raise HTTPException(400, "الطلب اتسلم")
        p = c.execute("SELECT * FROM products WHERE id=? AND COALESCE(archived,0)=0", (pt.product_id,)).fetchone()
        if not p or p["qty"] < pt.qty:
            raise HTTPException(400, "الكمية غير كافية في المخزن")
        c.execute(
            "INSERT INTO repair_parts(repair_id,product_id,name,qty,cost,price) VALUES(?,?,?,?,?,?)",
            (rid, p["id"], p["name"], pt.qty, p["cost"], p["price"])
        )
        c.execute("UPDATE products SET qty=qty-? WHERE id=?", (pt.qty, p["id"]))
        return repair_totals(c, rid)

@app.post("/api/repairs/{rid}/deliver")
def deliver(rid: int):
    with db() as c:
        t = repair_totals(c, rid)
        if t["status"] == "delivered":
            raise HTTPException(400, "الطلب اتسلم قبل كده")
        cur = c.execute(
            "INSERT INTO invoices(customer_id,customer,payment,discount,total,cost_total,paid) VALUES(?,?,?,?,?,?,?)",
            (t["customer_id"], t["customer"], "صيانة", 0, t["total"], t["parts_cost"], t["total"])
        )
        c.execute(
            "INSERT INTO invoice_items(invoice_id,product_id,name,category,qty,price,cost) VALUES(?,?,?,?,?,?,?)",
            (cur.lastrowid, None, "صيانة " + t["device"], "repair", 1, t["total"], t["parts_cost"])
        )
        c.execute("UPDATE repairs SET status='delivered' WHERE id=?", (rid,))
        return repair_totals(c, rid)

@app.get("/api/wallets")
def wallets():
    with db() as c:
        return {"wallets": [dict(r) for r in c.execute("SELECT * FROM wallets ORDER BY id").fetchall()],
                "tx": [dict(r) for r in c.execute("SELECT t.*, w.name FROM wallet_tx t JOIN wallets w ON w.id=t.wallet_id ORDER BY t.id DESC LIMIT 15").fetchall()]}

@app.post("/api/wallets")
def add_wallet(w: Wallet):
    with db() as c:
        c.execute("INSERT INTO wallets(name,balance,fee_type,fee_value) VALUES(?,?,?,?)", (w.name, w.balance, w.fee_type, w.fee_value))
    return {"ok": True}

@app.post("/api/wallets/{wid}/tx")
def wallet_tx(wid: int, t: Tx):
    with db() as c:
        w = c.execute("SELECT * FROM wallets WHERE id=?", (wid,)).fetchone()
        if not w or t.amount <= 0:
            raise HTTPException(400, "بيانات غير صحيحة")
        if t.kind == "topup":
            c.execute("UPDATE wallets SET balance=balance+? WHERE id=?", (t.amount, wid))
            c.execute("INSERT INTO wallet_tx(wallet_id,kind,amount,fee) VALUES(?,?,?,0)", (wid, "topup", t.amount))
            return {"fee": 0}
        if w["balance"] < t.amount:
            raise HTTPException(400, "رصيد المحفظة غير كافي")
        fee = round(t.amount * w["fee_value"] / 100, 2) if w["fee_type"] == "percent" else w["fee_value"]
        c.execute("UPDATE wallets SET balance=balance-? WHERE id=?", (t.amount, wid))
        c.execute("INSERT INTO wallet_tx(wallet_id,kind,amount,fee) VALUES(?,?,?,?)", (wid, "charge", t.amount, fee))
        cur = c.execute(
            "INSERT INTO invoices(customer,payment,discount,total,cost_total,paid) VALUES(?,?,?,?,?,?)",
            ("عميل نقدي", "شحن", 0, t.amount + fee, t.amount, t.amount + fee)
        )
        c.execute(
            "INSERT INTO invoice_items(invoice_id,product_id,name,category,qty,price,cost) VALUES(?,?,?,?,?,?,?)",
            (cur.lastrowid, None, "شحن " + w["name"], "wallet", 1, t.amount + fee, t.amount)
        )
        return {"fee": fee, "collect": t.amount + fee}

@app.get("/api/suppliers")
def suppliers():
    with db() as c:
        out = []
        for r in c.execute("SELECT * FROM suppliers ORDER BY name").fetchall():
            d = dict(r)
            d["balance"] = c.execute("SELECT COALESCE(SUM(CASE kind WHEN 'purchase' THEN amount ELSE -amount END),0) FROM supplier_tx WHERE supplier_id=?", (r["id"],)).fetchone()[0]
            d["tx"] = [dict(x) for x in c.execute("SELECT * FROM supplier_tx WHERE supplier_id=? ORDER BY id DESC LIMIT 8", (r["id"],)).fetchall()]
            out.append(d)
        return out

@app.post("/api/suppliers")
def add_supplier(cu: Customer):
    with db() as c:
        c.execute("INSERT INTO suppliers(name,phone) VALUES(?,?)", (cu.name, cu.phone))
    return {"ok": True}

@app.post("/api/suppliers/{sid}/tx")
def supplier_tx(sid: int, t: Tx):
    if t.kind not in ("purchase", "payment") or t.amount <= 0:
        raise HTTPException(400, "بيانات غير صحيحة")
    with db() as c:
        c.execute("INSERT INTO supplier_tx(supplier_id,kind,amount,note) VALUES(?,?,?,?)", (sid, t.kind, t.amount, t.note))
    return {"ok": True}

@app.get("/api/expenses")
def expenses():
    with db() as c:
        rows = c.execute("SELECT * FROM expenses WHERE strftime('%Y-%m',created_at)=strftime('%Y-%m','now','localtime') ORDER BY id DESC").fetchall()
        return [dict(r) for r in rows]

@app.post("/api/expenses")
def add_expense(e: Expense):
    if e.amount <= 0:
        raise HTTPException(400, "المبلغ غير صحيح")
    with db() as c:
        c.execute("INSERT INTO expenses(title,category,amount) VALUES(?,?,?)", (e.title, e.category, e.amount))
    return {"ok": True}

@app.delete("/api/expenses/{eid}")
def del_expense(eid: int):
    with db() as c:
        c.execute("DELETE FROM expenses WHERE id=?", (eid,))
    return {"ok": True}


# ---------- المرحلة 4 ----------
@app.get("/api/reports")
def reports(start: str, end: str):
    w, a = "COALESCE(cancelled,0)=0 AND date(created_at) BETWEEN ? AND ?", (start, end)
    wv = "COALESCE(v.cancelled,0)=0 AND date(v.created_at) BETWEEN ? AND ?"
    with db() as c:
        s = c.execute(f"SELECT COUNT(*) n, COALESCE(SUM(total),0) t, COALESCE(SUM(total-cost_total),0) p FROM invoices WHERE {w}", a).fetchone()
        exp = c.execute("SELECT COALESCE(SUM(amount),0) FROM expenses WHERE date(created_at) BETWEEN ? AND ?", a).fetchone()[0]
        days = c.execute(f"SELECT date(created_at) d, SUM(total) t, SUM(total-cost_total) p FROM invoices WHERE {w} GROUP BY d ORDER BY d", a).fetchall()
        cats = c.execute(f"SELECT i.category, SUM(i.qty*i.price) t, SUM(i.qty*(i.price-i.cost)) p FROM invoice_items i JOIN invoices v ON v.id=i.invoice_id WHERE {wv} GROUP BY i.category", a).fetchall()
        pays = c.execute(f"SELECT payment, COUNT(*) n, SUM(total) t FROM invoices WHERE {w} GROUP BY payment", a).fetchall()
        top = c.execute(f"SELECT i.name, SUM(i.qty) q, SUM(i.qty*i.price) t, SUM(i.qty*(i.price-i.cost)) p FROM invoice_items i JOIN invoices v ON v.id=i.invoice_id WHERE {wv} GROUP BY i.name ORDER BY t DESC LIMIT 10", a).fetchall()
        st = c.execute("SELECT COUNT(*) n, COALESCE(SUM(qty),0) q, COALESCE(SUM(qty*cost),0) cv, COALESCE(SUM(qty*price),0) pv FROM products WHERE COALESCE(archived,0)=0").fetchone()
        debts = []
        for r in c.execute("SELECT id,name,phone FROM customers").fetchall():
            b = balance(c, r["id"])
            if b > 0:
                debts.append({"name": r["name"], "phone": r["phone"], "balance": b})
    debts.sort(key=lambda x: -x["balance"])
    return {"count": s["n"], "sales": s["t"], "profit": s["p"], "expenses": exp,
            "days": [dict(r) for r in days], "categories": [dict(r) for r in cats], "payments": [dict(r) for r in pays],
            "top": [dict(r) for r in top], "stock": dict(st), "debts": debts[:15]}

@app.get("/api/backup")
def backup():
    dst = os.path.join(tempfile.gettempdir(), f"shop-backup-{date.today()}.db")
    if os.path.exists(dst):
        os.remove(dst)
    with db() as c:
        b = sqlite3.connect(dst)
        c.backup(b)
        b.close()
    return FileResponse(dst, filename=f"shop-backup-{date.today()}.db")

ALIASES = {"name": ["name", "الاسم", "المنتج", "اسم المنتج", "اسم العميل"], "category": ["category", "القسم", "النوع"],
           "barcode": ["barcode", "الباركود", "imei", "كود"], "cost": ["cost", "سعر الشراء", "التكلفة", "الشراء"],
           "price": ["price", "سعر البيع", "البيع", "السعر"], "qty": ["qty", "الكمية", "العدد"],
           "phone": ["phone", "التليفون", "الهاتف", "الموبايل", "رقم التليفون"], "note": ["note", "ملاحظات"]}

def read_rows(data, ext):
    if ext == "xlsx":
        try:
            import openpyxl
        except ImportError:
            raise HTTPException(400, "ثبّت openpyxl (pip install openpyxl) أو احفظ الملف CSV")
        ws = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True).worksheets[0]
        rows = [list(r) for r in ws.iter_rows(values_only=True)]
    else:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("cp1256")
        rows = list(csv.reader(io.StringIO(text)))
    rows = [r for r in rows if any(x not in (None, "") for x in r)]
    if not rows:
        raise HTTPException(400, "الملف فاضي")
    head = [str(h or "").strip().lower() for h in rows[0]]
    idx = {k: next((head.index(a) for a in al if a in head), None) for k, al in ALIASES.items()}
    def get(r, k, default=""):
        i = idx[k]
        v = r[i] if i is not None and i < len(r) else None
        return default if v in (None, "") else v
    return rows[1:], get, idx

def num(v):
    try:
        return float(str(v).replace(",", ""))
    except ValueError:
        return 0.0

@app.post("/api/import/products")
async def import_products(request: Request, ext: str = "csv"):
    rows, get, idx = read_rows(await request.body(), ext)
    if idx["name"] is None:
        raise HTTPException(400, "مفيش عمود اسم المنتج (الاسم)")
    added = skipped = 0
    with db() as c:
        for r in rows:
            name = str(get(r, "name")).strip()
            if not name:
                continue
            cat_raw = str(get(r, "category", "اكسسوار"))
            cat = "phone" if ("موبايل" in cat_raw or "phone" in cat_raw.lower()) else "part" if ("قطع" in cat_raw or "part" in cat_raw.lower()) else "accessory"
            cond = "used" if "مستعمل" in cat_raw or "used" in cat_raw.lower() else "new"
            code = str(get(r, "barcode")).strip()
            if code.endswith(".0"):
                code = code[:-2]
            code = code or new_barcode(c)
            try:
                c.execute(
                    "INSERT INTO products(name,category,condition,barcode,cost,price,qty,min_qty,archived) VALUES(?,?,?,?,?,?,?,?,0)",
                    (name, cat, cond, code, num(get(r, "cost", 0)), num(get(r, "price", 0)), int(num(get(r, "qty", 0))), 2)
                )
                added += 1
            except sqlite3.IntegrityError:
                skipped += 1
    return {"added": added, "skipped": skipped}

@app.post("/api/import/customers")
async def import_customers(request: Request, ext: str = "csv"):
    rows, get, idx = read_rows(await request.body(), ext)
    if idx["name"] is None:
        raise HTTPException(400, "مفيش عمود اسم العميل (الاسم)")
    added = 0
    with db() as c:
        for r in rows:
            name = str(get(r, "name")).strip()
            if name:
                c.execute("INSERT INTO customers(name,phone,note) VALUES(?,?,?)", (name, str(get(r, "phone")), str(get(r, "note"))))
                added += 1
    return {"added": added, "skipped": 0}

# ---------- فواتير وتعديل وحذف ----------
@app.get("/api/invoices")
def invoices(limit: int = 200):
    with db() as c:
        rows = c.execute("SELECT id,created_at,customer,payment,total,paid,cancelled,orig_total FROM invoices ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]

@app.get("/api/invoices/{iid}")
def invoice(iid: int):
    with db() as c:
        inv = c.execute("SELECT * FROM invoices WHERE id=?", (iid,)).fetchone()
        if not inv:
            raise HTTPException(404, "الفاتورة غير موجودة")
        items = c.execute("SELECT * FROM invoice_items WHERE invoice_id=?", (iid,)).fetchall()
    return {"invoice": dict(inv), "items": [dict(i) for i in items]}

@app.post("/api/invoices/{iid}/cancel")
def cancel_invoice(iid: int):
    with db() as c:
        inv = c.execute("SELECT * FROM invoices WHERE id=?", (iid,)).fetchone()
        if not inv:
            raise HTTPException(404, "الفاتورة غير موجودة")
        if inv["cancelled"]:
            raise HTTPException(400, "الفاتورة ملغاة بالفعل")
        if inv["payment"] in ("صيانة", "شحن"):
            raise HTTPException(400, "فواتير الصيانة والشحن لا تُلغى من هنا")
        paid_inst = c.execute("SELECT COALESCE(SUM(paid),0) FROM installments WHERE invoice_id=?", (iid,)).fetchone()[0]
        if paid_inst > 0.001:
            raise HTTPException(400, "مينفعش إلغاء فاتورة تقسيط اتسدد منها أقساط")
        if inv["payment"] == "آجل" and inv["customer_id"]:
            rem = (inv["total"] or 0) - (inv["paid"] or 0)
            if balance(c, inv["customer_id"]) + 0.001 < rem:
                raise HTTPException(400, "العميل سدد جزء من مديونية الفاتورة، مينفعش إلغاؤها")
        for it in c.execute("SELECT * FROM invoice_items WHERE invoice_id=?", (iid,)).fetchall():
            if it["product_id"]:
                c.execute("UPDATE products SET qty=qty+?, archived=0 WHERE id=?", (it["qty"], it["product_id"]))
        c.execute("DELETE FROM installments WHERE invoice_id=?", (iid,))
        c.execute("UPDATE invoices SET cancelled=1, orig_total=total, total=0, cost_total=0, paid=0 WHERE id=?", (iid,))
    return {"ok": True}

@app.delete("/api/products/{pid}")
def del_product(pid: int):
    with db() as c:
        used = c.execute("SELECT 1 FROM invoice_items WHERE product_id=? LIMIT 1", (pid,)).fetchone()
        used_rep = c.execute("SELECT 1 FROM repair_parts WHERE product_id=? LIMIT 1", (pid,)).fetchone()
        if used or used_rep:
            c.execute("UPDATE products SET archived=1, qty=0 WHERE id=?", (pid,))
        else:
            c.execute("DELETE FROM products WHERE id=?", (pid,))
    return {"ok": True}

@app.put("/api/customers/{cid}")
def edit_customer(cid: int, cu: Customer):
    with db() as c:
        c.execute("UPDATE customers SET name=?,phone=?,note=? WHERE id=?", (cu.name, cu.phone, cu.note, cid))
    return {"ok": True}

@app.delete("/api/customers/{cid}")
def del_customer(cid: int):
    with db() as c:
        if abs(balance(c, cid)) > 0.001:
            raise HTTPException(400, "على العميل مديونية، سدّدها الأول")
        c.execute("DELETE FROM installments WHERE customer_id=?", (cid,))
        c.execute("DELETE FROM customers WHERE id=?", (cid,))
    return {"ok": True}

@app.put("/api/suppliers/{sid}")
def edit_supplier(sid: int, cu: Customer):
    with db() as c:
        c.execute("UPDATE suppliers SET name=?,phone=? WHERE id=?", (cu.name, cu.phone, sid))
    return {"ok": True}

@app.delete("/api/suppliers/{sid}")
def del_supplier(sid: int):
    with db() as c:
        b = c.execute("SELECT COALESCE(SUM(CASE kind WHEN 'purchase' THEN amount ELSE -amount END),0) FROM supplier_tx WHERE supplier_id=?", (sid,)).fetchone()[0]
        if abs(b) > 0.001:
            raise HTTPException(400, "فيه مستحقات للمورد، سدّدها الأول")
        c.execute("DELETE FROM supplier_tx WHERE supplier_id=?", (sid,))
        c.execute("DELETE FROM suppliers WHERE id=?", (sid,))
    return {"ok": True}

@app.put("/api/wallets/{wid}")
def edit_wallet(wid: int, w: Wallet):
    with db() as c:
        c.execute("UPDATE wallets SET name=?,balance=?,fee_type=?,fee_value=? WHERE id=?", (w.name, w.balance, w.fee_type, w.fee_value, wid))
    return {"ok": True}

@app.delete("/api/wallets/{wid}")
def del_wallet(wid: int):
    with db() as c:
        c.execute("DELETE FROM wallet_tx WHERE wallet_id=?", (wid,))
        c.execute("DELETE FROM wallets WHERE id=?", (wid,))
    return {"ok": True}

@app.delete("/api/repairs/{rid}")
def del_repair(rid: int):
    with db() as c:
        t = repair_totals(c, rid)
        if t["status"] == "delivered":
            raise HTTPException(400, "الطلب اتسلم ومينفعش يتحذف")
        for p in t["parts"]:
            c.execute("UPDATE products SET qty=qty+?, archived=0 WHERE id=?", (p["qty"], p["product_id"]))
        c.execute("DELETE FROM repair_parts WHERE repair_id=?", (rid,))
        c.execute("DELETE FROM repairs WHERE id=?", (rid,))
    return {"ok": True}

def _do_shutdown():
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:
        pass
    os._exit(0)

@app.post("/api/shutdown")
def shutdown():
    raise HTTPException(403, "غير متاح في نسخة الديمو التجريبية")


def seed_demo():
    with db() as c:
        if c.execute("SELECT COUNT(*) FROM products").fetchone()[0] > 0:
            return
        # 1. المنتجات (موبايلات جديدة ومستعملة + اكسسوارات + قطع غيار)
        prods = [
            ("iPhone 15 Pro Max 256GB", "phone", "new", "356982104512301", 56000, 61500, 1, 1, "", "", ""),
            ("Samsung Galaxy S24 Ultra", "phone", "new", "358412098765432", 47000, 51500, 1, 1, "", "", ""),
            ("iPhone 13 128GB (مستعمل كسر زيرو)", "phone", "used", "354901239876541", 23000, 26500, 1, 1, "أحمد محمود", "01012345678", "بطارية 91% - بالكرتونة"),
            ("Redmi Note 13 Pro 256GB", "phone", "new", "865432109876543", 11800, 13200, 2, 1, "", "", ""),
            ("سماعة AirPods Pro 2 (Copy)", "accessory", "new", "2001001", 320, 550, 8, 3, "", "", ""),
            ("شاحن أصلي 25W Type-C", "accessory", "new", "2001002", 280, 450, 10, 3, "", "", ""),
            ("جراب سيليكون ماج سيف", "accessory", "new", "2001003", 65, 150, 15, 5, "", "", ""),
            ("اسكرينة غوريلا ضد الكسر", "accessory", "new", "2001004", 25, 80, 2, 5, "", "", ""),
            ("شاشة iPhone 11 أصلية", "part", "new", "2002001", 1400, 2100, 3, 2, "", "", ""),
            ("بطارية Samsung A52", "part", "new", "2002002", 350, 600, 1, 2, "", "", ""),
        ]
        c.executemany(
            "INSERT INTO products(name,category,condition,barcode,cost,price,qty,min_qty,seller_name,seller_phone,seller_note,archived) VALUES(?,?,?,?,?,?,?,?,?,?,?,0)",
            prods
        )

        # 2. العملاء
        c.execute("INSERT INTO customers(name,phone,note) VALUES(?,?,?)", ("محمد عبد الرحمن", "01098765432", "عميل دائم"))
        cid1 = c.lastrowid
        c.execute("INSERT INTO customers(name,phone,note) VALUES(?,?,?)", ("كريم سامي", "01122334455", "تقسيط موبايل"))
        cid2 = c.lastrowid

        # 3. فواتير سابقة خلال آخر 7 أيام لإظهار الرسم البياني والأرباح
        today_str = date.today().isoformat()
        d1 = (date.today() - timedelta(days=1)).isoformat()
        d2 = (date.today() - timedelta(days=3)).isoformat()
        d3 = (date.today() - timedelta(days=5)).isoformat()

        c.execute("INSERT INTO invoices(created_at,customer_id,customer,payment,discount,total,cost_total,paid) VALUES(?,?,?,?,?,?,?,?)",
                  (d3 + " 14:20:00", None, "عميل نقدي", "نقدي", 0, 13200, 11800, 13200))
        c.execute("INSERT INTO invoice_items(invoice_id,product_id,name,category,qty,price,cost) VALUES(?,?,?,?,?,?,?)",
                  (c.lastrowid, 4, "Redmi Note 13 Pro 256GB", "phone", 1, 13200, 11800))

        c.execute("INSERT INTO invoices(created_at,customer_id,customer,payment,discount,total,cost_total,paid) VALUES(?,?,?,?,?,?,?,?)",
                  (d2 + " 18:10:00", None, "عميل نقدي", "نقدي", 50, 1500, 900, 1500))
        c.execute("INSERT INTO invoice_items(invoice_id,product_id,name,category,qty,price,cost) VALUES(?,?,?,?,?,?,?)",
                  (c.lastrowid, 5, "سماعة AirPods Pro 2 (Copy)", "accessory", 2, 550, 320))
        c.execute("INSERT INTO invoice_items(invoice_id,product_id,name,category,qty,price,cost) VALUES(?,?,?,?,?,?,?)",
                  (c.lastrowid, 6, "شاحن أصلي 25W Type-C", "accessory", 1, 450, 280))

        # فاتورة تقسيط على العميل كريم سامي (قسط متأخر وقسط قادم)
        c.execute("INSERT INTO invoices(created_at,customer_id,customer,payment,discount,total,cost_total,paid) VALUES(?,?,?,?,?,?,?,?)",
                  (d1 + " 20:00:00", cid2, "كريم سامي", "تقسيط", 0, 26500, 23000, 11500))
        inv_inst_id = c.lastrowid
        c.execute("INSERT INTO invoice_items(invoice_id,product_id,name,category,qty,price,cost) VALUES(?,?,?,?,?,?,?)",
                  (inv_inst_id, 3, "iPhone 13 128GB (مستعمل كسر زيرو)", "phone", 1, 26500, 23000))
        c.execute("INSERT INTO installments(invoice_id,customer_id,due_date,amount,paid) VALUES(?,?,?,?,?)",
                  (inv_inst_id, cid2, (date.today() - timedelta(days=2)).isoformat(), 5000, 0))
        c.execute("INSERT INTO installments(invoice_id,customer_id,due_date,amount,paid) VALUES(?,?,?,?,?)",
                  (inv_inst_id, cid2, (date.today() + timedelta(days=4)).isoformat(), 5000, 0))
        c.execute("INSERT INTO installments(invoice_id,customer_id,due_date,amount,paid) VALUES(?,?,?,?,?)",
                  (inv_inst_id, cid2, (date.today() + timedelta(days=34)).isoformat(), 5000, 0))

        # فاتورة اليوم
        c.execute("INSERT INTO invoices(created_at,customer_id,customer,payment,discount,total,cost_total,paid) VALUES(?,?,?,?,?,?,?,?)",
                  (today_str + " 12:30:00", cid1, "محمد عبد الرحمن", "نقدي", 0, 750, 410, 750))
        c.execute("INSERT INTO invoice_items(invoice_id,product_id,name,category,qty,price,cost) VALUES(?,?,?,?,?,?,?)",
                  (c.lastrowid, 6, "شاحن أصلي 25W Type-C", "accessory", 1, 450, 280))
        c.execute("INSERT INTO invoice_items(invoice_id,product_id,name,category,qty,price,cost) VALUES(?,?,?,?,?,?,?)",
                  (c.lastrowid, 7, "جراب سيليكون ماج سيف", "accessory", 2, 150, 65))

        # 4. طلبات صيانة
        c.execute("INSERT INTO repairs(customer_id,customer,phone,device,imei,fault,deposit,labor,status) VALUES(?,?,?,?,?,?,?,?,?)",
                  (cid1, "محمد عبد الرحمن", "01098765432", "iPhone 11", "356712345678901", "تغيير شاشة مكسورة", 500, 400, "working"))
        rid1 = c.lastrowid
        c.execute("INSERT INTO repair_parts(repair_id,product_id,name,qty,cost,price) VALUES(?,?,?,?,?,?)",
                  (rid1, 9, "شاشة iPhone 11 أصلية", 1, 1400, 2100))

        c.execute("INSERT INTO repairs(customer_id,customer,phone,device,imei,fault,deposit,labor,status) VALUES(?,?,?,?,?,?,?,?,?)",
                  (None, "طارق حسن", "01234567890", "Samsung A52", "", "تغيير بطارية", 200, 150, "ready"))
        rid2 = c.lastrowid
        c.execute("INSERT INTO repair_parts(repair_id,product_id,name,qty,cost,price) VALUES(?,?,?,?,?,?)",
                  (rid2, 10, "بطارية Samsung A52", 1, 350, 600))

        # 5. المحافظ الإلكترونية
        c.execute("INSERT INTO wallets(name,balance,fee_type,fee_value) VALUES(?,?,?,?)", ("فودافون كاش 1", 18500, "percent", 1))
        c.execute("INSERT INTO wallets(name,balance,fee_type,fee_value) VALUES(?,?,?,?)", ("إنستا باي / محفظة 2", 9200, "fixed", 5))
        c.execute("INSERT INTO wallet_tx(wallet_id,kind,amount,fee) VALUES(?,?,?,?)", (1, "charge", 1000, 10))

        # 6. الموردين والمصروفات
        c.execute("INSERT INTO suppliers(name,phone) VALUES(?,?)", ("شركة النور لتجارة الموبايلات", "01000011122"))
        c.execute("INSERT INTO supplier_tx(supplier_id,kind,amount,note) VALUES(?,?,?,?)", (c.lastrowid, "purchase", 15000, "فاتورة اكسسوارات"))
        c.execute("INSERT INTO expenses(title,category,amount) VALUES(?,?,?)", ("فاتورة كهرباء المحل", "كهرباء", 450))
        c.execute("INSERT INTO expenses(title,category,amount) VALUES(?,?,?)", ("إيجار المحل", "إيجار", 3500))

seed_demo()

app.mount("/static", StaticFiles(directory="static"), name="static")

@app.get("/")
def index():
    return FileResponse("static/index.html")
