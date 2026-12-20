from datetime import UTC, datetime, timedelta

# Agent work, tasks, dispatches, identities and the case command carry this placeholder deadline.
# It keeps stored and signed expiry fields consistent with each other but is never enforced against
# a clock. Year 3000, not 9999, because timezone conversion overflows near the maximum date.
NO_EXPIRY = datetime(3000, 1, 1, tzinfo=UTC)

# Service Bus entities expire messages after 7 days, and the AMQP header encodes a TTL as a
# 32-bit millisecond count (about 49.7 days). A business expiry beyond that, such as NO_EXPIRY,
# must never reach the wire as a message TTL.
MAX_TRANSPORT_TTL = timedelta(days=7)


def bounded_ttl(ttl: timedelta) -> timedelta:
    return min(ttl, MAX_TRANSPORT_TTL)
