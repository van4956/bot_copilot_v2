"""Локализованные рецепты и атомарная публикация переводов."""

import json
from dataclasses import dataclass
from hashlib import sha256
from itertools import groupby
from typing import Iterable

from sqlalchemy import and_, func, literal, select, update
from sqlalchemy.dialects.postgresql import Insert as PgInsert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import Insert as SQLiteInsert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from common.locales import normalize_locale
from database.models import Cookbook, CookbookEnglish, CookbookTranslation

TRANSLATION_LOCALES = ("en", "es", "uk")


@dataclass(frozen=True)
class RecipeSource:
    """Неизменяемый снимок переводимых русских полей."""

    recipe_id: int
    recipe_name: str
    description: str
    source_hash: str
    locale: str = "en"


@dataclass(frozen=True)
class RecipeTranslation:
    """Перевод конкретного снимка русского рецепта."""

    source: RecipeSource
    recipe_name: str
    description: str
    model: str


@dataclass(frozen=True)
class TranslationPublishResult:
    """Число опубликованных и пропущенных переводов."""

    saved: int = 0
    changed: int = 0
    deleted: int = 0
    created: int = 0


@dataclass(frozen=True)
class LocalizedRecipe:
    """Тексты выбранного языка с общими реквизитами рецепта."""

    recipe_id: int
    recipe_name: str
    author: str | None
    description: str
    price: float
    image: str | None
    translation_revision: str = ""


def recipe_source_hash(recipe_name: str, description: str) -> str:
    """Вычисляет версию только названия и описания."""
    value = json.dumps(
        [recipe_name, description], ensure_ascii=False, separators=(",", ":")
    )
    return sha256(value.encode("utf-8")).hexdigest()


async def orm_translation_plan(
    session: AsyncSession, locales: Iterable[str] = TRANSLATION_LOCALES
) -> tuple[int, list[RecipeSource]]:
    """Считает оригиналы и находит непереведённые пары одним запросом."""
    requested = {locales} if isinstance(locales, str) else set(locales)
    if not requested.issubset(TRANSLATION_LOCALES):
        raise ValueError("Неподдерживаемый язык перевода")
    targets = [locale for locale in TRANSLATION_LOCALES if locale in requested]
    rows = await session.execute(
        select(
            Cookbook.recipe_id, Cookbook.recipe_name, Cookbook.description,
            CookbookTranslation.locale, CookbookTranslation.source_hash,
        )
        .outerjoin(
            CookbookTranslation,
            and_(
                CookbookTranslation.recipe_id == Cookbook.recipe_id,
                CookbookTranslation.locale.in_(targets),
            ),
        )
        .order_by(Cookbook.recipe_id)
    )
    total = 0
    pending = []
    for (recipe_id, name, description), group in groupby(
        rows, key=lambda row: (row.recipe_id, row.recipe_name, row.description)
    ):
        total += 1
        versions = {row.locale: row.source_hash for row in group}
        source_hash = recipe_source_hash(name, description)
        for locale in targets:
            if source_hash != versions.get(locale):
                pending.append(
                    RecipeSource(
                        recipe_id, name, description, source_hash, locale
                    )
                )
    return total, pending


async def orm_list_pending_translations(
    session: AsyncSession, locales: Iterable[str] = ("en",)
) -> list[RecipeSource]:
    """Возвращает пары для перевода; старый вызов без языков выбирает EN."""
    _, pending = await orm_translation_plan(session, locales)
    return pending


async def orm_get_localized_recipes(
    session: AsyncSession, locale: str
) -> list[LocalizedRecipe]:
    """Выбирает перевод именно этой локали, а при его отсутствии — оригинал."""
    target = normalize_locale(locale)
    if target == "ru":
        query = select(Cookbook, literal(None))
    else:
        query = select(Cookbook, CookbookTranslation).outerjoin(
            CookbookTranslation,
            and_(
                CookbookTranslation.recipe_id == Cookbook.recipe_id,
                CookbookTranslation.locale == target,
            ),
        )
    rows = await session.execute(
        query.order_by(Cookbook.recipe_id)
        .execution_options(populate_existing=True)
    )
    recipes = []
    for recipe, translation in rows:
        text = translation if translation is not None else recipe
        language = target if translation is not None else "ru"
        content_hash = recipe_source_hash(text.recipe_name, text.description)
        revision = sha256(f"{language}:{content_hash}".encode()).hexdigest()
        recipes.append(
            LocalizedRecipe(
                recipe_id=recipe.recipe_id,
                recipe_name=text.recipe_name,
                author=recipe.author,
                description=text.description,
                price=recipe.price,
                image=recipe.image,
                translation_revision=revision,
            )
        )
    return recipes


def _validate_translations(translations: list[RecipeTranslation]) -> None:
    """Отклоняет неоднозначные или повреждённые результаты перевода."""
    pairs = [
        (item.source.recipe_id, item.source.locale) for item in translations
    ]
    if len(pairs) != len(set(pairs)):
        raise ValueError("Рецепт и язык указаны в пакете переводов повторно")
    for translation in translations:
        source = translation.source
        if source.locale not in TRANSLATION_LOCALES:
            raise ValueError("Неподдерживаемый язык перевода")
        if source.source_hash != recipe_source_hash(
            source.recipe_name, source.description
        ):
            raise ValueError("Хеш оригинала не соответствует снимку рецепта")
        if (
            not isinstance(translation.recipe_name, str)
            or not translation.recipe_name.strip()
            or len(translation.recipe_name) > 300
        ):
            raise ValueError(
                "Название перевода должно содержать от 1 до 300 символов"
            )
        if (
            not isinstance(translation.description, str)
            or not translation.description.strip()
            or len(translation.description) > 12000
        ):
            raise ValueError(
                "Описание перевода должно содержать от 1 до 12000 символов"
            )
        if (
            not isinstance(translation.model, str)
            or not translation.model.strip()
            or len(translation.model) > 100
        ):
            raise ValueError(
                "Не указана модель перевода или её имя слишком длинное"
            )


def _translation_insert(session: AsyncSession) -> PgInsert | SQLiteInsert:
    """Выбирает вставку с поддержкой конфликта составного ключа."""
    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        return pg_insert(CookbookTranslation)
    if dialect == "sqlite":
        return sqlite_insert(CookbookTranslation)
    raise ValueError("Переводы поддерживают SQLite и PostgreSQL")


async def orm_copy_legacy_english_translations(session: AsyncSession) -> int:
    """Копирует недостающие EN без перезаписи или изменения исходных дат."""
    old = CookbookEnglish
    columns = (
        "recipe_name", "description", "source_hash", "model",
        "created", "updated",
    )
    query = _translation_insert(session).from_select(
        ["recipe_id", "locale", *columns],
        select(
            old.recipe_id, literal("en"),
            *(getattr(old, key) for key in columns),
        ).where(old.recipe_id.in_(select(Cookbook.recipe_id))),
        include_defaults=False,
    )
    query = query.on_conflict_do_nothing(
        index_elements=["recipe_id", "locale"]
    ).returning(CookbookTranslation.recipe_id)
    try:
        copied = len((await session.scalars(query)).all())
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    return copied


async def orm_save_translations(
    session: AsyncSession,
    translations: Iterable[RecipeTranslation],
    *,
    only_missing: bool = False,
) -> TranslationPublishResult:
    """Атомарно публикует пары; при only_missing не заменяет переводы."""
    batch = list(translations)
    _validate_translations(batch)
    if not batch:
        return TranslationPublishResult()
    saved = changed = deleted = created = 0
    try:
        current = {
            recipe.recipe_id: recipe
            for recipe in await session.scalars(
                select(Cookbook)
                .where(
                    Cookbook.recipe_id.in_(
                        {translation.source.recipe_id for translation in batch}
                    )
                )
                .order_by(Cookbook.recipe_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        }
        for translation in batch:
            source = translation.source
            recipe = current.get(source.recipe_id)
            if recipe is None:
                deleted += 1
                continue
            if (
                recipe.recipe_name != source.recipe_name
                or recipe.description != source.description
            ):
                changed += 1
                continue
            values = {
                "recipe_name": translation.recipe_name,
                "description": translation.description,
                "source_hash": source.source_hash,
                "model": translation.model,
            }
            # Проверка внутри вставки нужна и SQLite без SELECT FOR UPDATE.
            same_source = (
                Cookbook.recipe_id == source.recipe_id,
                Cookbook.recipe_name == source.recipe_name,
                Cookbook.description == source.description,
            )
            query = _translation_insert(session).from_select(
                ["recipe_id", "locale", *values],
                select(
                    literal(source.recipe_id),
                    literal(source.locale),
                    *(literal(value) for value in values.values()),
                )
                .select_from(Cookbook)
                .where(*same_source),
            )
            query = query.on_conflict_do_nothing(
                index_elements=["recipe_id", "locale"]
            ).returning(CookbookTranslation.recipe_id)
            if await session.scalar(query) is not None:
                created += 1
                saved += 1
                continue
            if not only_missing:
                # Обновлять перевод можно, только пока совпадает оригинал.
                refresh = (
                    update(CookbookTranslation)
                    .where(
                        CookbookTranslation.recipe_id == source.recipe_id,
                        CookbookTranslation.locale == source.locale,
                        select(Cookbook.recipe_id)
                        .where(*same_source)
                        .exists(),
                    )
                    .values(**values, updated=func.now())
                    .returning(CookbookTranslation.recipe_id)
                )
                if await session.scalar(refresh) is not None:
                    saved += 1
                    continue
            actual = (
                await session.execute(
                    select(Cookbook.recipe_name, Cookbook.description).where(
                        Cookbook.recipe_id == source.recipe_id
                    )
                )
            ).one_or_none()
            if actual is None:
                deleted += 1
            elif tuple(actual) != (source.recipe_name, source.description):
                changed += 1
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    return TranslationPublishResult(
        saved=saved, changed=changed, deleted=deleted, created=created
    )
