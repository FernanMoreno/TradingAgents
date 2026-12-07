"""Trade Republic websocket frame and delta decoder."""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import unquote_plus


@dataclass(frozen=True)
class Frame:
    sub_id: str
    code: str
    body: str


def parse_frame(raw: str) -> Frame | None:
    space = raw.find(" ")
    if space <= 0:
        return None
    code = raw[space + 1 : space + 2]
    if code not in {"A", "D", "C", "E"}:
        return None
    return Frame(raw[:space], code, raw[space + 2 :].lstrip())


def apply_delta(previous: str, delta: str) -> str:
    """Rebuild a JSON frame from copy, skip, and URL-encoded insert operations."""
    result: list[str] = []
    offset = 0
    for operation in delta.split("\t"):
        if not operation:
            continue
        code, argument = operation[0], operation[1:]
        if code == "+":
            result.append(unquote_plus(argument))
        elif code == "=":
            count = int(argument)
            if count < 0 or offset + count > len(previous):
                raise ValueError("delta copy exceeds previous response")
            result.append(previous[offset : offset + count])
            offset += count
        elif code == "-":
            count = int(argument)
            if count < 0 or offset + count > len(previous):
                raise ValueError("delta skip exceeds previous response")
            offset += count
        else:
            raise ValueError(f"unknown delta operation {code!r}")
    return "".join(result)
