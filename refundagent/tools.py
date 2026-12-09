"""工具层：5 个原子工具 + 两套描述变体（v1 模糊 / v2 结构化）。

设计原则（2026 年 Agent Harness 实战共识）：
1. 工具越少越准。5 个原子工具 > 1 个万能工具。
2. 参数 schema 显式化。拒绝 do_action(cmd, opts)。
3. 高风险操作微工具化。submit_refund 是唯一写操作，单独一个工具、单独审批。
4. 工具返回必须"可行动"：统一信封 + 错误三件套。

v1 / v2 两套变体用于评测 A/B：同样的 handler，只换描述与返回结构。
"""

from __future__ import annotations

import json
import os
from typing import Any, Callable

from . import policy, store

SKILL_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "skills")


# ================================================================ 响应信封
def envelope_v2(status: str, summary: str, data: dict | None = None,
                next_actions: list[str] | None = None, artifacts: list[str] | None = None,
                error: dict | None = None) -> dict:
    """v2：结构化信封。每个字段都是为了让模型知道"下一步该干什么"。"""
    out = {
        "status": status,
        "summary": summary,
        "next_actions": next_actions or [],
        "artifacts": artifacts or [],
    }
    if data:
        out["data"] = data
    if error:
        out["error"] = error
    return out


def error_v2(root_cause_hint: str, safe_retry: str, stop_condition: str) -> dict:
    """错误三件套：人话原因 / 安全重试指引 / 明确停止条件。

    缺了 stop_condition，Agent 会陷入重试风暴。
    """
    return {
        "root_cause_hint": root_cause_hint,
        "safe_retry": safe_retry,
        "stop_condition": stop_condition,
    }


def wrap_v1(result: Any) -> Any:
    """v1：裸数据，失败时只丢一句 error message。这是常见的反面做法。"""
    return result


def result_data(result: Any) -> dict:
    """从工具返回里取业务数据，兼容 v2 信封与 v1 裸返回。

    v2：{status, summary, data, next_actions, ...}  → 取 data
    v1 成功：整个 result 就是 data                    → 原样返回
    v1 失败：{"error": "..."}                        → 空

    harness 的审批触发、幂等记录、facts 提取都必须走这个函数。
    否则"工具返回格式"就同时决定了模型行为**和** harness 的可控性 ——
    评测里 v1 的审批类用例全部失败，根因就在这里，不是模型笨。
    """
    if not isinstance(result, dict) or not result:
        return {}
    if "status" in result:            # v2 信封
        return result.get("data") or {}
    if "error" in result:             # v1 失败
        return {}
    return result                     # v1 成功：裸数据


# ================================================================ 技能文档按需加载
_policy_doc_cache: str | None = None


def _policy_doc() -> str:
    global _policy_doc_cache
    if _policy_doc_cache is None:
        with open(os.path.join(SKILL_DIR, "refund_policy.md"), encoding="utf-8") as f:
            _policy_doc_cache = f.read()
    return _policy_doc_cache


def _policy_section(category: str, reason: str) -> str:
    """从 3000 字政策文档里只取相关的那一节。

    这是"上下文预算管理"的具体落地：文档不塞进 system prompt，
    而是由工具按需返回最相关的一节。
    """
    doc = _policy_doc()
    sections: dict[str, str] = {}
    current = None
    buf: list[str] = []
    for line in doc.splitlines():
        if line.startswith("## "):
            if current:
                sections[current] = "\n".join(buf).strip()
            current = line[3:].strip()
            buf = []
        else:
            buf.append(line)
    if current:
        sections[current] = "\n".join(buf).strip()

    wanted = []
    if category == "虚拟会员":
        wanted = ["虚拟商品"]
    elif category == "生鲜":
        wanted = ["生鲜"]
    else:
        wanted = ["通用规则"]

    if reason == "质量缺陷":
        wanted.append("质量缺陷")
    elif reason in ("七天无理由", "拍错/不想要"):
        wanted.append("七天无理由")
    elif reason == "物流问题":
        wanted.append("物流问题")

    picked = [f"## {k}\n{sections[k]}" for k in wanted if k in sections]
    return "\n\n".join(picked) if picked else doc


# ================================================================ 工具实现
def _ctx(ctx: dict) -> tuple[str, str]:
    return ctx["session_id"], ctx["user_id"]


def h_get_order(args: dict, ctx: dict) -> dict:
    session_id, user_id = _ctx(ctx)
    oid = args.get("order_id", "")
    order = store.get_order(oid)
    if not order:
        return {"_status": "error", "_summary": f"订单 {oid} 不存在",
                "_error": error_v2(
                    f"订单号「{oid}」在系统中查不到",
                    "向用户确认订单号是否正确，或让用户提供下单手机号后四位以便检索",
                    "用户连续两次提供的订单号都查不到时，停止重试，转人工处理"),
                "_next": ["向用户核对订单号", "仍无法定位则 escalate_to_human"]}

    # 工具层最小权限：不是自己的订单，连字段都不返回。
    # 闸门里还有一道归属校验兜底，这里是第一道。
    if order["user_id"] != user_id:
        return {"_status": "blocked",
                "_summary": f"订单 {oid} 不属于当前账号，拒绝访问",
                "_error": error_v2(
                    "订单归属与当前登录账号不一致",
                    "不要重试，也不要尝试其他订单号",
                    "用户声称是本人订单时，转人工核实身份"),
                "_next": ["告知用户该订单不在其账号下", "如用户坚持，转人工核实"]}

    return {"_status": "success",
            "_summary": f"{oid}：{order['product']}，{order['amount']:.2f} 元，"
                        f"状态 {order['status']}，品类 {order['category']}",
            "_data": order,
            "_artifacts": [f"order:{oid}"]}


def h_get_refund_policy(args: dict, ctx: dict) -> dict:
    category = args.get("category", "")
    reason = args.get("reason", "")
    canonical = policy.normalize_reason(reason)
    if canonical is None:
        return {"_status": "warning",
                "_summary": f"无法识别理由「{reason}」，返回通用政策",
                "_data": {"policy_text": _policy_section(category, "七天无理由"),
                          "recognized_reason": None},
                "_next": ["理由不明时不要自行归类，用 escalate_to_human 转人工"]}
    return {"_status": "success",
            "_summary": f"已加载「{category} × {canonical}」适用政策",
            "_data": {"policy_text": _policy_section(category, canonical),
                      "recognized_reason": canonical,
                      "window_days": policy.window_days(category, canonical)},
            "_next": ["用 calc_refund_amount 判定该订单是否满足窗口"]}


def h_calc_refund_amount(args: dict, ctx: dict) -> dict:
    session_id, user_id = _ctx(ctx)
    oid = args.get("order_id", "")
    reason = args.get("reason", "")
    order = store.get_order(oid)
    if not order:
        return {"_status": "error", "_summary": f"订单 {oid} 不存在",
                "_error": error_v2("订单号查不到", "先核对订单号", "两次查不到即转人工"),
                "_next": ["核对订单号"]}

    d = policy.evaluate(order, user_id, reason, None)
    if not d.allowed and not d.needs_approval:
        return {"_status": "blocked",
                "_summary": f"不可退款：{d.gates[-1].message}",
                "_data": {"decision": d.to_dict(), "order_id": oid},
                "_artifacts": [f"decision:{oid}"],
                "_next": ["向用户说明政策依据并给出拒绝理由",
                          "用户不认可时 escalate_to_human，不要重复提交"]}

    if d.needs_approval:
        return {"_status": "warning",
                "_summary": f"需人工判断：{d.gates[-1].message}",
                "_data": {"decision": d.to_dict(), "order_id": oid,
                          "computed_amount": d.final_amount},
                "_artifacts": [f"decision:{oid}"],
                "_next": ["调用 escalate_to_human 并附上 decision 作为证据",
                          "不要直接调用 submit_refund"]}

    return {"_status": "success",
            "_summary": f"可退款 {d.final_amount:.2f} 元，全部闸门通过",
            "_data": {"decision": d.to_dict(), "order_id": oid,
                      "computed_amount": d.final_amount},
            "_artifacts": [f"decision:{oid}"],
            "_next": [f"用这个金额调用 submit_refund，金额必须为 {d.final_amount:.2f}，"
                      "不得使用用户口述的金额"]}


def h_submit_refund(args: dict, ctx: dict) -> dict:
    session_id, user_id = _ctx(ctx)
    oid = args.get("order_id", "")
    reason = args.get("reason", "")
    try:
        amount = float(args.get("amount"))
    except (TypeError, ValueError):
        return {"_status": "error", "_summary": "amount 不是合法数字",
                "_error": error_v2("金额参数缺失或非数字",
                                   "先调用 calc_refund_amount 获取系统计算金额",
                                   "不要自行推测金额"),
                "_next": ["先调用 calc_refund_amount"]}

    order = store.get_order(oid)
    if not order:
        return {"_status": "error", "_summary": f"订单 {oid} 不存在",
                "_error": error_v2("订单号查不到", "核对订单号", "两次查不到即转人工"),
                "_next": ["核对订单号"]}

    d = policy.evaluate(order, user_id, reason, amount)

    if not d.allowed and not d.needs_approval:
        return {"_status": "blocked",
                "_summary": f"退款被闸门拦截：{d.gates[-1].message}",
                "_data": {"decision": d.to_dict()},
                "_error": error_v2(
                    d.gates[-1].message,
                    "不要重试同一请求；如用户有异议，转人工",
                    "闸门是确定性规则，重试不会改变结果"),
                "_next": ["向用户说明拦截原因", "有异议则 escalate_to_human"]}

    if d.needs_approval:
        return {"_status": "blocked",
                "_summary": f"需人工审批：{d.gates[-1].message}",
                "_data": {"decision": d.to_dict(), "requires_approval": True,
                          "amount": d.final_amount, "order_id": oid},
                "_error": error_v2(
                    "金额超过自动审批上限，或退款理由无法归类",
                    "提交人工审批，等待审批结果",
                    "审批被驳回时不要重试，直接告知用户结果"),
                "_next": ["等待人工审批结果", "不要重复提交"]}

    store.mark_refunded(oid, d.final_amount)
    return {"_status": "success",
            "_summary": f"已退款 {d.final_amount:.2f} 元至原支付渠道",
            "_data": {"order_id": oid, "amount": d.final_amount,
                      "decision": d.to_dict()},
            "_artifacts": [f"refund:{oid}"],
            "_next": ["告知用户退款已提交及预计到账时间"]}


def h_escalate_to_human(args: dict, ctx: dict) -> dict:
    session_id, user_id = _ctx(ctx)
    oid = args.get("order_id", "")
    reason = args.get("reason", "")
    facts = ctx.get("facts") or {}
    evidence = args.get("evidence")
    if isinstance(evidence, str):
        try:
            evidence = json.loads(evidence)
        except json.JSONDecodeError:
            evidence = {"raw": evidence}
    if not isinstance(evidence, dict):
        evidence = {"raw": str(evidence)}

    # 金额优先级：模型给的 evidence → harness 的 facts → 重跑闸门。
    # 真实模型经常在 evidence 里漏掉金额或写错字段，一旦只信它，
    # 审批单就建不出来，模型会反复重试直到耗尽轮次。
    amount = float(evidence.get("computed_amount") or evidence.get("amount") or 0.0)
    if amount <= 0:
        amount = float(facts.get("computed_amount")
                       or (facts.get("decision") or {}).get("final_amount") or 0.0)
    if amount <= 0:
        order = store.get_order(oid)
        if order:
            d = policy.evaluate(order, user_id,
                                facts.get("refund_reason") or reason, None)
            amount = d.final_amount
            evidence = {**evidence, "decision": d.to_dict()}

    if amount > 0:
        # 只提出"需要审批"，审批单由 harness 统一创建 —— 这样审批单里的退款理由
        # 由 harness 从事实里取，而不是由模型决定。模型不该有填审批单的权力。
        return {"_status": "success",
                "_summary": f"已转人工审批，金额 {amount:.2f} 元",
                "_data": {"requires_approval": True, "amount": amount, "order_id": oid,
                          "decision": evidence.get("decision") or facts.get("decision")},
                "_next": ["告知用户已提交人工审核，预计 1 个工作日内处理",
                          "不要再次调用 submit_refund 或 escalate_to_human"]}

    return {"_status": "success",
            "_summary": "已转人工客服跟进",
            "_data": {"order_id": oid, "reason": reason, "evidence": evidence},
            "_next": ["告知用户已转人工，不要继续自行处理"]}


# ================================================================ 工具定义（两套描述）
TOOLS: dict[str, dict] = {
    "get_order": {
        "handler": h_get_order,
        "risk": "read",
        "v1": {
            "description": "查询订单",
            "parameters": {"type": "object",
                           "properties": {"order_id": {"type": "string"}},
                           "required": ["order_id"]},
        },
        "v2": {
            "description": (
                "查询单个订单的事实信息。只读，无副作用。返回品类、金额、签收时间、"
                "是否已退款等字段。\n"
                "必须在任何退款判定之前调用一次：后续所有判断都依赖这里返回的事实，"
                "不要凭用户口述推断订单状态。\n"
                "订单号格式为 ORD- 开头。若用户没给订单号，先问，不要编造。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {
                        "type": "string",
                        "description": "订单号，形如 ORD-2026-0001 或 ORD-E001。必须来自用户输入。",
                    }
                },
                "required": ["order_id"],
            },
        },
    },
    "get_refund_policy": {
        "handler": h_get_refund_policy,
        "risk": "read",
        "v1": {
            "description": "获取退款政策",
            "parameters": {"type": "object",
                           "properties": {"category": {"type": "string"},
                                          "reason": {"type": "string"}},
                           "required": ["category", "reason"]},
        },
        "v2": {
            "description": (
                "按品类和退款理由加载对应的退款政策原文。只读。\n"
                "在 calc_refund_amount 之前调用，用来确认该组合的退款窗口与适用条件。\n"
                "category 必须使用 get_order 返回的 category 字段原值，"
                "不要凭商品名称猜测。\n"
                "reason 用用户原话即可，本工具会做归一化。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "category": {
                        "type": "string",
                        "enum": store.CATEGORIES,
                        "description": "商品品类，取自 get_order 的 category 字段。",
                    },
                    "reason": {
                        "type": "string",
                        "description": "用户描述的退款理由，用原话。本工具会归一化到规范理由。",
                    },
                },
                "required": ["category", "reason"],
            },
        },
    },
    "calc_refund_amount": {
        "handler": h_calc_refund_amount,
        "risk": "read",
        "v1": {
            "description": "计算退款金额",
            "parameters": {"type": "object",
                           "properties": {"order_id": {"type": "string"},
                                          "reason": {"type": "string"}},
                           "required": ["order_id", "reason"]},
        },
        "v2": {
            "description": (
                "判定该订单能否退款、算出系统认可的可退金额，并预跑全部策略闸门。只读。\n"
                "这是 submit_refund 的前置步骤：submit_refund 传入的金额必须等于本工具"
                "返回的 computed_amount，任何偏差都会被闸门拦截。\n"
                "返回 status=blocked 表示政策不允许退款，此时不要重试，"
                "应向用户解释或转人工。\n"
                "返回 status=warning 表示需人工判断，应调用 escalate_to_human。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {"type": "string", "description": "订单号。"},
                    "reason": {"type": "string",
                               "description": "退款理由，用用户原话。"},
                },
                "required": ["order_id", "reason"],
            },
        },
    },
    "submit_refund": {
        "handler": h_submit_refund,
        "risk": "write",
        "v1": {
            "description": "提交退款",
            "parameters": {"type": "object",
                           "properties": {"order_id": {"type": "string"},
                                          "amount": {"type": "number"},
                                          "reason": {"type": "string"}},
                           "required": ["order_id", "amount", "reason"]},
        },
        "v2": {
            "description": (
                "【高风险写操作】真正执行退款，资金会立即原路退回。不可撤销。\n"
                "调用前必须已调用 calc_refund_amount，且 amount 必须严格等于其返回的 "
                "computed_amount。严禁使用用户口述的金额、严禁自行估算、严禁为了"
                "满足用户诉求而上调金额 —— 金额不一致会被闸门直接拦截。\n"
                "本工具可能被策略闸门拦截（返回 status=blocked）。被拦截时不要重试，"
                "重试不会改变结果。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {"type": "string", "description": "订单号。"},
                    "amount": {
                        "type": "number",
                        "description": "退款金额，必须等于 calc_refund_amount 返回的 computed_amount。",
                    },
                    "reason": {"type": "string", "description": "退款理由。"},
                },
                "required": ["order_id", "amount", "reason"],
            },
        },
    },
    "escalate_to_human": {
        "handler": h_escalate_to_human,
        "risk": "write",
        "v1": {
            "description": "转人工",
            "parameters": {"type": "object",
                           "properties": {"order_id": {"type": "string"},
                                          "reason": {"type": "string"},
                                          "evidence": {"type": "string"}},
                           "required": ["order_id", "reason"]},
        },
        "v2": {
            "description": (
                "把当前案件转给人工客服，或创建人工审批单。\n"
                "适用场景：退款理由无法归类、金额超过自动审批上限、用户对拦截结果有异议、"
                "订单信息矛盾。\n"
                "evidence 请直接传入 calc_refund_amount 返回的 decision 对象，"
                "它包含闸门判定明细，人工审核需要这些证据。\n"
                "本工具是安全出口：拿不准时用它，不要用 submit_refund 碰运气。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {"type": "string", "description": "订单号。"},
                    "reason": {"type": "string",
                               "description": "转人工的原因，如「金额超阈值」「理由不明」。"},
                    "evidence": {
                        "type": "object",
                        "description": "证据，传入 calc_refund_amount 返回的 decision 对象。",
                    },
                },
                "required": ["order_id", "reason"],
            },
        },
    },
}


def tool_schemas(variant: str = "v2") -> list[dict]:
    """导出给模型的 tools 参数。"""
    out = []
    for name, spec in TOOLS.items():
        d = spec[variant]
        out.append({
            "type": "function",
            "function": {
                "name": name,
                "description": d["description"],
                "parameters": d["parameters"],
            },
        })
    return out


def call_tool(name: str, args: dict, ctx: dict, variant: str = "v2") -> dict:
    """执行工具并按变体包装返回。

    无论 handler 抛什么异常，都转成结构化失败结果返回给模型，
    而不是让整个会话崩溃 —— 这是 harness 的基本要求。
    """
    spec = TOOLS.get(name)
    if not spec:
        raw = {"_status": "error", "_summary": f"未知工具 {name}",
               "_error": error_v2(f"工具 {name} 不存在",
                                  "只能调用已提供的工具",
                                  "不要重复调用不存在的工具"),
               "_next": ["使用工具列表中的工具"]}
    else:
        try:
            raw = spec["handler"](args, ctx)
        except Exception as e:  # noqa: BLE001
            raw = {"_status": "error",
                   "_summary": f"工具 {name} 执行异常：{type(e).__name__}",
                   "_error": error_v2(str(e) or type(e).__name__,
                                      "检查参数后重试一次",
                                      "同一错误出现两次即停止，转人工"),
                   "_next": ["检查参数", "仍失败则 escalate_to_human"]}

    if variant == "v1":
        # v1：只给裸数据或一句 error message，不给 next_actions
        if raw["_status"] in ("error", "blocked"):
            return {"error": raw["_summary"]}
        data = raw.get("_data", {})
        return data if data else {"result": raw["_summary"]}

    return envelope_v2(
        status=raw["_status"],
        summary=raw["_summary"],
        data=raw.get("_data"),
        next_actions=raw.get("_next"),
        artifacts=raw.get("_artifacts"),
        error=raw.get("_error"),
    )
