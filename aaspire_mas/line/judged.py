"""What a unit's agent makes of its steps' results, for a product agent (``RecipeProduct``) of either line:

- **The fill** (``protocols.fill``): the weight the module reports is judged by what the product asks for. An underfilled unit
  keeps its step and asks for it again with only the missing volume, at any module that can dose it, at most
  ``Settings.top_ups`` times. It is filled and open, so its bookings go before the other units'.
- **Rejected**: it did not pass its inspection, or its fill is out of tolerance and cannot be put right (too much in it,
  still short after its top-ups, or no module doses so little). Its product's steps left are dropped and it goes to the
  resource that offers Rejecting, unless its process graph has a way of its own for it.
"""
from __future__ import annotations

from dataclasses import replace

from aaspire_mas import units
from aaspire_mas.protocols import fill as f
from aaspire_mas.protocols.quotes import BUSY, UNAVAILABLE

from .graph import passed
from .tasks import rejecting


class Judged:
    def weighed(self, task, results: dict) -> dict:
        """A fill's results with what the unit holds now and what its product makes of it."""
        asked = f.fill_of(self.asked.get(task.id, task).elements)
        try:
            weight = float(results[f.WEIGHT])
        except (KeyError, TypeError, ValueError):
            return results
        if asked is None:
            return results
        doses = self.doses.setdefault(task.id, [])
        doses.append(weight)
        holds = round(sum(doses), 6)
        again = {f.ADDED: weight, f.TOP_UP: len(doses) - 1} if len(doses) > 1 else {}
        return {**results, f.WEIGHT: holds, f.RESULT: asked.result(holds), **again}

    async def topped_up(self, task, done) -> bool:
        """An underfilled unit's step asked for again with what is missing: whether it is."""
        if done.results.get(f.RESULT) != f.UNDERFILLED or task.id not in self.doses:
            return False
        first, had, holds = self.asked.setdefault(task.id, task), len(self.doses[task.id]) - 1, done.results[f.WEIGHT]
        missing = f.fill_of(first.elements).missing(holds)
        again = replace(first, elements=f.asking(first.elements, missing))
        why = f"it holds {holds:g} g, {missing:g} mL short"
        if had >= self.settings.top_ups:
            why += f" after {had} top-ups" if had != 1 else " after a top-up"
        else:
            answers = await self.planner.quotes(again, self.clock.now(), self.priority)
            if any(q.doable or q.kind in (BUSY, UNAVAILABLE) for q in answers) or again.id in self.planner.silent:
                with self.correlated(step=task.id):
                    self.decide("top up", f"{missing:g} mL", alternatives=["top up", "Rejecting"],
                                criteria=f"underfilled: at most {self.settings.top_ups} top-ups, then rejected (D77 (7))", why=why,
                                attempt=had + 1)
                self.graph.tasks[task.id] = again
                return True
            why += ", and no module doses that: " + ("; ".join(sorted({f"{q.agent}: {'; '.join(q.reasons)}" for q in answers
                                                                       if q.reasons}))[:200] or "nobody offers it")
        self.out_of_tolerance(done, why)
        return False

    def not_topped_up(self, task, why: str):
        """Nobody does the top-up its step stands at: the step ends out of tolerance (a ``Done``, to be judged), or None where it
        is another step."""
        last = next((d for d in reversed(self.history) if d.step == task.id and d.outcome == "done"), None)
        if last is None or task.id not in self.asked or task.id in self.graph.done:
            return None
        self.out_of_tolerance(last, f"it holds {last.results[f.WEIGHT]:g} g and was not topped up: {why}"[:300])
        return last

    def out_of_tolerance(self, done, why: str) -> None:
        done.results = {**done.results, f.RESULT: f.OUT_OF_TOLERANCE}
        self.short = why

    async def judged(self, task, done) -> None:
        """A step done: whether the unit goes on."""
        if self.rejected:
            return
        if task.id in self.doses and done.results.get(f.RESULT) == f.OUT_OF_TOLERANCE:
            why = self.short or f"it holds {done.results[f.WEIGHT]:g} g, more than its product allows"
            await self.reject(task, f"filled out of tolerance at {done.resource}: {why}", "its fill cannot be put right")
        elif passed(done.results) is False:
            forced = str(done.results.get("Forced", "")).lower() == "true"
            await self.reject(task, f"{done.resource} did not pass it" + (" (made to fail, on demand)" if forced else ""),
                              "its inspection did not pass it", forced=forced)

    async def reject(self, task, why: str, criteria: str, forced: bool = False) -> None:
        self.rejected = why
        with self.correlated(step=task.id):
            units.record(self, units.DEVIATION, what="rejected", node=task.id, detail=why)
            own = [t.id for t in self.graph.ready() if t.skill in self.settings.rejects]     # its process graph's way
            self.decide("reject", own[0] if own else "Rejecting", alternatives=["go on", "Rejecting"],
                        criteria=f"{criteria}: out of the line by the reject bin", why=why, forced=forced)
        if not own:
            self.graph = rejecting(self.graph)
            await self.planner.release()                 # what it had booked for the steps it no longer takes
