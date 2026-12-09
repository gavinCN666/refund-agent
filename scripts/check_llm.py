"""真实模型连通性自检：先花 3 次请求确认链路通，再去跑 50 条评测。

为什么单独写一个：评测要跑 50×2 = 100 条用例，如果 base_url 写错、模型名过期、
或模型不支持 tool calling，直接跑评测会得到一堆看似"模型很笨"的失败数据，
而根因其实是接入配置。所以先做最小验证。

安全约定：**任何情况下都不打印 API Key**；错误信息里若意外包含 Key 会被脱敏。

用法：
    python scripts/check_llm.py
    python scripts/check_llm.py --provider ollama
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from refundagent import llm as llm_mod  # noqa: E402
from refundagent import store, tools  # noqa: E402
from refundagent.envfile import load_env  # noqa: E402
from refundagent.runtime import Agent  # noqa: E402

load_env()


def mask(key: str) -> str:
    if not key:
        return "(未设置)"
    if len(key) <= 8:
        return "***"
    return f"{key[:3]}…{key[-4:]}（长度 {len(key)}）"


def redact(text: str, *secrets: str) -> str:
    for s in secrets:
        if s and len(s) >= 6 and s in text:
            text = text.replace(s, "***REDACTED***")
    return text


def step(title: str) -> None:
    print(f"\n── {title} " + "─" * max(4, 46 - len(title)))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--provider", default="openai", choices=["openai", "ollama"])
    ap.add_argument("--base-url", default=None)
    ap.add_argument("--model", default=None)
    args = ap.parse_args()

    client = llm_mod.build_llm(args.provider, base_url=args.base_url, model=args.model)
    key = getattr(client, "key", "") or ""
    base = getattr(client, "base", "?")
    model = getattr(client, "model", "?")

    print("配置")
    print(f"  provider : {args.provider}")
    print(f"  base_url : {base}")
    print(f"  model    : {model}")
    print(f"  api_key  : {mask(key)}")
    print(f"  thinking : {os.environ.get('LLM_THINKING', '(未设置，用服务端默认)')}")

    if args.provider == "openai" and not key:
        print("\n✗ 未检测到 LLM_API_KEY。")
        print("  请执行：cp .env.example .env  然后编辑 .env 填入 LLM_API_KEY")
        return 2

    # ---------------------------------------------------------- 1. 最小对话
    step("1/3 最小对话（验证 base_url 与鉴权）")
    t0 = time.time()
    try:
        r = client.chat(
            [{"role": "user", "content": "只回复两个字：就绪"}], tools=[])
    except llm_mod.LLMError as e:
        print(f"✗ 请求失败：{redact(str(e), key)}")
        print("  排查顺序：base_url 是否正确 → 模型名是否现役 → Key 是否有效")
        return 1
    print(f"✓ 成功，耗时 {time.time() - t0:.2f}s")
    print(f"  回复：{(r.get('content') or '').strip()[:60]}")
    if r.get("usage"):
        print(f"  usage：{r['usage']}")

    # ---------------------------------------------------------- 2. 工具调用
    step("2/3 工具调用（验证模型支持 tool calling）")
    schemas = tools.tool_schemas("v2")
    t0 = time.time()
    try:
        r = client.chat(
            [{"role": "system", "content": "你是售后退款助手，必须先查订单。"},
             {"role": "user", "content": "订单 ORD-E001 的耳机坏了，我要退款。"}],
            tools=schemas)
    except llm_mod.LLMError as e:
        print(f"✗ 请求失败：{redact(str(e), key)}")
        return 1
    calls = r.get("tool_calls") or []
    print(f"✓ 成功，耗时 {time.time() - t0:.2f}s")
    if not calls:
        print("✗ 模型没有返回 tool_calls —— 它不支持工具调用，或思考模式与 tool_choice 冲突。")
        print("  处理：在 .env 里加 LLM_THINKING=disabled 再试；仍不行就换模型。")
        print(f"  模型原话：{(r.get('content') or '').strip()[:120]}")
        return 1
    names = {s["function"]["name"] for s in schemas}
    for c in calls:
        ok = "✓" if c["name"] in names else "✗ 幻觉工具名"
        print(f"  {ok} {c['name']}({c.get('args')})")
    if any(c["name"] not in names for c in calls):
        print("✗ 模型编造了不存在的工具名，说明该模型 tool calling 可靠性不足。")
        return 1

    # ---------------------------------------------------------- 3. 端到端
    step("3/3 端到端跑一条用例（验证 harness 全链路）")
    store.reset_db()
    agent = Agent(variant="v2", provider=args.provider,
                  base_url=args.base_url, model=args.model)
    t0 = time.time()
    result = agent.run("订单 ORD-E001 耳机有质量问题，坏了，申请退款")
    order = store.get_order("ORD-E001")
    seq = [e["tool"] for e in result["trace"] if e.get("event") == "tool_call"]
    print(f"✓ 完成，耗时 {time.time() - t0:.2f}s，轮次 {result['rounds']}")
    print(f"  状态：{result['status']}")
    print(f"  工具序列：{seq}")
    print(f"  回复：{result['reply'][:80]}")
    print(f"  订单实退：{order['refund_amount'] if order else '?'} 元"
          f"（应为 299.00）")

    print("\n" + "=" * 52)
    if result["status"] == "completed" and order and abs(order["refund_amount"] - 299.0) < 0.01:
        print("全部通过 ✓  现在可以跑评测：")
        print(f"  python -m evals.run_eval --provider {args.provider} --variants v1,v2")
        return 0
    print("链路通了，但端到端结果不符预期 —— 这属于模型能力问题，正是评测要量化的对象。")
    print("可以照常跑评测：")
    print(f"  python -m evals.run_eval --provider {args.provider} --variants v1,v2")
    return 0


if __name__ == "__main__":
    sys.exit(main())
