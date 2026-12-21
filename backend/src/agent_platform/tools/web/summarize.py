"""LLM-based summarization for oversized fetched pages.

Uses the default LLM model configured in the admin console. Any failure
(no model configured, API error) returns None so the caller can fall
back to plain truncation.
"""

from __future__ import annotations

from uuid import UUID

import structlog
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from agent_platform.db.connection import get_session_factory
from agent_platform.db.models import LLMModel
from agent_platform.llm import LLMMessage, create_provider
from agent_platform.llm.catalog import available_model_filter

logger = structlog.get_logger()

_PROMPT = """请把以下网页正文压缩为不超过 {max_chars} 字符的中文摘要。
要求：
- 保留关键事实、数据、结论和重要细节，去除导航、广告、样板文本
- 保持原文的信息结构（分节/列表），直接输出摘要，不要加"以下是摘要"之类的前缀

网页正文：
{text}"""


async def summarize_content(text: str, max_chars: int, tenant_id: UUID) -> str | None:
    """Summarize text to fit max_chars using the tenant's default LLM. None on failure."""
    try:
        factory = get_session_factory()
        async with factory() as db:
            result = await db.execute(
                select(LLMModel)
                .options(selectinload(LLMModel.provider))
                .where(LLMModel.is_default, available_model_filter(tenant_id))
                .limit(1)
            )
            model = result.scalar_one_or_none()

        if not model or not model.provider:
            logger.warning("web summary skipped: no default LLM model configured")
            return None

        provider = create_provider(
            tenant_id=tenant_id,
            provider=model.provider.provider_type,
            model=model.model_name,
            base_url=model.provider.base_url,
            api_key=model.provider.api_key_encrypted,
            service_tier=model.service_tier,
            extra_request_params=model.extra_request_params,
        )
        # Keep the prompt itself within a sane size — summarize in one shot.
        # temperature 不显式传入：部分模型（如 k3）只允许默认值，硬编码会被网关 400 拒绝
        prompt = _PROMPT.format(max_chars=max_chars, text=text[:60000])
        response = await provider.complete(
            messages=[LLMMessage(role="user", content=prompt)],
            max_tokens=max_chars * 2,
        )
        summary = response.content.strip()
        if not summary:
            return None
        if len(summary) > max_chars:
            summary = summary[:max_chars]
        return summary
    except Exception:
        logger.exception("web page summarization failed, falling back to truncation")
        return None
