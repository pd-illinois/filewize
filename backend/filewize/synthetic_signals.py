"""Synthetic taxpayer behaviour signals for the Fraud Scoring tools.

Everything here is simulated. Personas drive a deterministic generator; the persona itself is
never part of a snapshot, so an agent cannot read the evaluation label. A missing, outdated or
incomplete profile raises SignalsUnavailable and the caller must hand the case to an examiner.
"""

import hashlib
import json
import random
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, UUID, uuid5

from filewize.fraud_scoring import validate_feature_vector

DATASET_VERSION = "synthetic-signals-v1"
PERSONAS = (
    "established_clean",
    "new_filer",
    "legit_moved",
    "legit_shared_device",
    "legit_prior_verification_failure",
    "suspicious_takeover",
)
_PERSONA_WEIGHTS = (40, 15, 15, 10, 5, 15)
_RECENT_CHANGE_DAYS = 90
_SHARED_DEVICE_DAYS = 30


class SignalsUnavailable(Exception):
    """Safe, non-sensitive reason code; the case must go to an examiner."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class HistoryEvent:
    event_id: UUID
    event_type: str
    occurred_at: datetime
    refund_cents: int | None = None


@dataclass(frozen=True)
class DeviceSighting:
    sighting_id: UUID
    taxpayer_id: UUID
    device_ref: str
    device_type: str
    first_seen_at: datetime
    last_seen_at: datetime
    reputation_score: float | None


@dataclass(frozen=True)
class ProfileRecords:
    seed: int
    events: list[HistoryEvent] = field(default_factory=list)
    sightings: list[DeviceSighting] = field(default_factory=list)


@dataclass(frozen=True)
class SignalSnapshot:
    taxpayer_id: UUID
    as_of: datetime
    dataset_version: str
    filing: dict
    device: dict
    history: dict


def default_persona(taxpayer_id: UUID) -> str:
    digest = hashlib.sha256(f"{taxpayer_id}:persona:{DATASET_VERSION}".encode()).digest()
    return random.Random(int.from_bytes(digest[:8], "big")).choices(
        PERSONAS, weights=_PERSONA_WEIGHTS, k=1
    )[0]


def generate_records(taxpayer_id: UUID, persona: str, anchor: datetime) -> ProfileRecords:
    """Deterministically build history and device records ending at `anchor`."""
    if persona not in PERSONAS:
        raise ValueError("Unknown synthetic persona.")
    if anchor.tzinfo is None:
        raise ValueError("The anchor time must be timezone-aware.")
    seed = (
        int.from_bytes(
            hashlib.sha256(f"{taxpayer_id}:{persona}:{DATASET_VERSION}".encode()).digest()[:8],
            "big",
        )
        & 0x7FFFFFFFFFFFFFFF
    )
    rng = random.Random(seed)
    events: list[HistoryEvent] = []
    sightings: list[DeviceSighting] = []

    def event_id(kind: str) -> UUID:
        return uuid5(NAMESPACE_URL, f"filewize-signal:{taxpayer_id}:{len(events)}:{kind}")

    def add(kind: str, days_ago: float, refund_cents: int | None = None):
        events.append(
            HistoryEvent(event_id(kind), kind, anchor - timedelta(days=days_ago), refund_cents)
        )

    def filings(count: int, newest_days_ago: tuple[int, int] = (300, 420)):
        base = rng.randint(80_000, 450_000)
        age = rng.randint(*newest_days_ago)
        for _ in range(count):
            add("prior_filing", age, max(0, int(base * rng.uniform(0.85, 1.15))))
            age += rng.randint(330, 400)

    def device(age_days: tuple[int, int], reputation: tuple[int, int], peers: int = 0):
        device_ref = f"dev-{hashlib.sha256(f'{taxpayer_id}:device'.encode()).hexdigest()[:16]}"
        first_seen = anchor - timedelta(days=rng.randint(*age_days), hours=rng.randint(0, 23))
        score = round(rng.uniform(*reputation), 2)
        kind = rng.choices(("desktop", "mobile", "tablet"), weights=(5, 4, 1), k=1)[0]
        holders = [taxpayer_id] + [
            uuid5(NAMESPACE_URL, f"filewize-signal-peer:{taxpayer_id}:{index}")
            for index in range(peers)
        ]
        for index, holder in enumerate(holders):
            sightings.append(
                DeviceSighting(
                    uuid5(NAMESPACE_URL, f"filewize-sighting:{taxpayer_id}:{index}"),
                    holder,
                    device_ref,
                    kind,
                    first_seen if index == 0 else anchor - timedelta(days=rng.randint(31, 400)),
                    anchor - timedelta(days=0 if index == 0 else rng.randint(0, 25)),
                    score,
                )
            )

    if persona == "established_clean":
        filings(rng.randint(3, 10))
        device((400, 2500), (70, 98))
    elif persona == "new_filer":
        device((2, 20), (50, 90))
    elif persona == "legit_moved":
        filings(rng.randint(2, 6))
        add("refund_destination_change", rng.randint(20, 60))
        device((5, 25), (55, 85))
    elif persona == "legit_shared_device":
        filings(rng.randint(2, 8))
        device((200, 1500), (60, 90), peers=rng.randint(1, 3))
    elif persona == "legit_prior_verification_failure":
        filings(rng.randint(2, 6))
        add("identity_verification_failure", rng.randint(60, 300))
        device((300, 1800), (65, 95))
    else:
        filings(rng.randint(1, 5), (200, 400))
        for _ in range(rng.choice((0, 1, 2, 3))):
            add("prior_filing", rng.uniform(0.05, 0.9), rng.randint(150_000, 900_000))
        add("refund_destination_change", rng.randint(0, 10))
        add("identity_info_change", rng.randint(0, 15))
        if rng.random() < 0.5:
            add("identity_mismatch", rng.randint(0, 20))
        if rng.random() < 0.1:
            add("fraud_confirmed", rng.randint(100, 700))
        device((0, 10), (10, 80), peers=rng.randint(2, 6))
    return ProfileRecords(seed, events, sightings)


def seed_profiles(
    connection,
    taxpayer_ids: list[UUID],
    now: datetime,
    persona: str | None = None,
    refresh: bool = False,
) -> dict[str, int]:
    """Assign profiles up front. Existing profiles are kept unless `refresh` re-anchors them."""
    if now.tzinfo is None:
        raise ValueError("The seeding time must be timezone-aware.")
    created = kept = refreshed = 0
    for taxpayer_id in dict.fromkeys(taxpayer_ids):
        existing = connection.execute(
            "SELECT persona FROM synthetic_taxpayer_profiles WHERE taxpayer_id = %s",
            (taxpayer_id,),
        ).fetchone()
        if existing and not refresh:
            kept += 1
            continue
        chosen = persona or (existing["persona"] if existing else default_persona(taxpayer_id))
        records = generate_records(taxpayer_id, chosen, now)
        if existing:
            connection.execute(
                "DELETE FROM synthetic_taxpayer_profiles WHERE taxpayer_id = %s", (taxpayer_id,)
            )
        connection.execute(
            "INSERT INTO synthetic_taxpayer_profiles "
            "(taxpayer_id, persona, seed, dataset_version, anchor_at, assigned_at) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (taxpayer_id, chosen, records.seed, DATASET_VERSION, now, now),
        )
        for item in records.events:
            connection.execute(
                "INSERT INTO synthetic_history_events "
                "(event_id, taxpayer_id, event_type, occurred_at, refund_cents) "
                "VALUES (%s, %s, %s, %s, %s)",
                (item.event_id, taxpayer_id, item.event_type, item.occurred_at, item.refund_cents),
            )
        for item in records.sightings:
            connection.execute(
                "INSERT INTO synthetic_device_sightings (sighting_id, owner_taxpayer_id, "
                "taxpayer_id, device_ref, device_type, first_seen_at, last_seen_at, "
                "reputation_score) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    item.sighting_id,
                    taxpayer_id,
                    item.taxpayer_id,
                    item.device_ref,
                    item.device_type,
                    item.first_seen_at,
                    item.last_seen_at,
                    item.reputation_score,
                ),
            )
        if existing:
            refreshed += 1
        else:
            created += 1
    return {"created": created, "kept": kept, "refreshed": refreshed}


def read_snapshot(connection, taxpayer_id: UUID, as_of: datetime) -> SignalSnapshot:
    """Read signals using only records that existed at `as_of`. Fails closed."""
    if as_of.tzinfo is None:
        raise ValueError("as_of must be timezone-aware.")
    as_of = as_of.astimezone(UTC)
    profile = connection.execute(
        "SELECT dataset_version FROM synthetic_taxpayer_profiles WHERE taxpayer_id = %s",
        (taxpayer_id,),
    ).fetchone()
    if profile is None:
        raise SignalsUnavailable("profile_not_found")
    if profile["dataset_version"] != DATASET_VERSION:
        raise SignalsUnavailable("profile_version_mismatch")

    events = connection.execute(
        "SELECT event_type, occurred_at, refund_cents FROM synthetic_history_events "
        "WHERE taxpayer_id = %s AND occurred_at <= %s ORDER BY occurred_at DESC",
        (taxpayer_id, as_of),
    ).fetchall()
    current = connection.execute(
        "SELECT device_ref, device_type, first_seen_at, reputation_score "
        "FROM synthetic_device_sightings WHERE taxpayer_id = %s AND first_seen_at <= %s "
        "ORDER BY first_seen_at DESC LIMIT 1",
        (taxpayer_id, as_of),
    ).fetchone()
    if current is None:
        raise SignalsUnavailable("device_signals_missing")
    others = connection.execute(
        "SELECT count(DISTINCT taxpayer_id) AS total FROM synthetic_device_sightings "
        "WHERE device_ref = %s AND taxpayer_id <> %s AND first_seen_at <= %s "
        "AND last_seen_at >= %s",
        (
            current["device_ref"],
            taxpayer_id,
            as_of,
            as_of - timedelta(days=_SHARED_DEVICE_DAYS),
        ),
    ).fetchone()["total"]

    def recent(kind: str) -> bool:
        cutoff = as_of - timedelta(days=_RECENT_CHANGE_DAYS)
        return any(row["event_type"] == kind and row["occurred_at"] >= cutoff for row in events)

    prior = [row for row in events if row["event_type"] == "prior_filing"]
    refunds = [row["refund_cents"] for row in prior if row["refund_cents"] > 0]
    consistency_missing = len(refunds) < 2
    consistency = 0.0 if consistency_missing else min(refunds[:2]) / max(refunds[:2])
    age_days = round((as_of - current["first_seen_at"]).total_seconds() / 86400, 2)
    reputation = current["reputation_score"]
    mismatch = recent("identity_mismatch")

    return SignalSnapshot(
        taxpayer_id=taxpayer_id,
        as_of=as_of,
        dataset_version=DATASET_VERSION,
        filing={
            "historical_filing_count": len(prior),
            "has_prior_filing": bool(prior),
            "prior_filings_24h": sum(
                1 for row in prior if row["occurred_at"] >= as_of - timedelta(hours=24)
            ),
            "days_since_previous_filing": (
                float((as_of - prior[0]["occurred_at"]).days) if prior else 0.0
            ),
            "has_prior_refund": bool(refunds),
            "last_refund_cents": refunds[0] if refunds else 0,
            "refund_destination_changed": recent("refund_destination_change"),
            "prior_year_filing_consistency": consistency,
            "prior_year_filing_consistency_missing": consistency_missing,
            "filing_channel": "online",
        },
        device={
            "device_first_seen_days": age_days,
            "is_new_device": age_days <= 30,
            "device_reputation_score": float(reputation) if reputation is not None else 0.0,
            "device_reputation_score_missing": reputation is None,
            "prior_device_other_taxpayer_count_30d": int(others),
            "device_used_by_multiple_taxpayer_profiles": others > 0,
            "device_type": current["device_type"],
            "telemetry_complete": reputation is not None,
        },
        history={
            "identity_mismatch_flag": mismatch,
            "historical_filing_match": bool(prior) and not mismatch,
            "identity_information_changed": recent("identity_info_change"),
            "prior_identity_verification_failure": any(
                row["event_type"] == "identity_verification_failure" for row in events
            ),
            "prior_fraud_confirmed": any(row["event_type"] == "fraud_confirmed" for row in events),
        },
    )


def signal_evidence_text(snapshot: SignalSnapshot, group: str) -> str:
    """Canonical, label-free text for one signal group, as shown to the Fraud agent."""
    if group not in ("filing", "device", "history"):
        raise ValueError("Unknown signal group.")
    values = dict(getattr(snapshot, group))
    if group == "device":
        values["device_first_seen_days"] = int(values["device_first_seen_days"])
    return json.dumps(
        {
            "dataset_version": snapshot.dataset_version,
            "signal_group": group,
            "signals": values,
            "synthetic": True,
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def feature_vector(
    snapshot: SignalSnapshot, *, tax_year: int, income_cents: int, refund_cents: int
) -> dict:
    """Combine signals and claim amounts into a validated `tax-fraud-features-v1` vector."""
    if income_cents <= 0 or refund_cents < 0:
        raise SignalsUnavailable("claim_amounts_invalid")
    income, refund = income_cents / 100, refund_cents / 100
    filing, device, history = snapshot.filing, snapshot.device, snapshot.history
    last = filing["last_refund_cents"]
    features = {
        "tax_year": tax_year,
        "reported_income": income,
        "refund_requested": refund,
        "refund_to_income_ratio": refund / income,
        "refund_change_percentage": (refund_cents - last) / last * 100 if last else 0.0,
        "has_prior_refund": filing["has_prior_refund"],
        "refund_destination_changed": filing["refund_destination_changed"],
        "prior_filings_24h": filing["prior_filings_24h"],
        "days_since_previous_filing": filing["days_since_previous_filing"],
        "has_prior_filing": filing["has_prior_filing"],
        "historical_filing_count": filing["historical_filing_count"],
        "device_first_seen_days": device["device_first_seen_days"],
        "is_new_device": device["is_new_device"],
        "device_reputation_score": device["device_reputation_score"],
        "device_reputation_score_missing": device["device_reputation_score_missing"],
        "prior_device_other_taxpayer_count_30d": device["prior_device_other_taxpayer_count_30d"],
        "device_used_by_multiple_taxpayer_profiles": device[
            "device_used_by_multiple_taxpayer_profiles"
        ],
        "telemetry_complete": device["telemetry_complete"],
        "identity_mismatch_flag": history["identity_mismatch_flag"],
        "historical_filing_match": history["historical_filing_match"],
        "identity_information_changed": history["identity_information_changed"],
        "prior_identity_verification_failure": history["prior_identity_verification_failure"],
        "prior_fraud_confirmed": history["prior_fraud_confirmed"],
        "prior_year_filing_consistency": filing["prior_year_filing_consistency"],
        "prior_year_filing_consistency_missing": filing["prior_year_filing_consistency_missing"],
    }
    features.update(
        {
            f"filing_channel__{name}": int(name == filing["filing_channel"])
            for name in ("online", "preparer", "paper", "unknown")
        }
    )
    features.update(
        {
            f"device_type__{name}": int(name == device["device_type"])
            for name in ("desktop", "mobile", "tablet", "unknown")
        }
    )
    try:
        validate_feature_vector(features)
    except ValueError as exc:
        raise SignalsUnavailable("feature_vector_invalid") from exc
    return features
