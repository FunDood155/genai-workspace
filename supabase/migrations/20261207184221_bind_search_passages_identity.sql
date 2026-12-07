-- Bind auth.uid() when the function owner installs it. The restricted caller
-- keeps EXECUTE on auth.uid() and needs no schema lookup at query time.
-- CREATE OR REPLACE preserves the RPC signature, owner, and grants.
create or replace function public.search_passages(scope uuid, query_vector extensions.vector(768), cutoff real default 0.55)
returns table (id uuid, title text, locator text, body text, score double precision)
language sql stable security invoker set search_path = ''
begin atomic
  select c.id,d.title,c.locator,c.body,1 - (c.embedding operator(extensions.<=>) query_vector)
  from public.chunks c join public.documents d on d.id=c.document_id and d.owner_id=c.owner_id
  where c.owner_id=(select auth.uid()) and d.project_id is not distinct from scope
    and c.embedding_model='gemini-embedding-001:768:v1'
    and 1 - (c.embedding operator(extensions.<=>) query_vector) >= greatest(0.30,least(0.99,cutoff))
  order by c.embedding operator(extensions.<=>) query_vector,c.id limit 4;
end;
