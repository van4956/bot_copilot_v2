"""Проверки безопасного заполнения тестовой книги рецептов."""

import tempfile
import unittest
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from config_data.config import ROOT, Config, DataBase, Redis, TgBot
from database.models import Base, Cookbook, CookbookEnglish, CookbookTranslation
from database.orm_cookbook_translations import (
    orm_list_pending_translations,
    recipe_source_hash,
)

from .demo_cookbook_data import DEMO_SEED, generate_demo_recipes
from .demo_recipes import seed_demo_recipes, seed_demo_translations


class DemoRecipesTest(unittest.IsolatedAsyncioTestCase):
    """Проверяет, что фикстуры не перезаписывают старые записи."""

    async def test_seed_only_empty_test_cookbook(self) -> None:
        """Заполняет книгу и не требует платного перевода готовых рецептов."""
        with tempfile.TemporaryDirectory(dir=ROOT / "local_testing/data") as folder:
            path = Path(folder) / "fixture.sqlite3"
            url = f"sqlite+aiosqlite:///{path.as_posix()}"
            config = Config(TgBot("", ""), DataBase("", ""), Redis(), database_url=url)
            engine = create_async_engine(url)
            try:
                async with engine.begin() as connection:
                    await connection.run_sync(Base.metadata.create_all)
                self.assertEqual(await seed_demo_recipes(config), 5)
                self.assertEqual(await seed_demo_recipes(config), 0)
                sessions = async_sessionmaker(engine)
                async with sessions() as session:
                    count = select(func.count())
                    self.assertEqual(await session.scalar(count.select_from(Cookbook)), 5)
                    self.assertEqual(
                        await session.scalar(count.select_from(CookbookTranslation)), 15
                    )
                    self.assertEqual(
                        await orm_list_pending_translations(
                            session, locales=("en", "es", "uk")
                        ), [],
                    )
                config.mode = "production"
                with self.assertRaises(ValueError):
                    await seed_demo_recipes(config)
            finally:
                await engine.dispose()

    async def test_seed_translations_respects_old_english_and_manual_spanish(self) -> None:
        """Дозаполняет совпадающую фикстуру и оставляет изменённую вне отбора."""
        with tempfile.TemporaryDirectory(dir=ROOT / "local_testing/data") as folder:
            path = Path(folder) / "legacy.sqlite3"
            url = f"sqlite+aiosqlite:///{path.as_posix()}"
            config = Config(TgBot("", ""), DataBase("", ""), Redis(), database_url=url)
            engine = create_async_engine(url)
            try:
                async with engine.begin() as connection:
                    await connection.run_sync(Base.metadata.create_all)
                sessions = async_sessionmaker(engine)
                match, altered = generate_demo_recipes(DEMO_SEED)[:2]
                async with sessions() as session, session.begin():
                    session.add_all(
                        Cookbook(
                            recipe_id=number, recipe_name=source.recipe_name,
                            description=description, author=source.author,
                            price=source.price, image=source.image,
                        )
                        for number, source, description in (
                            (1, match, match.description),
                            (2, altered, "Изменённый вручную рецепт."),
                        )
                    )
                    await session.flush()
                    source_hash = recipe_source_hash(
                        match.recipe_name, match.description
                    )
                    session.add(CookbookEnglish(
                        recipe_id=1, recipe_name="Existing English",
                        description="Keep this ready text.",
                        source_hash=source_hash, model="legacy",
                    ))
                    session.add(CookbookTranslation(
                        recipe_id=1, locale="es", recipe_name="Versión manual",
                        description="Mantener este texto.",
                        source_hash="0" * 64, model="manual",
                    ))
                self.assertEqual(await seed_demo_translations(config), (1, 1))
                self.assertEqual(await seed_demo_translations(config), (0, 0))
                async with sessions() as session:
                    rows = {
                        (row.recipe_id, row.locale): row.recipe_name
                        for row in await session.scalars(select(CookbookTranslation))
                    }
                    self.assertEqual(rows, {
                        (1, "en"): "Existing English", (1, "es"): "Versión manual",
                        (1, "uk"): "Кускус із курагою",
                    })
            finally:
                await engine.dispose()
