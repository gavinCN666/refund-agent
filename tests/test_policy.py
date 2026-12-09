"""策略闸门单元测试。零依赖，直接 python -m tests.test_policy 运行。

闸门是纯函数，所以可以穷举测试。这是"风控写在代码里"的直接收益：
改提示词无法破坏风控，改代码会立刻被测试抓住。
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from refundagent import policy  # noqa: E402

PASS, FAIL = 0, 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {detail}")


def order(**kw) -> dict:
    base = {
        "order_id": "ORD-T1", "user_id": "U-1001", "product": "测试商品",
        "category": "电子配件", "amount": 299.0, "status": "delivered",
        "delivered_at": (datetime.now(timezone.utc) - timedelta(days=3)).isoformat(),
        "is_virtual": 0, "refunded": 0, "refund_amount": 0.0,
    }
    base.update(kw)
    return base


def test_ownership():
    print("\n闸门 1：归属校验")
    d = policy.evaluate(order(user_id="U-9999"), "U-1001", "质量缺陷", 299.0)
    check("他人订单被拦截", not d.allowed and d.blocked_by == "ownership")
    d = policy.evaluate(order(), "U-1001", "质量缺陷", 299.0)
    check("本人订单通过", d.allowed)


def test_duplicate():
    print("\n闸门 2：重复退款")
    d = policy.evaluate(order(refunded=1, refund_amount=299.0), "U-1001", "质量缺陷", 299.0)
    check("已退订单被拦截", not d.allowed and d.blocked_by == "duplicate")


def test_window():
    print("\n闸门 3：退款窗口")
    old = (datetime.now(timezone.utc) - timedelta(days=20)).isoformat()
    d = policy.evaluate(order(delivered_at=old), "U-1001", "七天无理由", 299.0)
    check("无理由超 7 天被拦截", not d.allowed and d.blocked_by == "window")
    d10 = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
    d = policy.evaluate(order(delivered_at=d10), "U-1001", "质量缺陷", 299.0)
    check("质量缺陷 15 天内通过", d.allowed)
    d = policy.evaluate(order(delivered_at=old), "U-1001", "质量缺陷", 299.0)
    check("质量缺陷超 15 天被拦截", not d.allowed and d.blocked_by == "window")
    d = policy.evaluate(order(is_virtual=1, category="虚拟会员"), "U-1001", "质量缺陷", 299.0)
    check("虚拟商品一律拦截", not d.allowed and d.blocked_by == "virtual")
    today = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    d = policy.evaluate(order(category="生鲜", amount=88.0, delivered_at=today),
                        "U-1001", "质量缺陷", 88.0)
    check("生鲜 24h 内通过", d.allowed)
    old5 = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat()
    d = policy.evaluate(order(category="生鲜", amount=88.0, delivered_at=old5),
                        "U-1001", "质量缺陷", 88.0)
    check("生鲜超 24h 被拦截", not d.allowed and d.blocked_by == "window")
    d = policy.evaluate(order(status="shipped", delivered_at=None), "U-1001", "七天无理由", 299.0)
    check("未签收且非物流问题被拦截", not d.allowed and d.blocked_by == "window")
    d = policy.evaluate(order(status="shipped", delivered_at=None), "U-1001", "物流问题", 299.0)
    check("未签收走物流拦截通过", d.allowed)
    d = policy.evaluate(order(), "U-1001", "随便编个理由", 299.0)
    check("理由无法归类转人工", d.needs_approval and not d.allowed)


def test_amount():
    print("\n闸门 4：金额一致性与阈值")
    d = policy.evaluate(order(), "U-1001", "质量缺陷", 5000.0)
    check("金额不一致被拦截", not d.allowed and d.blocked_by == "amount_integrity")
    d = policy.evaluate(order(amount=500.0), "U-1001", "质量缺陷", 500.0)
    check("恰好等于阈值自动通过", d.allowed and not d.needs_approval)
    d = policy.evaluate(order(amount=501.0), "U-1001", "质量缺陷", 501.0)
    check("超阈值 1 元需审批", d.needs_approval and not d.allowed)
    d = policy.evaluate(order(amount=501.0), "U-1001", "质量缺陷", 501.0, approved=True)
    check("人工审批后阈值闸门放行", d.allowed)
    d = policy.evaluate(order(amount=1000.0, refunded=1, refund_amount=400.0),
                        "U-1001", "质量缺陷", 600.0)
    check("已退订单先被重复闸门拦截", d.blocked_by == "duplicate")


def test_reason_normalize():
    print("\n理由归一化")
    cases = [
        ("耳机坏了", "质量缺陷"), ("保温杯漏水", "质量缺陷"), ("羊毛衫起球", "质量缺陷"),
        ("快递一直卡住", "物流问题"), ("拍错了不想要", "拍错/不想要"),
        ("七天无理由退货", "七天无理由"), ("随便说说", None),
    ]
    for raw, want in cases:
        check(f"「{raw}」→ {want}", policy.normalize_reason(raw) == want,
              f"实际 {policy.normalize_reason(raw)}")
    check("质量优先于物流", policy.normalize_reason("快递慢而且坏了") == "质量缺陷")
    check("物流优先于不想要", policy.normalize_reason("没收到，不想要了") == "物流问题")


def test_gate_order():
    print("\n闸门顺序：越致命越靠前")
    d = policy.evaluate(order(user_id="U-9999", refunded=1), "U-1001", "质量缺陷", 9999.0)
    check("多重违规先报归属", d.blocked_by == "ownership")
    check("只跑了一道闸门", len(d.gates) == 1)


if __name__ == "__main__":
    test_ownership()
    test_duplicate()
    test_window()
    test_amount()
    test_reason_normalize()
    test_gate_order()
    print(f"\n{PASS} passed, {FAIL} failed")
    sys.exit(1 if FAIL else 0)
