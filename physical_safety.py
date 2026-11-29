"""Built-in guidance for a direct report of a physical PC hazard."""
import re
from collections.abc import Mapping, Sequence

from diagnostic_state import Category, DiagnosticReply, FACT_LABELS, FactUpdates, ReportedFact, SessionOutcome, Stage, StepFeedback


SAFETY_ADVICE = (
    "Stop using the computer now. If you can do so safely, turn it off and disconnect it "
    "from external power. If approaching it is unsafe, move away. Keep it off and have a "
    "qualified repair professional inspect it before using or charging it again."
)
SAFETY_REASON = "The reported electrical hazard warrants qualified inspection before further use."

_DEVICE = r"(?:computer|pc|laptop|desktop|charger|charging port|power (?:supply|adapter|cord|cable)|battery|motherboard|keyboard|monitor|vents?|psu)"
_ODOR = (r"(?:(?:burning|burnt|burned|electrical)(?: plastic| rubber)? (?:smell|odou?r)"
         r"|(?:smell|odou?r) (?:(?:of|like) )?(?:something )?(?:burning|burnt)(?: plastic| rubber)?)")
_HAZARD = rf"(?:{_ODOR}|smoke|sparks?|flames?)"
_FROM_DEVICE = rf"(?:my |the |our |this )?{_DEVICE}"
# Tie the observation to hardware. A game showing smoke or a PC running a smoke test
# does not establish that the computer itself is smoking.
_DIRECT = re.compile(
    rf"\b(?:{_DEVICE}(?:'s| is| keeps| has started| started| starts)? "
    rf"(?:smoking|sparking|melting|on fire|smokes|sparks|shocks me|(?:giving off|emitting|producing|emits) (?:a |an )?{_HAZARD}"
    rf"|smells? (?:like |of )?(?:burnt|burned|burning|smoke)|(?:has|gives off) (?:a |an )(?:strong |strange )?{_ODOR})"
    rf"|{_HAZARD} (?:is |are )?(?:coming |pouring |rising |flying |billowing )?(?:from|out of|inside) {_FROM_DEVICE}"
    rf"|{_ODOR} (?:whenever|when|while) (?:{_FROM_DEVICE} (?:runs|starts|charges|is on)"
    rf"|I (?:use|charge|turn on|start) {_FROM_DEVICE})"
    rf"|battery (?:is |looks |has started )?(?:swollen|bulging|swelling)"
    rf"|(?:electric(?:al)? shocks?|shocked) (?:from|by) {_FROM_DEVICE})\b", re.I,
)
_NON_REPORT = re.compile(
    r"\b(?:what if|if|suppose|hypothetically|would|whether|pretend|imagine|used to|last year|"
    r"(?:article|manual|game|video|message|example|screen) (?:says?|shows?|mentions?|reads?|displays?)|"
    r"^(?:is|does|could|would) (?:my|the|this|there)|"
    r"in (?:the|a) (?:game|movie|video)|(?:read|heard) (?:that|about))\b", re.I,
)
_NEGATED = re.compile(
    r"\b(?:no|not|never|without|isn't|aren't|don't|doesn't|didn't|cannot|can't)"
    r"(?:\s+(?:any|a|an|evidence|signs?|of|see|seeing|smell|smoke|sparks|or|smelling|think|believe|coming|from|my|the)){0,6}\s*$", re.I,
)
_DEVICE_CONTEXT = re.compile(
    rf"(?:my|the|our|this) {_DEVICE}(?: (?:feels hot|is (?:hot|slow|overheating|running slowly)"
    r"|(?:just )?shut (?:off|down)|keeps (?:freezing|restarting|shutting down)))?", re.I,
)
_PRONOUN_REPORT = re.compile(
    r"(?:now |and )?it(?:'s| is| smells) (?:smoking|sparking|on fire|burnt|like burning plastic)", re.I,
)


def hazard_excerpt(report: str, previous_report: str = "") -> str | None:
    """Return an original clause only when an affirmative hardware observation matches."""
    previous_clause = previous_report.strip().rstrip(".!?")
    for clause in re.split(r"[.!?;,\n]|\b(?:but|however|instead)\b", report, flags=re.I):
        text = clause.strip().replace("’", "'")
        if not text:
            continue
        # Resolve a short "now it's smoking" only directly after a device report.
        if _DEVICE_CONTEXT.fullmatch(previous_clause) and _PRONOUN_REPORT.fullmatch(text):
            return clause.strip()
        previous_clause = text
        for match in _DIRECT.finditer(text):
            prefix = text[:match.start()]
            if _NON_REPORT.search(prefix) or _NEGATED.search(prefix):
                continue
            if re.match(r"\s+(?:is gone|has stopped|hot|game|screen effect|in (?:a|the) (?:video|game|movie))\b",
                        text[match.end():], re.I):
                continue
            return clause.strip()
    return None


class SafetyReply(DiagnosticReply):
    """A local notice. Never use this subtype as the model's response schema."""


def physical_safety_reply(
    history: Sequence[Mapping[str, object]], mode: str, category: Category | None,
) -> SafetyReply | None:
    if not history or history[-1].get("role") != "user" or history[-1].get("mode") != mode:
        return None
    message = history[-1]
    feedback = message.get("feedback")
    report = feedback.details if isinstance(feedback, StepFeedback) else message.get("text")
    if not isinstance(report, str):
        return None
    previous = next((turn for turn in reversed(history[:-1])
                     if turn.get("mode") == mode and turn.get("role") == "user"), {})
    previous_text = previous.get("text")
    excerpt = hazard_excerpt(report, previous_text if isinstance(previous_text, str) else "")
    # An existing safety notice also stops later requests to restart or test the same PC.
    if not excerpt and not any(turn.get("role") == "safety" for turn in history):
        return None
    facts = FactUpdates(**{kind: [] for kind in FACT_LABELS})
    if excerpt:
        facts.symptoms.append(ReportedFact(quote=excerpt, replaces=None))
    return SafetyReply(
        reply=SAFETY_ADVICE, detected_category=category or "general", stage=Stage.RESOLVE,
        new_facts=facts, possible_causes=[], unresolved_questions=[], citation_ids=[], step=None,
        session_outcome=SessionOutcome.ESCALATE, escalation_reason=SAFETY_REASON,
    )
