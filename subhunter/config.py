"""环境变量配置（AGENTS.md §6）。所有阈值集中在此，禁止散落魔法数字。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from . import llm_settings

ENV_BASE_URL = "SUBHUNTER_LLM_BASE_URL"
ENV_API_KEY = "SUBHUNTER_LLM_API_KEY"
ENV_MODEL = "SUBHUNTER_LLM_MODEL"
ENV_MODEL_CHEAP = "SUBHUNTER_LLM_MODEL_CHEAP"
ENV_DB_PATH = "SUBHUNTER_DB_PATH"

DEFAULT_DB_PATH = Path.home() / ".local" / "share" / "subhunter" / "subhunter.db"

# 规则阈值（AGENTS.md §5：绝对值或比例可调）
PRICE_HIKE_MIN_RATIO = 0.05  # 相邻两期涨幅 ≥5% 且…
PRICE_HIKE_MIN_ABS_CENTS = 100  # …且 ≥1.00 元，视为涨价
DUPLICATE_WINDOW_HOURS = 24  # 同商户同金额 24h 内重复
IDLE_AMOUNT_TOLERANCE_RATIO = Fraction(3, 100)  # 以中位数为基准，允许 ±3% 汇率波动
IDLE_AMOUNT_TOLERANCE_MIN_CENTS = 50
CANCEL_GRACE_DAYS = 7  # 退订落地后允许的到账宽限（商家扣款在途/周期收尾）
IDLE_MIN_PERIODS = 3  # 闲置候选：≥3 期且账单内无使用信号（AGENTS.md §5）
RENEWAL_SOON_DAYS = 3  # `today`：3 日内将扣费

ENV_KNOWLEDGE_DIR = "SUBHUNTER_KNOWLEDGE_DIR"

# LLM 调用追踪（AGENTS.md §10.1 P1-5）：默认关闭，标记文件 / 环境变量任一开启
ENV_LLM_TRACE = "SUBHUNTER_LLM_TRACE"
ENV_TRACE_DIR = "SUBHUNTER_TRACE_DIR"
DEFAULT_TRACE_DIR = Path.home() / ".subhunter" / "trace"


def _resolve_knowledge_dir(package_dir: Path, repo_root: Path) -> Path:
    """知识库默认位置：wheel 安装读随包副本，源码树读仓库根 knowledge/。

    wheel 由 pyproject 的 force-include 把仓库根 knowledge/ 放进
    subhunter/knowledge/；源码树没有该目录，自然回落到仓库根。
    """
    packaged = package_dir / "knowledge"
    return packaged if packaged.is_dir() else repo_root / "knowledge"


# 知识库随安装包分发（AGENTS.md §4：knowledge/ 一平台一文件，社区可贡献）
DEFAULT_KNOWLEDGE_DIR = _resolve_knowledge_dir(
    Path(__file__).resolve().parent, Path(__file__).resolve().parent.parent
)


@dataclass(frozen=True)
class Config:
    db_path: Path
    llm_base_url: str | None
    llm_api_key: str | None
    llm_model: str | None
    llm_model_cheap: str | None
    knowledge_dir: Path = DEFAULT_KNOWLEDGE_DIR

    @property
    def llm_configured(self) -> bool:
        return bool(self.llm_base_url and self.llm_api_key and self.llm_model)

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Config:
        e = env if env is not None else dict(os.environ)
        saved = llm_settings.read_settings() if env is None else {}

        def value(env_name: str, saved_name: str) -> str | None:
            return e.get(env_name, "").strip() or saved.get(saved_name, "").strip() or None

        db_raw = e.get(ENV_DB_PATH, "").strip()
        knowledge_raw = e.get(ENV_KNOWLEDGE_DIR, "").strip()
        model = value(ENV_MODEL, "model")
        return cls(
            db_path=Path(db_raw).expanduser() if db_raw else DEFAULT_DB_PATH,
            llm_base_url=value(ENV_BASE_URL, "base_url"),
            llm_api_key=value(ENV_API_KEY, "api_key"),
            llm_model=model,
            llm_model_cheap=value(ENV_MODEL_CHEAP, "model_cheap") or model,
            knowledge_dir=(
                Path(knowledge_raw).expanduser() if knowledge_raw else DEFAULT_KNOWLEDGE_DIR
            ),
        )


class LLMNotConfiguredError(RuntimeError):
    """LLM 未配置但被需要。报错必须可操作（AGENTS.md §6）。"""

    MESSAGE = (
        "未配置 LLM。归一化新商户需要调用 API。请设置环境变量：\n"
        f"  export {ENV_BASE_URL}=https://api.deepseek.com/v1"
        "   # 或 GLM/Qwen/Kimi 任一 OpenAI 兼容端点\n"
        f"  export {ENV_API_KEY}=sk-...\n"
        f"  export {ENV_MODEL}=deepseek-flash\n"
        f"  export {ENV_MODEL_CHEAP}=deepseek-flash   # 归一/分类用便宜模型\n"
        "申请指引：DeepSeek https://platform.deepseek.com / 智谱 https://open.bigmodel.cn /"
        " 阿里 https://dashscope.console.aliyun.com / 月之暗面 https://platform.kimi.com\n"
        "提示：不配置 LLM 时，已缓存商户照常归一，仅新商户保持原文。"
    )

    # audit 的降级提示（P2-9）：不阻断、不交互，明说能做什么/跳过什么
    AUDIT_DEGRADED_MESSAGE = (
        "未配置 LLM，将以「确定性规则 only」模式运行（审计不会中断）。\n"
        "  可检测：涨价 / 重复扣费 / 退订后仍扣费 / 疑似闲置线索 / 即将续费\n"
        "  跳过：新商户的 LLM 归一与分类（内置规则与 merchant_cache 照常，其余用原文建台账）\n"
        "  质询与申诉话术退回确定性模板。配置后启用完整功能：\n"
        f"  export {ENV_BASE_URL}=https://api.deepseek.com/v1\n"
        f"  export {ENV_API_KEY}=sk-...\n"
        f"  export {ENV_MODEL}=deepseek-flash\n"
        "  申请 API Key：https://platform.deepseek.com/api_keys"
    )

    def __init__(self) -> None:
        super().__init__(self.MESSAGE)
