from datetime import timedelta

from filewize.errors import CaseError


def require_current_assignment(connection, command, row, settings):
    if command.examiner_id != row["examiner_id"]:
        raise CaseError("assignment_changed")
    if settings.supervisor_project_id:
        transfer = connection.execute(
            "SELECT record_version FROM supervisor_assignments WHERE case_id=%s",
            (row["case_id"],),
        ).fetchone()
        if transfer and command.record_version < transfer["record_version"]:
            raise CaseError("assignment_changed")


def choose_examiner(connection, now, max_age_seconds):
    cursor = connection.execute(
        "SELECT position FROM examiner_assignment_cursor WHERE singleton FOR UPDATE"
    ).fetchone()
    members = connection.execute(
        "SELECT examiner_id FROM examiner_roster WHERE eligible "
        "AND verified_at <= %s AND verified_at > %s ORDER BY examiner_id",
        (now, now - timedelta(seconds=max_age_seconds)),
    ).fetchall()
    if not members:
        raise CaseError("examiner_assignment_not_configured", 503)
    chosen = members[cursor["position"] % len(members)]["examiner_id"]
    connection.execute("UPDATE examiner_assignment_cursor SET position=position+1 WHERE singleton")
    return chosen
