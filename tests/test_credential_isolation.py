from types import SimpleNamespace

import pytest

from deploy.verify_credential_isolation import (
    require_distinct,
    require_single_project,
    storage,
    vault,
)


def test_direct_secret_assignment_outside_project_is_rejected(monkeypatch):
    results = iter(
        [
            SimpleNamespace(returncode=0, stdout='[{"id":"app"}]'),
            SimpleNamespace(returncode=0, stdout='[{"projectId":"backup"}]'),
        ]
    )
    monkeypatch.setattr("deploy.verify_credential_isolation.invoke", lambda *args: next(results))
    with pytest.raises(ValueError, match="out_of_project_secret_access"):
        vault("synthetic", "app", set())


def test_shared_or_extra_projects_are_not_isolated():
    require_single_project([{"id": "app"}], "app")
    for projects in [[], [{"id": "backup"}], [{"id": "app"}, {"id": "backup"}]]:
        with pytest.raises(ValueError):
            require_single_project(projects, "app")
    with pytest.raises(ValueError):
        require_distinct({"S3_ACCESS_KEY": "same"}, {"S3_ACCESS_KEY": "same"})


@pytest.mark.parametrize(
    "code,error,passes",
    [
        (1, "AccessDenied", True),
        (0, "", False),
        (1, "timeout", False),
        (1, "NoSuchBucket", False),
    ],
)
def test_only_explicit_cross_bucket_denial_is_accepted(monkeypatch, code, error, passes):
    results = iter([SimpleNamespace(returncode=0), SimpleNamespace(returncode=code, stderr=error)])
    monkeypatch.setattr("deploy.verify_credential_isolation.invoke", lambda *args: next(results))
    values = {"S3_ACCESS_KEY": "synthetic", "S3_SECRET_KEY": "synthetic"}
    if passes:
        storage(values, "https://example.invalid", "own", "other")
    else:
        with pytest.raises(ValueError):
            storage(values, "https://example.invalid", "own", "other")
