"""Заполнение локальной учебной книги готовыми текстами без сети."""

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from config_data.config import ROOT, Config, validate_test_database
from database.models import Cookbook, CookbookTranslation
from database.orm_cookbook_translations import (
    RecipeSource,
    RecipeTranslation,
    orm_copy_legacy_english_translations,
    orm_save_translations,
    recipe_source_hash,
)

from .demo_bot import DemoError
from .demo_cookbook_data import (
    DEMO_SEED,
    DemoRecipe,
    generate_demo_recipes,
    seeded_demo_texts,
)

FIXTURE = ROOT / "local_testing/testing/fixtures/recipes.json"


def local_sqlite(config: Config) -> str:
    """Разрешает только существующую локальную SQLite тестового бота."""
    url = make_url(config.database_url)
    folder = (ROOT / "local_testing/data").resolve()
    path = Path(url.database or "").resolve()
    if (
        not config.test_mode
        or url.drivername != "sqlite+aiosqlite"
        or url.query
        or folder not in path.parents
        or not path.is_file()
    ):
        raise DemoError("Для фикстур нужна существующая локальная тестовая SQLite.")
    return config.database_url


def _fixtures() -> list[dict[str, Any]]:
    """Читает пять исходных учебных записей локального проекта."""
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _fixture_texts(number: int) -> dict[str, tuple[str, str]]:
    """Возвращает готовые переводы простой карточки фикстуры."""
    return {
        "en": (
            f"Test recipe {number}",
            f"Sample description for test recipe {number}.",
        ),
        "es": (
            f"Receta de prueba {number}",
            f"Descripción de ejemplo para la receta de prueba {number}.",
        ),
        "uk": (
            f"Тестовий рецепт {number}",
            f"Зразок опису тестового рецепта {number}.",
        ),
    }


async def seed_demo_recipes(config: Config) -> int:
    """Один раз заполняет пустую тестовую книгу без изменения других таблиц."""
    if not config.test_mode:
        raise ValueError("Учебные рецепты разрешены только для тестового Copilot.")
    validate_test_database(config.database_url)
    engine = create_async_engine(config.database_url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(
                CookbookTranslation.__table__.create, checkfirst=True
            )
        async with sessions() as session, session.begin():
            if await session.scalar(select(Cookbook.recipe_id).limit(1)) is not None:
                return 0
            recipes = _fixtures()
            session.add_all(Cookbook(**item) for item in recipes)
            await session.flush()
            session.add_all(
                CookbookTranslation(
                    recipe_id=item["recipe_id"],
                    locale=locale,
                    recipe_name=title,
                    description=description,
                    source_hash=recipe_source_hash(
                        item["recipe_name"], item["description"]
                    ),
                    model="local-test-fixture",
                )
                for number, item in enumerate(recipes, 1)
                for locale, (title, description) in _fixture_texts(number).items()
            )
            return len(recipes)
    finally:
        await engine.dispose()


def _source_fields(recipe: Cookbook | DemoRecipe) -> tuple[str, str, str, str]:
    """Сопоставляет исходный текст и синтетические метки рецепта."""
    return (recipe.recipe_name, recipe.description, recipe.author, recipe.image)


async def seed_demo_translations(config: Config) -> tuple[int, int]:
    """Переносит английский и заполняет только отсутствующие ES/UK демо."""
    engine = create_async_engine(local_sqlite(config))
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(
                CookbookTranslation.__table__.create, checkfirst=True
            )
        async with sessions() as session:
            copied = await orm_copy_legacy_english_translations(session)
            static = {
                (
                    item["recipe_id"], item["recipe_name"], item["description"],
                    item["author"], item["image"],
                ): _fixture_texts(number)
                for number, item in enumerate(_fixtures(), 1)
            }
            generated = {
                _source_fields(recipe): seeded_demo_texts(recipe)
                for recipe in generate_demo_recipes(DEMO_SEED)
            }
            translations = []
            for recipe in await session.scalars(select(Cookbook)):
                fields = _source_fields(recipe)
                texts = static.get((recipe.recipe_id, *fields)) or generated.get(fields)
                if texts is None:
                    continue
                source_hash = recipe_source_hash(recipe.recipe_name, recipe.description)
                for locale in ("es", "uk"):
                    title, description = texts[locale]
                    source = RecipeSource(
                        recipe_id=recipe.recipe_id,
                        recipe_name=recipe.recipe_name,
                        description=recipe.description,
                        source_hash=source_hash,
                        locale=locale,
                    )
                    translations.append(RecipeTranslation(
                        source, title, description, "local-demo-translated-fixture",
                    ))
            result = await orm_save_translations(
                session, translations, only_missing=True
            )
            return copied, result.saved
    finally:
        await engine.dispose()


def main() -> int:
    """Запускает только заполнение переводов проверенной тестовой книги."""
    from .demo_bot import load_test_identity
    from .full_test_bot import load_isolated_config

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--seed-translations", action="store_true", required=True,
        help="Добавить готовые ES/UK, не заменяя существующие переводы.",
    )
    parser.parse_args()
    try:
        token, bot_id, _ = load_test_identity()
        config = load_isolated_config(token, bot_id)
        copied, added = asyncio.run(seed_demo_translations(config))
    except DemoError as error:
        print(str(error), file=sys.stderr)
        return 1
    except Exception as error:
        print(f"Не удалось заполнить переводы: {type(error).__name__}.", file=sys.stderr)
        return 1
    print(f"Перенесено готовых EN: {copied}; добавлено ES/UK: {added}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
