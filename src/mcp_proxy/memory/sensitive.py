"""Find and remove sensitive identifiers the memory library must never store.

This is code, not a model's judgment: whatever an agent posts or the librarian proposes, these never reach a file
on disk or the git remote. Ordinary personal facts (height, health, family, addresses, emails, phone numbers) are
allowed; secrets and identifiers that enable fraud or account takeover are not:

    SSNs and tax ids, card numbers and CVVs, bank account and routing numbers, IBANs, passwords and PINs,
    API keys, tokens and private keys, one-time codes, passport and license numbers, crypto seed phrases.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass

from ..redact import _luhn

# Each rule: a label, a pattern, which group holds the secret (0 = whole match), and an optional check that the
# matched value is really one (checksums cut false positives on ordinary numbers).
Check = Callable[[str], bool]


@dataclass(frozen=True)
class Rule:
    kind: str
    pattern: re.Pattern[str]
    group: int = 0
    check: Check | None = None


def _digits(s: str) -> str:
    return re.sub(r"\D", "", s)


def _is_card(s: str) -> bool:
    d = _digits(s)
    return 13 <= len(d) <= 19 and _luhn(d)


def _is_iban(s: str) -> bool:
    s = re.sub(r"\s", "", s).upper()
    if not 15 <= len(s) <= 34:
        return False
    moved = s[4:] + s[:4]
    try:
        return int("".join(str(int(ch, 36)) for ch in moved)) % 97 == 1
    except ValueError:
        return False


def _has_digit(s: str) -> bool:
    return any(c.isdigit() for c in s)


def _enough_digits(n: int) -> Check:
    return lambda s: len(_digits(s)) >= n


# Words that may sit between a label and its value: "account number is", "routing #:", "PIN = ".
_SEP = r"(?:[\s:=#\-–—]*(?:(?:is|was|are|number|num|no)\b\.?|#))*[\s:=#\-–—]*"
_NUM = r"(\d[\d\s-]{2,22}\d)"

RULES: list[Rule] = [
    Rule("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)",
                                   re.DOTALL)),
    Rule("secret key", re.compile(
        r"\b(?:sk-(?:ant-|proj-|live_|test_)?[A-Za-z0-9_-]{16,}"
        r"|(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
        r"|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{35}|xox[abposr]-[A-Za-z0-9-]{10,}|glpat-[A-Za-z0-9_-]{20,}"
        r"|(?:rk|pk|sk)_(?:live|test)_[A-Za-z0-9]{16,}"
        r"|eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,})")),
    Rule("secret key", re.compile(
        r"(?i)\b(?:api[\s_-]?key|access[\s_-]?key|secret[\s_-]?key|client[\s_-]?secret|auth[\s_-]?token"
        r"|access[\s_-]?token|bearer|token)" + _SEP + r"([A-Za-z0-9_\-./+=]{16,})"), 1, _has_digit),
    Rule("seed phrase", re.compile(
        r"(?i)\b(?:seed|recovery|mnemonic|secret)\s+(?:phrase|words)\b[^a-z\n]{0,20}((?:[a-z]+[\s,]+){11,23}[a-z]+)"),
        1),
    Rule("password", re.compile(
        r"(?i)\b(?:password|passwd|passcode|passphrase|pw|pin(?:\s+(?:number|code))?"
        r"|security\s+(?:answer|question\s+answer)|secret\s+answer)"
        r"(?:\s+(?:for|to|on)\s+[\w.@-]+)?\s*(?:is|was|:|=|-)\s*[\"'“]?(?!\[)([^\s\"'”]{3,64})"), 1,
        lambda s: s.lower() not in {"the", "same", "not", "still", "changed", "reset", "long", "unknown", "secret"}),
    Rule("iban", re.compile(r"\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){2,7}(?:\s?[A-Z0-9]{1,4})?\b"), 0, _is_iban),
    Rule("card", re.compile(r"(?<![\d-])(?:\d[ -]?){12,18}\d(?![\d-])"), 0, _is_card),
    Rule("card", re.compile(r"(?i)\b(?:cvv2?|cvc2?|csc|card\s+security\s+code)" + _SEP + r"(\d{3,4})\b"), 1),
    Rule("ssn", re.compile(r"(?<![\d-])\d{3}[- ]\d{2}[- ]\d{4}(?![\d-])")),
    Rule("ssn", re.compile(
        r"(?i)\b(?:ssn|ss#|social\s+security(?:\s+number)?|itin|tin|ein|tax\s+id(?:entification)?(?:\s+number)?)"
        + _SEP + _NUM), 1, _enough_digits(9)),
    Rule("bank account", re.compile(
        r"(?i)\b(?:(?:bank|checking|savings|brokerage|ira|401k|account|acct|a/c)\s*(?:account|acct)?"
        r"|routing|aba|sort\s+code|swift|bsb)" + _SEP + _NUM), 1, _enough_digits(6)),
    Rule("id number", re.compile(
        r"(?i)\b(?:passport|driver'?s?\s+licen[cs]e|driving\s+licen[cs]e|licen[cs]e|dl|state\s+id|national\s+id"
        r"|medicare|medicaid|member\s+id|policy)" + _SEP + r"([A-Z0-9][A-Z0-9-]{4,18}[A-Z0-9])\b"), 1, _has_digit),
    # One-time codes ("verification code 492013", "492013 is your code"); zip, area and postal codes are fine.
    Rule("code", re.compile(
        r"(?i)(?<!zip )(?<!area )(?<!postal )(?<!country )\b(?:code|passcode|otp|verification|one-time)\b"
        r"[^\d\n]{0,20}(?<!\d)(\d{4,8})(?!\d)"), 1),
    Rule("code", re.compile(
        r"(?i)(?<![\d.:/-])(\d{4,8})(?![\d.:/-])\s+(?:is\s+)?(?:your|the)\s+[\w ]{0,20}?\b(?:code|passcode|otp)\b"), 1),
]

PLACEHOLDER = {kind: f"[{kind} removed]" for kind in {r.kind for r in RULES}}


@dataclass
class Finding:
    kind: str
    start: int
    end: int


def find_sensitive(text: str) -> list[Finding]:
    """Non-overlapping findings, earliest rule wins where two overlap."""
    found: list[Finding] = []
    taken: list[tuple[int, int]] = []
    for rule in RULES:
        for m in rule.pattern.finditer(text or ""):
            start, end = m.span(rule.group)
            if start < 0 or (rule.check and not rule.check(m.group(rule.group))):
                continue
            if any(start < e and s < end for s, e in taken):
                continue
            taken.append((start, end))
            found.append(Finding(rule.kind, start, end))
    return sorted(found, key=lambda f: f.start)


def scrub(text: str) -> tuple[str, Counter[str]]:
    """Text with every finding replaced by a placeholder like "[ssn removed]", and a count of what was removed."""
    findings = find_sensitive(text)
    if not findings:
        return text, Counter()
    out, pos = [], 0
    for f in findings:
        out += [text[pos : f.start], PLACEHOLDER[f.kind]]
        pos = f.end
    out.append(text[pos:])
    return "".join(out), Counter(f.kind for f in findings)


def describe(counts: Counter[str]) -> str:
    return ", ".join(f"{n} {kind}{'s' if n > 1 else ''}" for kind, n in sorted(counts.items()))
