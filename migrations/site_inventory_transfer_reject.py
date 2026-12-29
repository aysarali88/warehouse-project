"""Allow an assigned manager's rejection to cancel a draft transfer."""

from sqlalchemy import text

from migrations.site_inventory_migration_utils import (
    qualified,
    record_version,
    require_table_columns,
    resolve_postgres_schema,
)

VERSION = "site-inventory-transfer-reject-v1"
PREVIOUS_VERSIONS = (
    "site-inventory-foundation-v1",
    "site-inventory-rollout-cutover-v1",
    "site-inventory-transfers-v1",
    "site-inventory-site-activation-v1",
    "site-inventory-negative-opening-v1",
    "site-inventory-transfer-approval-v1",
)


def _install_postgres_guard(connection, schema: str) -> None:
    function = qualified(connection, schema, "guard_site_transfer_history")
    transfers = qualified(connection, schema, "site_transfers")
    items = qualified(connection, schema, "site_transfer_items")
    dispatches = qualified(connection, schema, "site_transfer_dispatches")
    approvals = qualified(connection, schema, "site_transfer_approvals")
    existing = connection.execute(text(
        "SELECT pg_get_functiondef(p.oid) FROM pg_proc p "
        "JOIN pg_namespace n ON n.oid=p.pronamespace "
        "WHERE n.nspname=:schema AND p.proname='guard_site_transfer_history' AND p.pronargs=0"
    ), {"schema": schema}).scalar_one_or_none()
    if not existing or "site transfer event history is append-only" not in existing:
        raise RuntimeError("Expected Site Transfer history guard was not found; migration stopped")

    trigger = connection.execute(text(
        "SELECT p.proname, t.tgtype FROM pg_trigger t "
        "JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace "
        "JOIN pg_proc p ON p.oid=t.tgfoid "
        "WHERE n.nspname=:schema AND c.relname='site_transfers' "
        "AND t.tgname='tr_site_transfer_guard' AND NOT t.tgisinternal"
    ), {"schema": schema}).first()
    if not trigger or trigger[0] != "guard_site_transfer_history" or int(trigger[1]) != 27:
        raise RuntimeError("Expected Site Transfer state guard trigger was not found; migration stopped")

    connection.exec_driver_sql(
        f"CREATE OR REPLACE FUNCTION {function}() RETURNS trigger LANGUAGE plpgsql AS $$ "
        "BEGIN "
        "IF TG_TABLE_NAME IN ('site_transfer_dispatches', 'site_transfer_receipts', "
        "'site_transfer_receipt_items', 'site_transfer_corrections') THEN "
        "RAISE EXCEPTION 'site transfer event history is append-only'; END IF; "
        "IF TG_TABLE_NAME = 'site_transfer_items' THEN "
        f"IF EXISTS (SELECT 1 FROM {transfers} t WHERE t.id=OLD.transfer_id AND t.status <> 'draft') THEN "
        "RAISE EXCEPTION 'transfer lines are immutable after draft'; END IF; "
        "IF TG_OP = 'DELETE' THEN RETURN OLD; ELSE RETURN NEW; END IF; END IF; "
        "IF TG_TABLE_NAME = 'site_transfers' THEN "
        "IF TG_OP = 'DELETE' THEN "
        f"IF OLD.status <> 'draft' OR EXISTS (SELECT 1 FROM {dispatches} d WHERE d.transfer_id=OLD.id) THEN "
        "RAISE EXCEPTION 'dispatched transfer history cannot be deleted'; END IF; "
        "RETURN OLD; END IF; "
        "IF OLD.program IS DISTINCT FROM NEW.program OR OLD.from_site_id IS DISTINCT FROM NEW.from_site_id "
        "OR OLD.to_site_id IS DISTINCT FROM NEW.to_site_id OR OLD.reference IS DISTINCT FROM NEW.reference "
        "OR OLD.notes IS DISTINCT FROM NEW.notes OR OLD.created_by IS DISTINCT FROM NEW.created_by "
        "OR OLD.request_token_hash IS DISTINCT FROM NEW.request_token_hash THEN "
        "RAISE EXCEPTION 'transfer identity and lines are immutable'; END IF; "
        "IF OLD.status IS DISTINCT FROM NEW.status AND NOT ("
        "(OLD.status='draft' AND NEW.status='approved') OR "
        f"(OLD.status='draft' AND NEW.status='cancelled' AND EXISTS (SELECT 1 FROM {approvals} a "
        "WHERE a.program=NEW.program AND a.transfer_id=NEW.id AND a.status='rejected')) OR "
        "(OLD.status='approved' AND NEW.status='in_transit') OR "
        "(OLD.status='in_transit' AND NEW.status IN ('partially_received','received','cancelled')) OR "
        "(OLD.status='partially_received' AND NEW.status IN ('partially_received','received','in_transit')) OR "
        "(OLD.status='received' AND NEW.status IN ('partially_received','in_transit'))) THEN "
        "RAISE EXCEPTION 'invalid site transfer state transition'; END IF; "
        "RETURN NEW; END IF; "
        "RETURN NEW; END; $$"
    )


def _install_sqlite_guard(connection) -> None:
    connection.exec_driver_sql("DROP TRIGGER IF EXISTS tr_site_transfer_state_guard")
    connection.exec_driver_sql(
        "CREATE TRIGGER tr_site_transfer_state_guard BEFORE UPDATE OF status ON site_transfers "
        "WHEN OLD.status IS NOT NEW.status AND NOT ("
        "(OLD.status='draft' AND NEW.status='approved') OR "
        "(OLD.status='draft' AND NEW.status='cancelled' AND EXISTS ("
        "SELECT 1 FROM site_transfer_approvals a WHERE a.program=NEW.program "
        "AND a.transfer_id=NEW.id AND a.status='rejected')) OR "
        "(OLD.status='approved' AND NEW.status='in_transit') OR "
        "(OLD.status='in_transit' AND NEW.status IN ('partially_received','received','cancelled')) OR "
        "(OLD.status='partially_received' AND NEW.status IN ('partially_received','received','in_transit')) OR "
        "(OLD.status='received' AND NEW.status IN ('partially_received','in_transit'))) "
        "BEGIN SELECT RAISE(ABORT, 'invalid site transfer state transition'); END"
    )


def migrate(bind, schema: str | None = None) -> dict:
    """Update the guarded state machine without changing transfer records."""
    dialect = bind.dialect.name
    if dialect not in {"postgresql", "sqlite"}:
        raise RuntimeError("Unsupported Site Transfer rejection migration dialect")
    if dialect == "sqlite" and schema not in (None, "", "main"):
        raise RuntimeError("SQLite migration requires its isolated main schema")

    with bind.connect() as connection:
        transaction = connection.begin()
        try:
            schema_name = resolve_postgres_schema(connection, schema) if dialect == "postgresql" else None
            lookup_schema = schema_name or "main"
            require_table_columns(connection, lookup_schema, {
                "site_inventory_schema_versions": {"version", "applied_at"},
                "site_transfers": {"id", "program", "status"},
                "site_transfer_approvals": {"program", "transfer_id", "status"},
            })
            versions_table = (
                qualified(connection, schema_name, "site_inventory_schema_versions")
                if schema_name else "site_inventory_schema_versions"
            )
            recorded = set(connection.execute(text(f"SELECT version FROM {versions_table}")).scalars())
            already_applied = VERSION in recorded
            expected = set(PREVIOUS_VERSIONS) | ({VERSION} if already_applied else set())
            if recorded != expected:
                raise RuntimeError("Transfer rejection migration requires the complete prior Site Inventory migration state")

            if dialect == "postgresql":
                _install_postgres_guard(connection, schema_name)
            else:
                _install_sqlite_guard(connection)
            if not already_applied:
                if schema_name:
                    record_version(connection, schema_name, VERSION)
                else:
                    connection.execute(text(
                        "INSERT INTO site_inventory_schema_versions (version, applied_at) "
                        "VALUES (:version, CURRENT_TIMESTAMP)"
                    ), {"version": VERSION})
            transaction.commit()
        except Exception:
            transaction.rollback()
            raise

    return {"version": VERSION, "schema": lookup_schema, "already_applied": already_applied}
