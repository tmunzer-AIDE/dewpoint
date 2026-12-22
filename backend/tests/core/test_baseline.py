# SPDX-License-Identifier: Apache-2.0
"""The one migration (`migrations/versions/0001_baseline.py`, running `migrations/baseline.sql`), as the suite's own
database has it applied: every table the models declare exists with the models' columns, and nothing else is a
revision."""

from pathlib import Path

from sqlalchemy import text

from dewpoint.core.models import Base

MIGRATIONS = Path(__file__).parents[2] / "migrations"


def test_the_baseline_is_the_only_revision() -> None:
    assert [p.name for p in sorted((MIGRATIONS / "versions").glob("*.py"))] == ["0001_baseline.py"]
    assert (MIGRATIONS / "baseline.sql").read_text().startswith("-- SPDX-License-Identifier: Apache-2.0\n")


async def test_the_baseline_has_every_table_and_column_the_models_declare(owner_sessionmaker) -> None:
    async with owner_sessionmaker() as s:
        assert (await s.execute(text("select version_num from alembic_version"))).scalars().all() == ["0001"]
        rows = await s.execute(text("select table_name, column_name from information_schema.columns "
                                    "where table_schema = 'public'"))  # fmt: skip
    found: dict[str, set[str]] = {}
    for table, column in rows.all():
        found.setdefault(table, set()).add(column)
    for table in Base.metadata.sorted_tables:
        assert table.name in found, f"the baseline has no table {table.name}"
        missing = {c.name for c in table.columns} - found[table.name]
        assert not missing, f"{table.name} lacks {sorted(missing)} in the baseline"
