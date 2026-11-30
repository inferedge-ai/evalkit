from datetime import UTC, datetime

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from evalkit.contracts.settings import JudgeSettings
from evalkit.db import models
from evalkit.db.locks import lock_name
from evalkit.db.session import tenant_session


class UnknownLlmProvider(KeyError):
    def __init__(self, name: str):
        super().__init__(
            f"unknown LLM provider: {name} — create it with evalkit llm-providers create"
        )


class LlmProviderExists(ValueError):
    pass


class ProviderInUse(ValueError):
    pass


class NotAProviderJudge(ValueError):
    def __init__(self) -> None:
        super().__init__(
            "the default judge names a registered LLM provider (provider), not a base_url"
        )


class LlmProviderView(BaseModel):
    name: str
    base_url: str
    api_type: str
    has_api_key: bool
    archived: bool


def _view(row: models.LlmProvider) -> LlmProviderView:
    return LlmProviderView(
        name=row.name,
        base_url=row.base_url,
        api_type=row.api_type,
        has_api_key=row.api_key_encrypted is not None,
        archived=row.archived_at is not None,
    )


class LlmProviderStore:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession], tenant_id: str):
        self._sessions = session_factory
        self._tenant_id = tenant_id

    def _session(self):
        return tenant_session(self._sessions, self._tenant_id)

    async def _row(self, session: AsyncSession, name: str) -> models.LlmProvider:
        row = await session.scalar(
            select(models.LlmProvider).where(
                models.LlmProvider.tenant_id == self._tenant_id, models.LlmProvider.name == name
            )
        )
        if row is None:
            raise UnknownLlmProvider(name)
        return row

    async def _ensure_settings(self, session: AsyncSession) -> models.TenantSettings:
        await session.execute(
            insert(models.TenantSettings)
            .values(tenant_id=self._tenant_id)
            .on_conflict_do_nothing(index_elements=["tenant_id"])
        )
        return await session.get_one(models.TenantSettings, self._tenant_id)

    async def _judge_provider(self, session: AsyncSession) -> str | None:
        settings = await session.get(models.TenantSettings, self._tenant_id)
        if settings is None or settings.default_judge is None:
            return None
        return settings.default_judge.get("provider")

    async def _check_free(self, session: AsyncSession, name: str, base_url: str) -> None:
        taken = await session.scalar(
            select(models.LlmProvider.name).where(
                models.LlmProvider.tenant_id == self._tenant_id,
                (models.LlmProvider.name == name) | (models.LlmProvider.base_url == base_url),
            )
        )
        if taken is not None:
            raise LlmProviderExists(f"LLM provider exists with that name or base URL: {taken}")

    async def create(
        self, name: str, base_url: str, api_key_encrypted: bytes | None, api_type: str = "openai"
    ) -> LlmProviderView:
        async with self._session() as session:
            await lock_name(session, f"llm-provider:{self._tenant_id}", name)
            await self._check_free(session, name, base_url)
            row = models.LlmProvider(
                tenant_id=self._tenant_id,
                name=name,
                base_url=base_url,
                api_type=api_type,
                api_key_encrypted=api_key_encrypted,
            )
            session.add(row)
            await session.commit()
            return _view(row)

    async def edit(
        self,
        name: str,
        *,
        base_url: str | None = None,
        api_type: str | None = None,
        api_key_encrypted: bytes | None = None,
        clear_api_key: bool = False,
    ) -> LlmProviderView:
        async with self._session() as session:
            row = await self._row(session, name)
            if api_type is not None:
                row.api_type = api_type
            if base_url is not None and base_url != row.base_url:
                row.base_url = base_url
                row.api_key_encrypted = None
            if api_key_encrypted is not None or clear_api_key:
                row.api_key_encrypted = api_key_encrypted
            await session.commit()
            return _view(row)

    async def archive(self, name: str) -> LlmProviderView:
        async with self._session() as session:
            row = await self._row(session, name)
            if await self._judge_provider(session) == row.name:
                raise ProviderInUse(
                    f"{name} is the default judge's provider; set another default judge first"
                )
            row.archived_at = datetime.now(UTC)
            await session.commit()
            return _view(row)

    async def restore(self, name: str) -> LlmProviderView:
        async with self._session() as session:
            row = await self._row(session, name)
            row.archived_at = None
            await session.commit()
            return _view(row)

    async def get(self, name: str) -> LlmProviderView:
        async with self._session() as session:
            return _view(await self._row(session, name))

    async def list_providers(self, include_archived: bool = False) -> list[LlmProviderView]:
        query = (
            select(models.LlmProvider)
            .where(models.LlmProvider.tenant_id == self._tenant_id)
            .order_by(models.LlmProvider.name)
        )
        if not include_archived:
            query = query.where(models.LlmProvider.archived_at.is_(None))
        async with self._session() as session:
            return [_view(row) for row in (await session.scalars(query)).all()]

    async def active_by_base_url(self, base_url: str) -> LlmProviderView | None:
        async with self._session() as session:
            row = await session.scalar(
                select(models.LlmProvider).where(
                    models.LlmProvider.tenant_id == self._tenant_id,
                    models.LlmProvider.base_url == base_url,
                    models.LlmProvider.archived_at.is_(None),
                )
            )
        return _view(row) if row is not None else None

    async def active_endpoint(self, name: str) -> tuple[str, bytes | None, str] | None:
        async with self._session() as session:
            row = await session.scalar(
                select(models.LlmProvider).where(
                    models.LlmProvider.tenant_id == self._tenant_id,
                    models.LlmProvider.name == name,
                    models.LlmProvider.archived_at.is_(None),
                )
            )
        return (row.base_url, row.api_key_encrypted, row.api_type) if row is not None else None

    async def default_judge(self) -> JudgeSettings | None:
        async with self._session() as session:
            row = await session.get(models.TenantSettings, self._tenant_id)
        if row is None or row.default_judge is None:
            return None
        return JudgeSettings.model_validate(row.default_judge)

    async def set_default_judge(self, judge: JudgeSettings) -> JudgeSettings:
        if judge.provider is None:
            raise NotAProviderJudge()
        if await self.active_endpoint(judge.provider) is None:
            raise UnknownLlmProvider(judge.provider)
        async with self._session() as session:
            settings = await self._ensure_settings(session)
            settings.default_judge = judge.model_dump(exclude_none=True)
            await session.commit()
        return judge
