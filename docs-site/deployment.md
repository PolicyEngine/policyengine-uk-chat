# Deployment

```{warning}
The beta is paused and no backend is deployed. Since 2026-09-29 the production
Modal app has been stopped, the `Deploy to Modal` workflow disabled, and PR
preview deploys switched off in `.github/workflows/pr-beta-deploy.yml`. They
stay off until
[#128](https://github.com/PolicyEngine/policyengine-uk-chat/issues/128),
[#130](https://github.com/PolicyEngine/policyengine-uk-chat/issues/130) and
[#131](https://github.com/PolicyEngine/policyengine-uk-chat/issues/131) are
fixed. [#275](https://github.com/PolicyEngine/policyengine-uk-chat/issues/275)
records what was stopped and how to redeploy.
```

The backend can run in Docker or as the Modal ASGI app in `modal_app.py`. Both
install `backend/requirements.txt`, whose exact `policyengine[uk]` pin keeps the
policyengine.py runtime and its certified UK country package together.

## Modal

The Modal image uses Python 3.13 and installs the system and Python
dependencies. Dataset contents are materialized at runtime by
`pe.uk.ensure_datasets`. The application always uses the Enhanced FRS 2024-25
release pinned in `backend/engine/constants.py`; changing it requires a code
change and redeployment.

The web function runs FastAPI with the configured Modal secret, two CPUs, 4 GB
memory, and a 600-second timeout. `POLICYENGINE_DATA_FOLDER` controls the local
dataset cache location.

Billing is disabled by default with `BILLING_ENABLED=false`. While disabled,
the deployment secret sync deliberately omits backend Supabase and Stripe
credentials from the Modal runtime, even if those credentials remain stored in
GitHub Actions.

## Docker

`backend/Dockerfile` installs the same requirements and serves the FastAPI app.
Set the environment variables documented in `.env.example`, including
Anthropic, frontend Supabase auth, and allowed-host settings. Backend Supabase
and Stripe credentials are needed only when billing is explicitly enabled.
Access to a restricted Enhanced FRS source must also be available through
`HUGGING_FACE_TOKEN`.

## Database

The production and preview deploy workflows pass the same URL as
`DATABASE_URL` and `ALEMBIC_DATABASE_URL`. Run 005 as the role used by that
URL so the global routine default applies to routines Alembic creates. The
default removes built-in PUBLIC EXECUTE in every schema for future routines
created by that role. The current Alembic revisions create no routines. Other
creators keep their own defaults, and 005 leaves `USAGE` on `public` in place.

Choose a route for applying 005. On either route, run `select current_user;`
first and confirm it names the role in `ALEMBIC_DATABASE_URL`.

- With `psql`, name the connection: psql doesn't read the app's URL
  variables. Use the user, host, port and database from
  `ALEMBIC_DATABASE_URL`. Then read stderr for warnings about skipped objects,
  retained grants, memberships and default privileges, and for the printed
  recovery SQL.

```bash
psql "postgresql://USER@HOST:PORT/DATABASE" -X --set=ON_ERROR_STOP=1 \
  --file=supabase/migrations/005_lock_down_data_api.sql
```

- In the Supabase SQL editor, run `supabase/migrations/005_lock_down_data_api.sql`
  and then run `supabase/data_api_privilege_report.sql`. If the editor runs as
  a different role, use `psql` instead. The editor returns result rows through
  postgres-meta. Migration warnings are absent from the editor output. Read
  the closing report for remaining PostgreSQL object privileges and the
  separate schema `USAGE` field. The report shows neither default privileges
  for future objects nor recovery SQL, so an empty report can still come with
  warnings. To read them, rerun 005 with `psql`.

- **First run of 005.** Confirm the database is at the Alembic head. Check
  both requirements for the backend runtime role before applying 005.
  - It needs every table and sequence privilege the app uses through ownership,
    inheritance from a role other than `anon` or `authenticated`, or grants
    made to it directly. 005 revokes grants to PUBLIC and both roles.
    `BYPASSRLS` provides no table or sequence privileges.
  - It also needs to own the app's tables, inherit their owner's privileges,
    or have `BYPASSRLS`. 005 enables row-level security on each `public` table
    whose owner's privileges the running role holds. Forced row-level security
    also applies to ordinary owners.

  Startup validates the Alembic revision. The runtime grants and row-level
  security checks belong to the operator. Apply 005 after both checks pass
  and before the next backend deploy, and resolve retained grants right after
  that run. No deploy workflow runs 005, so an operator runs it by hand.
- **Every Alembic upgrade.** When enabled, the `Deploy to Modal` workflow in
  `.github/workflows/deploy.yml` runs on each push to `main`: it upgrades the
  database to the Alembic head and then deploys, with no 005 step in between.
  Pause automatic deployment before merging a change that adds an Alembic
  revision. In one release step, run
  `alembic -c backend/alembic.ini upgrade head` from the release commit,
  rerun 005 and resolve retained grants, then deploy that same release. The
  old backend checks for its exact Alembic revision, so plan for downtime
  between the upgrade and deployment.

Retry 005 if it stops on a lock timeout. Rerun it after any new table, view,
materialized view, sequence, routine, or grant in `public`. Run 005 while
other sessions are creating no objects in `public`. A rerun processes any
objects created during an earlier run, subject to the same ownership and
signature checks.

## Version checks

`GET /version` reports:

```json
{
  "engine": "policyengine.py",
  "engine_version": "<policyengine version>",
  "policyengine_uk": "<policyengine-uk version>"
}
```

Dependency update automation must update the runtime pin, tests, and deployed
image together. The UK Chat dataset is declared once as the pinned direct URI in
`backend/engine/constants.py`.

## Health and observability

Use `GET /health` for liveness. FastAPI and Modal process metadata are configured
through `policyengine-observability`; deployment failures should be checked in
the platform logs and the configured telemetry backend.
