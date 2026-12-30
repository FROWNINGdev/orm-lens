"""Text helpers shared by the source readers."""

from __future__ import annotations

import re

_ANGLE_RE = re.compile(r"([<>])")


def strip_angle_groups(text: str) -> str:
    """Drop every balanced ``<...>`` group, however deep, in one pass.

    ``Map<String, List<Tag>>[]`` -> ``Map[]``. A ``<`` that is never closed
    and a ``>`` that closes nothing both stay.

    The readers used to peel one level per ``re.sub(r"<[^<>]*>", "", text)``
    until nothing changed, which rescans the whole string once per level: a
    type nested 64,000 deep in a 128 KB file took minutes. The result here is
    the same for every input, in time linear in its length.
    """
    if "<" not in text or ">" not in text:
        return text
    kept: list[str] = []
    opened: list[int] = []  # len(kept) at each "<" still waiting for its ">"
    for piece in _ANGLE_RE.split(text):
        if piece == "<":
            opened.append(len(kept))
            kept.append(piece)
        elif piece == ">" and opened:
            del kept[opened.pop():]
        elif piece:
            kept.append(piece)
    return "".join(kept)
