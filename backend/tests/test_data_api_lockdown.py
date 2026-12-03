"""Data API access tests against disposable PostgreSQL databases.

The fixture builds a database with Supabase's legacy defaults. A superuser,
standing in for Supabase's administrator, creates the anon, authenticated and
service_role roles, a stand-in auth schema, and an owner role that isn't a
superuser. Like Supabase's postgres role, the owner belongs to all three roles
and owns the database, and its default privileges grant the three roles every
new object in public. The owner runs the billing migrations, the Alembic
upgrade and the lockdown, and creates one object of each other kind. The owner
has BYPASSRLS, as Supabase's postgres does; the tests that depend on it also
run with an owner that lacks it, as on plain PostgreSQL.

These tests create and drop server-wide roles, so the configured server must
hold nothing valuable. Its user must be a superuser: the fixtures create roles
with BYPASSRLS, install file_fdw and hand objects between roles. Each test that
creates roles holds an advisory lock on the server until it ends, so tests in
parallel pytest-xdist workers take turns.
"""

from __future__ import annotations

import os
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from select import select as wait_until_readable
from typing import Any, NamedTuple
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from hypothesis import HealthCheck, Phase, assume, example, given, settings
from hypothesis import strategies as st
from psycopg2 import sql
from psycopg2.errors import (
    DependentObjectsStillExist,
    InsufficientPrivilege,
    InvalidGrantOperation,
    LockNotAvailable,
)
from psycopg2.extensions import TRANSACTION_STATUS_IDLE
from sqlalchemy import create_engine, pool, text
from sqlalchemy.engine import Connection, Engine, make_url
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlmodel import Session, select

from conftest import requires_test_postgres
from conversations.models import ChatConversation
from conversation_context.models import ConversationContext
from persistence.context_repository import SQLConversationContextRepository
from persistence.idempotency import (
    IdempotencyDecision,
    SQLIdempotencyRepository,
    request_fingerprint,
)
from persistence.migration_adoption import MANAGED_TABLES
from persistence.schema import expected_schema_revision, verify_database_schema

REPO_ROOT = Path(__file__).resolve().parents[2]
ALEMBIC_CONFIG = REPO_ROOT / "backend/alembic.ini"
SUPABASE_MIGRATIONS = REPO_ROOT / "supabase/migrations"
LOCKDOWN = SUPABASE_MIGRATIONS / "005_lock_down_data_api.sql"
PRIVILEGE_REPORT = SUPABASE_MIGRATIONS.parent / "data_api_privilege_report.sql"
POSTGRES_URL = os.environ.get("CAPABILITY_TEST_POSTGRES_URL")
# Tests that create server-wide roles hold this advisory lock until they end,
# so pytest-xdist workers on one server don't create and drop the same roles
# under each other. A test gives up after waiting this long for it.
SERVER_LOCK = 3_090_005
SERVER_LOCK_WAIT = "10min"

pytestmark = requires_test_postgres

DATA_API_ROLES = ("anon", "authenticated")
ROLES = (*DATA_API_ROLES, "service_role")
BILLING_TABLES = {"token_usage", "user_credits"}
UNMANAGED_TABLE = "analysis_workflows"
PARTITIONED_TABLE = "analysis_runs"
PARTITION = "analysis_runs_2026"
VIEW = "conversation_titles"
MATERIALIZED_VIEW = "conversation_count"
FOREIGN_TABLE = "remote_rows"
DEFINER_FUNCTION = "count_conversations()"
ALL_TABLES = MANAGED_TABLES | BILLING_TABLES | {
    "alembic_version",
    UNMANAGED_TABLE,
    PARTITIONED_TABLE,
    PARTITION,
}
FIRST_USER = "00000000-0000-0000-0000-00000000000a"
SECOND_USER = "00000000-0000-0000-0000-00000000000b"
USER_WITHOUT_CREDITS = "00000000-0000-0000-0000-00000000000c"


def _superuser_bootstrap(owner: str) -> str:
    """What Supabase's administrator sets up before its postgres role acts."""
    return f"""
    CREATE SCHEMA auth;
    CREATE TABLE auth.users (id uuid PRIMARY KEY);
    CREATE FUNCTION auth.uid() RETURNS uuid LANGUAGE sql STABLE AS
      $$ SELECT nullif(current_setting('request.jwt.claim.sub', true), '')::uuid $$;
    INSERT INTO auth.users
      VALUES ('{FIRST_USER}'), ('{SECOND_USER}'), ('{USER_WITHOUT_CREDITS}');
    GRANT USAGE ON SCHEMA auth TO anon, authenticated, service_role, "{owner}";
    GRANT REFERENCES ON auth.users TO "{owner}";
    GRANT USAGE ON SCHEMA public TO anon, authenticated, service_role;

    -- Only a superuser may point file_fdw at a file, so the administrator
    -- creates the foreign table, hands it to the owner and grants it the way
    -- the owner's default privileges would.
    CREATE SCHEMA fixture_extensions;
    CREATE EXTENSION file_fdw SCHEMA fixture_extensions;
    CREATE SERVER fixture_server FOREIGN DATA WRAPPER file_fdw;
    CREATE FOREIGN TABLE public.{FOREIGN_TABLE} (id int)
      SERVER fixture_server OPTIONS (filename '/dev/null');
    ALTER FOREIGN TABLE public.{FOREIGN_TABLE} OWNER TO "{owner}";
    GRANT ALL ON public.{FOREIGN_TABLE} TO anon, authenticated, service_role;
    """


OWNER_BOOTSTRAP = """
ALTER DEFAULT PRIVILEGES IN SCHEMA public
  GRANT ALL ON TABLES TO anon, authenticated, service_role;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
  GRANT ALL ON SEQUENCES TO anon, authenticated, service_role;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
  GRANT ALL ON ROUTINES TO anon, authenticated, service_role;
"""

SEED = f"""
INSERT INTO user_credits (user_id, balance_gbp)
  VALUES ('{FIRST_USER}', 5), ('{SECOND_USER}', 7);
INSERT INTO token_usage (user_id, session_id)
  VALUES ('{FIRST_USER}', 'first'), ('{SECOND_USER}', 'second');
INSERT INTO chat_conversations (session_id, title, messages, created_at, updated_at)
  VALUES ('seeded', 'Seeded', '[]', now(), now());
CREATE TABLE {UNMANAGED_TABLE} (id int PRIMARY KEY);
INSERT INTO {UNMANAGED_TABLE} VALUES (1);
CREATE TABLE {PARTITIONED_TABLE} (id int, ran_on date NOT NULL)
  PARTITION BY RANGE (ran_on);
CREATE TABLE {PARTITION} PARTITION OF {PARTITIONED_TABLE}
  FOR VALUES FROM ('2026-01-01') TO ('2027-01-01');
INSERT INTO {PARTITIONED_TABLE} VALUES (1, '2026-11-03');
CREATE VIEW {VIEW} AS SELECT title FROM chat_conversations;
CREATE MATERIALIZED VIEW {MATERIALIZED_VIEW} AS
  SELECT count(*) AS conversations FROM chat_conversations;
CREATE SEQUENCE standalone_sequence;
CREATE FUNCTION touches_no_table() RETURNS int LANGUAGE sql AS $$ SELECT 1 $$;
CREATE FUNCTION {DEFINER_FUNCTION} RETURNS bigint LANGUAGE sql
  SECURITY DEFINER AS $$ SELECT count(*) FROM public.chat_conversations $$;
CREATE PROCEDURE do_nothing() LANGUAGE plpgsql AS $$ BEGIN END $$;
CREATE FUNCTION "Echo"(value text) RETURNS text LANGUAGE sql AS $$ SELECT value $$;
CREATE FUNCTION "Echo"(value int) RETURNS int LANGUAGE sql AS $$ SELECT value $$;
CREATE FUNCTION total(VARIADIC numbers int[]) RETURNS int LANGUAGE sql
  AS $$ SELECT sum(n)::int FROM unnest(numbers) AS n $$;
CREATE AGGREGATE longest(text) (SFUNC = text_larger, STYPE = text);
-- Grants to PUBLIC that someone might add by hand.
GRANT SELECT ON {UNMANAGED_TABLE} TO PUBLIC;
GRANT UPDATE (title) ON chat_conversations TO PUBLIC;
GRANT USAGE ON SEQUENCE standalone_sequence TO PUBLIC;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO PUBLIC;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE ON SEQUENCES TO PUBLIC;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT EXECUTE ON ROUTINES TO PUBLIC;
"""

# Default privileges in public that grant PUBLIC, anon or authenticated anything.
_DEFAULT_GRANTS = text(
    """
    SELECT DISTINCT
      d.defaclobjtype::text AS object_type,
      CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE a.grantee::regrole::text END
        AS grantee
    FROM pg_default_acl AS d
    CROSS JOIN LATERAL aclexplode(d.defaclacl) AS a
    WHERE d.defaclnamespace = 'public'::regnamespace
      AND (
        a.grantee = 0
        OR a.grantee IN (
          SELECT oid FROM pg_roles WHERE rolname IN ('anon', 'authenticated')
        )
      )
    ORDER BY 1, 2
    """
)

# Each privilege type the server defines for each object in public, and whether
# anon or authenticated holds it. The has_*_privilege functions count grants to
# PUBLIC, column grants and NULL (default) ACLs. acldefault lists every
# privilege an owner gets, which is every privilege the server defines for that
# kind of object, so the list follows the server version.
_OBJECT_PRIVILEGES = text(
    """
    WITH objects AS (
      SELECT c.oid, c.relkind::text AS kind, c.oid::regclass::text AS object,
             CASE WHEN c.relkind = 'S' THEN 's' ELSE 'r' END AS acl_kind,
             c.relowner AS owner
      FROM pg_class AS c
      WHERE c.relnamespace = 'public'::regnamespace
        AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
      UNION ALL
      SELECT p.oid, 'routine', p.oid::regprocedure::text, 'f', p.proowner
      FROM pg_proc AS p
      WHERE p.pronamespace = 'public'::regnamespace
    )
    SELECT
      r.rolname::text AS role,
      o.kind,
      o.object,
      p.privilege_type::text AS privilege,
      CASE o.acl_kind
        WHEN 's' THEN has_sequence_privilege(r.oid, o.oid, p.privilege_type)
        WHEN 'f' THEN has_function_privilege(r.oid, o.oid, p.privilege_type)
        WHEN 'r' THEN CASE
          WHEN p.privilege_type IN ('SELECT', 'INSERT', 'UPDATE', 'REFERENCES')
          THEN has_any_column_privilege(r.oid, o.oid, p.privilege_type)
          ELSE has_table_privilege(r.oid, o.oid, p.privilege_type)
        END
      END AS held
    FROM objects AS o
    CROSS JOIN LATERAL (
      SELECT DISTINCT privilege_type
      FROM aclexplode(acldefault(o.acl_kind::"char", o.owner))
    ) AS p
    JOIN pg_roles AS r ON r.rolname IN ('anon', 'authenticated')
    ORDER BY role, o.kind, o.object, privilege
    """
)


# Each ACL entry that grants PUBLIC, anon or authenticated a privilege on an
# object in public or on one of its columns. On a connection with an empty
# search path, each object name carries its schema, as in 005's warnings.
_DATA_API_GRANTS = text(
    """
    SELECT
      acl.object,
      acl.column_name,
      CASE WHEN acl.grantee = 0 THEN 'PUBLIC' ELSE acl.grantee::regrole::text END
        AS grantee,
      acl.grantor::regrole::text AS grantor,
      acl.privilege_type AS privilege
    FROM (
      SELECT c.oid::regclass::text AS object, NULL::text AS column_name, x.*
      FROM pg_class AS c
      CROSS JOIN LATERAL aclexplode(c.relacl) AS x
      WHERE c.relnamespace = 'public'::regnamespace
      UNION ALL
      SELECT a.attrelid::regclass::text, a.attname::text, x.*
      FROM pg_attribute AS a
      JOIN pg_class AS c ON c.oid = a.attrelid
      CROSS JOIN LATERAL aclexplode(a.attacl) AS x
      WHERE c.relnamespace = 'public'::regnamespace AND NOT a.attisdropped
      UNION ALL
      SELECT p.oid::regprocedure::text, NULL, x.*
      FROM pg_proc AS p
      CROSS JOIN LATERAL aclexplode(p.proacl) AS x
      WHERE p.pronamespace = 'public'::regnamespace
    ) AS acl
    WHERE acl.grantee = 0
      OR acl.grantee IN (
        SELECT oid FROM pg_roles WHERE rolname IN ('anon', 'authenticated')
      )
    """
)

# Each ACL entry that grants an object's owner a privilege on the object or one
# of its columns, for every relation, sequence and routine in public. An empty
# ACL stands for PostgreSQL's default, which acldefault spells out.
_OWNER_ENTRIES = text(
    """
    SELECT o.object, o.column_name, x.grantor::regrole::text AS grantor,
           x.privilege_type AS privilege, x.is_grantable
    FROM (
      SELECT c.oid::regclass::text AS object, NULL::text AS column_name,
             c.relowner AS owner,
             coalesce(
               c.relacl,
               acldefault(CAST(CASE WHEN c.relkind = 'S' THEN 's' ELSE 'r' END AS "char"),
                          c.relowner)
             ) AS acl
      FROM pg_class AS c
      WHERE c.relnamespace = 'public'::regnamespace
        AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
      UNION ALL
      SELECT a.attrelid::regclass::text, a.attname::text, c.relowner, a.attacl
      FROM pg_attribute AS a
      JOIN pg_class AS c ON c.oid = a.attrelid
      WHERE c.relnamespace = 'public'::regnamespace
        AND a.attacl IS NOT NULL
        AND NOT a.attisdropped
      UNION ALL
      SELECT p.oid::regprocedure::text, NULL, p.proowner,
             coalesce(p.proacl, acldefault('f', p.proowner))
      FROM pg_proc AS p
      WHERE p.pronamespace = 'public'::regnamespace
    ) AS o
    CROSS JOIN LATERAL aclexplode(o.acl) AS x
    WHERE x.grantee = o.owner
    ORDER BY 1, 2, 3, 4
    """
)

# Every relation, sequence and routine in public, with the names the queries
# above give them.
_PUBLIC_OBJECTS = text(
    """
    SELECT oid::regclass::text FROM pg_class
    WHERE relnamespace = 'public'::regnamespace
      AND relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
    UNION ALL
    SELECT oid::regprocedure::text FROM pg_proc
    WHERE pronamespace = 'public'::regnamespace
    """
)


class Privilege(NamedTuple):
    role: str
    kind: str
    object: str
    privilege: str


class Grant(NamedTuple):
    """One ACL entry: a grantor gave a grantee a privilege on an object or column."""

    object: str
    column: str | None
    grantee: str
    grantor: str
    privilege: str


class Probe(NamedTuple):
    """A statement that needs one privilege, and the grant that supplies it."""

    label: str
    statement: str
    grant: str


@contextmanager
def _connect(bind: Engine | Connection) -> Iterator[Connection]:
    if isinstance(bind, Connection):
        yield bind
    else:
        with bind.connect() as connection:
            yield connection


def _object_privileges(bind: Engine | Connection) -> list[tuple[Privilege, bool]]:
    with _connect(bind) as connection:
        return [
            (Privilege(row.role, row.kind, row.object, row.privilege), row.held)
            for row in connection.execute(_OBJECT_PRIVILEGES)
        ]


def _data_api_access(bind: Engine | Connection) -> list[Privilege]:
    """Every privilege anon or authenticated holds on an object in public."""
    return [privilege for privilege, held in _object_privileges(bind) if held]


def _privilege_types(bind: Engine | Connection, acl_kind: str) -> set[str]:
    """The privilege types this server defines for tables, sequences or routines."""
    with _connect(bind) as connection:
        return set(
            connection.scalars(
                text(
                    "SELECT DISTINCT privilege_type::text FROM aclexplode("
                    'acldefault(CAST(:kind AS "char"), CAST(current_user AS regrole)))'
                ),
                {"kind": acl_kind},
            )
        )


def _run_sql(engine: Engine, statements: str | sql.Composable) -> list[str]:
    """Run a whole file through the driver's simple protocol, as psql would.

    Returns the notices and warnings PostgreSQL sent while it ran.
    """
    connection = engine.raw_connection()
    try:
        driver: Any = connection.driver_connection
        driver.autocommit = True
        # psycopg2 keeps only the last 50 notices in its default list.
        driver.notices = deque()
        cursor = connection.cursor()
        cursor.execute(statements)
        cursor.close()
        return [notice.strip() for notice in driver.notices]
    finally:
        connection.close()


def _run_sql_capture_error(
    engine: Engine, statements: str | sql.Composable
) -> tuple[InsufficientPrivilege, list[str]]:
    """Run statements expected to raise InsufficientPrivilege, keeping prior notices."""
    connection = engine.raw_connection()
    try:
        driver: Any = connection.driver_connection
        driver.autocommit = True
        driver.notices = deque()
        cursor = connection.cursor()
        with pytest.raises(InsufficientPrivilege) as exc_info:
            cursor.execute(statements)
        cursor.close()
        return exc_info.value, [notice.strip() for notice in driver.notices]
    finally:
        connection.close()


def _warnings(notices: list[str]) -> list[str]:
    return [notice for notice in notices if notice.startswith("WARNING:")]


def _statement(warning: str) -> str:
    """The statement that a 005 warning gives."""
    for marker in ("; revoke it with: ", " depends on that option: "):
        if marker in warning:
            return warning.split(marker, 1)[1]
    raise AssertionError(f"005 gave no statement in {warning!r}")


def _run_as_session_role(engine: Engine, role: str, statements: str) -> list[str]:
    """Execute the printed SQL without the administrator's superuser privileges."""
    connection = engine.raw_connection()
    try:
        driver: Any = connection.driver_connection
        driver.autocommit = True
        driver.notices = deque()
        with driver.cursor() as cursor:
            cursor.execute(
                sql.SQL("SET SESSION AUTHORIZATION {}").format(sql.Identifier(role))
            )
            try:
                cursor.execute(statements)
            finally:
                # A failed printed transaction must finish rolling back before
                # either this session or a catalog observer can continue.
                if driver.get_transaction_status() != TRANSACTION_STATUS_IDLE:
                    cursor.execute("ROLLBACK")
                cursor.execute("RESET SESSION AUTHORIZATION")
        return [notice.strip() for notice in driver.notices]
    finally:
        connection.close()


def _grantee_acl_entries(engine: Engine, role: str) -> list[tuple[Any, ...]]:
    """All explicit ACL entries the named role receives, including grant options."""
    with _qualified(engine) as connection:
        return [
            tuple(row)
            for row in connection.execute(
                text(
                    """
                    WITH entries AS (
                      SELECT 'relation' AS kind, c.oid::regclass::text AS object,
                             '' AS column_name, a.*
                      FROM pg_class AS c
                      CROSS JOIN LATERAL aclexplode(c.relacl) AS a
                      WHERE c.relnamespace = 'public'::regnamespace
                      UNION ALL
                      SELECT 'column', c.oid::regclass::text, att.attname::text, a.*
                      FROM pg_class AS c
                      JOIN pg_attribute AS att ON att.attrelid = c.oid
                      CROSS JOIN LATERAL aclexplode(att.attacl) AS a
                      WHERE c.relnamespace = 'public'::regnamespace
                      UNION ALL
                      SELECT 'routine', p.oid::regprocedure::text, '', a.*
                      FROM pg_proc AS p
                      CROSS JOIN LATERAL aclexplode(p.proacl) AS a
                      WHERE p.pronamespace = 'public'::regnamespace
                    )
                    SELECT kind, object, column_name, grantor::regrole::text,
                           privilege_type, is_grantable
                    FROM entries
                    WHERE grantee = (SELECT oid FROM pg_roles WHERE rolname = :role)
                    ORDER BY 1, 2, 3, 4, 5, 6
                    """
                ),
                {"role": role},
            )
        ]


def _assert_lockdown_closed(engine: Engine) -> None:
    """Check that neither role holds a privilege in public, and a silent rerun."""
    assert _data_api_access(engine) == []
    verify_database_schema(engine)
    assert _warnings(_run_sql(engine, LOCKDOWN.read_text())) == []


def _kept_warning(grantee: str, privileges: str, keyword: str, target: str, grantor: str) -> str:
    """What 005 prints for a grant it keeps, with the statement that revokes it."""
    statement = (
        f"set role {grantor}; revoke {privileges} on {keyword} "
        f"{target} from {grantee}; reset role;"
    )
    if keyword in {"function", "procedure"}:
        statement = f"begin; set local search_path = pg_catalog, pg_temp; {statement} commit;"
    return (
        f"WARNING:  {grantor} granted {grantee} {privileges} on {target}, and this run "
        f"kept it; revoke it with: {statement}"
    )


def _passed_on_warning(role: str, keyword: str, target: str, runner: str) -> str:
    """What 005 prints when a role has passed on a grant option on an object."""
    statement = f"set role {runner}; revoke all on {keyword} {target} from {role} cascade; reset role;"
    if keyword in {"function", "procedure"}:
        statement = f"begin; set local search_path = pg_catalog, pg_temp; {statement} commit;"
    return (
        f"WARNING:  {role} has passed on a grant option on {target}, so this run "
        f"revoked nothing from {role} there; this statement also revokes every grant "
        f"that depends on that option: {statement}"
    )


@contextmanager
def _qualified(bind: Engine) -> Iterator[Connection]:
    """Use 005's search path so application names carry their schema."""
    with bind.connect() as connection:
        connection.execute(text("SET LOCAL search_path = pg_catalog, pg_temp"))
        yield connection


def _data_api_grants(bind: Engine) -> set[Grant]:
    with _qualified(bind) as connection:
        return {Grant(*row) for row in connection.execute(_DATA_API_GRANTS)}


def _owner_entries(bind: Engine) -> list[tuple[Any, ...]]:
    with _qualified(bind) as connection:
        return [tuple(row) for row in connection.execute(_OWNER_ENTRIES)]


def _public_objects(bind: Engine) -> set[str]:
    with _qualified(bind) as connection:
        return set(connection.scalars(_PUBLIC_OBJECTS))


@contextmanager
def _admin() -> Iterator[Connection]:
    if not POSTGRES_URL:
        pytest.fail(
            "CAPABILITY_TEST_POSTGRES_REQUIRED=1, but CAPABILITY_TEST_POSTGRES_URL "
            "is not set",
            pytrace=False,
        )
    engine = create_engine(
        POSTGRES_URL,
        isolation_level="AUTOCOMMIT",
        poolclass=pool.NullPool,
    )
    try:
        with engine.connect() as connection:
            yield connection
    finally:
        engine.dispose()


def _url(database: str, role: str | None = None, *settings: str) -> str:
    """Build a URL for POSTGRES_URL's user, acting as `role` when the caller names one.

    Each setting, such as "statement_timeout=30s", applies to the session.
    """
    assert POSTGRES_URL is not None
    url = make_url(POSTGRES_URL).set(database=database)
    options = [f"-c role={role}"] if role is not None else []
    options += [f"-c {setting}" for setting in settings]
    if options:
        url = url.update_query_dict({"options": " ".join(options)})
    return url.render_as_string(hide_password=False)


def _engine(database: str, role: str | None = None, *settings: str) -> Engine:
    return create_engine(_url(database, role, *settings), poolclass=pool.NullPool)


@contextmanager
def _server_lock(wait: str = SERVER_LOCK_WAIT) -> Iterator[None]:
    """Hold this file's advisory lock on the server, waiting at most `wait`."""
    with _admin() as connection:
        connection.execute(text(f"SET lock_timeout = '{wait}'"))
        try:
            connection.execute(text("SELECT pg_advisory_lock(:key)"), {"key": SERVER_LOCK})
        except OperationalError as error:
            if getattr(error.orig, "pgcode", None) != "55P03":
                raise
            pytest.fail(
                f"Another test held the lockdown tests' server lock for {wait}",
                pytrace=False,
            )
        connection.execute(text("RESET lock_timeout"))
        # Closing the connection releases the lock.
        yield


@contextmanager
def _temporary_database(owner: str | None = None) -> Iterator[str]:
    name = f"uk_chat_lockdown_{uuid4().hex[:12]}"
    owned_by = f' OWNER "{owner}"' if owner else ""
    with _admin() as connection:
        connection.execute(text(f'CREATE DATABASE "{name}"{owned_by}'))
    try:
        yield name
    finally:
        with _admin() as connection:
            connection.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))


@pytest.fixture
def server_lock() -> Iterator[None]:
    """Hold the server lock for one test, through its role setup and teardown."""
    with _server_lock():
        yield


@contextmanager
def _data_api_roles() -> Iterator[None]:
    """Create the Supabase roles for one test, keeping any that already exist."""
    with _admin() as connection:
        existing = dict(
            connection.execute(
                text("SELECT rolname, rolinherit FROM pg_roles WHERE rolname = ANY(:names)"),
                {"names": list(ROLES)},
            ).all()
        )
        created = [role for role in ROLES if role not in existing]
        for role in created:
            attributes = "BYPASSRLS" if role == "service_role" else ""
            connection.execute(text(f"CREATE ROLE {role} NOLOGIN NOINHERIT {attributes}"))
    try:
        yield
    finally:
        with _admin() as connection:
            for role in created:
                connection.execute(text(f"DROP ROLE {role}"))
            for role, inherits in existing.items():
                attribute = "INHERIT" if inherits else "NOINHERIT"
                connection.execute(text(f"ALTER ROLE {role} {attribute}"))


@pytest.fixture
def data_api_roles(server_lock) -> Iterator[None]:
    del server_lock
    with _data_api_roles():
        yield


def test_data_api_roles_restores_existing_inheritance(data_api_roles):
    with _admin() as connection:
        connection.execute(text("ALTER ROLE anon INHERIT"))
        connection.execute(text("ALTER ROLE authenticated NOINHERIT"))
    with _data_api_roles():
        with _admin() as connection:
            connection.execute(text("ALTER ROLE anon NOINHERIT"))
            connection.execute(text("ALTER ROLE authenticated INHERIT"))
    with _admin() as connection:
        assert connection.execute(
            text(
                "SELECT rolname, rolinherit FROM pg_roles "
                "WHERE rolname IN ('anon', 'authenticated') ORDER BY rolname"
            )
        ).all() == [("anon", True), ("authenticated", False)]


@pytest.fixture
def server_roles(data_api_roles) -> Iterator[Callable[[str, str], str]]:
    """Create uniquely named roles, dropped after the test's database."""
    del data_api_roles
    created: list[str] = []

    def create(label: str, attributes: str) -> str:
        name = f"uk_chat_{label}_{uuid4().hex[:8]}"
        with _admin() as connection:
            connection.execute(text(f'CREATE ROLE "{name}" NOLOGIN {attributes}'))
        created.append(name)
        return name

    try:
        yield create
    finally:
        with _admin() as connection:
            for name in reversed(created):
                connection.execute(text(f'DROP ROLE "{name}"'))


@pytest.fixture
def owner_bypasses_rls() -> bool:
    """Supabase's postgres role has BYPASSRLS; tests may parametrize this."""
    return True


@pytest.fixture
def owner(server_roles, owner_bypasses_rls: bool) -> str:
    """The role that owns the app's objects and runs the lockdown."""
    bypass = "BYPASSRLS" if owner_bypasses_rls else "NOBYPASSRLS"
    return server_roles(
        "owner",
        f"NOSUPERUSER {bypass} IN ROLE anon, authenticated, service_role",
    )


@pytest.fixture
def helper(server_roles) -> str:
    """A role the owner gives grant options to, and which passes them on."""
    return server_roles("helper", "NOSUPERUSER")


@pytest.fixture
def exposed_database(monkeypatch, owner: str) -> Iterator[Engine]:
    """A database at the Alembic head before the lockdown, reached as the owner."""
    monkeypatch.delenv("DATABASE_SCHEMA", raising=False)
    with _temporary_database(owner) as name:
        engine = _engine(name, owner)
        administrator = _engine(name)
        try:
            monkeypatch.setenv("ALEMBIC_DATABASE_URL", _url(name, owner))
            _run_sql(administrator, _superuser_bootstrap(owner))
            _run_sql(engine, OWNER_BOOTSTRAP)
            for migration in ("001_billing.sql", "003_token_usage_model_fields.sql"):
                _run_sql(engine, (SUPABASE_MIGRATIONS / migration).read_text())
            command.upgrade(Config(str(ALEMBIC_CONFIG)), "head")
            _run_sql(engine, SEED)
            yield engine
        finally:
            engine.dispose()
            administrator.dispose()


@pytest.fixture
def superuser(exposed_database: Engine) -> Iterator[Engine]:
    """The configured server user, on the same database as the owner."""
    assert exposed_database.url.database is not None
    engine = _engine(exposed_database.url.database)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def locked_database(exposed_database: Engine) -> Engine:
    assert _warnings(_run_sql(exposed_database, LOCKDOWN.read_text())) == []
    return exposed_database


def _public_tables(bind: Engine | Connection) -> dict[str, str]:
    """Map every table in public to a column that a probe can set to DEFAULT."""
    with _connect(bind) as connection:
        rows = connection.execute(
            text(
                """
                SELECT c.relname::text AS relname, min(a.attname::text) AS column_name
                FROM pg_class AS c
                JOIN pg_attribute AS a ON a.attrelid = c.oid
                WHERE c.relnamespace = 'public'::regnamespace
                  AND c.relkind IN ('r', 'p')
                  AND a.attnum > 0
                  AND NOT a.attisdropped
                  AND a.attidentity = ''
                  AND a.attgenerated = ''
                GROUP BY c.relname
                """
            )
        )
        return {row.relname: row.column_name for row in rows}


def _table_statements(table: str, column: str) -> dict[str, str]:
    """One statement per action; the writes match no row."""
    return {
        "SELECT": f'SELECT * FROM public."{table}" LIMIT 1',
        "INSERT": f'INSERT INTO public."{table}" ("{column}") SELECT NULL WHERE false',
        "UPDATE": f'UPDATE public."{table}" SET "{column}" = DEFAULT WHERE false',
        "DELETE": f'DELETE FROM public."{table}" WHERE false',
        "TRUNCATE": f'TRUNCATE public."{table}" CASCADE',
    }


def _probes(connection: Connection) -> list[Probe]:
    """Probes for every table, view, materialized view, foreign table and
    sequence in public, and for one function, definer function and procedure."""
    probes = []
    for table, column in _public_tables(connection).items():
        for action, statement in _table_statements(table, column).items():
            grant = f'GRANT {action} ON public."{table}" TO {{role}}'
            if action == "TRUNCATE":
                # CASCADE also truncates, and so needs TRUNCATE on, every
                # table that references this one.
                grant = "GRANT TRUNCATE ON ALL TABLES IN SCHEMA public TO {role}"
            probes.append(Probe(f"{action} {table}", statement, grant))
    for relation in (VIEW, MATERIALIZED_VIEW, FOREIGN_TABLE):
        probes.append(
            Probe(
                f"SELECT {relation}",
                f'SELECT * FROM public."{relation}" LIMIT 1',
                f'GRANT SELECT ON public."{relation}" TO {{role}}',
            )
        )
    sequences = connection.scalars(
        text(
            "SELECT relname::text FROM pg_class "
            "WHERE relnamespace = 'public'::regnamespace AND relkind = 'S'"
        )
    ).all()
    for sequence in sequences:
        probes.append(
            Probe(
                f"nextval {sequence}",
                f"SELECT nextval('public.\"{sequence}\"')",
                f'GRANT USAGE ON SEQUENCE public."{sequence}" TO {{role}}',
            )
        )
        probes.append(
            Probe(
                f"SELECT {sequence}",
                f'SELECT last_value FROM public."{sequence}"',
                f'GRANT SELECT ON SEQUENCE public."{sequence}" TO {{role}}',
            )
        )
    for routine, call in (
        ("touches_no_table()", "SELECT public.touches_no_table()"),
        (DEFINER_FUNCTION, f"SELECT public.{DEFINER_FUNCTION}"),
        ("do_nothing()", "CALL public.do_nothing()"),
    ):
        probes.append(
            Probe(
                f"EXECUTE {routine}",
                call,
                f"GRANT EXECUTE ON ROUTINE public.{routine} TO {{role}}",
            )
        )
    return probes


@contextmanager
def _acting_as(
    connection: Connection,
    role: str,
    *,
    user: str = "",
    grant: str | None = None,
) -> Iterator[None]:
    """Act as a role, with PostgREST's user claim, inside a savepoint.

    A grant runs first, as the connection's own role, and the rollback undoes
    it with everything else.
    """
    savepoint = connection.begin_nested()
    try:
        if grant is not None:
            connection.execute(text(grant))
        connection.execute(
            text("SELECT set_config('request.jwt.claim.sub', :user, true)"),
            {"user": user},
        )
        connection.execute(text(f"SET LOCAL ROLE {role}"))
        yield
    finally:
        savepoint.rollback()


def _denied(
    connection: Connection,
    role: str,
    statement: str,
    *,
    user: str = "",
    grant: str | None = None,
) -> bool:
    """Report whether PostgreSQL refuses a statement for a role, changing nothing."""
    try:
        with _acting_as(connection, role, user=user, grant=grant):
            connection.execute(text(statement))
    except ProgrammingError as error:
        if getattr(error.orig, "pgcode", None) == "42501":
            return True
        raise
    return False


def _rows_as(
    connection: Connection,
    role: str,
    statement: str,
    *,
    user: str = "",
    grant: str | None = None,
) -> list[Any]:
    with _acting_as(connection, role, user=user, grant=grant):
        return list(connection.execute(text(statement)))


def _access_snapshot(engine: Engine) -> dict[str, list[tuple[Any, ...]]]:
    queries = {
        "relations": """
            SELECT c.oid::regclass::text, c.relkind::text, c.relowner::regrole::text,
                   c.relrowsecurity, c.relforcerowsecurity, c.relacl::text
            FROM pg_class AS c
            WHERE c.relnamespace = 'public'::regnamespace
            ORDER BY 1
        """,
        "columns": """
            SELECT a.attrelid::regclass::text, a.attname::text, a.attacl::text
            FROM pg_attribute AS a
            JOIN pg_class AS c ON c.oid = a.attrelid
            WHERE c.relnamespace = 'public'::regnamespace AND a.attacl IS NOT NULL
            ORDER BY 1, 2
        """,
        "policies": """
            SELECT polrelid::regclass::text, polname::text, polcmd::text,
                   polpermissive, polroles::regrole[]::text,
                   pg_get_expr(polqual, polrelid), pg_get_expr(polwithcheck, polrelid)
            FROM pg_policy
            ORDER BY 1, 2
        """,
        "routines": """
            SELECT p.oid::regprocedure::text, p.proowner::regrole::text, p.proacl::text
            FROM pg_proc AS p
            WHERE p.pronamespace = 'public'::regnamespace
            ORDER BY 1
        """,
        "default privileges": """
            SELECT defaclrole::regrole::text, defaclnamespace::regnamespace::text,
                   defaclobjtype::text, defaclacl::text
            FROM pg_default_acl
            ORDER BY 1, 2, 3
        """,
        "schema": "SELECT nspacl::text FROM pg_namespace WHERE nspname = 'public'",
    }
    with engine.connect() as connection:
        return {
            name: [tuple(row) for row in connection.execute(text(query))]
            for name, query in queries.items()
        }


def _head() -> str:
    return expected_schema_revision(ALEMBIC_CONFIG)


def test_privilege_lists_follow_the_server_version(exposed_database):
    """The closure checks below take their privilege lists from the server."""
    with exposed_database.connect() as connection:
        version = connection.scalar(text("SELECT current_setting('server_version_num')::int"))
        tables = _privilege_types(connection, "r")
        sequences = _privilege_types(connection, "s")
        routines = _privilege_types(connection, "f")
    expected = {"SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"}
    if version >= 170000:
        expected.add("MAINTAIN")
    assert tables == expected
    assert sequences == {"SELECT", "UPDATE", "USAGE"}
    assert routines == {"EXECUTE"}


def test_fixture_starts_open_to_both_roles(exposed_database):
    """Without this, the closure tests below could pass on a closed fixture."""
    assert set(_public_tables(exposed_database)) == ALL_TABLES
    privileges = _object_privileges(exposed_database)
    assert {privilege.kind for privilege, _ in privileges} == {
        "r",
        "p",
        "v",
        "m",
        "f",
        "S",
        "routine",
    }
    assert [privilege for privilege, held in privileges if not held] == []

    # Default privileges for tables (r), sequences (S) and routines (f).
    with exposed_database.connect() as connection:
        assert sorted(tuple(row) for row in connection.execute(_DEFAULT_GRANTS)) == sorted(
            (object_type, grantee)
            for object_type in ("S", "f", "r")
            for grantee in ("PUBLIC", "anon", "authenticated")
        )


def test_lockdown_leaves_both_roles_no_privilege_in_public(exposed_database, owner):
    assert _warnings(_run_sql(exposed_database, LOCKDOWN.read_text())) == []
    assert _data_api_access(exposed_database) == []
    with exposed_database.connect() as connection:
        assert connection.execute(_DEFAULT_GRANTS).all() == []
        assert connection.execute(
            text(
                """
                SELECT d.defaclobjtype::text, pg_get_userbyid(a.grantee), a.privilege_type
                FROM pg_default_acl AS d
                CROSS JOIN LATERAL aclexplode(d.defaclacl) AS a
                WHERE d.defaclnamespace = 0
                """
            )
        ).all() == [("f", owner, "EXECUTE")]


def test_closing_privilege_report_lists_retained_privileges(locked_database):
    _run_sql(
        locked_database,
        """
        GRANT SELECT ON public.user_credits TO anon;
        GRANT UPDATE (title) ON public.chat_conversations TO authenticated;
        GRANT USAGE ON SEQUENCE public.standalone_sequence TO anon;
        GRANT EXECUTE ON FUNCTION public.count_conversations() TO authenticated;
        """,
    )
    with locked_database.connect() as connection:
        rows = connection.execute(text(PRIVILEGE_REPORT.read_text())).all()
    assert {(row.role, row.object_kind, row.object_name, row.privilege) for row in rows} == {
        ("anon", "table", "public.user_credits", "SELECT"),
        ("authenticated", "column", "public.chat_conversations.title", "UPDATE"),
        ("anon", "sequence", "public.standalone_sequence", "USAGE"),
        ("authenticated", "routine", "public.count_conversations()", "EXECUTE"),
    }
    assert all(row.schema_usage for row in rows)
    assert _warnings(_run_sql(locked_database, LOCKDOWN.read_text())) == []
    with locked_database.connect() as connection:
        assert connection.execute(text(PRIVILEGE_REPORT.read_text())).all() == []


def test_each_probe_needs_its_grant_and_the_lockdown_denies_it(locked_database):
    with locked_database.connect() as connection:
        probes = _probes(connection)
        probed = {probe.label.split(" ", 1)[1] for probe in probes}
        assert probed >= ALL_TABLES | {VIEW, MATERIALIZED_VIEW, FOREIGN_TABLE}
        for role in DATA_API_ROLES:
            for probe in probes:
                grant = probe.grant.format(role=role)
                assert _denied(connection, role, probe.statement), f"{role}: {probe.label}"
                assert not _denied(
                    connection, role, probe.statement, grant=grant
                ), f"{role}: {probe.label} still refused after {grant}"


def test_lockdown_closes_procedures_with_overlapping_argument_types(exposed_database):
    _run_sql(
        exposed_database,
        """
        CREATE PROCEDURE public.overloaded(IN n integer, OUT value text)
          LANGUAGE sql AS 'SELECT n::text';
        CREATE PROCEDURE public.overloaded(IN n integer, IN value text, OUT result boolean)
          LANGUAGE sql AS 'SELECT value IS NULL';
        CREATE PROCEDURE public.mixed_overload(IN n integer, OUT value text)
          LANGUAGE sql AS 'SELECT n::text';
        CREATE FUNCTION public.mixed_overload(integer, text) RETURNS text
          LANGUAGE sql AS 'SELECT $2';
        """,
    )
    overloads = {
        "overloaded(integer)", "overloaded(integer,text)",
        "mixed_overload(integer)", "mixed_overload(integer,text)",
    }
    assert overloads <= {privilege.object for privilege in _data_api_access(exposed_database)}
    assert _warnings(_run_sql(exposed_database, LOCKDOWN.read_text())) == []
    _assert_lockdown_closed(exposed_database)


class RoutineSignatureCase(NamedTuple):
    """One cell of role x schema x path for routine-signature resolution."""

    case_id: str
    role: str
    schema: str
    path: str
    outcome: str
    forced_acl: bool = False
    grantor_lacks_public: bool = False


ROUTINE_SIGNATURE_CASES = [
    # role = runner
    RoutineSignatureCase("runner-pg_catalog-direct-case_f", "runner", "pg_catalog", "direct", "abort_pg_catalog"),
    RoutineSignatureCase("runner-pg_catalog-transaction", "runner", "pg_catalog", "transaction", "abort_pg_catalog"),
    RoutineSignatureCase("runner-pg_catalog_keyword-direct", "runner", "pg_catalog_keyword", "direct", "abort_pg_catalog_skip"),
    RoutineSignatureCase("runner-pg_catalog_keyword-transaction", "runner", "pg_catalog_keyword", "transaction", "abort_pg_catalog_skip"),
    RoutineSignatureCase("runner-public-direct", "runner", "public", "direct", "skip_runner_public"),
    RoutineSignatureCase("runner-public-transaction", "runner", "public", "transaction", "skip_runner_public"),
    RoutineSignatureCase("runner-other_with_usage-direct", "runner", "other_with_usage", "direct", "recover"),
    RoutineSignatureCase("runner-other_with_usage-transaction", "runner", "other_with_usage", "transaction", "recover"),
    RoutineSignatureCase("runner-other_without_usage-direct", "runner", "other_without_usage", "direct", "skip"),
    RoutineSignatureCase("runner-other_without_usage-transaction", "runner", "other_without_usage", "transaction", "skip"),
    # role = grantor
    RoutineSignatureCase("grantor-pg_catalog-direct-case_e", "grantor", "pg_catalog", "direct", "recover"),
    RoutineSignatureCase("grantor-pg_catalog-transaction", "grantor", "pg_catalog", "transaction", "recover"),
    RoutineSignatureCase("grantor-pg_catalog_keyword-direct", "grantor", "pg_catalog_keyword", "direct", "manual_grantor"),
    RoutineSignatureCase("grantor-pg_catalog_keyword-transaction", "grantor", "pg_catalog_keyword", "transaction", "manual_grantor"),
    RoutineSignatureCase("grantor-public-direct-case_b", "grantor", "public", "direct", "recover"),
    RoutineSignatureCase("grantor-public-transaction-r4_p2", "grantor", "public", "transaction", "recover"),
    RoutineSignatureCase("grantor-other_with_usage-direct", "grantor", "other_with_usage", "direct", "recover"),
    RoutineSignatureCase("grantor-other_with_usage-transaction", "grantor", "other_with_usage", "transaction", "recover"),
    RoutineSignatureCase("grantor-other_without_usage-direct", "grantor", "other_without_usage", "direct", "manual_grantor"),
    RoutineSignatureCase("grantor-other_without_usage-transaction", "grantor", "other_without_usage", "transaction", "manual_grantor"),
    # role = owner
    RoutineSignatureCase("owner-pg_catalog-direct", "owner", "pg_catalog", "direct", "recover"),
    RoutineSignatureCase("owner-pg_catalog-transaction-case_d", "owner", "pg_catalog", "transaction", "recover"),
    RoutineSignatureCase("owner-pg_catalog_keyword-direct", "owner", "pg_catalog_keyword", "direct", "recover"),
    RoutineSignatureCase("owner-pg_catalog_keyword-transaction", "owner", "pg_catalog_keyword", "transaction", "manual_owner"),
    RoutineSignatureCase("owner-public-direct", "owner", "public", "direct", "recover"),
    RoutineSignatureCase("owner-public-transaction", "owner", "public", "transaction", "recover"),
    RoutineSignatureCase(
        "owner-public-transaction-both_without_usage-r4_p2",
        "owner",
        "public",
        "transaction",
        "recover",
        grantor_lacks_public=True,
    ),
    RoutineSignatureCase("owner-other_with_usage-direct", "owner", "other_with_usage", "direct", "recover"),
    RoutineSignatureCase("owner-other_with_usage-transaction", "owner", "other_with_usage", "transaction", "recover"),
    RoutineSignatureCase("owner-other_without_usage-direct", "owner", "other_without_usage", "direct", "recover"),
    RoutineSignatureCase("owner-other_without_usage-transaction-case_c", "owner", "other_without_usage", "transaction", "manual_owner"),
    RoutineSignatureCase(
        "owner-other_without_usage-transaction-case_a",
        "owner",
        "other_without_usage",
        "transaction",
        "manual_owner",
        forced_acl=True,
    ),
]


@pytest.mark.parametrize("case", ROUTINE_SIGNATURE_CASES, ids=lambda case: case.case_id)
def test_routine_signature_resolution_matrix(
    monkeypatch, request, server_roles, owner, case: RoutineSignatureCase
):
    """Cover role x schema x path for 005's shared signature-resolution check."""
    routine_owner = server_roles("routine_owner", "NOSUPERUSER")
    grantor_membership = (
        f' IN ROLE "{routine_owner}"'
        if case.path == "transaction" and not case.forced_acl
        else ""
    )
    grantor = server_roles("grantor", f"NOSUPERUSER INHERIT{grantor_membership}")
    operator_roles = f'"{routine_owner}", "{grantor}"'

    # The runner-public cells use a minimal database with no public tables so 005
    # reaches the routine guard directly without failing on table statements first.
    if case.outcome == "skip_runner_public":
        monkeypatch.delenv("DATABASE_SCHEMA", raising=False)
        with _temporary_database(owner) as db_name:
            superuser = _engine(db_name)
            runner_engine = _engine(db_name, owner)
            try:
                _run_sql(
                    superuser,
                    """
                    GRANT USAGE ON SCHEMA public TO anon, authenticated, service_role;
                    """,
                )
                _run_routine_signature_case(
                    runner_engine, superuser, server_roles, owner, routine_owner, grantor, operator_roles, case
                )
            finally:
                runner_engine.dispose()
                superuser.dispose()
        return

    exposed_database = request.getfixturevalue("exposed_database")
    superuser = request.getfixturevalue("superuser")
    _run_routine_signature_case(
        exposed_database, superuser, server_roles, owner, routine_owner, grantor, operator_roles, case
    )


def _run_routine_signature_case(
    runner_engine: Engine,
    superuser: Engine,
    server_roles: Callable[[str, str], str],
    owner: str,
    routine_owner: str,
    grantor: str,
    operator_roles: str,
    case: RoutineSignatureCase,
) -> None:
    schema_owner: str | None = None
    if case.schema == "public":
        schema_owner = server_roles("schema_owner", "NOSUPERUSER")
        operator_roles = f'{operator_roles}, "{schema_owner}"'
    operator = server_roles("operator", f"NOSUPERUSER INHERIT IN ROLE {operator_roles}")

    if case.schema in ("pg_catalog", "pg_catalog_keyword"):
        type_name = "text" if case.schema == "pg_catalog" else "integer"
        target_schema = "pg_catalog"
        setup_type = ""
    elif case.schema == "public":
        type_name = "public.shown"
        target_schema = "public"
        setup_type = "CREATE DOMAIN public.shown AS integer;"
    else:
        type_name = "hidden.t"
        target_schema = "hidden"
        setup_type = "CREATE SCHEMA hidden; CREATE DOMAIN hidden.t AS integer;"

    _run_sql(
        superuser,
        f"""
        GRANT "{routine_owner}" TO "{owner}";
        {setup_type}
        CREATE FUNCTION public.f({type_name}) RETURNS integer LANGUAGE sql AS 'SELECT 1';
        ALTER FUNCTION public.f({type_name}) OWNER TO "{routine_owner}";
        REVOKE ALL ON FUNCTION public.f({type_name}) FROM PUBLIC;
        """,
    )
    signature = f"public.f({type_name})"
    if case.forced_acl:
        _run_sql(
            superuser,
            f"""
            UPDATE pg_proc
            SET proacl = ARRAY[
              format('%I=X/%I', '{routine_owner}', '{routine_owner}')::aclitem,
              format('anon=X/%I', '{grantor}')::aclitem
            ]
            WHERE oid = '{signature}'::regprocedure;
            """,
        )
    else:
        _run_sql(
            superuser,
            f"""
            GRANT USAGE ON SCHEMA {target_schema} TO "{routine_owner}", "{grantor}";
            GRANT EXECUTE ON FUNCTION {signature} TO "{grantor}" WITH GRANT OPTION;
            """,
        )
        _run_as_session_role(
            superuser, grantor, f"GRANT EXECUTE ON FUNCTION {signature} TO anon;"
        )
        if case.path == "transaction":
            _run_sql(
                superuser,
                f'REVOKE GRANT OPTION FOR EXECUTE ON FUNCTION {signature} FROM "{grantor}";',
            )

    runner_has_usage = case.schema == "other_with_usage" or case.role != "runner"
    routine_owner_has_usage = case.schema == "other_with_usage" or not (
        case.role in ("owner", "runner")
        or (
            case.path == "transaction"
            and (case.role == "grantor" or case.grantor_lacks_public)
        )
    )
    grantor_has_usage = case.schema == "other_with_usage" or (
        case.role != "grantor" and not case.grantor_lacks_public
    )

    if case.schema == "public":
        assert schema_owner is not None
        _run_sql(
            superuser,
            f"""
            ALTER SCHEMA public OWNER TO "{schema_owner}";
            REVOKE USAGE ON SCHEMA public FROM PUBLIC, "{owner}", "{routine_owner}", "{grantor}";
            REVOKE anon, authenticated, service_role FROM "{owner}";
            """,
        )
    elif case.schema in ("pg_catalog", "pg_catalog_keyword"):
        _run_sql(
            superuser,
            f'REVOKE USAGE ON SCHEMA pg_catalog FROM PUBLIC, "{owner}", "{routine_owner}", "{grantor}";',
        )
    else:
        _run_sql(
            superuser,
            f'REVOKE USAGE ON SCHEMA hidden FROM PUBLIC, "{owner}", "{routine_owner}", "{grantor}";',
        )

    grant_to = [
        role_name
        for role_name, expected in (
            (owner, runner_has_usage),
            (routine_owner, routine_owner_has_usage),
            (grantor, grantor_has_usage),
        )
        if expected
    ]
    if grant_to:
        quoted = ", ".join(f'"{role_name}"' for role_name in grant_to)
        _run_sql(superuser, f"GRANT USAGE ON SCHEMA {target_schema} TO {quoted};")

    usage = text("SELECT has_schema_privilege(:role, :schema, 'USAGE')")
    with superuser.connect() as connection:
        assert connection.scalar(usage, {"role": owner, "schema": target_schema}) is runner_has_usage
        assert (
            connection.scalar(usage, {"role": routine_owner, "schema": target_schema})
            is routine_owner_has_usage
        )
        assert connection.scalar(usage, {"role": grantor, "schema": target_schema}) is grantor_has_usage
        schema_acl_before = connection.scalar(
            text("SELECT nspacl::text FROM pg_namespace WHERE nspname = 'public'")
        )
    expected_grant = {Grant(signature, None, "anon", grantor, "EXECUTE")}
    assert _data_api_grants(superuser) >= expected_grant

    if case.outcome in ("abort_pg_catalog", "abort_pg_catalog_skip"):
        error, notices = _run_sql_capture_error(runner_engine, LOCKDOWN.read_text())
        assert "pg_catalog" in str(error)
        warnings = [w for w in _warnings(notices) if signature in w]
        if case.outcome == "abort_pg_catalog_skip":
            assert len(warnings) == 1
            assert (
                f"skipped {signature}: the running role lacks USAGE on argument type schemas pg_catalog."
                in warnings[0]
            )
            assert "revoke it with" not in warnings[0]
        elif case.path == "direct":
            assert len(warnings) == 1
            assert "skipped" not in warnings[0]
            assert "lacks USAGE" not in warnings[0]
            assert "revoke it with: " in warnings[0]
        else:
            # On the transaction path, block 1's ::boolean cast in jsonb option
            # extraction fails before emitting the warning; either way no skip
            # warning is emitted for text and rollback keeps the grant intact.
            assert all("skipped" not in w and "lacks USAGE" not in w for w in warnings)
        assert expected_grant <= _data_api_grants(superuser)
        return

    if case.outcome == "skip_runner_public":
        (warning,) = _warnings(_run_sql(runner_engine, LOCKDOWN.read_text()))
        assert (
            f"skipped {signature}: the running role lacks USAGE on argument type schemas public."
            in warning
        )
        assert "revoke it with" not in warning
        assert _data_api_grants(superuser) == expected_grant
        return

    warnings = _warnings(_run_sql(runner_engine, LOCKDOWN.read_text()))
    routine_warnings = [w for w in warnings if signature in w]
    assert len(routine_warnings) == 1
    warning = routine_warnings[0]

    if case.outcome == "skip":
        assert f"skipped {signature}: the running role lacks USAGE on argument type schemas {target_schema}." in warning
        assert "revoke it with" not in warning
        assert _data_api_grants(superuser) == expected_grant
        assert {item.object for item in _data_api_access(runner_engine)} == {
            f"f({type_name})"
        }
        return

    if case.outcome == "manual_grantor":
        assert warning == (
            f"WARNING:  {grantor} granted anon EXECUTE on {signature}, and this run kept it. "
            f"The grantor lacks USAGE on argument type schemas {target_schema}. Resolve this grant manually."
        )
        assert _data_api_grants(superuser) == expected_grant
        return

    if case.outcome == "manual_owner":
        assert warning == (
            f"WARNING:  {grantor} granted anon EXECUTE on {signature}, and this run kept it. "
            f"Revoking it needs a grant option from the owner {routine_owner}, "
            f"which lacks USAGE on argument type schemas {target_schema}. Resolve this grant manually."
        )
        assert _data_api_grants(superuser) == expected_grant
        return

    assert case.outcome == "recover"
    assert _data_api_grants(superuser) == expected_grant
    assert "lacks USAGE" not in warning
    assert "revoke it with: " in warning
    if case.path == "direct":
        assert "temporarily supplies" not in warning
    else:
        assert "temporarily supplies" in warning
    before_grantor_acl = _grantee_acl_entries(superuser, grantor)
    assert _warnings(_run_as_session_role(superuser, operator, _statement(warning))) == []
    assert _data_api_grants(superuser) == set()
    assert _data_api_access(superuser) == []
    assert _grantee_acl_entries(superuser, grantor) == before_grantor_acl
    with superuser.connect() as connection:
        assert (
            connection.scalar(
                text("SELECT nspacl::text FROM pg_namespace WHERE nspname = 'public'")
            )
            == schema_acl_before
        )
        assert connection.scalar(usage, {"role": owner, "schema": target_schema}) is runner_has_usage
        assert (
            connection.scalar(usage, {"role": routine_owner, "schema": target_schema})
            is routine_owner_has_usage
        )
        assert connection.scalar(usage, {"role": grantor, "schema": target_schema}) is grantor_has_usage


@pytest.mark.parametrize("type_name", ["text[]", "integer[]", "json"])
def test_pg_catalog_array_and_parser_keyword_types(
    exposed_database, superuser, server_roles, owner, type_name: str
):
    """005 tracks whether PostgreSQL requires pg_catalog USAGE for each pg_catalog type."""
    grantor = server_roles("grantor", "NOSUPERUSER")
    _run_sql(
        superuser,
        f"""
        CREATE FUNCTION public.f_type({type_name}) RETURNS integer LANGUAGE sql AS 'SELECT 1';
        ALTER FUNCTION public.f_type({type_name}) OWNER TO "{owner}";
        REVOKE ALL ON FUNCTION public.f_type({type_name}) FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION public.f_type({type_name}) TO "{grantor}" WITH GRANT OPTION;
        """,
    )
    _run_as_session_role(
        superuser, grantor, f"GRANT EXECUTE ON FUNCTION public.f_type({type_name}) TO anon;"
    )
    _run_sql(
        superuser,
        f'REVOKE USAGE ON SCHEMA pg_catalog FROM PUBLIC, "{grantor}";'
        f' GRANT USAGE ON SCHEMA pg_catalog TO "{owner}";',
    )
    requires_usage = type_name == "integer[]"
    if type_name == "json":
        try:
            _run_as_session_role(superuser, grantor, "SELECT to_regtype('json');")
            requires_usage = False
        except InsufficientPrivilege:
            requires_usage = True

    (warning,) = _warnings(_run_sql(exposed_database, LOCKDOWN.read_text()))
    signature = f"public.f_type({type_name})"
    if requires_usage:
        assert warning == (
            f"WARNING:  {grantor} granted anon EXECUTE on {signature}, and this run kept it. "
            "The grantor lacks USAGE on argument type schemas pg_catalog. Resolve this grant manually."
        )
        assert _data_api_grants(superuser) == {Grant(signature, None, "anon", grantor, "EXECUTE")}
    else:
        assert "lacks USAGE" not in warning
        assert _warnings(_run_as_session_role(superuser, grantor, _statement(warning))) == []
        assert _data_api_grants(superuser) == set()
        assert _data_api_access(superuser) == []


def test_lockdown_skips_a_procedure_only_for_a_hidden_input_type(
    exposed_database, superuser, owner
):
    _run_sql(
        superuser,
        f"""
        CREATE SCHEMA hidden;
        CREATE DOMAIN hidden.t AS integer;
        CREATE FUNCTION public.result_only(OUT value hidden.t)
          LANGUAGE sql AS 'SELECT 1::hidden.t';
        CREATE PROCEDURE public.out_only(IN n integer, OUT value hidden.t)
          LANGUAGE plpgsql AS 'BEGIN value := n; END';
        CREATE PROCEDURE public.in_arg(IN value hidden.t)
          LANGUAGE plpgsql AS 'BEGIN NULL; END';
        CREATE PROCEDURE public.inout_arg(INOUT value hidden.t)
          LANGUAGE plpgsql AS 'BEGIN NULL; END';
        CREATE PROCEDURE public.variadic_arg(VARIADIC value hidden.t[])
          LANGUAGE plpgsql AS 'BEGIN NULL; END';
        ALTER FUNCTION public.result_only() OWNER TO "{owner}";
        ALTER PROCEDURE public.out_only OWNER TO "{owner}";
        ALTER PROCEDURE public.in_arg OWNER TO "{owner}";
        ALTER PROCEDURE public.inout_arg OWNER TO "{owner}";
        ALTER PROCEDURE public.variadic_arg OWNER TO "{owner}";
        GRANT EXECUTE ON FUNCTION public.result_only() TO anon, authenticated;
        GRANT EXECUTE ON PROCEDURE public.out_only, public.in_arg, public.inout_arg,
          public.variadic_arg TO anon, authenticated;
        """,
    )
    skipped = {"in_arg(hidden.t)", "inout_arg(hidden.t)", "variadic_arg(hidden.t[])"}
    procedure_acls = text(
        "SELECT p.oid::regprocedure::text, p.proacl::text FROM pg_proc AS p"
        " WHERE p.pronamespace = 'public'::regnamespace AND p.prokind = 'p'"
    )
    with superuser.connect() as connection:
        assert not connection.scalar(
            text("SELECT has_schema_privilege(:role, 'hidden', 'USAGE')"), {"role": owner}
        )
        before = dict(connection.execute(procedure_acls).all())
    opened = {item.object for item in _data_api_access(exposed_database)}
    assert skipped | {"out_only(integer)", "result_only()"} <= opened

    warnings = _warnings(_run_sql(exposed_database, LOCKDOWN.read_text()))
    # The OUT argument's type is printed with its mode and never looked up, so
    # the out_only procedure and result_only function close like any other.
    names = [
        "in_arg(IN value hidden.t)",
        "inout_arg(INOUT value hidden.t)",
        "variadic_arg(VARIADIC value hidden.t[])",
    ]
    assert len(warnings) == len(names)
    for name in names:
        (warning,) = [warning for warning in warnings if f"skipped public.{name}:" in warning]
        assert "lacks USAGE on argument type schemas hidden" in warning
        assert "revoke it with" not in warning
    assert {item.object for item in _data_api_access(exposed_database)} == skipped
    with superuser.connect() as connection:
        after = dict(connection.execute(procedure_acls).all())
    assert {name: after[name] for name in skipped} == {name: before[name] for name in skipped}


def test_recovery_covers_a_kept_grant_on_a_procedure_with_a_hidden_out_type(
    exposed_database, superuser, server_roles, owner
):
    grantor = server_roles("grantor", "NOSUPERUSER")
    _run_sql(
        superuser,
        f"""
        CREATE SCHEMA hidden;
        CREATE DOMAIN hidden.t AS integer;
        CREATE PROCEDURE public.out_only(IN n integer, OUT value hidden.t)
          LANGUAGE plpgsql AS 'BEGIN value := n; END';
        ALTER PROCEDURE public.out_only OWNER TO "{owner}";
        SET ROLE "{owner}";
        GRANT EXECUTE ON PROCEDURE public.out_only TO "{grantor}" WITH GRANT OPTION;
        """,
    )
    _run_as_session_role(
        superuser, grantor, "GRANT EXECUTE ON PROCEDURE public.out_only TO anon;"
    )
    with superuser.connect() as connection:
        for role in (owner, grantor):
            assert not connection.scalar(
                text("SELECT has_schema_privilege(:role, 'hidden', 'USAGE')"), {"role": role}
            )

    target = "public.out_only(IN n integer, OUT value hidden.t)"
    (warning,) = _warnings(_run_sql(exposed_database, LOCKDOWN.read_text()))
    assert warning == _kept_warning("anon", "EXECUTE", "procedure", target, grantor)
    assert _data_api_grants(superuser) == {
        Grant("public.out_only(integer)", None, "anon", grantor, "EXECUTE")
    }
    assert _warnings(_run_sql(superuser, _statement(warning))) == []
    assert _data_api_grants(superuser) == set()
    assert _data_api_access(exposed_database) == []


@pytest.mark.parametrize("recovery", ["direct", "temporary", "cascade"])
def test_recovery_resolves_builtin_routine_argument_types(
    exposed_database, superuser, server_roles, owner, recovery
):
    cascade = recovery == "cascade"
    if cascade:
        grantor = "anon"
    else:
        grantor = server_roles("grantor", f'NOSUPERUSER INHERIT IN ROLE "{owner}"')
    grantee = "authenticated" if cascade else "anon"
    targets = "public.type_overload(pg_catalog.text), public.type_overload(types.text)"
    _run_sql(
        exposed_database,
        f"""
        CREATE SCHEMA types;
        CREATE DOMAIN types.text AS pg_catalog.text;
        GRANT USAGE ON SCHEMA types TO PUBLIC;
        CREATE FUNCTION public.type_overload(pg_catalog.text) RETURNS int
          LANGUAGE sql AS 'SELECT 1';
        CREATE FUNCTION public.type_overload(types.text) RETURNS int
          LANGUAGE sql AS 'SELECT 2';
        GRANT EXECUTE ON FUNCTION {targets} TO "{grantor}" WITH GRANT OPTION;
        """,
    )
    _run_as_session_role(
        superuser, grantor, f'GRANT EXECUTE ON FUNCTION {targets} TO "{grantee}";'
    )
    if recovery == "temporary":
        _run_sql(
            exposed_database,
            f'REVOKE GRANT OPTION FOR EXECUTE ON FUNCTION {targets} FROM "{grantor}";',
        )

    warnings = _warnings(_run_sql(exposed_database, LOCKDOWN.read_text()))
    builtin = "public.type_overload(text)"
    shadow = "public.type_overload(types.text)"
    (warning,) = [
        warning for warning in warnings
        if builtin in warning and (" has passed on " in warning) == cascade
    ]
    before = _data_api_grants(superuser)
    builtin_grants = {grant for grant in before if grant.object == builtin}
    assert builtin_grants
    assert any(grant.object == shadow for grant in before)
    assert _warnings(
        _run_sql(superuser, "SET search_path = types, pg_catalog; " + _statement(warning))
    ) == []
    assert _data_api_grants(superuser) == before - builtin_grants


def test_lockdown_turns_on_row_level_security_for_every_table(locked_database):
    with locked_database.connect() as connection:
        without_rls = connection.scalars(
            text(
                """
                SELECT c.relname
                FROM pg_class AS c
                WHERE c.relnamespace = 'public'::regnamespace
                  AND c.relkind IN ('r', 'p')
                  AND NOT c.relrowsecurity
                """
            )
        ).all()
    assert without_rls == []


def test_only_the_own_row_read_policies_remain(locked_database):
    with locked_database.connect() as connection:
        policies = connection.execute(
            text(
                """
                SELECT tablename::text, policyname::text, cmd, roles::text
                FROM pg_policies
                WHERE schemaname = 'public'
                ORDER BY tablename
                """
            )
        )
        assert [tuple(row) for row in policies] == [
            ("token_usage", "Users read own usage", "SELECT", "{public}"),
            ("user_credits", "Users read own credits", "SELECT", "{public}"),
        ]


def test_lockdown_preserves_an_unrelated_billing_policy(exposed_database):
    _run_sql(
        exposed_database,
        'CREATE POLICY "Service audits credits" ON public.user_credits '
        'FOR SELECT TO service_role USING (balance_gbp >= 0)',
    )
    before = _access_snapshot(exposed_database)["policies"]
    unrelated = [row for row in before if row[1] == "Service audits credits"]
    assert len(unrelated) == 1

    assert _warnings(_run_sql(exposed_database, LOCKDOWN.read_text())) == []
    assert _access_snapshot(exposed_database)["policies"] == [
        row
        for row in before
        if row[1] not in {"Service manages credits", "Service inserts usage"}
    ]
    _assert_lockdown_closed(exposed_database)


def test_own_row_policies_limit_a_select_grant_added_back(locked_database):
    with locked_database.connect() as connection:
        for table in BILLING_TABLES:
            statement = f"SELECT user_id FROM public.{table}"
            for user in (FIRST_USER, SECOND_USER):
                rows = _rows_as(
                    connection,
                    "authenticated",
                    statement,
                    user=user,
                    grant=f"GRANT SELECT ON public.{table} TO authenticated",
                )
                assert [str(row.user_id) for row in rows] == [user]
            for role in DATA_API_ROLES:
                rows = _rows_as(
                    connection,
                    role,
                    statement,
                    grant=f"GRANT SELECT ON public.{table} TO {role}",
                )
                assert rows == []


@pytest.mark.parametrize("billing_grants", ["legacy", "public", "none"])
def test_service_role_keeps_the_billing_access_the_backend_uses(
    exposed_database, billing_grants
):
    """billing/credits.py and billing/routes.py, through the service role key."""
    if billing_grants != "legacy":
        _run_sql(
            exposed_database,
            """
            REVOKE ALL ON public.user_credits, public.token_usage FROM service_role;
            REVOKE ALL ON SEQUENCE public.user_credits_id_seq, public.token_usage_id_seq
              FROM service_role;
            """,
        )
    if billing_grants == "public":
        _run_sql(
            exposed_database,
            """
            GRANT SELECT, INSERT, UPDATE ON public.user_credits TO PUBLIC;
            GRANT SELECT, INSERT ON public.token_usage TO PUBLIC;
            """,
        )
    assert _warnings(_run_sql(exposed_database, LOCKDOWN.read_text())) == []
    assert _data_api_access(exposed_database) == []
    with exposed_database.connect() as connection:
        with _acting_as(connection, "service_role"):
            credits = connection.execute(
                text(f"SELECT * FROM public.user_credits WHERE user_id = '{FIRST_USER}'")
            ).one()
            assert credits.balance_gbp == 5
            inserted = connection.execute(
                text(
                    "INSERT INTO public.user_credits (user_id) "
                    f"VALUES ('{USER_WITHOUT_CREDITS}') RETURNING user_id"
                )
            ).one()
            assert str(inserted.user_id) == USER_WITHOUT_CREDITS
            updated = connection.execute(
                text(
                    "UPDATE public.user_credits SET balance_gbp = 9 "
                    f"WHERE user_id = '{FIRST_USER}' RETURNING balance_gbp"
                )
            ).one()
            assert updated.balance_gbp == 9
            connection.execute(
                text(
                    "INSERT INTO public.token_usage (user_id, session_id, model) "
                    f"VALUES ('{FIRST_USER}', 'service', 'claude')"
                )
            )
            usage = connection.execute(
                text(
                    "SELECT * FROM public.token_usage "
                    f"WHERE user_id = '{FIRST_USER}' "
                    "ORDER BY created_at DESC LIMIT 50"
                )
            ).all()
            assert [row.session_id for row in usage] == ["service", "first"]


@pytest.mark.parametrize(
    "owner_bypasses_rls", [True, False], ids=["bypassrls", "nobypassrls"]
)
def test_backend_repositories_keep_working_as_the_owner(exposed_database):
    # The owner belongs to service_role, whose grants also reach these tables,
    # so the repositories below would still work if 005 took away the owner's
    # own grants. The owner's ACL entries show it directly.
    before = _owner_entries(exposed_database)
    assert {entry[0] for entry in before} == _public_objects(exposed_database)
    assert _warnings(_run_sql(exposed_database, LOCKDOWN.read_text())) == []
    assert _owner_entries(exposed_database) == before

    assert verify_database_schema(exposed_database) == _head()

    conversation_id = "owner-flow"
    disposable_id = "owner-flow-disposable"
    now = datetime.now(timezone.utc)
    with Session(exposed_database) as session:
        for session_id in (conversation_id, disposable_id):
            session.add(
                ChatConversation(
                    session_id=session_id,
                    title="Owner flow",
                    messages=[],
                    created_at=now,
                    updated_at=now,
                )
            )
        session.commit()

    def conversation(session: Session, session_id: str) -> ChatConversation:
        return session.exec(
            select(ChatConversation).where(ChatConversation.session_id == session_id)
        ).one()

    with Session(exposed_database) as session:
        assert conversation(session, "seeded").title == "Seeded"
        conversation(session, conversation_id).title = "Renamed"
        session.delete(conversation(session, disposable_id))
        session.commit()
    with Session(exposed_database) as session:
        assert conversation(session, conversation_id).title == "Renamed"

    contexts = SQLConversationContextRepository(engine=exposed_database)
    saved = contexts.save(
        ConversationContext.initial(conversation_id),
        expected_revision=0,
    )
    assert contexts.load(conversation_id) == saved

    receipts = SQLIdempotencyRepository(engine=exposed_database)
    assert (
        receipts.begin_turn(
            conversation_id=conversation_id,
            turn_id="owner-flow-turn",
            fingerprint=request_fingerprint({"request": "owner-flow"}),
        ).decision
        is IdempotencyDecision.STARTED
    )


def test_lockdown_keeps_every_row(exposed_database, superuser):
    def rows() -> dict[str, list[str]]:
        with superuser.connect() as connection:
            return {
                table: list(
                    connection.scalars(
                        text(
                            f'SELECT row_to_json(t)::text FROM public."{table}" AS t '
                            "ORDER BY 1"
                        )
                    )
                )
                for table in _public_tables(connection)
            }

    before = rows()
    _run_sql(exposed_database, LOCKDOWN.read_text())
    assert rows() == before
    assert len(before["chat_conversations"]) == 1
    assert len(before["user_credits"]) == 2
    assert len(before[UNMANAGED_TABLE]) == 1
    assert len(before[PARTITIONED_TABLE]) == 1


def test_lockdown_can_run_again_without_changing_access(locked_database):
    before = _access_snapshot(locked_database)
    assert before["routines"]
    assert before["default privileges"]
    assert _warnings(_run_sql(locked_database, LOCKDOWN.read_text())) == []
    assert _access_snapshot(locked_database) == before


@pytest.mark.parametrize("hold_seconds", [7.5, 3.0])
def test_lockdown_stops_after_a_five_second_lock_wait_and_changes_nothing(
    exposed_database, superuser, owner, hold_seconds
):
    before = _access_snapshot(exposed_database)
    assert exposed_database.url.database is not None
    # The statement timeout ends the run if the lockdown waits with no limit.
    lockdown = _engine(exposed_database.url.database, owner, "statement_timeout=30s")
    reader = superuser.raw_connection()
    driver: Any = reader.driver_connection
    driver.autocommit = True
    reader_pid = driver.get_backend_pid()
    failures: list[BaseException] = []

    def hold_reader_lock() -> None:
        try:
            with driver.cursor() as cursor:
                # PostgreSQL releases the lock after its own timer expires,
                # without waiting for this Python thread to wake up.
                cursor.execute(
                    "BEGIN; SELECT 1 FROM public.chat_conversations LIMIT 1; "
                    "SELECT pg_sleep(%s); ROLLBACK;",
                    (hold_seconds,),
                )
        except BaseException as error:
            failures.append(error)
        finally:
            if driver.get_transaction_status() != TRANSACTION_STATUS_IDLE:
                with driver.cursor() as cursor:
                    cursor.execute("ROLLBACK")

    reader_thread = threading.Thread(target=hold_reader_lock)
    try:
        with superuser.connect().execution_options(isolation_level="AUTOCOMMIT") as monitor:
            reader_thread.start()
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                assert failures == []
                if monitor.scalar(
                    text("SELECT wait_event = 'PgSleep' FROM pg_stat_activity WHERE pid = :pid"),
                    {"pid": reader_pid},
                ):
                    break
                time.sleep(0.01)
            else:
                pytest.fail("The reader failed to acquire its lock and start sleeping")
        assert failures == []
        started = time.monotonic()
        if hold_seconds > 5:
            with pytest.raises(LockNotAvailable, match="lock timeout"):
                _run_sql(lockdown, LOCKDOWN.read_text())
            assert time.monotonic() - started >= 5
            assert _access_snapshot(exposed_database) == before
        else:
            assert _warnings(_run_sql(lockdown, LOCKDOWN.read_text())) == []
            _assert_lockdown_closed(exposed_database)
    finally:
        if reader_thread.ident is not None:
            reader_thread.join(timeout=30)
            if reader_thread.is_alive():
                driver.cancel()
                reader_thread.join(timeout=30)
        reader.close()
        lockdown.dispose()
    assert not reader_thread.is_alive()
    assert failures == []


def test_a_revoke_that_waits_too_long_stops_the_run(locked_database, superuser, owner):
    """005 catches only PostgreSQL's refusal over dependent privileges.

    Another transaction's uncommitted GRANT on a table holds up 005's REVOKE
    there. After 5 seconds the lock timeout stops 005, which changes nothing.
    """
    _run_sql(locked_database, "GRANT SELECT ON public.chat_conversations TO anon")
    before = _access_snapshot(locked_database)
    assert locked_database.url.database is not None
    # The statement timeout ends the run if the lockdown waits with no limit.
    lockdown = _engine(locked_database.url.database, owner, "statement_timeout=60s")
    try:
        with superuser.connect() as granter:
            granter.execute(text("GRANT INSERT ON public.chat_conversations TO authenticated"))
            started = time.monotonic()
            with pytest.raises(LockNotAvailable, match="lock timeout"):
                _run_sql(lockdown, LOCKDOWN.read_text())
            assert time.monotonic() - started >= 5
            granter.rollback()
    finally:
        lockdown.dispose()
    assert _access_snapshot(locked_database) == before


def test_a_rerun_waits_for_no_reader(locked_database, superuser, owner):
    """After the first run, a rerun takes no lock that conflicts with a reader's."""
    _run_sql(locked_database, "GRANT SELECT ON public.chat_conversations TO anon")
    assert locked_database.url.database is not None
    lockdown = _engine(locked_database.url.database, owner, "statement_timeout=30s")
    try:
        with superuser.connect() as reader:
            relations = reader.scalars(
                text(
                    "SELECT oid::regclass::text FROM pg_class "
                    "WHERE relnamespace = 'public'::regnamespace "
                    "AND relkind IN ('r', 'p', 'v', 'm', 'f', 'S')"
                )
            ).all()
            for relation in relations:
                reader.execute(text(f"SELECT 1 FROM {relation} LIMIT 0"))
            held = reader.scalars(
                text(
                    "SELECT relation::regclass::text FROM pg_locks "
                    "WHERE pid = pg_backend_pid() AND locktype = 'relation' "
                    "AND mode = 'AccessShareLock'"
                )
            ).all()
            assert set(relations) <= set(held)
            assert _warnings(_run_sql(lockdown, LOCKDOWN.read_text())) == []
            reader.rollback()
    finally:
        lockdown.dispose()
    assert _data_api_access(locked_database) == []


def test_objects_created_later_until_the_rerun(locked_database):
    _run_sql(
        locked_database,
        """
        CREATE TABLE added_later (id serial PRIMARY KEY);
        CREATE VIEW added_later_view AS SELECT id FROM added_later;
        CREATE SEQUENCE added_later_sequence;
        CREATE FUNCTION added_later_invoker() RETURNS int LANGUAGE sql
          AS $$ SELECT 1 $$;
        CREATE FUNCTION added_later_definer() RETURNS bigint LANGUAGE sql
          SECURITY DEFINER AS $$ SELECT count(*) FROM public.chat_conversations $$;
        """,
    )
    # The runner's new relations, sequences and routines give neither role a grant.
    assert _data_api_access(locked_database) == []
    with locked_database.connect() as connection:
        assert connection.scalar(
            text("SELECT has_table_privilege('service_role', 'added_later', 'SELECT')")
        )
        assert _denied(connection, "anon", "SELECT count(*) FROM public.chat_conversations")
        assert _denied(connection, "anon", "SELECT public.added_later_definer()")

    assert _warnings(_run_sql(locked_database, LOCKDOWN.read_text())) == []
    assert _data_api_access(locked_database) == []
    with locked_database.connect() as connection:
        assert connection.scalar(
            text("SELECT relrowsecurity FROM pg_class WHERE relname = 'added_later'")
        )
    assert verify_database_schema(locked_database) == _head()


def test_runner_routine_default_revoke_applies_across_schemas(locked_database, superuser):
    _run_sql(
        locked_database,
        """
        CREATE SCHEMA elsewhere;
        CREATE FUNCTION public.runner_function() RETURNS int LANGUAGE sql AS 'SELECT 1';
        CREATE PROCEDURE public.runner_procedure() LANGUAGE sql AS 'SELECT 1';
        CREATE FUNCTION elsewhere.runner_function() RETURNS int LANGUAGE sql AS 'SELECT 1';
        CREATE PROCEDURE elsewhere.runner_procedure() LANGUAGE sql AS 'SELECT 1';
        """,
    )
    _run_sql(
        superuser,
        "CREATE FUNCTION public.other_role_function() RETURNS int LANGUAGE sql AS 'SELECT 1';",
    )
    with locked_database.connect() as connection:
        for schema in ("public", "elsewhere"):
            for routine in ("runner_function()", "runner_procedure()"):
                assert not connection.scalar(
                    text("SELECT has_function_privilege('anon', :routine, 'EXECUTE')"),
                    {"routine": f"{schema}.{routine}"},
                )
        assert connection.scalar(
            text(
                "SELECT has_function_privilege('anon', 'public.other_role_function()', 'EXECUTE')"
            )
        )


@pytest.mark.parametrize(
    "owner_bypasses_rls", [True, False], ids=["bypassrls", "nobypassrls"]
)
def test_lockdown_skips_objects_another_role_owns_and_commits_the_rest(
    exposed_database, superuser, server_roles, owner
):
    other = server_roles("other", "NOSUPERUSER")
    # The owner inherits this role's privileges, so the lockdown treats its
    # objects as the owner's own.
    delegate = server_roles("delegate", "NOSUPERUSER")
    # The owner belongs to this role only through a NOINHERIT role, so it
    # doesn't hold the role's privileges and can't change its objects.
    distant = server_roles("distant", "NOSUPERUSER")
    bridge = server_roles("bridge", f'NOSUPERUSER NOINHERIT IN ROLE "{distant}"')
    _run_sql(
        superuser,
        f"""
        GRANT CREATE ON SCHEMA public TO "{other}", "{delegate}", "{distant}";
        GRANT "{delegate}", "{bridge}" TO "{owner}";
        SET ROLE "{delegate}";
        CREATE TABLE public.delegated_notes (id int PRIMARY KEY);
        GRANT SELECT ON public.delegated_notes TO anon;
        SET ROLE "{other}";
        CREATE TABLE public.admin_notes (id int PRIMARY KEY);
        GRANT SELECT ON public.admin_notes TO anon;
        CREATE FUNCTION public.admin_definer() RETURNS int LANGUAGE sql
          SECURITY DEFINER AS $$ SELECT 1 $$;
        ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO anon;
        SET ROLE "{distant}";
        CREATE TABLE public.distant_notes (id int PRIMARY KEY);
        GRANT SELECT ON public.distant_notes TO anon;
        CREATE FUNCTION public.distant_definer() RETURNS int LANGUAGE sql
          SECURITY DEFINER AS $$ SELECT 1 $$;
        RESET ROLE;
        """,
    )
    with exposed_database.connect() as connection:
        assert connection.execute(
            text(
                "SELECT pg_has_role(CAST(:role AS regrole), 'MEMBER'), "
                "pg_has_role(CAST(:role AS regrole), 'USAGE')"
            ),
            {"role": f'"{distant}"'},
        ).one() == (True, False)

    notices = _run_sql(exposed_database, LOCKDOWN.read_text())
    assert _warnings(notices) == [
        f"WARNING:  skipped public.admin_notes (owner {other}): the running role does "
        "not own it",
        f"WARNING:  skipped public.distant_notes (owner {distant}): the running role "
        "does not own it",
        f"WARNING:  skipped public.admin_definer() (owner {other}): the running role "
        "does not own it",
        f"WARNING:  skipped public.distant_definer() (owner {distant}): the running "
        "role does not own it",
    ]
    # Everything the owner holds closed in the same run.
    assert {
        (privilege.role, privilege.object) for privilege in _data_api_access(exposed_database)
    } == {
        ("anon", "admin_notes"),
        ("anon", "admin_definer()"),
        ("authenticated", "admin_definer()"),
        ("anon", "distant_notes"),
        ("anon", "distant_definer()"),
        ("authenticated", "distant_definer()"),
    }
    with exposed_database.connect() as connection:
        assert sorted(
            connection.scalars(
                text(
                    "SELECT relname::text FROM pg_class "
                    "WHERE relnamespace = 'public'::regnamespace "
                    "AND relkind IN ('r', 'p') AND NOT relrowsecurity"
                )
            )
        ) == ["admin_notes", "distant_notes"]
    # The lockdown changes only the running role's default privileges.
    _run_sql(superuser, f'SET ROLE "{other}"; CREATE TABLE public.admin_notes_later (id int)')
    assert Privilege("anon", "r", "admin_notes_later", "SELECT") in _data_api_access(
        exposed_database
    )


# The privilege a grant-option chain passes on, by kind of object.
class Chain(NamedTuple):
    """A grant that 005 keeps, the warning it prints and what the grant opens."""

    warning: str
    grants: frozenset[Grant]
    grantee: str
    privilege: str
    kind: str
    # The object as _data_api_access names it.
    access_name: str
    # The unqualified name of a relation other than a sequence, or of a
    # SECURITY DEFINER routine; otherwise None.
    report_name: str | None
    owner: str


def test_lockdown_names_each_grant_it_keeps_with_the_statement_that_revokes_it(
    exposed_database, superuser, server_roles, owner, helper
):
    """Each REVOKE removes only the grants whose grantor is the role it acts as.

    The owner gives a helper role a grant option on every object in public,
    and the helper passes the privilege to anon, authenticated or PUBLIC in
    turn, so PostgreSQL records the helper as each grant's grantor. On a
    delegate's table, two roles qualify to act for the owner's REVOKE: the
    owner, which holds every grant option there, and the delegate, which the
    owner inherits and which owns the table. 005's REVOKE leaves the grant the
    delegate made. Run in the order 005 prints them, the warnings' statements
    then revoke each of those grants and nothing else.
    """
    delegate = server_roles("delegate", "NOSUPERUSER")
    with _qualified(exposed_database) as connection:
        objects = connection.execute(
            text(
                """
                SELECT c.oid::regclass::text AS object, c.relname::text AS name,
                       c.relkind::text AS kind, c.relkind <> 'S' AS reportable,
                       CASE c.relkind WHEN 'S' THEN 'SEQUENCE' ELSE 'TABLE' END AS keyword,
                       CASE c.relkind WHEN 'S' THEN 'USAGE' ELSE 'SELECT' END AS privilege
                FROM pg_class AS c
                WHERE c.relnamespace = 'public'::regnamespace
                  AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
                UNION ALL
                SELECT p.oid::regprocedure::text,
                       p.proname || '(' || pg_get_function_identity_arguments(p.oid) || ')',
                       'routine', p.prosecdef,
                       CASE p.prokind WHEN 'p' THEN 'PROCEDURE' ELSE 'FUNCTION' END,
                       'EXECUTE'
                FROM pg_proc AS p
                WHERE p.pronamespace = 'public'::regnamespace
                ORDER BY 1
                """
            )
        ).all()
    assert {row.kind for row in objects} == {"r", "p", "v", "m", "f", "S", "routine"}

    grantees = ("anon", "authenticated", "PUBLIC")
    owner_grants, helper_grants = [], []
    chains = []
    for index, row in enumerate(objects):
        keyword, privilege = row.keyword, row.privilege
        grantee = grantees[index % len(grantees)]
        owner_grants.append(
            f'GRANT {privilege} ON {keyword} {row.object} TO "{helper}" WITH GRANT OPTION;'
        )
        helper_grants.append(f"GRANT {privilege} ON {keyword} {row.object} TO {grantee};")
        chains.append(
            Chain(
                _kept_warning(grantee, privilege, keyword.lower(), row.object, helper),
                frozenset({Grant(row.object, None, grantee, helper, privilege)}),
                grantee,
                privilege,
                row.kind,
                row.object.removeprefix("public."),
                row.name if row.reportable else None,
                owner,
            )
        )
    owner_grants.append(
        f'GRANT UPDATE (title) ON public.chat_conversations TO "{helper}" WITH GRANT OPTION;'
    )
    helper_grants.append("GRANT UPDATE (title) ON public.chat_conversations TO PUBLIC;")
    chains.append(
        Chain(
            _kept_warning(
                "PUBLIC", "UPDATE (title)", "table", "public.chat_conversations", helper
            ),
            frozenset({Grant("public.chat_conversations", "title", "PUBLIC", helper, "UPDATE")}),
            "PUBLIC",
            "UPDATE",
            "r",
            "chat_conversations",
            "chat_conversations",
            owner,
        )
    )
    _run_sql(exposed_database, "\n".join(owner_grants))
    _run_sql(
        superuser,
        f"""
        SET ROLE "{helper}";
        {" ".join(helper_grants)}
        RESET ROLE;
        GRANT CREATE ON SCHEMA public TO "{delegate}";
        GRANT "{delegate}" TO "{owner}";
        SET ROLE "{delegate}";
        CREATE TABLE public.delegated_notes (id int);
        GRANT ALL ON public.delegated_notes TO "{owner}" WITH GRANT OPTION;
        GRANT SELECT ON public.delegated_notes TO anon;
        RESET ROLE;
        """,
    )
    chains.append(
        Chain(
            _kept_warning("anon", "SELECT", "table", "public.delegated_notes", delegate),
            frozenset({Grant("public.delegated_notes", None, "anon", delegate, "SELECT")}),
            "anon",
            "SELECT",
            "r",
            "delegated_notes",
            "delegated_notes",
            delegate,
        )
    )

    warnings = _warnings(_run_sql(exposed_database, LOCKDOWN.read_text()))
    assert sorted(warnings) == sorted(chain.warning for chain in chains)
    kept = {chain.warning: chain.grants for chain in chains}
    assert _data_api_grants(superuser) == set().union(*kept.values())

    # Everything else closed, and what stays is what the warnings name.
    def reached(grantee: str) -> tuple[str, ...]:
        return DATA_API_ROLES if grantee == "PUBLIC" else (grantee,)

    assert sorted(_data_api_access(exposed_database)) == sorted(
        {
            Privilege(role, chain.kind, chain.access_name, chain.privilege)
            for chain in chains
            for role in reached(chain.grantee)
        }
    )

    # Each statement revokes its warning's grant and nothing else, with no
    # warning from PostgreSQL, and then a rerun finds nothing to report.
    for warning in warnings:
        before = _data_api_grants(superuser)
        assert _warnings(_run_sql(superuser, _statement(warning))) == [], warning
        assert _data_api_grants(superuser) == before - kept[warning], warning
    assert _data_api_access(exposed_database) == []
    assert _warnings(_run_sql(exposed_database, LOCKDOWN.read_text())) == []


def test_a_grant_the_running_role_made_stays_until_its_statement_runs(
    exposed_database, superuser, server_roles, owner
):
    """The running role inherits the owner and made a grant through a grant option.

    Two roles qualify to act for the runner's REVOKE ALL: the runner, which
    holds one grant option on the table, and the owner it inherits. 005's
    REVOKE removes the grants the owner made and keeps the one the runner made.
    The runner's own targeted REVOKE, which the warning gives, then removes it.
    """
    runner = server_roles("runner", f'NOSUPERUSER INHERIT IN ROLE "{owner}"')
    _run_sql(
        exposed_database,
        f"""
        CREATE TABLE shared_notes (id int);
        GRANT SELECT ON shared_notes TO "{runner}" WITH GRANT OPTION;
        """,
    )
    _run_sql(superuser, f'SET ROLE "{runner}"; GRANT SELECT ON public.shared_notes TO anon')
    shared = {
        grant for grant in _data_api_grants(superuser) if grant.object == "public.shared_notes"
    }
    # The owner's default privileges made the other grants.
    assert {grant.grantor for grant in shared} == {owner, runner}
    assert Grant("public.shared_notes", None, "anon", runner, "SELECT") in shared

    assert exposed_database.url.database is not None
    as_runner = _engine(exposed_database.url.database, runner)
    try:
        statement = (
            f"set role {runner}; revoke SELECT on table public.shared_notes from anon; "
            "reset role;"
        )
        assert _warnings(_run_sql(as_runner, LOCKDOWN.read_text())) == [
            _kept_warning("anon", "SELECT", "table", "public.shared_notes", runner)
        ]
        assert _data_api_grants(superuser) == {
            Grant("public.shared_notes", None, "anon", runner, "SELECT")
        }

        assert _warnings(_run_sql(as_runner, statement)) == []
        assert _data_api_grants(superuser) == set()
        assert _data_api_access(exposed_database) == []
        assert _warnings(_run_sql(as_runner, LOCKDOWN.read_text())) == []
    finally:
        as_runner.dispose()


@pytest.mark.parametrize("kind", ["table", "routine"])
def test_kept_grant_transaction_restores_a_grantor_that_inherits_the_owner(
    exposed_database, superuser, server_roles, owner, kind
):
    """P4/P5: losing a direct option leaves an inherited owner as a REVOKE candidate."""
    grantor = server_roles("grantor", f'NOSUPERUSER INHERIT IN ROLE "{owner}"')
    operator = server_roles(
        "operator", f'NOSUPERUSER INHERIT IN ROLE "{owner}", "{grantor}"'
    )
    if kind == "table":
        setup = "CREATE TABLE public.shifted_grant (id int)"
        target, privilege = "table public.shifted_grant", "SELECT"
    else:
        setup = (
            "CREATE TABLE public.shifted_source (id int); "
            "INSERT INTO public.shifted_source VALUES (1); "
            "CREATE FUNCTION public.shifted_grant() RETURNS bigint LANGUAGE sql "
            "SECURITY DEFINER AS $$ SELECT count(*) FROM public.shifted_source $$"
        )
        target, privilege = "routine public.shifted_grant()", "EXECUTE"
    _run_sql(
        exposed_database,
        f'{setup}; GRANT {privilege} ON {target} TO "{grantor}" WITH GRANT OPTION;',
    )
    assert _warnings(
        _run_as_session_role(
            superuser, grantor, f"GRANT {privilege} ON {target} TO anon;"
        )
    ) == []
    _run_sql(
        exposed_database,
        f'REVOKE GRANT OPTION FOR {privilege} ON {target} FROM "{grantor}";',
    )

    warnings = _warnings(_run_sql(exposed_database, LOCKDOWN.read_text()))
    assert len(warnings) == 1
    assert "public.shifted_grant" in warnings[0]
    assert _data_api_access(exposed_database)
    if kind == "routine":
        with exposed_database.connect() as connection:
            assert [
                tuple(row)
                for row in _rows_as(connection, "anon", "SELECT public.shifted_grant()")
            ] == [(1,)]
    before = _grantee_acl_entries(superuser, grantor)
    assert before and all(not row[-1] for row in before)
    assert _warnings(
        _run_as_session_role(superuser, operator, _statement(warnings[0]))
    ) == []
    assert _grantee_acl_entries(superuser, grantor) == before
    if kind == "routine":
        with exposed_database.connect() as connection:
            assert _denied(connection, "anon", "SELECT public.shifted_grant()")
    _assert_lockdown_closed(exposed_database)


@pytest.mark.parametrize("grantor_kind", ["anon", "helper", "sibling grants"])
def test_kept_column_grant_transaction_restores_a_grantor_without_table_privileges(
    exposed_database, superuser, server_roles, owner, grantor_kind
):
    """P6/P7: a column grant can outlive the table-level option that made it."""
    grantor = (
        "anon" if grantor_kind == "anon" else server_roles("grantor", "NOSUPERUSER")
    )
    operator = server_roles(
        "operator", f'NOSUPERUSER INHERIT IN ROLE "{owner}", "{grantor}"'
    )
    _run_sql(
        exposed_database,
        f'CREATE TABLE public.column_grants (id int, "kept Column" int); '
        f'GRANT SELECT ON public.column_grants TO "{grantor}" WITH GRANT OPTION;',
    )
    recipients = (
        ("anon", "authenticated", "PUBLIC")
        if grantor_kind == "sibling grants"
        else ("authenticated",) if grantor_kind == "anon" else ("anon",)
    )
    _run_as_session_role(
        superuser,
        grantor,
        '; '.join(
            f'GRANT SELECT ("kept Column") ON public.column_grants TO {recipient}'
            for recipient in recipients
        ),
    )
    if grantor != "anon":
        _run_sql(
            exposed_database, f'REVOKE ALL ON public.column_grants FROM "{grantor}";'
        )

    warnings = _warnings(_run_sql(exposed_database, LOCKDOWN.read_text()))
    assert len(warnings) == 1, warnings
    assert "public.column_grants" in warnings[0]
    assert _data_api_access(exposed_database)
    before = _grantee_acl_entries(superuser, grantor)
    assert before == []
    assert _warnings(
        _run_as_session_role(superuser, operator, _statement(warnings[0]))
    ) == []
    assert _grantee_acl_entries(superuser, grantor) == before
    _assert_lockdown_closed(exposed_database)


@pytest.mark.parametrize("prior_scope", ["table", "column"])
def test_kept_column_transaction_restores_the_original_acl_scope(
    exposed_database, superuser, server_roles, owner, prior_scope
):
    grantor = server_roles("grantor", f'NOSUPERUSER INHERIT IN ROLE "{owner}"')
    operator = server_roles(
        "operator", f'NOSUPERUSER INHERIT IN ROLE "{owner}", "{grantor}"'
    )
    original_privilege = "SELECT" if prior_scope == "table" else "SELECT (c)"
    _run_sql(
        exposed_database,
        'CREATE TABLE public.original_scope (id int, c int); '
        f'GRANT {original_privilege} ON public.original_scope TO "{grantor}" '
        'WITH GRANT OPTION;',
    )
    _run_as_session_role(
        superuser, grantor, 'GRANT SELECT (c) ON public.original_scope TO anon;'
    )
    _run_sql(
        exposed_database,
        f'REVOKE GRANT OPTION FOR {original_privilege} ON public.original_scope '
        f'FROM "{grantor}";',
    )
    warnings = _warnings(_run_sql(exposed_database, LOCKDOWN.read_text()))
    assert len(warnings) == 1
    before = _grantee_acl_entries(superuser, grantor)
    assert len(before) == 1
    assert before[0][2] == ("" if prior_scope == "table" else "c")
    assert not before[0][-1]
    assert _warnings(
        _run_as_session_role(superuser, operator, _statement(warnings[0]))
    ) == []
    assert _grantee_acl_entries(superuser, grantor) == before
    _assert_lockdown_closed(exposed_database)


@pytest.mark.parametrize("prior_table", ["none", "plain"])
@pytest.mark.parametrize(
    "prior_column", ["plain", "grant-option", "passed-on", "passed-on-private-schema"]
)
def test_temporary_table_option_preserves_existing_column_acl(
    exposed_database, superuser, server_roles, owner, prior_table, prior_column
):
    grantor = server_roles("grantor", f'NOSUPERUSER INHERIT IN ROLE "{owner}"')
    column_grantor = server_roles("column_grantor", "NOSUPERUSER")
    downstream = server_roles("downstream", "NOSUPERUSER")
    operator_attributes = "NOSUPERUSER"
    if prior_column.startswith("passed-on"):
        operator_attributes += " CREATEROLE"
    operator = server_roles(
        "operator", f'{operator_attributes} INHERIT IN ROLE "{owner}", "{grantor}"'
    )
    _run_sql(
        exposed_database,
        'CREATE TABLE public.existing_columns (id int, c int); '
        f'GRANT SELECT ON public.existing_columns TO "{grantor}" WITH GRANT OPTION;',
    )
    _run_as_session_role(
        superuser, grantor, 'GRANT SELECT ON public.existing_columns TO anon;'
    )
    revoke = "GRANT OPTION FOR SELECT" if prior_table == "plain" else "SELECT"
    column_option = " WITH GRANT OPTION" if prior_column != "plain" else ""
    _run_sql(
        exposed_database,
        f'REVOKE {revoke} ON public.existing_columns FROM "{grantor}"; '
        # Install the independent column ACL after removing the original option.
        f'GRANT SELECT (c) ON public.existing_columns TO "{grantor}"{column_option};',
    )
    # Inheriting the owner let the table grant survive the first REVOKE.
    # The later restore can rely only on the grantor's own column option.
    _run_sql(superuser, f'REVOKE "{owner}" FROM "{grantor}";')
    _run_sql(
        exposed_database,
        f'GRANT SELECT (id) ON public.existing_columns TO "{column_grantor}" '
        'WITH GRANT OPTION;',
    )
    _run_as_session_role(
        superuser,
        column_grantor,
        f'GRANT SELECT (id) ON public.existing_columns TO "{grantor}";',
    )
    if prior_column == "passed-on-private-schema":
        _run_sql(
            superuser,
            f'ALTER SCHEMA public OWNER TO "{owner}"; '
            f'REVOKE USAGE ON SCHEMA public FROM PUBLIC; '
            f'GRANT USAGE ON SCHEMA public TO "{grantor}", "{downstream}";',
        )
    if prior_column.startswith("passed-on"):
        _run_as_session_role(
            superuser,
            grantor,
            f'GRANT SELECT (c) ON public.existing_columns TO "{downstream}";',
        )
    if prior_column == "passed-on-private-schema":
        _run_sql(exposed_database, f'REVOKE USAGE ON SCHEMA public FROM "{grantor}";')
    warnings = _warnings(_run_sql(exposed_database, LOCKDOWN.read_text()))
    assert len(warnings) == 1
    before = _grantee_acl_entries(superuser, grantor)
    assert len(before) == (3 if prior_table == "plain" else 2)
    assert {(row[2], row[3], row[-1]) for row in before if row[0] == "column"} == {
        ("c", owner, prior_column != "plain"),
        ("id", column_grantor, False),
    }
    downstream_before = _grantee_acl_entries(superuser, downstream)
    if prior_column.startswith("passed-on"):
        assert downstream_before == [
            ("column", "public.existing_columns", "c", grantor, "SELECT", False)
        ]

    def role_state(connection):
        return (
            set(connection.scalars(text("SELECT rolname FROM pg_roles"))),
            set(connection.scalars(text("SELECT row_to_json(m)::text FROM pg_auth_members m"))),
            connection.scalar(text("SELECT nspacl::text FROM pg_namespace WHERE nspname = 'public'")),
        )

    with superuser.connect() as connection:
        roles_before = role_state(connection)
    assert _warnings(
        _run_as_session_role(superuser, operator, _statement(warnings[0]))
    ) == []
    assert _grantee_acl_entries(superuser, grantor) == before
    assert _grantee_acl_entries(superuser, downstream) == downstream_before
    with superuser.connect() as connection:
        assert role_state(connection) == roles_before
    _assert_lockdown_closed(exposed_database)


def test_grouped_remedies_revoke_dependents_before_the_grantor_transaction(
    exposed_database, superuser, owner
):
    _run_sql(
        exposed_database,
        'CREATE TABLE public.mixed (a int, z int); '
        'GRANT SELECT, UPDATE ON public.mixed TO anon WITH GRANT OPTION;',
    )
    _run_as_session_role(
        superuser,
        "anon",
        'GRANT SELECT ON public.mixed TO authenticated WITH GRANT OPTION; '
        'GRANT UPDATE (a) ON public.mixed TO PUBLIC;',
    )
    _run_as_session_role(
        superuser, "authenticated", 'GRANT SELECT (z) ON public.mixed TO PUBLIC;'
    )
    _run_sql(exposed_database, 'REVOKE UPDATE ON public.mixed FROM anon;')
    warnings = _warnings(_run_sql(exposed_database, LOCKDOWN.read_text()))
    assert any(" has passed on " in warning for warning in warnings)
    assert Grant("public.mixed", "a", "PUBLIC", "anon", "UPDATE") in _data_api_grants(
        superuser
    )
    assert Grant(
        "public.mixed", "z", "PUBLIC", "authenticated", "SELECT"
    ) in _data_api_grants(superuser)

    transactions = 0
    for warning in warnings:
        if " has passed on " in warning:
            continue
        statement = _statement(warning)
        before = _grantee_acl_entries(superuser, "anon")
        assert _warnings(_run_as_session_role(superuser, owner, statement)) == []
        if statement.startswith("begin;"):
            transactions += 1
            # The temporary UPDATE column option must disappear. A later
            # owner remedy intentionally removes anon's original table grant.
            assert _grantee_acl_entries(superuser, "anon") == before
    assert transactions == 1
    _assert_lockdown_closed(exposed_database)


@pytest.mark.parametrize(
    ("recovery", "renewed_usage"),
    [
        ("direct", False),
        ("temporary", False),
        ("temporary-owner-without-usage", False),
        ("direct", True),
        ("temporary", True),
    ],
)
def test_recovery_restores_schema_acl_when_grantor_has_lost_usage(
    exposed_database, superuser, server_roles, owner, recovery, renewed_usage
):
    grantor = server_roles("grantor", f'NOSUPERUSER INHERIT IN ROLE "{owner}"')
    operator = server_roles(
        "operator", f'NOSUPERUSER INHERIT IN ROLE "{owner}", "{grantor}"'
    )
    _run_sql(
        exposed_database,
        f"""
        CREATE TABLE public.lost_schema_usage (id int);
        GRANT SELECT ON public.lost_schema_usage TO "{grantor}" WITH GRANT OPTION;
        """,
    )
    _run_as_session_role(
        superuser, grantor, "GRANT SELECT ON public.lost_schema_usage TO anon;"
    )
    if recovery != "direct":
        _run_sql(
            exposed_database,
            f'REVOKE GRANT OPTION FOR SELECT ON public.lost_schema_usage FROM "{grantor}";',
        )
    _run_sql(
        superuser,
        f"""
        ALTER SCHEMA public OWNER TO "{owner}";
        REVOKE "{owner}" FROM "{grantor}";
        REVOKE USAGE ON SCHEMA public FROM PUBLIC;
        """,
    )
    migration_runner = exposed_database
    if recovery == "temporary-owner-without-usage":
        schema_owner = server_roles("schema_owner", "NOSUPERUSER")
        _run_sql(
            superuser,
            f"""
            ALTER SCHEMA public OWNER TO "{schema_owner}";
            GRANT "{schema_owner}" TO "{operator}";
            REVOKE anon, authenticated, service_role FROM "{owner}";
            """,
        )
        migration_runner = superuser
    schema_acl = text(
        "SELECT nspacl::text FROM pg_namespace WHERE nspname = 'public'"
    )
    usage = text("SELECT has_schema_privilege(:role, 'public', 'USAGE')")
    with superuser.connect() as connection:
        assert not connection.scalar(usage, {"role": grantor})
        if migration_runner is superuser:
            assert not connection.scalar(usage, {"role": owner})

    (warning,) = _warnings(_run_sql(migration_runner, LOCKDOWN.read_text()))
    if renewed_usage:
        _run_sql(exposed_database, f'GRANT USAGE ON SCHEMA public TO "{grantor}"')
    with superuser.connect() as connection:
        before_schema_acl = connection.scalar(schema_acl)
        assert connection.scalar(usage, {"role": grantor}) == renewed_usage
    grant = Grant("public.lost_schema_usage", None, "anon", grantor, "SELECT")
    assert grant in _data_api_grants(superuser)
    before_grantor_acl = _grantee_acl_entries(superuser, grantor)
    assert _warnings(
        _run_as_session_role(superuser, operator, _statement(warning))
    ) == []
    assert _grantee_acl_entries(superuser, grantor) == before_grantor_acl
    with superuser.connect() as connection:
        assert connection.scalar(schema_acl) == before_schema_acl
    _assert_lockdown_closed(migration_runner)


def test_lockdown_reports_grants_from_promoted_superuser_for_manual_recovery(
    exposed_database, superuser, server_roles
):
    grantor = server_roles("grantor", "NOSUPERUSER")
    _run_sql(
        exposed_database,
        f'CREATE TABLE public.historical_grant (id int); '
        f'GRANT SELECT ON public.historical_grant TO "{grantor}" WITH GRANT OPTION;',
    )
    _run_as_session_role(
        superuser, grantor, "GRANT SELECT ON public.historical_grant TO anon;"
    )
    _run_sql(superuser, f'ALTER ROLE "{grantor}" SUPERUSER;')

    (warning,) = _warnings(_run_sql(exposed_database, LOCKDOWN.read_text()))
    assert f"{grantor} granted anon SELECT on public.historical_grant" in warning
    assert "Resolve this historical grant during role maintenance" in warning
    assert "; revoke it with: " not in warning
    assert Privilege("anon", "r", "historical_grant", "SELECT") in _data_api_access(
        exposed_database
    )

    # A database administrator resolves the role change separately and reruns 005.
    _run_sql(superuser, f'ALTER ROLE "{grantor}" NOSUPERUSER;')
    (warning,) = _warnings(_run_sql(exposed_database, LOCKDOWN.read_text()))
    assert _warnings(_run_sql(superuser, _statement(warning))) == []
    _assert_lockdown_closed(exposed_database)


def test_kept_grant_transaction_rolls_back_if_another_grant_depends_on_its_option(
    exposed_database, superuser, server_roles, owner
):
    grantor = server_roles("grantor", "NOSUPERUSER")
    outsider = server_roles("outsider", "NOSUPERUSER")
    operator = server_roles(
        "operator", f'NOSUPERUSER INHERIT IN ROLE "{owner}", "{grantor}"'
    )
    _run_sql(
        exposed_database,
        f'CREATE TABLE public.other_dependency (id int, c int); '
        f'GRANT SELECT ON public.other_dependency TO "{grantor}" WITH GRANT OPTION;',
    )
    _run_as_session_role(
        superuser,
        grantor,
        'GRANT SELECT (c) ON public.other_dependency TO anon; '
        f'GRANT SELECT (c) ON public.other_dependency TO "{outsider}";',
    )
    _run_sql(
        exposed_database, f'REVOKE ALL ON public.other_dependency FROM "{grantor}";'
    )
    warnings = _warnings(_run_sql(exposed_database, LOCKDOWN.read_text()))
    assert len(warnings) == 1
    assert "2BP01" in warnings[0]
    before = _access_snapshot(superuser)
    before_grantor = _grantee_acl_entries(superuser, grantor)
    with pytest.raises(DependentObjectsStillExist) as raised:
        _run_as_session_role(superuser, operator, _statement(warnings[0]))
    assert raised.value.pgcode == "2BP01"
    assert _access_snapshot(superuser) == before
    assert _grantee_acl_entries(superuser, grantor) == before_grantor
    assert _warnings(_run_sql(exposed_database, LOCKDOWN.read_text())) == warnings


@pytest.mark.parametrize("closing", ["cascade", "kept grants"])
def test_a_column_grant_left_by_cascade_closes_with_the_rerun_transaction(
    exposed_database, superuser, owner, closing
):
    """P8: a table CASCADE can leave authenticated's column grant to PUBLIC."""
    _run_sql(
        exposed_database,
        "CREATE TABLE public.cascade_columns (id int, c int); "
        "GRANT SELECT ON public.cascade_columns TO anon WITH GRANT OPTION;",
    )
    _run_as_session_role(
        superuser,
        "anon",
        "GRANT SELECT ON public.cascade_columns TO authenticated WITH GRANT OPTION;",
    )
    _run_as_session_role(
        superuser,
        "authenticated",
        "GRANT SELECT (c) ON public.cascade_columns TO PUBLIC;",
    )
    warnings = _warnings(_run_sql(exposed_database, LOCKDOWN.read_text()))
    cascade = [warning for warning in warnings if " has passed on " in warning]
    assert len(cascade) == 1
    if closing == "kept grants":
        for warning in warnings:
            if warning not in cascade:
                assert _warnings(
                    _run_as_session_role(superuser, owner, _statement(warning))
                ) == []
        _assert_lockdown_closed(exposed_database)
        return
    assert _warnings(
        _run_as_session_role(superuser, owner, _statement(cascade[0]))
    ) == []
    assert _data_api_grants(superuser) == {
        Grant("public.cascade_columns", "c", "PUBLIC", "authenticated", "SELECT")
    }
    warnings = _warnings(_run_sql(exposed_database, LOCKDOWN.read_text()))
    assert len(warnings) == 1
    before = _grantee_acl_entries(superuser, "authenticated")
    assert before == []
    assert _warnings(
        _run_as_session_role(superuser, owner, _statement(warnings[0]))
    ) == []
    assert _grantee_acl_entries(superuser, "authenticated") == before
    _assert_lockdown_closed(exposed_database)


def test_a_quoted_grantor_can_run_its_printed_statement(
    exposed_database, superuser, server_roles, owner
):
    """P9: quoted role names survive the warning's SET ROLE and REVOKE."""
    grantor = server_roles("Quoted Grantor", "NOSUPERUSER")
    operator = server_roles(
        "operator", f'NOSUPERUSER INHERIT IN ROLE "{owner}", "{grantor}"'
    )
    _run_sql(
        exposed_database,
        f'CREATE TABLE public.quoted_grantor (id int); '
        f'GRANT SELECT ON public.quoted_grantor TO "{grantor}" WITH GRANT OPTION;',
    )
    _run_as_session_role(
        superuser, grantor, "GRANT SELECT ON public.quoted_grantor TO anon;"
    )
    warnings = _warnings(_run_sql(exposed_database, LOCKDOWN.read_text()))
    assert len(warnings) == 1
    before = _grantee_acl_entries(superuser, grantor)
    assert _warnings(
        _run_as_session_role(superuser, operator, _statement(warnings[0]))
    ) == []
    assert _grantee_acl_entries(superuser, grantor) == before
    _assert_lockdown_closed(exposed_database)


@pytest.mark.parametrize("member", DATA_API_ROLES)
@pytest.mark.parametrize("inherits", [True, False])
def test_lockdown_warns_only_about_memberships_that_inherit_privileges(
    exposed_database, superuser, server_roles, owner, member, inherits
):
    """P10: the membership's INHERIT option, rather than rolinherit, controls 16+."""
    inherited_roles = [
        server_roles("Inherited Reader", "NOSUPERUSER"),
        server_roles("Other Inherited Reader", "NOSUPERUSER"),
    ]
    _run_sql(
        exposed_database,
        "CREATE TABLE public.inherited_notes (id int); "
        "INSERT INTO public.inherited_notes VALUES (1); "
        "CREATE FUNCTION public.inherited_reader() RETURNS bigint LANGUAGE sql "
        "SECURITY DEFINER AS $$ SELECT count(*) FROM public.inherited_notes $$; "
        + " ".join(
            f'GRANT SELECT ON public.inherited_notes TO "{role}"; '
            f'GRANT EXECUTE ON FUNCTION public.inherited_reader() TO "{role}";'
            for role in inherited_roles
        ),
    )
    with superuser.connect() as connection:
        version = connection.scalar(text("SELECT current_setting('server_version_num')::int"))
        bootstrap = connection.scalar(text("SELECT 10::regrole::text"))
    if version >= 160000:
        _run_sql(
            superuser,
            f"ALTER ROLE {member} {'NOINHERIT' if inherits else 'INHERIT'}; "
            + " ".join(
                f'GRANT "{role}" TO {member} WITH INHERIT {str(inherits).upper()};'
                for role in inherited_roles
            )
            # Repeating NOINHERIT does not alter an existing INHERIT TRUE membership.
            + (f" ALTER ROLE {member} NOINHERIT;" if inherits else ""),
        )
    else:
        _run_sql(
            superuser,
            f"ALTER ROLE {member} {'INHERIT' if inherits else 'NOINHERIT'}; "
            + " ".join(f'GRANT "{role}" TO {member};' for role in inherited_roles),
        )
    try:
        warnings = _warnings(_run_sql(exposed_database, LOCKDOWN.read_text()))
        expected = {
            Privilege(member, "r", "inherited_notes", "SELECT"),
            Privilege(member, "routine", "inherited_reader()", "EXECUTE"),
        }
        assert set(_data_api_access(exposed_database)) == (expected if inherits else set())
        with exposed_database.connect() as connection:
            if inherits:
                assert [
                    tuple(row)
                    for row in _rows_as(
                        connection, member, "SELECT public.inherited_reader()"
                    )
                ] == [(1,)]
            else:
                assert _denied(connection, member, "SELECT public.inherited_reader()")
        if inherits:
            assert len(warnings) == len(inherited_roles)
            # From 16, a superuser's grant records the bootstrap superuser as grantor.
            granted_by = f" granted by {bootstrap}" if version >= 160000 else ""
            assert {_statement(warning) for warning in warnings} == {
                f'revoke "{role}" from {member}{granted_by};' for role in inherited_roles
            }
            for warning in warnings:
                assert member in warning
                assert _warnings(_run_sql(superuser, _statement(warning))) == []
        else:
            assert warnings == []
        with exposed_database.connect() as connection:
            assert _denied(connection, member, "SELECT public.inherited_reader()")
        _assert_lockdown_closed(exposed_database)
    finally:
        _run_sql(
            superuser,
            " ".join(f'REVOKE "{role}" FROM {member};' for role in inherited_roles),
        )


def _anon_memberships(engine: Engine, role: str) -> list[tuple[Any, ...]]:
    """Each membership of anon in role, with the grantor PostgreSQL recorded."""
    with engine.connect() as connection:
        return [
            tuple(row)
            for row in connection.execute(
                text(
                    "SELECT m.grantor::regrole::text FROM pg_auth_members AS m "
                    "WHERE m.roleid = CAST(:role AS regrole) AND m.member = 'anon'::regrole"
                ),
                {"role": f'"{role}"'},
            )
        ]


@pytest.mark.parametrize("grantor_kind", ["superuser", "operator's role", "another role"])
def test_the_printed_membership_revoke_needs_the_grantors_privileges(
    exposed_database, superuser, server_roles, owner, grantor_kind
):
    """From PostgreSQL 16, a revoke removes only a membership that its role granted.

    The operator inherits one role that holds ADMIN OPTION on the inherited role and
    is not a superuser, like Supabase's postgres role in the SQL editor.
    """
    inherited = server_roles("Granted Reader", "NOSUPERUSER")
    holders = [
        server_roles("membership_admin", "NOSUPERUSER"),
        server_roles("other_membership_admin", "NOSUPERUSER"),
    ]
    operator = server_roles("membership_operator", f'NOSUPERUSER INHERIT IN ROLE "{holders[0]}"')
    _run_sql(
        exposed_database,
        "CREATE TABLE public.granted_notes (id int); "
        "INSERT INTO public.granted_notes VALUES (1); "
        f'GRANT SELECT ON public.granted_notes TO "{inherited}";',
    )
    with superuser.connect() as connection:
        version = connection.scalar(text("SELECT current_setting('server_version_num')::int"))
        bootstrap = connection.scalar(text("SELECT 10::regrole::text"))
    _run_sql(
        superuser,
        " ".join(f'GRANT "{inherited}" TO "{holder}" WITH ADMIN OPTION;' for holder in holders)
        + ("" if version >= 160000 else " ALTER ROLE anon INHERIT;"),
    )
    grant = f'GRANT "{inherited}" TO anon' + (" WITH INHERIT TRUE;" if version >= 160000 else ";")
    grantor = {
        "superuser": None,
        "operator's role": holders[0],
        "another role": holders[1],
    }[grantor_kind]
    if grantor is None:
        _run_sql(superuser, grant)
    else:
        _run_as_session_role(superuser, grantor, grant)
    try:
        warnings = [
            warning
            for warning in _warnings(_run_sql(exposed_database, LOCKDOWN.read_text()))
            if inherited in warning
        ]
        assert len(warnings) == 1, warnings
        statement = _statement(warnings[0])
        assert Privilege("anon", "r", "granted_notes", "SELECT") in set(
            _data_api_access(exposed_database)
        )
        if version < 160000:
            # Before 16, any role with ADMIN OPTION removes the membership.
            assert statement == f'revoke "{inherited}" from anon;'
            assert _warnings(_run_as_session_role(superuser, operator, statement)) == []
        else:
            with superuser.connect() as connection:
                recorded = (
                    bootstrap
                    if grantor is None
                    else connection.scalar(text("SELECT quote_ident(:name)"), {"name": grantor})
                )
            assert _anon_memberships(superuser, inherited) == [(recorded,)]
            assert f"that {recorded} granted" in warnings[0]
            assert statement == f'revoke "{inherited}" from anon granted by {recorded};'
            if grantor == holders[0]:
                assert _warnings(_run_as_session_role(superuser, operator, statement)) == []
            else:
                with pytest.raises(InsufficientPrivilege):
                    _run_as_session_role(superuser, operator, statement)
                assert _anon_memberships(superuser, inherited) == [(recorded,)]
                if grantor is None:
                    assert _warnings(_run_sql(superuser, statement)) == []
                else:
                    assert _warnings(_run_as_session_role(superuser, grantor, statement)) == []
        assert _anon_memberships(superuser, inherited) == []
        _assert_lockdown_closed(exposed_database)
    finally:
        for (recorded,) in _anon_memberships(superuser, inherited):
            _run_sql(
                superuser,
                f'REVOKE "{inherited}" FROM anon'
                + (f" GRANTED BY {recorded};" if version >= 160000 else ";"),
            )


MembershipStep = tuple[str, str, str | None, bool, bool]


def _granted(
    member: str, grantor: str | None = None, admin: bool = False, inherit: bool = True
) -> MembershipStep:
    """Grant the role to member, as grantor, or as the superuser when grantor is None."""
    return ("grant", member, grantor, admin, inherit)


def _revoked(member: str, grantor: str | None = None) -> MembershipStep:
    """Revoke the membership that grantor gave member, as the superuser."""
    return ("revoke", member, grantor, False, False)


def _server_version(engine: Engine) -> int:
    with engine.connect() as connection:
        return connection.scalar(text("SELECT current_setting('server_version_num')::int"))


def _bootstrap_superuser(engine: Engine) -> str:
    with engine.connect() as connection:
        return connection.scalar(text("SELECT 10::regrole::text"))


def _apply_membership_step(
    superuser: Engine, role: str, names: dict[str, str], step: MembershipStep
) -> None:
    verb, member, grantor, admin, inherit = step
    if verb == "grant":
        grant = f'GRANT "{role}" TO "{names[member]}" WITH ADMIN {admin}, INHERIT {inherit};'
        if grantor is None:
            _run_sql(superuser, grant)
        else:
            _run_as_session_role(superuser, names[grantor], grant)
    else:
        recorded = _bootstrap_superuser(superuser) if grantor is None else f'"{names[grantor]}"'
        _run_sql(superuser, f'REVOKE "{role}" FROM "{names[member]}" GRANTED BY {recorded};')


def _memberships(engine: Engine, role: str) -> set[tuple[str, str]]:
    """The member and grantor of each membership in role, quoted as 005 quotes them."""
    with engine.connect() as connection:
        return {
            tuple(row)
            for row in connection.execute(
                text(
                    "SELECT m.member::regrole::text, m.grantor::regrole::text "
                    "FROM pg_auth_members AS m "
                    "JOIN pg_roles AS r ON r.oid = m.roleid WHERE r.rolname = :role"
                ),
                {"role": role},
            )
        }


def _inherited_memberships(engine: Engine, role: str) -> set[tuple[str, str]]:
    """The memberships in role through which anon or authenticated inherits it."""
    with engine.connect() as connection:
        return {
            tuple(row)
            for row in connection.execute(
                text(
                    "SELECT m.member::regrole::text, m.grantor::regrole::text "
                    "FROM pg_auth_members AS m "
                    "JOIN pg_roles AS r ON r.oid = m.roleid "
                    "JOIN pg_roles AS holder ON holder.oid = m.member "
                    "WHERE r.rolname = :role AND m.inherit_option "
                    "AND holder.rolname IN ('anon', 'authenticated')"
                ),
                {"role": role},
            )
        }


def _membership_revoke(role: str, membership: tuple[str, str]) -> str:
    return f'revoke "{role}" from {membership[0]} granted by {membership[1]};'


def _inherits(engine: Engine, member: str, role: str) -> bool:
    with engine.connect() as connection:
        return connection.scalar(
            text("SELECT pg_has_role(:member, :role, 'USAGE')"),
            {"member": member, "role": role},
        )


def _membership_warnings(engine: Engine, role: str) -> list[str]:
    return [
        warning for warning in _warnings(_run_sql(engine, LOCKDOWN.read_text())) if role in warning
    ]


def _named_membership(
    warning: str, role: str, memberships: set[tuple[str, str]]
) -> tuple[str, str]:
    """The one membership in role that a 005 warning names, as (member, grantor)."""
    text = warning.removeprefix("WARNING:").strip()
    named = [
        (member, grantor)
        for member, grantor in memberships
        if text.startswith(
            (
                f'{member} holds "{role}" through a membership that {grantor} granted',
                f'{member} inherits privileges from "{role}" through a direct membership '
                f"that {grantor} granted",
            )
        )
    ]
    assert len(named) == 1, (warning, named)
    return named[0]


def _printed_statements(warnings: list[str]) -> list[str]:
    """The statements that 005's membership warnings print, in printed order."""
    return [_statement(warning) for warning in warnings if "; revoke it with: " in warning]


def _run_as_warned(superuser: Engine, role: str, warnings: list[str]) -> list[str]:
    """Run every printed membership statement in one transaction, each as its warning says.

    Each warning says who can run its statement, and this checks that against the
    catalog first. When the warning names only a superuser, because the role or
    the grantor is one, the superuser runs the statement. Otherwise a new role
    that inherits the grantor runs it, and that role also gets the ADMIN OPTION
    on the role when the warning says the grantor holds none of its own. Returns
    the warnings PostgreSQL sent while the transaction ran.
    """
    deputies: list[str] = []
    cascaded: list[str] = []
    batch = ["BEGIN;"]
    try:
        for warning in warnings:
            if "; revoke it with: " not in warning:
                assert "so it needs no statement of its own." in warning, warning
                assert any(
                    f"The CASCADE printed for {source} removes it too" in warning
                    for source in cascaded
                ), (cascaded, warning)
                continue
            statement = _statement(warning)
            member, grantor = statement.removeprefix(f'revoke "{role}" from ').split(" granted by ")
            grantor = grantor.removesuffix(";")
            if grantor.endswith(" cascade"):
                grantor = grantor.removesuffix(" cascade")
                cascaded.append(f"the membership that {member} holds from {grantor}")
            with superuser.connect() as connection:
                role_is_superuser, grantor_is_superuser, grantor_holds_option = (
                    connection.execute(
                        text(
                            "SELECT r.rolsuper, g.rolsuper, EXISTS ("
                            "  SELECT FROM pg_auth_members AS m"
                            "  WHERE m.roleid = r.oid AND m.member = g.oid AND m.admin_option) "
                            "FROM pg_roles AS r, pg_roles AS g "
                            "WHERE r.oid = CAST(:role AS regrole) "
                            "  AND g.oid = CAST(:grantor AS regrole)"
                        ),
                        {"role": f'"{role}"', "grantor": grantor},
                    ).one()
                )
            only_superuser = role_is_superuser or grantor_is_superuser
            lacks_option = not only_superuser and not grantor_holds_option
            if role_is_superuser:
                runner = f'"{role}" has SUPERUSER, so only a superuser can remove it'
            elif grantor_is_superuser:
                runner = "A superuser can remove it"
            elif grantor_holds_option:
                runner = (
                    "A superuser can remove it, and so can a role with the privileges "
                    f"of {grantor}"
                )
            else:
                runner = (
                    f"A superuser can remove it. {grantor} holds no ADMIN OPTION of its own "
                    f'on "{role}", so a role with the privileges of {grantor} also needs that '
                    "option to remove it"
                )
            assert (
                f"{runner}; revoke it with: " in warning
                or f"{runner}. The statement uses CASCADE" in warning
            ), (runner, warning)
            if not only_superuser:
                deputy = f"uk_chat_deputy_{uuid4().hex[:8]}"
                _run_sql(
                    superuser,
                    f'CREATE ROLE "{deputy}" NOLOGIN NOSUPERUSER INHERIT; '
                    f'GRANT {grantor} TO "{deputy}" WITH INHERIT TRUE;',
                )
                deputies.append(deputy)
                if lacks_option:
                    _run_sql(
                        superuser,
                        f'GRANT "{role}" TO "{deputy}" WITH ADMIN TRUE, INHERIT FALSE, SET FALSE;',
                    )
                batch.append(f'SET ROLE "{deputy}"; {statement} RESET ROLE;')
            else:
                batch.append(statement)
        batch.append("COMMIT;")
        return _warnings(_run_sql(superuser, " ".join(batch)))
    finally:
        for deputy in deputies:
            _run_sql(superuser, f'DROP ROLE "{deputy}"')


@pytest.fixture
def membership_names(superuser: Engine, server_roles) -> dict[str, str]:
    """The role behind each name in a history of grants, from PostgreSQL 16."""
    if _server_version(superuser) < 160000:
        pytest.skip("Before PostgreSQL 16, one membership never depends on another")
    return {
        "anon": "anon",
        "authenticated": "authenticated",
        "outsider": server_roles("Outside Holder", "NOSUPERUSER"),
        "second": server_roles("Second Holder", "NOSUPERUSER"),
    }


@pytest.mark.parametrize(
    "history, stays",
    [
        pytest.param(
            [_granted("anon", admin=True), _granted("authenticated", "anon")],
            [],
            id="anon grants authenticated",
        ),
        pytest.param(
            [_granted("authenticated", admin=True), _granted("anon", "authenticated")],
            [],
            id="authenticated grants anon",
        ),
        pytest.param(
            [_granted("anon", admin=True), _granted("outsider", "anon")],
            [],
            id="anon grants an outsider",
        ),
        pytest.param(
            [_granted("anon", admin=True), _granted("authenticated", "anon", inherit=False)],
            [],
            id="anon grants authenticated a membership that inherits nothing",
        ),
        pytest.param(
            [
                _granted("anon", admin=True),
                _granted("outsider", "anon", admin=True, inherit=False),
                _granted("authenticated", "outsider"),
            ],
            [],
            id="a chain through an outsider",
        ),
        pytest.param(
            [
                _granted("anon", admin=True),
                _granted("outsider", "anon", admin=True, inherit=False),
                _granted("second", "outsider"),
            ],
            [],
            id="anon's option reaches a role two grants away",
        ),
        pytest.param(
            [
                _granted("outsider", admin=True, inherit=False),
                _granted("anon", "outsider"),
                _granted("outsider", admin=False, inherit=False),
            ],
            [("outsider", None)],
            id="the grantor lost its option after it granted anon",
        ),
        pytest.param(
            [
                _granted("anon", admin=True),
                _granted("authenticated", "anon"),
                _granted("anon", admin=False),
            ],
            [],
            id="anon lost its option after it granted authenticated",
        ),
        pytest.param(
            [
                _granted("anon", admin=True),
                _granted("authenticated", admin=True),
                _granted("anon", "authenticated", admin=True),
                _granted("authenticated", "anon", admin=True),
            ],
            [],
            id="each gives the other ADMIN OPTION and keeps its own root",
        ),
        pytest.param(
            [
                _granted("authenticated", admin=True),
                _granted("anon", "authenticated", admin=True),
                _granted("authenticated", "anon"),
            ],
            [],
            id="authenticated gets a second membership from its own grantee",
        ),
        pytest.param(
            [_granted("anon", admin=True), _granted("anon", "anon")],
            [],
            id="anon grants itself",
        ),
        pytest.param(
            [_granted("anon", admin=True, inherit=False), _granted("authenticated", "anon")],
            [("anon", None)],
            id="the grantor keeps its option through a membership that inherits nothing",
        ),
        pytest.param(
            [
                _granted("second", admin=True),
                _granted("anon", admin=True),
                _granted("anon", "second", admin=True, inherit=False),
                _granted("outsider", "anon"),
            ],
            [("second", None), ("anon", "second"), ("outsider", "anon")],
            id="a second ADMIN OPTION leaves the outsider out of the plan",
        ),
        pytest.param(
            [
                _granted("second", admin=True, inherit=False),
                _granted("anon", admin=True),
                _granted("outsider", "anon"),
                _granted("anon", "second", admin=True),
                _revoked("anon"),
            ],
            [("second", None)],
            id="the grantor's only option is newer than the membership it granted",
        ),
        pytest.param(
            [
                _granted("anon", admin=True),
                _granted("outsider", "anon"),
                _granted("anon", admin=False),
            ],
            [("outsider", "anon")],
            id="a later grant took the grantor's option and left its grantee alone",
        ),
        pytest.param(
            [
                _granted("second", admin=True, inherit=False),
                _granted("anon", admin=True),
                _granted("anon", "second", inherit=False),
                _granted("outsider", "anon"),
            ],
            [("second", None), ("anon", "second")],
            id="a kept membership without ADMIN OPTION leaves the grantor without one",
        ),
        pytest.param(
            [
                _granted("second", admin=True, inherit=False),
                _granted("authenticated", admin=True, inherit=False),
                _granted("anon", admin=True),
                _granted("outsider", "anon"),
                _granted("anon", "second", admin=True),
                _revoked("anon"),
                _granted("anon", "authenticated", inherit=False),
            ],
            [("second", None), ("authenticated", None), ("anon", "authenticated")],
            id="a membership without ADMIN OPTION starts no chain",
        ),
    ],
)
def test_printed_membership_statements_run_in_order_and_close_both_roles(
    exposed_database, superuser, membership_names, server_roles, history, stays
):
    """Each statement runs in the printed order, and together they close both roles.

    PostgreSQL 16+ refuses to take a role's last ADMIN OPTION while a membership
    it granted stands, even when that membership gives anon and authenticated
    nothing. Each statement runs as the role its warning names, and all of them
    run in one transaction.
    """
    role = server_roles("Granted Reader", "NOSUPERUSER")
    _run_sql(
        exposed_database,
        "CREATE TABLE public.granted_notes (id int); "
        f'GRANT SELECT ON public.granted_notes TO "{role}";',
    )
    for step in history:
        _apply_membership_step(superuser, role, membership_names, step)
    bootstrap = _bootstrap_superuser(superuser)

    def quoted(name: str | None) -> str:
        if name is None:
            return bootstrap
        return name if name in DATA_API_ROLES else f'"{membership_names[name]}"'

    expected_to_stay = {(quoted(member), quoted(grantor)) for member, grantor in stays}
    before = _memberships(superuser, role)
    inherited = _inherited_memberships(superuser, role)
    assert expected_to_stay <= before
    assert _inherits(superuser, "anon", role) or _inherits(superuser, "authenticated", role)

    warnings = _membership_warnings(exposed_database, role)

    assert _memberships(superuser, role) == before
    statements = [_statement(warning) for warning in warnings]
    assert sorted(statements) == sorted(
        _membership_revoke(role, membership) for membership in before - expected_to_stay
    )
    for warning in warnings:
        member = _statement(warning).split(" from ")[1].split(" granted by ")[0]
        grantor = _statement(warning).split(" granted by ")[1].rstrip(";")
        if (member, grantor) in inherited:
            assert f"{member} inherits privileges from" in warning, warning
        else:
            assert f"To keep {member} in the role" in warning, warning
    assert _run_as_warned(superuser, role, warnings) == []
    assert _memberships(superuser, role) == expected_to_stay
    assert not _inherits(superuser, "anon", role)
    assert not _inherits(superuser, "authenticated", role)
    _assert_lockdown_closed(exposed_database)


def test_a_membership_in_another_role_stays_out_of_the_plan(
    exposed_database, superuser, membership_names, server_roles
):
    """ADMIN OPTION on one role says nothing about the memberships in another."""
    role = server_roles("Granted Reader", "NOSUPERUSER")
    other = server_roles("Other Reader", "NOSUPERUSER")
    history = [
        _granted("second", admin=True, inherit=False),
        _granted("anon", admin=True),
        _granted("outsider", "anon"),
        _granted("anon", "second", admin=True),
        _revoked("anon"),
    ]
    for step in history:
        _apply_membership_step(superuser, role, membership_names, step)
    for step in [_granted("anon", admin=True, inherit=False), _granted("second", "anon")]:
        _apply_membership_step(superuser, other, membership_names, step)
    other_memberships = _memberships(superuser, other)

    warnings = _warnings(_run_sql(exposed_database, LOCKDOWN.read_text()))

    outsider = f'"{membership_names["outsider"]}"'
    second = f'"{membership_names["second"]}"'
    assert _printed_statements(warnings) == [
        _membership_revoke(role, (outsider, "anon")),
        _membership_revoke(role, ("anon", second)),
    ]
    assert _run_as_warned(superuser, role, warnings) == []
    assert _memberships(superuser, role) == {(second, _bootstrap_superuser(superuser))}
    assert _memberships(superuser, other) == other_memberships
    _assert_lockdown_closed(exposed_database)


def test_a_role_keeps_a_dependent_membership_through_a_new_grant(
    exposed_database, superuser, membership_names, server_roles
):
    """The warning about an outsider's membership tells how to keep it, and that works."""
    role = server_roles("Granted Reader", "NOSUPERUSER")
    outsider = membership_names["outsider"]
    for step in [_granted("anon", admin=True), _granted("outsider", "anon")]:
        _apply_membership_step(superuser, role, membership_names, step)

    warnings = _membership_warnings(exposed_database, role)
    assert f'To keep "{outsider}" in the role, grant it again as another role first' in warnings[0]

    _apply_membership_step(superuser, role, membership_names, _granted("outsider"))
    assert _run_as_warned(superuser, role, warnings) == []

    bootstrap = _bootstrap_superuser(superuser)
    assert _memberships(superuser, role) == {(f'"{outsider}"', bootstrap)}
    assert _inherits(superuser, outsider, role)
    assert not _inherits(superuser, "anon", role)
    _assert_lockdown_closed(exposed_database)


_LOOP_ROOTS = [
    _granted("anon", admin=True),
    _granted("authenticated", admin=True),
    _granted("anon", "authenticated", admin=True),
    _granted("authenticated", "anon", admin=True),
]


@pytest.mark.parametrize(
    "history, cascades",
    [
        pytest.param(
            [*_LOOP_ROOTS, _revoked("anon"), _revoked("authenticated")],
            [("anon", "authenticated")],
            id="anon and authenticated lost their roots",
        ),
        pytest.param(
            [
                *_LOOP_ROOTS,
                _revoked("anon"),
                _revoked("authenticated"),
                _granted("outsider", "anon"),
            ],
            [("anon", "authenticated")],
            id="the loop also gave an outsider the role",
        ),
        pytest.param(
            [
                *_LOOP_ROOTS,
                _granted("outsider", "authenticated", admin=True, inherit=False),
                _granted("second", "outsider"),
                _revoked("anon"),
                _revoked("authenticated"),
            ],
            [("anon", "authenticated")],
            id="the CASCADE reaches two grants past the loop",
        ),
        pytest.param(
            [
                _granted("anon", admin=True),
                _granted("outsider", admin=True),
                _granted("second", admin=True),
                _granted("outsider", "anon", admin=True, inherit=False),
                _granted("second", "anon", admin=True, inherit=False),
                _granted("anon", "outsider", admin=True),
                _granted("anon", "second", admin=True),
                _revoked("anon"),
                _revoked("outsider"),
                _revoked("second"),
            ],
            [("anon", "outsider"), ("anon", "second")],
            id="two loops run through anon",
        ),
    ],
)
def test_a_loop_of_admin_grants_takes_cascade(
    exposed_database, superuser, membership_names, server_roles, history, cascades
):
    """Once a loop of ADMIN grants has lost its roots, only CASCADE closes it.

    Each CASCADE also removes the memberships that depend on it, so 005 prints
    a statement only for a membership that the earlier statements leave standing,
    and names the others. A role with the grantor's privileges runs each one.
    """
    role = server_roles("Granted Reader", "NOSUPERUSER")
    for step in history:
        _apply_membership_step(superuser, role, membership_names, step)
    before = _memberships(superuser, role)

    def quoted(name: str) -> str:
        return name if name in DATA_API_ROLES else f'"{membership_names[name]}"'

    warnings = _membership_warnings(exposed_database, role)

    assert _memberships(superuser, role) == before
    assert all("comes only through a loop of grants" in warning for warning in warnings)
    assert sorted(_named_membership(warning, role, before) for warning in warnings) == sorted(
        before
    )
    statements = _printed_statements(warnings)
    assert statements == [
        _membership_revoke(role, (quoted(member), quoted(grantor))).replace(";", " cascade;")
        for member, grantor in cascades
    ]
    if len(cascades) == 2:
        # Anon still has its other ADMIN OPTION after the first plain revoke.
        first_plain = statements[0].replace(" cascade;", ";")
        assert _warnings(_run_sql(superuser, f"BEGIN; {first_plain} ROLLBACK;")) == []
        assert _memberships(superuser, role) == before
    plain = " ".join(statement.replace(" cascade;", ";") for statement in statements)
    with pytest.raises(DependentObjectsStillExist):
        _run_sql(superuser, f"BEGIN; {plain} ROLLBACK;")
    assert _memberships(superuser, role) == before

    assert _run_as_warned(superuser, role, warnings) == []
    assert _memberships(superuser, role) == set()
    _assert_lockdown_closed(exposed_database)


def test_a_loop_beside_memberships_the_walk_reaches(
    exposed_database, superuser, membership_names, server_roles
):
    """Plain revokes for what the walk reaches print first, then the loop's CASCADE.

    The outsider keeps its own ADMIN OPTION, so both of its grants start a chain
    and the loop's CASCADE leaves them alone. The warning for the membership the
    CASCADE takes with it names that CASCADE.
    """
    role = server_roles("Granted Reader", "NOSUPERUSER")
    outsider = f'"{membership_names["outsider"]}"'
    for step in [
        _granted("outsider", admin=True, inherit=False),
        _granted("anon", "outsider"),
        _granted("authenticated", "outsider"),
        *_LOOP_ROOTS,
        _revoked("anon"),
        _revoked("authenticated"),
    ]:
        _apply_membership_step(superuser, role, membership_names, step)
    before = _memberships(superuser, role)

    warnings = _membership_warnings(exposed_database, role)

    named = [_named_membership(warning, role, before) for warning in warnings]
    kept = {(outsider, _bootstrap_superuser(superuser))}
    assert sorted(named) == sorted(before - kept)
    statements = _printed_statements(warnings)
    assert sorted(statements[:2]) == sorted(
        _membership_revoke(role, (member, outsider)) for member in DATA_API_ROLES
    )
    assert statements[2:] == [
        _membership_revoke(role, ("anon", "authenticated")).replace(";", " cascade;")
    ]
    assert len(warnings) == 4
    assert (
        "The CASCADE printed for the membership that anon holds from authenticated removes it too"
        in warnings[3]
    )

    assert _run_as_warned(superuser, role, warnings) == []
    assert _memberships(superuser, role) == kept
    _assert_lockdown_closed(exposed_database)


def test_a_grantor_without_its_option_leaves_the_revoke_to_a_role_that_holds_one(
    exposed_database, superuser, membership_names, server_roles
):
    """GRANT ... WITH ADMIN FALSE takes the option even while the grantor's grant stands.

    PostgreSQL then refuses the printed revoke from the grantor and from every
    role that only shares its privileges, as the warning says. The grantor's
    ADMIN OPTION on another role changes nothing.
    """
    role = server_roles("Granted Reader", "NOSUPERUSER")
    other = server_roles("Other Reader", "NOSUPERUSER")
    outsider = membership_names["outsider"]
    for step in [
        _granted("outsider", admin=True, inherit=False),
        _granted("anon", "outsider"),
        _granted("outsider", admin=False, inherit=False),
    ]:
        _apply_membership_step(superuser, role, membership_names, step)
    _run_sql(superuser, f'GRANT "{other}" TO "{outsider}" WITH ADMIN TRUE, INHERIT FALSE;')

    warnings = _membership_warnings(exposed_database, role)

    assert len(warnings) == 1, warnings
    assert (
        f'"{outsider}" holds no ADMIN OPTION of its own on "{role}", so a role with the '
        "privileges" in warnings[0]
    )
    statement = _statement(warnings[0])
    assert statement == _membership_revoke(role, ("anon", f'"{outsider}"'))
    deputy = server_roles("deputy", f'NOSUPERUSER INHERIT IN ROLE "{outsider}"')
    for runner in (outsider, deputy):
        with pytest.raises(InsufficientPrivilege):
            _run_as_session_role(superuser, runner, statement)
    assert _inherits(superuser, "anon", role)
    _run_sql(superuser, f'GRANT "{role}" TO "{deputy}" WITH ADMIN TRUE, INHERIT FALSE, SET FALSE;')
    assert _warnings(_run_as_session_role(superuser, deputy, statement)) == []
    assert not _inherits(superuser, "anon", role)
    _assert_lockdown_closed(exposed_database)


def test_only_a_superuser_removes_a_membership_in_a_superuser_role(
    exposed_database, superuser, membership_names, server_roles
):
    """PostgreSQL lets only a superuser change who belongs to a superuser role.

    The warning says so although the grantor holds the ADMIN OPTION, and a role
    with both the grantor's privileges and that option can't run the statement.
    """
    role = server_roles("Superuser Reader", "SUPERUSER")
    outsider = membership_names["outsider"]
    _apply_membership_step(
        superuser, role, membership_names, _granted("outsider", admin=True, inherit=False)
    )
    _run_sql(superuser, f'GRANT "{role}" TO anon WITH INHERIT TRUE GRANTED BY "{outsider}";')

    warnings = _membership_warnings(exposed_database, role)

    assert len(warnings) == 1, warnings
    assert (
        f'"{role}" has SUPERUSER, so only a superuser can remove it; revoke it with: '
        in warnings[0]
    )
    statement = _statement(warnings[0])
    assert statement == _membership_revoke(role, ("anon", f'"{outsider}"'))
    deputy = server_roles("deputy", f'NOSUPERUSER INHERIT IN ROLE "{outsider}"')
    _run_sql(superuser, f'GRANT "{role}" TO "{deputy}" WITH ADMIN TRUE, INHERIT FALSE, SET FALSE;')
    for runner in (outsider, deputy):
        with pytest.raises(InsufficientPrivilege):
            _run_as_session_role(superuser, runner, statement)
    assert _inherits(superuser, "anon", role)
    assert _run_as_warned(superuser, role, warnings) == []
    assert not _inherits(superuser, "anon", role)
    _assert_lockdown_closed(exposed_database)


def test_before_16_a_membership_revoke_ignores_what_the_member_granted(
    exposed_database, superuser, server_roles
):
    """Before PostgreSQL 16, the printed order does not matter and no grantor appears."""
    if _server_version(superuser) >= 160000:
        pytest.skip("From PostgreSQL 16, a member's ADMIN OPTION can have dependents")
    role = server_roles("Granted Reader", "NOSUPERUSER")
    _run_sql(
        superuser,
        f'GRANT "{role}" TO anon WITH ADMIN OPTION; '
        "ALTER ROLE anon INHERIT; ALTER ROLE authenticated INHERIT;",
    )
    _run_as_session_role(superuser, "anon", f'GRANT "{role}" TO authenticated;')
    try:
        warnings = _membership_warnings(exposed_database, role)
        assert [_statement(warning) for warning in warnings] == [
            f'revoke "{role}" from anon;',
            f'revoke "{role}" from authenticated;',
        ]
        for warning in warnings:
            assert _warnings(_run_sql(superuser, _statement(warning))) == [], warning
        assert not _inherits(superuser, "anon", role)
        assert not _inherits(superuser, "authenticated", role)
        _assert_lockdown_closed(exposed_database)
    finally:
        _run_sql(
            superuser,
            f'REVOKE "{role}" FROM anon; REVOKE "{role}" FROM authenticated; '
        )


MEMBERSHIP_NAMES = ["anon", "authenticated", "outsider", "second"]


@settings(
    max_examples=60,
    deadline=None,
    database=None,
    derandomize=True,
    phases=(Phase.explicit, Phase.generate),
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@example(
    history=[
        _granted("anon", admin=True),
        _granted("authenticated", admin=True),
        _granted("anon", "authenticated", admin=True),
        _granted("authenticated", "anon", admin=True),
        _revoked("anon"),
        _revoked("authenticated"),
    ]
)
@example(
    history=[
        _granted("outsider", admin=True),
        _granted("second", admin=True),
        _granted("anon", "outsider", admin=True),
        _granted("anon", "second", admin=True),
        _granted("authenticated", "anon", admin=True),
        _granted("outsider", "authenticated", admin=True),
        _granted("second", "anon"),
        _revoked("outsider"),
    ]
)
@given(
    history=st.lists(
        st.tuples(
            st.sampled_from(["grant", "grant", "grant", "revoke"]),
            st.sampled_from(MEMBERSHIP_NAMES),
            st.sampled_from([None, None, *MEMBERSHIP_NAMES]),
            st.booleans(),
            st.booleans(),
        ),
        max_size=16,
    )
)
def test_printed_membership_statements_undo_any_history_of_grants(
    locked_database, superuser, membership_names, history
):
    """For every catalog that grants and revokes can reach, from PostgreSQL 16:

    - a run changes no membership and prints the same warnings each time;
    - the warnings name every membership through which anon or authenticated
      inherits the role, one membership each;
    - PostgreSQL accepts the printed statements in one transaction, in the
      printed order, each from the role its warning names, and warns about none;
    - afterwards neither role inherits the role, and a rerun says nothing about it;
    - the statements remove exactly the memberships the warnings name; and
    - each membership that gives neither role access has to go: without its
      statement, PostgreSQL refuses a later one.
    """
    role = f"uk_chat_Granted Reader_{uuid4().hex[:8]}"
    _run_sql(superuser, f'CREATE ROLE "{role}" NOLOGIN')
    try:
        for step in history:
            try:
                _apply_membership_step(superuser, role, membership_names, step)
            except (DependentObjectsStillExist, InsufficientPrivilege, InvalidGrantOperation):
                # PostgreSQL refused this step, so the history goes on without it.
                pass
        before = _memberships(superuser, role)
        inherited = _inherited_memberships(superuser, role)

        warnings = _membership_warnings(locked_database, role)

        assert _membership_warnings(locked_database, role) == warnings
        assert _memberships(superuser, role) == before
        named = [_named_membership(warning, role, before) for warning in warnings]
        assert len(set(named)) == len(named)
        assert inherited <= set(named)
        statements = _printed_statements(warnings)
        plain = [statement.replace(" cascade;", ";") for statement in statements]
        if not any(statement.endswith(" cascade;") for statement in statements):
            assert plain == [_membership_revoke(role, membership) for membership in named]
            needed = set(plain) - {
                _membership_revoke(role, membership) for membership in inherited
            }
            for statement in needed:
                others = " ".join(other for other in plain if other != statement)
                with pytest.raises(DependentObjectsStillExist):
                    _run_sql(superuser, f"BEGIN; {others} ROLLBACK;")
            assert _memberships(superuser, role) == before

        assert _run_as_warned(superuser, role, warnings) == []

        after = _memberships(superuser, role)
        assert before - after == set(named)
        assert not _inherits(superuser, "anon", role)
        assert not _inherits(superuser, "authenticated", role)
        assert _membership_warnings(locked_database, role) == []
    finally:
        _run_sql(superuser, f'DROP ROLE "{role}"')


@pytest.mark.parametrize("closing", ["kept-grant statements", "cascade statements"])
def test_lockdown_warns_when_anon_has_passed_on_a_grant_option(
    exposed_database, superuser, owner, closing
):
    """Without CASCADE, PostgreSQL refuses to revoke a grant option someone used.

    anon holds a grant option on a partitioned table and one of its columns, a
    table, a column, a view, a sequence and a definer function, and grants each
    privilege to authenticated. On the view and the partitioned table's column,
    authenticated also gets the grant option and passes the privilege on to
    PUBLIC. 005 revokes nothing from anon on those six objects, warns, closes
    everything else and commits. Either set of statements the warnings give
    then closes the six.
    """
    _run_sql(
        exposed_database,
        f"""
        GRANT SELECT ON public.{PARTITIONED_TABLE} TO anon WITH GRANT OPTION;
        GRANT SELECT (ran_on) ON public.{PARTITIONED_TABLE} TO anon WITH GRANT OPTION;
        GRANT SELECT ON public.{UNMANAGED_TABLE} TO anon WITH GRANT OPTION;
        GRANT UPDATE (title) ON public.chat_conversations TO anon WITH GRANT OPTION;
        GRANT SELECT ON public.{VIEW} TO anon WITH GRANT OPTION;
        GRANT USAGE ON SEQUENCE public.standalone_sequence TO anon WITH GRANT OPTION;
        GRANT EXECUTE ON FUNCTION public.{DEFINER_FUNCTION} TO anon WITH GRANT OPTION;
        """,
    )
    _run_sql(
        superuser,
        f"""
        SET ROLE anon;
        GRANT SELECT ON public.{PARTITIONED_TABLE} TO authenticated;
        GRANT SELECT (ran_on) ON public.{PARTITIONED_TABLE} TO authenticated
          WITH GRANT OPTION;
        GRANT SELECT ON public.{UNMANAGED_TABLE} TO authenticated;
        GRANT UPDATE (title) ON public.chat_conversations TO authenticated;
        GRANT SELECT ON public.{VIEW} TO authenticated WITH GRANT OPTION;
        GRANT USAGE ON SEQUENCE public.standalone_sequence TO authenticated;
        GRANT EXECUTE ON FUNCTION public.{DEFINER_FUNCTION} TO authenticated;
        SET ROLE authenticated;
        GRANT SELECT (ran_on) ON public.{PARTITIONED_TABLE} TO PUBLIC;
        GRANT SELECT ON public.{VIEW} TO PUBLIC;
        """,
    )
    table_privileges = sorted(_privilege_types(exposed_database, "r"))
    sequence_privileges = sorted(_privilege_types(exposed_database, "s"))
    runs = f"public.{PARTITIONED_TABLE}"
    table = f"public.{UNMANAGED_TABLE}"
    view = f"public.{VIEW}"
    function = f"public.{DEFINER_FUNCTION}"
    everything = ", ".join(table_privileges)

    warnings = _warnings(_run_sql(exposed_database, LOCKDOWN.read_text()))
    assert warnings == [
        # Revoking SELECT on the table from authenticated also revokes its
        # SELECT on the column, which PUBLIC's grant depends on, so PUBLIC's
        # statement comes first.
        _passed_on_warning("anon", "table", runs, owner),
        _kept_warning("PUBLIC", "SELECT (ran_on)", "table", runs, "authenticated"),
        _kept_warning("authenticated", "SELECT", "table", runs, "anon"),
        _kept_warning("authenticated", "SELECT (ran_on)", "table", runs, "anon"),
        _kept_warning("anon", everything, "table", runs, owner),
        _kept_warning("anon", "SELECT (ran_on)", "table", runs, owner),
        _passed_on_warning("anon", "table", table, owner),
        _kept_warning("authenticated", "SELECT", "table", table, "anon"),
        _kept_warning("anon", everything, "table", table, owner),
        _passed_on_warning("anon", "table", "public.chat_conversations", owner),
        _kept_warning(
            "authenticated", "UPDATE (title)", "table", "public.chat_conversations", "anon"
        ),
        _kept_warning("anon", everything, "table", "public.chat_conversations", owner),
        _kept_warning("anon", "UPDATE (title)", "table", "public.chat_conversations", owner),
        # PUBLIC's grant depends on authenticated's grant option, so its
        # statement comes first.
        _passed_on_warning("anon", "table", view, owner),
        _kept_warning("PUBLIC", "SELECT", "table", view, "authenticated"),
        _kept_warning("authenticated", "SELECT", "table", view, "anon"),
        _kept_warning("anon", everything, "table", view, owner),
        _passed_on_warning("anon", "sequence", "public.standalone_sequence", owner),
        _kept_warning("authenticated", "USAGE", "sequence", "public.standalone_sequence", "anon"),
        _kept_warning(
            "anon", ", ".join(sequence_privileges), "sequence", "public.standalone_sequence", owner
        ),
        _passed_on_warning("anon", "function", function, owner),
        _kept_warning("authenticated", "EXECUTE", "function", function, "anon"),
        _kept_warning("anon", "EXECUTE", "function", function, owner),
    ]

    # Both roles keep what the warnings name on those six objects, and nothing
    # anywhere else.
    assert sorted(_data_api_access(exposed_database)) == sorted(
        [Privilege("anon", "p", PARTITIONED_TABLE, privilege) for privilege in table_privileges]
        + [Privilege("anon", "r", UNMANAGED_TABLE, privilege) for privilege in table_privileges]
        + [Privilege("anon", "r", "chat_conversations", privilege) for privilege in table_privileges]
        + [Privilege("anon", "v", VIEW, privilege) for privilege in table_privileges]
        + [
            Privilege("anon", "S", "standalone_sequence", privilege)
            for privilege in sequence_privileges
        ]
        + [
            Privilege("anon", "routine", DEFINER_FUNCTION, "EXECUTE"),
            Privilege("authenticated", "p", PARTITIONED_TABLE, "SELECT"),
            Privilege("authenticated", "r", UNMANAGED_TABLE, "SELECT"),
            Privilege("authenticated", "r", "chat_conversations", "UPDATE"),
            Privilege("authenticated", "v", VIEW, "SELECT"),
            Privilege("authenticated", "S", "standalone_sequence", "USAGE"),
            Privilege("authenticated", "routine", DEFINER_FUNCTION, "EXECUTE"),
        ]
    )
    # The rest of the run committed.
    with exposed_database.connect() as connection:
        assert connection.execute(_DEFAULT_GRANTS).all() == []
        assert connection.scalar(
            text(
                "SELECT bool_and(relrowsecurity) FROM pg_class "
                "WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'p')"
            )
        )

    # When a superuser runs them in the order 005 prints them, the kept-grant
    # statements close all six objects. So do the CASCADE statements on their
    # own.
    passed_on = [warning for warning in warnings if " has passed on " in warning]
    chosen = (
        [warning for warning in warnings if warning not in passed_on]
        if closing == "kept-grant statements"
        else passed_on
    )
    for warning in chosen:
        assert _warnings(_run_sql(superuser, _statement(warning))) == [], warning
    assert _data_api_grants(superuser) == set()
    assert _data_api_access(exposed_database) == []
    assert _warnings(_run_sql(exposed_database, LOCKDOWN.read_text())) == []


def test_lockdown_warns_about_defaults_for_every_schema(
    exposed_database, superuser, server_roles, owner
):
    """PostgreSQL adds public's defaults to the defaults for every schema."""
    delegate = server_roles("delegate", "NOSUPERUSER")
    other = server_roles("other", "NOSUPERUSER")
    # The owner belongs to this role only through a NOINHERIT role, so it
    # doesn't hold the role's privileges.
    distant = server_roles("distant", "NOSUPERUSER")
    bridge = server_roles("bridge", f'NOSUPERUSER NOINHERIT IN ROLE "{distant}"')
    _run_sql(
        superuser,
        f"""
        GRANT CREATE ON SCHEMA public TO "{delegate}";
        GRANT "{delegate}", "{bridge}" TO "{owner}";
        CREATE SCHEMA elsewhere;
        ALTER DEFAULT PRIVILEGES FOR ROLE "{owner}" GRANT SELECT ON TABLES TO anon;
        ALTER DEFAULT PRIVILEGES FOR ROLE "{owner}" GRANT USAGE ON SEQUENCES TO PUBLIC;
        ALTER DEFAULT PRIVILEGES FOR ROLE "{owner}"
          GRANT EXECUTE ON FUNCTIONS TO authenticated;
        ALTER DEFAULT PRIVILEGES FOR ROLE "{delegate}"
          GRANT INSERT ON TABLES TO authenticated, PUBLIC;
        -- No warning for any of these four. The first keeps PostgreSQL's
        -- EXECUTE for PUBLIC. The owner holds neither the other role's
        -- privileges nor the distant role's. The last applies in one schema
        -- other than public.
        ALTER DEFAULT PRIVILEGES FOR ROLE "{delegate}"
          GRANT EXECUTE ON FUNCTIONS TO service_role;
        ALTER DEFAULT PRIVILEGES FOR ROLE "{other}" GRANT SELECT ON TABLES TO anon;
        ALTER DEFAULT PRIVILEGES FOR ROLE "{distant}" GRANT SELECT ON TABLES TO anon;
        ALTER DEFAULT PRIVILEGES FOR ROLE "{owner}" IN SCHEMA elsewhere
          GRANT SELECT ON TABLES TO anon;
        """,
    )
    with exposed_database.connect() as connection:
        assert connection.execute(
            text(
                "SELECT pg_has_role(CAST(:role AS regrole), 'MEMBER'), "
                "pg_has_role(CAST(:role AS regrole), 'USAGE')"
            ),
            {"role": f'"{distant}"'},
        ).one() == (True, False)
        assert connection.execute(
            text(
                "SELECT defaclnamespace::regnamespace::text, defaclobjtype::text "
                "FROM pg_default_acl "
                "WHERE defaclrole = CAST(:role AS regrole) AND defaclnamespace <> 0 "
                "AND defaclnamespace <> 'public'::regnamespace"
            ),
            {"role": f'"{owner}"'},
        ).all() == [("elsewhere", "r")]
    suffix = "it creates in any schema; only a revoke without IN SCHEMA removes that default"
    expected_warnings = sorted(
        [
            f"WARNING:  {owner} grants anon privileges on each table {suffix}",
            f"WARNING:  {owner} grants PUBLIC privileges on each sequence {suffix}",
            f"WARNING:  {owner} grants authenticated privileges on each function {suffix}",
            f"WARNING:  {delegate} grants PUBLIC, authenticated privileges on each table "
            f"{suffix}",
        ]
    )
    assert sorted(_warnings(_run_sql(exposed_database, LOCKDOWN.read_text()))) == (
        expected_warnings
    )
    assert _data_api_access(exposed_database) == []
    with exposed_database.connect() as connection:
        # The owner's defaults in public grant none of the three anything.
        assert connection.execute(_DEFAULT_GRANTS).all() == []

    # Until the rerun, objects created later get what those defaults grant.
    _run_sql(
        exposed_database,
        """
        CREATE TABLE later_table (id int);
        CREATE SEQUENCE later_sequence;
        CREATE FUNCTION later_definer() RETURNS int LANGUAGE sql
          SECURITY DEFINER AS $$ SELECT 1 $$;
        """,
    )
    _run_sql(superuser, f'SET ROLE "{delegate}"; CREATE TABLE public.delegate_later (id int)')
    assert sorted(_data_api_access(exposed_database)) == sorted(
        [
            Privilege("anon", "r", "later_table", "SELECT"),
            Privilege("anon", "S", "later_sequence", "USAGE"),
            Privilege("authenticated", "S", "later_sequence", "USAGE"),
            Privilege("authenticated", "routine", "later_definer()", "EXECUTE"),
            Privilege("anon", "r", "delegate_later", "INSERT"),
            Privilege("authenticated", "r", "delegate_later", "INSERT"),
        ]
    )

    assert sorted(_warnings(_run_sql(exposed_database, LOCKDOWN.read_text()))) == (
        expected_warnings
    )
    assert _data_api_access(exposed_database) == []
    with exposed_database.connect() as connection:
        assert connection.scalar(
            text(
                "SELECT bool_and(relrowsecurity) FROM pg_class "
                "WHERE relname IN ('later_table', 'delegate_later')"
            )
        )


IDENTIFIERS = st.text(
    st.characters(exclude_categories=("Cs",), exclude_characters="\x00"),
    min_size=1,
    max_size=20,
).filter(lambda name: len(name.encode()) <= 63)
# PostgreSQL reserves these column names for system columns.
SYSTEM_COLUMNS = {"tableoid", "cmax", "xmax", "cmin", "xmin", "ctid"}


@settings(
    max_examples=25,
    deadline=None,
    database=None,
    derandomize=True,
    phases=(Phase.explicit, Phase.generate),
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@example(names=["text", "Mixed Case", 'quote"inside', "select", "Column Name"])
@example(names=["%s", "a.b", " ", "0", "%I"])
@given(names=st.lists(IDENTIFIERS, min_size=5, max_size=5, unique=True))
def test_lockdown_closes_objects_whatever_their_names(
    locked_database, superuser, helper, names
):
    """The lockdown quotes names through regclass and regprocedure.

    A helper role also passes on a grant option on each object, or on the
    table's column, so 005 keeps four grants and gives a statement for each.
    """
    table, view, sequence, function, column = names
    with locked_database.connect() as connection:
        existing = set(
            connection.scalars(
                text(
                    "SELECT relname::text FROM pg_class "
                    "WHERE relnamespace = 'public'::regnamespace"
                )
            )
        )
    assume(not {table, view, sequence} & existing)
    assume(column not in SYSTEM_COLUMNS)
    identifiers = {
        "table": sql.Identifier("public", table),
        "view": sql.Identifier("public", view),
        "sequence": sql.Identifier("public", sequence),
        "function": sql.Identifier("public", function),
        "column": sql.Identifier(column),
        "helper": sql.Identifier(helper),
    }
    _run_sql(
        locked_database,
        sql.SQL(
            """
            CREATE TABLE {table} ({column} int);
            CREATE VIEW {view} AS SELECT {column} FROM {table};
            CREATE SEQUENCE {sequence};
            CREATE FUNCTION {function}(item {table}) RETURNS int LANGUAGE sql
              SECURITY DEFINER AS 'SELECT 1';
            GRANT ALL ON {table}, {view} TO anon, authenticated, PUBLIC;
            GRANT ALL ON SEQUENCE {sequence} TO anon, authenticated, PUBLIC;
            GRANT ALL ON FUNCTION {function}({table}) TO anon, authenticated, PUBLIC;
            GRANT UPDATE ({column}) ON {table} TO {helper} WITH GRANT OPTION;
            GRANT SELECT ON {view} TO {helper} WITH GRANT OPTION;
            GRANT USAGE ON SEQUENCE {sequence} TO {helper} WITH GRANT OPTION;
            GRANT EXECUTE ON FUNCTION {function}({table}) TO {helper} WITH GRANT OPTION;
            """
        ).format(**identifiers),
    )
    _run_sql(
        superuser,
        sql.SQL(
            """
            SET ROLE {helper};
            GRANT UPDATE ({column}) ON {table} TO PUBLIC;
            GRANT SELECT ON {view} TO anon;
            GRANT USAGE ON SEQUENCE {sequence} TO authenticated;
            GRANT EXECUTE ON FUNCTION {function}({table}) TO anon;
            """
        ).format(**identifiers),
    )
    try:
        assert len({privilege.object for privilege in _data_api_access(locked_database)}) == 4

        warnings = _warnings(_run_sql(locked_database, LOCKDOWN.read_text()))
        assert len(warnings) == 4
        assert {grant.grantor for grant in _data_api_grants(superuser)} == {helper}
        with locked_database.connect() as connection:
            assert connection.scalar(
                text(
                    "SELECT relrowsecurity FROM pg_class "
                    "WHERE relnamespace = 'public'::regnamespace AND relname = :name"
                ),
                {"name": table},
            )

        # Each statement runs without a warning from PostgreSQL, and together
        # they close all four objects.
        for warning in warnings:
            assert _warnings(_run_sql(superuser, _statement(warning))) == [], warning
        assert _data_api_grants(superuser) == set()
        assert _data_api_access(locked_database) == []
        assert _warnings(_run_sql(locked_database, LOCKDOWN.read_text())) == []
    finally:
        _run_sql(
            locked_database,
            sql.SQL("DROP TABLE {table} CASCADE; DROP SEQUENCE {sequence}").format(
                **identifiers
            ),
        )


def test_alembic_lifecycle_runs_on_a_locked_database(locked_database):
    config = Config(str(ALEMBIC_CONFIG))
    assert verify_database_schema(locked_database) == _head()

    command.check(config)
    command.downgrade(config, "-1")
    command.upgrade(config, "head")

    assert verify_database_schema(locked_database) == _head()
    assert _data_api_access(locked_database) == []
    with locked_database.connect() as connection:
        tables = _public_tables(connection)
        for table in MANAGED_TABLES:
            for statement in _table_statements(table, tables[table]).values():
                assert _denied(connection, "anon", statement)


def test_lockdown_and_startup_check_read_no_application_rows(locked_database):
    # On every relation but alembic_version, the owner revokes its own
    # privileges and those of service_role, a role it inherits from.
    _run_sql(
        locked_database,
        """
        DO $$
        DECLARE
          relation regclass;
        BEGIN
          FOR relation IN
            SELECT oid::regclass FROM pg_class
            WHERE relnamespace = 'public'::regnamespace
              AND relkind IN ('r', 'p', 'v', 'm', 'f')
              AND relname <> 'alembic_version'
          LOOP
            EXECUTE format(
              'REVOKE ALL ON TABLE %s FROM CURRENT_USER, service_role', relation
            );
          END LOOP;
        END
        $$;
        """,
    )
    with locked_database.connect() as connection:
        with pytest.raises(ProgrammingError, match="permission denied"):
            connection.execute(text("SELECT 1 FROM public.chat_conversations LIMIT 1"))
    # The startup check reads catalogs and alembic_version; the lockdown reads
    # catalogs alone.
    assert verify_database_schema(locked_database) == _head()
    assert _warnings(_run_sql(locked_database, LOCKDOWN.read_text())) == []


def test_lockdown_asks_postgrest_to_reload_its_schema(exposed_database):
    listener = exposed_database.raw_connection()
    try:
        driver: Any = listener.driver_connection
        driver.autocommit = True
        with driver.cursor() as cursor:
            cursor.execute("LISTEN pgrst")
        _run_sql(exposed_database, LOCKDOWN.read_text())
        deadline = time.monotonic() + 10
        while not driver.notifies and time.monotonic() < deadline:
            wait_until_readable([driver], [], [], 0.5)
            driver.poll()
        assert [(notice.channel, notice.payload) for notice in driver.notifies] == [
            ("pgrst", "reload schema")
        ]
    finally:
        listener.close()


def test_tests_that_create_roles_take_turns_on_the_server(data_api_roles):
    del data_api_roles
    with _admin() as connection:
        assert (
            connection.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": SERVER_LOCK})
            is False
        )

    outcome: list[BaseException | None] = []

    def wait_briefly() -> None:
        try:
            with _server_lock(wait="100ms"):
                outcome.append(None)
        except BaseException as error:  # pytest.fail raises a BaseException.
            outcome.append(error)

    waiter = threading.Thread(target=wait_briefly, daemon=True)
    waiter.start()
    waiter.join(timeout=30)
    assert not waiter.is_alive(), "the wait for the server lock has no time limit"
    assert len(outcome) == 1
    assert isinstance(outcome[0], pytest.fail.Exception)
    assert "held the lockdown tests' server lock for 100ms" in str(outcome[0])
