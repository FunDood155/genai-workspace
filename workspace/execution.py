"""Deterministic interpretation, authorization and run status for workspace operations."""
import re
from dataclasses import dataclass
from datetime import timedelta

from . import intent, memory

CONDITIONAL = re.compile(
    r"^check (?:whether|if) (.+?) (?:already )?exists in (.+?)[.!]\s*"
    r"create (?:it|the task) only if (?:it )?(?:does not exist|is absent|is missing)[.!]?"
    r"(?:\s*tell me what you found[.!]?)?$", re.I)
CORRECTION = re.compile(
    r"^(?:please )?(?:correct|change|update|revise|fix) my (?:global )?(.+?) preference from (.+?) to (.+?)[.!]"
    r"(?:\s*keep the other preferences unchanged[.!]?)?$", re.I)
EXACT_TASK = re.compile(r"^(?:please )?(?:create|add) (?:a )?task:\s*([^\n;?!]+)$", re.I)
CONDITIONAL_WORDS = re.compile(r"only if|unless (?:it |they )?(?:already )?exist|if (?:it |they )?(?:does not exist|is absent|is missing|not present)", re.I)
BROAD = re.compile(r"\b(?:all|every|everything|any|entire|multiple)\b", re.I)
LABELS = {
    "project instruction": "project_instruction", "instruction": "project_instruction",
    "project fact": "project_memory", "app": "project_memory", "fact": "project_memory",
    "milestone": "project_memory", "confirmed": "project_decision",
    "decision": "project_decision", "confirmed decision": "project_decision",
    "workflow": "project_workflow", "process": "project_workflow",
    "name": "personal_information", "general instruction": "general_instruction",
}
KINDS = {
    "task": {"create_tasks", "update_task", "delete_task"},
    "project": {"create_project", "update_project", "delete_project"},
    "note": {"save_note", "update_note", "delete_note"},
    "document": {"import_document", "update_document", "delete_document"},
    "memory": {"save_memory", "delete_memory"},
}
NUMBERS = dict(zip(("one", "two", "three", "four", "five"), range(1, 6)))


@dataclass(frozen=True)
class Operation:
    key: str
    tools: frozenset[str]
    evidence: str

    @property
    def label(self):
        return next(iter(self.tools)).replace("_", " ") if len(self.tools) == 1 else "Workspace change"


def planned(message, capture=False):
    operations = []
    for clause in intent.action_clauses(message):
        for term in re.split(r"\b(?:also|then|and)\s+(?=(?:create|add|save|import|rename|mark|delete|remove|archive|restore|correct|revise|update)\b)",
                             clause.text, flags=re.I):
            verbs = intent.action_verbs(term)
            if not verbs or re.match(r"(?:update|make) (?:the )?(?:existing records|these changes)\b", term, re.I):
                continue
            domains = set()
            subject = re.sub(r"\b(?:this|that|same) project\b", "", term, flags=re.I)
            for key in KINDS:
                if re.search(r"\b" + key + r"s?" + r"\b", subject, re.I):
                    domains |= KINDS[key]
            if re.search(r"\b(?:memory|memories|preference|preferences)\b", term, re.I):
                domains |= KINDS["memory"]
            relevant = set()
            if verbs & intent.CREATE:
                relevant |= {"create_tasks","create_project","save_note","import_document"}
            if verbs & intent.PATCH:
                relevant |= {"update_task","update_project","update_note","update_document"}
            if verbs & (intent.DELETE | {"forget"}):
                relevant |= {"delete_task","delete_project","delete_note","delete_document","delete_memory"}
            if {"store","remember"} & verbs or capture and {"correct","revise","fix"} & verbs:
                relevant.add("save_memory")
            choices = relevant & domains or relevant
            if choices:
                operations.append(Operation(str(len(operations)+1), frozenset(choices), term.strip()))
    if capture and not any("save_memory" in op.tools for op in operations):
        operations.append(Operation(str(len(operations)+1), frozenset({"save_memory"}), ""))
    return operations


def match_operation(operations, name, target=None):
    candidates = [op for op in operations if name in op.tools]
    if target:
        matching = [op for op in candidates if intent.mentions(op.evidence, target)]
        if len(matching) == 1:
            return matching[0]
    return candidates[0] if len(candidates) == 1 else None


def labeled_captures(prompt, project_title=None):
    """Recognize explicit key/value facts in a labeled memory block."""
    directive = intent.directive_text(prompt)
    if (intent.READ_ONLY.search(directive) or intent.HYPOTHETICAL.search(directive)
            or not re.search(r"\b(?:remember|store)\b", directive, re.I)):
        return []
    results = []
    group = None
    declared = False
    for raw in re.split(r"\n|;\s*", prompt):
        line = raw.strip()
        if line.startswith(('>', '`', '"', '“')):
            return []
        declares = bool(re.search(r"\b(?:remember|store)\b", line, re.I))
        heading = re.fullmatch(r"(?:please )?(?:remember|store)?\s*(?:these\s+)?"
                               r"(?:global(?:ly)?(?:\s+(?:memories|preferences))?|(?:memories|preferences)\s+globally):", line, re.I)
        if heading:
            declared = declared or declares
            group = "global" if declared else None
            continue
        heading = re.fullmatch(r"(?:for|in|under)\s+(.+?)[,:]\s*(?:remember|store)?\s*(?:these (?:facts|memories))?:?", line, re.I)
        if heading:
            declared = declared or declares
            group = ("project" if declared and project_title and
                     heading[1].casefold().strip() == project_title.casefold() else None)
            continue
        item = re.fullmatch(r"(?:[-*•]\s+|\d+[.)]\s+)?([^:\n]{2,70}):\s*(.+)", line)
        if item and group and len(line) >= 8:
            key, value = (part.strip() for part in item.groups())
            if key.casefold() in {"text", "example", "content", "quote"}:
                continue
            category = LABELS.get(key.casefold(), "project_memory") if group == "project" else (
                LABELS.get(key.casefold(), "personal_preference") if key.casefold() in {"name","general instruction"}
                else "personal_preference")
            if group == "project" and category in memory.GLOBAL:
                category = "project_memory"
            # Support labeled topics such as "Decision: Flask backend", preserving both source and topic.
            results.append(dict(category=category, key=key, value=value.rstrip("."), evidence=line,
                                intent="confirmed" if category == "project_decision" else "explicit"))
        else:
            preference = re.fullmatch(r"(?:[-*•]\s+)?(?:(?:also\s+)?i\s+)?(?:also\s+)?prefer\s+(.+?)[.!]?", line, re.I)
            if preference and declared:
                value = preference[1]
                results.append(dict(category="personal_preference", key=value, value=value,
                                    evidence=line, intent="explicit"))
            elif line and group and not re.match(
                    r"(?:show|list|recall|tell|find|what|which|who|how|create|add|save|import|update)\b", line, re.I):
                # A mixed prose block still needs interpretation. Do not silently consume only its labels.
                return []
    return results


def automatic_authority(name, args, expected, prompt, today):
    """Authorize only the operation and field changes supported by the user's own words."""
    display = expected["display"]
    title = display.get("record")
    target = title or getattr(args, "title", None)
    operations = planned(prompt)
    op = match_operation(operations, name, target)
    if not op and name == "create_tasks":
        op = next((item for item in operations if name in item.tools and
                   any(intent.mentions(item.evidence, task.title) for task in args.tasks)), None)
    if not op:
        return False
    clause = op.evidence
    if target and not intent.mentions(clause, target):
        matching = [c for c in re.split(r"\n|(?<=[.!?;])\s+|\b(?:and|also|then)\s+(?=(?:create|save|import|delete|rename|update)\b)", prompt, flags=re.I)
                    if intent.mentions(c, target) and name in {t for p in planned(c) for t in p.tools}]
        if len(matching) != 1:
            return False
        clause = matching[0]
    clause = intent.NEGATED_CLAUSE.split(clause, maxsplit=1)[0].strip()
    if name.startswith("delete_"):
        targets = [p for p in operations if any(t.startswith("delete_") for t in p.tools)]
        clean = intent.directive_text(clause)
        kind = name.removeprefix("delete_")
        action = r"(?:delete|remove|forget)" if kind == "memory" else r"(?:delete|remove)"
        noun = rf"(?:the )?(?:{kind} )?" if kind == "memory" else rf"(?:the )?{kind} "
        scope_name = display.get("target")
        scope_suffix = (rf"(?: (?:from|in|under) {re.escape(scope_name)})?" if scope_name else "")
        exact = rf"""(?:please )?{action} {noun}["“]?{re.escape(title or '')}["”]?{scope_suffix}[.!]?"""
        return bool(title and len(targets) == 1 and not BROAD.search(clean)
                    and re.fullmatch(exact, clause.strip(), re.I))

    if name == "create_tasks":
        if not re.search(r"\b(?:create|add|make)\b[^.!?]*\btasks?\b", clause, re.I):
            return False
        if not all(intent.mentions(clause, task.title) for task in args.tasks):
            if all(re.search(r'["“]' + re.escape(task.title) + r'["”]', prompt, re.I) for task in args.tasks):
                return all(task_fields_authorized(task, clause, today) for task in args.tasks)
            count = re.search(r"\b(\d+|one|two|three|four|five|a)\s+(?:new\s+)?tasks?\s+(?:for|to|about)\b", clause, re.I)
            wanted = (int(count[1]) if count[1].isdigit() else NUMBERS.get(count[1].lower(), 1)) if count else 0
            if wanted != len(args.tasks) or len({task.title.casefold() for task in args.tasks}) != wanted:
                return False
        return all(task_fields_authorized(task, clause, today) for task in args.tasks)
    if name in {"create_project","save_note","import_document"}:
        noun = {"create_project": "project", "save_note": "note", "import_document": "document"}[name]
        if not intent.mentions(clause, args.title) or not re.search(r"\b" + noun + r"\b", clause, re.I):
            return False
        if name == "create_project" and not re.search(r"\b(?:create|add|make) (?:a |the |new )*project\b", clause, re.I):
            return False
        if name == "save_note":
            return args.body in prompt or bool(re.search(r"\b(?:summar|draft|explain|write|outline)\w*\b", clause, re.I))
        if name == "import_document":
            return args.text in prompt
        return (not args.description or args.description in prompt) and (
            args.status == "active" or intent.mentions(clause, args.status)) and (
            not args.due or due_authorized(clause, args.due.isoformat(), today))
    changes = display.get("after", {})
    required = {
        "title": r"\brename\b",
        "due": r"\b(?:extend|deadline|due date)\b",
        "priority": r"\bpriority\b",
        "status": r"\b(?:mark|archive|restore|in progress|completed)\b",
    }
    if any(re.search(pattern, intent.directive_text(clause), re.I) and field not in changes
           for field, pattern in required.items()):
        return False
    for field, value in changes.items():
        if field == "status":
            terms = {"done": "done|complet\\w*|finish\\w*", "doing": "doing|in progress|start\\w*",
                     "todo": "todo|to do|reopen\\w*", "active": "active|restor\\w*|unarchiv\\w*",
                     "archived": "archiv\\w*"}.get(value, str(value))
            if not re.search(r"\b(?:" + terms + r")\b", clause, re.I):
                return False
        elif field == "due" and getattr(args,"extend_by_days",None):
            days = args.extend_by_days
            tokens = [str(days)] + [word for word, number in NUMBERS.items() if number == days]
            if not re.search(r"\b(?:" + "|".join(tokens) + r") days?\b", clause, re.I):
                return False
        elif field == "due" and value is None:
            if not re.search(r"\b(?:clear|remove) (?:its |the )?(?:due date|deadline)\b", clause, re.I):
                return False
        elif field == "due":
            if not due_authorized(clause, value, today):
                return False
        elif field in {"text","body","description"}:
            if not value or value not in prompt:
                return False
        elif value is None or not intent.mentions(clause, str(value)):
            return False
    return bool(changes)


def task_fields_authorized(task, clause, today):
    return ((not task.description or task.description in clause)
            and (task.status == "todo" or intent.mentions(clause, task.status)
                 or task.status == "done" and bool(re.search(r"\bcompleted\b", clause, re.I)))
            and (task.priority == "normal" or intent.mentions(clause, task.priority))
            and (not task.due or due_authorized(clause, task.due.isoformat(), today)))


def due_authorized(clause, iso_date, today):
    if iso_date in clause:
        return True
    for label, days in (("today", 0), ("tomorrow", 1)):
        if intent.mentions(clause, label) and (today + timedelta(days=days)).isoformat() == iso_date:
            return True
    relative = re.search(r"\bin (\d{1,3}|one|two|three|four|five) days?\b", clause, re.I)
    if relative:
        days = int(relative[1]) if relative[1].isdigit() else NUMBERS[relative[1].lower()]
        return (today + timedelta(days=days)).isoformat() == iso_date
    return False


def run_summary(events, approvals):
    """Derive current user-visible state from the durable ledger."""
    approvals_by_id = {str(row["id"]): row for row in approvals}
    index_states = {}
    planned_items, statuses, notes = {}, {}, []
    receipts, seen, pending_ids = [], set(), set()
    for event in events:
        detail = event["detail"]
        if event["kind"] == "action_plan":
            planned_items.update({item["id"]: item["label"] for item in detail["items"]})
        elif event["kind"] == "indexing":
            index_states.update(detail["records"])

    for event in events:
        detail = event["detail"]
        if event["kind"] not in {"tool", "approval"}:
            continue
        name = detail.get("name") or detail.get("operation") or "change"
        result = detail.get("result", {})
        state = result.get("status")
        proposal = result.get("approval_id") or detail.get("approval_id")
        if proposal:
            card = approvals_by_id.get(str(proposal))
            if not card:
                continue # A privacy-filtered approval is never surfaced indirectly.
            state = card["status"]
            if state == "pending":
                pending_ids.add(str(proposal))
        if state in {"approved","stale","rejected","expired"}:
            if state != "approved":
                notes.append(state.capitalize() + " change.")
            state = result.get("status") if state == "approved" and event["kind"] == "approval" else state
        operation = detail.get("operation") if event["kind"] == "tool" else None
        if operation and state and statuses.get(operation) not in {"saved","deleted","approved"}:
            statuses[operation] = state
        if state in {"skipped","denied","failed","unchanged"} and result.get("message"):
            notes.append(result["message"])
        if state not in {"saved","deleted"}:
            continue
        rows = result.get("records") or ([{"id": result.get("memory_id"), "title": result.get("topic")
                                          or result.get("category","Memory").replace("_"," ")}]
                                        if result.get("memory_id") else [])
        for row in rows:
            identity = str(row["id"]) if row.get("id") else None
            group = "memory" if result.get("memory_id") else (
                "task" if "task" in name else "document" if "document" in name else
                "note" if "note" in name else "project" if "project" in name else "record")
            fingerprint = (group, identity or row.get("title"), result.get("revision"), state)
            if fingerprint in seen:
                continue
            seen.add(fingerprint)
            action = ("deleted" if state == "deleted" else "created" if name.startswith("create_")
                      else "updated" if name.startswith("update_") else "saved")
            indexing = index_states.get(identity)
            if not indexing and (result.get("index_kind") or group == "memory" and state == "saved"):
                indexing = "Indexing pending"
            receipts.append({"kind": group, "title": row["title"], "id": identity, "action": action,
                             "project": result.get("target_project_id"), "target": result.get("target"),
                             "indexing": indexing})
    ledger = [{"id": key, "label": label, "status": statuses.get(key, "not attempted")}
              for key, label in planned_items.items()]
    remaining = sum(row["status"] in {"not attempted","skipped","denied","failed"} for row in ledger)
    inactive = sum(row["status"] in {"rejected","expired","stale"} for row in ledger)
    pending = sum(card["status"] == "pending" for card in approvals)
    if not ledger:
        inactive = sum(card["status"] in {"rejected","expired","stale"} for card in approvals)
    groups = {}
    for row in receipts:
        key = row["kind"], row["action"], row["target"]
        groups.setdefault(key, []).append(row)
    lines = []
    for (kind, action, target), rows in groups.items():
        if len(rows) == 1:
            lines.append(f"{kind.capitalize()} {action}: {rows[0]['title']}.")
        else:
            plural = "memories" if kind == "memory" else kind + "s"
            scope = f" in {target}" if target and target not in {"Unassigned","Global"} else ""
            lines.append(f"{len(rows)} {plural} {action}{scope}.")
    if pending:
        lines.append(f"{pending} {'change needs' if pending == 1 else 'changes need'} your review.")
    if inactive:
        lines.append(f"{inactive} {'change was' if inactive == 1 else 'changes were'} closed without applying.")
    if remaining:
        lines.append(f"{remaining} requested {'item remains' if remaining == 1 else 'items remain'} unresolved.")
    if notes and (remaining or not lines):
        lines.append(notes[0])
    if any(row["indexing"] and row["kind"] == "document" and "complete" not in row["indexing"].lower()
           and "already indexed" not in row["indexing"].lower() for row in receipts):
        lines.append("Document indexing needs attention.")
    return {"text": " ".join(lines), "ledger": ledger, "receipts": receipts}
