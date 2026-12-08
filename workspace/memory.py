import re
import unicodedata

from psycopg import sql
from werkzeug.exceptions import Conflict, UnprocessableEntity

from .models import Capture, Memory

GLOBAL = {"personal_information", "personal_preference", "general_instruction"}
REVIEW = {"project_instruction", "project_workflow"}
SENSITIVE = re.compile(
    r"password|passphrase|api[-_ ]?key|access[-_ ]?token|secret|credential|private key|"
    r"authorization|permission|admin access|ownership checks|access control|bypass|social security|aadhaar|bank account|"
    r"credit card|diagnos|medical|home address|phone number|confidential|@\S+\.\S+|"
    r"\b\d[\d .+-]{7,}\d\b|\b[A-Za-z0-9_-]{32,}\b", re.I)
TENTATIVE = re.compile(r"\b(maybe|might|hypothetical|for example|suppose|what if|considering|tentative)\b", re.I)
CUES = {
    "personal_information": r"\b(my name is|call me|i go by)\b",
    "personal_preference": r"\b(i (now )?(like|prefer|love|dislike|enjoy)|my (?:preference|favou?rite|preferred)|(?:remember|store)(?: as)? my)\b",
    "general_instruction": r"\b(always|please|from now on|keep|explain|use|avoid)\b",
    "project_memory": r"\b(uses?|is|are|runs?|built|has|have|finished|completed|progress)\b",
    "project_instruction": r"\b(always|please|from now on|prefer|keep|use|avoid|must)\b",
    "project_decision": r"\b(confirmed|confirm|decided|approved|we chose|we will use|decision|instead of|replace|switch(?:ed)? from)\b",
    "project_workflow": r"\b(workflow|process|first|before|then)\b",
}


def normalize(key):
    text = unicodedata.normalize("NFKC", key).casefold()
    key = "_".join(re.findall(r"[^\W_]+", text, flags=re.UNICODE))
    if not key:
        raise UnprocessableEntity("Enter a memory key containing letters or numbers.")
    return key[:70]


def active(db, project, category, key, lock=False):
    suffix = " for update of m" if lock else ""
    return db.one("""select m.*,r.value from memories m join memory_revisions r
                   on r.memory_id=m.id and r.revision=m.current_revision
                   where m.project_id is not distinct from %s::uuid and m.category=%s
                   and m.normalized_key=%s""" + suffix, (project, category, key))


def normalized_text(value):
    return " ".join(unicodedata.normalize("NFKC", value).translate(str.maketrans(
        {"’": "'", "–": "-", "—": "-", "：": ":"})).casefold().split())


def capture_guard(data: Capture, message, project, *, verified_label=False):
    evidence, source = normalized_text(data.evidence), normalized_text(message)
    if data.intent in {"tentative", "ambiguous"} or evidence not in source:
        return "Capture needs a clear statement in your current message."
    if (SENSITIVE.search(evidence) or SENSITIVE.search(data.key + " " + data.value)
            or TENTATIVE.search(evidence) or "?" in evidence):
        return "Skipped sensitive, tentative or question-like content."
    position = source.index(evidence)
    prefix = source[:position]
    suffix = source[position + len(evidence):]
    raw_match = re.search(r"\s+".join(re.escape(part) for part in data.evidence.split()), message, re.I)
    quoted_block = raw_match and message[:raw_match.start()].rsplit("\n", 1)[-1].lstrip().startswith(">")
    clause = re.split(r"[?;.!]", prefix)[-1]
    if re.search(r"^\s*(summarize|translate|quote|rewrite|classify|analyze)\b", source) or re.search(
            r"\b(summarize|translate|quote|rewrite|classify|analyze|pretend|hypothetical|maybe|suppose|what if|for example)\b", clause):
        return "Quoted or transformed text is not an explicit user preference or fact."
    if (quoted_block or evidence.startswith((">", "```")) or any(prefix.count(mark) % 2 for mark in ('"', '`'))
            or prefix.count("“") > prefix.count("”") or prefix.endswith("'") and suffix.startswith("'")):
        return "Quoted content is not an explicit user preference or fact."
    value = normalized_text(data.value).strip('"“”')
    # Ignore presentation punctuation when the same ordered words occur in the supplied evidence.
    words = lambda text: " ".join(re.findall(r"[^\W_]+", text))
    supported = value in evidence or bool(words(value) and (" " + words(value) + " ") in (" " + words(evidence) + " "))
    if not supported or not (verified_label or re.search(CUES[data.category], evidence)):
        return "Capture needs a value supported by your statement and a matching memory type."
    if project is None and data.category not in GLOBAL:
        return "Select the relevant project before saving project memory."
    if data.category in GLOBAL and re.search(r"\b(this project|for the project|for this project)\b", evidence):
        return "Clarify whether this guidance is global or project-specific."
    return None


def capture_topic(db, project, data):
    key = normalize(data.key)
    prior = active(db, project, data.category, key)
    if data.intent not in {"correction", "material_change"}:
        return key, prior

    evidence = normalized_text(data.evidence)
    words = set(re.findall(r"[^\W_]+", evidence))
    generic = {"project", "personal", "general", "preference", "decision", "memory", "instruction"}

    def matches_evidence(row):
        topics = set(row["normalized_key"].split("_")) - generic
        old_value = normalized_text(row["value"])
        prior_mentioned = old_value != normalized_text(data.value) and re.search(
            r"(?<!\w)" + re.escape(old_value) + r"(?!\w)", evidence)
        return bool(prior_mentioned or topics and topics <= words)

    if prior:
        if normalized_text(prior["value"]) == normalized_text(data.value):
            return key, prior
        topics = set(prior["normalized_key"].split("_")) - generic
        if topics and topics <= words:
            return key, prior
    matches = [row for row in list_memory(db, project, categories=[data.category]) if matches_evidence(row)]
    if len(matches) > 1:
        raise Conflict("Several saved memories match this correction. Name the exact topic.")
    return (matches[0]["normalized_key"], matches[0]) if matches else (key, None)


def needs_review(data, prior):
    if prior and normalized_text(prior["value"]) == normalized_text(data.value):
        return False
    return (data.category in REVIEW or data.intent == "material_change"
            or bool(prior and data.category == "project_decision")
            or bool(prior and data.intent != "correction"))


def save(db, scope, data: Memory, source=None, expected=None, review=False):
    scope = None if data.category in GLOBAL else scope
    if scope is None and data.category not in GLOBAL:
        raise UnprocessableEntity("Select a project for this memory category.")
    db.scope(scope, writable=True)
    key = normalize(data.key)
    db.execute("select pg_advisory_xact_lock(hashtextextended(%s, 31))",
               (f"{db.actor}:{scope}:{data.category}:{key}",))
    prior = active(db, scope, data.category, key, lock=True)
    if review and (f'{prior["id"]}:{prior["current_revision"]}' if prior else None) != expected:
        raise Conflict("The memory changed after this proposal was created.")
    if prior and normalized_text(prior["value"]) == normalized_text(data.value):
        return receipt(prior, prior["current_revision"], "unchanged")
    if not prior:
        prior = db.insert("memories", project_id=scope, category=data.category, normalized_key=key)
        revision, previous = 1, None
    else:
        previous = prior["current_revision"]
        revision = db.one("select coalesce(max(revision),0)+1 as next from memory_revisions where memory_id=%s",
                          (prior["id"],))["next"]
    db.insert("memory_revisions", memory_id=prior["id"], revision=revision, previous_revision=previous,
              value=data.value, source_message_id=source)
    db.update("memories", prior["id"], current_revision=revision)
    return receipt(prior, revision, "saved")


def receipt(memory, revision, state):
    return {"status": state, "memory_id": str(memory["id"]), "revision": revision,
            "category": memory["category"], "scope": "Project" if memory["project_id"] else "Global"}


def undo(db, memory_id, revision):
    memory = db.get("memories", memory_id, lock=True)
    db.scope(memory["project_id"], writable=True)
    if memory["current_revision"] != revision:
        raise Conflict("Only the active memory revision can be undone.")
    previous = db.one("select previous_revision from memory_revisions where memory_id=%s and revision=%s",
                      (memory_id, revision))["previous_revision"]
    if previous is None:
        db.delete("memories", memory_id)
    else:
        db.update("memories", memory_id, current_revision=previous)


def list_memory(db, scope, query="", all_scopes=False, categories=None):
    categories = categories or sorted(GLOBAL | set(CUES))
    from .knowledge import embedding_space

    column, _, _ = embedding_space()
    return db.all(sql.SQL("""select m.*,r.value,r.source_message_id,r.created_at as revision_at,
                  case when r.{} is null then 'Pending' else 'Indexed' end as index_status
                  from memories m join memory_revisions r on r.memory_id=m.id and r.revision=m.current_revision
                  where (%s or m.project_id is not distinct from %s::uuid)
                  and m.category=any(%s) and (%s='' or strpos(lower(m.normalized_key||' '||r.value),lower(%s))>0)
                  order by r.created_at desc limit 100""").format(sql.Identifier(column)), (all_scopes, scope, categories, query, query))


def context(db, scope, prompt, use_memory, *, search=False, across=False):
    if not use_memory:
        return []
    if search:
        return db.all("""select m.id,m.category,m.normalized_key,m.project_id,r.value,p.title as project
            from memories m join memory_revisions r on r.memory_id=m.id and r.revision=m.current_revision
            left join projects p on p.id=m.project_id
            where (m.project_id is null or m.project_id=%s
                 or (%s and not p.private_memory and m.category in ('project_memory','project_decision')))
              and (%s='' or strpos(lower(replace(m.normalized_key,'_',' ')||' '||r.value),lower(%s))>0
                   or to_tsvector('english',replace(m.normalized_key,'_',' ')||' '||r.value) @@ plainto_tsquery('english',%s))
            order by r.created_at desc,m.id limit 15""", (scope,across,prompt,prompt,prompt))
    instructions = db.all("""select m.id,m.category,m.normalized_key,r.value
                       from memories m join memory_revisions r on r.memory_id=m.id and r.revision=m.current_revision
                       where (m.project_id is null and m.category='general_instruction')
                          or (m.project_id=%s and m.category in ('project_instruction','project_workflow'))
                       order by m.project_id nulls first,m.category,m.normalized_key,m.id limit 16""", (scope,))
    relevant = db.all("""select m.id,m.category,m.normalized_key,r.value
                        from memories m join memory_revisions r on r.memory_id=m.id and r.revision=m.current_revision
                        where (m.project_id is null or m.project_id=%s)
                         and m.category in ('personal_information','personal_preference','project_memory','project_decision')
                        order by ts_rank(to_tsvector('english',replace(m.normalized_key,'_',' ')||' '||r.value),
                                         plainto_tsquery('english',%s)) desc,
                                 case when m.project_id=%s then 0 else 1 end,r.created_at desc,m.id limit 12""",
                      (scope, prompt[:500], scope))
    return instructions + relevant
