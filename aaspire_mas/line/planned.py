"""The AAS line's product agent, planned (mas-review.md, section 8, step 1: the two lines merged): the planned line's
product agent (``aaspire_mas.baby.product.RecipeProduct``: quotes, bookings by priority, the travel on the table, its
shuttle) with its steps from its product's AAS (its Process AAS's process graph, its bill of processes or its
Production Sequence: ``tasks.graph_of``), each step asked of every resource agent, which decides from its module's
AAS. At its end it tells whoever ordered (``report_to``: the order's conversation) as the line's product agent does:
``inform`` with its steps when it came to its end, else ``failure``.

A unit that does not pass (a step's results say so, ``graph.passed``: the inspection's) is **rejected**: its
product's steps left are dropped and it goes to the resource that offers Rejecting (the rejecting module), not to
the Outfeed, unless its process graph has a way of its own for it. Its AAS says NOK, and why; it is at its end, so
its order goes on (a batch's yield, not a fault of the line). With nobody to take it, it ends as any unit a step of
which finds no resource: taken off at the Outfeed, NOK.
"""
from __future__ import annotations

from aaspire_mas import units
from aaspire_mas.baby.product import Done, RecipeProduct, Settings
from aaspire_mas.protocols import bidding as i40

from .graph import passed
from .orders import FAILURE, FULFILLER, INFORM, ORDERING
from .tasks import graph_of, rejecting


class PlannedProduct(RecipeProduct):
    protocols = RecipeProduct.protocols + ((ORDERING, FULFILLER),)

    def __init__(self, address: str, product: dict, settings: Settings | None = None, process: dict | None = None,
                 count: int | None = None, report_to: tuple[str, str] | None = None,
                 previous: "PlannedProduct | None" = None, runtime=None):
        super().__init__(address, [], settings, previous=previous, runtime=runtime,
                         graph=graph_of(product, process, count) if previous is None else None)
        self.product, self.report_to = product, report_to
        self.context.update(product=self.name)

    @property
    def name(self) -> str:
        return self.product["assetAdministrationShells"][0]["idShort"]

    @property
    def done(self) -> bool:
        return self.finished.is_set() and self.complete

    async def judged(self, task, done: Done) -> None:
        if self.rejected or passed(done.results) is not False:
            return
        forced = str(done.results.get("Forced", "")).lower() == "true"
        self.rejected = f"{done.resource} did not pass it" + (" (made to fail, on demand)" if forced else "")
        with self.correlated(step=task.id):
            units.record(self, units.DEVIATION, what="rejected", node=task.id, detail=self.rejected)
            own = [t.id for t in self.graph.ready() if t.skill in self.settings.rejects]     # its process graph's way
            self.decide("reject", own[0] if own else "Rejecting", alternatives=["go on", "Rejecting"],
                        criteria="its inspection did not pass it: out of the line by the reject bin", why=self.rejected,
                        forced=forced)
        if not own:
            self.graph = rejecting(self.graph)
            await self.planner.release()                 # what it had booked for the steps it no longer takes

    def record(self) -> list[dict]:
        """What was done, as interaction elements: the product, its agent, its unit, each attempt at a step."""
        def prop(name, value, kind="xs:string"):
            return {"modelType": "Property", "idShort": name, "valueType": kind, "value": str(value)}
        attempts = [{"modelType": "SubmodelElementCollection", "idShort": f"Step{i:02d}", "value": [
            prop("Name", d.step), prop("Outcome", d.outcome), prop("Resource", d.resource or ""),
            prop("Reconfigured", str(d.reconfigured).lower(), "xs:boolean"),
            prop("Seconds", round(max(d.end - d.start, 0.0), 2), "xs:double"), prop("Detail", d.detail),
            {"modelType": "SubmodelElementCollection", "idShort": "Results",
             "value": [prop(k, v) for k, v in d.results.items()]}]} for i, d in enumerate(self.history, 1)]
        return [{"modelType": "SubmodelElementCollection", "idShort": "Product", "value": [
            prop("Product", self.name), prop("Agent", self.address), prop("Unit", self.unit),
            prop("Verdict", units.NOK if self.rejected or not self.complete else units.OK),
            {"modelType": "SubmodelElementCollection", "idShort": "Steps", "value": attempts}]}]

    async def ended(self, outcome: str) -> None:
        if self.report_to:
            orderer, conversation = self.report_to
            await self.send(i40.I40Message(INFORM if self.complete else FAILURE, self.address, orderer, conversation,
                                           self.record(), FULFILLER, protocol=ORDERING))
