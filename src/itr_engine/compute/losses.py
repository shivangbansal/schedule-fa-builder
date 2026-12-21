"""Capital-loss set-off for CYLA/BFLA/CFL projections."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Tuple

from ..decimal_context import fixed_decimal_context

ZERO = Decimal("0")


@dataclass(frozen=True)
class CapitalLossResult:
    stcg_after_setoff: Decimal
    ltcg_after_setoff: Decimal
    current_stcl_used: Decimal
    current_ltcl_used: Decimal
    brought_stcl_used: Decimal
    brought_ltcl_used: Decimal
    carried_stcl: Decimal
    carried_ltcl: Decimal


@dataclass(frozen=True)
class GainBucket:
    bucket_id: str
    term: str
    rate_category: str
    timing: Tuple[Decimal, ...]

    def __post_init__(self) -> None:
        if not self.bucket_id or not self.rate_category:
            raise ValueError("Gain bucket identifiers are required")
        if self.term not in {"short", "long"}:
            raise ValueError("Gain bucket term must be short or long")
        if len(self.timing) != 5 or any(value < 0 for value in self.timing):
            raise ValueError("Gain bucket requires five non-negative timing values")

    @property
    def amount(self) -> Decimal:
        return sum(self.timing, ZERO)


@dataclass(frozen=True)
class GainBucketSetoff:
    bucket_id: str
    term: str
    rate_category: str
    amount_before_setoff: Decimal
    amount_after_setoff: Decimal
    timing_after_setoff: Tuple[Decimal, ...]


@dataclass(frozen=True)
class CapitalBucketLossResult:
    buckets: Tuple[GainBucketSetoff, ...]
    current_stcl_used: Decimal
    current_ltcl_used: Decimal
    brought_stcl_used: Decimal
    brought_ltcl_used: Decimal
    carried_stcl: Decimal
    carried_ltcl: Decimal


def _consume(amount: Decimal, loss: Decimal):
    used = min(max(amount, ZERO), max(loss, ZERO))
    return amount - used, loss - used, used


@fixed_decimal_context
def apply_capital_losses(
    stcg: Decimal,
    ltcg: Decimal,
    current_stcl: Decimal,
    current_ltcl: Decimal,
    brought_stcl: Decimal,
    brought_ltcl: Decimal,
) -> CapitalLossResult:
    if min(stcg, ltcg, current_stcl, current_ltcl, brought_stcl, brought_ltcl) < 0:
        raise ValueError("Capital gain/loss inputs must be non-negative magnitudes")

    stcg, current_stcl, used_current_stcl_st = _consume(stcg, current_stcl)
    ltcg, current_stcl, used_current_stcl_lt = _consume(ltcg, current_stcl)
    ltcg, current_ltcl, used_current_ltcl = _consume(ltcg, current_ltcl)

    stcg, brought_stcl, used_brought_stcl_st = _consume(stcg, brought_stcl)
    ltcg, brought_stcl, used_brought_stcl_lt = _consume(ltcg, brought_stcl)
    ltcg, brought_ltcl, used_brought_ltcl = _consume(ltcg, brought_ltcl)

    return CapitalLossResult(
        stcg_after_setoff=stcg,
        ltcg_after_setoff=ltcg,
        current_stcl_used=used_current_stcl_st + used_current_stcl_lt,
        current_ltcl_used=used_current_ltcl,
        brought_stcl_used=used_brought_stcl_st + used_brought_stcl_lt,
        brought_ltcl_used=used_brought_ltcl,
        carried_stcl=current_stcl + brought_stcl,
        carried_ltcl=current_ltcl + brought_ltcl,
    )


def _reduce_timing(values, amount: Decimal, policy: str) -> Decimal:
    indexes = (
        range(4, -1, -1)
        if policy == "latest-first"
        else range(5)
    )
    remaining = amount
    for index in indexes:
        used = min(values[index], remaining)
        values[index] -= used
        remaining -= used
        if remaining == 0:
            break
    return amount - remaining


@fixed_decimal_context
def apply_capital_loss_buckets(
    buckets: Tuple[GainBucket, ...],
    current_stcl: Decimal,
    current_ltcl: Decimal,
    brought_stcl: Decimal,
    brought_ltcl: Decimal,
    stcl_allocation_policy: str,
    timing_allocation_policy: str,
    bucket_allocation_order: Tuple[str, ...],
) -> CapitalBucketLossResult:
    if stcl_allocation_policy not in {"short-first", "long-first"}:
        raise ValueError("An explicit STCL allocation policy is required")
    if timing_allocation_policy not in {"earliest-first", "latest-first"}:
        raise ValueError("An explicit timing allocation policy is required")
    if min(current_stcl, current_ltcl, brought_stcl, brought_ltcl) < 0:
        raise ValueError("Loss amounts must be non-negative magnitudes")
    ids = [bucket.bucket_id for bucket in buckets]
    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate gain bucket_id")
    if set(bucket_allocation_order) != set(ids) or len(bucket_allocation_order) != len(ids):
        raise ValueError("Explicit bucket_allocation_order must cover every bucket once")
    order_rank = {
        bucket_id: index
        for index, bucket_id in enumerate(bucket_allocation_order)
    }

    state = {
        bucket.bucket_id: {
            "bucket": bucket,
            "timing": list(bucket.timing),
        }
        for bucket in buckets
    }
    preferred_term = (
        "short" if stcl_allocation_policy == "short-first" else "long"
    )
    ordered = sorted(
        buckets,
        key=lambda bucket: (
            0 if bucket.term == preferred_term else 1,
            order_rank[bucket.bucket_id],
        ),
    )

    def consume(loss: Decimal, eligible_terms):
        remaining = loss
        for bucket in ordered:
            if bucket.term not in eligible_terms or remaining == 0:
                continue
            values = state[bucket.bucket_id]["timing"]
            used = _reduce_timing(
                values,
                min(sum(values, ZERO), remaining),
                timing_allocation_policy,
            )
            remaining -= used
        return loss - remaining, remaining

    current_st_used, current_stcl = consume(current_stcl, {"short", "long"})
    current_lt_used, current_ltcl = consume(current_ltcl, {"long"})
    brought_st_used, brought_stcl = consume(brought_stcl, {"short", "long"})
    brought_lt_used, brought_ltcl = consume(brought_ltcl, {"long"})

    results = tuple(
        GainBucketSetoff(
            bucket_id=bucket.bucket_id,
            term=bucket.term,
            rate_category=bucket.rate_category,
            amount_before_setoff=bucket.amount,
            amount_after_setoff=sum(
                state[bucket.bucket_id]["timing"],
                ZERO,
            ),
            timing_after_setoff=tuple(state[bucket.bucket_id]["timing"]),
        )
        for bucket in sorted(buckets, key=lambda item: item.bucket_id)
    )
    return CapitalBucketLossResult(
        buckets=results,
        current_stcl_used=current_st_used,
        current_ltcl_used=current_lt_used,
        brought_stcl_used=brought_st_used,
        brought_ltcl_used=brought_lt_used,
        carried_stcl=current_stcl + brought_stcl,
        carried_ltcl=current_ltcl + brought_ltcl,
    )
