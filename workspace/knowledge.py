import hashlib
from contextlib import nullcontext
from io import BytesIO
from time import monotonic
from pathlib import Path

from flask import current_app
from psycopg import Error as DatabaseError, sql
from pypdf import PdfReader
from werkzeug.exceptions import Conflict, HTTPException, UnprocessableEntity

from .db import transaction, turn_lock
from . import ollama
from .provider import MODEL_VERSION, ProviderError, embedding_adapter, vector_param
from .quota import allowed, reserve

MAX_BYTES = 2 * 1024 * 1024
MAX_CHUNKS = 40
BATCH = 6


def extract(filename, raw):
    ext = Path(filename).suffix.lower()
    if not raw or len(raw) > MAX_BYTES:
        raise UnprocessableEntity("Choose a nonempty file up to 2 MiB.")
    try:
        if ext == ".pdf":
            pdf = PdfReader(BytesIO(raw))
            if pdf.is_encrypted or len(pdf.pages) > 20:
                raise UnprocessableEntity("Use an unencrypted PDF with at most 20 pages.")
            sections = [(f"page {num}", page.extract_text() or "") for num, page in enumerate(pdf.pages, 1)]
        elif ext in {".txt", ".md", ".markdown"}:
            text = raw.decode("utf-8-sig")
            sections = [(None, text)]
        else:
            raise UnprocessableEntity("Supported formats are PDF, TXT and Markdown.")
    except HTTPException:
        raise
    except Exception:
        raise UnprocessableEntity("The file could not be read. Use a text-based PDF or UTF-8 file.") from None
    if any("\x00" in text for _, text in sections) or sum(len(text) for _, text in sections) > 40_000:
        raise UnprocessableEntity("Use a text file with at most 40,000 extracted characters.")
    chunks = []
    for page, text in sections:
        lines = text.splitlines(keepends=True)
        if len(lines) > 2000:
            raise UnprocessableEntity("Use a file with at most 2,000 lines per section.")
        offset = 0
        while offset < len(text):
            end = min(offset + 1200, len(text))
            piece = text[offset:end].strip()
            if piece:
                first = text.count("\n", 0, offset) + 1
                last = text.count("\n", 0, end) + 1
                chunks.append((page or f"lines {first}–{last}", piece))
            if end == len(text):
                break
            offset = end - 160
    if not chunks or len(chunks) > MAX_CHUNKS:
        raise UnprocessableEntity("Use a text-based file that produces 1–40 passages. OCR is unavailable.")
    return chunks


def upload(db, scope, filename, raw):
    chunks = extract(filename, raw)
    db.scope(scope, writable=True)
    digest = hashlib.sha256(raw).hexdigest()
    existing = db.one("select id from documents where project_id is not distinct from %s::uuid and digest=%s",
                      (scope,digest))
    if existing:
        raise Conflict("This exact document is already in the selected scope.")
    doc = db.insert("documents", project_id=scope, digest=digest, title=Path(filename).name[:140])
    for ordinal, (locator, body) in enumerate(chunks):
        db.insert("chunks", document_id=doc["id"], ordinal=ordinal, locator=locator, body=body)
    return doc



def upload_text(db, scope, title, text):
    row = upload(db, scope, "assistant.txt", text.encode())
    return db.update("documents", row["id"], title=title)


def update_text(db, identity, title, text):
    row = db.get("documents", identity, lock=True)
    updates = {"title": title} if title is not None else {}
    if text is not None:
        raw = text.encode()
        chunks = extract("assistant.txt", raw)
        digest = hashlib.sha256(raw).hexdigest()
        if digest != row["digest"]:
            duplicate = db.one("""select id from documents where project_id is not distinct from %s::uuid
                                  and digest=%s and id<>%s""", (row["project_id"], digest, identity))
            if duplicate:
                raise Conflict("This exact text already exists in the selected scope.")
            updates.update(digest=digest, status="pending")
            db.execute("delete from chunks where document_id=%s", (identity,))
            for ordinal, (locator, body) in enumerate(chunks):
                db.insert("chunks", document_id=identity, ordinal=ordinal, locator=locator, body=body)
    return db.update("documents", identity, **updates) if updates else row

def embedding_space():
    if current_app.config["EMBEDDING_PROVIDER"] == "ollama":
        return "nomic_embedding", "nomic_embedding_model", ollama.MODEL_VERSION
    return "embedding", "embedding_model", MODEL_VERSION


def index_document(actor, document_id, reset=False, *, locked=False, deadline=None):
    column, version_column, version = embedding_space()
    hosted = column == "embedding"
    config = current_app.config
    deadline = deadline or monotonic() + (config["OLLAMA_TURN_TIMEOUT"] if not hosted else 49)
    guard = nullcontext() if locked else turn_lock(actor)
    with guard, ollama.turn_deadline(deadline):
        with transaction(actor) as db:
            allowed(db.settings(), context=True, embedding=True)
            doc = db.get("documents", document_id)
            db.scope(doc["project_id"], writable=True)
            batch = db.all(sql.SQL("""select id,body from chunks where document_id=%s
                and (%s or {} is distinct from %s) order by ordinal limit %s""").format(
                sql.Identifier(version_column)), (document_id, reset, version, MAX_CHUNKS if reset else BATCH))
        if not batch:
            return "This document is already indexed."
        indexed = []
        adapter = embedding_adapter()
        try:
            for start in range(0, len(batch), BATCH):
                part = batch[start:start+BATCH]
                if monotonic() >= deadline:
                    raise ProviderError("Indexing reached its time limit.")
                reserve(actor, context=True, embedding=True)
                vectors = adapter.embed([row["body"] for row in part], "RETRIEVAL_DOCUMENT")
                indexed.extend((row["id"], vector_param(vector)) for row, vector in zip(part, vectors, strict=True))
        except (ProviderError, HTTPException, ValueError) as exc:
            detail = getattr(exc, "description", str(exc)) if not isinstance(exc, ValueError) else "Incompatible embeddings."
            return f"Indexing paused. {detail} Retry to continue. Existing embeddings were preserved."

        with transaction(actor) as db:
            current = db.get("documents", document_id, lock=True)
            db.scope(current["project_id"], writable=True)
            if current["digest"] != doc["digest"]:
                raise Conflict("Document text changed during indexing. Retry on the current text.")
            for identity, vector in indexed:
                db.update("chunks", identity, **{column: vector, version_column: version})
            remaining = db.one(sql.SQL("select count(*) as total from chunks where document_id=%s "
                                      "and {} is distinct from %s").format(sql.Identifier(version_column)),
                               (document_id, version))["total"]
            if hosted:
                db.update("documents", document_id, status="partial" if remaining else "ready")
        return f"Indexed {len(batch)} passages. {remaining} remain." if remaining else "Document indexing complete."


def index_memory(actor, memory_id):
    column, version_column, version = embedding_space()
    with turn_lock(actor):
        with transaction(actor) as db:
            allowed(db.settings(), context=True, embedding=True)
            memory = db.get("memories", memory_id)
            db.scope(memory["project_id"], writable=True)
            revision = memory["current_revision"]
            item = db.one("select value from memory_revisions where memory_id=%s and revision=%s",
                          (memory_id, revision))
        reserve(actor, context=True, embedding=True)
        vector = embedding_adapter().embed([item["value"]], "RETRIEVAL_DOCUMENT")[0]
        with transaction(actor) as db:
            current = db.get("memories", memory_id, lock=True)
            db.scope(current["project_id"], writable=True)
            if current["current_revision"] != revision:
                raise Conflict("Memory changed during indexing. Retry on the active revision.")
            db.execute(sql.SQL("""update memory_revisions set {}=%s,{}=%s where memory_id=%s and revision=%s""").format(
                sql.Identifier(column), sql.Identifier(version_column)),
                (vector_param(vector), version, memory_id, revision))


def index_memory_batch(actor, memory_ids, deadline):
    """One embedding request for up to five active, still-authorized revisions."""
    column, version_column, version = embedding_space()
    with transaction(actor) as db:
        settings = db.settings()
        allowed(settings, context=True, embedding=True)
        if not settings["use_memory"] or not settings.get("auto_index", True):
            return {}
        rows = db.all(sql.SQL("""select m.id,m.project_id,m.current_revision,r.value
            from memories m join memory_revisions r on r.owner_id=m.owner_id and r.memory_id=m.id
              and r.revision=m.current_revision
            left join projects p on p.id=m.project_id
            where m.id=any(%s::uuid[]) and r.{} is distinct from %s
              and (m.project_id is null or p.status<>'archived') order by m.id limit 5""").format(
               sql.Identifier(version_column)), (memory_ids, version))
    if not rows:
        return {}
    with ollama.turn_deadline(deadline):
        reserve(actor, context=True, embedding=True)
        vectors = embedding_adapter().embed([r["value"] for r in rows], "RETRIEVAL_DOCUMENT")
        indexed = [(row, vector_param(vector)) for row, vector in zip(rows, vectors, strict=True)]
    outcome = {}
    with transaction(actor) as db:
        for row, vector in indexed:
            current = db.get("memories", row["id"], lock=True)
            if current["current_revision"] != row["current_revision"]:
                continue
            db.scope(current["project_id"], writable=True)
            db.execute(sql.SQL("""update memory_revisions set {}=%s,{}=%s where memory_id=%s and revision=%s""").format(
                sql.Identifier(column), sql.Identifier(version_column)),
                (vector, version, row["id"], row["current_revision"]))
            outcome[str(row["id"])] = "Ready"
    return outcome


def auto_index(actor, kind, identities, *, locked=False, deadline=None):
    if not identities or current_app.config["EMBEDDING_PROVIDER"] == "none":
        return {}
    with transaction(actor) as db:
        settings = db.settings()
    if not (settings.get("auto_index", True) and settings["ai_allowed"] and settings["share_context"]):
        return {}
    local = current_app.config["EMBEDDING_PROVIDER"] == "ollama"
    deadline = deadline or monotonic() + (current_app.config["OLLAMA_TIMEOUT"] if local else 9)
    margin = 5 if local else 8
    if deadline - monotonic() < margin:
        return {}
    try:
        ollama.check_cancelled()
        ollama.report("Indexing documents…" if kind == "document" else "Indexing memory…")
        if kind == "document":
            identity = identities[0]
            status = index_document(actor, identity, locked=locked, deadline=deadline)
            return {str(identity): status}
        guard = nullcontext() if locked else turn_lock(actor)
        with guard:
            return index_memory_batch(actor, identities[:5], deadline)
    except (HTTPException, ProviderError, ValueError, DatabaseError) as exc:
        if isinstance(exc, DatabaseError):
            detail = "The database could not finish indexing."
        elif isinstance(exc, ValueError):
            detail = "Incompatible embeddings."
        else:
            detail = getattr(exc, "description", str(exc))
        return {str(identity): "Indexing pending. " + detail for identity in identities[:5]}


def embed_query(actor, query):
    try:
        reserve(actor, context=True, embedding=True)
        return vector_param(embedding_adapter().embed([query], "RETRIEVAL_QUERY")[0]), None
    except (HTTPException, ProviderError) as exc:
        return None, getattr(exc, "description", str(exc))


def search(actor, scope, query, semantic=True, include_memory=False):
    if semantic and scope:
        with transaction(actor) as db:
            db.scope(scope)
    embedding = embed_query(actor, query) if semantic else (None, None)
    with transaction(actor) as db:
        db.scope(scope)
        return search_scoped(db, scope, query, *embedding, use_memory=include_memory and db.settings()["use_memory"])


def search_scoped(db, scope, query, vector=None, fallback=None, use_memory=False, *, across=False):
    column, version_column, version = embedding_space()
    fields = {"vector": sql.Identifier(column), "version": sql.Identifier(version_column)}
    cutoff = current_app.config["RAG_MIN_SIMILARITY"]
    passages = []
    if vector is not None and (across or column != "embedding"):
        passages = db.all(sql.SQL("""select c.id,d.title,c.locator,c.body,coalesce(p.title,'Unassigned') as project,
                               1-(c.{vector} <=> %s::extensions.vector) as score
                          from chunks c join documents d on d.id=c.document_id and d.owner_id=c.owner_id
                          left join projects p on p.id=d.project_id
                          where (%s or d.project_id is not distinct from %s::uuid)
                          and c.{vector} is not null and c.{version}=%s and 1-(c.{vector} <=> %s::extensions.vector)>=%s
                          order by score desc,c.id limit 4""").format(**fields),
                          (vector, across, scope, version, vector, cutoff))
    elif vector is not None:
        passages = db.all("select * from public.search_passages(%s,%s::extensions.vector,%s::real)",
                          (scope, vector, cutoff))
    mode = "semantic"
    if not passages:
        mode = "keyword"
        if vector is not None:
            fallback = "No indexed passage met the semantic cutoff."
        passages = db.all("""select c.id,d.title,c.locator,c.body,coalesce(p.title,'Unassigned') as project,
                          ts_rank(to_tsvector('english',c.body),websearch_to_tsquery('english',%s)) as score
                          from chunks c join documents d on d.id=c.document_id and d.owner_id=c.owner_id
                          left join projects p on p.id=d.project_id
                          where (%s or d.project_id is not distinct from %s::uuid)
                          and to_tsvector('english',c.body) @@ websearch_to_tsquery('english',%s)
                          order by score desc,c.id limit 4""", (query, across, scope, query))
    if passages:
        source_rows = db.all("""select c.id,c.document_id,d.project_id from chunks c
            join documents d on d.id=c.document_id and d.owner_id=c.owner_id
            where c.id=any(%s::uuid[])""", ([item["id"] for item in passages],))
        for source in source_rows:
            prefix = f'?project={source["project_id"]}' if source["project_id"] else ""
            item = next(item for item in passages if item["id"] == source["id"])
            item["href"] = f'/knowledge{prefix}#document-{source["document_id"]}'
    memories = []
    if use_memory and vector is not None:
        memories = db.all(sql.SQL("""select m.id,m.category,m.normalized_key,r.value
                          from memories m join memory_revisions r
                            on r.owner_id=m.owner_id and r.memory_id=m.id and r.revision=m.current_revision
                          where (m.project_id is null or m.project_id=%s)
                          and r.{vector} is not null and r.{version}=%s and 1-(r.{vector} <=> %s::extensions.vector)>=%s
                          order by r.{vector} <=> %s::extensions.vector,m.id limit 4""").format(**fields),
                          (scope, version, vector, cutoff, vector))
    result = {"mode": mode, "fallback": fallback, "passages": passages, "memories": memories}
    if mode == "semantic" and column == "nomic_embedding":
        result["embedding"] = "Nomic v1.5"
    return result
