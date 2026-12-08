"""Resolve presentation mode and project targets without delegating authority to a model."""
import re

ACTION = re.compile(
    r"(?:^|[;.!?]\s*|\b(?:and then|then|and|to)\s+)(?:(?:please|(?:can|could|would|will) you|"
    r"i want you to)\s+)*(create|add|make|save|write|import|rename|update|edit|change|extend|"
    r"move|mark|complete|delete|remove|archive|restore|revise|propose|set)\b", re.I
)
CREATE = {"create", "add", "make", "save", "write", "import", "propose"}
PATCH = {"rename", "update", "edit", "change", "extend", "move", "mark", "complete", "archive", "restore", "revise", "set"}
DELETE = {"delete", "remove"}
PLANNING = re.compile(r"\b(plan|roadmap|milestones|break down|strategy)\b", re.I)
HYPOTHETICAL = re.compile(r"\b(what if|suppose|hypothetical(?:ly)?|for example|how (?:can|do|should|could|would) (?:i|we|you)|(?:should|shall) (?:i|we|you)|would (?:it|i|we)|can i|thinking (?:of|about)|teach me|show me how|how to (?:create|add|update|delete|edit|save|archive|rename))\b", re.I)
READ_ONLY = re.compile(r"\b(read.only|plan only|just (?:plan|discuss|explain)|do not (?:make|change|create|update|delete|save|execute)|without (?:making|changing|creating|saving|executing)|don't (?:make|change|create|update|delete|save|execute))\b", re.I)
CONFIRM = re.compile(r"^(?:(?:yes[, ]+)?(?:do it|go ahead|proceed|approve|confirm|yes|do that|do them)(?: please)?)[.!\s]*$", re.I)
FOLLOW_PROJECT = re.compile(r"\b(this project|that project|same project|there|in it|its (?:tasks|notes|knowledge))\b", re.I)
UNASSIGNED = re.compile(r"\b(unassigned|no project|outside any project)\b", re.I)
CAPTURE = re.compile(r"\b(?:remember|my name is|call me|i go by|i (?:now )?(?:like|prefer|love|dislike|enjoy)|my (?:favorite|favourite|preferred|preference)|always|from now on|we (?:confirmed|decided|chose|will use)|confirmed|decision|workflow|process)\b", re.I)
FACT = re.compile(r"\b(?:uses?|runs?|built|has|have|finished|completed|progress)\b", re.I)
CLAUSE = re.compile(r"(?<=[?!;])\s+|\n+|\s+and\s+(?=(?:remember|always|i (?:now )?(?:prefer|like)|my favorite|my favourite)\b)", re.I)
RECALL = re.compile(r"^(?:wt|what|which|who|how|why|where|when|do i|did i|do you remember|can you recall|recall|list|show)\b", re.I)


def capture_intent(prompt, project=None):
    for clause in CLAUSE.split(prompt):
        clause = clause.strip()
        if clause and not clause.endswith("?") and not RECALL.match(clause) and not HYPOTHETICAL.search(clause):
            if CAPTURE.search(clause) or ((project or FOLLOW_PROJECT.search(clause)) and FACT.search(clause)):
                return True
    return False


def action_verbs(prompt):
    clauses = re.split(r"(?<=[?;.!])\s+|\n+", prompt)
    return {word.casefold() for clause in clauses if not HYPOTHETICAL.search(clause)
            and not RECALL.match(clause.strip())
            and not re.match(r"^(?:what|how|which|why|when|where|is|are|does|should)\b", clause, re.I)
            for word in ACTION.findall(clause)}


def turn_mode(turn):
    prompt = turn.message
    if turn.mode == "plan" or PLANNING.search(prompt) and READ_ONLY.search(prompt):
        return "plan"
    if not (turn.temporary or READ_ONLY.search(prompt)) and action_verbs(prompt):
        return "act"
    return "plan" if PLANNING.search(prompt) else "discuss"


def mentions(prompt, title):
    return bool(re.search(r"(?<!\w)" + re.escape(title) + r"(?!\w)", prompt, re.I))


def resolve_project(db, prompt, thread=None):
    # The model never supplies this target. Only an owned name or a verified prior target can set it.
    matches = db.all("""select id,title,description,status,due,private_memory from projects
                        where strpos(lower(%s),lower(title))>0
                        order by length(title) desc, id limit 24""", (prompt,))
    explicit = [row for row in matches if mentions(prompt, row["title"])]
    if len(explicit) == 1:
        return explicit[0], None
    if len(explicit) > 1:
        options = list(dict.fromkeys(row["title"] for row in explicit))
        if len(options) < len(explicit):
            return None, "More than one project has that name. Open the intended project assistant from Projects."
        return None, "Which project should I use? " + ", ".join(options[:5]) + "."
    if UNASSIGNED.search(prompt):
        return None, None
    if thread and FOLLOW_PROJECT.search(prompt):
        prior = db.one("""select p.id,p.title,p.description,p.status,p.due,p.private_memory
            from workspace_private.runs r join workspace_private.events e on e.run_id=r.id
            join projects p on p.id::text = case
               when e.kind='approval' and e.detail->>'status'='approved' then e.detail->'result'->>'target_project_id'
               when e.kind='context' then e.detail->>'project_id' end
            where r.conversation_id=%s order by e.id desc limit 1""", (thread,))
        if prior:
            return prior, None
    if re.search(r"\b(?:in|for|under|inside)\s+(?:the\s+)?project\b|\b(?:archive|delete|rename|update|restore|read)\s+(?:the\s+)?project\b", prompt, re.I) or (
            ACTION.search(prompt) and re.search(r'\b(?:in|under|inside) +(?:[A-Z][\w-]+|["“][^"”]+["”])[^.!?]*$', prompt)):
        return None, "Which of your existing projects should I use?"
    return None, None
