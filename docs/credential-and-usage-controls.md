# Credential isolation and provider usage controls

Status: code prepared from develop; live credential replacement is deferred by the
owner. Existing production credentials must remain valid until the staged rotation
below passes. This document does not assert that the existing accounts are isolated.

## Shared paid-call budgets

Production reservations are stored in PostgreSQL, independently of Redis admission
quotas, job budgets and telemetry. Before sending a Serper or Sarvam request, the
client commits one reservation to both its UTC calendar-day and calendar-month
windows. Atomic conditional updates prevent concurrent workers from overspending
the same allowance. If either window is full, both changes roll back. Store errors
fail closed before a provider request is sent.

Owner-approved defaults:

| Provider | Calls / UTC day | Calls / UTC calendar month |
| --- | ---: | ---: |
| Serper | 100 | 2,000 |
| Sarvam | 1,000 | 20,000 |

Set `PROVIDER_LIMITS` in `/etc/travel-scam/production.env` (exported as
`APP_PROVIDER_LIMITS`) to override. Zero for either period stops new calls to that
provider. Example:

```dotenv
PROVIDER_LIMITS='{"serper_per_day":100,"serper_per_month":2000,"sarvam_per_day":1000,"sarvam_per_month":20000}'
```

Budgets apply to production workers, background report processing and the repository's
operator discovery/research/resolution commands when `APP_ENVIRONMENT=production`.
They remain active even if `APP_OPERATIONS.enabled` is false. Local/test environments
do not consume these production quotas. Never run production jobs with a local/test
environment setting. External scripts or anyone holding provider keys can bypass
application controls; provider-dashboard caps/prepaid balance are independent backstops.

Every attempted call counts, including HTTP errors, interrupted or timed-out
requests. No automatic refund is made because billing may already have occurred.
A crash after reservation but before transmission may waste allowance, safely.
The same database retains counts across process restarts and Redis loss; restoring
an older database backup may roll back counts and requires reconciliation before
paid calls are re-enabled. Never delete budget rows for the active month to reset usage.

These are **call caps, not a guaranteed currency spending cap**. Sarvam prompt/output
size limits remain in force; billing, tokenization, Serper credits and pricing are
provider-controlled. No automatic retries are added. Existing findings/evidence and
read-only polling do not reserve calls. When a limit is reached, provider results
carry `provider_budget_exhausted` and zero requests; storage failures use
`provider_budget_unavailable`. Research retains its normal partial/incomplete
handling rather than fabricating findings. The private Operations response exposes
current-month reservation rows under `provider_reservations`, with no prompts,
credentials or user identifiers.

Existing shared HTTP, report and research admission limits stay in place. These
are anonymous global allowances, not per-person fairness: a hostile user can exhaust
the shared allowance. Do not treat ChatGPT proxy IPs as unique end users or trust
arbitrary forwarded headers. This change bounds provider use without adding identity
collection. Provider keys and the private admin token remain unavailable to public clients.

## Provision separately scoped credentials

1. Create `travel-scam-app` and `travel-scam-backup` Bitwarden machine accounts.
   Each must have **Can read** on its own project only. Remove other project access,
   direct secret assignments outside that project and write grants. Separate access
   tokens for the same broad machine account do not isolate permissions.
2. Create two R2 credentials with **Object Read & Write**, each restricted to one
   bucket: app → `travel-scam-objects-prod`; backup → `travel-scam-backups-prod`.
   Do not grant account/bucket administration. Backups need object access for upload
   and restore verification. This permission still allows deletion inside its own
   bucket; it is not immutable backup protection.
3. Put each R2 access/secret pair in its matching Bitwarden project as
   `S3_ACCESS_KEY` / `S3_SECRET_KEY` (existing `R2_ACCESS` / `R2_SECRET` aliases are
   supported, but do not retain both names for one required field).
4. Retain provider keys/database/admin secrets only in the app project. Retain the
   backup passphrase in the backup project and an independent recovery copy.

Official scope guidance: [Bitwarden machine accounts](https://bitwarden.com/help/machine-accounts/)
and [Cloudflare R2 authentication](https://developers.cloudflare.com/r2/api/tokens/).

For the later assisted rotation, the ignored local `.env` names are
`BWS_APP_ACCESS_TOKEN`, `BWS_BACKUP_ACCESS_TOKEN`, `R2_APP_ACCESS`, `R2_APP_SECRET`,
`R2_BACKUP_ACCESS`, `R2_BACKUP_SECRET`. Do not commit or paste values into chat.

## Staged verification and rotation

Prepare new root-owned token files with mode 0600 on the host without overwriting
the current `/etc/travel-scam/app-machine-token` or `backup-machine-token` files.
Updating the project's R2 secrets affects the next export; keep the old R2
credentials active so already-running containers continue to work. Schedule the
change away from nightly backup execution, and retain a protected rollback copy.

From the repository/release root, run:

```sh
sudo python3 -m deploy.verify_credential_isolation \
  --app-token /etc/travel-scam/app-machine-token.next \
  --backup-token /etc/travel-scam/backup-machine-token.next \
  --app-project APP_PROJECT_UUID --backup-project BACKUP_PROJECT_UUID \
  --endpoint https://ACCOUNT_ID.r2.cloudflarestorage.com
```

This uses `bws` and AWS CLI, checks required keys without printing values, and
requires exact own-project visibility, no out-of-project secrets, distinct R2
access keys, own-bucket listing success and cross-bucket `AccessDenied`. An empty
result, timeout, missing bucket or DNS error is not accepted as proof of isolation.
The read-only probe cannot prove the absence of write grants in Bitwarden or R2
bucket-administration privileges: verify those assignments in the provider UI.
It also does not prove write access; that is validated by the following roundtrips.

After preflight, install the staged token files with root ownership/mode 0600,
reactivate the approved release to export new app secrets, and verify readiness
plus an own-bucket synthetic object put/get/delete. Run encrypted backup and the
isolated restore verification using the new backup credentials. Verify cross-bucket
denials again. Only then revoke the old broad machine/R2 credentials and remove
obsolete protected local copies. Revocation is a separate explicit final step;
the verifier never performs it. If any check fails, preserve old credentials and
restore the prior configuration instead of revoking the rollback path.

The app and backup still share a VPS/root administrator. Credential scoping reduces
application-level blast radius, not the impact of a compromised root account.
