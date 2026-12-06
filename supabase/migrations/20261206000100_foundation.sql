create schema if not exists extensions;
create extension if not exists vector with schema extensions;
create schema workspace_private;
revoke all on schema workspace_private from public;
do $$
begin
  if not exists (select from pg_roles where rolname = 'workspace_backend') then
    create role workspace_backend nologin noinherit nobypassrls;
  end if;
end $$;
grant usage on schema public, workspace_private, extensions, auth to workspace_backend;
grant execute on function auth.uid() to workspace_backend;

create table public.projects (
  id uuid primary key default gen_random_uuid(),
  owner_id uuid not null references auth.users on delete cascade,
  title text not null check (char_length(title) between 1 and 140),
  description text not null default '',
  status text not null default 'active' check (status in ('active','paused','completed','archived')),
  due date, created_at timestamptz not null default now(),
  updated_at timestamptz not null default clock_timestamp(),
  unique (owner_id,id)
);
create table public.tasks (
  id uuid primary key default gen_random_uuid(),
  owner_id uuid not null references auth.users on delete cascade,
  project_id uuid, title text not null check (char_length(title) between 1 and 140),
  description text not null default '',
  status text not null default 'todo' check (status in ('todo','doing','done')),
  priority text not null default 'normal' check (priority in ('low','normal','high')),
  due date, created_at timestamptz not null default now(),
  updated_at timestamptz not null default clock_timestamp(),
  foreign key (owner_id,project_id) references public.projects(owner_id,id)
);
create table public.notes (
  id uuid primary key default gen_random_uuid(),
  owner_id uuid not null references auth.users on delete cascade,
  project_id uuid, title text not null, body text not null,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default clock_timestamp(),
  foreign key (owner_id,project_id) references public.projects(owner_id,id)
);
create table public.conversations (
  id uuid primary key default gen_random_uuid(),
  owner_id uuid not null references auth.users on delete cascade,
  project_id uuid, title text not null, archived boolean not null default false,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default clock_timestamp(),
  unique (owner_id,id),
  foreign key (owner_id,project_id) references public.projects(owner_id,id)
);
create table public.messages (
  id uuid primary key default gen_random_uuid(),
  owner_id uuid not null references auth.users on delete cascade,
  conversation_id uuid not null,
  role text not null check (role in ('user','assistant')),
  body text not null, created_at timestamptz not null default clock_timestamp(),
  unique (owner_id,id),
  foreign key (owner_id,conversation_id) references public.conversations(owner_id,id) on delete cascade
);
create table public.documents (
  id uuid primary key default gen_random_uuid(),
  owner_id uuid not null references auth.users on delete cascade,
  project_id uuid, title text not null, digest text not null,
  status text not null default 'pending' check (status in ('pending','partial','ready','failed')),
  created_at timestamptz not null default now(),
  unique (owner_id,id), unique nulls not distinct (owner_id,project_id,digest),
  foreign key (owner_id,project_id) references public.projects(owner_id,id)
);
create table public.chunks (
  id uuid primary key default gen_random_uuid(),
  owner_id uuid not null references auth.users on delete cascade,
  document_id uuid not null, ordinal integer not null,
  locator text not null, body text not null,
  embedding extensions.vector(768), embedding_model text,
  unique (document_id,ordinal),
  foreign key (owner_id,document_id) references public.documents(owner_id,id) on delete cascade,
  check ((embedding is null and embedding_model is null) or
         (embedding is not null and embedding_model = 'gemini-embedding-001:768:v1' and embedding_model is not null))
);
create table public.memories (
  id uuid primary key default gen_random_uuid(),
  owner_id uuid not null references auth.users on delete cascade,
  project_id uuid, category text not null, normalized_key text not null,
  current_revision integer not null default 1,
  created_at timestamptz not null default now(),
  unique (owner_id,id), unique nulls not distinct (owner_id,project_id,category,normalized_key),
  foreign key (owner_id,project_id) references public.projects(owner_id,id),
  check ((project_id is null and category in ('personal_information','personal_preference','general_instruction')) or
         (project_id is not null and category in ('project_memory','project_instruction','project_decision','project_workflow')))
);
create table public.memory_revisions (
  owner_id uuid not null references auth.users on delete cascade,
  memory_id uuid not null, revision integer not null,
  previous_revision integer, source_message_id uuid,
  value text not null, created_at timestamptz not null default clock_timestamp(),
  embedding extensions.vector(768), embedding_model text,
  primary key (memory_id,revision),
  unique (owner_id,memory_id,revision),
  foreign key (owner_id,memory_id) references public.memories(owner_id,id) on delete cascade,
  foreign key (owner_id,memory_id,previous_revision) references public.memory_revisions(owner_id,memory_id,revision),
  foreign key (owner_id,source_message_id) references public.messages(owner_id,id),
  check ((embedding is null and embedding_model is null) or
         (embedding is not null and embedding_model = 'gemini-embedding-001:768:v1' and embedding_model is not null))
);
alter table public.memories add constraint current_memory_revision
  foreign key (owner_id,id,current_revision) references public.memory_revisions(owner_id,memory_id,revision)
  deferrable initially deferred;

create table workspace_private.settings (
  owner_id uuid primary key references auth.users on delete cascade,
  display_name text not null default '', timezone text not null default 'UTC',
  ai_allowed boolean not null default false, share_context boolean not null default false,
  auto_memory boolean not null default false, use_memory boolean not null default true,
  action_policy text not null default 'approval' check (action_policy in ('approval','low_risk'))
);
create table workspace_private.runs (
  id uuid primary key default gen_random_uuid(),
  owner_id uuid not null references auth.users on delete cascade,
  conversation_id uuid not null, request_id uuid not null, user_message_id uuid not null,
  assistant_message_id uuid,
  mode text not null check (mode in ('discuss','plan','act')),
  status text not null default 'running' check (status in ('running','completed','failed','limited')),
  model_calls integer not null default 0,
  provider_tokens integer not null default 0,
  created_at timestamptz not null default clock_timestamp(),
  unique (owner_id,id), unique (owner_id,request_id),
  foreign key (owner_id,conversation_id) references public.conversations(owner_id,id),
  foreign key (owner_id,user_message_id) references public.messages(owner_id,id),
  foreign key (owner_id,assistant_message_id) references public.messages(owner_id,id)
);
create table workspace_private.events (
  id bigint generated always as identity primary key,
  owner_id uuid not null references auth.users on delete cascade,
  run_id uuid not null, kind text not null, detail jsonb not null,
  foreign key (owner_id,run_id) references workspace_private.runs(owner_id,id) on delete cascade
);
create table workspace_private.approvals (
  id uuid primary key default gen_random_uuid(),
  owner_id uuid not null references auth.users on delete cascade,
  run_id uuid not null, operation text not null, arguments jsonb not null, expected jsonb not null,
  status text not null default 'pending' check (status in ('pending','approved','rejected','expired','stale')),
  expires_at timestamptz not null default (now() + interval '15 minutes'),
  decided_at timestamptz, result jsonb,
  foreign key (owner_id,run_id) references workspace_private.runs(owner_id,id) on delete cascade
);
create table workspace_private.user_budget (
  owner_id uuid not null references auth.users on delete cascade,
  bucket date not null, used integer not null default 0, primary key (owner_id,bucket)
);
create table workspace_private.app_budget (
  period text not null check (period in ('day','minute')),
  bucket timestamptz not null, used integer not null default 0, primary key (period,bucket)
);

do $$
declare name text;
begin
  foreach name in array array['projects','tasks','notes','conversations','messages','documents','chunks','memories','memory_revisions'] loop
    execute format('alter table public.%I enable row level security',name);
    execute format('revoke all on public.%I from public, anon, authenticated, service_role',name);
    execute format('grant select on public.%I to authenticated',name);
    execute format('grant select,insert,update,delete on public.%I to workspace_backend',name);
    execute format('create policy owner_read on public.%I for select to authenticated using (owner_id = (select auth.uid()))',name);
    execute format('create policy owner_write on public.%I for all to workspace_backend using (owner_id = (select auth.uid())) with check (owner_id = (select auth.uid()))',name);
  end loop;
  foreach name in array array['settings','runs','events','approvals','user_budget'] loop
    execute format('alter table workspace_private.%I enable row level security',name);
    execute format('grant select,insert,update on workspace_private.%I to workspace_backend',name);
    execute format('create policy owner_only on workspace_private.%I for all to workspace_backend using (owner_id = (select auth.uid())) with check (owner_id = (select auth.uid()))',name);
  end loop;
end $$;
grant usage on sequence workspace_private.events_id_seq to workspace_backend;
alter table workspace_private.app_budget enable row level security;
grant select,insert,update,delete on workspace_private.app_budget to workspace_backend;
create policy backend_budget on workspace_private.app_budget for all to workspace_backend using (true) with check (true);

create index projects_owner_state on public.projects(owner_id,status);
create index tasks_owner_scope on public.tasks(owner_id,project_id,status,due);
create index notes_owner_scope on public.notes(owner_id,project_id);
create index conversations_owner_scope on public.conversations(owner_id,project_id,archived);
create index messages_thread on public.messages(owner_id,conversation_id,created_at);
create index chunks_owner_document on public.chunks(owner_id,document_id);
create index documents_owner_scope on public.documents(owner_id,project_id);
create index memories_owner_scope on public.memories(owner_id,project_id,category);
create index runs_owner_thread on workspace_private.runs(owner_id,conversation_id,created_at);
create index events_owner_run on workspace_private.events(owner_id,run_id);
create index approvals_owner_run on workspace_private.approvals(owner_id,run_id);

create function public.search_passages(scope uuid, query_vector extensions.vector(768), cutoff real default 0.55)
returns table (id uuid, title text, locator text, body text, score double precision)
language sql stable security invoker set search_path = ''
as $$
  select c.id,d.title,c.locator,c.body,1 - (c.embedding operator(extensions.<=>) query_vector)
  from public.chunks c join public.documents d on d.id=c.document_id and d.owner_id=c.owner_id
  where c.owner_id=(select auth.uid()) and d.project_id is not distinct from scope
    and c.embedding_model='gemini-embedding-001:768:v1'
    and 1 - (c.embedding operator(extensions.<=>) query_vector) >= greatest(0.30,least(0.99,cutoff))
  order by c.embedding operator(extensions.<=>) query_vector,c.id limit 4
$$;
revoke all on function public.search_passages(uuid,extensions.vector,real) from public,anon,service_role;
grant execute on function public.search_passages(uuid,extensions.vector,real) to authenticated,workspace_backend;
