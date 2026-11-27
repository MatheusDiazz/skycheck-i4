"""Alembic environment: URL from DATABASE_URL (or `-x url=...`), models from skycheck.store.db."""

from alembic import context
from skycheck.config import get_settings
from skycheck.store.db import Base, make_engine

target_metadata = Base.metadata


def run_migrations_online() -> None:
    engine = make_engine(get_settings(), context.get_x_argument(as_dictionary=True).get("url"))
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


def run_migrations_offline() -> None:
    context.configure(
        url=get_settings().database_url, target_metadata=target_metadata, literal_binds=True
    )
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
