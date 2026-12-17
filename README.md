# OCI A1 Capacity Retry Controller

This repository contains a GitHub Actions controller for a single OCI Resource Manager stack.
It polls every five minutes (best effort), validates stack and instance state, and submits at most one `APPLY` job at a time **only when live provisioning is explicitly enabled**.

## Safety Guarantees

- **Dual-switch live-provisioning guard:** A real OCI Resource Manager `APPLY` job can be submitted **only** when both `dry_run=false` **and** repository variable `OCI_ENABLE_APPLY=true` are set.
- **Read-only by default:** Scheduled runs (`schedule`) and missing/false `OCI_ENABLE_APPLY` values never create an Apply job. Manual runs default to `dry_run=true`, and `OCI_RETRY_DRY_RUN` fails safe to `true` whenever missing, empty, or invalid (only explicit `false`, `0`, `no`, or `off` permits non-dry-run mode).
- **Missing-credential & auth-error protection:** Missing secrets/variables and temporary authentication, authorization, configuration, or API/network errors fail safely (`exit 1`) **without** disabling the scheduled workflow. Missing or malformed OCI response data (stack state, Compute instance list, Resource Manager job list/logs) or incomplete job metadata also fail closed without submitting Apply.
- **Duplicate-instance & active-job protection:** Any existing Compute instance matching `OCI_INSTANCE_DISPLAY_NAME` (in any lifecycle state) stops further Apply attempts and disables the workflow on non-dry runs. Any active Apply job (`ACCEPTED`, `IN_PROGRESS`, `CANCELING`) prevents duplicate submissions.
- **Fail-closed retry logic:** Only recognized OCI capacity messages (`out of host capacity`, `out of capacity`, `insufficient capacity`, `host capacity is unavailable`, `capacity temporarily unavailable`) qualify for another retry. Ambiguous outcomes (e.g. `SUCCEEDED` with no matching VM, `CANCELED`, or non-capacity failures such as IAM/quota/Terraform errors) disable the workflow for manual review (during non-dry runs).
- **Non-destructive:** Never edits the Terraform stack or variables, never changes instance shape/OCPU/RAM/image/networking/SSH, and never runs `destroy`.

---

## GitHub Actions Setup

Configure the following in **GitHub Repository → Settings → Secrets and variables → Actions**.

### Repository Secrets

Create all 6 **Secrets** (never place OCIDs or keys in committed files or normal variables):

- `OCI_USER_OCID` — Dedicated automation user OCID
- `OCI_TENANCY_OCID` — OCI tenancy OCID
- `OCI_FINGERPRINT` — API signing key fingerprint
- `OCI_PRIVATE_KEY_B64` — Base64-encoded PEM API signing private key (never commit or share)
- `OCI_STACK_OCID` — Target OCI Resource Manager stack OCID
- `OCI_COMPARTMENT_OCID` — Target compartment OCID where the stack and instance live

### Repository Variables

Create these **Variables**:

- `OCI_REGION` — OCI region identifier (for example `ap-singapore-1`)
- `OCI_INSTANCE_DISPLAY_NAME` — Exact Compute instance display name created by your stack (for example `my-a1-instance`)
- `OCI_ENABLE_APPLY` — Safety switch controlling live Apply submissions. Set to `false` initially (default expected value: `false`).

---

## Live-Provisioning Safety Switch (`OCI_ENABLE_APPLY`)

| Trigger / `dry_run` | `OCI_ENABLE_APPLY` | Behavior |
|---|---|---|
| Manual (`dry_run=true`) | `false`, unset, or `true` | **Read-only dry run.** Reads stack, checks VM existence, checks job history/logs, reports retry eligibility. Never submits Apply and never disables the workflow. |
| Scheduled (`schedule`) or Manual (`dry_run=false`) | `false` or unset | **Read-only check.** Performs all checks and logs `LIVE APPLY DISABLED`; never submits Apply. |
| Scheduled (`schedule`) or Manual (`dry_run=false`) | `true` | **Live retry mode.** Submits at most one `AUTO_APPROVED` Apply job if no VM exists, no Apply is active, and either no Apply exists yet or the latest Apply failed with a recognized capacity error. |

### 1. Run a safe manual dry run

1. Ensure `OCI_ENABLE_APPLY` is `false` (or unset).
2. Open **Actions → OCI A1 Capacity Retry → Run workflow**.
3. Leave `dry_run` checked (`true`) and click **Run workflow**.
4. Confirm the run authenticates, reads the stack, checks Compute instances, inspects Resource Manager jobs, and logs `DRY RUN (dry_run=true): all read-only checks passed.`

### 2. Deliberately enable live provisioning

Only after your manual `dry_run=true` run passes and you have verified the target stack, compartment, and IAM policies:

1. Open **Settings → Secrets and variables → Actions → Variables**.
2. Set `OCI_ENABLE_APPLY` to `true`.
3. Either wait for the next five-minute scheduled run (`2-59/5 * * * *`) or manually run **OCI A1 Capacity Retry** with `dry_run` unchecked (`false`).

### 3. Disable live provisioning again

To immediately stop live Apply submissions at any time:

- Set repository variable `OCI_ENABLE_APPLY` back to `false` (scheduled runs return to read-only mode), **or**
- Disable the workflow in **Actions → OCI A1 Capacity Retry → `...` → Disable workflow**.

---

## Least-Privilege OCI IAM Permissions

Use a dedicated, non-administrator OCI user in a dedicated IAM group (for example `a1-retry-automation`). Never add this user to the `Administrators` group.

### Why `inspect instance-family` is NOT sufficient

Per Oracle's *Details for the Core Services* IAM reference, the Compute `ListInstances` API (`oci compute instance list`) requires the **`INSTANCE_READ`** permission, which maps to the **`read`** verb (`inspect` only covers `INSTANCE_INSPECT`, which cannot list instances because `ListInstances` returns user-provided metadata). To keep privileges minimal, grant `read instances` rather than `read instance-family` (which also grants read access to images, console histories, and volume attachments).

### Phase 1: Read-Only Policy (for Dry-Run Validation)

Attach at the target compartment (or `in tenancy` only if your stack/instance reside in the root compartment):

```text
Allow group a1-retry-automation to read orm-stacks in compartment <COMPARTMENT_NAME>
Allow group a1-retry-automation to read orm-jobs in compartment <COMPARTMENT_NAME>
Allow group a1-retry-automation to read instances in compartment <COMPARTMENT_NAME>
```

### Phase 2: Live Apply Policy (when enabling `OCI_ENABLE_APPLY=true`)

Replace `<COMPARTMENT_NAME>` with your compartment name (or use `in tenancy` only if your resources are in the root compartment) and replace `<STACK_OCID>` with your stack OCID inside **single quotation marks** (required by OCI policy syntax):

```text
Allow group a1-retry-automation to use orm-stacks in compartment <COMPARTMENT_NAME>
Allow group a1-retry-automation to read orm-jobs in compartment <COMPARTMENT_NAME>
Allow group a1-retry-automation to manage orm-jobs in compartment <COMPARTMENT_NAME> where all {target.stack.id = '<STACK_OCID>', target.job.operation = 'APPLY'}
Allow group a1-retry-automation to read instances in compartment <COMPARTMENT_NAME>
```

### Official OCI Policy Limitations & Notes

1. **`use orm-stacks` cannot be scoped by `target.stack.id`:** Per Oracle's *Details for Resource Manager*, `target.stack.id` and `target.job.operation` are supported variables for the `orm-jobs` resource type only. `CreateJob` requires both `ORM_JOB_MANAGE` (`manage orm-jobs`) and `ORM_STACK_USE` (`use orm-stacks`), so `use orm-stacks` applies at the compartment (or tenancy) scope while job creation/management is strictly locked to `target.stack.id = '<STACK_OCID>'` and `target.job.operation = 'APPLY'`.
2. **Separate `read orm-jobs` is required:** Oracle's *Securing Resource Manager* documentation notes that an unconditional `read orm-jobs` statement is required for `ListJobs` and `GetJobLogs`, because the conditional `manage orm-jobs` statement uses variables (`target.job.operation`) that do not apply to read/list calls.
3. **Target infrastructure permissions for Terraform Apply:** Resource Manager runs Terraform `APPLY` using the calling user's IAM permissions. Therefore, during live provisioning, the automation group also needs least-privilege permissions in the target compartment for the resources managed by your Terraform stack (for example `manage instance-family`, `use virtual-network-family`, or `manage volume-family` scoped strictly to `<COMPARTMENT_NAME>`—never tenancy-wide `Administrators`). Test Phase 1 dry-run first before adding Apply permissions.

### Official Oracle Documentation References

- [Details for Resource Manager (IAM Policy Reference)](https://docs.oracle.com/en-us/iaas/Content/Identity/Reference/resourcemanagerpolicyreference.htm)
- [Securing Resource Manager (IAM Policies)](https://docs.oracle.com/en-us/iaas/Content/Security/Reference/resourcemanager_security.htm)
- [Details for the Core Services (Compute `instances` / `ListInstances`)](https://docs.oracle.com/en-us/iaas/Content/Identity/Reference/corepolicyreference.htm)
- [OCI IAM Policy Syntax & Conditions](https://docs.oracle.com/en-us/iaas/Content/Identity/Concepts/policysyntax.htm)

---

## Five-Minute Schedule & GitHub Actions Usage

- **Cron expression:** `2-59/5 * * * *` (minutes 2, 7, 12, ..., 57 of every hour UTC). Five minutes is the shortest schedule interval supported by GitHub Actions.
- **Best-effort execution:** GitHub Actions scheduled runs are queued on a best-effort basis and can be delayed during periods of high load; exact-minute execution is not guaranteed.
- **Overlap protection:** `concurrency.group: oracle-a1-capacity-retry` with `cancel-in-progress: false` ensures at most one job executes at a time without cancelling an in-flight controller run.
- **Fast execution & caching:** Required secrets/variables are validated before installing OCI CLI, and `~/.cache/oci-cli-venv` is cached with `actions/cache@v4` so cached runs avoid reinstalling `oci-cli` on every five-minute poll (~15–30 seconds typical runtime when cached vs ~60–90 seconds on a cold cache).
- **Estimated usage:** Up to ~12 runs/hour, ~288 runs/day, and ~8,640 runs per 30-day month if left running continuously.
  - **Public repository:** Standard GitHub-hosted `ubuntu-latest` runner minutes are free and unmetered. Keep all OCI identifiers and keys strictly in GitHub **Secrets** and never add untrusted `pull_request` workflows.
  - **Private repository:** Consumes included Actions minutes (2,000 minutes/month on GitHub Free) — at ~0.25–0.5 min/run cached, 8,640 runs would use ~2,160–4,320 minutes/month and exceed the Free tier quota.
  - **Cache & inactivity limits:** GitHub enforces a 10 GB per-repository cache limit (the OCI CLI venv cache is well below this, around ~200–350 MB) and automatically disables scheduled workflows in public repositories after **60 days** without repository activity.

---

## Local Validation & Unit Tests

Run the mocked unit test suite locally (no OCI credentials or network calls required):

```bash
python -B -m unittest discover -s tests -v
```
