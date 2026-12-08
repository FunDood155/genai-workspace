-- Keep Ollama's 768-dimensional space separate from the existing Gemini columns and RPC.
alter table public.chunks
  add column nomic_embedding extensions.vector(768),
  add column nomic_embedding_model text,
  add constraint chunks_nomic_version check (
    (nomic_embedding is null and nomic_embedding_model is null)
    or (nomic_embedding is not null and nomic_embedding_model is not null
        and nomic_embedding_model = 'nomic-embed-text:v1.5:768:prefix-v1')
  );
alter table public.memory_revisions
  add column nomic_embedding extensions.vector(768),
  add column nomic_embedding_model text,
  add constraint memory_revisions_nomic_version check (
    (nomic_embedding is null and nomic_embedding_model is null)
    or (nomic_embedding is not null and nomic_embedding_model is not null
        and nomic_embedding_model = 'nomic-embed-text:v1.5:768:prefix-v1')
  );

alter table workspace_private.runs add column local_lease_until timestamptz;

create table workspace_private.local_usage (
  owner_id uuid not null references auth.users on delete cascade,
  bucket date not null,
  model text not null,
  purpose text not null,
  used integer not null check (used > 0),
  check ((model = 'qwen3:4b-q4_K_M' and purpose in ('assistant','title'))
      or (model = 'nomic-embed-text:v1.5' and purpose = 'embedding')),
  primary key (owner_id,bucket,model,purpose)
);
alter table workspace_private.local_usage enable row level security;
revoke all on workspace_private.local_usage from public, anon, authenticated, service_role;
grant select, insert, update on workspace_private.local_usage to workspace_backend;
create policy owner_only on workspace_private.local_usage for all to workspace_backend
  using (owner_id = (select auth.uid())) with check (owner_id = (select auth.uid()));

-- Limit scoped exact-cosine search to indexed rows, retaining existing ownership indexes.
create index chunks_nomic_owner_document on public.chunks (owner_id, document_id)
  where nomic_embedding is not null;
create index memory_revisions_nomic_owner_revision on public.memory_revisions (owner_id, memory_id, revision)
  where nomic_embedding is not null;
