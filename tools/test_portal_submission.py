import base64
import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, Mock, patch

import portal_submission as target


class PortalSubmissionTests(unittest.TestCase):
    def test_windows_edge_signin_restores_automation_without_changing_other_browsers(self):
        for platform, channel in (
            ("win32", "msedge"),
            ("win32", "chrome"),
            ("win32", "chromium"),
            ("linux", "msedge"),
        ):
            with self.subTest(platform=platform, channel=channel), TemporaryDirectory() as output:
                api = Mock(sync_playwright=MagicMock())
                engine = api.sync_playwright.return_value.__enter__.return_value
                engine.chromium.launch.return_value.new_context.side_effect = target.CheckFailed(
                    "stop_before_navigation"
                )
                args = Mock(
                    attempt_id="11111111-1111-4111-8111-111111111111",
                    allow_human_verification=False,
                    browser_channel=channel,
                    storage_state=None,
                )
                with patch.dict(sys.modules, {"playwright": Mock(), "playwright.sync_api": api}), \
                        patch.object(target.sys, "platform", platform), \
                        patch.object(target, "OUTPUT", Path(output)), \
                        self.assertRaisesRegex(target.CheckFailed, "stop_before_navigation"):
                    target.submit(args, Mock(path=Path(output) / "evidence.jsonl"), {})
                engine.chromium.launch.assert_called_once_with(
                    headless=False,
                    channel=None if channel == "chromium" else channel,
                    args=["--enable-automation"]
                    if platform == "win32" and channel == "msedge"
                    else [],
                )

    def test_submit_needs_explicit_confirmation_and_attempt(self):
        with self.assertRaises(SystemExit):
            target.arguments(["--submit"])
        self.assertFalse(target.arguments([]).submit)

    def test_gate_blocks_early_duplicate_and_post_submission_effects(self):
        gate = target.SingleSubmission()
        self.assertFalse(gate.permit("POST", "/api/v1/cases"))
        self.assertFalse(gate.permit("POST", "/api/v1/cases/x/return-challenges"))
        self.assertFalse(gate.permit("DELETE", "/api/v1/documents/x"))
        gate.armed = True
        self.assertTrue(gate.permit("POST", "/api/v1/cases"))
        self.assertFalse(gate.permit("POST", "/api/v1/cases"))
        self.assertFalse(gate.permit("POST", "/api/v1/document-reviews"))
        self.assertTrue(gate.permit("GET", "/api/v1/cases/x"))

    def test_wrong_claimant_or_malformed_token_is_not_permitted(self):
        def token(oid):
            payload = (
                base64.urlsafe_b64encode(json.dumps({"oid": oid, "tid": target.TENANT}).encode())
                .decode()
                .rstrip("=")
            )
            return "Bearer header." + payload + ".signature"

        self.assertTrue(target.parse_token_subject(token(target.JOHN)))
        self.assertFalse(target.parse_token_subject(token(target.SHERLOCK)))
        self.assertFalse(target.parse_token_subject("not-a-token"))
        self.assertFalse(target.parse_token_subject("Bearer header.W10.signature"))

    def test_human_verification_is_new_case_only_and_once_per_action(self):
        case = "11111111-1111-4111-8111-111111111111"
        base = f"/api/v1/cases/{case}"
        gate = target.SingleSubmission(allow_human_verification=True)
        self.assertFalse(gate.permit("POST", base + "/face-liveness"))
        with self.assertRaises(target.CheckFailed):
            gate.bind_case(case)
        gate.armed = True
        self.assertTrue(gate.permit("POST", "/api/v1/cases"))
        gate.bind_case(case)
        for path in (
            base + "/face-liveness/consent",
            base + "/face-liveness",
            base + "/return-challenges",
            base + "/return-challenges/22222222-2222-4222-8222-222222222222/verification",
        ):
            self.assertTrue(gate.permit("POST", path))
            self.assertFalse(gate.permit("POST", path))
        self.assertFalse(gate.permit(
            "POST", base + "/return-challenges/33333333-3333-4333-8333-333333333333/verification"
        ))
        for path in (
            base.replace(case, target.JOHN) + "/face-liveness",
            base + "/release-hold",
            base + "/proofing",
            base + "/face-liveness/extra",
            base + "/return-challenges/invalid/verification",
            base + "/return-challenges/22222222-2222-4222-8222-222222222222/assisted",
            "/api/v1/cases",
        ):
            self.assertFalse(gate.permit("POST", path))
        self.assertFalse(gate.permit("PUT", base + "/face-liveness"))
        with self.assertRaises(target.CheckFailed):
            gate.bind_case(target.JOHN)

    def test_human_verification_remains_disabled_without_explicit_opt_in(self):
        gate = target.SingleSubmission()
        gate.armed = True
        self.assertTrue(gate.permit("POST", "/api/v1/cases"))
        gate.bind_case(target.JOHN)
        self.assertFalse(gate.permit("POST", f"/api/v1/cases/{target.JOHN}/face-liveness"))
        with self.assertRaises(SystemExit):
            target.arguments(["--allow-human-verification"])

    def test_logs_discard_arbitrary_sensitive_text(self):
        line = (
            "secret=never-copy authority_request_not_accepted code=stale_case_version body=private"
        )
        self.assertEqual(
            [m.group(0) for m in target.LOG_PATTERN.finditer(line)],
            ["authority_request_not_accepted code=stale_case_version"],
        )

    def test_missing_execution_is_not_counted_as_hosted_proof(self):
        rows = target.identities({}, {"FraudScoring": "expected"})
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(row["hosted_execution_proof"] == "unverified" for row in rows))
        self.assertTrue(all(row["executing_workloads"] == [] for row in rows))

    def test_fixed_version_does_not_accept_latest_or_split_traffic(self):
        def endpoint(version, traffic=100):
            return {
                "agent_endpoint": {
                    "version_selector": {
                        "version_selection_rules": [
                            {
                                "type": "FixedRatio",
                                "agent_version": version,
                                "traffic_percentage": traffic,
                            },
                        ]
                    }
                }
            }

        self.assertTrue(target.pinned_v37(endpoint("37")))
        self.assertFalse(target.pinned_v37(endpoint("@latest")))
        self.assertFalse(target.pinned_v37(endpoint("37", 90)))
        self.assertFalse(target.pinned_v37({}))

    def test_cli_log_stream_is_decoded_without_treating_it_as_single_json(self):
        self.assertEqual(
            target.decode_cli_json('{"Log":"a"}\n{"Log":"b"}'), [{"Log": "a"}, {"Log": "b"}]
        )
        with self.assertRaises(target.CheckFailed):
            target.decode_cli_json("not-json")

    def test_preflight_az_read_retries_once_and_logs_sanitized_diagnostics(self):
        failed = target.subprocess.CompletedProcess(
            ["az"], 1, "", "ERROR: (AuthorizationFailed) user=john@example.com token=secret"
        )
        succeeded = target.subprocess.CompletedProcess(["az"], 0, '{"ok": true}', "")
        log = Mock()
        with patch.object(target, "azure_command", return_value=["az"]), patch.object(
            target.subprocess, "run", side_effect=[failed, succeeded]
        ) as run:
            result = target.preflight_az(log, "claimant.graph_user", "rest", "--method", "GET")

        self.assertEqual(result, {"ok": True})
        self.assertEqual(run.call_count, 2)
        self.assertTrue(all(call.kwargs["timeout"] == target.PREFLIGHT_AZ_TIMEOUT_SECONDS
                            for call in run.call_args_list))
        diagnostics = [call for call in log.write.call_args_list if call.args[0] == "preflight_az_read"]
        self.assertEqual(len(diagnostics), 2)
        self.assertEqual(
            [(call.kwargs["attempt"], call.kwargs["outcome"], call.kwargs["exit_code"])
             for call in diagnostics],
            [(1, "retrying", 1), (2, "passed", 0)],
        )
        self.assertTrue(all(call.kwargs["read"] == "claimant.graph_user" for call in diagnostics))
        self.assertEqual(diagnostics[0].kwargs["stderr_class"], "AuthorizationFailed")
        serialized = json.dumps([call.kwargs for call in diagnostics])
        self.assertNotIn("john@example.com", serialized)
        self.assertNotIn("secret", serialized)

    def test_preflight_az_read_never_exceeds_one_retry(self):
        failed = target.subprocess.CompletedProcess(
            ["az"], 1, "", "ERROR: (Forbidden) subscription=private-id"
        )
        log = Mock()
        with patch.object(target, "azure_command", return_value=["az"]), patch.object(
            target.subprocess, "run", side_effect=[failed, failed, failed]
        ) as run:
            with self.assertRaisesRegex(target.CheckFailed, "azure_read_failed"):
                target.preflight_az(log, "dispatcher.revision_show", "containerapp", "revision")

        self.assertEqual(run.call_count, 2)
        diagnostics = [call for call in log.write.call_args_list if call.args[0] == "preflight_az_read"]
        self.assertEqual([call.kwargs["attempt"] for call in diagnostics], [1, 2])
        self.assertEqual([call.kwargs["outcome"] for call in diagnostics], ["retrying", "failed"])
        self.assertTrue(all(call.kwargs["stderr_class"] == "Forbidden" for call in diagnostics))
        self.assertNotIn("private-id", json.dumps([call.kwargs for call in diagnostics]))

    def test_non_preflight_az_read_has_no_retry_or_diagnostics(self):
        failed = target.subprocess.CompletedProcess(["az"], 1, "", "ERROR: (Forbidden)")
        with patch.object(target, "azure_command", return_value=["az"]), patch.object(
            target.subprocess, "run", return_value=failed
        ) as run:
            with self.assertRaisesRegex(target.CheckFailed, "azure_read_failed"):
                target.az("rest", "--method", "GET")

        run.assert_called_once()
        self.assertEqual(run.call_args.kwargs["timeout"], 120)
        with self.assertRaisesRegex(ValueError, "only enabled for preflight"):
            target.run_az_cli(("containerapp", "exec"), max_retries=1)

    def test_preflight_wrong_operator_stops_before_other_cloud_reads(self):
        class Log:
            def __init__(self):
                self.steps = []

            def write(self, step, status, **fields):
                self.steps.append((step, status))

        log = Log()
        with patch.object(
            target, "preflight_az", return_value={"user": {"name": target.JOHN_UPN}}
        ) as preflight_az:
            ok, _ = target.preflight(log)
        self.assertFalse(ok)
        self.assertEqual(preflight_az.call_count, 1)
        self.assertEqual(log.steps, [("admin_operator", "failed")])

    def test_execution_identity_remains_separate_from_expected_and_initiator(self):
        evidence = {"execution": [{"role": "FraudScoring", "workload_id": "observed"}]}
        row = target.identities(evidence, {"FraudScoring": "expected"})[0]
        self.assertEqual(row["configured_workload"], "expected")
        self.assertEqual(row["executing_workloads"], ["observed"])
        self.assertEqual(row["hosted_execution_proof"], "unverified")

    def test_auto_advance_waits_for_signature_and_never_chooses_consent(self):
        page = Mock()
        review, verify, final = Mock(), Mock(), Mock()
        page.get_by_role.side_effect = lambda _role, name, exact: {
            "Review PA-40 draft": review,
            "Verify your identity": verify,
            "File your claim": final,
        }[name]
        final.is_visible.side_effect = [False, False, True]
        review.is_visible.side_effect = [True, False]
        verify.is_visible.return_value = True
        signed, dob, review_continue = Mock(), Mock(), Mock()
        signed.is_visible.return_value = True
        dob.input_value.return_value = "2000-01-01"
        review.locator.side_effect = lambda selector: {
            "section.signature-panel.signed": signed,
            "input[type=date]": dob,
        }[selector]
        review.get_by_role.return_value = review_continue
        review_continue.is_enabled.return_value = True
        camera, unavailable, verify_continue = Mock(), Mock(), Mock()
        verify.get_by_role.side_effect = lambda role, **_: {
            "checkbox": camera,
            "button": verify_continue,
        }[role]
        verify.get_by_text.return_value = unavailable
        unavailable.is_visible.return_value = True
        verify_continue.is_enabled.return_value = True
        log = Mock()

        target.wait_for_taxpayer_review(page, log)

        review_continue.click.assert_called_once()
        verify_continue.click.assert_called_once()
        camera.is_checked.assert_not_called()
        camera.check.assert_not_called()
        log.write.assert_called_once()

    def test_auto_advance_does_not_sign_unsigned_draft(self):
        page = Mock()
        review, verify, final = Mock(), Mock(), Mock()
        page.get_by_role.side_effect = lambda _role, name, exact: {
            "Review PA-40 draft": review,
            "Verify your identity": verify,
            "File your claim": final,
        }[name]
        final.is_visible.side_effect = [False, True]
        review.is_visible.return_value = True
        signed = Mock()
        signed.is_visible.return_value = False
        review.locator.return_value = signed
        log = Mock()

        target.wait_for_taxpayer_review(page, log)

        review.get_by_role.assert_not_called()
        log.write.assert_not_called()

    def test_auto_advance_waits_for_explicit_camera_choice(self):
        page = Mock()
        review, verify, final = Mock(), Mock(), Mock()
        page.get_by_role.side_effect = lambda _role, name, exact: {
            "Review PA-40 draft": review,
            "Verify your identity": verify,
            "File your claim": final,
        }[name]
        final.is_visible.side_effect = [False, True]
        review.is_visible.return_value = False
        verify.is_visible.return_value = True
        camera, unavailable, button = Mock(), Mock(), Mock()
        verify.get_by_role.side_effect = lambda role, **_: {
            "checkbox": camera,
            "button": button,
        }[role]
        verify.get_by_text.return_value = unavailable
        unavailable.is_visible.return_value = False
        button.is_enabled.return_value = True
        camera.is_visible.return_value = True
        camera.is_checked.return_value = False
        camera.evaluate_all.return_value = False

        target.wait_for_taxpayer_review(page, Mock())

        button.click.assert_not_called()
        camera.check.assert_not_called()

    def test_required_camera_unavailable_stops_before_filing(self):
        page = Mock()
        review, verify, final = Mock(), Mock(), Mock()
        page.get_by_role.side_effect = lambda _role, name, exact: {
            "Review PA-40 draft": review,
            "Verify your identity": verify,
            "File your claim": final,
        }[name]
        final.is_visible.return_value = False
        review.is_visible.return_value = False
        verify.is_visible.return_value = True
        verify.get_by_text.return_value.is_visible.return_value = True
        with self.assertRaisesRegex(target.CheckFailed, "camera_unavailable_do_not_submit"):
            target.wait_for_taxpayer_review(page, Mock(), require_camera=True)
        verify.get_by_role.return_value.click.assert_not_called()

    def test_face_transition_does_not_auto_wait_for_disappearing_continue(self):
        page = Mock()
        review, verify, final, face, button = Mock(), Mock(), Mock(), Mock(), Mock()
        page.get_by_role.side_effect = lambda _role, name, exact: {
            "Review PA-40 draft": review,
            "Verify your identity": verify,
            "File your claim": final,
        }[name]
        page.locator.return_value = face
        final.is_visible.side_effect = [False, False, True]
        final.get_by_text.return_value.is_visible.return_value = True
        face.is_visible.side_effect = [False, True]
        review.is_visible.return_value = False
        verify.is_visible.return_value = True
        verify.get_by_text.return_value.is_visible.return_value = False
        verify.get_by_role.return_value = button
        button.is_enabled.side_effect = TimeoutError("Continue renamed Working then removed")
        button.evaluate_all.return_value = False

        # A human taking more than ten minutes is still inside the existing 30-minute wait.
        with patch.object(target.time, "monotonic", side_effect=[0, 0, 601, 602]):
            target.wait_for_taxpayer_review(page, Mock(), True, True)

        button.is_enabled.assert_not_called()
        button.click.assert_not_called()
        page.wait_for_timeout.assert_called()
        face.click.assert_not_called()

    def test_face_409_is_logged_without_raising_inside_response_listener(self):
        page = Mock()
        browser = Mock()
        browser.is_connected.side_effect = [True, False]
        page.is_closed.return_value = False
        log = Mock()
        failure = {}
        gate = target.SingleSubmission(allow_human_verification=True)
        response = Mock(
            url=target.PORTAL + "/api/v1/face-drafts/44444444-4444-4444-8444-444444444444/sessions",
            status=409,
            request=Mock(method="POST"),
        )
        # This runs inside the response event: it must record state and return normally.
        target.record_human_response(response, gate, log, failure)
        self.assertEqual(failure["code"], "human_verification_http_failure")
        log.write.assert_called_once_with(
            "human_verification", "failed", action="draft_face_start", http_status=409,
            initiator="taxpayer_ui_not_harness",
        )
        self.assertTrue(target.failure_blocks_request(failure, "POST", target.PORTAL + "/api/v1/cases"))
        self.assertTrue(target.failure_blocks_request(failure, "GET", target.PORTAL + "/api/v1/cases"))
        self.assertFalse(target.failure_blocks_request(failure, "GET", target.PORTAL + "/"))
        self.assertFalse(target.failure_blocks_request({}, "POST", target.PORTAL + "/api/v1/cases"))
        api = Mock(Error=RuntimeError)
        with patch.dict(sys.modules, {"playwright": Mock(), "playwright.sync_api": api}):
            with self.assertRaisesRegex(target.CheckFailed, "human_verification_http_failure"):
                target.stop_for_human_failure(
                    failure, lambda: target.wait_for_browser_cleanup(page, browser, log)
                )
        page.wait_for_timeout.assert_called_once_with(500)
        browser.close.assert_not_called()

    def test_submission_failure_logs_sanitized_call_site_and_elapsed_time(self):
        log = Mock()
        args = target.arguments([
            "--submit", "--confirm-one-sample-claim",
            "--attempt-id", "11111111-1111-4111-8111-111111111111",
        ])
        api = Mock(Error=RuntimeError)
        with patch.dict(sys.modules, {"playwright": Mock(), "playwright.sync_api": api}), \
                patch.object(target, "arguments", return_value=args), \
                patch.object(target, "Evidence", return_value=log), \
                patch.object(target, "preflight", return_value=(True, {})), \
                patch.object(target, "submit", side_effect=RuntimeError("token=never-log-this")), \
                patch.object(target.time, "monotonic", side_effect=[10, 35]):
            self.assertEqual(target.main([]), 1)

        failure = log.write.call_args.kwargs
        self.assertRegex(failure["call_site"], r"^main:\d+$")
        self.assertEqual(failure["elapsed_seconds"], 25)
        self.assertEqual(failure["code"], "RuntimeError")
        self.assertNotIn("never-log-this", json.dumps(failure))
        self.assertNotIn(str(target.ROOT), json.dumps(failure))

    def test_required_camera_detects_rapid_transition_by_reading_control(self):
        page = Mock()
        verify, final, camera, unavailable, back, advance, summary = (
            Mock(), Mock(), Mock(), Mock(), Mock(), Mock(), Mock()
        )
        final.is_visible.return_value = True
        final.get_by_role.return_value = back
        final.get_by_text.return_value = summary
        summary.is_visible.return_value = True
        camera.is_visible.return_value = True
        camera.is_checked.return_value = True
        unavailable.is_visible.return_value = False
        verify.get_by_text.return_value = unavailable
        verify.get_by_role.side_effect = lambda role, **_: {
            "checkbox": camera,
            "button": advance,
        }[role]
        page.get_by_role.side_effect = lambda _role, name, exact: {
            "Review PA-40 draft": Mock(),
            "Verify your identity": verify,
            "File your claim": final,
        }[name]

        target.wait_for_taxpayer_review(page, Mock(), require_camera=True)

        back.click.assert_called_once()
        advance.click.assert_called_once()
        camera.is_checked.assert_called()
        camera.check.assert_not_called()
        summary.is_visible.assert_called_once()

    def test_required_camera_cannot_be_bypassed_by_navigating_to_file(self):
        page = Mock()
        final, verify = Mock(), Mock()
        final.is_visible.return_value = True
        verify.get_by_text.return_value.is_visible.return_value = False
        camera = verify.get_by_role.return_value
        camera.is_visible.return_value = True
        camera.is_checked.return_value = False
        page.get_by_role.side_effect = lambda _role, name, exact: {
            "Review PA-40 draft": Mock(),
            "Verify your identity": verify,
            "File your claim": final,
        }[name]
        with patch.object(target.time, "monotonic", side_effect=[0, 0, 0, 6]), \
                self.assertRaisesRegex(target.CheckFailed, "camera_choice_not_observed_do_not_submit"):
            target.wait_for_taxpayer_review(page, Mock(), require_camera=True)
        camera.check.assert_not_called()

    def test_required_camera_rejects_missing_final_consent_summary(self):
        final = Mock()
        final.get_by_text.return_value.is_visible.return_value = False
        with self.assertRaisesRegex(target.CheckFailed, "camera_choice_not_observed_do_not_submit"):
            target.assert_final_camera_choice(final)

    def _before_filing_page(self, summary_text):
        page = Mock()
        review, verify, final, face = Mock(), Mock(), Mock(), Mock()
        page.get_by_role.side_effect = lambda _role, name, exact: {
            "Review PA-40 draft": review,
            "Verify your identity": verify,
            "File your claim": final,
        }[name]
        page.locator.return_value = face
        review.is_visible.return_value = False
        verify.is_visible.return_value = False
        face.is_visible.return_value = False
        final.is_visible.return_value = True
        final.get_by_text.side_effect = lambda text, exact: Mock(
            is_visible=Mock(return_value=text.startswith(summary_text))
        )
        return page, final, face

    def test_before_filing_files_only_after_a_verified_draft_is_shown(self):
        page, final, _ = self._before_filing_page("Completed before filing.")
        target.wait_for_taxpayer_review(page, Mock(), True, True)
        final.get_by_role.assert_not_called()
        target.assert_face_draft_passed(final)

    def test_before_filing_never_files_on_an_incomplete_or_legacy_summary(self):
        page, final, _ = self._before_filing_page("Not completed before filing")
        with self.assertRaises(target.CheckFailed):
            target.assert_face_draft_passed(final)
        # An incomplete check keeps waiting for John; it never proceeds or clicks anything.
        with patch.object(target.time, "monotonic", side_effect=[0, 0, 2000]), \
                self.assertRaisesRegex(target.CheckFailed, "taxpayer_review_deadline_exceeded"):
            target.wait_for_taxpayer_review(page, Mock(), True, True)
        final.get_by_role.assert_not_called()
        page, final, _ = self._before_filing_page("You agreed.")
        with self.assertRaisesRegex(target.CheckFailed, "face_before_filing_not_offered"):
            target.wait_for_taxpayer_review(page, Mock(), True, True)

    def test_before_filing_leaves_the_camera_to_john_and_stops_on_a_blocked_action(self):
        page, _, face = self._before_filing_page("Completed before filing.")
        page.get_by_role("form", name="File your claim", exact=True).is_visible.return_value = False
        face.is_visible.return_value = True
        with patch.object(target.time, "monotonic", side_effect=[0, 0, 2000]), \
                self.assertRaisesRegex(target.CheckFailed, "taxpayer_review_deadline_exceeded"):
            target.wait_for_taxpayer_review(page, Mock(), True, True)
        face.click.assert_not_called()
        with self.assertRaisesRegex(target.CheckFailed, "human_verification_repeat_blocked"):
            target.wait_for_taxpayer_review(
                page, Mock(), True, True, failure={"code": "human_verification_repeat_blocked"}
            )

    def test_before_filing_gate_allows_one_draft_and_bounded_camera_attempts_then_filing(self):
        draft = "44444444-4444-4444-8444-444444444444"
        gate = target.SingleSubmission(allow_human_verification=True)
        self.assertEqual(gate.human_action("/api/v1/face-drafts"), "draft_create")
        self.assertTrue(gate.permit("POST", "/api/v1/face-drafts"))
        self.assertFalse(gate.permit("POST", "/api/v1/face-drafts"))
        sessions = f"/api/v1/face-drafts/{draft}/sessions"
        for _ in range(target.SingleSubmission.DRAFT_FACE_ATTEMPTS):
            self.assertTrue(gate.permit("POST", sessions))
        self.assertFalse(gate.permit("POST", sessions))
        self.assertFalse(gate.permit("POST", f"/api/v1/face-drafts/{draft}/consume"))
        self.assertFalse(gate.permit("POST", "/api/v1/face-drafts/not-a-uuid/sessions"))
        gate.armed = True
        self.assertTrue(gate.permit("POST", "/api/v1/cases"))
        self.assertIsNone(gate.human_action("/api/v1/face-drafts"))
        self.assertFalse(gate.permit("POST", sessions))

    def test_before_filing_routes_stay_closed_without_opt_in(self):
        gate = target.SingleSubmission()
        self.assertFalse(gate.permit("POST", "/api/v1/face-drafts"))
        self.assertIsNone(gate.human_action("/api/v1/face-drafts"))

    def test_filing_must_name_a_valid_face_draft(self):
        draft = "44444444-4444-4444-8444-444444444444"
        good = Mock(post_data_json={"tax_year": 2025, "face_draft_id": draft})
        self.assertEqual(target.filing_face_draft_id(good), draft)
        for body in ({"tax_year": 2025}, {"face_draft_id": "nope"}, {"face_draft_id": None}, [], None):
            self.assertIsNone(target.filing_face_draft_id(Mock(post_data_json=body)))

    def test_before_filing_option_needs_human_verification(self):
        with self.assertRaises(SystemExit):
            target.arguments(["--require-face-before-filing"])

    def test_auto_advance_does_not_invent_missing_date_of_birth(self):
        page = Mock()
        review, verify, final = Mock(), Mock(), Mock()
        page.get_by_role.side_effect = lambda _role, name, exact: {
            "Review PA-40 draft": review,
            "Verify your identity": verify,
            "File your claim": final,
        }[name]
        final.is_visible.side_effect = [False, True]
        review.is_visible.return_value = True
        signed, dob = Mock(), Mock()
        signed.is_visible.return_value = True
        dob.input_value.return_value = ""
        review.locator.side_effect = lambda selector: {
            "section.signature-panel.signed": signed,
            "input[type=date]": dob,
        }[selector]

        target.wait_for_taxpayer_review(page, Mock())

        dob.fill.assert_not_called()
        review.get_by_role.assert_not_called()


if __name__ == "__main__":
    unittest.main()
