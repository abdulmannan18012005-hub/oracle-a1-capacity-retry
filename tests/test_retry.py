"""Mocked unit tests for scripts/retry.py.

All OCI CLI calls are mocked; no real OCI API calls or provisioning occur.
"""
from __future__ import annotations

import contextlib
import io
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import retry  # noqa: E402


BASE_ENV = {
    "OCI_STACK_OCID": "test-stack-id",
    "OCI_COMPARTMENT_OCID": "test-compartment-id",
    "OCI_INSTANCE_DISPLAY_NAME": "test-a1-vm",
    "OCI_ENABLE_APPLY": "false",
    "OCI_RETRY_DRY_RUN": "false",
    "GITHUB_EVENT_NAME": "schedule",
}


class RetryControllerTests(unittest.TestCase):
    def run_controller(
        self,
        *,
        env_overrides: dict[str, str | None] | None = None,
        oci_side_effect=None,
    ) -> tuple[int, str, str, list[list[str]]]:
        calls: list[list[str]] = []

        def default_oci(args: list[str], **_kwargs):
            calls.append(args)
            if oci_side_effect is not None:
                return oci_side_effect(args)
            if args[:3] == ["resource-manager", "stack", "get"]:
                return {"data": {"id": "test-stack-id", "lifecycle-state": "ACTIVE"}}, None
            if args[:3] == ["compute", "instance", "list"]:
                return {"data": []}, None
            if args[:3] == ["resource-manager", "job", "list"]:
                return {"data": []}, None
            if args[:3] == ["resource-manager", "job", "create-apply-job"]:
                return {"data": {"id": "test-apply-new", "lifecycle-state": "ACCEPTED"}}, None
            raise AssertionError(f"Unexpected OCI CLI args: {args}")

        with tempfile.TemporaryDirectory() as tmpdir:
            output_file = pathlib.Path(tmpdir) / "github_output.txt"
            env = dict(BASE_ENV)
            env["GITHUB_OUTPUT"] = str(output_file)
            if env_overrides:
                for key, val in env_overrides.items():
                    if val is None:
                        env.pop(key, None)
                    else:
                        env[key] = val

            stdout_buf = io.StringIO()
            exit_code = 0
            with mock.patch.dict(os.environ, env, clear=True):
                with mock.patch.object(retry, "run_oci", side_effect=default_oci):
                    with contextlib.redirect_stdout(stdout_buf):
                        try:
                            retry.main()
                        except SystemExit as exc:
                            exit_code = exc.code if isinstance(exc.code, int) else 1

            gh_output = output_file.read_text(encoding="utf-8") if output_file.exists() else ""
            return exit_code, stdout_buf.getvalue(), gh_output, calls

    def test_missing_credentials_fails_safely_without_disabling(self) -> None:
        for missing_key in ("OCI_STACK_OCID", "OCI_COMPARTMENT_OCID", "OCI_INSTANCE_DISPLAY_NAME"):
            with self.subTest(missing_key=missing_key):
                code, out, gh_out, calls = self.run_controller(
                    env_overrides={missing_key: ""},
                )
                self.assertEqual(code, 1)
                self.assertIn(missing_key, out)
                self.assertNotIn("disable=true", gh_out)
                self.assertEqual(calls, [])

    def test_enable_apply_false_skips_apply_even_when_dry_run_false(self) -> None:
        code, out, gh_out, calls = self.run_controller(
            env_overrides={"OCI_ENABLE_APPLY": "false", "OCI_RETRY_DRY_RUN": "false"},
        )
        self.assertEqual(code, 0)
        self.assertIn("LIVE APPLY DISABLED", out)
        self.assertNotIn("disable=true", gh_out)
        self.assertFalse(any(c[:3] == ["resource-manager", "job", "create-apply-job"] for c in calls))
        self.assertEqual(calls[0][:3], ["resource-manager", "stack", "get"])

    def test_enable_apply_missing_skips_apply_when_dry_run_false(self) -> None:
        code, out, gh_out, calls = self.run_controller(
            env_overrides={"OCI_ENABLE_APPLY": None, "OCI_RETRY_DRY_RUN": "false"},
        )
        self.assertEqual(code, 0)
        self.assertIn("LIVE APPLY DISABLED", out)
        self.assertNotIn("disable=true", gh_out)
        self.assertFalse(any(c[:3] == ["resource-manager", "job", "create-apply-job"] for c in calls))

    def test_enable_apply_true_with_dry_run_true_blocks_apply(self) -> None:
        def handler(args: list[str]):
            if args[:3] == ["resource-manager", "stack", "get"]:
                return {"data": {"id": "test-stack-id", "lifecycle-state": "ACTIVE"}}, None
            if args[:3] == ["compute", "instance", "list"]:
                return {"data": []}, None
            if args[:3] == ["resource-manager", "job", "list"]:
                return {
                    "data": [
                        {
                            "id": "job-cap-1",
                            "operation": "APPLY",
                            "lifecycle-state": "FAILED",
                            "time-created": "2026-12-17T08:00:00Z",
                        }
                    ]
                }, None
            if args[:3] == ["resource-manager", "job", "get-job-logs"]:
                return {"data": [{"message": "Service error: Out of host capacity."}]}, None
            raise AssertionError(f"Unexpected call during dry run: {args}")

        code, out, gh_out, calls = self.run_controller(
            env_overrides={
                "OCI_ENABLE_APPLY": "true",
                "OCI_RETRY_DRY_RUN": "true",
                "GITHUB_EVENT_NAME": "workflow_dispatch",
            },
            oci_side_effect=handler,
        )
        self.assertEqual(code, 0)
        self.assertIn("a capacity retry is eligible", out)
        self.assertIn("DRY RUN (dry_run=true)", out)
        self.assertNotIn("disable=true", gh_out)
        self.assertFalse(any(c[:3] == ["resource-manager", "job", "create-apply-job"] for c in calls))

    def test_dry_run_false_and_enable_apply_true_submits_apply_on_capacity_failure(self) -> None:
        def handler(args: list[str]):
            if args[:3] == ["resource-manager", "stack", "get"]:
                return {"data": {"id": "test-stack-id", "lifecycle-state": "ACTIVE"}}, None
            if args[:3] == ["compute", "instance", "list"]:
                return {"data": []}, None
            if args[:3] == ["resource-manager", "job", "list"]:
                return {
                    "data": [
                        {
                            "id": "job-cap-1",
                            "operation": "APPLY",
                            "lifecycle-state": "FAILED",
                            "time-created": "2026-12-17T08:00:00Z",
                        }
                    ]
                }, None
            if args[:3] == ["resource-manager", "job", "get-job-logs"]:
                return {"data": [{"message": "500-InternalError: Out of host capacity."}]}, None
            if args[:3] == ["resource-manager", "job", "create-apply-job"]:
                return {"data": {"id": "job-apply-2", "lifecycle-state": "ACCEPTED"}}, None
            raise AssertionError(f"Unexpected call: {args}")

        code, out, gh_out, calls = self.run_controller(
            env_overrides={"OCI_ENABLE_APPLY": "true", "OCI_RETRY_DRY_RUN": "false"},
            oci_side_effect=handler,
        )
        self.assertEqual(code, 0)
        self.assertIn("Apply job submitted: job-apply-2", out)
        self.assertNotIn("disable=true", gh_out)
        create_calls = [c for c in calls if c[:3] == ["resource-manager", "job", "create-apply-job"]]
        self.assertEqual(len(create_calls), 1)

    def test_capacity_error_classification(self) -> None:
        positive_samples = [
            "Out of host capacity.",
            "out of capacity in availability domain",
            "Insufficient capacity for shape VM.Standard.A1.Flex",
            "Host capacity is unavailable right now",
            "Capacity temporarily unavailable",
        ]
        for sample in positive_samples:
            with self.subTest(positive=sample):
                self.assertTrue(retry.capacity_error(sample))

        negative_samples = [
            "",
            "ServiceLimitExceeded: You have reached your service limit",
            "NotAuthorizedOrNotFound: Authorization failed",
            "InvalidParameter: Invalid subnetId",
            "Error: Invalid image OCID or shape configuration",
            "Terraform apply exited with status 1",
        ]
        for sample in negative_samples:
            with self.subTest(negative=sample):
                self.assertFalse(retry.capacity_error(sample))

    def test_non_capacity_error_blocks_retry_and_disables_on_live_run(self) -> None:
        def handler(args: list[str]):
            if args[:3] == ["resource-manager", "stack", "get"]:
                return {"data": {"id": "test-stack-id", "lifecycle-state": "ACTIVE"}}, None
            if args[:3] == ["compute", "instance", "list"]:
                return {"data": []}, None
            if args[:3] == ["resource-manager", "job", "list"]:
                return {
                    "data": [
                        {
                            "id": "job-quota-1",
                            "job-operation-details": {"operation": "APPLY"},
                            "lifecycle-state": "FAILED",
                            "time-created": "2026-12-17T08:00:00Z",
                        }
                    ]
                }, None
            if args[:3] == ["resource-manager", "job", "get-job-logs"]:
                return {"data": [{"message": "ServiceLimitExceeded: Free tier limit reached."}]}, None
            raise AssertionError(f"Unexpected call: {args}")

        code, out, gh_out, calls = self.run_controller(
            env_overrides={"OCI_ENABLE_APPLY": "true", "OCI_RETRY_DRY_RUN": "false"},
            oci_side_effect=handler,
        )
        self.assertEqual(code, 1)
        self.assertIn("do not clearly identify a recognized OCI capacity shortage", out)
        self.assertIn("disable=true", gh_out)
        self.assertFalse(any(c[:3] == ["resource-manager", "job", "create-apply-job"] for c in calls))

        # Same failure under dry_run=true must NOT disable the workflow.
        code_dry, out_dry, gh_out_dry, _ = self.run_controller(
            env_overrides={"OCI_ENABLE_APPLY": "true", "OCI_RETRY_DRY_RUN": "true"},
            oci_side_effect=handler,
        )
        self.assertEqual(code_dry, 1)
        self.assertIn("DRY RUN: workflow was not disabled", out_dry)
        self.assertNotIn("disable=true", gh_out_dry)

    def test_duplicate_instance_and_successful_creation_stop_and_disable(self) -> None:
        for state in ("PROVISIONING", "RUNNING"):
            with self.subTest(state=state):
                def handler(args: list[str], instance_state: str = state):
                    if args[:3] == ["resource-manager", "stack", "get"]:
                        return {"data": {"id": "test-stack-id", "lifecycle-state": "ACTIVE"}}, None
                    if args[:3] == ["compute", "instance", "list"]:
                        return {"data": [{"id": "inst-1", "lifecycle-state": instance_state}]}, None
                    raise AssertionError(f"Should stop before listing/creating jobs: {args}")

                code, out, gh_out, calls = self.run_controller(
                    env_overrides={"OCI_ENABLE_APPLY": "true", "OCI_RETRY_DRY_RUN": "false"},
                    oci_side_effect=handler,
                )
                self.assertEqual(code, 0)
                self.assertIn(f"states: {state}", out)
                self.assertIn("disable=true", gh_out)
                self.assertFalse(any(c[:3] == ["resource-manager", "job", "create-apply-job"] for c in calls))

                # In dry_run=true, stop safely without disabling the workflow.
                code_dry, out_dry, gh_out_dry, _ = self.run_controller(
                    env_overrides={"OCI_ENABLE_APPLY": "true", "OCI_RETRY_DRY_RUN": "true"},
                    oci_side_effect=handler,
                )
                self.assertEqual(code_dry, 0)
                self.assertIn("DRY RUN: workflow was not disabled", out_dry)
                self.assertNotIn("disable=true", gh_out_dry)

    def test_active_job_prevents_duplicate_apply(self) -> None:
        for active_state in ("ACCEPTED", "IN_PROGRESS", "CANCELING"):
            with self.subTest(active_state=active_state):
                def handler(args: list[str], state: str = active_state):
                    if args[:3] == ["resource-manager", "stack", "get"]:
                        return {"data": {"id": "test-stack-id", "lifecycle-state": "ACTIVE"}}, None
                    if args[:3] == ["compute", "instance", "list"]:
                        return {"data": []}, None
                    if args[:3] == ["resource-manager", "job", "list"]:
                        return {
                            "data": [
                                {
                                    "id": "job-active-1",
                                    "operation": "APPLY",
                                    "lifecycle-state": state,
                                    "time-created": "2026-12-17T08:05:00Z",
                                }
                            ]
                        }, None
                    raise AssertionError(f"Should not call {args} while job is active")

                code, out, gh_out, calls = self.run_controller(
                    env_overrides={"OCI_ENABLE_APPLY": "true", "OCI_RETRY_DRY_RUN": "false"},
                    oci_side_effect=handler,
                )
                self.assertEqual(code, 0)
                self.assertIn(f"already active ({active_state}; job-active-1)", out)
                self.assertNotIn("disable=true", gh_out)
                self.assertFalse(any(c[:3] == ["resource-manager", "job", "create-apply-job"] for c in calls))

    def test_ambiguous_apply_outcomes_block_retry(self) -> None:
        for job_state in ("SUCCEEDED", "CANCELED", "UNKNOWN_STATE"):
            with self.subTest(job_state=job_state):
                def handler(args: list[str], state: str = job_state):
                    if args[:3] == ["resource-manager", "stack", "get"]:
                        return {"data": {"id": "test-stack-id", "lifecycle-state": "ACTIVE"}}, None
                    if args[:3] == ["compute", "instance", "list"]:
                        return {"data": []}, None
                    if args[:3] == ["resource-manager", "job", "list"]:
                        return {
                            "data": [
                                {
                                    "id": "job-ambiguous-1",
                                    "operation": "APPLY",
                                    "lifecycle-state": state,
                                    "time-created": "2026-12-17T08:00:00Z",
                                }
                            ]
                        }, None
                    raise AssertionError(f"Unexpected call: {args}")

                code, _, gh_out, calls = self.run_controller(
                    env_overrides={"OCI_ENABLE_APPLY": "true", "OCI_RETRY_DRY_RUN": "false"},
                    oci_side_effect=handler,
                )
                self.assertEqual(code, 1)
                self.assertIn("disable=true", gh_out)
                self.assertFalse(any(c[:3] == ["resource-manager", "job", "create-apply-job"] for c in calls))

    def test_temporary_auth_and_config_errors_do_not_disable_workflow(self) -> None:
        auth_errors = [
            'ServiceError: {"status": 401, "code": "NotAuthenticated", "message": "Required credentials missing"}',
            'ServiceError: {"status": 403, "code": "NotAuthorizedOrNotFound", "message": "Authorization failed"}',
            'ServiceError: {"status": 503, "code": "ServiceUnavailable", "message": "Try again later"}',
            "RequestException: Read timed out.",
        ]

        for err_msg in auth_errors:
            with self.subTest(step="stack_get", err=err_msg):
                code, _, gh_out, calls = self.run_controller(
                    env_overrides={"OCI_ENABLE_APPLY": "true", "OCI_RETRY_DRY_RUN": "false"},
                    oci_side_effect=lambda _args, m=err_msg: (None, m),
                )
                self.assertEqual(code, 1)
                self.assertNotIn("disable=true", gh_out)
                self.assertFalse(any(c[:3] == ["resource-manager", "job", "create-apply-job"] for c in calls))

            with self.subTest(step="instance_list", err=err_msg):
                def inst_fail(args: list[str], m: str = err_msg):
                    if args[:3] == ["resource-manager", "stack", "get"]:
                        return {"data": {"id": "test-stack-id", "lifecycle-state": "ACTIVE"}}, None
                    return None, m

                code, _, gh_out, calls = self.run_controller(
                    env_overrides={"OCI_ENABLE_APPLY": "true", "OCI_RETRY_DRY_RUN": "false"},
                    oci_side_effect=inst_fail,
                )
                self.assertEqual(code, 1)
                self.assertNotIn("disable=true", gh_out)
                self.assertFalse(any(c[:3] == ["resource-manager", "job", "create-apply-job"] for c in calls))

            with self.subTest(step="create_apply_job", err=err_msg):
                def create_fail(args: list[str], m: str = err_msg):
                    if args[:3] == ["resource-manager", "stack", "get"]:
                        return {"data": {"id": "test-stack-id", "lifecycle-state": "ACTIVE"}}, None
                    if args[:3] == ["compute", "instance", "list"]:
                        return {"data": []}, None
                    if args[:3] == ["resource-manager", "job", "list"]:
                        return {"data": []}, None
                    return None, m

                code, _, gh_out, _ = self.run_controller(
                    env_overrides={"OCI_ENABLE_APPLY": "true", "OCI_RETRY_DRY_RUN": "false"},
                    oci_side_effect=create_fail,
                )
                self.assertEqual(code, 1)
                self.assertNotIn("disable=true", gh_out)

    def test_diagnostic_sanitizes_private_key_blocks(self) -> None:
        begin_marker = "-----" + "BEGIN RSA " + "PRIVATE KEY-----"
        end_marker = "-----" + "END RSA " + "PRIVATE KEY-----"
        raw = (
            "Error loading key:\n"
            f"{begin_marker}\n"
            "SUPERSECRETKEYDATA\n"
            f"{end_marker}\n"
            "Invalid key format"
        )
        cleaned = retry.sanitize_diagnostic(raw)
        self.assertNotIn("SUPERSECRETKEYDATA", cleaned)
        self.assertIn("[REDACTED PRIVATE KEY]", cleaned)
        self.assertIn("Invalid key format", cleaned)

    def test_parse_dry_run_defaults_to_true_for_missing_empty_or_invalid(self) -> None:
        for truthy in (None, "", "   ", "true", "TRUE", "1", "yes", "on", "invalid", "maybe"):
            with self.subTest(value=truthy):
                self.assertTrue(retry.parse_dry_run(truthy))

        for falsy in ("false", "FALSE", " false ", "0", "no", "off"):
            with self.subTest(value=falsy):
                self.assertFalse(retry.parse_dry_run(falsy))

        for raw_dry_run in (None, "", "   ", "invalid"):
            with self.subTest(controller_dry_run=raw_dry_run):
                code, out, gh_out, calls = self.run_controller(
                    env_overrides={"OCI_ENABLE_APPLY": "true", "OCI_RETRY_DRY_RUN": raw_dry_run},
                )
                self.assertEqual(code, 0)
                self.assertIn("DRY RUN (dry_run=true)", out)
                self.assertNotIn("disable=true", gh_out)
                self.assertFalse(any(c[:3] == ["resource-manager", "job", "create-apply-job"] for c in calls))

    def test_malformed_or_missing_stack_response_fails_closed(self) -> None:
        bad_payloads = [
            None,
            {},
            {"data": None},
            {"data": []},
            {"data": {}},
            {"data": {"id": "test-stack-id"}},
            {"data": {"id": "test-stack-id", "lifecycle-state": ""}},
            {"data": {"id": "test-stack-id", "lifecycle-state": 123}},
            {"data": {"id": "test-stack-id", "lifecycle-state": "INACTIVE"}},
            {"data": {"id": "test-stack-id", "lifecycle-state": "DELETED"}},
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload):
                def handler(args: list[str], p=payload):
                    if args[:3] == ["resource-manager", "stack", "get"]:
                        return p, None
                    raise AssertionError(f"Should fail closed before {args}")

                code, _, gh_out, calls = self.run_controller(
                    env_overrides={"OCI_ENABLE_APPLY": "true", "OCI_RETRY_DRY_RUN": "false"},
                    oci_side_effect=handler,
                )
                self.assertEqual(code, 1)
                self.assertNotIn("disable=true", gh_out)
                self.assertFalse(any(c[:3] == ["resource-manager", "job", "create-apply-job"] for c in calls))

    def test_malformed_or_missing_instance_list_response_fails_closed(self) -> None:
        bad_payloads = [
            None,
            {},
            {"data": None},
            {"data": {}},
            {"data": "bad"},
            {"data": ["not-a-dict"]},
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload):
                def handler(args: list[str], p=payload):
                    if args[:3] == ["resource-manager", "stack", "get"]:
                        return {"data": {"id": "test-stack-id", "lifecycle-state": "ACTIVE"}}, None
                    if args[:3] == ["compute", "instance", "list"]:
                        return p, None
                    raise AssertionError(f"Should fail closed before {args}")

                code, _, gh_out, calls = self.run_controller(
                    env_overrides={"OCI_ENABLE_APPLY": "true", "OCI_RETRY_DRY_RUN": "false"},
                    oci_side_effect=handler,
                )
                self.assertEqual(code, 1)
                self.assertNotIn("disable=true", gh_out)
                self.assertFalse(any(c[:3] == ["resource-manager", "job", "create-apply-job"] for c in calls))

    def test_malformed_or_missing_job_list_response_fails_closed(self) -> None:
        bad_payloads = [
            None,
            {},
            {"data": None},
            {"data": {}},
            {"data": "bad"},
            {"data": ["not-a-dict"]},
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload):
                def handler(args: list[str], p=payload):
                    if args[:3] == ["resource-manager", "stack", "get"]:
                        return {"data": {"id": "test-stack-id", "lifecycle-state": "ACTIVE"}}, None
                    if args[:3] == ["compute", "instance", "list"]:
                        return {"data": []}, None
                    if args[:3] == ["resource-manager", "job", "list"]:
                        return p, None
                    raise AssertionError(f"Should fail closed before {args}")

                code, _, gh_out, calls = self.run_controller(
                    env_overrides={"OCI_ENABLE_APPLY": "true", "OCI_RETRY_DRY_RUN": "false"},
                    oci_side_effect=handler,
                )
                self.assertEqual(code, 1)
                self.assertNotIn("disable=true", gh_out)
                self.assertFalse(any(c[:3] == ["resource-manager", "job", "create-apply-job"] for c in calls))

    def test_incomplete_or_unclassifiable_jobs_fail_closed(self) -> None:
        bad_jobs = [
            {"id": "job-1", "lifecycle-state": "FAILED", "time-created": "2026-12-17T08:00:00Z"},
            {"id": "job-2", "job-operation-details": "bad", "lifecycle-state": "FAILED"},
            {"id": "job-3", "operation": "MYSTERY_OP", "lifecycle-state": "FAILED", "time-created": "2026-12-17T08:00:00Z"},
            {"operation": "APPLY", "lifecycle-state": "FAILED", "time-created": "2026-12-17T08:00:00Z"},
            {"id": "job-4", "operation": "APPLY", "time-created": "2026-12-17T08:00:00Z"},
            {"id": "job-5", "operation": "APPLY", "lifecycle-state": "FAILED"},
        ]
        for bad_job in bad_jobs:
            with self.subTest(bad_job=bad_job):
                def handler(args: list[str], job=bad_job):
                    if args[:3] == ["resource-manager", "stack", "get"]:
                        return {"data": {"id": "test-stack-id", "lifecycle-state": "ACTIVE"}}, None
                    if args[:3] == ["compute", "instance", "list"]:
                        return {"data": []}, None
                    if args[:3] == ["resource-manager", "job", "list"]:
                        return {"data": [job]}, None
                    raise AssertionError(f"Should fail closed before {args}")

                code, _, gh_out, calls = self.run_controller(
                    env_overrides={"OCI_ENABLE_APPLY": "true", "OCI_RETRY_DRY_RUN": "false"},
                    oci_side_effect=handler,
                )
                self.assertEqual(code, 1)
                self.assertNotIn("disable=true", gh_out)
                self.assertFalse(any(c[:3] == ["resource-manager", "job", "create-apply-job"] for c in calls))

        # Valid non-APPLY job (PLAN) should classify cleanly and not block an initial APPLY.
        def plan_handler(args: list[str]):
            if args[:3] == ["resource-manager", "stack", "get"]:
                return {"data": {"id": "test-stack-id", "lifecycle-state": "ACTIVE"}}, None
            if args[:3] == ["compute", "instance", "list"]:
                return {"data": []}, None
            if args[:3] == ["resource-manager", "job", "list"]:
                return {"data": [{"id": "job-plan-1", "operation": "PLAN", "lifecycle-state": "SUCCEEDED"}]}, None
            if args[:3] == ["resource-manager", "job", "create-apply-job"]:
                return {"data": {"id": "job-apply-1", "lifecycle-state": "ACCEPTED"}}, None
            raise AssertionError(f"Unexpected call: {args}")

        code, out, _, calls = self.run_controller(
            env_overrides={"OCI_ENABLE_APPLY": "true", "OCI_RETRY_DRY_RUN": "false"},
            oci_side_effect=plan_handler,
        )
        self.assertEqual(code, 0)
        self.assertIn("Apply job submitted: job-apply-1", out)
        self.assertEqual(len([c for c in calls if c[:3] == ["resource-manager", "job", "create-apply-job"]]), 1)

    def test_malformed_job_logs_response_fails_closed(self) -> None:
        bad_logs = [{}, {"data": None}, {"data": ["not-a-dict"]}]
        for payload in bad_logs:
            with self.subTest(payload=payload):
                def handler(args: list[str], p=payload):
                    if args[:3] == ["resource-manager", "stack", "get"]:
                        return {"data": {"id": "test-stack-id", "lifecycle-state": "ACTIVE"}}, None
                    if args[:3] == ["compute", "instance", "list"]:
                        return {"data": []}, None
                    if args[:3] == ["resource-manager", "job", "list"]:
                        return {
                            "data": [
                                {
                                    "id": "job-failed-1",
                                    "operation": "APPLY",
                                    "lifecycle-state": "FAILED",
                                    "time-created": "2026-12-17T08:00:00Z",
                                }
                            ]
                        }, None
                    if args[:3] == ["resource-manager", "job", "get-job-logs"]:
                        return p, None
                    raise AssertionError(f"Should fail closed before {args}")

                code, _, gh_out, calls = self.run_controller(
                    env_overrides={"OCI_ENABLE_APPLY": "true", "OCI_RETRY_DRY_RUN": "false"},
                    oci_side_effect=handler,
                )
                self.assertEqual(code, 1)
                self.assertNotIn("disable=true", gh_out)
                self.assertFalse(any(c[:3] == ["resource-manager", "job", "create-apply-job"] for c in calls))

    def test_run_oci_handles_empty_and_non_object_outputs(self) -> None:
        empty_proc = mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch.object(retry.subprocess, "run", return_value=empty_proc):
            data_list, err_list = retry.run_oci(["compute", "instance", "list"], allow_empty_list=True)
            self.assertEqual(data_list, {"data": []})
            self.assertIsNone(err_list)

            data_obj, err_obj = retry.run_oci(["resource-manager", "stack", "get"], allow_empty_list=False)
            self.assertIsNone(data_obj)
            self.assertIn("empty response", err_obj or "")

        array_proc = mock.Mock(returncode=0, stdout="[]", stderr="")
        with mock.patch.object(retry.subprocess, "run", return_value=array_proc):
            data_arr, err_arr = retry.run_oci(["resource-manager", "stack", "get"], allow_empty_list=False)
            self.assertIsNone(data_arr)
            self.assertIn("not an object", err_arr or "")


if __name__ == "__main__":
    unittest.main()
