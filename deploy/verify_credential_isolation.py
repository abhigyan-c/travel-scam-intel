"""Read-only preflight for separately provisioned vault and R2 credentials.

Does not install, rotate or revoke credentials. Requires bws and AWS CLI. Prints
only fixed status messages; captured provider responses and secret values stay private.
"""

import argparse
import json
import os
import subprocess
from pathlib import Path
from uuid import UUID

from deploy.export_secrets import APP_KEYS, BACKUP_KEYS, select_secrets


def invoke(command, environment):
    return subprocess.run(
        command, env=environment, capture_output=True, text=True, timeout=60, check=False
    )


def require_single_project(payload, expected):
    if {item["id"] for item in payload} != {expected}:
        raise ValueError("machine_account_project_scope_not_isolated")


def require_distinct(app, backup):
    if app["S3_ACCESS_KEY"] == backup["S3_ACCESS_KEY"]:
        raise ValueError("shared_storage_credential")


def vault(token, project, required):
    environment = {**os.environ, "BWS_ACCESS_TOKEN": token}
    result = invoke(["bws", "project", "list"], environment)
    if result.returncode:
        raise ValueError("vault_project_check_failed")
    require_single_project(json.loads(result.stdout), project)
    # Include directly assigned secrets too, not only project-filtered results.
    result = invoke(["bws", "secret", "list"], environment)
    if result.returncode:
        raise ValueError("vault_read_failed")
    secrets = json.loads(result.stdout)
    if any(item.get("projectId") != project for item in secrets):
        raise ValueError("out_of_project_secret_access")
    return select_secrets(secrets, required)


def storage(values, endpoint, own, other):
    environment = {
        **os.environ,
        "AWS_ACCESS_KEY_ID": values["S3_ACCESS_KEY"],
        "AWS_SECRET_ACCESS_KEY": values["S3_SECRET_KEY"],
        "AWS_DEFAULT_REGION": "auto",
        "AWS_EC2_METADATA_DISABLED": "true",
    }
    environment.pop("AWS_SESSION_TOKEN", None)
    command = [
        "aws",
        "--endpoint-url",
        endpoint,
        "--no-paginate",
        "s3api",
        "list-objects-v2",
        "--max-keys",
        "1",
    ]
    if invoke(command + ["--bucket", own], environment).returncode:
        raise ValueError("own_bucket_read_failed")
    denied = invoke(command + ["--bucket", other], environment)
    # A timeout, DNS failure or nonexistent bucket does not prove isolation.
    if denied.returncode == 0 or "AccessDenied" not in denied.stderr:
        raise ValueError("cross_bucket_denial_not_verified")


def verify(args):
    UUID(args.app_project)
    UUID(args.backup_project)
    if args.app_project == args.backup_project or args.app_bucket == args.backup_bucket:
        raise ValueError("separate_projects_and_buckets_required")
    tokens = []
    for path in (args.app_token, args.backup_token):
        if os.name == "posix" and path.stat().st_mode & 0o077:
            raise ValueError("token_file_permissions_too_broad")
        token = path.read_text(encoding="utf-8").strip()
        if not token:
            raise ValueError("empty_token")
        tokens.append(token)
    if tokens[0] == tokens[1]:
        raise ValueError("shared_machine_token")
    app = vault(tokens[0], args.app_project, APP_KEYS)
    backup = vault(tokens[1], args.backup_project, BACKUP_KEYS)
    require_distinct(app, backup)
    storage(app, args.endpoint, args.app_bucket, args.backup_bucket)
    storage(backup, args.endpoint, args.backup_bucket, args.app_bucket)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app-token", type=Path, required=True)
    parser.add_argument("--backup-token", type=Path, required=True)
    parser.add_argument("--app-project", required=True)
    parser.add_argument("--backup-project", required=True)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--app-bucket", default="travel-scam-objects-prod")
    parser.add_argument("--backup-bucket", default="travel-scam-backups-prod")
    try:
        verify(parser.parse_args())
    except Exception:
        raise SystemExit(
            "Credential isolation verification failed; no credentials changed."
        ) from None
    print(
        "Project/bucket read isolation passed. Confirm read-only machine permissions in Bitwarden."
    )
    print("No credentials changed. Verify write paths and backup restore before revoking old keys.")


if __name__ == "__main__":
    main()
