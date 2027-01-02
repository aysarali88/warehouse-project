# ODN Rollout Read-Only Database Setup

Use this only against an isolated Warehouse staging database. Do not run it against the production Warehouse project or the production Render service.

The API reads through `ODN_ROLLOUT_READONLY_DATABASE_URL`; it does not fall back to the application's database session. The database login should be dedicated to this endpoint and have `SELECT` only on `public.rollout_records`.

Run the following as a staging database administrator:

```sql
do $$
begin
  if not exists (select 1 from pg_roles where rolname = 'odn_rollout_reader') then
    create role odn_rollout_reader;
  end if;
end
$$;

alter role odn_rollout_reader
  with login noinherit nosuperuser nocreatedb nocreaterole noreplication nobypassrls;
revoke all on all tables in schema public from odn_rollout_reader;
revoke all on all sequences in schema public from odn_rollout_reader;
grant connect on database postgres to odn_rollout_reader;
grant usage on schema public to odn_rollout_reader;
grant select on table public.rollout_records to odn_rollout_reader;
drop policy if exists "odn_rollout_reader_select" on public.rollout_records;
create policy "odn_rollout_reader_select" on public.rollout_records
  for select to odn_rollout_reader using (true);
```

Set the password interactively in `psql` with `\password odn_rollout_reader`; do not put it in SQL history, a shell command, a repository file, or chat. Store the resulting staging-only DSN as the Render secret `ODN_ROLLOUT_READONLY_DATABASE_URL` only on a staging service.

Validate the login by confirming that `SELECT` from `public.rollout_records` succeeds and `INSERT`, `UPDATE`, `DELETE`, and reads from other application tables fail. Do not configure this DSN on the existing production service.
