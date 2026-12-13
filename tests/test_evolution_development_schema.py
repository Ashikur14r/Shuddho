"""The optional development table must never change the application schema."""
import pytest

sa = pytest.importorskip("sqlalchemy")
pytest.importorskip("alembic")
from alembic.migration import MigrationContext
from alembic.operations import Operations

from services.coworker.models import Account, Base


def test_development_ddl_is_explicit_and_reversible():
    assert "cw_evolution_experiments" not in Base.metadata.tables
    from services.coworker import evolution_schema as schema

    table = schema.EvolutionExperiment.__table__
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        Account.__table__.create(conn)
        operations = Operations(MigrationContext.configure(conn))
        assert not sa.inspect(conn).has_table(table.name)
        schema.upgrade(operations)
        inspector = sa.inspect(conn)
        assert {c["name"] for c in inspector.get_columns(table.name)} == set(table.c.keys())
        assert inspector.get_foreign_keys(table.name)[0]["referred_table"] == Account.__tablename__
        assert inspector.get_unique_constraints(table.name)[0]["column_names"] == ["owner_id", "event_digest"]
        assert inspector.get_check_constraints(table.name)[0]["sqltext"] == schema.STATE_CHECK
        with pytest.raises(sa.exc.OperationalError):
            schema.upgrade(operations)
        schema.downgrade(operations)
        assert not sa.inspect(conn).has_table(table.name)
        assert sa.inspect(conn).has_table(Account.__tablename__)
