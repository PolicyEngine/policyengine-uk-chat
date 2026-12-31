-- Report effective object privileges in public for the two PostgREST roles.
-- schema_usage records the separate privilege to look up names in public.
with roles as (
  select oid, rolname
  from pg_catalog.pg_roles
  where rolname in ('anon', 'authenticated')
), relations as (
  select c.oid, c.relkind, c.relowner, n.oid as schema_oid,
    pg_catalog.format('%I.%I', n.nspname, c.relname) as object_name,
    case c.relkind
      when 'v' then 'view'
      when 'm' then 'materialized view'
      when 'f' then 'foreign table'
      when 'S' then 'sequence'
      else 'table'
    end as object_kind
  from pg_catalog.pg_class as c
  join pg_catalog.pg_namespace as n on n.oid = c.relnamespace
  where n.nspname = 'public' and c.relkind in ('r', 'p', 'v', 'm', 'f', 'S')
), privileges as (
  select r.rolname as role, c.object_kind, c.object_name,
    pg_catalog.pg_get_userbyid(c.relowner) as owner, p.privilege_type as privilege,
    pg_catalog.has_schema_privilege(r.oid, c.schema_oid, 'USAGE') as schema_usage
  from relations as c
  cross join roles as r
  cross join lateral (
    select distinct privilege_type
    from pg_catalog.aclexplode(pg_catalog.acldefault(
      (case c.relkind when 'S' then 's' else 'r' end)::pg_catalog."char", c.relowner
    ))
  ) as p
  where case c.relkind
    when 'S' then pg_catalog.has_sequence_privilege(r.oid, c.oid, p.privilege_type)
    else pg_catalog.has_table_privilege(r.oid, c.oid, p.privilege_type)
  end

  union all

  select r.rolname, 'column', pg_catalog.format('%s.%I', c.object_name, a.attname),
    pg_catalog.pg_get_userbyid(c.relowner), p.privilege_type,
    pg_catalog.has_schema_privilege(r.oid, c.schema_oid, 'USAGE')
  from relations as c
  join pg_catalog.pg_attribute as a on a.attrelid = c.oid and not a.attisdropped
  cross join roles as r
  cross join lateral (
    select distinct privilege_type from pg_catalog.aclexplode(a.attacl)
  ) as p
  where c.relkind <> 'S'
    and pg_catalog.has_column_privilege(r.oid, c.oid, a.attnum, p.privilege_type)
    and not pg_catalog.has_table_privilege(r.oid, c.oid, p.privilege_type)

  union all

  select r.rolname, 'routine',
    pg_catalog.format('%I.%I(%s)', n.nspname, p.proname, pg_catalog.pg_get_function_identity_arguments(p.oid)),
    pg_catalog.pg_get_userbyid(p.proowner), 'EXECUTE',
    pg_catalog.has_schema_privilege(r.oid, n.oid, 'USAGE')
  from pg_catalog.pg_proc as p
  join pg_catalog.pg_namespace as n on n.oid = p.pronamespace
  cross join roles as r
  where n.nspname = 'public' and pg_catalog.has_function_privilege(r.oid, p.oid, 'EXECUTE')
)
select role, object_kind, object_name, owner, privilege, schema_usage
from privileges
order by role, object_kind, object_name, privilege;
