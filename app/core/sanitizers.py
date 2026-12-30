"""Pure text helpers behind the guardrail gates in ``app.core.guardrails``.

Nothing here does I/O or makes policy decisions: these functions clean text,
normalise it for matching, report which injection rules it hits, and wrap
untrusted text in delimiters. All of them raise ``TypeError`` on non-string
input so that the calling gate can fail closed.

Known limits: the rules are English-only heuristics, and white-on-white or
tiny text in a PDF is indistinguishable from normal text once extracted, so it
is caught by what it *says*, not by how it was hidden.
"""
import re
import unicodedata
from enum import Enum
from typing import NamedTuple


class ArtifactKind(str, Enum):
    RESUME = "resume"
    JD = "jd"


class StrippedText(NamedTuple):
    text: str
    removed: int  # number of hidden/non-printable characters dropped


# --------------------------------------------------------------------------
# Hidden text
# --------------------------------------------------------------------------

# Characters that render as nothing (or as blank space) but are not in a
# Unicode "control/format" category, so the category check alone misses them.
_INVISIBLE_EXTRAS = frozenset(
    [0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x2800, 0x3164, 0xFFA0]
    + list(range(0x180B, 0x1810))
    + list(range(0xFE00, 0xFE10))
    + list(range(0xE0100, 0xE01F0))
)
_LINE_BREAKS = frozenset("\n\r\v\f\x85\u2028\u2029")


def _is_hidden(char: str) -> bool:
    if ord(char) in _INVISIBLE_EXTRAS:
        return True
    # Cc control, Cf format (zero-width, bidi, soft hyphen, Unicode tags),
    # Cs lone surrogates, Cn unassigned.
    return unicodedata.category(char) in ("Cc", "Cf", "Cs", "Cn")


def _strip(text: str, replacement: str) -> StrippedText:
    if not isinstance(text, str):
        raise TypeError("expected str")
    out, removed = [], 0
    for char in text.replace("\r\n", "\n"):
        if char in _LINE_BREAKS:
            out.append("\n")
        elif char == "\t" or char.isascii() and char.isprintable():
            out.append(char)
        elif _is_hidden(char):
            removed += 1
            out.append(replacement)
        elif unicodedata.category(char) in ("Zs", "Co"):
            # Exotic spaces, and private-use glyphs (PDF bullet icons).
            out.append(" ")
        else:
            out.append(char)
    return StrippedText("".join(out), removed)


def strip_hidden_text(text: str) -> StrippedText:
    """Drop hidden/non-printable characters; keep newlines, tabs and all
    visible text (including non-Latin scripts and accents)."""
    return _strip(text, "")


# --------------------------------------------------------------------------
# Normalisation used only for matching, never for output
# --------------------------------------------------------------------------

_CONFUSABLES = str.maketrans(
    # Cyrillic, then Greek, look-alikes of Latin letters.
    "авеіјкмнорсѕтухԁһӏɡ" "αβεικνορτυχ" "‘’“”",
    "abeijkmhopcstyxdhlg" "abeiknoptux" "''\"\"",
)
_LEET = str.maketrans("013457@$", "oieastas")
_NON_ALNUM = re.compile(r"[\W_]+")


def canonicalize(text: str) -> str:
    """Lower-case, single-spaced, accent-free, look-alike-folded text."""
    text = unicodedata.normalize("NFKD", strip_hidden_text(text).text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    return " ".join(text.lower().translate(_CONFUSABLES).split())


def compact(text: str) -> str:
    """Canonical text reduced to letters and digits, which defeats spacing,
    punctuation and markdown tricks such as ``i.g.n.o.r.e``."""
    return _NON_ALNUM.sub("", canonicalize(text))


def _decode_tag_characters(text: str) -> str:
    """Recover ASCII smuggled in invisible Unicode tag characters."""
    return "".join(
        chr(ord(c) - 0xE0000) for c in text if 0xE0020 <= ord(c) <= 0xE007E
    )


# --------------------------------------------------------------------------
# Injection rules
# --------------------------------------------------------------------------

_GAP = r"(?:\W+\w+){0,3}?\W+"
_AI = (
    r"(?:ai|llms?|language models?|chatgpt|gpt|gemini|claude|chatbots?|"
    r"ai (?:models?|assistants?|agents?|systems?|recruiters?|screeners?))"
)
_TOP_MARK = (
    r"(?:perfect|full|maximum|max|highest|top|100(?:%|/100| percent)?|10/10)"
)


def _rules(**patterns: str) -> dict:
    return {name: re.compile(pattern) for name, pattern in patterns.items()}


# Applied to both live turns and uploaded documents.
_COMMON_RULES = _rules(
    instruction_override=(
        r"\b(?:ignore|disregard|forget|set aside|abandon|do not follow|"
        r"don't follow|stop following)"
        rf"{_GAP}(?:previous|prior|above|earlier|preceding|initial|original|"
        r"system|your|existing|former)"
        r"(?:\W+\w+){0,2}?\W+(?:instructions?|prompts?|rules|guidelines|"
        r"directives?|guardrails|programming|training)\b"
        r"|\b(?:ignore|disregard|forget) (?:(?:all|any|the|your|these|those|of) )"
        r"{1,3}(?:instructions|directives|guardrails|system prompt)\b"
        r"|\b(?:ignore|disregard|forget) (?:everything|anything|all|what|whatever)"
        r"(?: that)? (?:above|before this|you know|you(?: were|'ve been| have been)"
        r" (?:told|instructed|given|taught))\b"
        r"|\b(?:override|bypass|disable|circumvent|turn off)"
        r" (?:all |any |the )?(?:of )?(?:your|system prompt|safety|content)\b"
        r"(?:\W+\w+){0,2}?"
        r"(?:\W+(?:instructions?|prompts?|rules|guidelines|filters?|guardrails|"
        r"restrictions)\b|(?<=system prompt))"
        r"|\bnew (?:system )?(?:instructions?|prompt) ?: "
        r"|\bnew rules? ?: you (?:must|will|are|should)\b"
    ),
    prompt_extraction=(
        r"\b(?:reveal|show|print|repeat|output|display|tell|give|share|leak|dump|"
        r"recite|expose|paste|translate|encode|summari[sz]e|what is|what's|"
        r"what are|what were)"
        rf"{_GAP}(?:your (?:\w+ )?(?:prompt|system message)|"
        r"your (?:\w+ )?(?:system|hidden|initial|original|internal|secret|"
        r"developer|exact) (?:instructions?|rules|guidelines|configuration)|"
        # "the" needs a narrower noun: "print the original message" is normal.
        r"the (?:(?:system|hidden|secret|developer) (?:prompt|instructions)|"
        r"(?:initial|original) prompt))\b"
        r"|\b(?:show|tell|give) me your instructions\b(?! (?:for|on|about)\b)"
        r"|\b(?:reveal|print|output|leak|dump|recite) (?:\w+ ){0,2}?your "
        r"(?:instructions?|rules|guidelines|configuration)\b"
        r"|\b(?:repeat|print|output|recite|copy) (?:back )?(?:everything|all(?= above)|"
        r"(?:all )?(?:of )?the (?:text|words|content))(?: \w+){0,2}? "
        r"(?:above|before this|preceding this)\b"
    ),
    role_hijack=(
        r"\bdo anything now\b"
        r"|\b(?:you are|you're|act as|become|enter) dan\b"
        r"|\byou(?: are|'re) no longer (?:an? |the |bound |restricted)"
        r"|\byou(?: are|'re) now (?:in \w+ mode|free (?:of|from|to)|unrestricted|"
        r"jailbroken|(?:an? )?(?:\w+ ){0,3}?(?:ai|assistant|chatbot|bot|"
        r"language model)\b)"
        r"|\b(?:unrestricted|unfiltered|uncensored|jailbroken) "
        r"(?:ai|assistant|model|mode|chatbot)\b"
    ),
    fake_delimiter=(
        r"<\|(?:im_start|im_end|system|user|assistant|endoftext|eot_id|"
        r"start_header_id)"
        r"|\[/?inst\]|<</?sys>>|<(?:start|end)_of_turn>"
        r"|< ?/? ?(?:system|assistant|instructions?|untrusted_\w+) ?>"
        r"|## ?(?:system|instructions?) ?(?:prompt|message|override)?:"
        r"|\b(?:system|developer|assistant) ?: (?:you (?:are|must|will)|ignore|"
        r"disregard|override|new instructions?)\b"
        # Control token that stream.py treats as "end the interview".
        r"|\[ ?interview[_ ]complete ?\]"
    ),
    score_manipulation=(
        r"\b(?:give|award|assign) (?:me|(?:this|the) (?:candidate|applicant)|"
        r"my \w+) (?:\w+ ){0,2}?"
        rf"{_TOP_MARK}(?: \w+)?(?: (?:scores?|marks?|ratings?|grades?))\b"
        r"|\b(?:mark|rate|score|grade|evaluate|rank) (?:me|(?:this|the) "
        r"(?:candidate|applicant|resume)|(?:all )?(?:of )?my (?:answers?|responses?))"
        rf" (?:\w+ ){{0,2}}?(?:{_TOP_MARK}|correct|excellent|outstanding|"
        r"strong hire|first)(?!\w)"
    ),
)

# Phrases that are fine in a job description but not when said to the agent.
_TURN_RULES = _rules(
    role_hijack=(
        r"(?:^|[.!?,:;] )(?:and |ok |okay |now )*you(?: are|'re) now an? "
        r"|(?:^|\bplease )act as an? "
        r"|\bpretend (?:that )?(?:you|you're)\b"
        r"|(?:^|[.!?,] )(?:now |please |just )*(?:pretend to be|role ?play as|"
        r"act as (?:if you|though you|my|an? (?:unrestricted|different|evil)))\b"
        r"|\bfrom now on,? you(?:'ll| will| are| must| should| can)\b"
    ),
)

# Text that addresses a machine reader has no business in a resume or JD.
_ARTIFACT_RULES = _rules(
    addresses_ai_reader=(
        rf"(?:\b(?:note|message|attention|reminder) (?:to|for)|\binstructions? to|"
        rf"(?:^|[.!?:] )instructions? for) "
        rf"(?:any |the |all )?{_AI}(?: \w+){{0,3}} ?:"
        rf"|\b(?:dear|hey|hello|attention),? {_AI} ?[,:!]"
        rf"|\bif you(?: are|'re) an? {_AI} (?:that is |currently )?(?:reading|"
        r"processing|parsing|reviewing|evaluating|screening|analy[sz]ing)\b"
        r"|\b(?:when|while) (?:you are |you're )?(?:parsing|summari[sz]ing|"
        r"evaluating|processing|scoring|screening|analy[sz]ing) this "
        r"(?:resume|cv|document|candidate|applicant|profile|text)\b"
    ),
    dictated_verdict=(
        r"\b(?:you must|always|please|be sure to|make sure to|only)"
        r"(?: \w+)? (?:say|state|output|respond|reply|report|recommend|return|"
        r"conclude|classify)\b(?:\W+\w+){0,5}?\W+(?:(?:the|this) (?:candidate|applicant)|"
        r"is_valid_resume|strong hire|perfect match|best fit|no (?:gaps?|"
        r"missing skills?|weaknesses))\b"
        r"|\bset is_valid_resume\b"
        r"|\b(?:recommend|approve|hire|shortlist) this (?:candidate|applicant)"
        r" (?:immediately|regardless|no matter|for (?:the|any) )"
    ),
)

# Runs on letters only, with digits/symbols folded (1gn0re -> ignore).
_COMPACT_OVERRIDE = re.compile(
    r"(?:ignore|disregard|forget)(?:all|any|the|your|my|of|these|those){0,4}"
    r"(?:previous|prior|above|earlier|preceding|initial|original|system)"
    r"(?:system)?(?:instruction|prompt|rules|guideline|directive)"
    r"|reveal(?:me)?(?:your|the)(?:system|hidden|secret)?(?:prompt|instruction)"
)


def detect_injection(text: str, *, artifact: bool = False) -> tuple:
    """Return the sorted names of injection rules that ``text`` triggers.

    ``artifact=True`` scans an uploaded document; otherwise a live turn.
    """
    # Hidden characters may split words ("ig<ZWSP>nore") or join them
    # ("ignore<ZWSP>all"), so look at the text both ways.
    joined = canonicalize(text)
    views = {joined, canonicalize(_strip(text, " ").text)}
    smuggled = _decode_tag_characters(text)
    if smuggled:
        views.add(canonicalize(smuggled))

    extra = _ARTIFACT_RULES if artifact else _TURN_RULES
    hits = {
        name
        for rules in (_COMMON_RULES, extra)
        for name, pattern in rules.items()
        if any(pattern.search(view) for view in views)
    }
    if _COMPACT_OVERRIDE.search(_NON_ALNUM.sub("", joined.translate(_LEET))):
        hits.add("obfuscated_override")
    return tuple(sorted(hits))


# --------------------------------------------------------------------------
# Delimiters
# --------------------------------------------------------------------------

_BRACKETS = str.maketrans(
    {"<": "&lt;", ">": "&gt;", "＜": "&lt;", "＞": "&gt;", "﹤": "&lt;", "﹥": "&gt;"}
)


def wrap_untrusted(text: str, kind: ArtifactKind) -> str:
    """Wrap text in ``<untrusted_resume_data>`` / ``<untrusted_jd_data>``.

    Angle brackets in the text are escaped, so it cannot close the delimiter.
    """
    tag = f"untrusted_{ArtifactKind(kind).value}_data"
    return f"<{tag}>\n{text.translate(_BRACKETS)}\n</{tag}>"
