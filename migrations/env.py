from logging.config import fileConfig
from sqlalchemy import engine_from_config, pool
from alembic import context
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from app.models import Base

config = context.config
if config.config_file_name:
    fileConfig(config.config_file_name)

# The URL comes from, in order: `alembic -x url=...` (the migration test, the offline
# PostgreSQL rendering and the CI job), DATABASE_URL (the deployment), then alembic.ini
# (a local SQLite file). Keeping the -x form first means a shell that already exports a
# SQLite DATABASE_URL cannot silently redirect a PostgreSQL run.
_x_args = context.get_x_argument(as_dictionary=True)
_url = _x_args.get("url") or os.environ.get("DATABASE_URL") or config.get_main_option("sqlalchemy.url")
config.set_main_option("sqlalchemy.url", _url)
target_metadata = Base.metadata


def render_item(type_, obj, autogen_context):
    from app.models import GUID

    if type_ == "type" and isinstance(obj, GUID):
        autogen_context.imports.add("from app.models import GUID")
        return "GUID()"
    return False

def run_migrations_offline():
    context.configure(url=config.get_main_option("sqlalchemy.url"), target_metadata=target_metadata, literal_binds=True, render_as_batch=True, render_item=render_item)
    with context.begin_transaction():
        context.run_migrations()

def run_migrations_online():
    connectable = engine_from_config(config.get_section(config.config_ini_section, {}), prefix="sqlalchemy.", poolclass=pool.NullPool)
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata, render_as_batch=True, render_item=render_item)
        with context.begin_transaction():
            context.run_migrations()

if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
