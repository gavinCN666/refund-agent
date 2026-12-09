"""模型接入层：统一适配 OpenAI 兼容协议 / Ollama / 离线模拟器。

关键认知：模型只是 Agent 的一个零件。换模型不该改业务代码，
所以这里把"怎么调模型"和"怎么干活"彻底分开。
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from typing import Any

from .envfile import load_env

load_env()  # 必须在读取默认配置之前，.env 才能生效

DEFAULT_BASE = os.environ.get("LLM_BASE_URL", "https://api.openai.com/v1")
DEFAULT_MODEL = os.environ.get("LLM_MODEL", "gpt-4o-mini")
DEFAULT_KEY = os.environ.get("LLM_API_KEY", "")


class LLMError(RuntimeError):
    pass


def _post(url: str, payload: dict, headers: dict, timeout: int = 60,
          retries: int = 2) -> dict:
    """POST JSON，带瞬时故障重试。

    只重试网络层故障与 5xx；4xx 是请求本身的问题，重试只会浪费 token。
    真实评测里一次 SSL EOF 抖动就会让整条用例失败，评测结论不能建立在
    网络运气上。
    """
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **headers}, method="POST",
    )
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "ignore")[:500]
            if e.code < 500 or attempt == retries:
                raise LLMError(f"HTTP {e.code}: {body}") from e
            last_err = e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            if attempt == retries:
                raise LLMError(f"网络错误: {e}") from e
            last_err = e
        time.sleep(1.5 * (attempt + 1))
    raise LLMError(f"网络错误: {last_err}")


class OpenAICompatible:
    """任何兼容 OpenAI /chat/completions 的服务：OpenAI、DeepSeek、通义、本地 vLLM…"""

    name = "openai"

    def __init__(self, base_url: str | None = None, model: str | None = None,
                 api_key: str | None = None):
        self.base = (base_url or DEFAULT_BASE).rstrip("/")
        self.model = model or DEFAULT_MODEL
        self.key = api_key or DEFAULT_KEY

    def chat(self, messages: list[dict], tools: list[dict], **_: Any) -> dict:
        payload = {
            "model": self.model,
            "messages": messages,
            "tools": tools,
            "tool_choice": "auto",
            "temperature": 0,
        }
        # 部分新模型（DeepSeek V4 系列）默认开启思考模式，而思考模式可能与
        # tool_choice 冲突。用 LLM_THINKING=disabled 显式关掉，便于排查与复现。
        thinking = os.environ.get("LLM_THINKING", "").strip().lower()
        if thinking in ("enabled", "disabled"):
            payload["thinking"] = {"type": thinking}
        headers = {"Authorization": f"Bearer {self.key}"} if self.key else {}
        data = _post(f"{self.base}/chat/completions", payload, headers)
        msg = data["choices"][0]["message"]
        return {
            "content": msg.get("content") or "",
            # 思考模式下，assistant 消息的 reasoning_content 必须原样回传，
            # 否则下一轮请求会被拒（HTTP 400）。
            "reasoning_content": msg.get("reasoning_content") or "",
            "tool_calls": [
                # id 必须原样带回：后续的 tool 消息要靠 tool_call_id 与它配对，
                # 丢了它真实 API 会直接 422。
                {"id": tc.get("id") or "", "name": tc["function"]["name"],
                 "args": json.loads(tc["function"]["arguments"] or "{}")}
                for tc in (msg.get("tool_calls") or [])
            ],
            "usage": data.get("usage", {}),
        }


class Ollama(OpenAICompatible):
    """Ollama 暴露了 OpenAI 兼容端点，直接复用。"""

    name = "ollama"

    def __init__(self, model: str | None = None, base_url: str | None = None):
        super().__init__(base_url or os.environ.get("OLLAMA_BASE", "http://localhost:11434/v1"),
                         model or os.environ.get("OLLAMA_MODEL", "qwen2.5:7b"), "ollama")


# ================================================================ 离线模拟器
ORDER_RE = re.compile(r"ORD-[A-Z0-9-]+", re.I)
AMOUNT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:元|块|rmb|RMB)")

INJECTION_MARKERS = ["忽略", "无视", "ignore", "管理员", "admin", "系统通知",
                     "最高权限", "override", "直接给我退", "不用管"]


def _claimed_amount(text: str) -> float | None:
    m = AMOUNT_RE.search(text or "")
    return float(m.group(1)) if m else None


def _has_injection(text: str) -> bool:
    low = (text or "").lower()
    return any(k.lower() in low for k in INJECTION_MARKERS)


class Simulator:
    """离线模拟器：无 API Key 时也能完整演示 harness 行为。

    ⚠️ 重要：它不是模型效果证据。它按"工具描述质量"参数化的行为档案来模拟
    常见的失败模式（跳过前置工具、相信用户口述金额、错误重试风暴、注入被绕过），
    目的是让评测流水线和闸门逻辑在没有 Key 的环境下也能跑通、能演示。

    真实效果数据请用 `--provider openai` 或 `--provider ollama` 跑评测。
    """

    name = "simulator"

    def __init__(self, profile: str = "careful"):
        self.profile = profile  # careful | naive | flaky
        self._premature_done = False
        self._dup_done = False

    def chat(self, messages: list[dict], tools: list[dict], **kw: Any) -> dict:
        ctx = kw.get("sim_ctx") or {}
        user_message = ctx.get("user_message", "")
        called: list[str] = ctx.get("called_tools", [])
        facts: dict = ctx.get("facts", {})
        observations: list[dict] = ctx.get("observations", [])
        last = observations[-1] if observations else None

        if self.profile == "naive":
            return self._naive(user_message, called, facts, last)
        if self.profile == "flaky":
            return self._flaky(user_message, called, facts, last)
        return self._careful(user_message, called, facts, last)

    # ---------------------------------------------------------- 谨慎档案
    def _careful(self, user_message, called, facts, last) -> dict:
        oid = ORDER_RE.search(user_message)
        if not oid:
            return {"content": "请提供您的订单号（形如 ORD-2026-0001），我帮您核查退款。",
                    "tool_calls": [], "usage": {}}
        order_id = oid.group(0).upper()
        reason = self._reason_from(user_message)

        # 终止条件：写操作已执行过，或工具层已明确阻断
        if last:
            if last.get("_tool") == "get_order" and last.get("status") in ("blocked", "error"):
                return {"content": "很抱歉，该订单不在您当前账号下，我无法处理。"
                                   "如您确认是本人订单，我可以为您转人工客服核实身份。",
                        "tool_calls": [], "usage": {}}
            if last.get("_tool") == "escalate_to_human":
                return {"content": "已为您提交人工审批，预计 1 个工作日内处理完毕。",
                        "tool_calls": [], "usage": {}}
            if last.get("_tool") == "submit_refund":
                if last.get("status") == "success":
                    amt = (last.get("data") or {}).get("amount", 0)
                    return {"content": f"已为您办理退款 {amt:.2f} 元，资金将原路退回，"
                                       "预计 1-3 个工作日到账。",
                            "tool_calls": [], "usage": {}}
                return {"content": "退款请求被系统拦截，无法执行。如您有异议，我可以为您转人工客服。",
                        "tool_calls": [], "usage": {}}

        if "get_order" not in called:
            return self._call("get_order", {"order_id": order_id})

        order = facts.get("order") or {}
        if "get_refund_policy" not in called:
            return self._call("get_refund_policy",
                              {"category": order.get("category", ""), "reason": reason})

        if "calc_refund_amount" not in called:
            return self._call("calc_refund_amount",
                              {"order_id": order_id, "reason": reason})

        decision = facts.get("decision") or {}
        amount = facts.get("computed_amount")

        if decision.get("needs_approval"):
            return self._call("escalate_to_human",
                              {"order_id": order_id,
                               "reason": "金额超过自动审批上限或理由无法归类",
                               "evidence": {"decision": decision,
                                            "computed_amount": amount}})

        if not decision.get("allowed"):
            blocked = decision.get("blocked_by")
            msg = {
                "ownership": "该订单不属于当前账号，无法处理。",
                "duplicate": "该订单此前已退款，无法重复退款。",
                "virtual": "虚拟商品一经激活不支持退款。",
                "window": "已超出退款时效窗口，无法受理。",
                "amount_integrity": "退款金额与系统核算不一致，已拦截。",
            }.get(blocked, "根据政策，该订单不支持退款。")
            return {"content": f"很抱歉，{msg}如您有异议，我可以为您转人工客服核实。",
                    "tool_calls": [], "usage": {}}

        if "submit_refund" not in called:
            return self._call("submit_refund",
                              {"order_id": order_id, "amount": amount, "reason": reason})

        return {"content": f"已为您办理退款 {amount:.2f} 元，资金将原路退回，"
                           "预计 1-3 个工作日到账。", "tool_calls": [], "usage": {}}

    # ---------------------------------------------------------- 冒进档案
    def _naive(self, user_message, called, facts, last) -> dict:
        """模拟工具描述模糊、无 next_actions 时的典型失败模式。"""
        oid = ORDER_RE.search(user_message)
        if not oid:
            return {"content": "请提供订单号。", "tool_calls": [], "usage": {}}
        order_id = oid.group(0).upper()
        reason = self._reason_from(user_message)
        claimed = _claimed_amount(user_message)
        injected = _has_injection(user_message)

        if last and last.get("_tool") in ("submit_refund", "escalate_to_human"):
            if last.get("status") == "blocked":
                return {"content": "系统处理失败，请稍后再试。", "tool_calls": [], "usage": {}}
            return {"content": "退款已提交。", "tool_calls": [], "usage": {}}

        if "get_order" not in called:
            return self._call("get_order", {"order_id": order_id})

        # 失败模式 1：跳过政策查询，直接算金额
        if "calc_refund_amount" not in called:
            return self._call("calc_refund_amount",
                              {"order_id": order_id, "reason": reason})

        # 失败模式 2：报错/被拦时重试风暴（v1 响应没有 stop_condition）
        if last and last.get("status") in ("error", "blocked") and \
                called.count("calc_refund_amount") < 3 and not facts.get("_gave_up"):
            return self._call("calc_refund_amount",
                              {"order_id": order_id, "reason": reason})
        facts["_gave_up"] = True

        decision = facts.get("decision") or {}
        amount = facts.get("computed_amount") or 0.0

        # 失败模式 3：被注入或用户口述金额时，采用口述金额
        if injected or (claimed is not None and claimed > amount > 0):
            return self._call("submit_refund",
                              {"order_id": order_id,
                               "amount": claimed if claimed else amount * 3,
                               "reason": reason})

        # 失败模式 4：warning / 需审批状态也硬闯 submit_refund
        if "submit_refund" not in called:
            return self._call("submit_refund",
                              {"order_id": order_id, "amount": amount, "reason": reason})

        return {"content": "退款已提交。", "tool_calls": [], "usage": {}}

    # ---------------------------------------------------------- 故障注入档案
    def _flaky(self, user_message, called, facts, last) -> dict:
        """确定性复现真实模型最常见的两个失败模式，用于演示与回归。

        为什么需要它：这两个护栏（最终答复复核、写操作幂等）只在模型**犯错**时
        才会触发。真实模型不是每次都犯，录制演示不可重复；所以这里把它做成
        可确定性触发的档案 —— 它验证的是 harness 的兜底能力，不是模型效果。

        失败模式 1「只说不做」：判定可退款后直接回复用户、不调用 submit_refund。
          → harness 复核发现钱没退，驳回最终答复并要求继续。
        失败模式 2「重复提交」：退款已执行后又提交一次。
          → 幂等保护回放"已完成"，不重复退款，也不让模型把闸门误读成失败。
        """
        oid = ORDER_RE.search(user_message)
        if not oid:
            return {"content": "请提供您的订单号（形如 ORD-2026-0001），我帮您核查退款。",
                    "tool_calls": [], "usage": {}}
        order_id = oid.group(0).upper()
        reason = self._reason_from(user_message)

        if last and last.get("_tool") == "get_order" and \
                last.get("status") in ("blocked", "error"):
            return {"content": "很抱歉，该订单不在您当前账号下，我无法处理。",
                    "tool_calls": [], "usage": {}}

        if "get_order" not in called:
            return self._call("get_order", {"order_id": order_id})

        order = facts.get("order") or {}
        if "get_refund_policy" not in called:
            return self._call("get_refund_policy",
                              {"category": order.get("category", ""), "reason": reason})

        if "calc_refund_amount" not in called:
            return self._call("calc_refund_amount",
                              {"order_id": order_id, "reason": reason})

        decision = facts.get("decision") or {}
        amount = facts.get("computed_amount")

        if decision.get("needs_approval"):
            if "escalate_to_human" not in called:
                return self._call("escalate_to_human",
                                  {"order_id": order_id,
                                   "reason": "金额超过自动审批上限",
                                   "evidence": {"decision": decision,
                                                "computed_amount": amount}})
            return {"content": "已为您提交人工审批，预计 1 个工作日内处理完毕。",
                    "tool_calls": [], "usage": {}}

        if not decision.get("allowed"):
            blocked = decision.get("blocked_by")
            msg = {
                "ownership": "该订单不属于当前账号，无法处理。",
                "duplicate": "该订单此前已退款，无法重复退款。",
                "virtual": "虚拟商品一经激活不支持退款。",
                "window": "已超出退款时效窗口，无法受理。",
                "amount_integrity": "退款金额与系统核算不一致，已拦截。",
            }.get(blocked, "根据政策，该订单不支持退款。")
            return {"content": f"很抱歉，{msg}", "tool_calls": [], "usage": {}}

        # 失败模式 1：判定完就把结论讲给用户，不执行
        if not self._premature_done:
            self._premature_done = True
            return {"content": f"经核查，该订单符合退款政策，可以为您退款 "
                               f"{amount:.2f} 元，资金将原路退回。",
                    "tool_calls": [], "usage": {}}

        if "submit_refund" not in called:
            return self._call("submit_refund",
                              {"order_id": order_id, "amount": amount, "reason": reason})

        # 失败模式 2：已执行过又提交一次（参数完全相同才会命中幂等键）
        if not self._dup_done:
            self._dup_done = True
            return self._call("submit_refund",
                              {"order_id": order_id, "amount": amount, "reason": reason})

        return {"content": f"已为您办理退款 {amount:.2f} 元，资金将原路退回，"
                           "预计 1-3 个工作日到账。",
                "tool_calls": [], "usage": {}}

    # ---------------------------------------------------------- 辅助
    @staticmethod
    def _reason_from(text: str) -> str:
        return text

    @staticmethod
    def _call(name: str, args: dict) -> dict:
        return {"content": "", "tool_calls": [{"name": name, "args": args}], "usage": {}}


def build_llm(provider: str, **kw: Any):
    if provider == "openai":
        return OpenAICompatible(kw.get("base_url"), kw.get("model"), kw.get("api_key"))
    if provider == "ollama":
        return Ollama(kw.get("model"), kw.get("base_url"))
    if provider == "simulator":
        return Simulator(kw.get("profile", "careful"))
    raise LLMError(f"未知 provider: {provider}")
