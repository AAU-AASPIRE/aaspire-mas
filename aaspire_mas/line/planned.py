"""The AAS line's product agent, planned (mas-review.md, section 8, step 1: the two lines merged): the planned line's
product agent (``aaspire_mas.baby.product.RecipeProduct``: quotes, bookings by priority, the travel on the table, its
shuttle) with its steps from its product's AAS (its Process AAS's process graph, its bill of processes or its
Production Sequence: ``tasks.graph_of``), each step asked of every resource agent, which decides from its module's
AAS. At its end it tells whoever ordered (``report_to``: the order's conversation) as the line's product agent does:
``inform`` with its steps when every one was carried out, else ``failure``.
"""
from __future__ import annotations

from aaspire_mas.baby.product import RecipeProduct, Settings
from aaspire_mas.protocols import bidding as i40

from .orders import FAILURE, FULFILLER, INFORM, ORDERING
from .tasks import graph_of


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
            {"modelType": "SubmodelElementCollection", "idShort": "Steps", "value": attempts}]}]

    async def ended(self, outcome: str) -> None:
        if self.report_to:
            orderer, conversation = self.report_to
            await self.send(i40.I40Message(INFORM if self.complete else FAILURE, self.address, orderer, conversation,
                                           self.record(), FULFILLER, protocol=ORDERING))
