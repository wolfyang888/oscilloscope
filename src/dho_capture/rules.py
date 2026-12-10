"""Serial-log rule engine (plan.md §11.3, doc/plan2.md step 15.1).

Five match types are supported: contains, regex, equals, startswith,
threshold.  Regexes are precompiled once in the constructor and cooldown is
measured on the monotonic clock so NTP steps cannot suppress or duplicate a
capture.
"""

from __future__ import annotations

import operator
import re
from dataclasses import dataclass, field
from typing import Any, Callable

from .clock import Clock, mono_ns
from .models import SerialRule


@dataclass
class RuleHit:
    rule: str
    action: str
    params: dict[str, Any] = field(default_factory=dict)
    groups: tuple[str, ...] = ()


_OPS = {
    ">": operator.gt,
    ">=": operator.ge,
    "<": operator.lt,
    "<=": operator.le,
    "==": operator.eq,
    "=": operator.eq,
    "!=": operator.ne,
}


def is_case_sensitive(rule: SerialRule) -> bool:
    """Resolve the case flag, allowing ``params.case_sensitive`` as an alias.

    The Web UI sends a top-level ``case_sensitive``; TOML rules may instead put
    it inside ``[serial.rules.params]``.  Explicit ``False`` wins.
    """
    top = getattr(rule, "case_sensitive", True)
    nested = (rule.params or {}).get("case_sensitive")
    if nested is not None:
        return bool(nested)
    return bool(top)


class RuleEngine:
    """Evaluate serial rules in declaration order with per-rule cooldown."""

    @staticmethod
    def compile_patterns(rules: list[SerialRule]) -> list[re.Pattern[str] | None]:
        """Compile regex/threshold patterns once, honouring the case flag.

        Public so runtime rule edits (Web UI) rebuild exactly the same way.
        """
        out: list[re.Pattern[str] | None] = []
        for rule in rules:
            if rule.match in ("regex", "threshold"):
                flags = 0 if is_case_sensitive(rule) else re.IGNORECASE
                try:
                    out.append(re.compile(rule.pattern, flags))
                except re.error:
                    out.append(None)
            else:
                out.append(None)
        return out

    def __init__(self, rules: list[SerialRule], clock: Clock | None = None,
                 now: Callable[[], int] | None = None):
        self.rules = list(rules)
        self.clock = clock or Clock()
        self._now = now or mono_ns
        self._compiled = self.compile_patterns(self.rules)
        self._last_hit_ns: dict[str, int] = {}

    def evaluate(self, text: str, *, at_ns: int | None = None) -> list[RuleHit]:
        """Return all hits for a line; update cooldown stamps on a hit."""
        now = self._now() if at_ns is None else at_ns
        hits: list[RuleHit] = []
        for rule, compiled in zip(self.rules, self._compiled):
            if not rule.enabled:
                continue
            last = self._last_hit_ns.get(rule.name)
            if last is not None and now - last < int(rule.cooldown_ms) * 1_000_000:
                continue
            groups: tuple[str, ...] = ()
            matched = False
            cs = is_case_sensitive(rule)
            fold = (lambda s: s) if cs else (lambda s: s.lower())
            text_cmp, pat_cmp = fold(text), fold(rule.pattern)
            if rule.match == "contains":
                matched = any(k and k in text_cmp for k in pat_cmp.split("|"))
            elif rule.match == "equals":
                matched = text_cmp == pat_cmp
            elif rule.match == "startswith":
                matched = text_cmp.startswith(pat_cmp)
            elif rule.match == "regex" and compiled is not None:
                m = compiled.search(text)  # IGNORECASE baked into the compiled pattern
                matched = m is not None
                if m is not None:
                    groups = tuple(m.groups())
            elif rule.match == "threshold" and compiled is not None:
                m = compiled.search(text)
                if m is not None and m.groups():
                    try:
                        value = float(m.group(1))
                        op = _OPS.get(str(rule.params.get("op", ">")), operator.gt)
                        matched = bool(op(value, float(rule.params.get("value", 0))))
                    except (TypeError, ValueError):
                        matched = False
            if matched:
                hits.append(RuleHit(rule.name, rule.action, dict(rule.params), groups))
                self._last_hit_ns[rule.name] = now
        return hits

    def reset_cooldowns(self) -> None:
        self._last_hit_ns.clear()
