"""Classify the current turn locally using bounded, non-sensitive signals."""
import hashlib
import re
from dataclasses import dataclass

HEAVY_MODEL = "openai/gpt-oss-120b"
LIGHT_MODELS = ("openai/gpt-oss-20b", "qwen/qwen3.8-27b")
GENERATION_MODELS = frozenset((HEAVY_MODEL, *LIGHT_MODELS))

COMPLEX = re.compile(
    r"\b(?:architect(?:ure)?|debug(?:ging)?|diagnos\w*|investigat\w*|troubleshoot\w*|"
    r"root cause|failing workflow|reason through|proof|prove|design|analy[sz]\w*|"
    r"compar\w*|trade[ -]?offs?|dependenc\w*|dependent|prerequisites?|"
    r"roadmaps?|multi[ -]step|coordinat\w*|strateg(?:y|ies)|plan(?:ning)? (?:for|how)|"
    r"make a plan|draft a plan|plan recovery)\b"
)
DEPENDENT_ACTIONS = re.compile(
    r"\b(?:and (?:then )?|then |after (?:that )?|before (?:that )?)"
    r"(?:use|check|review|search|find|fetch|look up|create|add|update|change|complete|"
    r"save|mark|schedule|delete|move|rename|organize|plan|draft)\b"
)
ROUTINE = re.compile(
    r"^(?:(?:please|(?:can|could|would) you)\s+)*(?:"
    r"(?:hi|hey|hello|thanks|thank you|good (?:morning|afternoon|evening))(?: there)?[!.\s]*$|"
    r"(?:list|show|find|search|summari[sz]e|recap|organize|sort|remember|note)\b|"
    r"(?:create|add|update|complete|save|mark|rename|edit|delete|archive|restore|import|revise)\s+(?:(?:a|an|the|my|these|this|that)\s+)?"
    r"(?:tasks?|notes?|memor(?:y|ies)|projects?|documents?)\b|"
    r"(?:i prefer|i like|call me|my preferred|my favou?rite)\b|"
    r"(?:wt|what|who|where|when|which|how (?:many|much|do|does|can|is|to)|define|explain)\b)"
)


@dataclass(frozen=True)
class Route:
    model: str
    reason: str

    @property
    def alternate(self):
        if self.model in LIGHT_MODELS:
            return next(model for model in LIGHT_MODELS if model != self.model)
        return None


def route_turn(mode, message, turn_id, context_size):
    if mode == "plan":
        return Route(HEAVY_MODEL, "Plan mode")
    prompt = " ".join(message.casefold().split())
    if COMPLEX.search(prompt) or DEPENDENT_ACTIONS.search(prompt):
        return Route(HEAVY_MODEL, "Complex or dependent work")
    if len(prompt) > 1200 or context_size > 9000:
        return Route(HEAVY_MODEL, "Extensive context")
    if not ROUTINE.match(prompt):
        return Route(HEAVY_MODEL, "Uncertain complexity")
    digest = hashlib.sha256(str(turn_id).encode()).digest()
    return Route(LIGHT_MODELS[digest[0] % len(LIGHT_MODELS)], "Routine request")
