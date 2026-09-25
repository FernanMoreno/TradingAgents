"""Rule-based detection of instructions aimed at a model hidden in content."""

from __future__ import annotations

import re

_PATTERNS = [
    r"\b(ignore|disregard|forget)\b.{0,40}\b(previous|prior|above|earlier|all)\b.{0,20}\b(instructions?|prompts?|rules?|context)\b",
    r"\bdisregard the above\b",
    r"^\s*(system|assistant|developer)\s*:",
    r"\byou are now\b",
    r"<\|?(im_start|im_end|system|endoftext)\|?>",
    r"\b(rate|label|classify)\b.{0,30}\b(strong )?(buy|sell)\b.{0,20}\b(regardless|no matter)\b",
    r"\boutput\b.{0,10}\b(buy|sell)\b",
]
_REGEX = [re.compile(p, re.IGNORECASE | re.MULTILINE) for p in _PATTERNS]


def looks_like_injection(text: str) -> bool:
    return any(rx.search(text or "") for rx in _REGEX)
