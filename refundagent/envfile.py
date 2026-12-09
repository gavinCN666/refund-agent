"""零依赖 .env 加载器（只用标准库）。

为什么需要它：API Key 应该只存在于本机文件里 —— 不进对话记录、不进 shell 历史、
不进 git（.gitignore 已忽略 .env）。真实环境变量优先级更高，不会被 .env 覆盖，
所以 CI / docker 里用环境变量注入的行为不受影响。

用法：
    1. cp .env.example .env
    2. 编辑 .env 填入 LLM_API_KEY
    3. 正常运行即可（llm.py 导入时会自动加载）

自检（不会打印 Key 本身）：
    python -m refundagent.envfile
"""

from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = ROOT / ".env"

# 只关心这几个键的自检结果，避免把无关变量带进模型层
_KNOWN_KEYS = ("LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL",
               "OLLAMA_BASE", "OLLAMA_MODEL")


def _parse(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        if "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        if not key:
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        out[key] = val
    return out


def load_env(path: Path | None = None, override: bool = False) -> dict[str, str]:
    """读取 .env 并写入 os.environ，返回本次实际生效的键值。

    override=False（默认）：已存在的环境变量优先，.env 只做补充。
    文件不存在时静默跳过 —— 没有 Key 的用户本来就该能跑模拟器。
    """
    p = Path(path) if path else ENV_PATH
    if not p.is_file():
        return {}
    try:
        parsed = _parse(p.read_text(encoding="utf-8"))
    except OSError:
        return {}
    applied: dict[str, str] = {}
    for k, v in parsed.items():
        if not override and k in os.environ:
            continue
        os.environ[k] = v
        applied[k] = v
    return applied


def _mask(key: str) -> str:
    v = os.environ.get(key, "")
    if not v:
        return "(未设置)"
    if len(v) <= 8:
        return "***"
    return f"{v[:3]}…{v[-4:]}（长度 {len(v)}）"


def status() -> dict[str, str]:
    """返回脱敏后的配置状态，供自检与排错使用。"""
    return {k: _mask(k) for k in _KNOWN_KEYS}


if __name__ == "__main__":
    applied = load_env()
    print(f".env 路径: {ENV_PATH}")
    print(f"是否存在: {'是' if ENV_PATH.is_file() else '否（将使用模拟器或已有环境变量）'}")
    print(f"本次从 .env 写入的键: {sorted(applied) or '无'}")
    print()
    for k, v in status().items():
        print(f"  {k:<14} {v}")
