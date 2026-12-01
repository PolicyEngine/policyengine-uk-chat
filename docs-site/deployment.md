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

The deployment workflow upgrades Alembic and then deploys the backend. Run 005
separately using a PostgreSQL connection to the target database as the tables' owner.
Keep standard error visible or capture it in the operator's log, since it
contains warnings about retained access and the SQL to resolve it.

```bash
psql -X --set=ON_ERROR_STOP=1 --file=supabase/migrations/005_lock_down_data_api.sql
```

- **First release with 005.** Before merging, confirm the database is at the
  existing Alembic head, run 005, and resolve warnings about remaining access.
- **Later releases that add a table or routine.** Pause automatic deployment
  before merging. In one release window, run
  `alembic -c backend/alembic.ini upgrade head` from the release commit,
  rerun 005 and resolve access warnings, then deploy that same release. A
  newly created SECURITY DEFINER routine can receive PUBLIC EXECUTE and
  block startup. The old backend checks for its exact Alembic revision, so
  plan for downtime between the upgrade and deployment.

Retry 005 if it stops on a lock timeout. The backend refuses to start until the
database reaches its Alembic head and its role can bypass row-level security
on tables that have it. It also refuses while the Data API's `anon` or
`authenticated` role can use the backend's schema and either holds a privilege
on one of its tables or views or can execute one of its SECURITY DEFINER
functions or procedures that belong to no extension.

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
