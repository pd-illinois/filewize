from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from filewize.synthetic_signals import (
    DATASET_VERSION,
    PERSONAS,
    SignalsUnavailable,
    default_persona,
    feature_vector,
    generate_records,
    read_snapshot,
    seed_profiles,
)

ANCHOR = datetime(2026, 5, 1, 12, tzinfo=UTC)
CLAIM = {"tax_year": 2025, "income_cents": 6_500_000, "refund_cents": 240_000}


def taxpayer(number: int) -> UUID:
    return UUID(f"30000000-0000-4000-8000-{number:012d}")


@pytest.fixture
def connection(database):
    with database.transaction() as conn:
        conn.execute("TRUNCATE synthetic_taxpayer_profiles CASCADE")
        yield conn


def snapshot_for(conn, persona: str, number: int = 1, as_of: datetime = ANCHOR):
    seed_profiles(conn, [taxpayer(number)], ANCHOR, persona)
    return read_snapshot(conn, taxpayer(number), as_of)


def test_generator_is_deterministic_and_synthetic():
    first = generate_records(taxpayer(1), "suspicious_takeover", ANCHOR)
    assert first == generate_records(taxpayer(1), "suspicious_takeover", ANCHOR)
    assert first != generate_records(taxpayer(2), "suspicious_takeover", ANCHOR)
    assert all(item.device_ref.startswith("dev-") for item in first.sightings)
    assert default_persona(taxpayer(1)) == default_persona(taxpayer(1))


def test_generator_rejects_unknown_persona_and_naive_anchor():
    with pytest.raises(ValueError):
        generate_records(taxpayer(1), "unknown", ANCHOR)
    with pytest.raises(ValueError):
        generate_records(taxpayer(1), "new_filer", datetime(2026, 5, 1))


@pytest.mark.parametrize("persona", PERSONAS)
def test_every_persona_builds_a_valid_feature_vector(connection, persona):
    snapshot = snapshot_for(connection, persona)
    vector = feature_vector(snapshot, **CLAIM)
    assert vector["tax_year"] == 2025
    assert "persona" not in repr(snapshot)


def test_legitimate_unusual_personas_are_not_flagged_by_one_signal(connection):
    moved = snapshot_for(connection, "legit_moved", 1)
    shared = snapshot_for(connection, "legit_shared_device", 2)
    new_filer = snapshot_for(connection, "new_filer", 3)
    assert moved.device["is_new_device"] and moved.filing["refund_destination_changed"]
    assert not moved.device["device_used_by_multiple_taxpayer_profiles"]
    assert shared.device["device_used_by_multiple_taxpayer_profiles"]
    assert not shared.device["is_new_device"] and not shared.history["identity_mismatch_flag"]
    assert not new_filer.filing["has_prior_filing"]
    assert new_filer.filing["prior_year_filing_consistency_missing"]


def test_takeover_persona_combines_several_signals(connection):
    takeover = snapshot_for(connection, "suspicious_takeover")
    assert takeover.device["is_new_device"]
    assert takeover.device["device_used_by_multiple_taxpayer_profiles"]
    assert takeover.filing["refund_destination_changed"]
    assert takeover.history["identity_information_changed"]


def test_prior_verification_failure_is_history_not_fraud(connection):
    snapshot = snapshot_for(connection, "legit_prior_verification_failure")
    assert snapshot.history["prior_identity_verification_failure"]
    assert not snapshot.history["prior_fraud_confirmed"]


def test_reads_are_point_in_time(connection):
    seed_profiles(connection, [taxpayer(1)], ANCHOR, "established_clean")
    recent = read_snapshot(connection, taxpayer(1), ANCHOR)
    older = read_snapshot(connection, taxpayer(1), ANCHOR - timedelta(days=700))
    assert older.filing["historical_filing_count"] < recent.filing["historical_filing_count"]
    with pytest.raises(SignalsUnavailable) as raised:
        read_snapshot(connection, taxpayer(1), ANCHOR - timedelta(days=5000))
    assert raised.value.reason == "device_signals_missing"


def test_unprofiled_taxpayer_fails_closed(connection):
    with pytest.raises(SignalsUnavailable) as raised:
        read_snapshot(connection, taxpayer(9), ANCHOR)
    assert raised.value.reason == "profile_not_found"


def test_outdated_dataset_version_fails_closed(connection):
    seed_profiles(connection, [taxpayer(1)], ANCHOR, "new_filer")
    connection.execute("UPDATE synthetic_taxpayer_profiles SET dataset_version = 'old'")
    with pytest.raises(SignalsUnavailable) as raised:
        read_snapshot(connection, taxpayer(1), ANCHOR)
    assert raised.value.reason == "profile_version_mismatch"


def test_incomplete_telemetry_is_marked_and_still_valid(connection):
    seed_profiles(connection, [taxpayer(1)], ANCHOR, "new_filer")
    connection.execute("UPDATE synthetic_device_sightings SET reputation_score = NULL")
    snapshot = read_snapshot(connection, taxpayer(1), ANCHOR)
    assert not snapshot.device["telemetry_complete"]
    assert feature_vector(snapshot, **CLAIM)["device_reputation_score_missing"] is True


def test_invalid_claim_amounts_are_unavailable(connection):
    snapshot = snapshot_for(connection, "new_filer")
    with pytest.raises(SignalsUnavailable):
        feature_vector(snapshot, tax_year=2025, income_cents=0, refund_cents=1)
    with pytest.raises(SignalsUnavailable):
        feature_vector(snapshot, tax_year=2025, income_cents=1, refund_cents=-1)


def test_seeding_is_idempotent_and_refresh_keeps_persona(connection):
    ids = [taxpayer(1), taxpayer(1), taxpayer(2)]
    assert seed_profiles(connection, ids, ANCHOR) == {"created": 2, "kept": 0, "refreshed": 0}
    assert seed_profiles(connection, ids, ANCHOR) == {"created": 0, "kept": 2, "refreshed": 0}
    before = connection.execute(
        "SELECT persona FROM synthetic_taxpayer_profiles ORDER BY taxpayer_id"
    ).fetchall()
    later = ANCHOR + timedelta(days=40)
    assert seed_profiles(connection, ids, later, refresh=True)["refreshed"] == 2
    after = connection.execute(
        "SELECT persona, anchor_at FROM synthetic_taxpayer_profiles ORDER BY taxpayer_id"
    ).fetchall()
    assert [row["persona"] for row in before] == [row["persona"] for row in after]
    assert {row["anchor_at"] for row in after} == {later}
    assert (
        connection.execute(
            "SELECT count(*) AS n FROM synthetic_taxpayer_profiles WHERE dataset_version = %s",
            (DATASET_VERSION,),
        ).fetchone()["n"]
        == 2
    )
