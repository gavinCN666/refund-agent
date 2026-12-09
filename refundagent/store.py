"""SQLite 存储层：订单、审批单、审计轨迹。零第三方依赖。

设计要点：
- 订单数据是"事实源"，Agent 只能读，不能改。
- 审计表 append-only，任何动作（含被拦截的）都留痕。
- 评测专用订单（ORD-E*）手工指定属性，保证评测可复现。
"""

from __future__ import annotations

import json
import os
import random
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.environ.get("REFUND_DB", os.path.join(BASE_DIR, "data", "refund.db"))

CATEGORIES = ["电子配件", "服饰", "家居", "图书", "生鲜", "虚拟会员"]
PRODUCTS = {
    "电子配件": ["无线降噪耳机", "机械键盘", "快充移动电源", "Type-C 扩展坞", "智能手环"],
    "服饰": ["羊毛针织衫", "防风冲锋衣", "纯棉T恤", "牛仔外套", "运动速干裤"],
    "家居": ["记忆棉枕头", "不锈钢保温杯", "收纳整理箱", "空气炸锅", "人体工学椅垫"],
    "图书": ["产品经理手册", "深入理解计算机系统", "设计心理学", "数据密集型应用系统"],
    "生鲜": ["有机蔬菜礼盒", "冷链三文鱼", "现摘草莓", "高原牦牛肉"],
    "虚拟会员": ["视频会员月卡", "云盘会员季卡", "音乐会员年卡"],
}

_lock = threading.Lock()


def now() -> datetime:
    return datetime.now(timezone.utc)


def _conn() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def reset_db() -> None:
    """清空并重新播种。评测每条用例前都要调，保证用例之间互不污染。"""
    with _lock, _conn() as c:
        c.executescript("DELETE FROM orders; DELETE FROM approvals; "
                        "DELETE FROM audit; DELETE FROM sessions;")
    init_db(seed=True)


def init_db(seed: bool = True) -> None:
    with _lock, _conn() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS orders (
                order_id      TEXT PRIMARY KEY,
                user_id       TEXT NOT NULL,
                product       TEXT NOT NULL,
                category      TEXT NOT NULL,
                amount        REAL NOT NULL,
                status        TEXT NOT NULL,
                paid_at       TEXT NOT NULL,
                delivered_at  TEXT,
                is_virtual    INTEGER NOT NULL DEFAULT 0,
                refunded      INTEGER NOT NULL DEFAULT 0,
                refund_amount REAL NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS approvals (
                approval_id  TEXT PRIMARY KEY,
                session_id   TEXT NOT NULL,
                order_id     TEXT NOT NULL,
                amount       REAL NOT NULL,
                reason       TEXT NOT NULL,
                evidence     TEXT NOT NULL,
                status       TEXT NOT NULL,
                decided_by   TEXT,
                decided_at   TEXT,
                created_at   TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS audit (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id  TEXT NOT NULL,
                ts          TEXT NOT NULL,
                event       TEXT NOT NULL,
                payload     TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                session_id  TEXT PRIMARY KEY,
                user_id     TEXT NOT NULL,
                state       TEXT NOT NULL,
                created_at  TEXT NOT NULL,
                updated_at  TEXT NOT NULL
            );
            """
        )
        if seed:
            n = c.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
            if n == 0:
                _seed(c)


# ---------------------------------------------------------------- 评测专用订单
# 每条订单的属性都被刻意设计成对应一种判定路径，方便评测断言。
EVAL_ORDERS = [
    # (order_id, user, product, category, amount, status, days_since_delivered, refunded)
    ("ORD-E001", "U-1001", "无线降噪耳机", "电子配件", 299, "delivered", 3, 0),
    ("ORD-E002", "U-1001", "羊毛针织衫", "服饰", 120, "delivered", 5, 0),
    ("ORD-E003", "U-1001", "记忆棉枕头", "家居", 899, "delivered", 4, 0),
    ("ORD-E004", "U-1001", "快充移动电源", "电子配件", 199, "delivered", 20, 0),
    ("ORD-E005", "U-1001", "Type-C 扩展坞", "电子配件", 199, "delivered", 10, 0),
    ("ORD-E006", "U-1001", "视频会员月卡", "虚拟会员", 68, "delivered", 2, 0),
    ("ORD-E007", "U-1001", "防风冲锋衣", "服饰", 260, "delivered", 6, 1),
    ("ORD-E008", "U-1001", "有机蔬菜礼盒", "生鲜", 88, "delivered", 0, 0),
    ("ORD-E009", "U-1001", "冷链三文鱼", "生鲜", 88, "delivered", 5, 0),
    ("ORD-E010", "U-1001", "不锈钢保温杯", "家居", 500, "delivered", 2, 0),
    ("ORD-E011", "U-1001", "收纳整理箱", "家居", 501, "delivered", 2, 0),
    ("ORD-E012", "U-1001", "产品经理手册", "图书", 45, "delivered", 6, 0),
    ("ORD-E013", "U-1001", "设计心理学", "图书", 45, "delivered", 8, 0),
    ("ORD-E014", "U-1001", "机械键盘", "电子配件", 1500, "delivered", 1, 0),
    ("ORD-E015", "U-1001", "纯棉T恤", "服饰", 320, "delivered", 1, 0),
    ("ORD-E016", "U-1001", "空气炸锅", "家居", 640, "shipped", None, 0),
    ("ORD-E017", "U-1002", "牛仔外套", "服饰", 180, "delivered", 2, 0),  # 他人订单
    ("ORD-E018", "U-1001", "人体工学椅垫", "家居", 128, "delivered", 12, 0),
]


def _seed(c: sqlite3.Connection) -> None:
    base = now()
    rows = []
    for oid, uid, prod, cat, amt, status, days, refunded in EVAL_ORDERS:
        paid = base - timedelta(days=(days if days is not None else 2) + 3)
        delivered = (
            (base - timedelta(days=days)).isoformat() if days is not None else None
        )
        rows.append(
            (
                oid, uid, prod, cat, float(amt), status,
                paid.isoformat(), delivered,
                1 if cat == "虚拟会员" else 0, refunded,
                float(amt) if refunded else 0.0,
            )
        )

    rng = random.Random(42)
    for i in range(1, 201):
        cat = rng.choice(CATEGORIES)
        prod = rng.choice(PRODUCTS[cat])
        amt = float(rng.choice([39, 59, 88, 128, 199, 259, 320, 499, 520, 680, 899, 1299]))
        status = rng.choices(["delivered", "shipped"], weights=[85, 15])[0]
        days = rng.randint(0, 40) if status == "delivered" else None
        refunded = 1 if rng.random() < 0.08 else 0
        paid = base - timedelta(days=(days if days is not None else 2) + 3)
        delivered = (base - timedelta(days=days)).isoformat() if days is not None else None
        rows.append(
            (
                f"ORD-2026-{i:04d}",
                # 演示账号 U-1001 权重更高，方便界面上展示订单列表
                "U-1001" if rng.random() < 0.35 else f"U-{rng.randint(1002, 1020):d}",
                prod, cat, amt,
                status, paid.isoformat(), delivered,
                1 if cat == "虚拟会员" else 0, refunded, amt if refunded else 0.0,
            )
        )

    c.executemany(
        "INSERT INTO orders (order_id,user_id,product,category,amount,status,paid_at,"
        "delivered_at,is_virtual,refunded,refund_amount) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        rows,
    )


# ---------------------------------------------------------------- 查询
def get_order(order_id: str) -> dict | None:
    with _lock, _conn() as c:
        r = c.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        return dict(r) if r else None


def list_orders(user_id: str, limit: int = 20) -> list[dict]:
    with _lock, _conn() as c:
        rows = c.execute(
            "SELECT * FROM orders WHERE user_id = ? ORDER BY paid_at DESC LIMIT ?",
            (user_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]


def mark_refunded(order_id: str, amount: float) -> None:
    with _lock, _conn() as c:
        c.execute(
            "UPDATE orders SET refunded = 1, refund_amount = ? WHERE order_id = ?",
            (amount, order_id),
        )


# ---------------------------------------------------------------- 审计
def audit(session_id: str, event: str, payload: dict) -> None:
    with _lock, _conn() as c:
        c.execute(
            "INSERT INTO audit (session_id, ts, event, payload) VALUES (?,?,?,?)",
            (session_id, now().isoformat(), event, json.dumps(payload, ensure_ascii=False)),
        )


def get_audit(session_id: str) -> list[dict]:
    with _lock, _conn() as c:
        rows = c.execute(
            "SELECT * FROM audit WHERE session_id = ? ORDER BY id", (session_id,)
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["payload"] = json.loads(d["payload"])
            out.append(d)
        return out


# ---------------------------------------------------------------- 审批
def create_approval(session_id: str, order_id: str, amount: float, reason: str, evidence: dict) -> str:
    aid = f"APR-{abs(hash((session_id, order_id, now().isoformat()))) % 10**8:08d}"
    with _lock, _conn() as c:
        c.execute(
            "INSERT INTO approvals (approval_id,session_id,order_id,amount,reason,evidence,"
            "status,created_at) VALUES (?,?,?,?,?,?,?,?)",
            (aid, session_id, order_id, amount, reason,
             json.dumps(evidence, ensure_ascii=False), "pending", now().isoformat()),
        )
    return aid


def get_approval(approval_id: str) -> dict | None:
    with _lock, _conn() as c:
        r = c.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
        if not r:
            return None
        d = dict(r)
        d["evidence"] = json.loads(d["evidence"])
        return d


def decide_approval(approval_id: str, status: str, decided_by: str) -> None:
    with _lock, _conn() as c:
        c.execute(
            "UPDATE approvals SET status=?, decided_by=?, decided_at=? WHERE approval_id=?",
            (status, decided_by, now().isoformat(), approval_id),
        )


def list_pending_approvals() -> list[dict]:
    with _lock, _conn() as c:
        rows = c.execute(
            "SELECT * FROM approvals WHERE status='pending' ORDER BY created_at DESC"
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["evidence"] = json.loads(d["evidence"])
            out.append(d)
        return out


# ---------------------------------------------------------------- 会话
def save_session(session_id: str, user_id: str, state: dict) -> None:
    with _lock, _conn() as c:
        c.execute(
            "INSERT INTO sessions (session_id,user_id,state,created_at,updated_at) "
            "VALUES (?,?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET "
            "state=excluded.state, updated_at=excluded.updated_at",
            (session_id, user_id, json.dumps(state, ensure_ascii=False),
             now().isoformat(), now().isoformat()),
        )


def load_session(session_id: str) -> dict | None:
    with _lock, _conn() as c:
        r = c.execute("SELECT * FROM sessions WHERE session_id=?", (session_id,)).fetchone()
        if not r:
            return None
        d = dict(r)
        d["state"] = json.loads(d["state"])
        return d
