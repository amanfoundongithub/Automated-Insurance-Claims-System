from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
import math
from typing import Any

from app.models import PolicyValidatedPayload

ZERO = Decimal("0")
ONE = Decimal("1")
FOUR_DP = Decimal("0.0001")
TWO_DP = Decimal("0.01")
DEFAULT_CREDIBILITY_K = Decimal("10")
DEFAULT_BENCHMARK_ANNUAL_FREQUENCY = Decimal("0.15")
MIN_RECORDS_FOR_EMPIRICAL_K = 5


@dataclass(frozen=True)
class RiskAssessment:
    score: int
    tier: str
    flags: list[str]
    requires_manual_review: bool
    credibility_z: Decimal
    glm_risk_probability: Decimal
    breakdown: dict[str, Decimal | int]


def _extract_money_amount(obj: object, *attr_names: str) -> Decimal:
    """Safely extracts a Decimal amount from either a Money-like object (.amount) or numeric field."""
    for name in attr_names:
        val = getattr(obj, name, None)
        if val is None:
            continue
        inner = getattr(val, "amount", val)
        if inner is not None:
            return Decimal(str(inner))
    return ZERO


def _extract_int(obj: object, *attr_names: str, default: int = 0) -> int:
    for name in attr_names:
        val = getattr(obj, name, None)
        if val is not None:
            try:
                return int(val)
            except (TypeError, ValueError):
                continue
    return default


def _extract_decimal(obj: object, *attr_names: str, default: Decimal) -> Decimal:
    for name in attr_names:
        val = getattr(obj, name, None)
        if val is not None:
            try:
                return Decimal(str(val))
            except Exception:
                continue
    return default


def _has_explicit_deductible(payload: PolicyValidatedPayload) -> bool:
    return (
        getattr(payload, "deductibleAmount", None) is not None
        or getattr(payload, "deductible_amount", None) is not None
    )


def _extract_datetime(obj: object, *attr_names: str) -> datetime | None:
    for name in attr_names:
        val = getattr(obj, name, None)
        if val is None:
            continue
        if isinstance(val, datetime):
            return val if val.tzinfo is not None else val.replace(tzinfo=timezone.utc)
        if isinstance(val, str):
            try:
                parsed = datetime.fromisoformat(val.replace("Z", "+00:00"))
                return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
            except ValueError:
                continue
    return None


def compute_lognormal_severity_z(
    claimed_amount: Decimal,
    historical_amounts: Sequence[Decimal | int | float | str] | None,
) -> Decimal | None:
    """
    Fits log-space mean and sample standard deviation on positive historical claim
    amounts (>= 3 records) and returns the log-normal Z-score for `claimed_amount`.
    """
    if claimed_amount <= ZERO or not historical_amounts or isinstance(historical_amounts, (str, bytes)):
        return None

    log_values: list[float] = []
    for raw in historical_amounts:
        if raw is None:
            continue
        try:
            amt = float(raw)
        except (TypeError, ValueError):
            continue
        if amt > 0.0:
            log_values.append(math.log(amt))

    if len(log_values) < 3:
        return None

    mean_ln = sum(log_values) / len(log_values)
    var_ln = sum((v - mean_ln) ** 2 for v in log_values) / (len(log_values) - 1)
    std_ln = math.sqrt(var_ln)
    if std_ln <= 1e-9:
        return None

    z_val = (math.log(float(claimed_amount)) - mean_ln) / std_ln
    return Decimal(str(z_val)).quantize(FOUR_DP, rounding=ROUND_HALF_UP)


def compute_glm_risk_probability(
    utilization_ratio: Decimal,
    missing_attachments: bool,
    credibility_frequency_ratio: Decimal,
    lognormal_z: Decimal | None,
    reporting_lag_days: int | None,
    early_loss: bool,
    low_deductible_cushion: bool,
) -> Decimal:
    """
    Continuous GLM logistic-link risk probability p = sigmoid(eta) in [0, 1],
    avoiding cliff-edge discontinuities between continuous features.
    """
    eta = -2.20
    eta += 2.10 * min(float(utilization_ratio), 1.5)
    if missing_attachments:
        eta += 0.95
    if credibility_frequency_ratio > ONE:
        eta += 0.55 * min(float(credibility_frequency_ratio - ONE), 3.0)
    if lognormal_z is not None and lognormal_z > ZERO:
        eta += 0.45 * min(float(lognormal_z), 3.5)
    if reporting_lag_days is not None and reporting_lag_days > 0:
        eta += 0.30 * min(reporting_lag_days / 30.0, 3.0)
    if early_loss:
        eta += 0.65
    if low_deductible_cushion:
        eta += 0.35

    prob = 1.0 / (1.0 + math.exp(-eta))
    return Decimal(str(prob)).quantize(FOUR_DP, rounding=ROUND_HALF_UP)


def estimate_credibility_k(
    grouped_amounts: Mapping[str, Sequence[Decimal | int | float | str]] | None,
    default_k: Decimal = DEFAULT_CREDIBILITY_K,
    min_records: int = MIN_RECORDS_FOR_EMPIRICAL_K,
    min_k: Decimal = ONE,
    max_k: Decimal = Decimal("100"),
) -> Decimal:
    """
    Estimates K = EPV / VHM from grouped historical claim amounts when total valid
    records >= `min_records` (default 5). Uses `default_k` when sample size is small
    or when within/between-group variance cannot be reliably estimated.
    """
    if not isinstance(grouped_amounts, Mapping):
        return default_k

    cleaned_groups: list[tuple[str, list[Decimal]]] = []
    total_records = 0

    for group_key, values in grouped_amounts.items():
        if not isinstance(values, Sequence) or isinstance(values, (str, bytes)):
            continue
        amounts: list[Decimal] = []
        for raw in values:
            if raw is None:
                continue
            try:
                amt = Decimal(str(raw))
            except Exception:
                continue
            if amt >= ZERO:
                amounts.append(amt)
        total_records += len(amounts)
        if len(amounts) >= 2:
            cleaned_groups.append((str(group_key), amounts))

    # Only compute empirical K when at least `min_records` (5) records exist across at least 2 groups
    if total_records < min_records or len(cleaned_groups) < 2:
        return default_k

    group_means: list[Decimal] = []
    group_counts: list[int] = []
    weighted_within_var_sum = ZERO
    total_dof = 0

    for _, amounts in cleaned_groups:
        n = len(amounts)
        mean = sum(amounts, ZERO) / Decimal(n)
        sq_diff = sum(((x - mean) ** 2 for x in amounts), ZERO)
        sample_var = sq_diff / Decimal(n - 1)

        group_means.append(mean)
        group_counts.append(n)
        weighted_within_var_sum += Decimal(n - 1) * sample_var
        total_dof += (n - 1)

    if total_dof <= 0:
        return default_k

    epv = weighted_within_var_sum / Decimal(total_dof)
    grand_mean = sum(group_means, ZERO) / Decimal(len(group_means))
    raw_between_var = sum(((m - grand_mean) ** 2 for m in group_means), ZERO) / Decimal(
        len(group_means) - 1
    )

    avg_group_n = sum((Decimal(c) for c in group_counts), ZERO) / Decimal(len(group_counts))
    sampling_noise = epv / avg_group_n if avg_group_n > ZERO else ZERO
    vhm = raw_between_var - sampling_noise

    if vhm <= Decimal("0.0001"):
        return default_k

    raw_k = epv / vhm
    clamped_k = min(max_k, max(min_k, raw_k))
    return clamped_k.quantize(FOUR_DP, rounding=ROUND_HALF_UP)


def _resolve_credibility_k(payload: PolicyValidatedPayload) -> Decimal:
    default_k = _extract_decimal(
        payload, "credibilityK", "credibility_k", default=DEFAULT_CREDIBILITY_K
    )
    if default_k <= ZERO:
        default_k = DEFAULT_CREDIBILITY_K

    grouped_history: Any = getattr(payload, "historicalAmountsByGroup", None)
    if grouped_history is None:
        grouped_history = getattr(payload, "historical_amounts_by_group", None)
    if grouped_history is None:
        grouped_history = getattr(payload, "claimHistoryByType", None)

    if grouped_history is not None:
        return estimate_credibility_k(grouped_history, default_k=default_k)

    return default_k


def evaluate_risk(payload: PolicyValidatedPayload) -> RiskAssessment:
    score = 15
    flags: list[str] = []

    base_points = 15
    utilization_points = 0
    attachment_points = 0
    experience_points = 0
    severity_points = 0
    timing_points = 0

    claimed = _extract_money_amount(payload, "claimedAmount", "claimed_amount")
    max_cov = _extract_money_amount(payload, "maxCoverageAmount", "max_coverage_amount")
    deductible = _extract_money_amount(payload, "deductibleAmount", "deductible_amount")
    baseline_claim = _extract_money_amount(
        payload, "baselineClaimAmount", "baseline_claim_amount", "averageClaimAmount", "average_claim_amount"
    )

    utilization_ratio = ZERO
    # 1. Coverage utilization (existing baseline)
    if max_cov > ZERO and claimed > ZERO:
        utilization_ratio = (claimed / max_cov).quantize(FOUR_DP, rounding=ROUND_HALF_UP)
        if utilization_ratio >= Decimal("0.85"):
            utilization_points = 30
            score += utilization_points
            flags.append("HIGH_COVERAGE_UTILIZATION")
        elif utilization_ratio >= Decimal("0.50"):
            utilization_points = 15
            score += utilization_points
            flags.append("MODERATE_COVERAGE_UTILIZATION")

    # 2. Attachment check (existing baseline)
    attachment_count = _extract_int(payload, "attachmentCount", "attachment_count", default=0)
    missing_attachments = attachment_count <= 0
    if missing_attachments:
        attachment_points = 20
        score += attachment_points
        flags.append("NO_SUPPORTING_ATTACHMENTS")

    # 3. Credibility-weighted prior claim experience: Z = n / (n + K)
    prior_claims = max(0, _extract_int(payload, "priorClaimCount", "prior_claim_count", default=0))
    prior_adverse = max(
        0,
        _extract_int(
            payload,
            "priorAdverseCount",
            "prior_adverse_count",
            "priorRejectedOrHighRiskCount",
            default=prior_claims,
        ),
    )
    credibility_k = _resolve_credibility_k(payload)

    incident_at = _extract_datetime(payload, "incidentOccurredAt", "incident_occurred_at")
    reported_at = _extract_datetime(payload, "reportedAt", "reported_at")
    effective_from = _extract_datetime(payload, "effectiveFrom", "effective_from")
    effective_to = _extract_datetime(payload, "effectiveTo", "effective_to")

    earned_exposure_years = _extract_decimal(
        payload, "earnedExposureYears", "earned_exposure_years", default=ZERO
    )
    if earned_exposure_years <= ZERO and effective_from is not None:
        ref_end = incident_at or reported_at or datetime.now(timezone.utc)
        elapsed_days = max(0, (ref_end - effective_from).days)
        if elapsed_days > 0:
            earned_exposure_years = (Decimal(elapsed_days) / Decimal("365.25")).quantize(
                FOUR_DP, rounding=ROUND_HALF_UP
            )

    benchmark_freq = _extract_decimal(
        payload,
        "benchmarkAnnualFrequency",
        "benchmark_annual_frequency",
        default=DEFAULT_BENCHMARK_ANNUAL_FREQUENCY,
    )
    if benchmark_freq <= ZERO:
        benchmark_freq = DEFAULT_BENCHMARK_ANNUAL_FREQUENCY

    n_dec = Decimal(prior_claims)
    credibility_frequency_ratio = ONE
    if n_dec > ZERO:
        credibility_z = (n_dec / (n_dec + credibility_k)).quantize(FOUR_DP, rounding=ROUND_HALF_UP)
        if earned_exposure_years > ZERO:
            # Exposure-normalized Poisson frequency with Bühlmann credibility
            obs_freq = n_dec / max(earned_exposure_years, Decimal("0.0833"))
            cred_freq = credibility_z * obs_freq + (ONE - credibility_z) * benchmark_freq
            credibility_frequency_ratio = (cred_freq / benchmark_freq).quantize(
                FOUR_DP, rounding=ROUND_HALF_UP
            )
            if credibility_frequency_ratio > ONE:
                excess = min(Decimal("25"), (credibility_frequency_ratio - ONE) * Decimal("10"))
                experience_points = int(excess.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        else:
            # Adverse rate in [0, 1] scaled into up to +25 credibility-weighted experience points
            adverse_rate = min(ONE, Decimal(min(prior_adverse, prior_claims)) / n_dec)
            raw_exp_points = Decimal("25") * adverse_rate
            scaled_exp = (credibility_z * raw_exp_points).quantize(TWO_DP, rounding=ROUND_HALF_UP)
            experience_points = int(scaled_exp.quantize(Decimal("1"), rounding=ROUND_HALF_UP))

        if experience_points > 0:
            score += experience_points
            flags.append("CREDIBILITY_PRIOR_CLAIM_EXPERIENCE")
    else:
        credibility_z = ZERO.quantize(FOUR_DP, rounding=ROUND_HALF_UP)

    # 4. Log-normal tail severity & deductible-cushion signals
    historical_amounts: Any = getattr(payload, "historicalClaimAmounts", None)
    if historical_amounts is None:
        historical_amounts = getattr(payload, "historical_claim_amounts", None)

    lognormal_z = compute_lognormal_severity_z(claimed, historical_amounts)
    if lognormal_z is not None:
        if lognormal_z >= Decimal("2.00"):
            severity_points += 15
            flags.append("LOGNORMAL_TAIL_OUTLIER")
        elif lognormal_z >= Decimal("1.28"):
            severity_points += 8
            flags.append("ELEVATED_LOGNORMAL_SEVERITY")
    elif claimed > ZERO and baseline_claim > ZERO:
        severity_ratio = (claimed / baseline_claim).quantize(FOUR_DP, rounding=ROUND_HALF_UP)
        if severity_ratio >= Decimal("2.00"):
            severity_points += 15
            flags.append("SEVERE_CLAIM_OUTLIER")
        elif severity_ratio >= Decimal("1.50"):
            severity_points += 8
            flags.append("ELEVATED_CLAIM_SEVERITY")

    # If a high-utilization claim has a very small deductible cushion (< 5% of claimed amount),
    # a larger share of the loss passes straight through to payout/reserve.
    low_deductible_cushion = False
    if claimed > ZERO and deductible >= ZERO and _has_explicit_deductible(payload):
        deductible_ratio = (deductible / claimed).quantize(FOUR_DP, rounding=ROUND_HALF_UP)
        if deductible_ratio < Decimal("0.05") and utilization_points > 0:
            low_deductible_cushion = True
            severity_points += 5
            flags.append("LOW_DEDUCTIBLE_CUSHION")

    # 5. Reporting lag & policy-tenure (anti-selection) timing signals
    reporting_lag_days: int | None = None
    if incident_at is not None and reported_at is not None:
        lag_days = (reported_at - incident_at).days
        if lag_days >= 0:
            reporting_lag_days = lag_days
            if lag_days >= 90:
                timing_points += 12
                flags.append("SEVERE_REPORTING_DELAY")
            elif lag_days >= 30:
                timing_points += 5
                flags.append("MODERATE_REPORTING_DELAY")

    early_loss = False
    if incident_at is not None and effective_from is not None:
        tenure_days = (incident_at - effective_from).days
        if 0 <= tenure_days < 30:
            early_loss = True
            timing_points += 10
            flags.append("EARLY_POLICY_LOSS")

    if incident_at is not None and effective_to is not None:
        days_to_expiry = (effective_to - incident_at).days
        if 0 <= days_to_expiry <= 14:
            timing_points += 6
            flags.append("NEAR_EXPIRY_LOSS")

    score += severity_points + timing_points
    clamped_score = max(0, min(100, score))

    if clamped_score >= 75:
        tier = "HIGH"
    elif clamped_score >= 40:
        tier = "MEDIUM"
    else:
        tier = "LOW"

    requires_manual_review = tier != "LOW"
    glm_prob = compute_glm_risk_probability(
        utilization_ratio=utilization_ratio,
        missing_attachments=missing_attachments,
        credibility_frequency_ratio=credibility_frequency_ratio,
        lognormal_z=lognormal_z,
        reporting_lag_days=reporting_lag_days,
        early_loss=early_loss,
        low_deductible_cushion=low_deductible_cushion,
    )

    breakdown: dict[str, Decimal | int] = {
        "base": base_points,
        "utilization": utilization_points,
        "attachments": attachment_points,
        "experience": experience_points,
        "severity": severity_points,
        "timing": timing_points,
        "credibility_k": credibility_k,
        "glm_risk_probability": glm_prob,
    }
    if lognormal_z is not None:
        breakdown["lognormal_severity_z"] = lognormal_z
    if reporting_lag_days is not None:
        breakdown["reporting_lag_days"] = reporting_lag_days
    if earned_exposure_years > ZERO:
        breakdown["earned_exposure_years"] = earned_exposure_years

    return RiskAssessment(
        score=clamped_score,
        tier=tier,
        flags=flags,
        requires_manual_review=requires_manual_review,
        credibility_z=credibility_z,
        glm_risk_probability=glm_prob,
        breakdown=breakdown,
    )


def compute_risk_score(payload: PolicyValidatedPayload) -> tuple[int, str, list[str], bool]:
    result = evaluate_risk(payload)
    return result.score, result.tier, result.flags, result.requires_manual_review