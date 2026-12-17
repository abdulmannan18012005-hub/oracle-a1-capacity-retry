#!/usr/bin/env python3
"""Safely retry an OCI Resource Manager A1 Apply job after capacity failures.

Exit behavior:
- Normal exit: wait for the next scheduled run or an Apply job is in progress.
- Disable workflow: an instance already exists, a previous Apply succeeded, or
  a non-capacity error needs human attention.

This script intentionally fails closed. It does not retry arbitrary errors.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from typing import Any

ACTIVE_STATES = {"ACCEPTED", "IN_PROGRESS", "CANCELING"}
CAPACITY_MARKERS = (
    "out of host capacity",
    "out of capacity",
    "insufficient capacity",
    "host capacity is unavailable",
    "capacity temporarily unavailable",
)


def required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        stop(f"Required setting {name} is missing. Check repository Variables/Secrets.", failed=True)
    return value


def set_disable_output(reason: str) -> None:
    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        # Keep output values single-line and safe for GitHub Actions.
        clean_reason = " ".join(reason.split()).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        with open(output_path, "a", encoding="utf-8") as handle:
            handle.write("disable=true\n")
            handle.write(f"reason={clean_reason}\n")


def stop(reason: str, *, failed: bool = False) -> None:
    set_disable_output(reason)
    prefix = "::error::" if failed else "::notice::"
    print(prefix + reason)
    sys.exit(1 if failed else 0)


def run_oci(args: list[str]) -> tuple[dict[str, Any] | None, str | None]:
    command = ["oci", *args, "--output", "json"]
    result = subprocess.run(command, text=True, capture_output=True, check=False)
    if result.returncode != 0:
        # Do not dump full command output into logs. OCI errors can contain
        # tenancy/resource identifiers; show only a bounded diagnostic.
        diagnostic = (result.stderr or result.stdout or "OCI CLI returned a non-zero exit code.").strip()
        return None, diagnostic[-2500:]
    try:
        return json.loads(result.stdout or "{}"), None
    except json.JSONDecodeError:
        return None, "OCI CLI returned a response that was not valid JSON."


def field(obj: dict[str, Any], kebab: str, snake: str) -> Any:
    return obj.get(kebab, obj.get(snake))


def capacity_error(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in CAPACITY_MARKERS)


def main() -> None:
    stack_id = required_env("OCI_STACK_OCID")
    compartment_id = required_env("OCI_COMPARTMENT_OCID")
    display_name = required_env("OCI_INSTANCE_DISPLAY_NAME")

    print("Checking whether the target Compute instance already exists...")
    instance_data, error = run_oci([
        "compute", "instance", "list",
        "--compartment-id", compartment_id,
        "--display-name", display_name,
        "--all",
    ])
    if error:
        stop(f"Could not list Compute instances. Automation disabled for safety. OCI error: {error}", failed=True)

    instances = (instance_data or {}).get("data", []) or []
    if instances:
        states = sorted({str(field(item, "lifecycle-state", "lifecycle_state") or "UNKNOWN") for item in instances})
        stop(
            f"Found {len(instances)} instance(s) named '{display_name}' in the target compartment "
            f"(states: {', '.join(states)}). No more Apply jobs will be submitted; disabling this workflow."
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
        stop(f"Could not list Resource Manager jobs. Automation disabled for safety. OCI error: {error}", failed=True)

    jobs = (jobs_data or {}).get("data", []) or []
    apply_jobs: list[dict[str, Any]] = []
    for job in jobs:
        operation = job.get("operation")
        if not operation:
            details = field(job, "job-operation-details", "job_operation_details") or {}
            operation = details.get("operation") if isinstance(details, dict) else None
        if str(operation or "").upper() == "APPLY":
            apply_jobs.append(job)

    apply_jobs.sort(key=lambda item: str(field(item, "time-created", "time_created") or ""), reverse=True)

    for job in apply_jobs:
        state = str(field(job, "lifecycle-state", "lifecycle_state") or "UNKNOWN").upper()
        if state in ACTIVE_STATES:
            job_id = job.get("id", "unknown")
            print(f"An Apply job is already active ({state}; {job_id}). No duplicate job will be created.")
            return

    latest = apply_jobs[0] if apply_jobs else None
    if latest:
        latest_state = str(field(latest, "lifecycle-state", "lifecycle_state") or "UNKNOWN").upper()
        latest_id = str(latest.get("id") or "")

        if latest_state == "SUCCEEDED":
            stop(
                "The latest Apply job succeeded, but no instance with the configured display name was found. "
                "Automation is disabled to avoid duplicate or unsafe provisioning. Inspect the stack state and job logs manually.",
                failed=True,
            )

        if latest_state == "FAILED":
            if not latest_id:
                stop("The latest Apply job is FAILED but its job ID is missing. Manual review is required.", failed=True)
            logs_data, error = run_oci([
                "resource-manager", "job", "get-job-logs",
                "--job-id", latest_id,
                "--all",
            ])
            if error:
                stop(f"Could not read logs for failed Apply job {latest_id}. Automation disabled. OCI error: {error}", failed=True)
            entries = (logs_data or {}).get("data", []) or []
            messages = "\n".join(
                str(entry.get("message", ""))
                for entry in entries
                if isinstance(entry, dict)
            )
            if not capacity_error(messages):
                stop(
                    f"The latest Apply job ({latest_id}) failed, but its logs do not clearly identify a capacity shortage. "
                    "Automation is disabled rather than retrying a possible configuration, IAM, quota, or networking error.",
                    failed=True,
                )
            print(f"The latest Apply job ({latest_id}) failed because of a recognized capacity message. A new attempt is allowed.")

        elif latest_state in {"CANCELED", "CANCELLED", "CANCELING"}:
            stop(
                f"The latest Apply job is {latest_state}. Automation is disabled for manual review; it will not assume this was a capacity failure.",
                failed=True,
            )
        elif latest_state not in {"FAILED", "SUCCEEDED"}:
            stop(
                f"The latest Apply job has an unrecognized state ({latest_state}). Automation is disabled for safety.",
                failed=True,
            )

    if os.environ.get("OCI_RETRY_DRY_RUN", "false").strip().lower() in {"1", "true", "yes", "on"}:
        print("DRY RUN: all read-only checks passed. No Apply job was created.")
        print("Set the manual workflow input dry_run=false to start immediately, or let the scheduled run start it.")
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
        stop(f"Could not create the Resource Manager Apply job. Automation disabled for safety. OCI error: {error}", failed=True)

    data = (created or {}).get("data", {}) or {}
    job_id = data.get("id", "unknown")
    state = field(data, "lifecycle-state", "lifecycle_state") or "ACCEPTED"
    print(f"Apply job submitted: {job_id} (state: {state}). The next scheduled run will check its status before doing anything else.")


if __name__ == "__main__":
    main()
