# -*- coding: utf-8 -*-
"""Replika API Perpack/Octarine WMS (octarine-api.perpack.id/v1).

Faithful replica dari endpoint nyata:
  GET  /v1/channels
  GET  /v1/warehouses
  GET  /v1/products/group/page   -> master-data/product (grup produk + nested variants)
  GET  /v1/products/list         -> varian produk (dropdown)
  POST /v1/orders/page           -> outbound/sales (DataTables page/length/channel_id)

Auth: header Authorization berisi JWT MENTAH (tanpa "Bearer "). Signature tidak
diverifikasi (replica; tidak memegang secret produksi). Tanpa auth -> 401.
Envelope: {"code":200,"msg":{"id":"Sukses","en":"Success"},"data":...,"metadata":{...}}
"""
import base64
import asyncio
import hashlib
import hmac
import io
import json
import math
import os
import re
import secrets
import sqlite3
import time
from datetime import datetime, timedelta, timezone

import httpx

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import StarletteHTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from pydantic import BaseModel

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
WMS_DB = os.getenv("WMS_DB_PATH") or os.path.join(BASE, "db", "wms.db")

# ---- SLA order terbuka (C-07) -------------------------------------------
# Order dianggap mandek bila statusnya masih terbuka, `sent_at` kosong, dan
# umurnya melewati SLA. Angka ini dipakai reconcile-orders, order-exceptions,
# dan laporan storefront — satu definisi, tidak ada dua kebenaran.
SLA_DAYS = 2.0
OPEN_STATUSES = ("pending", "paid", "process", "packing", "picking", "packed")
REASON_STALLED = "STALLED_NO_SENT_AT"
# Order `sent` sudah memiliki sent_at, tetapi belum menjadi delivered/completed
# lebih dari SLA. Kondisi ini berbeda dari order pra-sent yang belum punya
# sent_at sehingga tidak boleh memakai kode alasan yang sama.
REASON_STALLED_SENT = "STALLED_SENT_OVER_SLA"


def _age_days(iso, now=None):
    """Umur dalam hari dari timestamp ISO ERP; None bila tidak bisa di-parse."""
    if not iso:
        return None
    s = str(iso).strip().replace("Z", "+00:00")
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%d %H:%M:%S"):
        try:
            dt = datetime.strptime(s, fmt)
            break
        except ValueError:
            dt = None
    if dt is None:
        try:
            dt = datetime.fromisoformat(s)
        except Exception:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return ((now or datetime.now(timezone.utc)) - dt).total_seconds() / 86400.0

app = FastAPI(title="Perpack WMS (Octarine) — replica", version="1.0")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


@app.exception_handler(StarletteHTTPException)
async def _http_exc(request, exc):
    if exc.status_code == 404:
        return JSONResponse(status_code=404, content={
            "code": 40401,
            "msg": {"id": "Api tidak ditemukan", "en": "Api not found"},
            "data": None})
    return JSONResponse(status_code=exc.status_code,
                        content=exc.detail if isinstance(exc.detail, (dict, list)) else {"detail": exc.detail})


# ============================ Auth ============================

def decode_jwt(auth: str):
    """Decode payload JWT (tanpa verifikasi signature). Menerima raw / Bearer."""
    if not auth:
        return None
    t = auth.strip()
    if t.lower().startswith("bearer "):
        t = t[7:].strip()
    try:
        parts = t.split(".")
        if len(parts) < 2:
            return None
        p = parts[1]
        p += "=" * (-len(p) % 4)
        return json.loads(base64.urlsafe_b64decode(p))
    except Exception:
        return None


def require_auth(authorization: str = Header(None)):
    """Autentikasi opsional untuk demo.

    Perpack produksi MENOLAK tanpa token (401). Replica ini (simulator untuk
    tugas/demo) sengaja MELONGGARKAN-nya: tanpa token tetap bisa akses sebagai
    guest/tamu, supaya data langsung terlihat tanpa repot tempel token.
    Token tetap diterima bila disertakan (klaim di-decode untuk konteks).
    """
    claims = decode_jwt(authorization)
    if not claims:
        return {"id": 0, "client_id": 0, "is_guest": True, "warehouse_id": 0}
    return claims


# ============================ User & Role (RBAC + Access Control) ============================

ROLES = ("admin", "sales", "warehouse")
AUTH_ENFORCED = os.getenv("AUTH_ENFORCED", "0") == "1"   # 1 = mutasi wajib token; 0 = demo terbuka
ERP_WEBHOOK_SECRET = os.getenv("ERP_WEBHOOK_SECRET", "")  # inbound HMAC shared secret (storefront -> ERP)


def _auth_err(status, id_msg, en_msg):
    return {"code": status, "msg": {"id": id_msg, "en": en_msg}, "data": None}


def _verify_hmac(raw_body: bytes, signature: str | None) -> bool:
    """Verifikasi HMAC-SHA256 atas raw body (jalur HMAC untuk push storefront -> ERP).

    Satu secret bersama dipakai untuk dua arah: Webstore menandatangani push
    outbound ERP dengan `ERP_PUSH_WEBHOOK_SECRET`, lalu memakai secret yang sama
    untuk memanggil endpoint tulis ERP. Terima kedua nama env supaya deployment
    yang hanya memasang secret push tetap bisa memverifikasi checkout.
    """
    if not signature:
        return False
    sig = signature.strip()
    # Kontrak: hanya `sha256=<hex>` huruf kecil, 64 karakter. Hex polos tanpa
    # prefiks, prefiks rusak, atau huruf besar semuanya ditolak 401.
    if not sig.startswith("sha256="):
        return False
    provided = sig[7:]
    if len(provided) != 64 or any(ch not in "0123456789abcdef" for ch in provided):
        return False
    candidates = [s for s in (os.getenv("ERP_WEBHOOK_SECRET", ""),
                              os.getenv("ERP_PUSH_WEBHOOK_SECRET", "")) if s]
    if not candidates:
        return False
    for secret in candidates:
        expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
        if hmac.compare_digest(provided, expected):
            return True
    return False


def _err_env(status, id_msg, en_msg, data=None):
    return {"code": status, "msg": {"id": id_msg, "en": en_msg}, "data": data}


def hash_password(password, salt=None):
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 100_000).hex()
    return f"{salt}${dk}"


def verify_password(password, stored):
    try:
        salt, dk = stored.split("$", 1)
        return secrets.compare_digest(
            dk, hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 100_000).hex())
    except Exception:
        return False


def _issue_token(user_id, ttl_hours=24):
    token = secrets.token_hex(32)
    expires = (datetime.now(timezone.utc) + timedelta(hours=ttl_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    c = conn()
    c.execute("INSERT INTO auth_tokens (token_hash, user_id, expires_at) VALUES (?,?,?)",
              (hashlib.sha256(token.encode()).hexdigest(), user_id, expires))
    c.commit()
    c.close()
    return token


def current_user(authorization: str = Header(None)):
    """Resolve token (Authorization: Bearer <t> atau Authorization: <t>) -> user dict / None."""
    if not authorization:
        return None
    t = authorization.strip()
    if t.lower().startswith("bearer "):
        t = t[7:].strip()
    if not t:
        return None
    th = hashlib.sha256(t.encode()).hexdigest()
    return q1("SELECT u.id, u.username, u.email, u.name, u.role, u.warehouse_id, u.status "
              "FROM auth_tokens t JOIN users u ON u.id = t.user_id "
              "WHERE t.token_hash=? AND t.expires_at > strftime('%Y-%m-%dT%H:%M:%SZ','now') AND u.status='active'",
              (th,))


def require_role(*roles):
    """Dependency: wajib token aktif; kalau `roles` terisi, role user harus cocok."""
    def dep(authorization: str = Header(None)):
        user = current_user(authorization)
        if not user:
            raise HTTPException(401, detail=_auth_err(
                401, "Autentikasi diperlukan (token tidak valid/kadaluarsa)", "Authentication required"))
        if roles and user["role"] not in roles:
            raise HTTPException(403, detail=_auth_err(
                403, "Akses ditolak: role tidak cukup", "Insufficient role"))
        return user
    return dep


def require_write():
    """Dependency mutasi: AUTH_ENFORCED=1 -> wajib login (Bearer) ATAU HMAC valid
    (push storefront). Kalau AUTH_ENFORCED=0 -> demo terbuka (guest)."""
    async def dep(request: Request, authorization: str = Header(None)):
        if not AUTH_ENFORCED:
            return {"role": "guest", "guest": True}
        user = current_user(authorization)
        if user:
            return user
        # fallback HMAC atas raw body (X-OSR-Signature / X-Perpack-Signature)
        raw = await request.body()
        sig = request.headers.get("x-osr-signature") or request.headers.get("x-perpack-signature")
        if _verify_hmac(raw, sig):
            return {"role": "service", "hmac": True}
        raise HTTPException(401, detail=_auth_err(
            401, "Autentikasi diperlukan (token tidak valid/kadaluarsa)", "Authentication required"))
    return dep


@app.get("/api/auth/me")
def auth_me(user=Depends(require_role())):
    return env(user)


@app.post("/api/auth/register")
def auth_register(body: dict = None, authorization: str = Header(None)):
    body = body if isinstance(body, dict) else {}
    username = (body.get("username") or "").strip()
    password = body.get("password") or ""
    if not username or not password:
        raise HTTPException(422, detail=_auth_err(422, "username & password wajib diisi", "username & password required"))
    if len(password) < 6:
        raise HTTPException(422, detail=_auth_err(422, "password minimal 6 karakter", "password min 6 chars"))
    if q1("SELECT id FROM users WHERE username=?", (username,)):
        raise HTTPException(409, detail=_auth_err(409, "username sudah terdaftar", "username already exists"))
    role = (body.get("role") or "sales").lower()
    if role not in ROLES:
        role = "sales"
    if role == "admin":
        admin = current_user(authorization)   # Super Admin hanya boleh dibuat oleh Super Admin
        if not admin or admin["role"] != "admin":
            raise HTTPException(403, detail=_auth_err(
                403, "Super Admin hanya bisa dibuat oleh Super Admin yang login",
                "Super Admin role requires an authenticated Super Admin"))
    c = conn()
    cur = c.execute("INSERT INTO users (username, email, name, password_hash, role, status) "
                    "VALUES (?,?,?,?,?, 'active')",
                    (username, (body.get("email") or "").strip() or None,
                     body.get("name") or "", hash_password(password), role))
    uid = cur.lastrowid
    c.commit()
    c.close()
    return env({"id": uid, "username": username, "name": body.get("name") or "",
                "email": (body.get("email") or "").strip(), "role": role})


@app.post("/api/auth/login")
def auth_login(body: dict = None):
    body = body if isinstance(body, dict) else {}
    username = (body.get("username") or "").strip()
    password = body.get("password") or ""
    u = q1("SELECT id, username, email, name, password_hash, role, warehouse_id, status "
           "FROM users WHERE username=?", (username,))
    if not u or u["status"] != "active" or not verify_password(password, u["password_hash"]):
        raise HTTPException(401, detail=_auth_err(401, "Username atau password salah", "Invalid credentials"))
    token = _issue_token(u["id"])
    return env({"token": token, "user": {k: u[k] for k in ("id", "username", "email", "name", "role", "warehouse_id", "status")}})


@app.post("/api/auth/service-token")
def auth_service_token(body: dict = None, actor=Depends(require_role("admin"))):
    """Terbitkan token layanan ber-TTL panjang (khusus admin).

    Token TETAP disimpan sebagai hash SHA-256 di `auth_tokens`; hanya nilai
    mentah yang dikembalikan sekali di respons ini. TTL default 720 jam (30
    hari), dibatasi 1 jam .. 365 hari.
    """
    body = body if isinstance(body, dict) else {}
    default_ttl = float(os.getenv("ERP_SERVICE_TOKEN_TTL_HOURS", "720"))
    try:
        ttl_hours = float(body.get("ttl_hours", default_ttl))
    except (TypeError, ValueError):
        ttl_hours = default_ttl
    ttl_hours = max(1, min(int(ttl_hours), 24 * 365))
    expires_at = (datetime.now(timezone.utc) + timedelta(hours=ttl_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    token = _issue_token(actor["id"], ttl_hours=ttl_hours)
    return env({"token": token, "expires_at": expires_at, "ttl_hours": ttl_hours,
                "user_id": actor["id"],
                "note": "Simpan sebagai rahasia; hanya hash token yang tersimpan di auth_tokens."})


@app.get("/api/auth/users")
def auth_users(_=Depends(require_role("admin"))):
    rows = q("SELECT id, username, email, name, role, warehouse_id, status, created_at FROM users ORDER BY id")
    return env([dict(r) for r in rows])


@app.patch("/api/auth/users/{user_id}/role")
def auth_set_role(user_id: int, body: dict = None, _=Depends(require_role("admin"))):
    body = body if isinstance(body, dict) else {}
    role = (body.get("role") or "").lower()
    if role not in ROLES:
        raise HTTPException(422, detail=_auth_err(422, f"role harus salah satu dari {ROLES}", "invalid role"))
    c = conn()
    cur = c.execute("UPDATE users SET role=? WHERE id=?", (role, user_id))
    c.commit()
    c.close()
    if cur.rowcount == 0:
        raise HTTPException(404, detail=_auth_err(404, "User tidak ditemukan", "User not found"))
    return env({"updated": True, "user_id": user_id, "role": role})


@app.post("/api/auth/logout")
def auth_logout(authorization: str = Header(None)):
    t = (authorization or "").strip()
    if t.lower().startswith("bearer "):
        t = t[7:].strip()
    if t:
        c = conn()
        c.execute("DELETE FROM auth_tokens WHERE token_hash=?", (hashlib.sha256(t.encode()).hexdigest(),))
        c.commit()
        c.close()
    return env({"logged_out": True})


# ============================ DB ============================

def conn():
    c = sqlite3.connect(WMS_DB, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA busy_timeout=30000")
    return c


def write_conn():
    """Koneksi dengan transaksi tulis eksklusif (BEGIN IMMEDIATE)."""
    c = conn()
    c.isolation_level = None
    c.execute("BEGIN IMMEDIATE")
    return c


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_ts(value):
    if not value:
        return None
    s = str(value).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


_auto_task = None


@app.on_event("startup")
async def _ensure_schema():
    """Pastikan schema lengkap secara idempotent (semua DDL pakai IF NOT EXISTS),
    termasuk tabel baru seperti push_outbox — tanpa destruktif ke data yang ada."""
    c = conn()
    # Migrasi kolom HARUS jalan sebelum executescript: schema.sql membuat
    # idx_orders_paid_at pada orders(paid_at), dan volume SQLite lama belum
    # punya kolom itu sehingga executescript gagal sebelum ALTER dijalankan.
    cols = {r["name"] for r in c.execute("PRAGMA table_info(orders)").fetchall()}
    for col, ddl in (("paid_at", "TEXT"), ("process_actor", "TEXT"), ("status_actor", "TEXT")):
        if col not in cols:
            c.execute(f"ALTER TABLE orders ADD COLUMN {col} {ddl}")
    c.commit()
    c.executescript(open(os.path.join(BASE, "db", "schema.sql")).read())
    # Order `paid` dari sebelum tabel order_items ada tidak punya baris item,
    # sehingga worker menolaknya dengan items_missing. Backfill dari
    # product_summary lama (format "qty SKU, qty SKU") hanya untuk order paid
    # yang belum punya item; data order asli tidak diubah.
    legacy = c.execute(
        "SELECT o.id, o.reference_no, o.product_summary FROM orders o "
        "WHERE o.status='paid' AND NOT EXISTS "
        "(SELECT 1 FROM order_items i WHERE i.order_id=o.id)").fetchall()
    for r in legacy:
        parsed = []
        for part in str(r["product_summary"] or "").split(","):
            part = part.strip()
            m = re.match(r"^(\d+)\s+(.+)$", part)
            if m and int(m.group(1)) > 0 and m.group(2).strip():
                parsed.append((m.group(2).strip(), int(m.group(1))))
        if not parsed:
            continue
        for sku, qty in parsed:
            c.execute(
                "INSERT INTO order_items (order_id, order_ref, sku, qty, price, created_at) "
                "SELECT ?, ?, ?, ?, 0, ? WHERE NOT EXISTS "
                "(SELECT 1 FROM order_items WHERE order_id=? AND sku=?)",
                (r["id"], r["reference_no"], sku, qty, now_iso(), r["id"], sku))
    c.commit()
    c.close()
    global _auto_task
    if os.getenv("OSR_AUTO_PROCESS_WORKER", "1") != "0":
        _auto_task = asyncio.create_task(_auto_process_loop())


@app.on_event("shutdown")
async def _stop_auto_worker():
    global _auto_task
    if _auto_task:
        _auto_task.cancel()
        try:
            await _auto_task
        except BaseException:
            pass
        _auto_task = None


def q(sql, args=()):
    c = conn()
    rows = c.execute(sql, args).fetchall()
    c.close()
    return rows


def q1(sql, args=()):
    rows = q(sql, args)
    return dict(rows[0]) if rows else None


def env(data, meta=None):
    out = {"code": 200, "msg": {"id": "Sukses", "en": "Success"}, "data": data}
    if meta is not None:
        out["metadata"] = meta
    return out


def pagemeta(page, length, count):
    return {"page": page, "length": length, "count": count,
            "total_page": max(1, math.ceil(count / length)) if count else 0}


# ============================ Master data ============================

@app.get("/healthz")
def healthz():
    return {"ok": True, "service": "perpack-wms-replica"}


@app.get("/v1/channels")
def channels(_=Depends(require_auth)):
    rows = q("SELECT id, name, image, status FROM channels ORDER BY id")
    return env([dict(r) for r in rows])


@app.get("/v1/warehouses")
def warehouses(_=Depends(require_auth)):
    rows = q("SELECT id, name, address, contact_phone, contact_email, warehouse_type, status, "
             "locations_json FROM warehouses")
    out = []
    for r in rows:
        d = dict(r)
        d["locations"] = json.loads(d.pop("locations_json") or "{}")
        out.append(d)
    return env(out)


# ============================ Master-data / product ============================

def group_variants(group_id):
    c = conn()
    try:
        rows = c.execute("SELECT * FROM product_variants WHERE product_group_id=? ORDER BY id", (group_id,)).fetchall()
        if not rows:
            return []
        ids = [r["id"] for r in rows]
        ph = ",".join("?" * len(ids))
        comps, stocks, imgs = {}, {}, {}
        for x in c.execute(f"SELECT vc.variant_id, vc.product_id, "
                           f"COALESCE(pv.sku, vc.component_sku) AS component_sku, vc.multiplier_qty "
                           f"FROM variant_components vc LEFT JOIN product_variants pv ON pv.id = vc.product_id "
                           f"WHERE vc.variant_id IN ({ph})", ids).fetchall():
            comps.setdefault(x["variant_id"], []).append(
                {"product_id": x["product_id"], "component_sku": x["component_sku"],
                 "multiplier_qty": x["multiplier_qty"]})
        for x in c.execute(f"SELECT variant_id, warehouse_id, warehouse_name, available, on_order, reserved "
                           f"FROM variant_stocks WHERE variant_id IN ({ph})", ids).fetchall():
            stocks.setdefault(x["variant_id"], []).append(
                {"id": x["warehouse_id"], "name": x["warehouse_name"], "available": x["available"],
                 "on_order": x["on_order"], "reserved": x["reserved"]})
        for x in c.execute(f"SELECT variant_id, id, url, filename "
                           f"FROM variant_images WHERE variant_id IN ({ph})", ids).fetchall():
            imgs.setdefault(x["variant_id"], []).append(
                {"id": x["id"], "url": x["url"], "filename": x["filename"]})
        out = []
        for r in rows:
            v = dict(r)
            v.pop("product_group_id", None)
            v["is_bundle"] = bool(v["is_bundle"])
            v["components"] = comps.get(r["id"], [])
            v["stocks"] = stocks.get(r["id"], [])
            v["images"] = imgs.get(r["id"], [])
            out.append(v)
        return out
    finally:
        c.close()


@app.get("/v1/products/group/page")
def products_group_page(page: int = 1, length: int = 100, search: str = None,
                        sort: str = None, _=Depends(require_auth)):
    page = max(1, page)
    length = max(1, min(length, 250))
    where, args = "", []
    if search:
        where = "WHERE name LIKE ? OR sku LIKE ?"
        args = [f"%{search}%", f"%{search}%"]
    count = q1(f"SELECT COUNT(*) c FROM product_groups {where}", args)["c"]
    sort = (sort or "").strip().lower()
    offset = (page - 1) * length
    if sort == "stock":
        # hitung total stok SEKALI (GROUP BY), bukan correlated subquery 302x
        w = "WHERE g.name LIKE ? OR g.sku LIKE ?" if search else ""
        sargs = ([f"%{search}%", f"%{search}%"] if search else []) + [length, offset]
        rows = q(
            "SELECT g.* FROM product_groups g "
            "LEFT JOIN (SELECT pv.product_group_id, SUM(vs.available) AS total_stock "
            "           FROM variant_stocks vs JOIN product_variants pv ON pv.id = vs.variant_id "
            "           GROUP BY pv.product_group_id) st ON st.product_group_id = g.id "
            f"{w} ORDER BY COALESCE(st.total_stock,0) DESC, g.name COLLATE NOCASE ASC LIMIT ? OFFSET ?",
            sargs)
    else:
        order_by = "name COLLATE NOCASE ASC, id DESC" if sort == "name" else "id DESC"
        rows = q(f"SELECT * FROM product_groups {where} ORDER BY {order_by} LIMIT ? OFFSET ?",
                 args + [length, offset])
    data = []
    for r in rows:
        g = dict(r)
        g["brand"] = json.loads(g.pop("brand_json") or "{}")
        g["client"] = json.loads(g.pop("client_json") or "{}")
        g["integration"] = json.loads(g.pop("integration_json") or "{}")
        g["variants"] = group_variants(g["id"])
        data.append(g)
    return env(data, pagemeta(page, length, count))


@app.get("/v1/products/list")
def products_list(page: int = 1, length: int = 100, _=Depends(require_auth)):
    page = max(1, page)
    length = max(1, min(length, 250))
    count = q1("SELECT COUNT(*) c FROM product_variants")["c"]
    rows = q("SELECT * FROM product_variants ORDER BY id LIMIT ? OFFSET ?",
             (length, (page - 1) * length))
    data = []
    for r in rows:
        v = dict(r)
        v["is_bundle"] = bool(v["is_bundle"])
        v["components"] = [dict(c) for c in q(
            "SELECT vc.product_id, COALESCE(pv.sku, vc.component_sku) AS component_sku, vc.multiplier_qty "
            "FROM variant_components vc LEFT JOIN product_variants pv ON pv.id = vc.product_id "
            "WHERE vc.variant_id=?",
            (v["id"],))]
        v["stocks"] = None
        imgs = q("SELECT id, url, filename FROM variant_images WHERE variant_id=?", (v["id"],))
        v["images"] = [{"id": im["id"], "url": im["url"], "filename": im["filename"]} for im in imgs]
        data.append(v)
    return env(data, pagemeta(page, length, count))


# ============================ Outbound / sales ============================

ORDER_FIELDS = ["id", "reference_no", "order_at", "created_at", "process_at", "returned_at",
                "deadline_at", "qty", "amount", "cogs", "shipping_fee", "cod_fee", "courier",
                "courier_label", "warehouse_name", "channel_name", "channel_image",
                "customer_username", "customer_name", "customer_phone", "customer_email",
                "picklist_id", "picklist_no", "delivery_note_id", "delivery_note_no", "awb",
                "is_shipping_label_printed", "printed", "product_summary", "integration_id",
                "integration_store", "is_cod", "is_pre_order", "is_instant", "is_booking",
                "is_fake_order", "status", "status_mp", "sent_at", "updated_at"]
BOOL_FIELDS = {"is_shipping_label_printed", "is_cod", "is_pre_order",
               "is_instant", "is_booking", "is_fake_order"}


def order_to_dict(r):
    d = {}
    for f in ORDER_FIELDS:
        d[f] = bool(r[f]) if f in BOOL_FIELDS else r[f]
    return d


class OrdersPage(BaseModel):
    page: int = 1
    length: int = 100
    channel_id: int = None
    search: str = None
    status: str = None
    statuses: list = None


@app.post("/v1/orders/page")
def orders_page(body: OrdersPage, _=Depends(require_auth)):
    page = max(1, body.page)
    length = max(1, min(body.length, 250))
    conds, args = [], []
    if body.channel_id is not None:
        conds.append("channel_id=?")
        args.append(body.channel_id)
    if body.status:
        conds.append("status=?")
        args.append(body.status)
    if body.statuses:
        conds.append(f"status IN ({','.join('?' * len(body.statuses))})")
        args += list(body.statuses)
    if body.search:
        conds.append("(reference_no LIKE ? OR customer_name LIKE ? OR product_summary LIKE ?)")
        args += [f"%{body.search}%"] * 3
    where = ("WHERE " + " AND ".join(conds)) if conds else ""
    count = q1(f"SELECT COUNT(*) c FROM orders {where}", args)["c"]
    rows = q(f"SELECT * FROM orders {where} ORDER BY id DESC LIMIT ? OFFSET ?",
             args + [length, (page - 1) * length])
    data = [order_to_dict(dict(r)) for r in rows]
    return env(data, pagemeta(page, length, count))


# ============================ Webhook API (mutasi DB via query) ===


def apply_stock_update(data):
    """stock.updated -> kurangi available stok varian fisik (delta = unit keluar).

    Bundle ditolak: angka jual bundle adalah kapasitas BOM (MIN floor stok
    komponen / multiplier), bukan variant_stocks. Tanpa penjagaan ini event
    stok lama masih bisa mengubah kuota statis bundle — jalur manual yang
    seharusnya sudah ditutup bersama POST /api/to-be/bundle-quota.
    """
    sku = data.get("materialCode") or data.get("material_code") or data.get("sku") or data.get("component_sku")
    delta = data.get("delta")
    if delta is None:
        delta = data.get("qty_sold") or data.get("quantity_sold") or data.get("quantity")
    if not sku or delta is None:
        return {"applied": False, "note": "field wajib: sku/materialCode + delta"}
    try:
        delta = int(delta)
    except (TypeError, ValueError):
        return {"applied": False, "note": "delta bukan angka"}
    v = q1("SELECT id, sku, alias, is_bundle FROM product_variants WHERE sku=? OR alias=?", (sku, sku))
    if not v:
        return {"applied": False, "note": f"SKU {sku} tidak ditemukan di product_variants"}
    if int(v["is_bundle"] or 0) == 1:
        return {"applied": False, "reason": "quota_manual_disabled", "sku": v["sku"],
                "variant_id": v["id"],
                "note": "Kuota statis bundle dinonaktifkan; event stok bundle ditolak tanpa mutasi"}
    c = conn()
    cur = c.cursor()
    for r in cur.execute("SELECT variant_id, warehouse_id, available FROM variant_stocks "
                         "WHERE variant_id=? AND available>0 ORDER BY available DESC", (v["id"],)).fetchall():
        if delta <= 0:
            break
        take = min(r["available"], delta)
        cur.execute("UPDATE variant_stocks SET available=available-? WHERE variant_id=? AND warehouse_id=?",
                    (take, v["id"], r["warehouse_id"]))
        delta -= take
    remaining = cur.execute("SELECT COALESCE(SUM(available),0) s FROM variant_stocks WHERE variant_id=?",
                            (v["id"],)).fetchone()["s"]
    c.commit()
    c.close()
    return {"applied": True, "sku": v["sku"], "variant_id": v["id"], "sisa_stok_total": remaining}


ORDER_STATUS_ALLOWED = ("paid", "process", "picking", "packing", "packed",
                        "ready_to_pickup", "sent", "completed", "cancelled", "returned", "pending")

# alur maju lifecycle order (untuk deteksi regresi status)
ORDER_FLOW = ["pending", "paid", "process", "picking", "packing", "packed",
              "ready_to_pickup", "sent", "completed"]
ORDER_TERMINAL = ("completed", "cancelled", "returned")


def apply_order_status(data, event_timestamp=None):
    """order.status_changed/updated -> ubah status order di DB.
    G1: validasi enum ketat (status di luar whitelist ditolak).
    G2: guard out-of-order (event_timestamp lebih tua dari updated_at terakhir -> ditolak)."""
    ref = data.get("ref") or data.get("reference_no") or data.get("order_ref")
    status = (data.get("status") or data.get("current_status") or data.get("to_status") or "").lower()
    if not ref or not status:
        return {"applied": False, "reason": "missing_fields", "note": "field wajib: ref/reference_no + status"}
    if status not in ORDER_STATUS_ALLOWED:
        return {"applied": False, "reason": "UNKNOWN_ENUM", "code": "UNKNOWN_ENUM",
                "status": status, "allowed": list(ORDER_STATUS_ALLOWED),
                "note": f"status {status!r} di luar whitelist enum"}
    c = conn()
    cur = c.cursor()
    row = cur.execute("SELECT status, updated_at FROM orders WHERE reference_no=?", (ref,)).fetchone()
    if not row:
        c.close()
        return {"applied": False, "reason": "not_found", "note": f"order {ref} tidak ditemukan"}
    prev_status = (row["status"] or "").lower()
    # Imutabilitas status terminal: tidak ada transisi keluar, bahkan dengan
    # event bertimestamp lebih baru. Cek ini didahulukan dari out_of_order
    # supaya semua upaya keluar dari terminal konsisten 409 status_regression.
    if prev_status in ORDER_TERMINAL and status != prev_status:
        c.close()
        return {"applied": False, "reason": "status_regression", "ref": ref,
                "from": row["status"], "to": status,
                "note": f"status terminal {row['status']} tidak dapat diubah ke {status}"}
    if event_timestamp and row["updated_at"]:
        ev_dt, row_dt = parse_ts(event_timestamp), parse_ts(row["updated_at"])
        if ev_dt and row_dt and ev_dt < row_dt:
            c.close()
            return {"applied": False, "reason": "out_of_order", "ref": ref,
                    "event_timestamp": event_timestamp, "last_updated_at": row["updated_at"],
                    "note": "event lebih tua dari status terakhir (out-of-order)"}
    if status in ORDER_FLOW and prev_status in ORDER_FLOW:
        if ORDER_FLOW.index(status) < ORDER_FLOW.index(prev_status):
            c.close()
            return {"applied": False, "reason": "status_regression", "ref": ref,
                    "from": row["status"], "to": status,
                    "note": f"status mundur (regresi) dari {row['status']} ke {status}"}
    new_at = event_timestamp or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    cur = cur.execute("UPDATE orders SET status=?, updated_at=? WHERE reference_no=?",
                      (status, new_at, ref))
    n = cur.rowcount
    tn = data.get("tracking_no") or data.get("tracking_number") or data.get("awb")
    if tn:
        cur.execute("UPDATE orders SET awb=? WHERE reference_no=?", (tn, ref))
    # C-07: isi timestamp jenjang sesuai status (proses -> process_at, kirim -> sent_at)
    if status == "process":
        cur.execute("UPDATE orders SET process_at = COALESCE(NULLIF(process_at,''), ?) WHERE reference_no=?",
                    (new_at, ref))
    if status in ("sent", "completed"):
        cur.execute("UPDATE orders SET sent_at = COALESCE(NULLIF(sent_at,''), ?) WHERE reference_no=?",
                    (new_at, ref))
    c.commit()
    c.close()
    return {"applied": n > 0, "reference_no": ref, "status": status,
            "previous_status": row["status"], "rows_updated": n}


# ============================ Auto-Process (Sprint 3 / Modul B) ============================

# Transisi manual hanya boleh satu langkah maju. `completed` terminal.
NEXT_STATUS = {
    "pending": ("paid",),
    "paid": ("process",),
    "process": ("picking",),
    "picking": ("packing",),
    "packing": ("packed",),
    "packed": ("ready_to_pickup",),
    "ready_to_pickup": ("sent",),
    "sent": ("completed",),
    "completed": (),
}
AUTO_STATUS_ENUM = set(ORDER_STATUS_ALLOWED)


def _state_get(key, default=None):
    row = q1("SELECT value FROM auto_process_state WHERE key=?", (key,))
    return row["value"] if row else default


def _worker_paused():
    return _state_get("worker_paused", "0") == "1"


def _next_picklist_no(cur, order_id, stamp):
    day = stamp[:10].replace("-", "")
    base = f"PL-{day}-{int(order_id):06d}"
    no = base
    n = 1
    while cur.execute("SELECT 1 FROM picklists WHERE picklist_no=?", (no,)).fetchone():
        n += 1
        no = f"{base}-{n}"
    return no


def _picklist_for_order(cur, order_id):
    row = cur.execute("SELECT id, picklist_no, status, created_at, created_by, source "
                      "FROM picklists WHERE order_id=?", (order_id,)).fetchone()
    if not row:
        return None
    items = [dict(r) for r in cur.execute(
        "SELECT sku, qty FROM picklist_items WHERE picklist_id=? ORDER BY id", (row["id"],))]
    return {**dict(row), "items": items}


def process_order(order_id, source="worker"):
    """Satu pintu transisi paid -> process + tepat satu picklist (idempoten)."""
    c = write_conn()
    try:
        cur = c.cursor()
        row = cur.execute(
            "SELECT id, reference_no, status, paid_at, order_at, created_at, qty, "
            "picklist_id, picklist_no FROM orders WHERE id=?", (order_id,)).fetchone()
        if not row:
            c.rollback()
            return {"ok": False, "reason": "not_found", "order_id": order_id}
        if row["status"] == "process":
            pl = _picklist_for_order(cur, order_id)
            c.rollback()
            return {"ok": True, "idempotent": True, "order_id": order_id,
                    "reference_no": row["reference_no"], "status": "process",
                    "process_actor": "SYSTEM", "picklist": pl, "picklist_no": row["picklist_no"]}
        if row["status"] != "paid":
            c.rollback()
            return {"ok": False, "reason": "invalid_transition", "order_id": order_id,
                    "reference_no": row["reference_no"], "status": row["status"],
                    "from": row["status"], "to": "process"}
        item_rows = cur.execute(
            "SELECT sku, qty FROM order_items WHERE order_id=? ORDER BY id", (order_id,)).fetchall()
        if not item_rows:
            c.rollback()
            return {"ok": False, "reason": "items_missing", "order_id": order_id,
                    "reference_no": row["reference_no"], "status": row["status"]}
        stamp = now_iso()
        paid_at = row["paid_at"] or row["order_at"] or row["created_at"] or stamp
        picklist_no = _next_picklist_no(cur, order_id, stamp)
        cur.execute(
            "INSERT INTO picklists (picklist_no, order_id, reference_no, status, created_at, created_by, source) "
            "VALUES (?, ?, ?, 'open', ?, 'SYSTEM', ?)",
            (picklist_no, order_id, row["reference_no"], stamp, source))
        pid = cur.lastrowid
        for it in item_rows:
            cur.execute("INSERT INTO picklist_items (picklist_id, sku, qty) VALUES (?, ?, ?)",
                        (pid, it["sku"], it["qty"]))
        cur.execute(
            "UPDATE orders SET status='process', process_at=?, process_actor='SYSTEM', "
            "status_actor='SYSTEM', updated_at=?, paid_at=COALESCE(paid_at, ?), "
            "picklist_id=?, picklist_no=? WHERE id=? AND status='paid'",
            (stamp, stamp, paid_at, pid, picklist_no, order_id))
        cur.execute("UPDATE auto_process_alerts SET status='resolved', resolved_at=? "
                    "WHERE order_id=? AND status='open'", (stamp, order_id))
        cur.execute(
            "INSERT INTO audit_log (entity, entity_id, action, actor, from_status, to_status, detail, created_at) "
            "VALUES ('order', ?, 'auto_process', 'SYSTEM', 'paid', 'process', ?, ?)",
            (row["reference_no"], json.dumps({"picklist_no": picklist_no, "source": source}),
             stamp))
        c.commit()
        pl = _picklist_for_order(cur, order_id)
        paid_dt, proc_dt = parse_ts(paid_at), parse_ts(stamp)
        latency_ms = int((proc_dt - paid_dt).total_seconds() * 1000) if paid_dt and proc_dt else None
        return {"ok": True, "idempotent": False, "order_id": order_id,
                "reference_no": row["reference_no"], "status": "process",
                "process_actor": "SYSTEM", "paid_at": paid_at, "process_at": stamp,
                "latency_ms": latency_ms, "picklist": pl, "picklist_no": picklist_no}
    except Exception:
        c.rollback()
        raise
    finally:
        try:
            c.close()
        except Exception:
            pass


def process_pending_paid(limit=50):
    rows = q("SELECT id FROM orders WHERE status='paid' "
             "ORDER BY COALESCE(paid_at, order_at, created_at), id LIMIT ?", (limit,))
    out = [process_order(r["id"], source="worker") for r in rows]
    return [r for r in out if r.get("ok")]


def evaluate_sla_alerts(now=None):
    """Watchdog SLA 15 menit — berjalan walau processor dijeda."""
    now = now or datetime.now(timezone.utc)
    eligible = []
    for r in q("SELECT id, reference_no, paid_at, status FROM orders WHERE status='paid'"):
        paid = parse_ts(r["paid_at"] or "")
        if not paid:
            continue
        age = int((now - paid).total_seconds())
        if age >= 900:
            eligible.append((r, age))
    open_rows = q("SELECT order_id FROM auto_process_alerts WHERE status='open'")
    open_ids = {r["order_id"] for r in open_rows}
    elig_ids = {r[0]["id"] for r in eligible}
    to_resolve = open_ids - elig_ids
    if not eligible and not to_resolve:
        return {"created": 0, "resolved": 0}
    created = 0
    c = write_conn()
    try:
        cur = c.cursor()
        stamp = now_iso()
        for r, age in eligible:
            cur.execute(
                "INSERT INTO auto_process_alerts (order_id, reference_no, paid_at, age_seconds, status, created_at) "
                "VALUES (?, ?, ?, ?, 'open', ?) ON CONFLICT(order_id) DO NOTHING",
                (r["id"], r["reference_no"], r["paid_at"], age, stamp))
            created += cur.rowcount
        resolved = 0
        for oid in to_resolve:
            cur.execute("UPDATE auto_process_alerts SET status='resolved', resolved_at=? "
                        "WHERE order_id=? AND status='open'", (stamp, oid))
            resolved += cur.rowcount
        c.commit()
        return {"created": created, "resolved": resolved}
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


def _log_quota_rejection(actor, payload):
    c = write_conn()
    try:
        cur = c.cursor()
        cur.execute(
            "INSERT INTO audit_log (entity, entity_id, action, actor, detail, created_at) "
            "VALUES ('catalog', ?, 'quota_manual_rejected', ?, ?, ?)",
            (str(payload.get("sku") or payload.get("reference_no") or "-"),
             str(actor.get("username") or actor.get("role") or "unknown"),
             json.dumps(payload, ensure_ascii=False), now_iso()))
        c.commit()
        return cur.lastrowid
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


async def _auto_process_loop():
    while True:
        try:
            if not _worker_paused():
                process_pending_paid(limit=50)
            evaluate_sla_alerts()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # worker tidak boleh mati karena satu order
            print(f"[auto-process] error: {exc}", flush=True)
        await asyncio.sleep(0.2)


def _find_order(cur, ident):
    ident = str(ident)
    if ident.isdigit():
        return cur.execute("SELECT * FROM orders WHERE id=?", (int(ident),)).fetchone()
    return cur.execute("SELECT * FROM orders WHERE reference_no=?", (ident,)).fetchone()


@app.post("/v1/open/sales-order/{ident}/process")
async def manual_process_order(ident: str, actor=Depends(require_write())):
    c = conn()
    row = _find_order(c.cursor(), ident)
    c.close()
    if not row:
        return JSONResponse(status_code=404, content=_err_env(404, "Order tidak ditemukan", "Order not found"))
    result = process_order(row["id"], source="api")
    if not result.get("ok"):
        if result.get("reason") == "not_found":
            return JSONResponse(status_code=404, content=_err_env(404, "Order tidak ditemukan", "Order not found"))
        return JSONResponse(status_code=409, content=_err_env(
            409, "Transisi status tidak diizinkan", "Invalid transition", result))
    return env(result)


@app.post("/v1/open/sales-order/{ident}/status")
async def manual_update_status(ident: str, body: dict = None, actor=Depends(require_write())):
    body = body if isinstance(body, dict) else {}
    target = str(body.get("status") or "").strip().lower()
    if target not in AUTO_STATUS_ENUM:
        return JSONResponse(status_code=422, content=_err_env(
            422, "Status di luar whitelist enum", "Status outside whitelist",
            {"code": "UNKNOWN_ENUM", "status": target, "allowed": sorted(AUTO_STATUS_ENUM)}))
    c = write_conn()
    try:
        cur = c.cursor()
        row = _find_order(cur, ident)
        if not row:
            c.rollback()
            return JSONResponse(status_code=404, content=_err_env(404, "Order tidak ditemukan", "Order not found"))
        current = (row["status"] or "").lower()
        if current in ORDER_TERMINAL and target != current:
            c.rollback()
            return JSONResponse(status_code=409, content=_err_env(
                409, "Status terminal tidak dapat diubah", "Terminal status is immutable",
                {"code": "status_regression", "reason": "status_regression",
                 "from": current, "to": target}))
        if target not in NEXT_STATUS.get(current, ()):
            c.rollback()
            return JSONResponse(status_code=409, content=_err_env(
                409, "Transisi status tidak diizinkan", "Invalid transition",
                {"code": "INVALID_TRANSITION", "from": current, "to": target,
                 "allowed_next": list(NEXT_STATUS.get(current, ()))}))
        stamp = now_iso()
        awb_in = str(body.get("awb") or body.get("tracking_no") or "").strip()
        awb_val = awb_in or (row["awb"] or "")
        actor_name = str(actor.get("username") or actor.get("role") or "admin")
        cur.execute("UPDATE orders SET status=?, status_actor=?, updated_at=?, "
                    "awb=CASE WHEN ?<>'' THEN ? ELSE awb END, "
                    "sent_at=CASE WHEN ?='sent' THEN COALESCE(NULLIF(sent_at,''), ?) ELSE sent_at END "
                    "WHERE id=? AND status=?",
                    (target, actor_name, stamp, awb_in, awb_in, target, stamp, row["id"], current))
        if cur.rowcount != 1:
            c.rollback()
            return JSONResponse(status_code=409, content=_err_env(
                409, "Transisi status tidak diizinkan", "Invalid transition",
                {"code": "INVALID_TRANSITION", "from": current, "to": target}))
        if target == "sent" and not awb_val:
            _shipment_exception(cur, row["reference_no"], "", "sent", "AWB_MISSING", stamp)
        cur.execute("INSERT INTO audit_log "
                    "(entity, entity_id, action, actor, from_status, to_status, detail, created_at) "
                    "VALUES ('order', ?, 'status_update', ?, ?, ?, ?, ?)",
                    (row["reference_no"], actor_name, current, target,
                     json.dumps({"awb": awb_in, "source": "manual"}), stamp))
        c.commit()
        return env({"ok": True, "reference_no": row["reference_no"], "from": current,
                    "to": target, "awb": awb_val or None})
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


@app.post("/api/to-be/bundle-quota")
async def reject_manual_quota(body: dict = None, request: Request = None, actor=Depends(require_write())):
    """Kuota manual bundle sudah tidak berlaku — selalu tolak dan audit."""
    body = body if isinstance(body, dict) else {}
    payload = {"sku": body.get("sku"), "requested": body.get("quota", body.get("stock")),
               "reason": "QUOTA_MANUAL_DISABLED"}
    actor_info = dict(actor or {})
    if request is not None:
        hdr = request.headers.get("x-osr-actor")
        if hdr:
            actor_info = {"username": hdr, "email": hdr, "role": "ADMIN_KATALOG"}
    audit_id = _log_quota_rejection(actor_info, payload)
    return JSONResponse(status_code=422, content=_err_env(
        422, "Kuota manual bundle dinonaktifkan; stok dihitung dari BOM",
        "Manual bundle quota is disabled; stock is derived from BOM",
        {**payload, "audit_id": audit_id}))


# ============================ Push Outbound (L3 realtime) ============================

ERP_PUSH_URL = os.getenv("ERP_PUSH_WEBHOOK_URL", "")
ERP_PUSH_SECRET = os.getenv("ERP_PUSH_WEBHOOK_SECRET", "")
ERP_PUSH_TOKEN = os.getenv("ERP_PUSH_WEBHOOK_TOKEN", "")


def _sign_payload(raw_body: str) -> str:
    digest = hmac.new(ERP_PUSH_SECRET.encode(), raw_body.encode(), hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _utc_z(value=None):
    dt = parse_ts(value) if value else None
    if not dt:
        dt = datetime.now(timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _webhook_data(body):
    """Ambil payload `data` lama, atau susun dari field kanonik v1.1 top-level."""
    raw = body.get("data")
    if isinstance(raw, dict) and raw:
        return raw
    if body.get("event") in ("stock.updated", "inventory.updated"):
        return {k: body.get(k) for k in ("sku", "materialCode", "material_code",
                                        "delta", "warehouse_id", "reason") if body.get(k) is not None}
    courier = body.get("courier") if isinstance(body.get("courier"), dict) else {}
    return {
        "ref": body.get("ref") or body.get("reference_no") or body.get("order_ref"),
        "status": body.get("status") or body.get("current_status") or body.get("to_status"),
        "previous_status": body.get("previous_status"),
        "wms_order_id": body.get("wms_order_id"),
        "order_id": body.get("order_id"),
        "channel": body.get("channel"),
        "courier": courier,
        "tracking_no": (body.get("tracking_no") or body.get("tracking_number")
                        or body.get("awb") or courier.get("tracking_no")
                        or courier.get("awb")),
        "updated_by": body.get("updated_by"),
        "updated_at": body.get("timestamp") or body.get("updated_at"),
    }


def _enqueue_push(event_id: str, event: str, data: dict, event_timestamp=None,
                  previous_status=None):
    """L3: kirim webhook outbound (HMAC) ke webstore + catat di push_outbox (best-effort)."""
    now_z = _utc_z()
    is_order = event in ("order.status_changed", "order.status_updated", "order.updated")
    if is_order:
        courier = data.get("courier") if isinstance(data.get("courier"), dict) else {}
        ts = _utc_z(event_timestamp or data.get("updated_at"))
        payload = {
            "event_id": event_id,
            "event": "order.status_updated",
            "timestamp": ts,
            "delivery_timestamp": now_z,
            "order_ref": data.get("ref") or data.get("reference_no") or data.get("order_ref"),
            "wms_order_id": data.get("wms_order_id") or data.get("order_id"),
            "channel": data.get("channel") or "webstore",
            "previous_status": previous_status or data.get("previous_status"),
            "current_status": (data.get("status") or data.get("current_status")
                               or data.get("to_status")),
            "courier": courier or {"tracking_no": data.get("tracking_no")
                                   or data.get("tracking_number") or data.get("awb"),
                                   "awb": data.get("awb") or data.get("tracking_no")},
            "updated_by": data.get("updated_by") or "erp",
            "data": data,
        }
    else:
        payload = {"event": event, "event_id": event_id, "timestamp": now_z,
                   "delivery_timestamp": now_z, "data": data}
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    sig = _sign_payload(raw)
    if not ERP_PUSH_URL:
        return {"pushed": False, "status": "skipped", "note": "ERP_PUSH_WEBHOOK_URL tidak diset"}
    c = conn()
    try:
        # A-11: nama header HARUS sama dengan yang dibaca receiver storefront
        # (`request.headers.get("x-perpack-signature")`). Sebelumnya ERP hanya
        # mengirim X-OSR-Signature sehingga setiap push ditolak 401
        # "Signature tidak dikirim". X-OSR-Signature tetap dikirim untuk
        # kompatibilitas konsumen lama.
        headers = {"Content-Type": "application/json",
                   "X-Perpack-Signature": sig,
                   "X-OSR-Signature": sig,
                   "X-Perpack-Event-Id": event_id,
                   "X-Perpack-Event": payload["event"],
                   "X-Perpack-Timestamp": now_z}
        if ERP_PUSH_TOKEN:
            headers["Authorization"] = f"Bearer {ERP_PUSH_TOKEN}"
        r = httpx.post(ERP_PUSH_URL, content=raw.encode(), headers=headers, timeout=3.0)
        r_applied = None
        try:
            rj = r.json()
            if isinstance(rj, dict) and "applied" in rj:
                r_applied = rj.get("applied")
        except Exception:
            pass
        ok = r.status_code < 300
        if is_order and ok and r_applied is False:
            status = "failed"
            note = f"HTTP {r.status_code} applied=false"
        else:
            status = "sent" if ok else "failed"
            note = f"HTTP {r.status_code}" + (" applied=true" if r_applied is True else "")
        attempts = 1
    except Exception as e:
        status, note, attempts = "failed", str(e), 0
    c.execute("INSERT INTO push_outbox (event_id, event, payload, status, attempts, note) VALUES (?,?,?,?,?,?)",
              (event_id, payload["event"], raw, status, attempts, note))
    c.commit()
    c.close()
    return {"pushed": status == "sent", "status": status, "note": note, "signature": sig[:16] + "…"}


def _push_target_info():
    """Ringkasan target push TANPA membocorkan secret — supaya miskoneksi
    (A-11: 'HTTP 202' tetapi event tak pernah sampai) bisa didiagnosis dari
    luar tanpa akses dashboard Railway."""
    from urllib.parse import urlparse
    if not ERP_PUSH_URL:
        return {"configured": False, "note": "ERP_PUSH_WEBHOOK_URL tidak diset"}
    u = urlparse(ERP_PUSH_URL)
    return {"configured": True, "scheme": u.scheme, "host": u.netloc, "path": u.path,
            "secret_set": bool(ERP_PUSH_SECRET), "token_set": bool(ERP_PUSH_TOKEN),
            "signature_header": "X-Perpack-Signature"}


@app.get("/api/push-health")
def push_health(_=Depends(require_auth)):
    c = conn()
    tot = c.execute("SELECT COUNT(*) c FROM push_outbox").fetchone()["c"]
    sent = c.execute("SELECT COUNT(*) c FROM push_outbox WHERE status='sent'").fetchone()["c"]
    failed = c.execute("SELECT COUNT(*) c FROM push_outbox WHERE status='failed'").fetchone()["c"]
    tail = [dict(r) for r in c.execute(
        "SELECT id, event_id, event, status, attempts, note, created_at "
        "FROM push_outbox ORDER BY id DESC LIMIT 3").fetchall()]
    c.close()
    return env({"target": _push_target_info(),
                "outbox": {"total": tot, "sent": sent, "failed": failed, "tail": tail}})


@app.post("/api/push-outbox/replay")
def push_outbox_replay(body: dict = None, _=Depends(require_write())):
    """Kirim ulang payload yang SUDAH tersimpan di push_outbox memakai target
    dan secret saat ini. Payload dikirim byte-identik (signature dihitung atas
    body yang tersimpan), tanpa header X-Perpack-Timestamp agar guard skew di
    receiver tidak menolak event lama. Dipakai untuk memulihkan event yang
    dulu 'sent' ke target yang salah (A-11)."""
    body = body if isinstance(body, dict) else {}
    ids = body.get("ids") or []
    if not ids:
        return {"code": 400, "msg": {"id": "ids wajib", "en": "ids required"}, "data": None}
    c = conn()
    rows = c.execute(
        f"SELECT id, event_id, event, payload FROM push_outbox WHERE id IN ({','.join('?' * len(ids))}) ORDER BY id",
        [int(i) for i in ids]).fetchall()
    out = []
    for row in rows:
        raw = row["payload"] or ""
        sig = _sign_payload(raw)
        try:
            r = httpx.post(ERP_PUSH_URL, content=raw.encode(), headers={
                "Content-Type": "application/json",
                "X-Perpack-Signature": sig,
                "X-OSR-Signature": sig,
                "X-Perpack-Event-Id": row["event_id"],
                "X-Perpack-Event": row["event"],
            }, timeout=5.0)
            code, body_txt = r.status_code, r.text[:200]
        except Exception as e:
            code, body_txt = 0, str(e)[:200]
        ok = 200 <= code < 300
        c.execute("UPDATE push_outbox SET status=?, attempts=attempts+1, note=? WHERE id=?",
                  ("sent" if ok else "failed", f"replay HTTP {code}", row["id"]))
        c.commit()
        out.append({"id": row["id"], "event_id": row["event_id"], "http": code, "ok": ok, "body": body_txt})
    c.close()
    return env({"replayed": len(out), "results": out})


@app.post("/api/webhooks/wms")
async def webhook_wms(body: dict = None, actor=Depends(require_write())):
    body = body if isinstance(body, dict) else {}
    event = body.get("event", "")
    data = _webhook_data(body)
    event_id = body.get("event_id") or f"evt-{int(time.time() * 1000)}"
    # Audit pemanggil (29 Des 2026): tidak ada pemanggil sah yang memakai
    # payload kosong `{}` sebagai ping; health check memakai GET /healthz.
    # Karena itu payload tanpa event sah ditolak 422, bukan dicatat sebagai
    # ping `applied=false` yang mengotori audit webhook_events.
    VALID_EVENTS = ("stock.updated", "inventory.updated",
                    "order.status_changed", "order.status_updated", "order.updated")
    if event not in VALID_EVENTS:
        return JSONResponse(status_code=422, content=_err_env(
            422,
            "Payload kosong atau event tidak sah; sertakan event yang dikenali",
            "Empty payload or unknown event; include a valid event",
            {"applied": False, "reason": "NO_STATUS_ATTR", "event": event}))
    # TC-WH-04: delivery_timestamp harus segar (<= 6 menit). event.timestamp
    # boleh lebih tua (retry/replay) selama delivery masih segar.
    delivery = body.get("delivery_timestamp")
    if delivery is not None:
        delivery_dt = parse_ts(delivery)
        if not delivery_dt:
            return JSONResponse(status_code=422, content=_err_env(
                422, "delivery_timestamp tidak valid", "Invalid delivery_timestamp",
                {"applied": False, "reason": "INVALID_DELIVERY_TIMESTAMP",
                 "code": "INVALID_DELIVERY_TIMESTAMP"}))
        age = (datetime.now(timezone.utc) - delivery_dt).total_seconds()
        if age > 6 * 60:
            return JSONResponse(status_code=409, content=_err_env(
                409, "delivery_timestamp kedaluwarsa (> 6 menit)", "Stale delivery_timestamp",
                {"applied": False, "reason": "STALE_DELIVERY", "code": "STALE_DELIVERY",
                 "age_seconds": int(age)}))
    # idempotence: event_id sudah pernah diproses -> jangan mutasi ulang (cegah dobel potong)
    c = conn()
    dup = c.execute("SELECT effect FROM webhook_events WHERE event_id=?", (event_id,)).fetchone()
    if dup:
        c.close()
        total = q1("SELECT COUNT(*) c FROM webhook_events")["c"]
        return env({"applied": False, "event": event, "event_id": event_id,
                    "note": "event_id sudah diproses (idempotent)",
                    "effect": json.loads(dup["effect"]) if dup["effect"] else None,
                    "total_events": total})

    ts = (body.get("timestamp") or body.get("event_timestamp")
          or data.get("updated_at") or data.get("event_timestamp")
          or data.get("timestamp") or data.get("occurred_at"))
    if event in ("stock.updated", "inventory.updated"):
        effect = apply_stock_update(data)
    elif event in ("order.status_changed", "order.status_updated", "order.updated"):
        effect = apply_order_status(data, event_timestamp=ts)
    else:
        effect = {"applied": False, "note": f"event {event!r} diterima (ping/unknown) — tanpa mutasi DB"}

    # audit (selalu dicatat — termasuk event yang gagal validasi)
    cur = c.execute("INSERT INTO webhook_events (event_id, event, payload, applied, effect) "
                    "VALUES (?,?,?,?,?)",
                    (event_id, event, json.dumps(body, ensure_ascii=False),
                     1 if effect.get("applied") else 0, json.dumps(effect, ensure_ascii=False)))
    total = cur.execute("SELECT COUNT(*) c FROM webhook_events").fetchone()["c"]
    c.commit()
    c.close()

    # L3: push outbound bila ada mutasi yang benar-benar diterapkan
    push = _enqueue_push(event_id, event, data, event_timestamp=ts,
                         previous_status=effect.get("previous_status")) if effect.get("applied") else None

    reason = effect.get("reason")
    if reason == "quota_manual_disabled":
        return JSONResponse(status_code=422, content=_err_env(422, "Kuota manual bundle dinonaktifkan; pakai BOM", "Bundle manual quota disabled; use BOM", effect))
    if reason in ("UNKNOWN_ENUM", "invalid_status"):
        return JSONResponse(status_code=422, content=_err_env(422, "Status di luar whitelist enum", "Status outside whitelist", effect))
    if reason == "out_of_order":
        return JSONResponse(status_code=409, content=_err_env(409, "Event out-of-order (lebih tua)", "Out-of-order event", effect))
    if reason == "status_regression":
        return JSONResponse(status_code=409, content=_err_env(409, "Status regresi (mundur dari alur)", "Status regression", effect))
    if reason == "not_found":
        return JSONResponse(status_code=404, content=_err_env(40401, "Order tidak ditemukan", "Order not found", effect))

    return env({"applied": bool(effect.get("applied")), "event": event, "event_id": event_id,
                "effect": effect, "total_events": total, "push": push})


WEBHOOK_GUARD_REASONS = ("out_of_order", "status_regression", "STALE_DELIVERY",
                         "duplicate", "duplicate_event", "quota_manual_disabled")


def _webhook_event_summary(row):
    """Metadata event non-sensitif; payload mentah tidak pernah dikembalikan."""
    try:
        effect = json.loads(row["effect"] or "{}")
    except (TypeError, ValueError):
        effect = {}
    if not isinstance(effect, dict):
        effect = {}
    applied = bool(row["applied"])
    raw_reason = str(effect.get("reason") or "").strip()
    note = str(effect.get("note") or "").lower()
    reason = raw_reason or None
    if applied:
        status = "applied"
        reason = None
    elif reason in WEBHOOK_GUARD_REASONS:
        status = "guard_rejected"
    elif not reason and ("idempotent" in note or "sudah diproses" in note):
        status = "guard_rejected"
        reason = "duplicate"
    elif reason:
        status = "defect"
    else:
        status = "unclassified_failed"
        reason = "unclassified"
    received = row["received_at"] or ""
    return {
        "id": row["id"],
        "event_id": row["event_id"],
        "event": row["event"],
        "timestamp": received,
        "created_at": received,
        "applied": applied,
        "status": status,
        "reason": reason,
    }


@app.get("/api/webhooks/wms/telemetry")
async def webhook_wms_telemetry(limit: int = 100, actor=Depends(require_role())):
    """Sumber entries[] + daily_series[] persisten untuk Webstore (read-only).

    Klasifikasi eksplisit:
      - applied_events: applied=1
      - guard_rejected_events: penolakan proteksi sah (out_of_order,
        status_regression, STALE_DELIVERY, duplicate, quota_manual_disabled)
      - defect_events: applied=0 dengan reason terstruktur di luar guard
      - unclassified_failed_events: applied=0 tanpa reason yang dapat
        diklasifikasikan
    Total n_i = applied + defect + guard_rejected + unclassified_failed.
    """
    limit = max(1, min(int(limit or 100), 500))
    rows = q("SELECT id, event_id, event, applied, effect, received_at "
             "FROM webhook_events ORDER BY id DESC")
    summaries = [_webhook_event_summary(r) for r in rows]
    daily = {}
    totals = {"applied": 0, "defect": 0, "guard": 0, "unclassified": 0}
    for item in summaries:
        status = item["status"]
        if status == "applied":
            totals["applied"] += 1
        elif status == "guard_rejected":
            totals["guard"] += 1
        elif status == "defect":
            totals["defect"] += 1
        else:
            totals["unclassified"] += 1
        date = (item["created_at"] or "")[:10] or "unknown"
        bucket = daily.setdefault(date, {
            "date": date, "total_events": 0, "applied_events": 0,
            "defect_events": 0, "guard_rejected_events": 0,
            "unclassified_failed_events": 0,
        })
        bucket["total_events"] += 1
        key = {"applied": "applied_events", "defect": "defect_events",
               "guard_rejected": "guard_rejected_events",
               "unclassified_failed": "unclassified_failed_events"}[status]
        bucket[key] += 1
    daily_series = [daily[k] for k in sorted(daily)]
    entries = summaries[:limit]
    return env({
        "entries": entries,
        "daily_series": daily_series,
        "metadata": {
            "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source": "erp_persistent_webhook_events",
            "timezone": "UTC",
            "entries_limit": limit,
            "entries_count": len(entries),
            "entries_total": len(summaries),
            "total_unfiltered_events": len(summaries),
            "applied_events": totals["applied"],
            "defect_events": totals["defect"],
            "guard_rejected_events": totals["guard"],
            "excluded_guard_events": totals["guard"],
            "unclassified_failed_events": totals["unclassified"],
            "definitions": {
                "defect_events": "applied=0 dengan reason terstruktur di luar daftar guard_reasons",
                "guard_rejected_events": "applied=0 dengan reason proteksi sah; tidak dihitung sebagai defect",
                "guard_reasons": list(WEBHOOK_GUARD_REASONS),
                "unclassified_failed_events": "applied=0 tanpa reason yang dapat diklasifikasikan",
                "duplicate": "event_id yang sudah diproses (idempotent) atau reason duplicate/duplicate_event",
            },
        },
    })


@app.get("/api/webhooks/wms")
async def webhook_wms_get(limit: int = 50):
    rows = q("SELECT id, event_id, event, applied, effect, received_at FROM webhook_events "
             "ORDER BY id DESC LIMIT ?", (limit,))
    return env([dict(r) for r in rows])


@app.get("/api/push-outbox")
async def push_outbox_list(limit: int = 50):
    """Audit outbox push L3 (event outbound ERP -> webstore)."""
    rows = q("SELECT id, event_id, event, status, attempts, note, created_at FROM push_outbox "
             "ORDER BY id DESC LIMIT ?", (limit,))
    return env([dict(r) for r in rows])


@app.get("/api/webhooks/stock-index")
async def webhook_stock_index():
    """Agregat sku -> stok tersedia (kompak ±40 KB, untuk live lookup storefront)."""
    rows = q("SELECT pv.sku, COALESCE(SUM(vs.available),0) available "
             "FROM product_variants pv "
             "LEFT JOIN variant_stocks vs ON vs.variant_id=pv.id "
             "WHERE pv.sku IS NOT NULL AND pv.sku != '' "
             "GROUP BY pv.sku")
    data = {r["sku"]: r["available"] for r in rows}
    return env(data, {"count": len(data),
                      "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})


@app.post("/api/to-be/reconcile-orders")
async def reconcile_orders(actor=Depends(require_write())):
    """Penyapu order terbuka + jejak order mandek (C-07).

    Dua pekerjaan, satu panggilan:
      1) isi `sent_at` untuk order `sent`/`completed` yang masih kosong;
      2) catat SETIAP order terbuka yang mandek > SLA (`SLA_DAYS`) ke tabel
         `order_exceptions` — ref, status, umur, alasan. Sebelum ini order
         terbuka bisa berhenti berhari-hari TANPA jejak apa pun di sistem
         (75 order, 72 di antaranya > 2 hari, tertua 46 hari pada pass 22).
    Exception bersifat idempoten: `first_seen` dipertahankan, `last_seen`
    diperbarui, dan baris yang sudah tidak mandek dibersihkan tiap kali sapu.
    """
    # Sprint 3 (Auto-Process): reconcile juga menyapu order `paid` dengan
    # processor yang sama, termasuk saat worker auto-process dimatikan.
    # Panggilan kedua tidak mengubah apa pun.
    auto_processed = len(process_pending_paid(limit=500))
    c = conn()
    cur = c.cursor()
    now = datetime.now(timezone.utc)
    stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")

    filled = cur.execute(
        "UPDATE orders SET sent_at = COALESCE(NULLIF(sent_at,''), updated_at) "
        "WHERE status IN ('sent','completed') AND (sent_at IS NULL OR sent_at='')").rowcount

    rows = cur.execute(
        "SELECT reference_no, status, order_at, sent_at FROM orders "
        f"WHERE (status IN ({','.join('?' * len(OPEN_STATUSES))}) "
        "OR status='sent') "
        "AND (status='sent' OR sent_at IS NULL OR sent_at='')", OPEN_STATUSES).fetchall()

    marked = 0
    for r in rows:
        # STALLED_SENT_OVER_SLA diukur dari sent_at; order pra-sent belum punya
        # sent_at sehingga tetap memakai order_at.
        basis = r["sent_at"] if r["status"] == "sent" and r["sent_at"] else r["order_at"]
        age = _age_days(basis, now)
        if age is None or age <= SLA_DAYS:
            continue
        # Order yang sudah `sent` punya sent_at; yang tertunda adalah waktu
        # sejak pengiriman. Order pra-sent tidak punya sent_at sehingga memakai
        # kode alasan yang berbeda agar kedua kondisi tidak tercampur.
        reason = REASON_STALLED_SENT if r["status"] == "sent" else REASON_STALLED
        cur.execute(
            "INSERT INTO order_exceptions (reference_no, status, order_at, age_days, reason, first_seen, last_seen) "
            "VALUES (?,?,?,?,?,?,?) ON CONFLICT(reference_no) DO UPDATE SET "
            "status=excluded.status, order_at=excluded.order_at, age_days=excluded.age_days, "
            "reason=excluded.reason, last_seen=excluded.last_seen",
            (r["reference_no"], r["status"], r["order_at"], round(age, 1), reason, stamp, stamp))
        marked += 1

    cur.execute("DELETE FROM order_exceptions WHERE last_seen <> ?", (stamp,))
    open_exc = cur.execute("SELECT COUNT(*) c FROM order_exceptions").fetchone()["c"]
    c.commit()
    c.close()
    return env({"applied": True, "sent_at_filled": filled, "open_without_sent_at": len(rows),
                "stalled_marked": marked, "exceptions_open": open_exc,
                "auto_processed": auto_processed,
                "sla_days": SLA_DAYS, "generated_at": stamp})


@app.post("/api/to-be/track-sync")
async def track_sync(body: dict = None, _=Depends(require_write())):
    """Simulasi integrasi 3PL (TO-BE): order terbuka mandek > SLA (tanpa sent_at) dipandang
    sudah dikirim kurir, direkonsiliasi -> 'sent' + resi SIM3PL + audit shipment_simulations.

    Narasi DMAIC: AS-IS tanpa 3PL tracking membuat order nyangkut di packed;
    TO-BE menarik tracking 3PL -> status maju dan sent_at terisi. Sent_at = waktu
    rekonsiliasi (bukan tanggal kirim nyata), ditandai resi SIM3PL + tabel audit.
    """
    body = body if isinstance(body, dict) else {}
    now = datetime.now(timezone.utc)
    stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    update_list = body.get("updates")
    if update_list is None and ("order_ref" in body or "awb" in body or "status" in body):
        update_list = [body]
    if isinstance(update_list, list):
        return _track_sync_updates(update_list, stamp)

    # Mode lama (tanpa `updates`): sapu order terbuka mandek > SLA menjadi `sent`.
    c = conn()
    cur = c.cursor()
    rows = cur.execute(
        f"SELECT reference_no, status, order_at FROM orders "
        f"WHERE status IN ({','.join('?' * len(OPEN_STATUSES))}) "
        "AND (sent_at IS NULL OR sent_at='') ORDER BY order_at", OPEN_STATUSES).fetchall()
    resolved = []
    for r in rows:
        age = _age_days(r["order_at"], now)
        if age is None or age <= SLA_DAYS:
            continue
        tracking = f"SIM3PL-{now.strftime('%y%m%d')}-{len(resolved) + 1:04d}"
        cur.execute("UPDATE orders SET status='sent', awb=?, sent_at=?, updated_at=? WHERE reference_no=?",
                    (tracking, stamp, stamp, r["reference_no"]))
        cur.execute("INSERT INTO shipment_simulations "
                    "(reference_no, status_before, tracking_no, sent_at, created_at) "
                    "VALUES (?,?,?,?,?)", (r["reference_no"], r["status"], tracking, stamp, stamp))
        cur.execute("DELETE FROM order_exceptions WHERE reference_no=?", (r["reference_no"],))
        resolved.append({"reference_no": r["reference_no"], "status_before": r["status"],
                         "tracking_no": tracking})
    c.commit()
    remaining = cur.execute(
        f"SELECT COUNT(*) c FROM orders WHERE status IN ({','.join('?' * len(OPEN_STATUSES))}) "
        "AND (sent_at IS NULL OR sent_at='')", OPEN_STATUSES).fetchone()["c"]
    c.close()
    return env({"applied": True, "simulated_3pl": True, "resolved": len(resolved),
                "remaining_open_without_sent_at": remaining, "sla_days": SLA_DAYS,
                "orders": resolved, "generated_at": stamp,
                "note": "Simulasi TO-BE (bukan kiriman nyata); sent_at = waktu rekonsiliasi"})


TRACK_3PL_MAP = {
    "sent": "sent", "in_transit": "sent", "picked_up": "sent",
    "out_for_delivery": "sent", "delivered": "completed",
    "returned": "returned", "cancelled": "cancelled",
}
TRACK_FORWARD = ("paid", "process", "picking", "packing", "packed",
                 "ready_to_pickup", "sent", "completed")
TRACK_TERMINAL = ("completed", "cancelled", "returned")


def _shipment_exception(cur, ref, awb, raw_status, reason, stamp):
    """Catat exception + alert bila belum ada baris open yang sama persis."""
    row = cur.execute(
        "SELECT id FROM shipment_exceptions WHERE reference_no=? AND reason=? "
        "AND COALESCE(awb,'')=? AND status='open'", (ref, reason, awb or "")).fetchone()
    if row:
        return False, False
    cur.execute("INSERT INTO shipment_exceptions "
                "(reference_no, awb, raw_status, reason, status, created_at) "
                "VALUES (?,?,?,?,'open',?)", (ref, awb or None, raw_status, reason, stamp))
    cur.execute("INSERT INTO shipment_alerts (reference_no, awb, reason, status, created_at) "
                "VALUES (?,?,?,'open',?)", (ref, awb or None, reason, stamp))
    return True, True


def _track_sync_updates(updates, stamp):
    """Sinkronisasi resi 3PL versi eksplisit: {order_ref, awb, status, event_at?}."""
    c = write_conn()
    results, exc_n, alert_n, applied_n = [], 0, 0, 0
    try:
        cur = c.cursor()
        for up in updates:
            up = up if isinstance(up, dict) else {}
            ref = str(up.get("order_ref") or up.get("reference_no") or "").strip()
            awb = str(up.get("awb") or up.get("tracking_no") or "").strip()
            raw = str(up.get("status") or "").strip().lower()
            row = cur.execute("SELECT * FROM orders WHERE reference_no=?", (ref,)).fetchone()
            if not row:
                results.append({"order_ref": ref, "awb": awb, "status": raw, "http": 404,
                                "ok": False, "reason": "ORDER_NOT_FOUND", "applied": False})
                continue
            current = (row["status"] or "").lower()
            mapped = TRACK_3PL_MAP.get(raw)

            # Status asing -> exception + alert, order TIDAK berubah.
            if not mapped:
                made_exc, made_alert = _shipment_exception(
                    cur, ref, awb, raw, "UNKNOWN_3PL_STATUS", stamp)
                exc_n += int(made_exc); alert_n += int(made_alert)
                results.append({"order_ref": ref, "awb": awb, "status": raw, "http": 422,
                                "ok": False, "reason": "UNKNOWN_3PL_STATUS",
                                "exception": made_exc, "alert": made_alert,
                                "applied": False, "order_status": current})
                continue

            if not awb:
                made_exc, made_alert = _shipment_exception(
                    cur, ref, "", raw, "AWB_MISSING", stamp)
                exc_n += int(made_exc); alert_n += int(made_alert)
                results.append({"order_ref": ref, "awb": "", "status": raw, "http": 422,
                                "ok": False, "reason": "AWB_MISSING",
                                "exception": made_exc, "alert": made_alert,
                                "applied": False, "order_status": current})
                continue

            # Mismatch pasangan ref<->AWB: AWB milik order lain atau order sudah
            # terikat ke resi lain. Tidak ada order yang diubah.
            owner = cur.execute(
                "SELECT reference_no FROM orders WHERE awb=? AND reference_no<>?",
                (awb, ref)).fetchone()
            bound = (row["awb"] or "").strip()
            if owner or (bound and bound != awb):
                made_exc, made_alert = _shipment_exception(
                    cur, ref, awb, raw, "AWB_MISMATCH", stamp)
                exc_n += int(made_exc); alert_n += int(made_alert)
                results.append({"order_ref": ref, "awb": awb, "status": raw, "http": 409,
                                "ok": False, "reason": "AWB_MISMATCH",
                                "exception": made_exc, "alert": made_alert,
                                "applied": False, "order_status": current})
                continue

            # Regresi status: event lama (mis. in_transit) pada order terminal.
            if current in TRACK_TERMINAL:
                if mapped == current:
                    results.append({"order_ref": ref, "awb": awb, "status": raw, "http": 200,
                                    "ok": True, "idempotent": True, "applied": False,
                                    "order_status": current})
                    continue
                results.append({"order_ref": ref, "awb": awb, "status": raw, "http": 409,
                                "ok": False, "reason": "status_regression",
                                "code": "status_regression",
                                "applied": False, "order_status": current})
                continue
            if mapped in TRACK_FORWARD and current in TRACK_FORWARD:
                if TRACK_FORWARD.index(mapped) < TRACK_FORWARD.index(current):
                    results.append({"order_ref": ref, "awb": awb, "status": raw, "http": 409,
                                    "ok": False, "reason": "status_regression",
                                    "code": "status_regression",
                                    "applied": False, "order_status": current})
                    continue

            if mapped == current and mapped in ("sent", "completed"):
                # Idempotent: resi sama, status sama -> tidak ada mutasi/audit ganda.
                # Pengecualian: order `sent` yang belum punya AWB boleh dilengkapi
                # resinya tanpa membuat transisi/audit baru.
                if current == "sent" and not (row["awb"] or "").strip():
                    cur.execute("UPDATE orders SET awb=?, updated_at=? WHERE reference_no=?",
                                (awb, stamp, ref))
                    cur.execute("UPDATE shipment_exceptions SET status='resolved', resolved_at=? "
                                "WHERE reference_no=? AND status='open' AND reason='AWB_MISSING'",
                                (stamp, ref))
                    cur.execute("UPDATE shipment_alerts SET status='resolved', resolved_at=? "
                                "WHERE reference_no=? AND status='open' AND reason='AWB_MISSING'",
                                (stamp, ref))
                cur.execute("INSERT INTO shipment_tracking "
                            "(reference_no, awb, status, raw_status, last_event_at, updated_at) "
                            "VALUES (?,?,?,?,?,?) ON CONFLICT(reference_no) DO UPDATE SET "
                            "awb=excluded.awb, status=excluded.status, raw_status=excluded.raw_status, "
                            "last_event_at=excluded.last_event_at, updated_at=excluded.updated_at",
                            (ref, awb, mapped, raw, up.get("event_at") or stamp, stamp))
                results.append({"order_ref": ref, "awb": awb, "status": raw, "http": 200,
                                "ok": True, "idempotent": True, "applied": False,
                                "order_status": current})
                continue

            sent_at = row["sent_at"]
            if mapped in ("sent", "completed") and not sent_at:
                sent_at = stamp
            cur.execute("UPDATE orders SET status=?, awb=?, sent_at=?, status_actor='SYSTEM', "
                        "updated_at=? WHERE reference_no=?",
                        (mapped, awb, sent_at, stamp, ref))
            cur.execute("INSERT INTO shipment_simulations "
                        "(reference_no, status_before, tracking_no, sent_at, created_at) "
                        "VALUES (?,?,?,?,?)", (ref, current, awb, sent_at or stamp, stamp))
            cur.execute("INSERT INTO shipment_tracking "
                        "(reference_no, awb, status, raw_status, last_event_at, delivered_at, updated_at) "
                        "VALUES (?,?,?,?,?,?,?) ON CONFLICT(reference_no) DO UPDATE SET "
                        "awb=excluded.awb, status=excluded.status, raw_status=excluded.raw_status, "
                        "last_event_at=excluded.last_event_at, "
                        "delivered_at=COALESCE(shipment_tracking.delivered_at, excluded.delivered_at), "
                        "updated_at=excluded.updated_at",
                        (ref, awb, mapped, raw, up.get("event_at") or stamp,
                         stamp if mapped == "completed" else None, stamp))
            cur.execute("INSERT INTO audit_log "
                        "(entity, entity_id, action, actor, from_status, to_status, detail, created_at) "
                        "VALUES ('order', ?, 'track_sync', 'SYSTEM', ?, ?, ?, ?)",
                        (ref, current, mapped,
                         json.dumps({"raw_status": raw, "awb": awb}), stamp))
            if mapped == "completed":
                cur.execute("UPDATE shipment_exceptions SET status='resolved', resolved_at=? "
                            "WHERE reference_no=? AND status='open' AND reason='AWB_MISSING'",
                            (stamp, ref))
                cur.execute("UPDATE shipment_alerts SET status='resolved', resolved_at=? "
                            "WHERE reference_no=? AND status='open' AND reason='AWB_MISSING'",
                            (stamp, ref))
                cur.execute("DELETE FROM order_exceptions WHERE reference_no=?", (ref,))
            applied_n += 1
            results.append({"order_ref": ref, "awb": awb, "status": raw, "http": 200,
                            "ok": True, "idempotent": False, "applied": True,
                            "from": current, "to": mapped, "order_status": mapped})
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()

    payload = {"applied": applied_n > 0, "mode": "updates", "processed": len(results),
               "applied_count": applied_n, "exceptions_created": exc_n,
               "alerts_created": alert_n, "results": results, "generated_at": stamp}
    if len(results) == 1 and results[0]["http"] >= 400:
        r0 = results[0]
        return JSONResponse(status_code=r0["http"], content={
            "code": r0["http"],
            "msg": {"id": r0.get("reason", "Track sync ditolak"),
                    "en": r0.get("reason", "Track sync rejected")},
            "data": payload})
    return env(payload)


@app.get("/api/to-be/shipment-exceptions")
def shipment_exceptions_list(limit: int = 100, ref: str = ""):
    """Exception & alert sinkronisasi 3PL (status asing, AWB hilang/mismatch)."""
    limit = max(1, min(limit, 500))
    args, where = [], ""
    if ref:
        where = " WHERE reference_no=?"
        args.append(ref)
    exc = [dict(r) for r in q(
        "SELECT id, reference_no, awb, raw_status, reason, status, created_at, resolved_at "
        f"FROM shipment_exceptions{where} ORDER BY id DESC LIMIT ?", (*args, limit))]
    alerts = [dict(r) for r in q(
        "SELECT id, reference_no, awb, reason, status, created_at, resolved_at "
        f"FROM shipment_alerts{where} ORDER BY id DESC LIMIT ?", (*args, limit))]
    tracking = [dict(r) for r in q(
        "SELECT reference_no, awb, status, raw_status, last_event_at, delivered_at, updated_at "
        f"FROM shipment_tracking{where} ORDER BY updated_at DESC LIMIT ?", (*args, limit))]
    return env({"exceptions": exc, "alerts": alerts, "tracking": tracking},
               {"exceptions": len(exc), "alerts": len(alerts)})


@app.get("/api/to-be/order-exceptions")
def order_exceptions_list(limit: int = 50):
    """Daftar order terbuka yang mandek (jejak C-07). Read-only."""
    limit = max(1, min(limit, 500))
    now = datetime.now(timezone.utc)
    try:
        rows = q("SELECT e.reference_no, e.status, e.order_at, e.age_days, e.reason, "
                 "e.first_seen, e.last_seen, o.sent_at AS live_sent_at, "
                 "o.order_at AS live_order_at FROM order_exceptions e "
                 "LEFT JOIN orders o ON o.reference_no = e.reference_no "
                 "ORDER BY e.age_days DESC LIMIT ?", (limit,))
    except Exception:
        rows = []
    # Umur dihitung ulang saat dibaca supaya tidak membeku pada tanggal
    # rekonsiliasi terakhir. STALLED_SENT_OVER_SLA memakai sent_at; pra-sent
    # memakai order_at.
    out = []
    for r in rows:
        rr = dict(r)
        basis_reason = rr.get("reason")
        sent_at = rr.pop("live_sent_at", None)
        live_order_at = rr.pop("live_order_at", None)
        basis = sent_at if basis_reason == REASON_STALLED_SENT and sent_at else (
            live_order_at or rr.get("order_at"))
        age = _age_days(basis, now)
        if age is not None:
            rr["age_days"] = round(age, 1)
        rr["age_basis"] = "sent_at" if basis_reason == REASON_STALLED_SENT and sent_at else "order_at"
        out.append(rr)
    out.sort(key=lambda x: float(x.get("age_days") or 0), reverse=True)
    return env(out, {"count": len(out), "sla_days": SLA_DAYS,
                     "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ")})


# ============================ Webhook untuk storefront ============================

@app.get("/api/webhooks/catalog")
async def webhook_catalog(page: int = 1, length: int = 250):
    """Master-data product untuk ditampilkan di storefront (GET -> data katalog)."""
    page = max(1, page)
    length = max(1, min(length, 500))
    count = q1("SELECT COUNT(*) c FROM product_variants")["c"]
    rows = q("SELECT id, product_group_id, name, sku, sku_code, alias, sell_price, "
             "purchase_price, is_bundle FROM product_variants ORDER BY id LIMIT ? OFFSET ?",
             (length, (page - 1) * length))
    data = []
    for r in rows:
        v = dict(r)
        v["is_bundle"] = bool(v["is_bundle"])
        v["components"] = [dict(c) for c in q(
            "SELECT vc.product_id, COALESCE(pv.sku, vc.component_sku) AS component_sku, vc.multiplier_qty "
            "FROM variant_components vc LEFT JOIN product_variants pv ON pv.id = vc.product_id "
            "WHERE vc.variant_id=?",
            (v["id"],))]
        v["images"] = [im["url"] for im in q(
            "SELECT url FROM variant_images WHERE variant_id=? LIMIT 1", (v["id"],))]
        v["stock_available"] = q1(
            "SELECT COALESCE(SUM(available),0) s FROM variant_stocks WHERE variant_id=?", (v["id"],))["s"]
        data.append(v)
    return env(data, pagemeta(page, length, count))


def _resolve_check_deduct_stock(cur, items):
    """Atomik: resolve item -> kebutuhan stok (ekspansi BOM), cek, lalu potong.

    Semua via cursor `cur`; commit/rollback oleh pemanggil. Return (ok, info).

    Perbaikan pass 34 (B-20/B-21) — dua hal yang dulu salah:

    1. Kunci resolusi adalah VARIAN (`product_id`/variant id), bukan string
       `component_sku`. Sumber Perpack menulis component_sku = SKU bundle itu
       sendiri pada 5.041/5.104 baris BOM, sehingga versi lama memotong kuota
       bundle dan TIDAK pernah memotong komponennya: stok komponen membeku,
       kapasitas BOM menyimpang dari stok nyata.
    2. Kuota AS-IS bundle TIDAK lagi dicek/dipotong. Angka jual bundle adalah
       kapasitas BOM murni; yang dipotong hanya stok komponen. Bundle tanpa BOM
       ditolak (fail closed), tidak pernah fallback ke kuota statis.
    """
    need = {}      # variant_id -> qty
    detail = []
    for it in items:
        sku = (it.get("sku") or "").strip()
        try:
            qty = int(it.get("qty"))
        except (TypeError, ValueError):
            qty = 0
        if not sku or qty <= 0:
            return False, {"error": "SKU kosong / qty invalid", "sku": sku or None}
        v = cur.execute("SELECT id, sku, is_bundle FROM product_variants WHERE sku=? OR alias=? "
                        "ORDER BY CASE WHEN sku=? THEN 0 ELSE 1 END, id LIMIT 1",
                        (sku, sku, sku)).fetchone()
        if not v:
            return False, {"error": "SKU tidak ditemukan", "sku": sku}
        bom = _canonical_bom(cur, v["id"]) if v["is_bundle"] else []
        if v["is_bundle"] and not bom:
            return False, {"error": "BOM tidak tersedia untuk bundle",
                           "sku": v["sku"], "variant_id": v["id"], "reason": "bom_missing"}
        if not v["is_bundle"]:
            need[v["id"]] = need.get(v["id"], 0) + qty
        for c in bom:
            cid = c["component_id"]
            if not cid:
                return False, {"error": "Baris BOM tanpa product_id", "sku": v["sku"]}
            if cid == v["id"]:      # komponen menunjuk dirinya sendiri: jangan dobel
                continue
            mult = int(c["multiplier_qty"] or 1)
            if mult <= 0:
                return False, {"error": "multiplier_qty BOM invalid", "sku": v["sku"]}
            need[cid] = need.get(cid, 0) + qty * mult
        detail.append({"sku": sku, "variant_id": v["id"], "qty": qty,
                       "bundle": bool(v["is_bundle"]),
                       "components": [{"component_sku": c["component_sku"],
                                       "multiplier_qty": c["multiplier_qty"]} for c in bom]})

    insufficient = []
    for vid, qty_needed in need.items():
        avail = cur.execute("SELECT COALESCE(SUM(available),0) s FROM variant_stocks "
                            "WHERE variant_id=?", (vid,)).fetchone()["s"]
        if avail < qty_needed:
            row = cur.execute("SELECT sku FROM product_variants WHERE id=?", (vid,)).fetchone()
            insufficient.append({"variant_id": vid, "sku": row["sku"] if row else None,
                                 "needed": qty_needed, "available": avail})
    if insufficient:
        return False, {"error": "Stok tidak cukup", "insufficient": insufficient}

    for vid, qty_needed in need.items():
        rows = cur.execute(
            "SELECT warehouse_id, available FROM variant_stocks "
            "WHERE variant_id=? AND available>0 ORDER BY available DESC", (vid,)).fetchall()
        remaining = qty_needed
        for r in rows:
            if remaining <= 0:
                break
            take = min(r["available"], remaining)
            cur.execute("UPDATE variant_stocks SET available=available-? "
                        "WHERE variant_id=? AND warehouse_id=?",
                        (take, vid, r["warehouse_id"]))
            remaining -= take
        if remaining > 0:   # jaga-jaga: cek & potong harus memakai angka yang sama
            raise RuntimeError(f"stok {vid} berubah saat potong (kurang {remaining})")

    deducted = {}
    for vid, q in need.items():
        row = cur.execute("SELECT sku FROM product_variants WHERE id=?", (vid,)).fetchone()
        deducted[row["sku"] if row else str(vid)] = q
    return True, {"resolved": detail, "deducted": deducted}


@app.post("/api/webhooks/purchase-order")
async def webhook_purchase_order(body: dict = None, actor=Depends(require_write())):
    """Terima PO + potong stok DALAM SATU TRANSAKSI (atomik, idempoten by reference_no)."""
    body = body if isinstance(body, dict) else {}
    ref = (body.get("reference_no") or body.get("order_ref") or body.get("ref")
           or f"ORD-WEBSTORE-PROD-{int(time.time())}")
    items = body.get("items") or []
    if isinstance(items, dict):
        items = [items]
    items = [it for it in items if isinstance(it, dict)]
    # P0 pass 22: tolak items kosong / qty < 1 / SKU kosong. Sebelum ini
    # `int(it.get('qty', 1))` mencatat qty 0 sementara `int(it.get('qty') or 1)`
    # memotong stok 1 -> order 0 unit tetap dibuat (ORD-QA8-NOAUTH-*).
    if not items:
        return JSONResponse(status_code=422, content={
            "code": 422,
            "msg": {"id": "items wajib diisi minimal 1 baris", "en": "items must not be empty"},
            "data": {"applied": False, "reason": "items_empty"}})
    bad = []
    for it in items:
        sku_ = str(it.get("sku") or "").strip()
        try:
            q_ = int(it.get("qty"))
        except (TypeError, ValueError):
            q_ = 0
        if not sku_ or q_ < 1:
            bad.append({"sku": sku_ or None, "qty": it.get("qty")})
    if bad:
        return JSONResponse(status_code=422, content={
            "code": 422,
            "msg": {"id": "qty harus bilangan bulat >= 1 dan SKU wajib",
                    "en": "qty must be an integer >= 1 and SKU is required"},
            "data": {"applied": False, "reason": "invalid_qty", "invalid": bad[:10]}})
    product_summary = ", ".join(f"{int(it['qty'])} {it.get('sku', '')}" for it in items)
    qty = sum(int(it["qty"]) for it in items)
    amount = body.get("amount")
    if amount is None:
        amount = sum(int(it["qty"]) * (int(it.get("price") or it.get("sell_price") or 0))
                     for it in items)
    status = body.get("status") or "paid"
    chan_name = body.get("channel") or "WEBSTORE"

    c = write_conn()
    cur = c.cursor()
    stamp = now_iso()
    try:
        chan_id = body.get("channel_id")
        if chan_id is None:
            ch = cur.execute("SELECT id FROM channels WHERE name=?", (chan_name,)).fetchone()
            chan_id = ch["id"] if ch else 13

        # idempotence (retry reference_no sama -> kembalikan order lama, tanpa potong ulang)
        exist = cur.execute("SELECT id, status FROM orders WHERE reference_no=?", (ref,)).fetchone()
        if exist:
            c.close()
            return env({"applied": False, "note": f"reference_no {ref} sudah ada (idempotent)",
                        "order_id": exist["id"], "status": exist["status"]})

        ok, info = _resolve_check_deduct_stock(cur, items)
        if not ok:
            c.rollback()
            c.close()
            return JSONResponse(status_code=409, content={
                "code": 409,
                "msg": {"id": info.get("error", "Stok tidak cukup"),
                        "en": info.get("error", "Insufficient stock")},
                "data": info})

        shipping_fee = int(body.get("shipping_fee") or 0)
        courier = body.get("courier") or None
        paid_at = stamp if status == "paid" else None
        cur.execute(
            "INSERT INTO orders (reference_no, order_at, created_at, channel_name, channel_id, "
            "customer_name, customer_phone, customer_email, qty, amount, shipping_fee, courier, product_summary, status, "
            "is_cod, is_fake_order, updated_at, paid_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?)",
            (ref, stamp, stamp, chan_name, chan_id, body.get("customer_name") or "", body.get("customer_phone") or "",
             body.get("customer_email") or "", qty, int(amount or 0), shipping_fee, courier, product_summary, status,
             stamp, paid_at))
        oid = cur.lastrowid
        for it in items:
            cur.execute(
                "INSERT INTO order_items (order_id, order_ref, sku, qty, price, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (oid, ref, str(it.get("sku") or "").strip(), int(it["qty"]),
                 int(it.get("price") or it.get("sell_price") or 0), stamp))
        cur.execute("INSERT INTO webhook_events (event_id, event, payload, applied, effect) VALUES (?,?,?,?,?)",
                    (body.get("event_id") or f"evt-po-{int(time.time() * 1000)}", "purchase-order.created",
                     json.dumps(body, ensure_ascii=False), 1,
                     json.dumps({"order_id": oid, "reference_no": ref, "status": status, "stock": info})))
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()
    return env({"applied": True, "order_id": oid, "reference_no": ref, "status": status,
                "qty": qty, "amount": int(amount or 0), "product_summary": product_summary,
                "stock_deducted": info})


# ============================ TO-BE — BOM virtual kitting ============================


def _stock_by_variant(cur):
    """Satu sumber angka stok: SUM(variant_stocks.available) per varian (by id)."""
    return {r["variant_id"]: r["s"] for r in cur.execute(
        "SELECT variant_id, COALESCE(SUM(available),0) s FROM variant_stocks GROUP BY variant_id")}


def _canonical_bom(cur, variant_id):
    """BOM kanonik sebuah varian: resolusi lewat `product_id` -> product_variants.id.

    Sumber Perpack menulis `component_sku` = SKU bundle itu sendiri pada 5.041 dari
    5.104 baris BOM (B-20/B-21). Resolusi berbasis string karena itu memotong varian
    yang salah dan membuat label komponen di etalase menunjuk SKU bundle, bukan
    komponen. `product_id` selalu benar, jadi ia yang dipakai sebagai kunci.
    """
    rows = cur.execute(
        "SELECT vc.product_id, vc.component_sku, vc.multiplier_qty, pv.sku AS canonical_sku "
        "FROM variant_components vc LEFT JOIN product_variants pv ON pv.id = vc.product_id "
        "WHERE vc.variant_id=?", (variant_id,)).fetchall()
    return [{"component_id": r["product_id"],
             "component_sku": r["canonical_sku"] or r["component_sku"],
             "component_sku_stored": r["component_sku"],
             "multiplier_qty": int(r["multiplier_qty"] or 1)} for r in rows]


def _bundle_capacity(stocks, bom):
    """Kapasitas rakitan = min(floor(stok komponen / multiplier))."""
    cap = None
    for c in bom:
        units = stocks.get(c["component_id"], 0) // (c["multiplier_qty"] or 1)
        cap = units if cap is None else min(cap, units)
    return cap


def _load_bundle_bom():
    """Bulk-load stok + komponen bundle dalam 3 query (bukan per-bundle)."""
    c = conn()
    cur = c.cursor()
    stocks = _stock_by_variant(cur)
    comps = {}
    for r in cur.execute(
            "SELECT vc.variant_id, vc.product_id, vc.component_sku, vc.multiplier_qty, "
            "pv.sku AS canonical_sku FROM variant_components vc "
            "LEFT JOIN product_variants pv ON pv.id = vc.product_id"):
        comps.setdefault(r["variant_id"], []).append({
            "component_id": r["product_id"],
            "component_sku": r["canonical_sku"] or r["component_sku"],
            "component_sku_stored": r["component_sku"],
            "component_found": r["canonical_sku"] is not None,
            "multiplier_qty": int(r["multiplier_qty"] or 1)})
    bundles = [(r["id"], r["sku"]) for r in cur.execute(
        "SELECT id, sku FROM product_variants WHERE is_bundle=1")]
    c.close()
    return stocks, comps, bundles


def _bom_webstore_freshness():
    """Status freshness Webstore bersifat aditif.

    ERP hanya menarik `/api/catalog/freshness` bila URL Webstore dikonfigurasi
    lewat env. Tanpa env, angka TTL tetap ditampilkan sebagai rujukan jujur,
    bukan dikarang seolah-olah sudah terverifikasi dari ERP.
    """
    base = (os.getenv("OSR_WEBSTORE_URL") or os.getenv("WEBSTORE_URL") or "").strip().rstrip("/")
    info = {
        "configured": bool(base),
        "source": "webstore" if base else "not_configured",
        "reference_endpoint": "/api/catalog/freshness",
        "overlay_ttl_seconds": 30,
        "catalog_ttl_seconds": 120,
        "fetched": False,
        "fetched_at": None,
        "catalog_fresh": None,
        "stock_overlay_fresh": None,
        "note": ("Dirujuk dari /api/catalog/freshness Webstore; ERP belum menarik data live."
                 if not base else "Menarik /api/catalog/freshness Webstore."),
    }
    if not base:
        return info
    try:
        r = httpx.get(f"{base}/api/catalog/freshness", timeout=1.5, follow_redirects=True)
        if r.status_code == 200:
            raw = r.json() if r.content else {}
            j = raw if isinstance(raw, dict) else {}
            cat_val = j.get("catalog")
            ov_val = j.get("stock_overlay")
            cat = cat_val if isinstance(cat_val, dict) else {}
            ov = ov_val if isinstance(ov_val, dict) else {}
            info.update({
                "fetched": True,
                "fetched_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "catalog_fresh": cat.get("fresh"),
                "stock_overlay_fresh": ov.get("fresh"),
                "catalog_ttl_seconds": cat.get("ttl_seconds", info["catalog_ttl_seconds"]),
                "overlay_ttl_seconds": ov.get("ttl_seconds", info["overlay_ttl_seconds"]),
                "note": "Freshness Webstore berhasil ditarik ERP.",
            })
        else:
            info["note"] = f"Webstore freshness HTTP {r.status_code}; memakai rujukan endpoint."
    except Exception:
        info["note"] = "Webstore freshness belum bisa ditarik; memakai rujukan endpoint."
    return info


@app.get("/api/to-be/bundle-stock")
def to_be_bundle_stock(sku: str = None, limit: int = 200):
    """TO-BE: kapasitas rakitan dari BOM vs kuota AS-IS, dengan dua jaminan pass 34.

    B-21 — satu jalur baca: stok komponen diambil dari tabel & agregasi yang SAMA
    dengan /api/webhooks/stock-index (variant_stocks, SUM per varian), dan SKU
    komponen dilaporkan kanonik dari product_variants.sku (bukan string BOM warisan).

    TO-BE — kuota statis tidak lagi menjadi angka jual. `sellable` = kapasitas
    BOM murni (min stok komponen / multiplier); kuota AS-IS hanya diagnostik.
    Bundle tanpa baris BOM = 0 (fail closed), bukan fallback ke kuota statis.
    """
    stocks, comps, bundles = _load_bundle_bom()
    out = []
    self_ref_count = 0
    dangling_component_count = 0
    dangling_product_ids = set()
    for bid, bsku in bundles:
        bom = comps.get(bid, [])
        as_is = stocks.get(bid, 0)
        cap = _bundle_capacity(stocks, bom)
        if cap is None:            # bundle tanpa BOM: fail closed
            cap = 0
        detail = []
        for c in bom:
            self_ref = c["component_id"] == bid or c["component_sku"] == bsku
            dangling = not c["component_found"]
            self_ref_count += int(self_ref)
            dangling_component_count += int(dangling)
            if dangling:
                dangling_product_ids.add(c["component_id"])
            detail.append({"component_id": c["component_id"],
                           "component_sku": c["component_sku"],
                           "multiplier": c["multiplier_qty"],
                           "stock": stocks.get(c["component_id"], 0),
                           "sku_mismatch": c["component_sku"] != c["component_sku_stored"],
                           "self_reference": self_ref,
                           "dangling_component": dangling})
        out.append({"sku": bsku, "is_bundle": True,
                    "stock_as_is": as_is, "stock_to_be": cap,
                    "sellable": cap,
                    "phantom": as_is - cap,
                    "quota_manual_enabled": False,
                    "bom_rows": len(bom), "components": detail})
    out.sort(key=lambda x: abs(x["phantom"]), reverse=True)
    if sku:
        hit = next((b for b in out if b["sku"] == sku), None)
        return env(hit if hit else {"sku": sku, "note": "bukan bundle / tidak ditemukan"})
    oversell = sum(1 for b in out if b["phantom"] > 0)      # kuota > kapasitas komponen
    understate = sum(1 for b in out if b["phantom"] < 0)    # kuota < kapasitas (rugi penjualan)
    matched = sum(1 for b in out if b["phantom"] == 0)
    mismatch_rows = sum(1 for b in out for c in b["components"] if c["sku_mismatch"])
    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    total_bom_rows = int((q1("SELECT COUNT(*) AS c FROM variant_components") or {}).get("c") or 0)
    neg_row = q1("SELECT COUNT(*) AS c FROM (SELECT variant_id FROM variant_stocks "
                 "GROUP BY variant_id HAVING SUM(available) < 0)")
    negative_stock_variants = int((neg_row or {}).get("c") or 0)
    dangling_pids = sorted(dangling_product_ids)
    try:
        quota_row = q1("SELECT COUNT(*) AS c FROM audit_log WHERE action='quota_manual_rejected' "
                       "AND detail LIKE '%QUOTA_MANUAL_DISABLED%'")
        quota_manual_disabled_422 = int((quota_row or {}).get("c") or 0)
    except Exception:
        quota_manual_disabled_422 = 0
    zero_sellable = sum(1 for b in out if b["sellable"] <= 0)
    return env({
        "summary": {"total_bundles": len(out), "oversell": oversell,
                    "understate": understate, "matched": matched,
                    "bom_sku_mismatch_rows": mismatch_rows,
                    "self_ref_count": self_ref_count,
                    "dangling_component_count": dangling_component_count,
                    "dangling_component_product_ids": dangling_pids,
                    "zero_sellable": zero_sellable,
                    "total_bom_rows": total_bom_rows,
                    "negative_stock_variants": negative_stock_variants,
                    "quota_manual_disabled_422": quota_manual_disabled_422 if quota_manual_disabled_422 > 0 else None,
                    "quota_manual_disabled_source": ("erp_audit_log" if quota_manual_disabled_422 > 0
                                                     else "webstore_audit_log_not_synced")},
        "generated_at": generated_at,
        "total_bom_rows": total_bom_rows,
        "negative_stock_variants": negative_stock_variants,
        "dangling_component_product_ids": dangling_pids,
        "quota_manual_disabled_422": quota_manual_disabled_422 if quota_manual_disabled_422 > 0 else None,
        "quota_manual_disabled_source": ("erp_audit_log" if quota_manual_disabled_422 > 0
                                         else "webstore_audit_log_not_synced"),
        "freshness": _bom_webstore_freshness(),
        "kpi_meta": {
            "generated_at": generated_at,
            "frequency": "live per request; UI memuat ulang saat #/beranda dibuka",
            "overlay_ttl_seconds": 30,
            "catalog_ttl_seconds": 120,
            "stock_display_crosscheck": {
                "measured": False,
                "status": "Belum terukur otomatis di ERP",
                "formula": "stockDisplay == stock_to_be == sellable",
                "target_pct": 100,
            },
            "zero_sellable_is_overlap": True,
            "zero_sellable_note": "Tidak dapat dijual adalah irisan dari tiga kategori utama matched + oversell + understate.",
        },
        "bundles": out[:limit],
    })


@app.post("/api/to-be/bom-repair")
async def bom_repair(apply: int = 0, actor=Depends(require_write())):
    """Rapikan `variant_components.component_sku` dari `product_id` (B-20/B-21).

    Dry-run secara default (`apply=0`); `apply=1` menulis. Idempoten: baris yang
    sudah kanonik tidak disentuh, jadi aman dijalankan tiap deploy.
    """
    c = conn()
    cur = c.cursor()
    rows = cur.execute(
        "SELECT vc.id, vc.variant_id, vc.product_id, vc.component_sku, pv.sku AS canonical_sku "
        "FROM variant_components vc JOIN product_variants pv ON pv.id = vc.product_id "
        "WHERE COALESCE(vc.component_sku,'') != pv.sku").fetchall()
    sample = [{"variant_id": r["variant_id"], "product_id": r["product_id"],
               "stored": r["component_sku"], "canonical": r["canonical_sku"]} for r in rows[:15]]
    fixed = 0
    if apply:
        for r in rows:
            cur.execute("UPDATE variant_components SET component_sku=? WHERE id=?",
                        (r["canonical_sku"], r["id"]))
            fixed += 1
        c.commit()
    total = cur.execute("SELECT COUNT(*) c FROM variant_components").fetchone()["c"]
    c.close()
    return env({"mismatch": len(rows), "total_bom_rows": total, "fixed": fixed,
                "applied": bool(apply), "sample": sample,
                "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})


@app.get("/api/to-be/sales-summary")
def sales_summary():
    """KPI outbound/sales ala Perpack (Sales Order + Sales Product per status)."""
    rows = q("SELECT status, COUNT(*) c, COALESCE(SUM(qty),0) q FROM orders GROUP BY status")
    by = {r["status"]: {"order": r["c"], "qty": r["q"]} for r in rows}
    BUCKETS = {
        "on_process": ("paid", "process", "processing"),
        "on_picking": ("pick", "picking"),
        "on_packing": ("packing", "pack"),
        "packed": ("packed",),
    }
    def agg(field):
        return {k: sum(by.get(s, {}).get(field, 0) for s in grp) for k, grp in BUCKETS.items()}
    return env({
        "sales_order": agg("order"),
        "sales_product": agg("qty"),
        "total_orders": sum(v["order"] for v in by.values()),
        "status_counts": {k: by[k]["order"] for k in by},
    })


# ============================ Export Excel ============================

@app.get("/api/export/orders")
def export_orders():
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter
    rows = q("SELECT reference_no, order_at, deadline_at, customer_name, warehouse_name, "
             "qty, amount, channel_name, courier, status FROM orders ORDER BY id DESC")
    wb = Workbook(); ws = wb.active; ws.title = "Outbound Sales"
    headers = ["Reference No", "Tgl Order", "Deadline", "Penerima", "Lokasi", "Qty", "Total", "Sumber", "Kurir", "Status"]
    ws.append(headers)
    for r in rows:
        ws.append([r["reference_no"], (r["order_at"] or "")[:19], (r["deadline_at"] or "")[:19],
                   r["customer_name"], r["warehouse_name"], r["qty"], r["amount"],
                   r["channel_name"], r["courier"], r["status"]])
    for c in ws[1]:
        c.font = Font(bold=True)
    for i, w in enumerate([26, 20, 20, 20, 14, 8, 14, 14, 14, 12], 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    buf = io.BytesIO(); wb.save(buf)
    return Response(content=buf.getvalue(),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": "attachment; filename=outbound_sales.xlsx"})


@app.get("/api/export/products")
def export_products():
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter
    rows = q("SELECT id, name, sku, sku_code, sell_price, is_bundle FROM product_variants ORDER BY id")
    wb = Workbook(); ws = wb.active; ws.title = "Master Data Produk"
    ws.append(["ID", "Nama", "SKU", "SKU Code", "Harga Jual", "Bundle"])
    for r in rows:
        ws.append([r["id"], r["name"], r["sku"], r["sku_code"], r["sell_price"],
                   "Ya" if r["is_bundle"] else "Tidak"])
    for c in ws[1]:
        c.font = Font(bold=True)
    for i, w in enumerate([8, 40, 28, 20, 14, 10], 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    buf = io.BytesIO(); wb.save(buf)
    return Response(content=buf.getvalue(),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": "attachment; filename=master_data_product.xlsx"})


@app.get("/", response_class=HTMLResponse)
def demo_page():
    index = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "index.html")
    if not os.path.exists(index):
        return HTMLResponse("<h1>Halaman tidak ditemukan</h1>", status_code=404)
    return HTMLResponse(open(index, encoding="utf-8").read(),
                        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                                 "Pragma": "no-cache"})


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8100)