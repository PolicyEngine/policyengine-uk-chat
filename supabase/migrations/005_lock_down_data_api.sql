-- Remove object grants to the Data API's anon and authenticated roles in public.
--
-- Supabase exposes the public schema by default. Legacy default privileges
-- grant both roles access to new objects there. This app reads nothing through
-- them: the backend connects directly, billing uses the service role, and the
-- frontend uses Supabase for auth only. The service role bypasses row-level
-- security. So does a table's owner, unless the table has FORCE ROW LEVEL
-- SECURITY and the owner lacks BYPASSRLS; this file leaves that setting
-- as it finds it. The backend's role must own the tables, inherit their owner's
-- privileges, or have BYPASSRLS.
--
-- This file revokes what PUBLIC, anon and authenticated hold here, including on
-- the billing tables. The "Users read own" policies in 001_billing.sql
-- stay, so unless another policy admits anon or authenticated, a SELECT grant
-- someone adds back still reaches only the signed-in user's rows.
--
-- Run it through psql after `alembic upgrade head` and review stderr. It changes
-- access only, reads no rows and can run more than once. It changes each object
-- whose owner's privileges the running role holds, and skips any other with a
-- warning naming the object and its owner.
--
-- PostgreSQL records a grantor with each grant. Each REVOKE acts as one role
-- and removes only the grants with that role as grantor. For that role,
-- PostgreSQL picks either the running role or a role that owns the object or
-- holds grant options on it and whose privileges the running role holds; a
-- superuser's REVOKE acts as the object's owner. When several roles qualify,
-- PostgreSQL doesn't specify which one it picks, and its REVOKE reference
-- recommends SET ROLE to choose. A grant with any other grantor stays, so the
-- file warns about grants that still reach PUBLIC, anon or authenticated and
-- names their grantor. Historical grants from a newly promoted non-owner
-- superuser require manual recovery. For other grantors with the needed
-- options in their own name, the warning gives a REVOKE as that role.
-- Otherwise it gives one transaction
-- for all that grantor's kept grants on the object: the owner temporarily gives
-- it the missing options, it revokes the grants, and the owner restores its
-- prior privileges, including column grants a table-level restore removes.
-- If another grant depends on a temporary option, the restore
-- fails with 2BP01 and PostgreSQL rolls the entire transaction back. Run the
-- printed statements in order, from a session that can SET ROLE as they name.
--
-- Without CASCADE, PostgreSQL refuses to revoke a privilege from a role that
-- has granted it on through its grant option. When anon or authenticated has
-- done that, the file revokes nothing from that role on that object and warns
-- with the CASCADE statement, which also revokes every grant that depends on
-- that option. The file never cascades by itself, since a cascade would also
-- revoke the grants anon or authenticated made to other roles. Either run that
-- statement and then the file again, or run the statements that follow the
-- warning. A column grant can outlive the CASCADE; a rerun then prints the
-- transaction for it. PostgreSQL can still refuse a printed statement without
-- CASCADE when a grant to another role depends on the option, or when anon and
-- authenticated gave each other one.
--
-- The file also warns about each direct role membership through which anon or
-- authenticated inherits privileges, and prints the REVOKE for it. On PostgreSQL
-- 16 and later the REVOKE names the membership's grantor, and PostgreSQL accepts
-- it from a superuser. Unless the role it revokes has SUPERUSER, PostgreSQL also
-- accepts it from a role with both the grantor's privileges and the ADMIN OPTION
-- on that role. Each warning says which roles can run it. PostgreSQL 16 and later
-- also refuse to take a role's last ADMIN OPTION on another role while a
-- membership it granted stands. So the file prints those memberships too, even
-- when they give anon and authenticated nothing, each ahead of the membership it
-- depends on: run the statements in the printed order. To keep a role in one of
-- those memberships, grant it again as another role first. Where an ADMIN OPTION
-- comes only through a loop of grants, PostgreSQL refuses to take a role's last
-- ADMIN OPTION in the loop while a membership that role granted stands, so
-- plain revokes can't close the loop.
-- There the file gives a CASCADE statement for each membership that earlier
-- statements leave standing, and the warnings name every membership each CASCADE
-- removes. The file never revokes a membership itself: memberships reach every
-- database on the server.
--
-- The file removes the running role's default grants to those three in public.
-- Other roles keep theirs. PostgreSQL also applies defaults for every schema in
-- public, so the file warns about each one that belongs to the running role, or
-- to a role whose privileges it holds, and grants anon or authenticated
-- anything, or grants PUBLIC anything on tables or sequences.
--
-- Rerun 005 after an Alembic upgrade and after any new table, view, materialized
-- view, sequence, routine or grant in public. The running role's global default
-- no longer grants PUBLIC EXECUTE on new routines. Routines created by another
-- role still get PostgreSQL's default PUBLIC EXECUTE unless that role's own
-- default privileges remove it.
--
-- If the file waits more than 5 seconds for a lock, it stops and changes
-- nothing; run it again. It takes an exclusive lock only to turn on a table's
-- row-level security or to drop one of the two billing policies below, so a
-- rerun locks only a table that still lacks row-level security or still has
-- one of those policies.

begin;

set local lock_timeout = '5s';

-- Qualify application names and resolve built-in argument types before
-- temporary types. Printed routine recovery uses the same search path.
set local search_path = pg_catalog, pg_temp;

do $$
declare
  recovery_begin constant text := 'begin; set local search_path = pg_catalog, pg_temp;';
  pg_catalog_schema constant oid := 'pg_catalog'::regnamespace;
  -- Return the argument type schemas that prevent role $1 from resolving
  -- routine $2's signature under search_path = pg_catalog, pg_temp. Built-in
  -- pg_catalog types require USAGE only when PostgreSQL emits a SQL-keyword
  -- spelling (or array of one) that the parser expands to pg_catalog.<type>.
  -- Printed recovery wraps missing public USAGE via schema_recovery when
  -- $3 (uses_public_wrapper) is 1.
  signature_blockers constant text := $sql$
    with required_schemas as (
      select distinct t.typnamespace as schema_oid
      from pg_proc as p
      cross join lateral unnest(p.proargtypes::oid[]) as arg(type_oid)
      join pg_type as t on t.oid = arg.type_oid
      join pg_type as base on base.oid = case
        when t.typelem <> 0 and format_type(t.oid, null) = format_type(t.typelem, null) || '[]'
        then t.typelem
        else t.oid
      end
      cross join lateral (select format_type(base.oid, null) as spelling) as emitted
      where p.oid = $2
        and (
          t.typnamespace <> $4
          or (
            left(emitted.spelling, 1) <> '"'
            and (
              emitted.spelling <> base.typname
              or exists (
                select 1 from pg_get_keywords() as kw
                where kw.word = emitted.spelling and kw.catcode <> 'U'
              )
            )
          )
        )
    )
    select string_agg(quote_ident(n.nspname), ', ' order by n.nspname)
    from required_schemas as req
    join pg_namespace as n on n.oid = req.schema_oid
    where not ($3 = 1 and n.oid = $5)
      and not has_schema_privilege($1, n.oid, 'USAGE')
  $sql$;
  schema_recovery constant text := $body$
declare
  added_usage text;
begin
  select string_agg(r.oid::regrole::text, ', ' order by r.oid)
  into added_usage
  from unnest(%1$L::oid[]) as r(oid)
  where not has_schema_privilege(r.oid, 'public', 'USAGE');
  if added_usage is not null then
    set role %2$s;
    execute 'grant usage on schema public to ' || added_usage;
    reset role;
  end if;

  execute %3$L;

  if added_usage is not null then
    set role %2$s;
    execute 'revoke usage on schema public from ' || added_usage;
    reset role;
  end if;
end
$body$;
  object record;
  role_name text;
  kept record;
  kept_grant record;
  needed_option record;
  prior_column record;
  warned_grantors oid[];
  remedy text;
  restore text;
  restore_columns text;
  relay_columns text;
  relay_role text;
  relay_usage text;
  public_schema record;
  runner_oid oid;
  role_check record;
  warning_prefix text;
  warning_suffix text;
  roles_needing_usage oid[];
  inaccessible_schemas text;
begin
  select r.oid
  into runner_oid
  from pg_roles as r
  where r.rolname = current_user;

  select n.oid, not exists (
      select from aclexplode(n.nspacl) as x
      where x.grantee = 0 and x.privilege_type = 'USAGE'
    ) as relay_needs_usage,
    (case when n.nspowner = to_regrole('pg_database_owner')
      then (select datdba from pg_database where datname = current_database())
      else n.nspowner
    end)::regrole as owner
  into public_schema
  from pg_namespace as n
  where n.nspname = 'public';

  for object in
    select *
    from (
      select
        c.oid,
        c.oid::regclass::text as name,
        case c.relkind when 'S' then 'sequence' else 'table' end as keyword,
        c.relname,
        c.relkind,
        c.relrowsecurity,
        c.relowner::regrole as owner,
        pg_has_role(c.relowner, 'USAGE') as can_alter
      from pg_class as c
      join pg_namespace as n on n.oid = c.relnamespace
      where n.nspname = 'public'
        and c.relkind in ('r', 'p', 'v', 'm', 'f', 'S')
      union all
      select
        p.oid,
        -- Procedure lookup without parameter modes can match an overload's
        -- full signature, including OUT arguments. FUNCTION lookup uses only
        -- input types and also accepts aggregates.
        case when p.prokind = 'p'
          then format('%I.%I(%s)', n.nspname, p.proname,
            pg_get_function_identity_arguments(p.oid))
          else p.oid::regprocedure::text
        end,
        case when p.prokind = 'p' then 'procedure' else 'function' end,
        null,
        null,
        null,
        p.proowner::regrole,
        pg_has_role(p.proowner, 'USAGE')
      from pg_proc as p
      join pg_namespace as n on n.oid = p.pronamespace
      where n.nspname = 'public'
    ) as objects
    order by relkind is null, relname, oid
  loop
    if not object.can_alter then
      raise warning 'skipped % (owner %): the running role does not own it',
        object.name, object.owner;
      continue;
    end if;

    if object.relkind is null then
      -- Only input types in proargtypes are resolved when looking up the
      -- routine name; a procedure's OUT arguments are skipped. Pass 0/1 rather
      -- than boolean literals so EXECUTE ... USING needs no explicit
      -- pg_catalog.bool lookup when pg_catalog USAGE is restricted.
      execute signature_blockers
        into inaccessible_schemas
        using runner_oid, object.oid, 0, pg_catalog_schema, public_schema.oid;
      if inaccessible_schemas is not null then
        raise warning 'skipped %: the running role lacks USAGE on argument type schemas %. Rerun 005 as a role that can alter the routine and has USAGE on those schemas.',
          object.name, inaccessible_schemas;
        continue;
      end if;
    end if;

    warning_prefix := case when object.relkind is null then recovery_begin || ' ' else '' end;
    warning_suffix := case when object.relkind is null then ' commit;' else '' end;

    if object.relkind in ('r', 'p') and not object.relrowsecurity then
      execute format('alter table %s enable row level security', object.name);
    end if;

    -- One statement for each role, so a grant option that one of them has
    -- passed on stops only that role's revoke.
    foreach role_name in array array['public', 'anon', 'authenticated'] loop
      begin
        execute format('revoke all on %s %s from %s', object.keyword, object.name, role_name);
      exception when dependent_objects_still_exist then
        raise warning '% has passed on a grant option on %, so this run revoked nothing from % there; this statement also revokes every grant that depends on that option: %set role %; revoke all on % % from % cascade; reset role;%',
          role_name, object.name, role_name, warning_prefix, quote_ident(current_user),
          object.keyword, object.name, role_name, warning_suffix;
      end;
    end loop;

    -- The billing policies admit every role. The service role bypasses row
    -- security and needs explicit table grants on projects without the legacy
    -- defaults or where it had access through PUBLIC.
    if object.relkind in ('r', 'p') and object.relname = 'user_credits' then
      grant select, insert, update on public.user_credits to service_role;
      drop policy if exists "Service manages credits" on public.user_credits;
    elsif object.relkind in ('r', 'p') and object.relname = 'token_usage' then
      grant select, insert on public.token_usage to service_role;
      drop policy if exists "Service inserts usage" on public.token_usage;
    end if;

    warned_grantors := array[]::oid[];
    for kept in
      with acl as (
        select null::name as column_name, x.grantor, x.grantee,
          x.privilege_type, x.is_grantable
        from pg_class as c
        cross join lateral aclexplode(c.relacl) as x
        where object.relkind is not null
          and c.oid = object.oid
        union all
        select a.attname, x.grantor, x.grantee, x.privilege_type, x.is_grantable
        from pg_attribute as a
        cross join lateral aclexplode(a.attacl) as x
        where object.relkind is not null
          and a.attrelid = object.oid
          and not a.attisdropped
        union all
        select null, x.grantor, x.grantee, x.privilege_type, x.is_grantable
        from pg_proc as p
        cross join lateral aclexplode(p.proacl) as x
        where object.relkind is null
          and p.oid = object.oid
      ), needed as (
        select
          acl.column_name,
          acl.grantor as grantor_oid,
          acl.grantor::regrole::text as grantor,
          case when acl.grantee = 0 then 'PUBLIC' else acl.grantee::regrole::text end
            as grantee,
          acl.privilege_type,
          case
            when acl.column_name is null then acl.privilege_type
            else format('%s (%I)', acl.privilege_type, acl.column_name)
          end as privilege,
          -- An inherited option does not make SET ROLE choose this grantor.
          -- A table-level option does, however, cover a column privilege.
          acl.grantor = object.owner::oid or exists (
            select 1 from acl as own
            where own.grantee = acl.grantor
              and own.privilege_type = acl.privilege_type
              and own.is_grantable
              and (own.column_name is null or own.column_name = acl.column_name)
          ) as has_direct_option,
          -- Restore only what the owner had granted at this exact ACL level.
          -- A table privilege is not a pre-existing column ACL entry.
          exists (
            select 1 from acl as prior
            where prior.grantee = acl.grantor
              and prior.grantor = object.owner::oid
              and prior.privilege_type = acl.privilege_type
              and prior.column_name is not distinct from acl.column_name
          ) as had_owner_privilege,
          acl.grantor in (
            select r.oid from pg_roles as r where r.rolname in ('anon', 'authenticated')
          ) as grantor_is_data_api,
          exists (
            select 1 from acl as given
            where given.grantor = acl.grantor
              and given.is_grantable
              and given.grantee <> given.grantor
              and given.grantee in (
                select r.oid from pg_roles as r where r.rolname in ('anon', 'authenticated')
              )
          ) as grantor_has_option_dependents,
          acl.grantee in (select made.grantor from acl as made) as grantee_made_grants
        from acl
        where acl.grantee = 0
          or acl.grantee in (
            select r.oid from pg_roles as r where r.rolname in ('anon', 'authenticated')
          )
      ), grouped as (
        select
          column_name, grantor_oid, grantor, grantee,
          grantor_is_data_api, grantor_has_option_dependents, grantee_made_grants,
          string_agg(privilege, ', ' order by privilege_type) as privileges,
          bool_or(not has_direct_option) as needs_option,
          jsonb_agg(jsonb_build_object(
            'privilege', privilege,
            'has_direct_option', has_direct_option,
            'had_owner_privilege', had_owner_privilege
          )) as details
        from needed
        group by column_name, grantor_oid, grantor, grantee,
          grantor_is_data_api, grantor_has_option_dependents, grantee_made_grants
      )
      select
        grouped.*,
        bool_or(needs_option) over (partition by grantor_oid) as needs_transaction,
        jsonb_agg(to_jsonb(grouped)) over (partition by grantor_oid) as grants
      from grouped
      -- Without CASCADE, PostgreSQL refuses to revoke a privilege from a role
      -- while grants that role made through its grant option remain. Grants
      -- that anon and authenticated made come first, and within each group,
      -- grants to a role that made no grant here come first. Each statement
      -- then runs after the statements for the grants that depend on it, unless
      -- anon and authenticated gave each other a grant option.
      -- Put the downstream grantor first across all columns: an upstream
      -- transaction can also revoke its table-level option, which must stay
      -- until it has revoked every column grant it made through that option.
      order by
        grantor_is_data_api desc,
        grantor_has_option_dependents,
        grantee_made_grants,
        column_name nulls first,
        grantee,
        grantor
    loop
      -- PostgreSQL attributes a superuser's REVOKE to the object owner.
      -- An ACL recorded before a different grantor became superuser may stay.
      if kept.grantor_oid <> object.owner::oid and exists (
        select from pg_roles where oid = kept.grantor_oid and rolsuper
      ) then
        raise warning '% granted % % on %, and this run kept it. The grantor is now a superuser, so PostgreSQL attributes its revokes to the object owner. Resolve this historical grant during role maintenance.',
          kept.grantor, kept.grantee, kept.privileges, object.name;
        continue;
      end if;

      if object.relkind is null then
        -- Printed recovery names the routine as the grantor, and also as the
        -- owner when it supplies a missing grant option. Check each role with
        -- the same signature_blockers rule, enabling the public wrapper.
        inaccessible_schemas := null;
        for role_check in
          select kept.grantor_oid as role_oid, 0 as is_owner
          union all
          select object.owner::oid, 1 where kept.needs_transaction
          order by is_owner
        loop
          execute signature_blockers
            into inaccessible_schemas
            using role_check.role_oid, object.oid, 1, pg_catalog_schema, public_schema.oid;
          if inaccessible_schemas is not null then
            if role_check.is_owner = 1 then
              raise warning '% granted % % on %, and this run kept it. Revoking it needs a grant option from the owner %, which lacks USAGE on argument type schemas %. Resolve this grant manually.',
                kept.grantor, kept.grantee, kept.privileges, object.name, object.owner, inaccessible_schemas;
            else
              raise warning '% granted % % on %, and this run kept it. The grantor lacks USAGE on argument type schemas %. Resolve this grant manually.',
                kept.grantor, kept.grantee, kept.privileges, object.name, inaccessible_schemas;
            end if;
            exit;
          end if;
        end loop;
        if inaccessible_schemas is not null then
          continue;
        end if;
      end if;

      -- A grant can outlive its grantor's USAGE on the schema. The same can
      -- happen to an object owner when a different role ran this migration.
      -- Recheck the privilege at recovery time before adding it.
      select array_agg(needed.oid order by needed.oid)
      into roles_needing_usage
      from (
        select kept.grantor_oid as oid
        union
        select object.owner::oid where kept.needs_transaction
      ) as needed
      where not has_schema_privilege(needed.oid, public_schema.oid, 'USAGE');

      if not kept.needs_transaction then
        remedy := format('set role %s; revoke %s on %s %s from %s; reset role;',
          kept.grantor, kept.privileges, object.keyword, object.name, kept.grantee);
        if roles_needing_usage is not null then
          remedy := recovery_begin || format(' do %L; commit;',
            format(schema_recovery, roles_needing_usage, public_schema.owner, remedy));
        else
          remedy := warning_prefix || remedy || warning_suffix;
        end if;
        raise warning '% granted % % on %, and this run kept it; revoke it with: %',
          kept.grantor, kept.grantee, kept.privileges, object.name, remedy;
      elsif not kept.grantor_oid = any(warned_grantors) then
        warned_grantors := array_append(warned_grantors, kept.grantor_oid);
        remedy := '';
        restore := '';
        restore_columns := '';
        relay_columns := null;
        for needed_option in
          select distinct
            p.entry->>'privilege' as privilege,
            (p.entry->>'had_owner_privilege')::boolean as had_owner_privilege
          from jsonb_array_elements(kept.grants) as g(entry)
          cross join lateral jsonb_array_elements(g.entry->'details') as p(entry)
          where not (p.entry->>'has_direct_option')::boolean
          order by 1, 2
        loop
          remedy := remedy || format(' grant %s on %s %s to %s with grant option;',
            needed_option.privilege, object.keyword, object.name, kept.grantor);
          restore := restore || format(' revoke %s%s on %s %s from %s;',
            case when needed_option.had_owner_privilege then 'grant option for ' else '' end,
            needed_option.privilege, object.keyword, object.name, kept.grantor);
          -- A table-level REVOKE also removes the owner's corresponding
          -- column grants or options. Re-grant exactly those prior entries
          -- after all the basic restores; grants from other grantors stay.
          -- The unadorned privilege name matches only a table-level option,
          -- since a column option's printed privilege includes its column.
          for prior_column in
            select a.attname, x.privilege_type, x.is_grantable,
              x.is_grantable and exists (
                select from aclexplode(a.attacl) as downstream
                where downstream.grantor = kept.grantor_oid
                  and downstream.privilege_type = x.privilege_type
                  and downstream.grantee <> 0
                  and downstream.grantee not in (
                    select oid from pg_roles where rolname in ('anon', 'authenticated')
                  )
              ) as has_dependents
            from pg_attribute as a
            cross join lateral aclexplode(a.attacl) as x
            where object.keyword = 'table'
              and a.attrelid = object.oid
              and not a.attisdropped
              and x.grantor = object.owner::oid
              and x.grantee = kept.grantor_oid
              and x.privilege_type = needed_option.privilege
            order by a.attname, x.privilege_type
          loop
            restore_columns := restore_columns || format(' grant %s (%I) on table %s to %s%s;',
              prior_column.privilege_type, prior_column.attname, object.name, kept.grantor,
              case when prior_column.is_grantable then ' with grant option' else '' end);
            if prior_column.has_dependents then
              relay_columns := concat_ws(', ', relay_columns,
                format('%s (%I)', prior_column.privilege_type, prior_column.attname));
            end if;
          end loop;
        end loop;
        if relay_columns is null then
          remedy := format('set role %s;', object.owner) || remedy;
        else
          -- Preserve the column grant option through the table-level REVOKE
          -- with a second grantor. An option from the same owner would also
          -- be revoked. Create and remove the NOLOGIN role in this transaction.
          relay_role := format('uk_chat_acl_relay_%s_%s', object.oid, kept.grantor_oid);
          relay_usage := '';
          if public_schema.relay_needs_usage then
            relay_usage := format(
              ' set role %s; grant usage on schema public to %I; reset role;',
              public_schema.owner, relay_role
            );
          end if;
          remedy := format(
            'reset role; create role %1$I nologin noinherit; grant %1$I to session_user;'
            '%6$s'
            ' set role %2$s; grant %3$s on table %4$s to %1$I with grant option;'
            ' reset role; set role %1$I; grant %3$s on table %4$s to %5$s with grant option;'
            ' reset role; set role %2$s;',
            relay_role, object.owner, relay_columns, object.name, kept.grantor, relay_usage
          ) || remedy;
        end if;
        remedy := remedy || format(' reset role; set role %s;', kept.grantor);
        -- Every kept grant by this grantor belongs in the same transaction.
        -- Restoring an option between sibling grants could fail with 2BP01.
        for kept_grant in
          select *
          from jsonb_to_recordset(kept.grants) as g(
            column_name text, grantee text, privileges text, grantee_made_grants boolean
          )
          order by grantee_made_grants, column_name nulls first, grantee
        loop
          remedy := remedy || format(' revoke %s on %s %s from %s;',
            kept_grant.privileges, object.keyword, object.name, kept_grant.grantee);
        end loop;
        remedy := remedy || format(' reset role; set role %s;%s%s',
          object.owner, restore, restore_columns);
        if relay_columns is not null then
          relay_usage := '';
          if public_schema.relay_needs_usage then
            relay_usage := format(
              ' reset role; set role %s; revoke usage on schema public from %I;',
              public_schema.owner, relay_role
            );
          end if;
          remedy := remedy || format(
            ' reset role; set role %1$I; revoke %3$s on table %4$s from %5$s;'
            ' reset role; set role %2$s; revoke %3$s on table %4$s from %1$I;'
            '%6$s'
            ' reset role; drop role %1$I;',
            relay_role, object.owner, relay_columns, object.name, kept.grantor, relay_usage
          );
        else
          remedy := remedy || ' reset role;';
        end if;
        if roles_needing_usage is not null then
          remedy := format('do %L;',
            format(schema_recovery, roles_needing_usage, public_schema.owner, remedy));
        end if;
        remedy := recovery_begin || ' ' || remedy || ' commit;';
        raise warning '% made grants to PUBLIC, anon or authenticated on %, and this run kept them. This transaction temporarily supplies its missing grant options; if other grants on the object depend on an option, restoring its prior privileges fails with 2BP01 and PostgreSQL rolls the whole transaction back, so nothing changes%; revoke it with: %',
          kept.grantor, object.name,
          case when relay_columns is null then '' else
            '. Run it from a session with CREATEROLE to preserve existing downstream column grants with a temporary NOLOGIN role'
          end,
          remedy;
      end if;
    end loop;
  end loop;
end
$$;

-- Role memberships are server-wide. Report inherited memberships without
-- changing them, including PostgreSQL 16+'s per-membership INHERIT setting.
-- From PostgreSQL 16, each membership records its grantor, a revoke removes only
-- a membership that the role it acts as granted, and PostgreSQL refuses to take a
-- role's last ADMIN OPTION while a membership that role granted stands. So on 16+
-- the printed statements name the grantor, cover the memberships in the way, and
-- start from the far end of each chain of grants. Inside a loop of ADMIN grants,
-- a CASCADE revoke also removes what depends on it, so only a membership that the
-- earlier statements leave standing gets a statement. Before 16, neither the
-- grantor nor a dependent membership plays any part in a revoke.
do $$
declare
  planned oid[];
  added oid[];
  rooted oid[] := '{}';
  removed oid[];
  removed_by text[];
  membership record;
  statement text;
  runner text;
begin
  if current_setting('server_version_num')::integer < 160000 then
    for membership in
      select member_role.rolname as member_name, granted_role.rolname as role_name
      from pg_auth_members as m
      join pg_roles as member_role on member_role.oid = m.member
      join pg_roles as granted_role on granted_role.oid = m.roleid
      where member_role.rolname in ('anon', 'authenticated') and member_role.rolinherit
      order by 1, 2
    loop
      raise warning '% inherits privileges from % through a direct membership; memberships apply to every database on the server, so this run kept it; revoke it with: %',
        quote_ident(membership.member_name), quote_ident(membership.role_name),
        format('revoke %I from %I;', membership.role_name, membership.member_name);
    end loop;
    return;
  end if;

  select array_agg(m.oid) into planned
  from pg_auth_members as m
  join pg_roles as member_role on member_role.oid = m.member
  where member_role.rolname in ('anon', 'authenticated') and m.inherit_option;

  -- A membership joins the plan when the plan would leave its grantor with no
  -- ADMIN OPTION on the role.
  loop
    select array_agg(dependent.oid) into added
    from pg_auth_members as revoked
    join pg_auth_members as dependent
      on dependent.roleid = revoked.roleid and dependent.grantor = revoked.member
    where revoked.oid = any(planned)
      and revoked.admin_option
      and dependent.oid <> all(planned)
      and not exists (
        select from pg_auth_members as kept
        where kept.roleid = revoked.roleid and kept.member = revoked.member
          and kept.admin_option and kept.oid <> all(planned));
    exit when added is null;
    planned := planned || added;
  end loop;

  -- Walk each chain of grants from its start: first the memberships whose grantor
  -- holds no ADMIN OPTION to lose or keeps one outside the plan, then the
  -- memberships granted by their members, and so on. The walk never reaches a
  -- membership whose grantor's ADMIN OPTION comes only through a loop of grants.
  loop
    select array_agg(m.oid order by m.oid) into added
    from pg_auth_members as m
    where m.oid = any(planned) and m.oid <> all(rooted)
      and coalesce((
        select bool_or(held.oid <> all(planned) or held.oid = any(rooted))
        from pg_auth_members as held
        where held.roleid = m.roleid and held.member = m.grantor and held.admin_option
      ), true);
    exit when added is null;
    rooted := rooted || added;
  end loop;

  -- The walk's last memberships print first, so that a grantor loses its last
  -- ADMIN OPTION only after the memberships it granted have gone. Every
  -- membership the walk reached prints ahead of the loops, so the loops start
  -- once those have gone.
  removed := rooted;
  removed_by := array_fill(null::text, array[cardinality(rooted)]);
  for membership in
    select m.oid as membership_oid,
      member_role.rolname as member_name, granted_role.rolname as role_name,
      m.grantor::regrole::text as grantor,
      m.inherit_option and member_role.rolname in ('anon', 'authenticated') as inherited,
      walk.step is null as in_loop,
      granted_role.rolsuper as role_is_superuser,
      grantor_role.rolsuper as grantor_is_superuser,
      exists (
        select from pg_auth_members as held
        where held.roleid = m.roleid and held.member = m.grantor and held.admin_option
      ) as grantor_holds_admin
    from pg_auth_members as m
    join pg_roles as member_role on member_role.oid = m.member
    join pg_roles as granted_role on granted_role.oid = m.roleid
    join pg_roles as grantor_role on grantor_role.oid = m.grantor
    left join unnest(rooted) with ordinality as walk(membership_oid, step)
      on walk.membership_oid = m.oid
    where m.oid = any(planned)
    order by walk.step desc nulls last, member_name, role_name, grantor
  loop
    statement := format('revoke %I from %I granted by %s',
      membership.role_name, membership.member_name, membership.grantor);
    -- PostgreSQL accepts a membership revoke that names a grantor from a
    -- superuser, or from a role that has the grantor's privileges and the
    -- ADMIN OPTION on the role. The grantor's privileges bring that option
    -- while the grantor holds it in a membership of its own. Only a superuser
    -- can change who belongs to a superuser role.
    if membership.role_is_superuser then
      runner := format('%I has SUPERUSER, so only a superuser can remove it',
        membership.role_name);
    elsif membership.grantor_is_superuser then
      runner := 'A superuser can remove it';
    elsif membership.grantor_holds_admin then
      runner := format('A superuser can remove it, and so can a role with the privileges of %s',
        membership.grantor);
    else
      runner := format('A superuser can remove it. %s holds no ADMIN OPTION of its own on %I, so a role with the privileges of %s also needs that option to remove it',
        membership.grantor, membership.role_name, membership.grantor);
    end if;
    if membership.in_loop and membership.membership_oid = any(removed) then
      raise warning '% holds % through a membership that % granted. The ADMIN OPTION of % on that role comes only through a loop of grants. Memberships apply to every database on the server, so this run kept it. The CASCADE printed for % removes it too, so it needs no statement of its own.',
        quote_ident(membership.member_name), quote_ident(membership.role_name),
        membership.grantor, membership.grantor,
        removed_by[array_position(removed, membership.membership_oid)];
    elsif membership.in_loop then
      -- What the CASCADE removes, the way PostgreSQL plans it: once a member
      -- holds no ADMIN OPTION on the role outside what goes, every membership
      -- that member granted in the role goes too.
      removed := removed || membership.membership_oid;
      removed_by := removed_by || format('the membership that %I holds from %s',
        membership.member_name, membership.grantor);
      loop
        select array_agg(dependent.oid) into added
        from pg_auth_members as dependent
        where dependent.oid <> all(removed)
          and exists (
            select from pg_auth_members as lost
            where lost.oid = any(removed) and lost.admin_option
              and lost.roleid = dependent.roleid and lost.member = dependent.grantor)
          and not exists (
            select from pg_auth_members as kept
            where kept.roleid = dependent.roleid and kept.member = dependent.grantor
              and kept.admin_option and kept.oid <> all(removed));
        exit when added is null;
        removed := removed || added;
        removed_by := removed_by || array_fill(
          format('the membership that %I holds from %s',
            membership.member_name, membership.grantor),
          array[cardinality(added)]);
      end loop;
      raise warning '% holds % through a membership that % granted. The ADMIN OPTION of % on that role comes only through a loop of grants, and plain revokes can''t close that loop. Memberships apply to every database on the server, so this run kept it. %. The statement uses CASCADE, so it also revokes the memberships granted by each role it leaves with no ADMIN OPTION on that role, and later warnings name each of them; revoke it with: %',
        quote_ident(membership.member_name), quote_ident(membership.role_name),
        membership.grantor, membership.grantor, runner, statement || ' cascade;';
    elsif membership.inherited then
      raise warning '% inherits privileges from % through a direct membership that % granted; memberships apply to every database on the server, so this run kept it. %; revoke it with: %',
        quote_ident(membership.member_name), quote_ident(membership.role_name),
        membership.grantor, runner, statement || ';';
    else
      raise warning '% holds % through a membership that % granted, so PostgreSQL refuses to take the last ADMIN OPTION of % on that role until this membership goes; a CASCADE there would remove this one too. Memberships apply to every database on the server, so this run kept it. To keep % in the role, grant it again as another role first. %; revoke it with: %',
        quote_ident(membership.member_name), quote_ident(membership.role_name),
        membership.grantor, membership.grantor,
        quote_ident(membership.member_name), runner, statement || ';';
    end if;
  end loop;
end
$$;

-- The schema-scoped revokes remove defaults for public only. The global
-- routine revoke removes built-in PUBLIC EXECUTE for future routines the
-- running role creates in every schema. Other roles need explicit EXECUTE
-- on those routines, including roles whose row-level security policies call them.
alter default privileges in schema public revoke all on tables from public, anon, authenticated;
alter default privileges in schema public revoke all on sequences from public, anon, authenticated;
alter default privileges in schema public revoke all on routines from public, anon, authenticated;
alter default privileges revoke execute on functions from public;

-- PostgreSQL adds a schema's defaults to the defaults for every schema, so the
-- revokes above can't remove a grant that a default for every schema makes.
do $$
declare
  kept record;
begin
  for kept in
    select
      named.creator,
      case named.object_type
        when 'r' then 'table'
        when 'S' then 'sequence'
        else 'function'
      end as kind,
      string_agg(named.grantee, ', ' order by named.grantee collate "C") as grantees
    from (
      select distinct
        d.defaclrole::regrole::text as creator,
        d.defaclobjtype as object_type,
        case when x.grantee = 0 then 'PUBLIC' else x.grantee::regrole::text end
          as grantee
      from pg_default_acl as d
      cross join lateral aclexplode(d.defaclacl) as x
      where d.defaclnamespace = 0
        and d.defaclobjtype in ('r', 'S', 'f')
        and pg_has_role(d.defaclrole, 'USAGE')
        and (
          x.grantee in (
            select r.oid from pg_roles as r where r.rolname in ('anon', 'authenticated')
          )
          -- PostgreSQL's own default gives PUBLIC EXECUTE on each new function.
          or (x.grantee = 0 and d.defaclobjtype in ('r', 'S'))
        )
    ) as named
    group by named.creator, named.object_type
    order by 1, 2
  loop
    raise warning '% grants % privileges on each % it creates in any schema; only a revoke without IN SCHEMA removes that default',
      kept.creator, kept.grantees, kept.kind;
  end loop;
end
$$;

notify pgrst, 'reload schema';

commit;
