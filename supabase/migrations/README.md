# Supabase-owned migrations

This directory is the migration history for Supabase-specific database objects.

- `001_billing.sql` and `003_token_usage_model_fields.sql` own billing tables
  that depend on Supabase Auth and row-level security behavior.
- `002_sharing.sql` and `004_conversation_session_unique.sql` are immutable
  historical files from before Alembic adoption. Their resulting conversation
  columns and indexes are represented by Alembic revision `0001`; do not use
  these files as the schema authority for a new database.
- `005_lock_down_data_api.sql` restricts object grants in `public` for the Data
  API's `anon` and `authenticated` roles and leaves schema `USAGE` in place.
  It prints SQL to revoke retained grants unless they require manual recovery.
  If an ordinary grantor lacks its own grant option, the SQL temporarily restores the option
  and restores the prior ACL in one transaction per grantor and object. A
  dependent grant outside that transaction can block restoration with 2BP01,
  which rolls the transaction back. A column grant can outlive a printed
  CASCADE; rerun 005 for its recovery SQL. The migration also warns about each
  direct inherited membership of either role and prints its REVOKE statement,
  which names the membership's grantor on PostgreSQL 16 and later; removing a
  membership affects every database on the server.

## Applying 005

Run 005 after each Alembic upgrade in the same release step, before deploying
the backend. Rerun it after any new table, view, materialized view, sequence,
routine, or grant in `public` and after a lock timeout. Apply 005 while other
sessions are creating no objects in `public`. A rerun processes objects
created during an earlier run, subject to the same ownership and signature
checks.

The production and preview deploy workflows pass the same URL as
`DATABASE_URL` and `ALEMBIC_DATABASE_URL`. Run 005 as that URL's role so its
new defaults apply to routines Alembic creates. 005 removes the built-in
PUBLIC EXECUTE on new routines that role creates in every schema. Other
creators keep their own defaults, including PostgreSQL's PUBLIC EXECUTE
unless their defaults remove it. New routines created by the running role
need explicit EXECUTE for other roles, including roles served by row-level
security policies that call them.

Run the following statement as the same role, in the same database, to undo
the global routine default change alone.

```sql
alter default privileges grant execute on functions to public;
```

It restores PostgreSQL's built-in default only if that role's defaults gave
PUBLIC EXECUTE on new routines before 005 ran. If the role had already
revoked it, the statement adds a grant the role's defaults didn't have.
Running 005 as another role, such as a recovery role, removes that role's
default too; undo it as that role.

## Manual recovery

- If the running role lacks `USAGE` on a schema required to resolve a routine's
  argument type (excluding unqualified `pg_catalog` types that resolve
  without `USAGE` under 005's search path), it skips that routine. Rerun 005
  as a role that can alter the routine and holds `USAGE` on those schemas.
- If the original grantor lacks `USAGE` on a schema required to resolve a
  routine's argument type (other than `public`, or `pg_catalog` when the
  printed type resolves without `USAGE`), the remaining grant needs manual
  recovery. So does a grant whose revoke needs a grant option from the
  routine's owner, when the owner lacks that `USAGE`. Printed recovery adds any
  missing `USAGE` on `public` itself.
- Only input argument types count in these cases. A procedure's `OUT`
  arguments don't, because PostgreSQL doesn't look up their types when it
  resolves the routine's name.
- Historical grants from promoted non-owner superusers need manual recovery
  during planned role maintenance.
- Run printed recovery SQL immediately after the run that produced it. If
  any ACL in `public` changes in between, rerun 005 and use the new statements.
  Printed statements can depend on the schema, object, and column ACLs at
  warning time.

Review `psql` stderr for skipped objects, retained grants, and membership
warnings. The catalog-only `supabase/data_api_privilege_report.sql` lists
the two roles' effective privileges on objects in `public`.

Alembic owns `chat_conversations` and every `capability_*` or
`waiting_capability_invocations` table. Do not add SQLModel table, column,
index, or constraint changes here. Follow
`docs/engineering/skills/database-migrations.md` instead.
