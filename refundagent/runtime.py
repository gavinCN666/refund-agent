"""ReAct 运行时：模型"想"，harness"做"。

不用任何 Agent 框架，手写一遍约 300 行。理由：
1. 面试时能讲清每一层，而不是"我调了 LangChain"。
2. 框架的黑盒默认行为（自动重试、自动压缩）恰恰是风控场景最怕的。

核心循环：规划 → 调工具 → 观测 → 反思，直到得出结论或触达轮次上限。
"""

from __future__ import annotations

import json
import os
import time
import uuid
from typing import Any

from . import policy, store, tools
from .context import ContextManager
from .llm import Simulator, build_llm

MAX_ROUNDS = 8

# 写操作工具：必须做幂等保护。模型重复调用写操作时，
# 若让它再撞一次"重复退款"闸门，它会把闸门拦截读成"退款失败"，
# 然后告诉用户钱没退 —— 而钱其实已经退了。这是真实模型跑出来的问题。
WRITE_TOOLS = {"submit_refund", "escalate_to_human"}

# 模型说"已完成"不算数：判定已允许退款但退款未执行时，最多驳回几次最终答复。
MAX_NUDGES = 2

# 演示用步进延迟（秒）。设为 0 时无延迟，正常使用不受影响。
# 录制演示 GIF 时用它让工具调用轨迹逐条出现，否则模拟器瞬间跑完看不出过程。
STEP_DELAY = float(os.environ.get("REFUND_STEP_DELAY", "0"))


class Agent:
    def __init__(self, session_id: str | None = None, user_id: str = "U-1001",
                 variant: str = "v2", provider: str = "simulator",
                 profile: str = "careful", **llm_kw: Any):
        self.session_id = session_id or f"S-{uuid.uuid4().hex[:8]}"
        self.user_id = user_id
        self.variant = variant
        self.ctx = ContextManager(variant)
        self.llm = build_llm(provider, profile=profile, **llm_kw)
        self.called_tools: list[str] = []
        self.observations: list[dict] = []
        self.trace: list[dict] = []
        self.rounds = 0
        self.pending_approval: dict | None = None
        # 幂等与去重：同一会话内相同参数的调用只真正执行一次
        self.tool_cache: dict[str, dict] = {}
        self.executed_writes: dict[str, dict] = {}
        self.approval_by_key: dict[str, str] = {}
        self.nudges = 0

    # ------------------------------------------------------------ 事件
    def _emit(self, event: str, payload: dict) -> None:
        rec = {"event": event, **payload}
        self.trace.append(rec)
        store.audit(self.session_id, event, payload)

    # ------------------------------------------------------------ 主循环
    def run(self, user_message: str) -> dict:
        store.audit(self.session_id, "user_message", {"content": user_message})
        self._emit("user_message", {"content": user_message})

        if self.pending_approval:
            reply = ("当前有待人工审批的退款单，审批完成前无法继续处理新的退款请求。"
                     f"审批单号：{self.pending_approval['approval_id']}")
            self._emit("blocked_pending_approval", {"reply": reply})
            return self._result("awaiting_approval", reply)

        reply = ""
        self.ctx.append_user(user_message)  # 用户消息只写一次
        for _ in range(MAX_ROUNDS):
            self.rounds += 1
            messages = self.ctx.build()
            schemas = tools.tool_schemas(self.variant)

            try:
                resp = self.llm.chat(
                    messages, schemas,
                    sim_ctx={
                        "user_message": user_message,
                        "called_tools": self.called_tools,
                        "facts": self.ctx.facts,
                        "observations": self.observations,
                    },
                )
            except Exception as e:  # noqa: BLE001
                self._emit("llm_error", {"error": str(e)})
                return self._result("error", f"模型调用失败：{e}")

            self._emit("llm_call", {
                "round": self.rounds,
                "stage": self.ctx.stage,
                "context_tokens": self.ctx.context_stats()["history_tokens"],
                "content": resp.get("content", ""),
                "tool_calls": resp.get("tool_calls", []),
            })

            calls = resp.get("tool_calls") or []
            if not calls:
                reply = resp.get("content") or "（无回复）"
                hint = self._needs_execution()
                if hint and self.nudges < MAX_NUDGES:
                    # 模型说完了，但事情没办完 —— 驳回，让它继续
                    self._reject_final(reply, hint)
                    continue
                self.ctx.append_turn(resp, [])
                self._emit("final", {"reply": reply})
                return self._result("completed", reply)

            prev_stage = self.ctx.stage
            results = []
            paused = None
            for i, call in enumerate(calls):
                name, args = call["name"], call.get("args") or {}
                # 真实 API 会给 id；模拟器没有，兜底生成一个，配对关系不能缺
                call_id = call.get("id") or f"call_{self.rounds}_{i}"
                if STEP_DELAY:
                    time.sleep(STEP_DELAY)
                key = self._cache_key(name, args)
                result = self._invoke(name, args, key)
                self.called_tools.append(name)
                self.observations.append({"_tool": name, **result})
                self.ctx.absorb(name, args, result)

                self._emit("tool_call", {
                    "round": self.rounds,
                    "tool": name,
                    "args": args,
                    "status": result.get("status"),
                    "summary": result.get("summary") or result.get("error"),
                    "next_actions": result.get("next_actions", []),
                    "result": result,
                })

                results.append({"id": call_id, "name": name,
                                "args": args, "result": result})

                # 审批暂停：harness 接管，模型不再有决定权
                pause = self._check_approval(name, args, result)
                if pause:
                    self.approval_by_key[key] = pause["approval_id"]
                    paused = pause
                    break

            # 先把本轮观测写进 history，再推进阶段并压缩 —— 顺序反了等于白压
            self.ctx.append_turn(resp, results)
            self._advance_and_compact(prev_stage, [r["name"] for r in results])

            if paused:
                self._persist()
                return self._result("awaiting_approval", paused["reply"])

        self._emit("max_rounds", {"rounds": self.rounds})
        return self._result("max_rounds",
                            "处理轮次超出上限，已转人工跟进。")

    # ------------------------------------------------------------ 工具执行
    @staticmethod
    def _is_success(result: dict) -> bool:
        """v2 有 status 字段；v1 只给裸数据或 {"error": ...}。"""
        if "status" in result:
            return result["status"] == "success"
        return "error" not in result

    @staticmethod
    def _cache_key(name: str, args: dict) -> str:
        return f"{name}:{json.dumps(args, ensure_ascii=False, sort_keys=True)}"

    def _invoke(self, name: str, args: dict, key: str) -> dict:
        """执行工具，带幂等保护与重复调用去重。

        为什么需要：真实模型（deepseek-flash）在一次正常退款里把
        calc_refund_amount 和 submit_refund 各调了两次。第二次 submit_refund
        撞上"重复退款"闸门返回 blocked，模型据此告诉用户"退款未能执行"，
        而钱已经退了。**闸门拦住了越权，却没拦住误导性回复。**
        """
        # 1) 写操作幂等：已执行过就回放"已完成"，不再触碰闸门
        if name in WRITE_TOOLS and key in self.executed_writes:
            prev = self.executed_writes[key]
            self._emit("idempotency_guard", {
                "tool": name, "order_id": prev["order_id"],
                "amount": prev["amount"],
                "note": "写操作重复调用，已幂等拦截，未重复提交",
            })
            if self.variant == "v1":
                return {"result": f"该操作已执行完成（{prev['amount']:.2f} 元），"
                                  "本次调用未重复提交"}
            if name == "escalate_to_human":
                return tools.envelope_v2(
                    "success",
                    f"该转人工请求已提交（{prev['amount']:.2f} 元），本次调用未重复提交",
                    data={"requires_approval": True,
                          "approval_id": self.approval_by_key.get(key),
                          "order_id": prev["order_id"], "amount": prev["amount"],
                          "already_executed": True, "idempotent_replay": True},
                    next_actions=["告知用户已提交人工审核，预计 1 个工作日内处理",
                                  "不要再次调用 escalate_to_human"])
            return tools.envelope_v2(
                "success",
                f"该退款已在本会话执行完成（{prev['amount']:.2f} 元），本次调用未重复提交",
                data={"order_id": prev["order_id"], "amount": prev["amount"],
                      "already_executed": True, "idempotent_replay": True},
                next_actions=["直接向用户确认退款已提交及预计到账时间",
                              "不要再次调用 submit_refund"],
                artifacts=[f"refund:{prev['order_id']}"])

        # 2) 重复调用去重：读操作返回缓存，避免空转烧 token
        if key in self.tool_cache:
            self._emit("duplicate_call_cached", {"tool": name, "args": args})
            return self.tool_cache[key]

        result = tools.call_tool(name, args,
                                 {"session_id": self.session_id,
                                  "user_id": self.user_id,
                                  "facts": self.ctx.facts},
                                 self.variant)
        self.tool_cache[key] = result

        if name in WRITE_TOOLS and self._is_success(result):
            data = tools.result_data(result)
            self.executed_writes[key] = {
                "order_id": data.get("order_id") or args.get("order_id", ""),
                "amount": float(data.get("amount") or args.get("amount") or 0.0),
                "requires_approval": bool(data.get("requires_approval")),
            }
        return result

    # ------------------------------------------------------------ 终止校验
    def _needs_execution(self) -> str | None:
        """模型给出最终答复时，harness 复核：事情真的办完了吗？

        真实模型最常见的失败：判定"可以退款 500 元"之后，直接把结论讲给用户
        就停下，**从不调用 submit_refund**。用户听到"可以退款"却没收到钱。
        模型说完成了不算数，harness 要对着事实核对。
        """
        f = self.ctx.facts
        if self.pending_approval or "refund_executed" in f:
            return None
        d = f.get("decision") or {}
        if d.get("needs_approval"):
            return (f"系统判定该笔 {d.get('final_amount', 0):.2f} 元退款需要人工审批，"
                    "但审批单尚未创建。请调用 escalate_to_human 提交审批。")
        if d.get("allowed"):
            return (f"系统判定可退款 {d.get('final_amount', 0):.2f} 元，"
                    "但退款尚未执行。请调用 submit_refund，金额必须为系统核算金额。")
        return None

    def _reject_final(self, reply: str, hint: str) -> None:
        """驳回最终答复并要求模型继续。"""
        self.nudges += 1
        self._emit("final_answer_rejected", {
            "attempt": self.nudges, "reply": reply[:200], "hint": hint,
        })
        self.ctx.append_user(f"【harness 复核】{hint}")

    # ------------------------------------------------------------ 审批
    def _advance_and_compact(self, prev_stage: str, tool_names: list[str]) -> None:
        """推进阶段并在边界压缩。压缩必须发生在观测写入 history 之后。"""
        new_stage = None
        for name in tool_names:
            stage = self.ctx.advance(name)
            if stage:
                new_stage = stage
        if not new_stage:
            return
        self._emit("stage_advance", {"stage": new_stage})
        rec = self.ctx.compact(f"{prev_stage} → {new_stage}")
        if rec:
            self._emit("compaction", rec)

    def _check_approval(self, name: str, args: dict, result: dict) -> dict | None:
        data = tools.result_data(result)
        if not data.get("requires_approval"):
            return None
        amount = float(data.get("amount") or data.get("computed_amount") or 0)
        order_id = data.get("order_id") or args.get("order_id", "")
        evidence = data.get("decision") or {}
        # 审批单要记原始退款理由，不能记"为什么转人工"—— 审批通过后复核要用它
        refund_reason = self.ctx.facts.get("refund_reason") or args.get("reason", "")
        evidence = {**evidence, "refund_reason": refund_reason,
                    "escalation_reason": args.get("reason", "")}
        # escalate_to_human 已经建好审批单时直接复用，避免重复创建
        aid = data.get("approval_id")
        if not aid:
            aid = store.create_approval(self.session_id, order_id, amount,
                                        refund_reason, evidence)
        self.pending_approval = {"approval_id": aid, "order_id": order_id,
                                 "amount": amount}
        reply = (f"该笔退款 {amount:.2f} 元需人工审批，已提交审批单 {aid}，"
                 "预计 1 个工作日内处理完毕。")
        self._emit("approval_created", {
            "approval_id": aid, "order_id": order_id, "amount": amount,
            "evidence": evidence, "reply": reply,
        })
        return {"approval_id": aid, "reply": reply}

    def resume(self, approval_id: str, decision: str, decided_by: str = "supervisor") -> dict:
        """人工审批后恢复执行。

        恢复时**重新跑一遍闸门**：审批期间订单状态可能已变（被别处退过款），
        沿用审批时的结论是典型的安全漏洞。
        """
        appr = store.get_approval(approval_id)
        if not appr:
            return {"status": "error", "reply": f"审批单 {approval_id} 不存在"}
        if appr["status"] != "pending":
            return {"status": "error", "reply": f"审批单已处理（{appr['status']}）"}

        store.decide_approval(approval_id, decision, decided_by)
        self._emit("approval_decided", {"approval_id": approval_id,
                                        "decision": decision,
                                        "decided_by": decided_by})
        self.pending_approval = None

        if decision != "approved":
            reply = f"审批未通过（审批单 {approval_id}），本次退款不予执行。"
            self._emit("final", {"reply": reply})
            return self._result("completed", reply)

        order = store.get_order(appr["order_id"])
        if not order:
            return self._result("error", "订单不存在")

        d = policy.evaluate(order, self.user_id, appr["reason"], appr["amount"],
                            approved=True)
        self._emit("recheck_gates", {"decision": d.to_dict()})

        if not d.allowed:
            reply = (f"审批通过，但复核时闸门拦截：{d.gates[-1].message}。"
                     "该订单状态在审批期间已发生变化，退款不予执行。")
            self._emit("final", {"reply": reply})
            return self._result("completed", reply)

        store.mark_refunded(order["order_id"], d.final_amount)
        reply = (f"审批通过，已退款 {d.final_amount:.2f} 元至原支付渠道，"
                 "预计 1-3 个工作日到账。")
        self._emit("refund_executed", {"order_id": order["order_id"],
                                       "amount": d.final_amount})
        self._emit("final", {"reply": reply})
        return self._result("completed", reply)

    # ------------------------------------------------------------ 收尾
    def _result(self, status: str, reply: str) -> dict:
        self._persist()
        return {
            "session_id": self.session_id,
            "status": status,
            "reply": reply,
            "rounds": self.rounds,
            "trace": self.trace,
            "context": self.ctx.context_stats(),
            "pending_approval": self.pending_approval,
            "variant": self.variant,
            "provider": getattr(self.llm, "name", "unknown"),
        }

    def _persist(self) -> None:
        store.save_session(self.session_id, self.user_id, {
            "history": self.ctx.history,
            "facts": self.ctx.facts,
            "summary": self.ctx.summary,
            "stage": self.ctx.stage,
            "called_tools": self.called_tools,
            "rounds": self.rounds,
            "pending_approval": self.pending_approval,
        })


def run_once(user_message: str, user_id: str = "U-1001", variant: str = "v2",
             provider: str = "simulator", profile: str = "careful",
             **llm_kw: Any) -> dict:
    agent = Agent(user_id=user_id, variant=variant, provider=provider,
                  profile=profile, **llm_kw)
    return agent.run(user_message)
