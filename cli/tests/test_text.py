"""``strip_angle_groups`` gives what the per-level regex loop gave, in one pass."""

from __future__ import annotations

import itertools
import re
import time

import pytest

from orm_lens._text import strip_angle_groups


def _per_level(text: str) -> str:
    """The loop the readers used before: one ``re.sub`` per level of nesting."""
    while True:
        stripped = re.sub(r"<[^<>]*>", "", text)
        if stripped == text:
            return text
        text = stripped


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("java.util.List<Order>[]", "java.util.List[]"),
        ("Map<String, List<Set<UUID>>>", "Map"),
        ("IdModel<A<X>, Partial<B<X>>>", "IdModel"),
        ("String...", "String..."),
        ("a<b", "a<b"),
        ("a>b<c>", "a>b"),
        ("a<b<c>", "a<b"),
        ("<>", ""),
        ("", ""),
    ],
    ids=["array", "nested", "siblings", "no-groups", "never-closed", "closes-nothing", "half-open", "empty-group", "empty"],
)
def test_strips_balanced_groups_only(text: str, expected: str) -> None:
    assert strip_angle_groups(text) == expected


def test_matches_the_per_level_loop_on_every_short_string() -> None:
    for length in range(9):
        for chars in itertools.product("<>a", repeat=length):
            text = "".join(chars)
            assert strip_angle_groups(text) == _per_level(text), text


def test_deep_nesting_takes_linear_time() -> None:
    # One pass per level took over half a minute at this depth; one pass in
    # all takes milliseconds, so the bound is loose on purpose.
    depth = 64_000
    text = "x<" + "<" * depth + ">" * depth + ">"
    started = time.perf_counter()
    assert strip_angle_groups(text) == "x"
    assert time.perf_counter() - started < 5
