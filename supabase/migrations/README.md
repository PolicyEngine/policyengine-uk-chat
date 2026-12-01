# Supabase-owned migrations

This directory is the migration history for Supabase-specific database objects.

- `001_billing.sql` and `003_token_usage_model_fields.sql` own billing tables
  that depend on Supabase Auth and row-level security behavior.
- `002_sharing.sql` and `004_conversation_session_unique.sql` are immutable
  historical files from before Alembic adoption. Their resulting conversation
  columns and indexes are represented by Alembic revision `0001`; do not use
  these files as the schema authority for a new database.
- `005_lock_down_data_api.sql` restricts object grants in `public` for the Data
  API's `anon` and `authenticated` roles. Run it after `alembic upgrade head`,
  again if it stops on a lock timeout, and again after a revision that adds a table
  or a function: until the rerun, PUBLIC can call a new function. It prints
  SQL to revoke retained grants and identifies historical grants from promoted
  non-owner superusers for manual recovery. If an ordinary
  grantor lacks its own grant option, the SQL temporarily restores the option
  and restores the prior ACL in one transaction per grantor and object. A
  dependent grant outside that transaction can block restoration with 2BP01,
  which rolls the transaction back. A column grant can outlive a printed
  CASCADE; rerun 005 for its recovery SQL. The migration also warns about each
  direct inherited membership of either role and prints its REVOKE statement,
  which names the membership's grantor on PostgreSQL 16 and later; removing a
  membership affects every database on the server. The backend
  refuses to start while either role can use its schema and execute a SECURITY
  DEFINER routine there that belongs to no extension.

Alembic owns `chat_conversations` and every `capability_*` or
`waiting_capability_invocations` table. Do not add SQLModel table, column,
index, or constraint changes here. Follow
`docs/engineering/skills/database-migrations.md` instead.
