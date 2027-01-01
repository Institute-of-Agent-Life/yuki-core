"""The upstream writer, cancellation and startup nodes CORE-043 owns, on the candidate's store."""
import sqlite3

from tests.harness.startup import Stores, dangling, store_tests, violations

CANCEL = "tests/integration/test_sqlite_cancel_rollback_e2e.py::"
WRITER = "tests/unit/test_database_writer.py::"
START = "tests/unit/test_schema_guard_startup.py::"

# The store test, the assertion it earns, and the upstream nodes whose statements it repeats.
TESTS = {
    "cancelled_select_in_writer_leaves_no_transaction": (
        "a cancelled SELECT inside a write leaves no lock, row or snapshot",
        [CANCEL + "test_f1_cancelled_select_in_writer_leaves_no_transaction"]),
    "cancelled_insert_returning_leaves_no_transaction": (
        "a cancelled INSERT RETURNING leaves no lock, row or snapshot",
        [CANCEL + "test_f2_cancelled_returning_write_leaves_no_transaction[insert]"]),
    "cancelled_update_returning_leaves_no_transaction": (
        "a cancelled UPDATE RETURNING leaves no lock, row or snapshot",
        [CANCEL + "test_f2_cancelled_returning_write_leaves_no_transaction[update]"]),
    "cancelled_task_commits_its_own_stop_receipt": (
        "a cancelled task commits its stop receipt and not its cancelled write",
        [CANCEL + "test_f3_cancelled_task_commits_its_own_stop_receipt"]),
    "cancelled_reader_leaves_no_snapshot": (
        "a cancelled reader holds back no checkpoint",
        [CANCEL + "test_f4_cancelled_reader_leaves_no_snapshot"]),
    "commit_survives_closing_the_database": (
        "a committed row survives closing the store",
        [CANCEL + "test_f5_commit_survives_closing_the_database"]),
    "closing_an_idle_connection_executes_nothing": (
        "closing the idle writer connection executes no statement",
        [CANCEL + "test_f6_closing_an_idle_connection_executes_nothing"]),
    "queued_writers_wait_in_order_while_readers_continue": (
        "queued writers wait in order off the connection, without the cancelled one, while readers continue",
        [WRITER + "test_fifo_waits_before_checkout_while_readers_continue"]),
    "commit_hints_belong_to_the_root_commit": (
        "only a confirmed root commit emits a hint",
        [WRITER + "test_hints_belong_to_confirmed_root_commit_not_savepoint_or_reader"]),
    "busy_begin_keeps_the_driver_code_and_commits_nothing": (
        "a busy BEGIN keeps SQLite's code, commits nothing and leaves the writer usable",
        [WRITER + "test_begin_busy_preserves_driver_code_and_confirmed_noncommit"]),
    "lost_commit_reply_is_unknown_and_never_replayed": (
        "a lost COMMIT reply is reported unknown and the row is written once",
        [WRITER + "test_commit_ack_loss_remains_unknown_even_if_busy_shaped"]),
    "writes_reuse_one_connection_and_two_databases_do_not_queue": (
        "writes reuse one connection and another database does not queue behind them",
        [WRITER + "test_normal_writes_reuse_connection_and_different_files_do_not_queue"]),
    "unconfirmed_close_stops_admission_and_keeps_the_original_error": (
        "an unconfirmed close stops admission, keeps the original error and calls the outcome unknown",
        [WRITER + "test_unconfirmed_physical_close_stops_admission_without_masking_original"]),
    "cancelled_shutdown_waits_for_the_physical_close": (
        "a cancelled shutdown still owns the store until it is closed, and then admits no writer",
        [WRITER + "test_shutdown_waits_for_actual_pool_close_under_repeated_cancel"]),
    "runtime_writer_enforces_foreign_keys": (
        "the runtime writer refuses a dangling reference",
        [START + "test_runtime_connections_still_enforce_foreign_keys"]),
    "startup_check_reads_only_the_catalog": (
        "the startup check reads the catalog and no stored row", []),
}


def drop_acceleration_indexes(db):
    tables = [name for name, in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")]
    names = {row[1] for table in tables for row in db.execute(f'PRAGMA index_list("{table}")') if not row[2]}
    if not names:
        raise ValueError("the store has no acceleration index to drop")
    for name in names:
        db.execute(f'DROP INDEX "{name}"')


def change_version(db):
    """Replace the store's newest version by a lower one no bundled migration has."""
    known = {version for version, in db.execute("SELECT version FROM _sqlx_migrations")}
    other = next(n for n in range(max(known) - 1, 0, -1) if n not in known)
    db.execute("UPDATE _sqlx_migrations SET version=? WHERE version=?", (other, max(known)))


def run(ctx):
    store_tests(ctx, {test: claim for test, (claim, _) in TESTS.items()})
    for claim, nodes in TESTS.values():
        for node in nodes:
            ctx.witness(node, claim)

    stores = Stores(ctx, "startup")
    kept = stores.damaged(dangling)
    ctx.equal("an offline audit finds both dangling references", violations(kept), 2)
    with kept.running():
        ctx.check("a start does not audit stored references", kept.address)
    ctx.witness(START + "test_startup_does_not_scan_business_foreign_keys",
                "an offline audit finds both dangling references", "a start does not audit stored references",
                "the startup check reads the catalog and no stored row")

    slower = stores.damaged(drop_acceleration_indexes)
    with slower.running():
        ctx.check("a start does not require acceleration indexes", slower.address)
    ctx.witness(START + "test_missing_acceleration_indexes_do_not_block_startup",
                "a start does not require acceleration indexes")

    # Upstream's own damage on the left, by its parameter. The candidate's part of the same role on the
    # right: the event media index and its trigger, and the trigger that retires a stale projection.
    changed = START + "test_startup_still_rejects_changed_version_and_metadata"
    for node, claim, change, message in (
        ("UPDATE alembic_version SET version_num='0140'-migration head is unsupported",
         "a start on another schema version is refused", change_version, "missing in the resolved migrations"),
        ("DROP TABLE accounts-canonical schema is incomplete",
         "a start without the accounts table is refused", "DROP TABLE accounts",
         "canonical schema is incomplete: accounts"),
        ("DROP TABLE chat_event_artifact_refs-canonical schema is incomplete",
         "a start without the event media index is refused", "DROP TABLE media_sources",
         "canonical schema is incomplete: media_sources"),
        ("DROP TRIGGER chat_events_artifact_refs_ai-projection invalidation trigger is missing or changed",
         "a start without the event media trigger is refused", "DROP TRIGGER index_media_slots",
         "schema trigger is missing: index_media_slots"),
        ("DROP TRIGGER prompt_projection_reset-projection invalidation trigger is missing or changed",
         "a start without the projection invalidation trigger is refused",
         "DROP TRIGGER compact_source_changed", "schema trigger is missing: compact_source_changed"),
    ):
        stores.refuses(claim, change if callable(change) else lambda db, sql=change: db.execute(sql), message)
        ctx.witness(f"{changed}[{node}]", claim)
