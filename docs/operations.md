# Operations

Run all commands on the approved Ubuntu 24.04 target from the exact tagged
checkout. `bizhubctl status` is read-only; mutations require root and, where
applicable, an exact approval string.

## Generic workers

Use the approved plan to select one optional process. Global background
loops stay disabled. No provider or group settings are needed for the
default installation. Keep all settings in root-only `/etc/bizhub/secrets.env`.
Re-plan after changing groups. Only their digest appears in the plan.

| Plan option | Required configuration and limits |
| --- | --- |
| `--worker off` | No consumer or paid model source. Use this for recovery. |
| `--worker cloud_duty_desk` | Same as `--cloud-duty agno_api`. Configure the selected model provider. Only the duty source is enabled. |
| `--worker collector` | Requires a compatible runtime, comma-separated `WECHAT_GROUPS` and the provisioned ingress identity. Only the wechat source is enabled. |
| `--worker generic_reader` | Same ingress requirements, independent reader identity and both `SUPERVISOR_CLIPROXY_BASE_URL` and `SUPERVISOR_CLIPROXY_API_KEY`. |
| `--worker health` | Requires a compatible runtime and the gateway identity. No paid source. |
| `duty_board_service` | Refused because the dedicated local tool host is absent. |

The current preview.3 images support only the duty adapter. Newer runtimes
use the registered single-role entry point. Missing prerequisites stop an
explicit request. The installer never starts every registered role.
Task, ingress, gateway and reader keys are provisioned separately. Duty
uses `ERPNEXT_DUTY_TASK_USER` and `ERPNEXT_DUTY_TASK_API_TOKEN` exclusively
for ledger access. The task identity can claim, ask and advise via a
comment on an open assignment. Keep its state volume intact when investigating
a pause. Check assignment, account and model access before retrying.
Ingress uses `ERPNEXT_INGRESS_USER` and `ERPNEXT_INGRESS_API_TOKEN`.
Only the reader adds `ERPNEXT_READER_AGENT_API_TOKEN` to this pair.

The company shares `/var/lib/bizhub-runtime/data/agent-team/` with the
selected worker. Runtime directories belong to 10001:10001. On a cold
empty installation the installer calls the image's usage initializer when
available. Upgrades, restarts and recovery never reset usage. Investigate
a missing or unreadable ledger before enabling a paid worker.
The approved `BIZHUB_GENERIC_LIMITS` allow 32,768 tokens per request.
Each source, sender, company and account has daily caps of 100 items,
64 MiB, 20 requests and 655,360 tokens with one concurrent operation.
Only the selected source is enabled. Mail stays off.

## Public image verification

The existing preview.3 pins retain their original verification path.
For a new image group, first reconcile the original build workflow, run,
attempt, merged source commit, successful checks, artifact identity and
whole download digest. Check the three tar files and manifest against the
build checksums. Require human review of the file list and scan results
before public transfer. Preserve the original build fields in
`install/manifest.json`. Pin its reviewed SHA-256 together with all three
public archive, OCI, configuration and local image identities and update
the bootstrap and plan pins together.

First rehearse on the disposable hosted Ubuntu runner using the reserved
synthetic company. A rehearsal cannot activate business access. After a
successful run, only a matching fixed public release tag signs the regenerated
`install/CHECKSUMS.sha256` and image manifest via `actions/attest`.
An empty dispatch tag rehearses without signing or publishing.
For signed groups, make GitHub CLI with attestation verification available
to the installer. It checks both subjects against the public repository,
release workflow, tag and commit before trusting build metadata. It then
checks archive bytes, OCI descriptors and layers, the loaded image IDs
and the runtime's profile, worker factories and reader roles. Any mismatch
blocks switching. Build checksums alone do not establish public provenance.

## Verify and back up

On the Ubuntu 24.04 x86-64 target install the distribution's `restic` package.
Have the recovery owner confirm a separate failure domain, retention and access
on an existing S3 HTTPS or SFTP destination. DNS and routing checks alone
cannot establish physical independence. Keep a separate offline copy of the
repository password and host credentials. Never place them in the checkout,
application volumes, backups or command arguments.

Create /etc/bizhub/restic.env as root with mode 0600. Use plain key=value
lines. This example uses SFTP with pinned SSH host keys and noninteractive
key authentication. For S3 use `s3:https://objects.example.org/bucket/site`
and provision AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY in the protected file.

```ini
RESTIC_REPOSITORY=sftp:backup@vault.example.org:/srv/offsite/example
RESTIC_PASSWORD_FILE=/etc/bizhub/offsite-password
RECOVERY_OWNER=operations
FAILURE_DOMAIN=independent-vault
RETENTION=30-days
```

Set the password file to mode 0600. Initialize a **new** repository once
with `restic init` using that environment. Enforce retention at the destination.
The installer never prunes old snapshots. Install the following root-owned
units under /etc/systemd/system, using the verified checkout's absolute path.

`bizhub-backup.service`

```ini
[Unit]
Description=Encrypted BizHub recovery point
After=docker.service network-online.target
[Service]
Type=oneshot
ExecStart=/opt/bizhub-release/bizhubctl backup --label scheduled
TimeoutStartSec=3h
```

`bizhub-backup.timer`

```ini
[Unit]
Description=BizHub backup schedule
[Timer]
OnCalendar=*-*-* 00,12:00:00
Persistent=true
[Install]
WantedBy=timers.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now bizhub-backup.timer
sudo systemctl start bizhub-backup.service
sudo ./bizhubctl status
```

The service runs `bench backup --with-files`, snapshots the session database
with SQLite's backup API and records persistent volume state. It encrypts the
set through restic and checks the remote snapshot and repository. Monitor
`/backup-status.json` and the journal. The recovery point is the last captured
time, with an unknown gap after it. New business access expires after 24 hours.

`status` and `verify` compare both Docker metadata and the running container's
effective Linux cgroup v2 memory, additional swap, CPU, and PID limits with the
approved plan. Docker `--memory-swap` is a combined memory-plus-swap ceiling;
the plan's `swap_mib` and cgroup `memory.swap.max` are the additional swap
allowance. An unlimited, missing, unreadable, malformed, or mismatched cgroup
value is a failed verification even when `docker inspect` looks correct. Do not
hide drift by restarting the container with an ad hoc Docker command.

## Restore rehearsal and disaster recovery

Use a clean isolated host with the same verified installer and images, a new
approved plan for the same site and company, and all optional workers off. Supply only
the repository credentials and recovery materials. Never target an active site.

```bash
sudo ./bizhubctl restore --plan recovery.json --snapshot SNAPSHOT_ID \
  --approve restore:TARGET_PLAN_HASH:SNAPSHOT_ID
```

Recovery checks database, public/private attachments, site encryption,
company, schema, document and account evidence, conversations and budgets.
It reissues service credentials. The recovered instance stays isolated with
workers paused. Review the gap, external channel watermarks and outstanding
payments before authorizing single-instance cutover. A rehearsal is never
authority to start another writer. Only after independently fencing the failed writer, reconciling the gap and
configuring the recovery host's backup timer may the operator attest those
steps on that host with `restart --promote-recovery --approve
promote-fenced-reconciled:TARGET_PLAN_HASH:SNAPSHOT_ID`. The original writer
must stay fenced. Mail and external consumption remain paused pending review.

On the original host, after a verified drill
of its latest scheduled backup, approve business access explicitly.

```bash
sudo ./bizhubctl restart --accept-drill RECEIPT_ID --approve activate:CURRENT_PLAN_HASH:RECEIPT_ID
```

On synthetic sites only, `backup --rehearsal` and `restore --rehearsal` can
exercise a local simulation. Their receipts cannot enable live access.

## Update and rollback

```bash
sudo ./bizhubctl update --plan next-plan.json --approve EXACT_PLAN_HASH
sudo ./bizhubctl rollback --approve rollback:CURRENT_PLAN_HASH
```

Rollback switches one compatible program group and resource limits. Current
data and credentials stay in place. The sole automatic database restore is
inside an interrupted update before any writer reopens, after full, unchanged
readback of records, drafts, cancellations, correspondence, comments, files
and persistent state. Missing evidence or an incompatible schema leaves the
site restricted for forward repair. Never use an older backup as an undo button.

## Prebuilt customer-private image

A reviewed customer-owned build may create a derived image from the exact
public image, but `bizhubctl` does not accept an arbitrary source directory,
Dockerfile, registry tag, or build command. `plan` accepts only a local public
image plus its local derived image:

```bash
sudo ./bizhubctl plan \
  ... \
  --candidate-core-image sha256:<CORE_IMAGE_ID> \
  --candidate-image sha256:<DERIVED_IMAGE_ID> \
  --output private-plan.json
```

The plan binds both immutable image IDs, the public and private full commits,
the exact `bizhub-common` digest, extension mode, runtime Profile, and fixed
import names. It proves that the derived root filesystem starts with every
public layer and adds at least one private layer, while preserving the public
entrypoint, command, healthcheck, user, and exposed ports. Install and update
repeat the inspection immediately before apply. Supplying only one image,
changing the common digest, pruning either image, or retagging a different image
fails closed.

## Uninstall

`uninstall` prints a confirmation derived from the installed plan. It stops
and removes only the application container. `/etc/bizhub`, `/var/lib/bizhub`,
and `/var/backups/bizhub` remain. Permanent deletion is deliberately outside
this CLI and requires a separate, customer-owned retention decision.
