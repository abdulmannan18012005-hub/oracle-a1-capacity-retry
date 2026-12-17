# OCI A1 Capacity Retry Controller

This repository contains a GitHub Actions controller for one OCI Resource Manager stack.
It checks every five minutes (best effort) and submits at most one Apply job at a time. It retries only when the
latest Apply job's log clearly contains a recognized host-capacity error. It stops and
disables its workflow when an instance with the configured display name is found, when
an Apply succeeds without the expected instance being visible, or when a non-capacity
failure requires manual attention.

## Important safety notes

- This controller does **not** guarantee Oracle capacity will become available.
- GitHub scheduled runs can be delayed; scheduling is not an exact-time guarantee.
- The controller never edits the Terraform stack or its variables.
- The controller never runs `destroy`, deletes instances, or changes networking.
- The controller treats any instance with the configured display name as a stop condition,
  regardless of lifecycle state. Review an existing TERMINATED instance manually.
- The controller fails closed on unknown errors; it does not endlessly retry IAM, quota,
  Terraform, image, subnet, or other configuration failures.
- Use a dedicated non-administrator OCI user and narrowly scoped IAM group/policies.
- Never commit the OCI private key, state files, or Terraform credentials to this repository.

## GitHub Actions setup

Create these repository **Secrets**:

- `OCI_USER_OCID`
- `OCI_TENANCY_OCID`
- `OCI_FINGERPRINT`
- `OCI_PRIVATE_KEY_B64` (base64-encoded PEM private key)
- `OCI_STACK_OCID`
- `OCI_COMPARTMENT_OCID`

Create these repository **Variables**:

- `OCI_REGION` (for example `ap-singapore-1`)
- `OCI_INSTANCE_DISPLAY_NAME` (for example `my-a1-instance`)

After adding the files to the default branch, run the workflow manually once from the Actions tab with `dry_run=true` (the default). This performs read-only checks and does not create an instance. To start provisioning immediately, run it again with `dry_run=false`. Otherwise, the next scheduled run will submit the first Apply job. The recurring schedule runs every five minutes (`2-59/5 * * * *`, at minutes 2, 7, 12, ..., 57 of each hour).

## OCI permissions expected

For a dedicated group in the default identity domain, the intended policy scope is:

```text
Allow group a1-retry-automation to use orm-stacks in tenancy
Allow group a1-retry-automation to read orm-jobs in tenancy
Allow group a1-retry-automation to manage orm-jobs in tenancy where all {target.stack.id = <STACK_OCID>, target.job.operation = 'APPLY'}
Allow group a1-retry-automation to read instance-family in tenancy
```

Replace `<STACK_OCID>` with the stack OCID (without angle brackets). Attach this policy at
 the root compartment/tenancy. These statements allow stack use, APPLY job management only
 for the named stack, and read access to Compute instances for existence checking. Because
 the stack/instance is currently in the root compartment, the Compute read permission is
 tenancy-wide. A dedicated automation user should not belong to the Administrators group.

The separate `read orm-jobs` statement is required by the controller to inspect job lists and read job logs; the conditional `manage orm-jobs` statement limits job creation/management to APPLY jobs for the specified stack. Review the policy in OCI before use.

## Workflow behavior

1. If a matching Compute instance exists, disable the workflow.
2. If an Apply job is active, wait for the next scheduled run.
3. If no Apply job exists, submit one Apply job using `AUTO_APPROVED`.
4. If the latest Apply failed with a recognized capacity message, submit one new attempt.
5. If the latest Apply failed for any other or unclear reason, disable the workflow and require manual review.
6. If an Apply succeeded but the matching instance is not visible, disable the workflow and require manual review.

This is a best-effort capacity retry mechanism, not an Oracle capacity reservation or a guaranteed allocation service.


## Five-minute schedule and GitHub billing

The schedule is `2-59/5 * * * *` (minutes 2, 7, 12, ... 57 each hour). GitHub documents five minutes as the shortest supported schedule interval. Runs are best effort and may be delayed.

For a five-minute schedule there can be about 8,640 runs in a 30-day month. Standard GitHub-hosted runners are free for public repositories; private repositories consume the account's included Actions compute quota and may incur charges after it is exhausted. If choosing a public repository to avoid standard-runner charges, keep all OCI identifiers and credentials in GitHub **Secrets** (not variables or committed files), and do not add untrusted pull-request workflows. The workflow source will be public. GitHub may automatically disable scheduled workflows in public repositories after 60 days without repository activity, so monitor its enabled status.

This package is a starter controller, not a one-click OCI setup. You must still create the OCI automation group/user/API key and IAM policy, create the GitHub repository, configure its secrets/variables, and perform the dry-run manually. Do not set `dry_run=false` until the read-only test passes and the intended stack/compartment have been verified.
