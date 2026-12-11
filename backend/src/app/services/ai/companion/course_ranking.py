import logging

from openai import APIError
from pydantic import ValidationError

from .schemas import CourseExternalEvidence, CourseExternalEvidenceResult, CourseRankedSelection

logger = logging.getLogger(__name__)


def supported_course_rationale(assessment, source: str, evidence: str) -> bool:
    excerpt = " ".join((assessment.excerpt or "").split())
    return (
        assessment.source == source and assessment.score > 0
        and len(excerpt) >= 16 and excerpt in " ".join(evidence.split())
    )


async def rank_course_products(client, selection: CourseRankedSelection, data: dict, *, trace: dict) -> tuple[dict, dict[int, CourseExternalEvidence]]:
    allowed = set(selection.catalog_plan.product_ids)
    candidates = {row["id"]: row for row in data["catalog"] if row["id"] in allowed}
    def from_catalog(result: CourseRankedSelection) -> dict:
        return {
            item.product_id: item for item in result.rationales
            if item.product_id in candidates and supported_course_rationale(
                item, "catalog", candidates[item.product_id]["description"],
            )
        }

    ranked = from_catalog(selection)
    attempted = any(item.score > 0 and item.excerpt for item in selection.rationales)
    if not ranked and attempted and candidates:
        # A model can paraphrase every quote. Retry the shortlist once against
        # the catalog before treating it as missing evidence.
        try:
            corrected = CourseRankedSelection.model_validate(await client.review_course_questionnaire(
                {**data, "catalog": list(candidates.values()), "require_verbatim_evidence": True},
                CourseRankedSelection.model_json_schema(), **trace,
            ))
            ranked = from_catalog(corrected)
        except (APIError, TimeoutError, ValidationError, ValueError):
            logger.warning("Course catalog evidence retry unavailable")
    missing = [row for product_id, row in candidates.items() if product_id not in ranked]
    if not missing:
        return ranked, {}
    try:
        found = CourseExternalEvidenceResult.model_validate(await client.lookup_course_product_evidence(
            missing, CourseExternalEvidenceResult.model_json_schema(),
        ))
        missing_ids = {row["id"] for row in missing}
        sources = {}
        for item in sorted(found.evidence, key=lambda source: source.source != "vector"):
            if item.product_id in missing_ids:
                sources.setdefault(item.product_id, item)
        if not sources:
            return ranked, {}
        followup = CourseRankedSelection.model_validate(await client.review_course_questionnaire(
            {**data, "catalog": [row for row in missing if row["id"] in sources],
             "supplemental_sources": [item.model_dump(mode="json") for item in sources.values()]},
            CourseRankedSelection.model_json_schema(), **trace,
        ))
    except (APIError, TimeoutError, ValidationError, ValueError):
        logger.warning("Course source lookup unavailable; using catalog evidence")
        return ranked, {}

    for item in followup.rationales:
        source = sources.get(item.product_id)
        if source and supported_course_rationale(item, source.source, source.text):
            ranked[item.product_id] = item
    return ranked, sources
