"""Being addressed (LIS-2, LIS-6): the wake name, the follow-up window, and
guards against the assistant's own voice (LIS-8).

`match_wake_name` is a port of TI One Voice's voice-mode matcher
(react/frontend/src/agent/nameMatcher.js), the same rules and thresholds:
an exact (accent-folded) token after at most three lead-in words, or a 1–3
word window at the start whose consonant skeleton clears the sensitivity
threshold AND whose spelling clears STRING_FLOOR. A meeting adds one case:
the name as the last words ("what do you think, Chatbot?").
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher

THRESHOLDS = {"high": 0.60, "balanced": 0.72, "low": 0.84}
STRING_FLOOR = 0.6
LEAD_INS = {"hey", "hi", "hello", "ok", "okay", "yo", "jarvis", "so", "um", "uh", "and"}

_KEEP = re.compile(r"[^\w\s'-]", re.UNICODE)
_SPACE = re.compile(r"\s+")


def normalize(text: str) -> str:
    s = unicodedata.normalize("NFD", str(text or ""))
    s = "".join(ch for ch in s if not unicodedata.combining(ch)).lower()
    s = _KEEP.sub(" ", s.replace("_", " "))
    return _SPACE.sub(" ", s).strip()


def tokens(text: str) -> list[str]:
    n = normalize(text)
    return n.split(" ") if n else []


def phonetic_key(text: str) -> str:
    out = []
    for word in tokens(text):
        letters = re.sub(r"[^a-z0-9]", "", word)
        if not letters:
            out.append(word)
            continue
        key = letters[0]
        for ch in letters[1:]:
            if ch in "aeiouy" or ch == key[-1]:
                continue
            key += ch
        out.append(key)
    return "".join(out)


def levenshtein(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        row = [i]
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            row.append(min(row[j - 1] + 1, prev[j] + 1, prev[j - 1] + cost))
        prev = row
    return prev[len(b)]


def similarity(a: str, b: str) -> float:
    if not a and not b:
        return 1.0
    m = max(len(a), len(b))
    return 1.0 - levenshtein(a, b) / m if m else 0.0


@dataclass
class WakeMatch:
    matched: bool
    score: float
    where: str = ""  # "start" | "end"
    words_from: int = 0  # token span of the name in `tokens(text)`
    words_to: int = 0


def _window_score(window: str, name_norm: str, name_key: str, threshold: float) -> float:
    phonetic = similarity(name_key, phonetic_key(window)) if name_key else similarity(name_norm, window)
    if phonetic < threshold or similarity(name_norm, window) < STRING_FLOOR:
        return 0.0
    return phonetic


def _vocative_tail(text: str, n_words: int) -> bool:
    """The last `n_words` are set off by a comma or a dash ("…, Chatbot?"):
    the name is said TO it, not about it ("I asked Chatbot")."""
    words = list(re.finditer(r"[\w'’-]+", text))
    if len(words) <= n_words:
        return False
    before = text[words[-n_words - 1].end() : words[-n_words].start()]
    return bool(re.search(r"[,;:—–]|\s-\s", before))


def match_wake_name(text: str, name: str, sensitivity: str = "balanced") -> WakeMatch:
    threshold = THRESHOLDS.get(sensitivity, THRESHOLDS["balanced"])
    words = tokens(text)
    name_tokens = tokens(name)
    if not words or not name_tokens:
        return WakeMatch(False, 0.0)
    name_norm = " ".join(name_tokens)
    name_key = phonetic_key(name_norm)
    k = len(name_tokens)

    # 1) exact, after up to three lead-ins
    for start in range(0, min(3, len(words) - k) + 1):
        if start > 0 and words[start - 1] not in LEAD_INS:
            break
        if " ".join(words[start : start + k]) == name_norm:
            return WakeMatch(True, 1.0, "start", start, start + k)
    # exact, as the last words, set off by a comma
    if len(words) > k and " ".join(words[-k:]) == name_norm and _vocative_tail(text, k):
        return WakeMatch(True, 1.0, "end", len(words) - k, len(words))

    # 2) fuzzy windows of 1–3 words at the start (lead-ins only before them)
    best = WakeMatch(False, 0.0)
    for start in range(len(words)):
        if start > 0 and not all(w in LEAD_INS for w in words[:start]):
            break
        for size in range(1, min(3, len(words) - start) + 1):
            s = _window_score(" ".join(words[start : start + size]), name_norm, name_key, threshold)
            if s > best.score:
                best = WakeMatch(True, s, "start", start, start + size)
    # …or the last 1–3 words
    if not best.matched and len(words) > 1:
        for size in range(1, min(3, len(words) - 1) + 1):
            if not _vocative_tail(text, size):
                continue
            s = _window_score(" ".join(words[-size:]), name_norm, name_key, threshold)
            if s > best.score:
                best = WakeMatch(True, s, "end", len(words) - size, len(words))
    return best if best.matched and best.score >= threshold else WakeMatch(False, best.score)


_WORD = re.compile(r"[\w'’-]+", re.UNICODE)


def strip_wake_name(text: str, m: WakeMatch) -> str:
    """The question without the name (original casing and punctuation)."""
    if not m.matched:
        return text.strip()
    spans = [mt.span() for mt in _WORD.finditer(text)]
    # tokens() and the word regex agree on word boundaries for ordinary text;
    # fall back to the normalised remainder when they do not.
    if len(spans) != len(tokens(text)):
        words = tokens(text)
        rest = words[m.words_to :] if m.where == "start" else words[: m.words_from]
        return " ".join(rest)
    if m.where == "start":
        cut = spans[m.words_to - 1][1] if m.words_to else 0
        out = text[cut:]
    else:
        cut = spans[m.words_from][0]
        out = text[:cut]
    if m.where == "start":
        return out.lstrip(" ,.;:!?-—–\t\n").strip()
    out = out.rstrip(" ,;:-—–\t\n").strip()
    return out + ("?" if text.rstrip().endswith("?") and not out.endswith("?") else "")


# ─── own voice (LIS-8) ────────────────────────────────────────────────────


def _lcs_share(a: list[str], b: list[str]) -> float:
    if not a or not b:
        return 0.0
    sm = SequenceMatcher(a=a, b=b, autojunk=False)
    same = sum(bl.size for bl in sm.get_matching_blocks())
    return same / len(a)


def is_echo(heard: str, spoken_recently: list[str]) -> bool:
    """A participant's microphone picked up the assistant's own voice.
    Same guard as voice mode: ≥ 6 words with ≥ 80 % of them in order in
    something it said, or ≥ 3 words whose spelling is ≥ 80 % the same."""
    h = tokens(heard)
    if not h:
        return False
    hn = " ".join(h)
    for said in spoken_recently:
        s = tokens(said)
        if not s:
            continue
        if len(h) >= 6 and _lcs_share(h, s) >= 0.8:
            return True
        if len(h) >= 3:
            sn = " ".join(s)
            if similarity(hn, sn) >= 0.8:
                return True
            # a part of a longer answer
            if len(hn) < len(sn):
                best = max(
                    (similarity(hn, " ".join(s[i : i + len(h)])) for i in range(0, max(1, len(s) - len(h) + 1))),
                    default=0.0,
                )
                if best >= 0.8:
                    return True
    return False
