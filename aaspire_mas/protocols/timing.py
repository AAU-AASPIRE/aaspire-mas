"""How long a resource's skills take: what their AAS expects (``ExpectedDuration``, an expression over a skill's
parameters, modgen.timing) corrected by what the resource measures (mas-review.md 4.3: measured, not constants;
the user, 17 Dec 2026: the model static in the AAS, the value the agent's).

Each run that ended well is measured: its seconds, and where the AAS expects a time for its values, the
measured over the expected (``ratio``), each a running mean (exponential, the first run taken as it is). A quote
then says the expected time times the ratio (a 2 mL fill expected 8.6 s that runs in 9.5 s makes a 4 mL fill
10.6 s × 1.1); for a skill the AAS gives no time, the measured seconds; for one never run, the expected time.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass

ALPHA = 0.3                  # the weight of the newest run in the running means


@dataclass
class Measured:
    runs: int = 0
    seconds: float | None = None           # the running mean of the measured seconds
    ratio: float | None = None             # the running mean of measured / expected


class SkillTiming:
    def __init__(self, alpha: float = ALPHA):
        self.alpha = alpha
        self.skills: dict[str, Measured] = {}

    def seconds(self, skill: str, expected: float | None) -> float | None:
        """How long ``skill`` takes, by the expected time and the runs measured (None: nobody knows)."""
        found = self.skills.get(skill)
        if found is None or found.runs == 0:
            return expected
        if expected is not None:
            return expected * found.ratio if found.ratio is not None else expected
        return found.seconds

    def measured(self, skill: str, seconds: float, expected: float | None) -> None:
        """A run of ``skill`` that ended well took ``seconds``; its AAS expected ``expected`` for its values."""
        found = self.skills.setdefault(skill, Measured())
        weight = 1.0 if found.runs == 0 else self.alpha
        found.seconds = seconds if found.seconds is None else (1 - weight) * found.seconds + weight * seconds
        if expected:
            ratio = seconds / expected
            found.ratio = ratio if found.ratio is None else (1 - self.alpha) * found.ratio + self.alpha * ratio
        found.runs += 1

    def state(self) -> dict[str, dict]:
        """As the resource publishes it: by skill, the runs and the running means."""
        return {skill: {k: (round(v, 3) if isinstance(v, float) else v) for k, v in asdict(m).items()}
                for skill, m in self.skills.items()}
