"""Read-only retrieval and inspection tools used by the production agent."""
from dataclasses import dataclass, field

from comparisons import comparison_facts
from creative import inspect_creative
from data import visible_as_of


@dataclass
class CampaignTools:
    reader: object
    activity: list[dict] = field(default_factory=list)

    @property
    def dataset(self):
        return self.reader.dataset

    def load_case(self, request):
        evidence = self.reader.load_case(request)
        self.activity.append({"tool": "retrieve_case", "case_id": request.case_id,
            "brief_source_id": evidence.brief.source.source_id,
            "scope_ids": [s.scope_id for s in evidence.scopes],
            "visible_delivery_ids": [d.delivery_id for d in evidence.deliveries
                                     if visible_as_of(d, request.as_of).visible],
            "visible_primary_ids": [r.report_id for r in evidence.outcomes
                                    if visible_as_of(r, request.as_of).visible],
            "visible_secondary_ids": [r.report_id for r in evidence.secondary
                                      if visible_as_of(r, request.as_of).visible]})
        return evidence

    def inspect(self, evidence, ad, gateway, *, check=None):
        review = inspect_creative(evidence, ad, self.dataset, gateway, check=check)
        self.activity.append({"tool": "inspect_creative", "ad_id": ad.ad_id,
            "asset_sha256": review.asset_sha256,
            "observation_source_ids": [o.source_id for o in review.observations],
            "coverage_gaps": review.coverage_gaps})
        return review

    def compare(self, evidence, selected, metric_intent):
        facts = comparison_facts(evidence, selected, metric_intent)
        self.activity.append({"tool": "compute_comparisons",
            "comparison_ids": [c.comparison_id for c in facts],
            "states": [c.state for c in facts]})
        return facts
