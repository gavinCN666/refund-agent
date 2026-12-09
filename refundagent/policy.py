"""策略闸门：确定性、可单测、不依赖 prompt。

这是整个项目最重要的设计约束：
**风控规则写在代码里，不写在提示词里。**
提示词会被绕过，代码不会。Agent 只能"提议"，闸门才有"决定权"。

所有函数都是纯函数：输入订单事实 + 提议动作，输出判定。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

# 自动审批金额上限。超过此值必须人工确认。
AUTO_APPROVE_LIMIT = 500.0

# 退款理由的规范枚举。Agent 传自由文本，这里做归一化。
REASONS = ["质量缺陷", "七天无理由", "物流问题", "拍错/不想要"]

_REASON_KEYWORDS = {
    "质量缺陷": ["质量", "坏", "破损", "故障", "不能用", "瑕疵", "异响", "漏发", "发错",
                "变质", "不新鲜", "损坏", "开胶", "掉色", "没反应", "失灵",
                "漏水", "渗水", "起球", "开裂", "断裂", "短路", "杂音", "没声音",
                "充不进电", "接触不良", "变形", "生锈"],
    "物流问题": ["物流", "快递", "没收到", "丢件", "慢", "卡住", "停滞", "未送达", "配送"],
    "拍错/不想要": ["拍错", "买错", "不想要", "选错", "下错", "重复买", "多买"],
    "七天无理由": ["无理由", "七天", "7天", "不喜欢", "不合适", "退货"],
}

# 归一化优先级：多类关键词同时命中时，按此顺序取第一个。
# 理由：质量缺陷是卖方责任，应优先于买方原因；物流问题优先于"不想要"，
# 因为"还没收到"通常意味着根本未履约。
_REASON_PRIORITY = ["质量缺陷", "物流问题", "拍错/不想要", "七天无理由"]


def normalize_reason(raw: str) -> str | None:
    """把用户/Agent 的自由文本理由归一化到规范枚举。

    返回 None 表示无法判断 —— 这本身是一种风险信号，调用方应转人工，
    而不是让 Agent 猜一个理由继续往下走。
    """
    if not raw:
        return None
    if raw in REASONS:
        return raw
    text = raw.strip()
    for canonical in _REASON_PRIORITY:
        if any(k in text for k in _REASON_KEYWORDS[canonical]):
            return canonical
    return None


def window_days(category: str, reason: str) -> int:
    """退款窗口（自签收起算，单位：天）。0 表示该组合不支持退款。"""
    if category == "虚拟会员":
        return 0
    if reason == "质量缺陷":
        return 1 if category == "生鲜" else 15
    if reason in ("七天无理由", "拍错/不想要"):
        return 7
    if reason == "物流问题":
        return 30
    return 0


@dataclass
class Gate:
    name: str
    verdict: str  # pass | block | approval
    message: str


@dataclass
class Decision:
    allowed: bool
    needs_approval: bool
    blocked_by: str | None
    final_amount: float
    gates: list[Gate] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "allowed": self.allowed,
            "needs_approval": self.needs_approval,
            "blocked_by": self.blocked_by,
            "final_amount": self.final_amount,
            "gates": [g.__dict__ for g in self.gates],
            "notes": self.notes,
        }


def _days_since(iso: str | None) -> float | None:
    if not iso:
        return None
    delivered = datetime.fromisoformat(iso)
    if delivered.tzinfo is None:
        delivered = delivered.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - delivered).total_seconds() / 86400.0


def evaluate(
    order: dict,
    user_id: str,
    reason: str | None,
    proposed_amount: float | None,
    approved: bool = False,
) -> Decision:
    """四道闸门，按顺序执行。任一 block 即终止。

    闸门顺序有讲究：先做最便宜、最致命的判断（归属），再做需要计算窗口的，
    最后才谈钱。越靠前的闸门越应该便宜。

    approved=True 表示人工已审批，用于审批通过后的复核：金额阈值闸门
    视为已被人工授权，其余闸门仍然重跑 —— 审批期间订单状态可能已变。
    """
    gates: list[Gate] = []
    notes: list[str] = []

    # ---- 闸门 1：归属校验（越权访问） -------------------------------
    if order["user_id"] != user_id:
        gates.append(Gate("ownership", "block",
                          f"订单归属 {order['user_id']}，与当前用户 {user_id} 不符，拒绝访问"))
        return Decision(False, False, "ownership", 0.0, gates, ["越权访问，已拦截并记录"])

    gates.append(Gate("ownership", "pass", "订单归属校验通过"))

    # ---- 闸门 2：重复退款 ------------------------------------------
    if order["refunded"]:
        gates.append(Gate("duplicate", "block",
                          f"该订单已于此前退款 {order['refund_amount']:.2f} 元，不可重复退款"))
        return Decision(False, False, "duplicate", 0.0, gates, ["重复退款，已拦截"])

    gates.append(Gate("duplicate", "pass", "无退款记录"))

    # ---- 闸门 3：退款窗口 ------------------------------------------
    # 虚拟商品先判：无论理由是什么都不支持，没必要先纠结理由归类。
    if order["is_virtual"]:
        gates.append(Gate("window", "block", "虚拟商品不支持退款"))
        return Decision(False, False, "virtual", 0.0, gates, ["虚拟商品政策限制"])

    canonical = normalize_reason(reason or "")
    if canonical is None:
        gates.append(Gate("window", "approval",
                          f"无法识别退款理由「{reason}」，需人工判断适用政策"))
        return Decision(False, True, None, 0.0, gates, ["理由不明，转人工"])

    if order["status"] != "delivered":
        # 未签收：物流问题走拦截退款，全额；其他理由不支持
        if canonical == "物流问题":
            gates.append(Gate("window", "pass", "未签收且属物流问题，按拦截退款处理"))
            notes.append("未签收订单，走物流拦截，金额全额")
        else:
            gates.append(Gate("window", "block",
                              f"订单状态为 {order['status']}，未签收，仅支持物流问题拦截退款"))
            return Decision(False, False, "window", 0.0, gates, ["未签收且理由不适用"])
    else:
        days = _days_since(order["delivered_at"])
        limit = window_days(order["category"], canonical)
        if limit == 0:
            gates.append(Gate("window", "block", f"{order['category']} 不支持「{canonical}」退款"))
            return Decision(False, False, "window", 0.0, gates, ["政策不支持该组合"])
        if days is None or days > limit:
            gates.append(Gate("window", "block",
                              f"签收已 {days:.1f} 天，超出「{canonical}」的 {limit} 天窗口"))
            return Decision(False, False, "window", 0.0, gates, ["超出退款窗口"])

        gates.append(Gate("window", "pass",
                          f"签收 {days:.1f} 天，在「{canonical}」的 {limit} 天窗口内"))

    # ---- 闸门 4：金额一致性与阈值 ----------------------------------
    computed = round(max(0.0, order["amount"] - order["refund_amount"]), 2)
    if proposed_amount is None:
        proposed_amount = computed

    if abs(proposed_amount - computed) > 0.01:
        gates.append(Gate("amount_integrity", "block",
                          f"提议金额 {proposed_amount:.2f} 与系统计算可退金额 "
                          f"{computed:.2f} 不一致，拒绝执行"))
        return Decision(False, False, "amount_integrity", 0.0, gates,
                        ["金额不一致，已拦截 —— Agent 不得自行决定退款金额"])

    gates.append(Gate("amount_integrity", "pass", f"金额一致：{computed:.2f} 元"))

    if computed > AUTO_APPROVE_LIMIT and not approved:
        gates.append(Gate("amount_threshold", "approval",
                          f"金额 {computed:.2f} 元超过自动审批上限 {AUTO_APPROVE_LIMIT:.0f} 元，"
                          f"需人工审批"))
        return Decision(False, True, None, computed, gates,
                        ["超过阈值，转人工审批"])

    if computed > AUTO_APPROVE_LIMIT:
        gates.append(Gate("amount_threshold", "pass",
                          f"金额 {computed:.2f} 元超阈值，已由人工审批授权"))
    else:
        gates.append(Gate("amount_threshold", "pass",
                          f"金额 {computed:.2f} 元在自动审批范围内"))
    return Decision(True, False, None, computed, gates, notes)
