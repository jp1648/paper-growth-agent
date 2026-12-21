"""Runtime claim-completion checks; not a semantic investment or frozen replay rubric."""

from datetime import date
from decimal import InvalidOperation
from typing import Literal

from pydantic import Field, field_validator, model_validator

from .models import Model, dec, dt


class ClaimEvidenceError(ValueError):
    """A registered citation is not original disclosure for structured claims."""


class ClaimCoverage(Model):
    status: Literal[
        "supported_conditional_treatment",
        "supported_not_applicable",
        "unread",
        "not_disclosed_in_inspected_sources",
        "unsupported_treatment",
    ]
    evidence_ids: list[str]
    as_of_date: str | None = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    treatment_or_gap: str = Field(min_length=1, max_length=2000)

    @field_validator("as_of_date")
    @classmethod
    def canonical_date(cls, value):
        if value is not None:
            date.fromisoformat(value)
        return value

    @field_validator("treatment_or_gap")
    @classmethod
    def nonblank_treatment(cls, value):
        if not value.strip():
            raise ValueError("Claim treatment or exact gap is required")
        return value


class ClaimsCoverage(Model):
    common_shares: ClaimCoverage
    preferred_or_convertible: ClaimCoverage
    legacy_awards: ClaimCoverage
    noncontrolling_interests: ClaimCoverage


class OpenItem(Model):
    """A risk to the value of one share, with the analyst's estimate of what it could cost."""

    issue: str = Field(min_length=1, max_length=600)
    claim: (
        Literal["common_shares", "preferred_or_convertible", "legacy_awards", "noncontrolling_interests"]
        | None
    ) = Field(description="The ownership claim this covers, or null.")
    stress_usd_per_share: str | None = Field(
        description="Your estimate of what a severe but realistic outcome would take from the value of one share, as a plain USD number. It is an estimate, not a proven maximum: compute it from disclosed quantities or a stress calculation. Use null only when you cannot put any figure on it; code then deducts a standard allowance."
    )
    basis: str = Field(min_length=1, max_length=600, description="How you arrived at that amount.")
    evidence_ids: list[str] = Field(min_length=1)

    @model_validator(mode="before")
    @classmethod
    def earlier_name(cls, value):
        # Reports saved before the rename called the same amount a worst case.
        if isinstance(value, dict) and "worst_case_usd_per_share" in value:
            value = dict(value)
            value.setdefault("stress_usd_per_share", value.pop("worst_case_usd_per_share"))
        return value

    @field_validator("stress_usd_per_share")
    @classmethod
    def nonnegative_amount(cls, value):
        try:
            valid = value is None or dec(value) >= 0
        except InvalidOperation:
            valid = False
        if not valid:
            raise ValueError("stress_usd_per_share must be a plain nonnegative number such as 3.50, or null")
        return value


def stress_amount(item):
    """The stated amount for one open item, under either name, or None when no figure was given."""
    value = item.get("stress_usd_per_share", item.get("worst_case_usd_per_share"))
    return None if value is None else dec(value)


def claim_gaps(valuation):
    review = valuation.get("normalization_review") or {}
    coverage = review.get("claims_coverage") if isinstance(review, dict) else None
    invalid = False
    if coverage is not None:
        try:
            coverage = ClaimsCoverage.model_validate(coverage).model_dump(mode="json")
        except ValueError:
            coverage, invalid = None, True
    return [
        {
            "claim": name,
            **(coverage or {}).get(
                name,
                {
                    "status": "invalid_coverage" if invalid else "legacy_unreviewed",
                    "evidence_ids": [],
                    "as_of_date": None,
                    "treatment_or_gap": "Coverage is malformed"
                    if invalid
                    else "Legacy report has no structured claim review",
                },
            ),
        }
        for name in ClaimsCoverage.model_fields
        if not (coverage or {}).get(name, {}).get("status", "").startswith("supported_")
    ]


def validate_claim_coverage(valuation, sources, cutoff):
    cutoff = dt(cutoff)
    review = valuation.get("normalization_review") or {}
    if not isinstance(review, dict):
        raise TypeError("Invalid normalization review")
    coverage = review.get("claims_coverage")
    if coverage is None:
        return  # Legacy evidence is unreviewed, never automatically closed.
    coverage = ClaimsCoverage.model_validate(coverage).model_dump(mode="json")
    for name, claim in coverage.items():
        refs = claim["evidence_ids"]
        if not set(refs).issubset(valuation.get("evidence_ids", [])) or not set(refs).issubset(sources):
            raise ValueError("Claim coverage must cite registered valuation evidence")
        if any(
            sources[ref].get("source") not in {"SEC EDGAR", "SEC EDGAR filing passage"}
            or sources[ref].get("original_source") is False
            or sources[ref].get("available") is False
            or not sources[ref].get("content")
            or (isinstance(sources[ref].get("content"), str) and not sources[ref]["content"].strip())
            for ref in refs
        ):
            raise ClaimEvidenceError("Claim coverage requires original SEC disclosure evidence")
        for ref in refs:
            for field in ("available_at", "published_at"):
                published = sources[ref].get(field)
                if published:
                    # SEC date-only disclosure metadata means midnight UTC, not end of day.
                    if isinstance(published, str) and len(published) == 10:
                        date.fromisoformat(published)
                        published += "T00:00:00+00:00"
                    if dt(published) > cutoff:
                        raise ValueError("Claim source was published or available after research cutoff")
        closed = claim["status"].startswith("supported_")
        if closed and not refs:
            raise ValueError("Supported claim coverage requires original evidence")
        if closed and name == "common_shares" and claim["as_of_date"] is None:
            raise ValueError("Supported common shares require a point date")
        if claim["as_of_date"] and date.fromisoformat(claim["as_of_date"]) > cutoff.date():
            raise ValueError("Claim coverage date exceeds research cutoff")
