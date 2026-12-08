-- Existing projects keep private memory. Inserts after this migration default to shared-with-owner.
alter table public.projects add column private_memory boolean not null default true;
alter table public.projects alter column private_memory set default false;

-- Existing and explicitly named conversations are never selected for automatic naming.
alter table public.conversations add column auto_title boolean not null default false;
alter table public.conversations add column title_attempted_at timestamptz;

create table workspace_private.usage_breakdown (
  owner_id uuid not null references auth.users on delete cascade,
  bucket date not null,
  model text not null check (model in ('openai/gpt-oss-120b','openai/gpt-oss-20b',
                                        'qwen/qwen3.8-27b','gemini-embedding-001')),
  purpose text not null check (purpose in ('assistant','title','embedding')),
  used integer not null check (used > 0),
  primary key (owner_id,bucket,model,purpose)
);
alter table workspace_private.usage_breakdown enable row level security;
grant select, insert, update on workspace_private.usage_breakdown to workspace_backend;
create policy owner_only on workspace_private.usage_breakdown for all to workspace_backend
  using (owner_id = (select auth.uid())) with check (owner_id = (select auth.uid()));
