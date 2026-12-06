"""search_title + its trigram index, without blocking writes to the search index.

The field is nullable and has no default, so ADD COLUMN only changes the catalogue:
no table rewrite, a split-second lock. The index is built with CREATE INDEX
CONCURRENTLY: reads and writes go on while it is built. That cannot run inside a
transaction, hence ``atomic = False``. If the build is interrupted, PostgreSQL
leaves an INVALID index behind: drop it (DROP INDEX CONCURRENTLY
gsi_search_title_trgm) and run the migration again.
"""

import django.contrib.postgres.indexes
from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class AddIndexConcurrentlyOnPostgres(AddIndexConcurrently):
    """SQLite (the default test database) has neither trigram indexes nor CONCURRENTLY."""

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor == "postgresql":
            super().database_forwards(app_label, schema_editor, from_state, to_state)

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor == "postgresql":
            super().database_backwards(app_label, schema_editor, from_state, to_state)


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("movies", "0060_savedplaylist"),
    ]

    operations = [
        migrations.AddField(
            model_name="globalsearchindex",
            name="search_title",
            field=models.TextField(blank=True, null=True),
        ),
        AddIndexConcurrentlyOnPostgres(
            model_name="globalsearchindex",
            index=django.contrib.postgres.indexes.GinIndex(
                fields=["search_title"], name="gsi_search_title_trgm", opclasses=["gin_trgm_ops"],
            ),
        ),
    ]
