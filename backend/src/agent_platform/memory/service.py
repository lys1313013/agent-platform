"""MemoryService — CRUD, search, and auto-extraction for the 3-layer memory system."""

from __future__ import annotations

import copy
import json
import re
from uuid import UUID

import rjieba
import structlog
from sqlalchemy import func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_platform.core.execution_scope import (
    bind_execution_scope,
    resolve_background_tenant,
)
from agent_platform.db.models import Memory
from agent_platform.llm.catalog import available_model_filter
from agent_platform.memory.history import record_change, snapshot
from agent_platform.memory.scope import memory_tenant

logger = structlog.get_logger()


def _dedupe_threshold_from_settings() -> float:
    """Read the memory dedupe threshold from app settings (lazy import avoids cycle)."""
    from agent_platform.core.config import settings

    return settings.agent.memory_dedupe_threshold


def _merge_meta(old: dict, new: dict) -> dict:
    """Merge incoming meta into existing meta for an updated memory.

    ``tags`` are unioned and de-duplicated (order-preserving); ``source_session``
    is appended only when not already present. Other keys are overwritten by the
    incoming value.
    """
    merged = copy.deepcopy(old)
    for key, value in new.items():
        if key == "tags":
            merged[key] = list(dict.fromkeys([*(merged.get("tags") or []), *value]))
        elif key == "source_session":
            # 兼容已有值可能是字符串(旧路径 str(session_id))或列表
            existing = merged.get("source_session")
            sessions = existing if isinstance(existing, list) else ([existing] if existing else [])
            for item in value if isinstance(value, list) else [value]:
                if item and item not in sessions:
                    sessions.append(item)
            merged[key] = sessions
        else:
            merged[key] = value
    return merged


async def resolve_tenant_id(db: AsyncSession, user_id: UUID) -> UUID:
    """Return the tenant pinned by the authorized caller."""
    return memory_tenant()


async def create_default_provider_for_user(user_id: UUID, temperature: float | None = None):
    """Resolve the tenant's default LLM model for a user and build a provider.

    Returns None when the user or an active default model is missing.
    Creates its own short-lived DB session — safe for background tasks.

    temperature 默认不传：部分模型（如 k3）只允许默认值，硬编码会被网关 400 拒绝。
    """
    from sqlalchemy.orm import selectinload

    from agent_platform.db.connection import get_session_factory
    from agent_platform.db.models import LLMModel
    from agent_platform.llm import create_provider

    factory = get_session_factory()
    async with factory() as db:
        tenant_id = memory_tenant()
        result = await db.execute(
            select(LLMModel)
            .options(selectinload(LLMModel.provider))
            .where(LLMModel.is_default, available_model_filter(tenant_id))
            .limit(1)
        )
        model = result.scalar_one_or_none()

    if not model or not model.provider:
        logger.warning("没有可用的默认模型")
        return None

    return create_provider(
        tenant_id=tenant_id, user_id=user_id,
        provider=model.provider.provider_type,
        model=model.model_name,
        base_url=model.provider.base_url,
        api_key=model.provider.api_key_encrypted,
        temperature=temperature,
        service_tier=model.service_tier,
        extra_request_params=model.extra_request_params,
    )


def memory_scope(model, agent_id: UUID | None, include_shared: bool = False, *, tenant_id: UUID | None = None):
    """Scope is orthogonal to L1/L2/L3; never includes another agent's records."""
    exact = model.agent_id == agent_id
    agents = or_(model.agent_id.is_(None), exact) if include_shared else exact
    return (model.tenant_id == memory_tenant(tenant_id)) & agents


class MemoryService:
    """
    Stateless memory service — all methods take an explicit db session and user_id.

    Layers:
        L1 (常驻上下文): Loaded every conversation, full injection.
        L2 (长期记忆):   Retrieved by relevance (pg_trgm similarity), Top-K.
        L3 (情景记忆):   Daily summaries, retrieved by relevance + recency.
    """

    # ---- Tokenization ----

    @staticmethod
    def _tokenize(text: str) -> str:
        """Tokenize text with jieba, filter noise tokens, return space-separated string."""
        tokens = rjieba.cut(text)
        tokens = [
            t.strip()
            for t in tokens
            if t.strip() and not t.strip().isspace() and any(c.isalnum() for c in t.strip())
        ]
        return " ".join(tokens)

    # ---- CRUD ----

    @staticmethod
    async def list_memories(
        db: AsyncSession,
        user_id: UUID,
        layer: str | None = None,
        limit: int = 50,
        offset: int = 0,
        agent_id: UUID | None = None,
    ) -> list[Memory]:
        """List memories for a user, optionally filtered by layer."""
        stmt = (
            select(Memory)
            .where(Memory.user_id == user_id, memory_scope(Memory, agent_id))
            .order_by(Memory.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
        if layer:
            stmt = stmt.where(Memory.layer == layer)
        result = await db.execute(stmt)
        return list(result.scalars().all())

    @staticmethod
    async def get_memory(
        db: AsyncSession,
        memory_id: UUID,
        user_id: UUID,
    ) -> Memory | None:
        """Get a single memory by ID with ownership check."""
        result = await db.execute(
            select(Memory).where(Memory.id == memory_id, Memory.user_id == user_id, Memory.tenant_id == memory_tenant())
        )
        return result.scalar_one_or_none()

    @staticmethod
    async def create_memory(
        db: AsyncSession,
        user_id: UUID,
        layer: str,
        content: str,
        meta: dict | None = None,
        tenant_id: UUID | None = None,
        agent_id: UUID | None = None,
    ) -> Memory:
        """Create a new memory. Auto-generates search_vec via jieba tokenization."""
        search_vec = MemoryService._tokenize(content)
        memory = Memory(
            user_id=user_id,
            agent_id=agent_id,
            tenant_id=memory_tenant(tenant_id),
            layer=layer,
            content=content,
            search_vec=search_vec,
            meta=meta or {},
        )
        db.add(memory)
        await db.flush()
        await db.refresh(memory)  # re-fetch server-generated timestamps to avoid MissingGreenlet
        await record_change(db, user_id, "create", {}, [memory])
        return memory

    @staticmethod
    async def create_or_update_memory(
        db: AsyncSession,
        user_id: UUID,
        layer: str,
        content: str,
        meta: dict | None = None,
        tenant_id: UUID | None = None,
        dedupe_threshold: float | None = None,
        agent_id: UUID | None = None,
    ) -> tuple[Memory, str]:
        """
        Create a memory, or update a near-duplicate instead of inserting a copy.

        Compares against the user's existing memories in the SAME layer and agent scope via
        pg_trgm similarity. When the best match exceeds ``dedupe_threshold``
        (defaults to ``AgentSettings.memory_dedupe_threshold``), that row is
        updated in place (content replaced, meta merged) and
        ``(memory, "updated")`` is returned; otherwise a new row is inserted
        and ``(memory, "created")`` is returned.

        Legacy text-based policy, now used for L3 summaries. Automatic L1/L2
        writes use reconciliation.reconcile_memory to avoid destructive lexical
        matches. Explicit creation keeps using create_memory.
        """
        threshold = (
            dedupe_threshold
            if dedupe_threshold is not None
            else _dedupe_threshold_from_settings()
        )
        search_vec = MemoryService._tokenize(content)

        existing = await MemoryService._find_top_similar(
            db, user_id, layer, search_vec, threshold, agent_id=agent_id, tenant_id=tenant_id
        )
        if existing is not None:
            before = {str(existing.id): snapshot(existing)}
            existing.content = content
            existing.search_vec = search_vec
            if meta is not None:
                existing.meta = _merge_meta(existing.meta or {}, meta)
            await record_change(db, user_id, "automatic_update", before, [existing])
            await db.refresh(existing)
            return existing, "updated"

        memory = await MemoryService.create_memory(
            db, user_id, layer, content, meta=meta, tenant_id=tenant_id, agent_id=agent_id,
        )
        return memory, "created"

    @staticmethod
    async def _find_top_similar(
        db: AsyncSession,
        user_id: UUID,
        layer: str,
        search_vec: str,
        threshold: float,
        agent_id: UUID | None = None,
        tenant_id: UUID | None = None,
    ) -> Memory | None:
        """Return the user's most similar memory in ``layer`` above ``threshold``, if any."""
        if not search_vec:
            return None
        sim_score = func.similarity(Memory.search_vec, search_vec).label("score")
        result = await db.execute(
            select(Memory, sim_score)
            .where(
                Memory.user_id == user_id,
                Memory.layer == layer,
                memory_scope(Memory, agent_id, tenant_id=tenant_id),
                Memory.search_vec.isnot(None),
                func.similarity(Memory.search_vec, search_vec) > threshold,
            )
            .order_by(sim_score.desc())
            .limit(1)
        )
        row = result.first()
        return row.Memory if row is not None else None

    @staticmethod
    async def update_memory(
        db: AsyncSession,
        memory_id: UUID,
        user_id: UUID,
        content: str | None = None,
        layer: str | None = None,
        meta: dict | None = None,
        agent_id: UUID | None = None,
        set_agent: bool = False,
        expected_version: int | None = None,
    ) -> Memory | None:
        """Update an existing memory. Re-tokenizes search_vec if content changes."""
        memory = await MemoryService.get_memory(db, memory_id, user_id)
        if not memory:
            return None

        if expected_version is not None and memory.version != expected_version:
            from fastapi import HTTPException
            raise HTTPException(409, "记忆已被更新，请刷新后再纠错")
        before = {str(memory.id): snapshot(memory)}
        if set_agent:
            memory.agent_id = agent_id
        if content is not None and content != memory.content:
            memory.content = content
            memory.search_vec = MemoryService._tokenize(content)
        if layer is not None:
            memory.layer = layer
        if meta is not None:
            memory.meta = meta

        await record_change(db, user_id, "edit", before, [memory])
        await db.refresh(memory)
        return memory

    @staticmethod
    async def delete_memory(
        db: AsyncSession,
        memory_id: UUID,
        user_id: UUID,
    ) -> bool:
        """Delete a memory. Returns True if deleted, False if not found."""
        memory = await MemoryService.get_memory(db, memory_id, user_id)
        if not memory:
            return False
        await record_change(db, user_id, "delete", {str(memory.id): snapshot(memory)}, [], [memory])
        return True

    @staticmethod
    async def delete_memories(
        db: AsyncSession,
        user_id: UUID,
        memory_ids: list[UUID],
    ) -> int:
        """Batch delete memories owned by a user. Returns number deleted."""
        if not memory_ids:
            return 0
        rows = list((await db.scalars(select(Memory).where(
            Memory.user_id == user_id, Memory.tenant_id == memory_tenant(), Memory.id.in_(memory_ids)).order_by(Memory.id).with_for_update())).all())
        if rows:
            await record_change(db, user_id, "delete", {str(row.id): snapshot(row) for row in rows}, [], rows)
        return len(rows)

    # ---- Search ----

    @staticmethod
    async def search_memories(
        db: AsyncSession,
        user_id: UUID,
        query: str,
        layers: list[str] | None = None,
        top_k: int = 5,
        threshold: float = 0.1,
        agent_id: UUID | None = None,
        include_shared: bool = True,
    ) -> list[tuple[Memory, float]]:
        """
        Search memories using pg_trgm similarity on jieba-tokenized search_vec.

        Returns list of (Memory, similarity_score) tuples sorted by relevance desc.

        Wildcard queries ('*', '%', or whitespace-only) return all memories
        sorted by most recently created.
        """
        stripped_query = query.strip()
        is_wildcard = not stripped_query or stripped_query in ("*", "%")

        if is_wildcard:
            # Browse-all mode: return all memories without similarity filter
            stmt = (
                select(Memory, literal(1.0).label("score"))
                .where(Memory.user_id == user_id, memory_scope(Memory, agent_id, include_shared))
                .order_by(Memory.created_at.desc())
                .limit(top_k)
            )
            if layers:
                stmt = stmt.where(Memory.layer.in_(layers))

            result = await db.execute(stmt)
            return [(row.Memory, 1.0) for row in result]

        tokenized_query = MemoryService._tokenize(query)
        if not tokenized_query:
            return []

        sim_score = func.similarity(Memory.search_vec, tokenized_query).label("score")
        from agent_platform.core.text_search import trigram_match

        match = await trigram_match(db, Memory.search_vec, tokenized_query, threshold)

        stmt = (
            select(Memory, sim_score)
            .where(
                Memory.user_id == user_id,
                memory_scope(Memory, agent_id, include_shared),
                Memory.search_vec.isnot(None),
                match,
            )
            .order_by(sim_score.desc())
            .limit(top_k)
        )
        if layers:
            stmt = stmt.where(Memory.layer.in_(layers))

        result = await db.execute(stmt)
        return [(row.Memory, float(row.score)) for row in result]

    # ---- Chat Integration ----

    @staticmethod
    async def get_memories_for_prompt(
        db: AsyncSession,
        user_id: UUID,
        user_message: str,
        top_k: int = 5,
        agent_id: UUID | None = None,
    ) -> dict:
        """
        Get memories to inject into the system prompt.

        Returns dict:
            l1_memories: list[Memory] — all L1 memories (always loaded)
            l2_memories: list[Memory] — top-K by relevance
            l3_memories: list[Memory] — top-K by relevance + recency
            daily_memories: list[DailyMemory] — mentioned dates, else today + yesterday
        """
        # L1: Load ALL L1 memories (always present)
        l1_result = await db.execute(
            select(Memory)
            .where(Memory.user_id == user_id, Memory.layer == "L1", memory_scope(Memory, agent_id, True))
            .order_by(Memory.created_at.desc())
        )
        l1_memories = list(l1_result.scalars().all())

        # L2: Search by relevance, top-K
        l2_results = await MemoryService.search_memories(
            db, user_id, user_message, layers=["L2"], top_k=top_k, agent_id=agent_id
        )
        l2_memories = [m for m, _score in l2_results]

        # L3: Relevance + recency (half relevant, half recent, deduplicated)
        half_k = max(top_k // 2, 1)
        l3_relevant = await MemoryService.search_memories(
            db, user_id, user_message, layers=["L3"], top_k=half_k, agent_id=agent_id
        )
        l3_recent_result = await db.execute(
            select(Memory)
            .where(Memory.user_id == user_id, Memory.layer == "L3", memory_scope(Memory, agent_id, True))
            .order_by(Memory.created_at.desc())
            .limit(half_k)
        )
        l3_recent = list(l3_recent_result.scalars().all())

        # Deduplicate by ID
        seen_ids: set[UUID] = set()
        l3_memories: list[Memory] = []
        for m, _score in l3_relevant:
            if m.id not in seen_ids:
                l3_memories.append(m)
                seen_ids.add(m.id)
        for m in l3_recent:
            if m.id not in seen_ids:
                l3_memories.append(m)
                seen_ids.add(m.id)

        # Daily: mentioned dates (精确查) or recent days — deferred import, daily.py
        # imports MemoryService so a top-level import would be circular
        from agent_platform.memory.daily import DailyMemoryService

        daily_memories = await DailyMemoryService.get_for_prompt(db, user_id, user_message, agent_id=agent_id)

        return {
            "l1_memories": l1_memories,
            "l2_memories": l2_memories,
            "l3_memories": l3_memories[:top_k],
            "daily_memories": daily_memories,
        }

    # ---- Auto Extraction ----

    @staticmethod
    async def extract_memories_from_conversation(
        user_id: UUID,
        session_id: UUID,
        messages: list[dict],
        agent_id: UUID | None = None,
        tenant_id: UUID | None = None,
    ) -> list[Memory]:
        """
        Background task: use LLM to extract noteworthy info from a conversation.

        Creates its own DB session and LLM provider internally.
        Errors are logged but never propagated.
        """
        try:
            from agent_platform.db.connection import get_session_factory
            from agent_platform.db.models import Session

            async with get_session_factory()() as scope_db:
                if await scope_db.scalar(select(Session.browser_private).where(Session.id == session_id, Session.user_id == user_id)):
                    return []
                if agent_id is None:
                    agent_id = await scope_db.scalar(select(Session.agent_id).where(
                        Session.id == session_id, Session.user_id == user_id, Session.browser_private.is_(False),
                    ))
                tenant_id = await resolve_background_tenant(
                    scope_db, user_id, tenant_id=tenant_id, agent_id=agent_id, session_id=session_id,
                )
            with bind_execution_scope(user_id, tenant_id, agent_id=agent_id):
                from agent_platform.db.connection import current_user_id, get_session_factory
                from agent_platform.memory.reconciliation import reconcile_memory

                factory = get_session_factory()
                async with factory() as db:
                    current_user_id.set(str(user_id))
                    await db.execute(select(func.set_config("app.current_user_id", str(user_id), True)))
                    existing = await db.scalars(select(Memory).where(
                        Memory.user_id == user_id,
                        memory_scope(Memory, agent_id),
                        Memory.layer.in_(["L1", "L2"]),
                    ).order_by(Memory.updated_at.desc()).limit(40))
                    existing_contents = [m.content for m in existing.all()]

                # 1. Render extraction prompt
                from agent_platform.core.prompt import _env

                template = _env.get_template("memory_writer.j2")
                prompt_text = template.render(messages=messages, existing_memories=existing_contents)

                # 2. Call LLM (non-streaming; temperature 不传，避免网关拒绝)
                from agent_platform.llm import LLMMessage

                provider = await create_default_provider_for_user(user_id)
                if provider is None:
                    logger.warning("没有可用的默认模型，跳过记忆提取")
                    return []

                response = await provider.complete(
                    messages=[LLMMessage(role="user", content=prompt_text)],
                    max_tokens=2000,
                )

                # 3. Parse structured output (JSON)
                raw_content = response.content or ""
                # Strip markdown code fences if LLM includes them
                raw_content = re.sub(r"^```(?:json)?\s*", "", raw_content.strip())
                raw_content = re.sub(r"\s*```$", "", raw_content.strip())

                extracted = json.loads(raw_content)

                # 4. Reconcile against current DB state, not the extraction snapshot.
                async with factory() as db:
                    # Set RLS context for background task (set_config supports parameterized queries)
                    current_user_id.set(str(user_id))
                    await db.execute(
                        select(func.set_config("app.current_user_id", str(user_id), True))
                    )

                    created: list[Memory] = []

                    for item in extracted.get("l2_memories", [])[:5]:
                        content = item.get("content", "").strip()
                        if not content:
                            continue
                        mem, action = await reconcile_memory(
                            db,
                            user_id,
                            "L2",
                            content=content,
                            agent_id=agent_id,
                            meta={
                                "tags": item.get("tags", []),
                                "source_session": str(session_id),
                            },
                        )
                        await db.commit()  # Release the scope lock before the next model call.
                        created.append(mem)
                        if action in {"updated", "merged", "skipped"}:
                            logger.info(
                                "memory_extraction_deduped",
                                layer="L2",
                                memory_id=str(mem.id),
                            )

                    summary = extracted.get("l3_summary", "").strip()
                    if summary:
                        mem, action = await reconcile_memory(
                            db,
                            user_id,
                            "L3",
                            content=summary,
                            agent_id=agent_id,
                            meta={"source_session": str(session_id)},
                        )
                        created.append(mem)
                        if action in {"updated", "merged", "skipped"}:
                            logger.info(
                                "memory_extraction_deduped",
                                layer="L3",
                                memory_id=str(mem.id),
                            )

                    await db.commit()
                    logger.info(
                        "memory_extraction_complete",
                        count=len(created),
                        session_id=str(session_id),
                    )
                    return created

        except Exception as e:
            logger.error(
                "memory_extraction_failed",
                error=str(e),
                session_id=str(session_id),
                exc_info=True,
            )
            return []
