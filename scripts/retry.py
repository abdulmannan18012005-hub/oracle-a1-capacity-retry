#!/usr/bin/env python3
"""Safely retry an OCI Resource Manager A1 Apply job after capacity failures.

Exit behavior:
- Normal exit (0): wait for the next scheduled run, an Apply job is in progress,
  dry_run=true, or OCI_ENABLE_APPLY != true.
- Failure without disabling (1): missing credentials/configuration or temporary
  authentication, authorization, configuration, or transient OCI/network errors.
- Disable workflow (0 or 1 with disable=true): an instance already exists, a
  previous Apply succeeded without creating the expected instance, or an Apply
  job failed for a non-capacity reason (only when dry_run=false).

This script intentionally fails closed. Live Apply jobs are submitted ONLY when
both dry_run=false AND OCI_ENABLE_APPLY=true.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from typing import Any, NoReturn

ACTIVE_STATES = {"ACCEPTED", "IN_PROGRESS", "CANCELING"}
CAPACITY_MARKERS = (
    "out of host capacity",
    "out of capacity",
    "insufficient capacity",
    "host capacity is unavailable",
    "capacity temporarily unavailable",
)
TRANSIENT_OR_AUTH_MARKERS = (
    "notauthenticated",
    "notauthorized",
    "notauthorizedornotfound",
    "invalidparameter",
    "configfilenotfound",
    "invalid config",
    '"status": 401',
    '"status": 403',
    '"status": 429',
    '"status": 500',
    '"status": 502',
    '"status": 503',
    '"status": 504',
    "timed out",
    "timeout",
    "connectionerror",
    "connection reset",
    "temporary failure",
    "name or service not known",
    "ssl",
    "private key",
    "fingerprint",
    "missing required",
    "no such file",
)
PRIVATE_KEY_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL,
)


def parse_enable_apply(value: str | None) -> bool:
    """Return True only when OCI_ENABLE_APPLY is explicitly 'true'."""
    return (value or "").strip().lower() == "true"


def parse_dry_run(value: str | None) -> bool:
    """Return False only for explicit false-like strings; fail safe to True."""
    normalized = (value or "").strip().lower()
    if normalized in {"", "false", "0", "no", "off"}:
        return False
    return True


def sanitize_diagnostic(text: str) -> str:
    """Strip any PEM private key block and keep a bounded diagnostic tail."""
    scrubbed = PRIVATE_KEY_BLOCK_RE.sub("[REDACTED PRIVATE KEY]", text)
    return scrubbed.strip()[-2500:]


def set_disable_output(reason: str) -> None:
    """Emit GitHub Actions outputs requesting workflow disable."""
    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        clean_reason = " ".join(reason.split()).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        with open(output_path, "a", encoding="utf-8") as handle:
            handle.write("disable=true\n")
            handle.write(f"reason={clean_reason}\n")


def fail_without_disable(reason: str) -> NoReturn:
    """Exit with failure without disabling the scheduled workflow."""
    print(f"::error::{reason}")
    sys.exit(1)


def stop_and_disable(reason: str, *, failed: bool = False, dry_run: bool = False) -> NoReturn:
    """Stop execution and disable the workflow unless running in dry-run mode."""
    if dry_run:
        note = f"{reason} [DRY RUN: workflow was not disabled]"
    else:
        set_disable_output(reason)
        note = reason
    prefix = "::error::" if failed else "::notice::"
    print(prefix + note)
    sys.exit(1 if failed else 0)


def required_env(name: str) -> str:
    """Read a required environment variable or fail safely without disabling."""
    value = os.environ.get(name, "").strip()
    if not value:
        fail_without_disable(
            f"Required setting {name} is missing. Check repository Variables/Secrets. Scheduled workflow remains enabled."
        )
    return value


def run_oci(args: list[str]) -> tuple[dict[str, Any] | None, str | None]:
    """Run an OCI CLI command with JSON output and bounded sanitized diagnostics."""
    command = ["oci", *args, "--output", "json"]
    try:
        result = subprocess.run(command, text=True, capture_output=True, check=False)
    except OSError as exc:
        return None, sanitize_diagnostic(f"Failed to invoke OCI CLI: {exc}")
    if result.returncode != 0:
        diagnostic = result.stderr or result.stdout or "OCI CLI returned a non-zero exit code."
        return None, sanitize_diagnostic(diagnostic)
    try:
        return json.loads(result.stdout or "{}"), None
    except json.JSONDecodeError:
        return None, "OCI CLI returned a response that was not valid JSON."


def field(obj: dict[str, Any], kebab: str, snake: str) -> Any:
    """Read an OCI JSON field in either kebab-case or snake_case."""
    return obj.get(kebab, obj.get(snake))


def capacity_error(text: str) -> bool:
    """Return True only when text contains a recognized OCI capacity shortage marker."""
    lowered = text.lower()
    return any(marker in lowered for marker in CAPACITY_MARKERS)


def is_auth_or_config_or_transient_error(text: str) -> bool:
    """Return True for auth, authorization, config, or transient network/service errors."""
    lowered = text.lower()
    return any(marker in lowered for marker in TRANSIENT_OR_AUTH_MARKERS)


def extract_apply_jobs(jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Filter APPLY jobs and sort newest-first by creation time."""
    apply_jobs: list[dict[str, Any]] = []
    for job in jobs:
        if not isinstance(job, dict):
            continue
        operation = job.get("operation")
        if not operation:
            details = field(job, "job-operation-details", "job_operation_details") or {}
            operation = details.get("operation") if isinstance(details, dict) else None
        if str(operation or "").upper() == "APPLY":
            apply_jobs.append(job)

    apply_jobs.sort(key=lambda item: str(field(item, "time-created", "time_created") or ""), reverse=True)
    return apply_jobs


def main() -> None:
    dry_run = parse_dry_run(os.environ.get("OCI_RETRY_DRY_RUN"))
    enable_apply = parse_enable_apply(os.environ.get("OCI_ENABLE_APPLY"))

    stack_id = required_env("OCI_STACK_OCID")
    compartment_id = required_env("OCI_COMPARTMENT_OCID")
    display_name = required_env("OCI_INSTANCE_DISPLAY_NAME")

    event_name = os.environ.get("GITHUB_EVENT_NAME", "local").strip() or "local"
    print(
        f"Controller mode: event={event_name}, dry_run={str(dry_run).lower()}, "
        f"OCI_ENABLE_APPLY={str(enable_apply).lower()}"
    )

    print("Reading target OCI Resource Manager stack...")
    stack_data, error = run_oci([
        "resource-manager", "stack", "get",
        "--stack-id", stack_id,
    ])
    if error:
        fail_without_disable(
            "Could not read OCI Resource Manager stack. Workflow remains enabled so temporary "
            f"auth/config/network issues can be fixed without disabling the schedule. No Apply job was submitted. OCI error: {error}"
        )

    stack_obj = (stack_data or {}).get("data", {}) or {}
    if isinstance(stack_obj, dict):
        stack_state = str(field(stack_obj, "lifecycle-state", "lifecycle_state") or "").upper()
        if stack_state and stack_state != "ACTIVE":
            fail_without_disable(
                f"Target OCI Resource Manager stack is in state '{stack_state}' instead of ACTIVE. "
                "No Apply job was submitted; workflow remains enabled."
            )

    print("Checking whether the target Compute instance already exists...")
    instance_data, error = run_oci([
        "compute", "instance", "list",
        "--compartment-id", compartment_id,
        "--display-name", display_name,
        "--all",
    ])
    if error:
        fail_without_disable(
            "Could not list Compute instances. No Apply job was submitted; workflow remains enabled "
            f"to avoid disabling on temporary auth/config errors. OCI error: {error}"
        )

    instances = (instance_data or {}).get("data", []) or []
    if instances:
        states = sorted({str(field(item, "lifecycle-state", "lifecycle_state") or "UNKNOWN") for item in instances})
        stop_and_disable(
            f"Found {len(instances)} instance(s) named '{display_name}' in the target compartment "
            f"(states: {', '.join(states)}). No more Apply jobs will be submitted.",
            failed=False,
            dry_run=dry_run,
        )

    print("No instance with the target display name was found. Checking Resource Manager Apply jobs...")
    jobs_data, error = run_oci([
        "resource-manager", "job", "list",
        "--stack-id", stack_id,
        "--sort-by", "TIMECREATED",
        "--sort-order", "DESC",
        "--limit", "50",
    ])
    if error:
        fail_without_disable(
            "Could not list Resource Manager jobs. No Apply job was submitted; workflow remains enabled "
            f"to avoid disabling on temporary auth/config errors. OCI error: {error}"
        )

    apply_jobs = extract_apply_jobs((jobs_data or {}).get("data", []) or [])

    for job in apply_jobs:
        state = str(field(job, "lifecycle-state", "lifecycle_state") or "UNKNOWN").upper()
        if state in ACTIVE_STATES:
            job_id = job.get("id", "unknown")
            print(f"An Apply job is already active ({state}; {job_id}). No duplicate job will be created.")
            return

    latest = apply_jobs[0] if apply_jobs else None
    eligibility_reason = "No previous Apply job exists for this stack; an initial Apply attempt would be eligible."

    if latest:
        latest_state = str(field(latest, "lifecycle-state", "lifecycle_state") or "UNKNOWN").upper()
        latest_id = str(latest.get("id") or "")

        if latest_state == "SUCCEEDED":
            stop_and_disable(
                "The latest Apply job succeeded, but no instance with the configured display name was found. "
                "Manual investigation is required before any further Apply attempts.",
                failed=True,
                dry_run=dry_run,
            )

        if latest_state == "FAILED":
            if not latest_id:
                stop_and_disable(
                    "The latest Apply job is FAILED but its job ID is missing. Manual review is required.",
                    failed=True,
                    dry_run=dry_run,
                )
            logs_data, error = run_oci([
                "resource-manager", "job", "get-job-logs",
                "--job-id", latest_id,
                "--all",
            ])
            if error:
                fail_without_disable(
                    f"Could not read logs for failed Apply job {latest_id}. No Apply job was submitted; "
                    f"workflow remains enabled so temporary auth/API issues do not disable it. OCI error: {error}"
                )
            entries = (logs_data or {}).get("data", []) or []
            messages = "\n".join(
                str(entry.get("message", ""))
                for entry in entries
                if isinstance(entry, dict)
            )
            if not capacity_error(messages):
                stop_and_disable(
                    f"The latest Apply job ({latest_id}) failed, but its logs do not clearly identify a recognized OCI capacity shortage. "
                    "Refusing to retry a potential configuration, IAM, quota, or networking error.",
                    failed=True,
                    dry_run=dry_run,
                )
            eligibility_reason = (
                f"The latest Apply job ({latest_id}) failed with a recognized OCI capacity shortage; "
                "a capacity retry is eligible."
            )

        elif latest_state in {"CANCELED", "CANCELLED", "CANCELING"}:
            stop_and_disable(
                f"The latest Apply job is {latest_state}. Manual investigation is required; "
                "refusing to assume a capacity failure.",
                failed=True,
                dry_run=dry_run,
            )
        else:
            stop_and_disable(
                f"The latest Apply job has an unrecognized state ({latest_state}). Manual investigation is required.",
                failed=True,
                dry_run=dry_run,
            )

    print(eligibility_reason)

    if dry_run:
        print("DRY RUN (dry_run=true): all read-only checks passed. No Apply job was submitted and no OCI resources were modified.")
        if enable_apply:
            print("Note: OCI_ENABLE_APPLY=true, but dry_run=true forced read-only execution.")
        else:
            print("Note: OCI_ENABLE_APPLY is not 'true', so scheduled runs are also read-only.")
        return

    if not enable_apply:
        print(
            "LIVE APPLY DISABLED: skipping Apply job creation because repository variable OCI_ENABLE_APPLY "
            "is not set to 'true' (both dry_run=false and OCI_ENABLE_APPLY=true are required). No Apply job was submitted."
        )
        return

    print("Submitting one Resource Manager Apply job with AUTO_APPROVED strategy...")
    created, error = run_oci([
        "resource-manager", "job", "create-apply-job",
        "--stack-id", stack_id,
        "--execution-plan-strategy", "AUTO_APPROVED",
        "--display-name", "A1 capacity retry - GitHub Actions",
    ])
    if error:
        if capacity_error(error):
            print("Oracle returned a capacity-related error while creating the Apply job. The next scheduled run will retry.")
            return
        if is_auth_or_config_or_transient_error(error):
            fail_without_disable(
                "Could not create the Resource Manager Apply job due to an authentication, authorization, "
                f"configuration, or transient error. Workflow remains enabled. OCI error: {error}"
            )
        stop_and_disable(
            f"Could not create the Resource Manager Apply job due to a non-capacity error. OCI error: {error}",
            failed=True,
            dry_run=False,
        )

    data = (created or {}).get("data", {}) or {}
    job_id = data.get("id", "unknown")
    state = field(data, "lifecycle-state", "lifecycle_state") or "ACCEPTED"
    print(f"Apply job submitted: {job_id} (state: {state}). The next scheduled run will check its status before doing anything else.")


if __name__ == "__main__":
    main()
