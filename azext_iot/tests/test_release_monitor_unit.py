# coding=utf-8
# --------------------------------------------------------------------------------------------
# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License. See License.txt in the project root for license information.
# --------------------------------------------------------------------------------------------

from copy import deepcopy
import ast
import hashlib
import importlib.util
import json
from pathlib import Path
from unittest.mock import MagicMock, Mock
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from zipfile import ZipFile

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[2]
AUTOMATION = "a" * 40
SOURCE = "b" * 40
PROJECT = "9c543948-e573-4146-832a-bf16b1531204"


@pytest.fixture
def monitor(monkeypatch):
    monkeypatch.setenv("TESTPYTHONS", "3.13")
    monkeypatch.setenv("TESTMODE", "Integration tests")
    monkeypatch.setenv("MONITOR_PYTHONS", "3.13")
    spec = importlib.util.spec_from_file_location("release_monitor_unit", ROOT / "scripts/release_monitor.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def scheduled(monitor, monkeypatch):
    for name, value in {
        "BUILD_REASON": "Schedule", "SYSTEM_DEFINITIONID": "182", "BUILD_BUILDID": "900",
        "SYSTEM_COLLECTIONURI": "https://dev.azure.com/azureiotdevxp/",
        "SYSTEM_TEAMPROJECT": "aziotcli", "SYSTEM_TEAMPROJECTID": PROJECT,
        "SYSTEM_ACCESSTOKEN": "secret-offline-token",
        "SYSTEM_STAGEATTEMPT": "1", "SYSTEM_JOBATTEMPT": "1",
    }.items():
        monkeypatch.setenv(name, value)
    opener = Mock()
    monkeypatch.setattr(monitor, "build_opener", Mock(return_value=opener))
    return monitor, opener


def build_response(builds=None, *, value=None, headers=None, raw=None):
    builds = [] if builds is None else builds
    result = {"count": len(builds), "value": builds} if value is None else value
    response = MagicMock(status=200, headers=headers or {})
    response.__enter__.return_value = response
    response.read.return_value = raw if raw is not None else json.dumps(result).encode()
    return response


def active_build(number, status="inProgress"):
    return {"id": number, "definition": {"id": 182}, "project": {"id": PROJECT}, "status": status}


def test_scheduled_guard_queries_current_definition_without_redirects_or_writes(scheduled, capsys):
    monitor, opener = scheduled
    response = build_response([active_build(900), active_build(901)])
    opener.open.return_value = response
    monitor.main(["prepare"])
    request = opener.open.call_args.args[0]
    url = urlsplit(request.full_url)
    assert url.scheme == "https" and url.netloc == "dev.azure.com"
    assert url.path == "/azureiotdevxp/aziotcli/_apis/build/builds"
    assert parse_qs(url.query) == {
        "definitions": ["182"], "statusFilter": ["cancelling,inProgress,notStarted,postponed"],
        "queryOrder": ["queueTimeAscending"], "$top": ["1000"], "api-version": ["7.1"],
    }
    assert request.get_method() == "GET" and request.data is None
    assert request.get_header("Authorization") == "Bearer secret-offline-token"
    assert opener.open.call_args.kwargs == {"timeout": 60}
    response.read.assert_called_once_with(1024 * 1024 + 1)
    handler = monitor.build_opener.call_args.args[0]
    assert handler.redirect_request(None, None, 302, "", {}, "https://other.invalid") is None
    assert "secret" not in capsys.readouterr().out


@pytest.mark.parametrize("status", ["notStarted", "inProgress", "cancelling", "postponed"])
def test_scheduled_guard_rejects_older_active_build_including_manual_runs(scheduled, status):
    monitor, opener = scheduled
    opener.open.return_value = build_response([dict(active_build(899, status), reason="manual"), active_build(900)])
    with pytest.raises(RuntimeError, match="older active builds.*899.*refusing to provision"):
        monitor.main(["prepare"])


@pytest.mark.parametrize("attempt", ["SYSTEM_STAGEATTEMPT", "SYSTEM_JOBATTEMPT"])
@pytest.mark.parametrize("status", ["notStarted", "inProgress", "cancelling", "postponed"])
def test_scheduled_retry_rejects_newer_active_build(scheduled, monkeypatch, attempt, status):
    monitor, opener = scheduled
    monkeypatch.setenv(attempt, "2")
    opener.open.return_value = build_response([active_build(900), active_build(901, status)])
    with pytest.raises(RuntimeError, match="other active builds.*901.*refusing to provision"):
        monitor.main(["prepare"])


@pytest.mark.parametrize("attempt", ["SYSTEM_STAGEATTEMPT", "SYSTEM_JOBATTEMPT"])
def test_scheduled_retry_allows_only_the_current_build(scheduled, monkeypatch, attempt):
    monitor, opener = scheduled
    monkeypatch.setenv(attempt, "2")
    opener.open.return_value = build_response([active_build(900)])
    monitor.main(["prepare"])
    opener.open.assert_called_once()


@pytest.mark.parametrize("attempt", ["SYSTEM_STAGEATTEMPT", "SYSTEM_JOBATTEMPT"])
def test_scheduled_guard_requires_attempt_context(scheduled, monkeypatch, attempt):
    monitor, opener = scheduled
    monkeypatch.delenv(attempt)
    with pytest.raises(ValueError, match="positive stage/job attempts"):
        monitor.main(["prepare"])
    opener.open.assert_not_called()


@pytest.mark.parametrize("reason", ["Manual", "IndividualCI", "PullRequest", ""])
def test_manual_runs_never_query_or_require_overlap_token(scheduled, monkeypatch, reason):
    monitor, opener = scheduled
    monkeypatch.setenv("BUILD_REASON", reason)
    monkeypatch.delenv("SYSTEM_ACCESSTOKEN")
    monkeypatch.delenv("SYSTEM_STAGEATTEMPT")
    monkeypatch.delenv("SYSTEM_JOBATTEMPT")
    monitor.main(["prepare"])
    opener.open.assert_not_called()


@pytest.mark.parametrize("name,value", [
    ("SYSTEM_ACCESSTOKEN", ""), ("SYSTEM_ACCESSTOKEN", "$(System.AccessToken)"),
    ("SYSTEM_ACCESSTOKEN", "secret\ninvalid"), ("SYSTEM_DEFINITIONID", "not-an-id"),
    ("BUILD_BUILDID", "0"), ("SYSTEM_TEAMPROJECTID", "another-project"),
    ("SYSTEM_COLLECTIONURI", "https://dev.azure.com/other/"),
    ("SYSTEM_TEAMPROJECT", "other"),
    ("SYSTEM_STAGEATTEMPT", "0"), ("SYSTEM_STAGEATTEMPT", "$(System.StageAttempt)"),
    ("SYSTEM_JOBATTEMPT", "-1"), ("SYSTEM_JOBATTEMPT", "invalid"),
])
def test_scheduled_guard_requires_current_project_identity_and_token(scheduled, monkeypatch, name, value):
    monitor, opener = scheduled
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match="current aziotcli build context"):
        monitor.main(["prepare"])
    opener.open.assert_not_called()


@pytest.mark.parametrize("response", [
    build_response(),
    build_response([active_build(901)]),
    build_response(headers={"x-ms-continuationtoken": "next"}),
    build_response(raw=b"{" + b"x" * (1024 * 1024)),
    build_response(raw=b"invalid-json"),
    build_response(value=[]),
    build_response(value={"count": 1, "value": []}),
    build_response([active_build(901)] * 1000),
    build_response([active_build(901), active_build(901)]),
    build_response([dict(active_build(899), definition={"id": 183})]),
    build_response([dict(active_build(899), project={"id": "another-project"})]),
    build_response([active_build(899, "unknown")]),
])
def test_scheduled_guard_fails_closed_on_incomplete_or_untrusted_evidence(scheduled, response):
    monitor, opener = scheduled
    opener.open.return_value = response
    with pytest.raises((ValueError, RuntimeError), match="Scheduled overlap check"):
        monitor.main(["prepare"])


@pytest.mark.parametrize("error", [
    HTTPError("https://unused.invalid", 302, "secret", {}, None),
    HTTPError("https://unused.invalid", 403, "secret", {}, None),
    URLError("secret-offline-token"), TimeoutError("secret-offline-token"),
])
def test_scheduled_guard_fails_closed_without_logging_token(scheduled, error, capsys):
    monitor, opener = scheduled
    opener.open.side_effect = error
    with pytest.raises(RuntimeError, match="refusing to provision") as caught:
        monitor.main(["prepare"])
    assert "secret" not in str(caught.value) + capsys.readouterr().out
    assert opener.open.call_count == 1


def test_public_schedules_and_held_sovereign_wrappers_retain_full_test_defaults():
    active = {
        "branch-health": ("182", "30 0 * * *"),
        "branch-health-preview": ("183", "30 6 * * *"),
        "release-monitor": ("166", "30 12 * * *"),
        "release-monitor-preview": ("169", "30 18 * * *"),
    }
    held = {
        "branch-health-fairfax": ("184", "0 1 * * *"),
        "branch-health-fairfax-preview": ("185", "0 7 * * *"),
        "release-monitor-fairfax": ("170", "30 13 * * *"),
        "release-monitor-fairfax-preview": ("171", "30 19 * * *"),
        "release-monitor-mooncake": ("172", "30 2 * * *"),
        "release-monitor-mooncake-preview": ("173", "30 8 * * *"),
    }
    for name, (definition, cron) in {**active, **held}.items():
        text = (ROOT / f".azure-devops/{name}.yml").read_text()
        pipeline = yaml.safe_load(text)
        parameters = {item["name"]: item for item in pipeline["parameters"]}
        assert parameters["mode"]["default"] == "Integration tests"
        assert pipeline["trigger"] == pipeline["pr"] == "none"
        if name in active:
            schedule, = pipeline["schedules"]
            assert schedule["cron"] == cron
            assert schedule["branches"] == {"include": ["dev"]}
            assert schedule["always"] is True
            assert definition in schedule["displayName"]
        else:
            assert pipeline["schedules"] == []
            assert f'cron "{cron}"' in text and definition in text and "Held pending" in text
        if name.startswith("branch"):
            assert next(item["value"] for item in pipeline["variables"] if item.get("name") == "TestPythons") == "3.13"
            profile = next(item["parameters"] for item in pipeline["variables"] if "template" in item)
            services = profile["services"]
        else:
            assert parameters["pythonVersions"]["default"] == ["3.13"]
            services = parameters["services"]["default"]
        assert services == (["DPS", "HubControl", "HubData", "ADU", "ADR"] if name in active
                            else ["DPS", "HubControl", "HubData"])
    config = json.loads((ROOT / ".azure-devops/branch-health.json").read_text())
    assert config["sourceBranches"] == {"ga": "dev", "preview": "release/1.2.0-preview"}
    for catalog in ("branch-health", "release-monitors"):
        config = json.loads((ROOT / f".azure-devops/{catalog}.json").read_text())
        assert config["clouds"]["public"]["variables"]["AzureServiceConnection"] == "sc-iot-cli-public-it"
    profile = (ROOT / ".azure-devops/templates/integration-profile.yml").read_text()
    assert "value: sc-iot-cli-public-it" in profile and "aziotcli-sp-prime" not in profile


def release(version, extension="azure-iot", *, preview=False, draft=False):
    repository = "Azure/azure-iot-cli-extension" if extension == "azure-iot" else "Azure/azure-iot-ops-cli-extension"
    name = f"{extension.replace('-', '_')}-{version}-py3-none-any.whl"
    return {
        "id": 123, "tag_name": f"v{version}", "draft": draft, "prerelease": preview,
        "assets": [{
            "name": name, "digest": "sha256:" + "d" * 64,
            "browser_download_url": f"https://github.com/{repository}/releases/download/v{version}/{name}",
        }],
    }


@pytest.fixture
def manifest(monitor, mocker):
    mocker.patch.object(monitor, "tag_commit", return_value=SOURCE)
    return monitor.resolve("azure-iot", "public", "ga", AUTOMATION, [release("1.0.0")])


def profile(version, cloud="public"):
    return {
        "version": version, "milestone": ".".join(version.split(".")[:2]), "train": "stable",
        "template": "azext_edge/edge/providers/orchestration/template"
        + ("_fairfax" if cloud == "fairfax" else "") + ".py",
    }


def test_health_plan_forwards_python_and_region_selections(monitor, mocker, monkeypatch, tmp_path):
    mocker.patch.dict("sys.modules", {"release_monitor": monitor})
    spec = importlib.util.spec_from_file_location("monitor_plan_unit", ROOT / "scripts/release_monitor_adapter.py")
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    mocker.patch.object(adapter, "stage", return_value={"kind": "source"})
    automation = tmp_path / "automation"
    helpers = automation / "azext_iot/tests"
    helpers.mkdir(parents=True)
    (helpers / "_ado_pipeline.py").write_text("current protocol", encoding="utf-8")
    monitor.write_json(helpers / "ci_budgets.json", {})
    monitor.write_json(tmp_path / "source/azext_iot/tests/ci_budgets.json", {})
    monkeypatch.setattr(adapter, "ROOT", automation)
    plan = mocker.Mock(return_value=[])
    mocker.patch.object(adapter.runpy, "run_path", return_value={"plan": plan})
    for key, value in {
        "MONITOR_SERVICES": "DPS,HubControl", "MONITOR_PYTHONS": "3.10,3.13",
        "MONITOR_REGION": "westus2,eastus", "MONITOR_ENDPOINT": "public",
    }.items():
        monkeypatch.setenv(key, value)
    adapter.plan(tmp_path, tmp_path / "source")
    plan.assert_called_once_with(["DPS", "HubControl"], ["3.10", "3.13"], ["westus2", "eastus"], "public")
    assert (tmp_path / "source/azext_iot/tests/_ado_pipeline.py").read_text(encoding="utf-8") == "current protocol"


def test_frozen_storage_fixture_adaptation_preserves_auth_and_is_idempotent(monitor, mocker, tmp_path):
    mocker.patch.dict("sys.modules", {"release_monitor": monitor})
    spec = importlib.util.spec_from_file_location("storage_adapter", ROOT / "scripts/release_monitor_adapter.py")
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    path = tmp_path / "azext_iot/tests/helpers.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        'def command(name):\n'
        '    return (f"storage account create -n {name} "\n'
        '            "--allow-shared-key-access true --public-network-access Enabled")\n',
        encoding="utf-8",
    )
    changes = adapter.adapt_storage_fixtures(tmp_path)
    namespace = {}
    exec(compile(path.read_text(encoding="utf-8"), str(path), "exec"), namespace)  # pylint: disable=exec-used
    result = namespace["command"]("owned-storage")
    assert "--allow-blob-public-access false" in result
    assert "--allow-shared-key-access true --public-network-access Enabled" in result
    assert changes[0]["originalSha256"] != changes[0]["adaptedSha256"]
    assert adapter.adapt_storage_fixtures(tmp_path) == []


@pytest.mark.parametrize("cloud", ["public", "fairfax", "mooncake"])
def test_frozen_local_auth_timeout_adaptation_is_cloud_scoped_and_audited(monitor, mocker, tmp_path, cloud):
    mocker.patch.dict("sys.modules", {"release_monitor": monitor})
    spec = importlib.util.spec_from_file_location("timeout_adapter", ROOT / "scripts/release_monitor_adapter.py")
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    relative = "azext_iot/tests/dps/core/test_dps_disable_local_auth_int.py"
    path = tmp_path / relative
    path.parent.mkdir(parents=True)
    symbols = (
        "test_dps_create_disable_local_auth", "test_dps_update_disable_local_auth",
        "test_dps_disable_local_auth_dataplane",
    )
    original = "".join(
        f"@pytest.mark.timeout(600, func_only=False)\ndef {symbol}(fixture):\n    assert fixture == 600\n\n"
        for symbol in (*symbols, "test_unrelated")
    )
    path.write_text(original, encoding="utf-8")
    mocker.patch.object(monitor, "tag_commit", return_value=SOURCE)
    manifest = monitor.resolve("azure-iot", cloud, "ga", AUTOMATION, [release("1.0.0")])
    result = adapter.adapt_harness(tmp_path, manifest)
    changed = path.read_text(encoding="utf-8")
    if cloud == "fairfax":
        expected = original
        for symbol in symbols:
            expected = expected.replace(
                f"@pytest.mark.timeout(600, func_only=False)\ndef {symbol}(",
                f"@pytest.mark.timeout(1080, func_only=False)\ndef {symbol}(",
            )
        assert changed == expected
        change, = result["files"]
        assert change["path"] == relative and change["symbols"] == list(symbols)
        assert change["originalSha256"] == hashlib.sha256(original.encode()).hexdigest()
        assert change["adaptedSha256"] == hashlib.sha256(changed.encode()).hexdigest()
    else:
        assert changed == original and result["files"] == []
    assert adapter.adapt_harness(tmp_path, manifest)["files"] == []


@pytest.mark.parametrize("incompatible", [False, True])
def test_fairfax_timeout_adapter_preserves_current_budgets_and_rejects_changed_legacy_contract(
        monitor, mocker, tmp_path, incompatible):
    mocker.patch.dict("sys.modules", {"release_monitor": monitor})
    spec = importlib.util.spec_from_file_location("timeout_contract", ROOT / "scripts/release_monitor_adapter.py")
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    relative = "azext_iot/tests/dps/core/test_dps_disable_local_auth_int.py"
    original = (ROOT / relative).read_text(encoding="utf-8")
    if incompatible:
        original = original.replace(
            "@pytest.mark.timeout(_LOCAL_AUTH_TIMEOUT, func_only=False)",
            "@pytest.mark.timeout(600, func_only=True)",
        )
    path = tmp_path / relative
    path.parent.mkdir(parents=True)
    path.write_text(original, encoding="utf-8")
    if incompatible:
        with pytest.raises(ValueError, match="incompatible Fairfax timeout"):
            adapter.adapt_fairfax_timeouts(tmp_path)
    else:
        assert adapter.adapt_fairfax_timeouts(tmp_path) == []
    assert path.read_text(encoding="utf-8") == original


LEGACY_ADU_MARKER = (
    "pytestmark = pytest.mark.adu_infrastructure(\n"
    "    location=\"westus2\",\n"
    "    instance_count=1,\n"
    "    instance_diagnostics=True,\n"
    "    instance_diagnostics_user_storage=True)\n"
)


@pytest.mark.parametrize("source", ["legacy", "current", "changed", "missing"])
def test_adu_instance_timeout_adapter_adopts_current_marker_only_for_legacy_contract(
        monitor, mocker, tmp_path, source):
    mocker.patch.dict("sys.modules", {"release_monitor": monitor})
    spec = importlib.util.spec_from_file_location("adu_timeout_adapter", ROOT / "scripts/release_monitor_adapter.py")
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    relative = "azext_iot/tests/deviceupdate/test_adu_update_int.py"
    current = (ROOT / relative).read_text(encoding="utf-8")
    original = f"import pytest\n\n\n{LEGACY_ADU_MARKER}\n\ndef test_instance(fixture):\n    assert fixture\n"
    if source == "current":
        original = current
    elif source == "changed":
        original = original.replace("instance_count=1", "instance_count=2")
    path = tmp_path / relative
    if source != "missing":
        path.parent.mkdir(parents=True)
        path.write_text(original, encoding="utf-8")
    if source == "missing":
        assert adapter.adapt_adu_instance_timeout(tmp_path) == []
        return
    if source == "changed":
        with pytest.raises(ValueError, match="incompatible ADU"):
            adapter.adapt_adu_instance_timeout(tmp_path)
        assert path.read_text(encoding="utf-8") == original
        return
    result = adapter.adapt_adu_instance_timeout(tmp_path)
    changed = path.read_text(encoding="utf-8")
    if source == "current":
        assert result == [] and changed == original
        return
    marker, = [node for node in ast.parse(changed).body if isinstance(node, ast.Assign)]
    timeout = marker.value.elts[1]
    assert ast.unparse(timeout) == "pytest.mark.timeout(2700, func_only=False)"
    assert changed.replace(ast.get_source_segment(changed, marker), "") == original.replace(LEGACY_ADU_MARKER, "\n")
    change, = result
    assert change["path"] == relative and change["symbols"] == ["pytestmark"]
    assert change["originalSha256"] == hashlib.sha256(original.encode()).hexdigest()
    assert change["adaptedSha256"] == hashlib.sha256(changed.encode()).hexdigest()
    assert adapter.adapt_adu_instance_timeout(tmp_path) == []
    assert path.read_text(encoding="utf-8") == changed


def test_adu_instance_timeout_adapter_rejects_changed_current_marker(monitor, mocker, monkeypatch, tmp_path):
    mocker.patch.dict("sys.modules", {"release_monitor": monitor})
    spec = importlib.util.spec_from_file_location("adu_timeout_donor", ROOT / "scripts/release_monitor_adapter.py")
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    relative = "azext_iot/tests/deviceupdate/test_adu_update_int.py"
    monkeypatch.setattr(adapter, "ROOT", tmp_path / "automation")
    donor, source = adapter.ROOT / relative, tmp_path / "stage" / relative
    for path in (donor, source):
        path.parent.mkdir(parents=True)
    donor.write_text("pytestmark = [pytest.mark.timeout(2700)]\n", encoding="utf-8")
    source.write_text(LEGACY_ADU_MARKER, encoding="utf-8")
    with pytest.raises(ValueError, match="changed shape"):
        adapter.adapt_adu_instance_timeout(tmp_path / "stage")
    assert source.read_text(encoding="utf-8") == LEGACY_ADU_MARKER


@pytest.mark.parametrize("track,expected", [("ga", "1.0.1"), ("preview", "1.2.0b1")])
def test_select_published_track_without_drafts(monitor, mocker, track, expected):
    mocker.patch.object(monitor, "tag_commit", return_value=SOURCE)
    values = [
        release("1.0.0"), release("1.1.0b1", preview=True), release("9.0.0", draft=True),
        release("1.0.1"), release("1.2.0b1", preview=True),
    ]
    result = monitor.resolve("azure-iot", "public", track, AUTOMATION, values)
    assert result["release"]["version"] == expected
    assert result["testSourceCommit"] == SOURCE


def test_distinct_milestones_use_latest_cli_patch_and_cloud_profile(monitor, mocker):
    versions = {"2.11.1": "1.5.45", "2.11.0": "1.5.41", "2.10.0": "1.4.112", "2.9.0": "1.4.73", "2.7.0": "1.3.137"}
    commits = {f"v{version}": f"{index:040x}" for index, version in enumerate(versions, 1)}
    by_commit = {commits[f"v{version}"]: runtime for version, runtime in versions.items()}
    mocker.patch.object(monitor, "tag_commit", side_effect=lambda _, tag: commits[tag])
    mocker.patch.object(
        monitor, "runtime_profile",
        side_effect=lambda _, source, cloud: profile("1.5.46" if cloud == "fairfax" else by_commit[source], cloud),
    )
    releases = [release(version, "azure-iot-ops") for version in versions]
    latest = monitor.resolve("azure-iot-ops", "fairfax", "1.5", AUTOMATION, releases)
    previous = monitor.resolve("azure-iot-ops", "public", "1.4", AUTOMATION, releases)
    oldest = monitor.resolve("azure-iot-ops", "public", "1.3", AUTOMATION, releases)
    assert latest["release"]["version"] == "2.11.1"
    assert latest["runtime"]["version"] == "1.5.46"
    assert previous["release"]["version"] == "2.10.0"
    assert oldest["release"]["version"] == "2.7.0"
    with pytest.raises(ValueError, match="matching published release"):
        monitor.resolve("azure-iot-ops", "public", "1.2", AUTOMATION, releases)


def test_missing_fairfax_profile_stays_blocked_and_mooncake_is_rejected(monitor, mocker):
    values = [release(version, "azure-iot-ops") for version in ("2.11.1", "2.10.0", "2.7.0")]
    commits = {value["tag_name"]: f"{index:040x}" for index, value in enumerate(values, 1)}
    runtimes = dict(zip(commits.values(), ("1.5.45", "1.4.112", "1.3.137")))
    mocker.patch.object(monitor, "tag_commit", side_effect=lambda _, tag: commits[tag])
    mocker.patch.object(
        monitor, "runtime_profile",
        side_effect=lambda _, source, cloud: None if cloud == "fairfax" else profile(runtimes[source]),
    )
    result = monitor.resolve("azure-iot-ops", "fairfax", "1.4", AUTOMATION, values)
    assert result["runtime"] is None
    assert result["blockers"]
    monitor.validate_manifest(result)
    with pytest.raises(ValueError, match="not supported"):
        monitor.resolve("azure-iot-ops", "mooncake", "1.5", AUTOMATION, values)


def test_runtime_metadata_is_parsed_without_executing_release_code(monitor):
    source = (
        "raise RuntimeError('release code must not execute')\n"
        "blueprint = {'VERSIONS': {'iotOperations': '1.5.45'}, 'TRAINS': {'iotOperations': 'stable'}}\n"
    )
    assert monitor.parse_runtime_profile(source, "public") == profile("1.5.45")
    with pytest.raises(ValueError, match="stable bundled"):
        monitor.parse_runtime_profile(source.replace("'stable'", "'integration'"), "public")


def test_retry_retains_selection_and_rejects_missing_or_changed_history(monitor, manifest, tmp_path, mocker):
    monitor.write_json(tmp_path / "release-selection-1/manifest.json", manifest)
    discovery = mocker.patch.object(monitor, "resolve")
    assert monitor.frozen_manifest(tmp_path, "azure-iot", "public", "ga", AUTOMATION, 2) == manifest
    discovery.assert_not_called()
    with pytest.raises(ValueError, match="cannot rediscover"):
        monitor.frozen_manifest(tmp_path / "missing", "azure-iot", "public", "ga", AUTOMATION, 2)
    changed = deepcopy(manifest)
    changed["release"]["id"] = 456
    monitor.write_json(tmp_path / "release-selection-2/manifest.json", changed)
    with pytest.raises(ValueError, match="changed between attempts"):
        monitor.frozen_manifest(tmp_path, "azure-iot", "public", "ga", AUTOMATION, 3)


@pytest.mark.parametrize("url", [
    "http://github.com/Azure/release.whl", "https://github.com.evil.example/release.whl",
    "https://user:password@github.com/Azure/release.whl", "file:///tmp/release.whl",
])
def test_download_url_boundary(monitor, url):
    with pytest.raises(ValueError, match="approved"):
        monitor.validate_url(url)


def test_asset_requires_published_digest_and_expected_repository(monitor):
    asset = release("1.0.0")
    asset["assets"][0]["digest"] = None
    with pytest.raises(ValueError, match="missing its GitHub SHA256"):
        monitor.wheel_asset(asset, "azure-iot", "1.0.0")
    asset = release("1.0.0")
    asset["assets"][0]["browser_download_url"] = "https://github.com/other/repository/release.whl"
    with pytest.raises(ValueError, match="selected release"):
        monitor.wheel_asset(asset, "azure-iot", "1.0.0")


@pytest.fixture
def bundle(monitor, manifest, tmp_path):
    path = tmp_path / manifest["wheel"]["name"]
    package = "VERSION = '1.0.0'\n"
    with ZipFile(path, "w") as archive:
        archive.writestr("azext_iot/__init__.py", package)
        archive.writestr("azure_iot-1.0.0.dist-info/METADATA", "Name: azure-iot\nVersion: 1.0.0\n")
    manifest["wheel"]["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    source = tmp_path / "source/azext_iot"
    source.mkdir(parents=True)
    (source / "__init__.py").write_bytes(package.encode("utf-8"))
    (source / "tests").mkdir()
    (source / "tests/test_case_int.py").write_text("def test_case():\n    assert True\n", encoding="utf-8")
    monitor.write_json(tmp_path / "source.json", {
        "commit": SOURCE, "files": monitor.source_files(tmp_path / "source"),
    })
    manifest["sourceSha256"] = hashlib.sha256((tmp_path / "source.json").read_bytes()).hexdigest()
    monitor.write_json(tmp_path / "manifest.json", manifest)
    return tmp_path, manifest


def test_bundle_verification_survives_artifact_git_exclusion_and_rejects_changed_tests(monitor, bundle):
    directory, manifest = bundle
    assert monitor.verify_bundle(directory) == manifest
    (directory / "source/azext_iot/tests/test_case_int.py").write_text("changed", encoding="utf-8")
    with pytest.raises(ValueError, match="test source"):
        monitor.verify_bundle(directory)


def test_bundle_rejects_tampered_wheel_and_wrong_target(monitor, bundle):
    directory, manifest = bundle
    with pytest.raises(ValueError, match="requested cloudKey"):
        monitor.verify_bundle(directory, cloud="fairfax")
    wheel = directory / manifest["wheel"]["name"]
    wheel.write_bytes(wheel.read_bytes() + b"changed")
    with pytest.raises(ValueError, match="SHA256"):
        monitor.verify_bundle(directory)


def test_definition_binding_rejects_scope_overrides(monitor, monkeypatch):
    config = monitor.read_json(ROOT / ".azure-devops/release-monitors.json")
    item = monitor.configurations(config)[0]
    monkeypatch.setenv("BUILD_DEFINITIONNAME", item["name"])
    monkeypatch.setenv("BUILD_REPOSITORY_NAME", monitor.REPOSITORIES[config["extension"]])
    for key, value in item["variables"].items():
        monkeypatch.setenv(key.upper(), value)
    monitor.check_definition(config, config["extension"], "public", item["variables"]["MonitorTrack"])
    monkeypatch.setenv("MONITORRESOURCEGROUP", "another-resource-group")
    with pytest.raises(ValueError, match="reviewed monitor configuration"):
        monitor.check_definition(config, config["extension"], "public", item["variables"]["MonitorTrack"])


@pytest.mark.parametrize("kind", ["release", "branch"])
def test_definition_generation_cannot_enable_runs_or_copy_secrets(monitor, kind):
    filename = "branch-health" if kind == "branch" else "release-monitors"
    config = monitor.read_json(ROOT / f".azure-devops/{filename}.json")
    repository = monitor.REPOSITORIES[config["extension"]]
    baseline = {
        "queue": {"id": 1},
        "repository": {
            "id": repository, "name": repository, "type": "GitHub", "url": f"https://github.com/{repository}",
            "properties": {"connectedServiceId": "github-connection", "unrelated": "do-not-copy"},
        },
        "variables": {"Secret": {"isSecret": True, "value": "do-not-copy"}},
        "triggers": [{"triggerType": "schedule"}],
    }
    definitions = monitor.definitions(config, baseline, "refs/heads/monitor-test")
    assert len(definitions) == (4 if kind == "branch" else 6)
    for item in definitions:
        assert item["queueStatus"] == "disabled" and item["triggers"] == []
        assert "Secret" not in item["variables"]
        assert item["repository"]["properties"] == {
            "connectedServiceId": "github-connection", "reportBuildStatus": "false",
        }
        assert all(not value["allowOverride"] for value in item["variables"].values())
        pipeline = yaml.safe_load((ROOT / item["process"]["yamlFilename"]).read_text(encoding="utf-8"))
        parameters = {parameter["name"]: parameter for parameter in pipeline["parameters"]}
        if kind == "branch":
            assert item["path"] == "\\official\\branch-health"
            assert list(parameters) == ["mode"]
            assert pipeline["pool"] == {"vmImage": "ubuntu-24.04"}
            profile = next(value for value in pipeline["variables"] if "template" in value)
            assert profile["parameters"] == {
                "cloud": item["variables"]["MonitorCloud"]["value"],
                "version": item["variables"]["MonitorTrack"]["value"],
                "region": "Australia East",
                "services": item["variables"]["MonitorServices"]["value"].split(","),
            }
            assert pipeline["stages"][0]["parameters"]["source"] is True
            continue
        common = yaml.safe_load((ROOT / ".azure-devops/integration_tests.yml").read_text())["parameters"]
        assert list(parameters) == [p["name"] for p in common]
        for expected in common:
            actual = parameters[expected["name"]]
            assert {k: v for k, v in actual.items() if k != "default"} == {
                k: v for k, v in expected.items() if k != "default"
            }
        track = item["variables"]["MonitorTrack"]["value"]
        assert parameters["cloud"]["default"] == item["variables"]["MonitorCloud"]["value"].capitalize()
        profile = next(value for value in pipeline["variables"] if "template" in value)
        assert profile["parameters"]["version"] == track
        assert profile["parameters"]["region"] == "${{ join(',', parameters.regions) }}"
        assert parameters["regions"]["default"] == ["Australia East"]
        assert parameters["services"]["default"] == item["variables"]["MonitorServices"]["value"].split(",")
        assert pipeline["stages"] == [{
            "template": "templates/release-monitor-stages.yml",
            "parameters": {
                "mode": "${{ parameters.mode }}",
                "regions": "${{ variables.TestRegion }}",
                "pythonVersions": "${{ join(' ', parameters.pythonVersions) }}",
            },
        }]
    with pytest.raises(ValueError, match="GitHub definition"):
        monitor.definitions(config, baseline, "refs/heads/../other")
    if kind == "branch":
        config["sourceBranches"]["preview"] = "release/1.3.0-preview"
        assert monitor.definitions(config, baseline, "refs/heads/monitor-test") == definitions


def test_health_stages_plan_or_execute_the_selected_cohorts():
    template = yaml.safe_load(
        (ROOT / ".azure-devops/templates/health-stages.yml").read_text(encoding="utf-8")
    )
    assert next(item for item in template["parameters"] if item["name"] == "pythonVersions")["type"] == "string"
    live = template["stages"][1]["${{ if eq(parameters.mode, 'Integration tests') }}"]
    stages = {stage["stage"]: stage for stage in [template["stages"][0], *live] if "stage" in stage}
    assert set(stages) == {"Prepare", "Build", "Lint", "Unit", "Results"}
    steps = stages["Prepare"]["jobs"][0]["steps"]
    guard = next(step for step in steps if step.get("bash") == "python scripts/release_monitor.py prepare")
    assert guard["env"] == {"SYSTEM_ACCESSTOKEN": "$(System.AccessToken)"}
    assert "condition" not in guard and "continueOnError" not in guard
    assert steps.index(guard) < next(index for index, step in enumerate(steps) if step.get("name") == "source")
    assert any("release_monitor_adapter.py plan" in step.get("bash", "") for step in steps)
    assert stages["Results"]["dependsOn"] == [
        "Prepare", "Build", "Lint", "Unit", "DPS", "HubControl", "HubData", "ADU", "ADR",
    ]
    assert stages["Unit"]["dependsOn"] == ["Prepare", "Lint"]
    assert stages["Results"]["${{ if parameters.source }}"]["condition"] == (
        "and(always(), eq(dependencies.Unit.result, 'Succeeded'))"
    )
    assert stages["Results"]["${{ else }}"]["condition"] == "always()"
    cohorts = next(stage for stage in live if "stage" not in stage)
    assert next(iter(cohorts.values()))[0]["template"] == "integration-service.yml"
    assert "runIntegration" not in str(template)
    assert "qualify-profile" not in str(template)


def test_health_job_retries_recheck_overlap_before_provisioning():
    template = yaml.safe_load(
        (ROOT / ".azure-devops/templates/integration-service.yml").read_text(encoding="utf-8")
    )
    steps = template["stages"][0]["jobs"][0]["steps"]
    run_index = next(index for index, step in enumerate(steps) if step.get("displayName") == "Run tests")
    conditional = steps[run_index - 1]
    assert list(conditional) == ["${{ if parameters.monitor }}"]
    guard, = conditional["${{ if parameters.monitor }}"]
    assert guard["bash"] == "python scripts/release_monitor.py prepare"
    assert guard["workingDirectory"] == "$(Build.SourcesDirectory)"
    assert guard["env"] == {"SYSTEM_ACCESSTOKEN": "$(System.AccessToken)"}
    assert "condition" not in guard and "continueOnError" not in guard
    assert steps[run_index].get("condition", "succeeded()") == "succeeded()"


@pytest.mark.parametrize("source_only", [False, True])
def test_staging_preserves_released_cases_manifests_and_product(
        monitor, bundle, mocker, monkeypatch, tmp_path, source_only):
    import sys

    directory, manifest = bundle
    monkeypatch.setitem(sys.modules, "release_monitor", monitor)
    spec = importlib.util.spec_from_file_location("monitor_adapter_unit", ROOT / "scripts/release_monitor_adapter.py")
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    automation = tmp_path / "automation"
    helpers = automation / "azext_iot/tests"
    helpers.mkdir(parents=True)
    (helpers / "_ado_pipeline.py").write_text("current protocol", encoding="utf-8")
    (helpers / "_hub_phase_runner.py").write_text("current watchdog setup", encoding="utf-8")
    (helpers / "_phase_manifest.py").write_text("different release", encoding="utf-8")
    (helpers / "test_case_int.py").write_text("different assertions", encoding="utf-8")
    (automation / "tox.ini").write_text("current controller setup", encoding="utf-8")
    (directory / "source/tox.ini").write_text("released tox setup", encoding="utf-8")
    released_manifest = directory / "source/azext_iot/tests/_phase_manifest.py"
    released_manifest.write_text("released selection", encoding="utf-8")
    released_controller = directory / "source/azext_iot/tests/_hub_phase_runner.py"
    released_controller.write_text("released watchdog setup", encoding="utf-8")
    monitor.write_json(helpers / "ci_budgets.json", {"ADU": {"ado": {"phase_minutes": 210}}})
    frozen_budget = {"ADU": {"test_dir": "frozen-tests", "job_timeout_minutes": 150}}
    monitor.write_json(directory / "source/azext_iot/tests/ci_budgets.json", frozen_budget)
    adu = "azext_iot/tests/deviceupdate/test_adu_update_int.py"
    for root, text in ((automation, (ROOT / adu).read_text(encoding="utf-8")),
                       (directory / "source", f"import pytest\n\n{LEGACY_ADU_MARKER}")):
        (root / adu).parent.mkdir(parents=True)
        (root / adu).write_text(text, encoding="utf-8")
    monkeypatch.setattr(adapter, "ROOT", automation)
    mocker.patch.object(adapter, "verify_bundle", return_value=manifest)
    monkeypatch.setenv("BUILD_SOURCEVERSION", AUTOMATION)
    monkeypatch.setenv("MONITOR_CLOUD", "public")
    monkeypatch.setenv("MONITOR_TRACK", "ga")
    destination = tmp_path / "stage"
    compatibility = mocker.spy(adapter, "adapt_harness")
    adapter.stage(directory, destination, source_only=source_only)
    assert not (destination / "candidate").exists()
    for relative in (
        "azext_iot/__init__.py", "azext_iot/tests/test_case_int.py", "azext_iot/tests/_phase_manifest.py",
    ):
        assert (destination / relative).read_bytes() == (directory / "source" / relative).read_bytes()
    staged = monitor.read_json(destination / "release-monitor.json")
    if source_only:
        assert monitor.read_json(destination / "azext_iot/tests/ci_budgets.json") == frozen_budget
        assert (destination / "tox.ini").read_text(encoding="utf-8") == "released tox setup"
        assert (destination / "azext_iot/tests/_hub_phase_runner.py").read_bytes() == released_controller.read_bytes()
        assert not (destination / "azext_iot/tests/_ado_pipeline.py").exists()
        compatibility.assert_not_called()
        assert "testCompatibility" not in staged
        assert (destination / adu).read_bytes() == (directory / "source" / adu).read_bytes()
    else:
        assert monitor.read_json(destination / "azext_iot/tests/ci_budgets.json") == {
            "ADU": {**frozen_budget["ADU"], "ado": {"phase_minutes": 210}},
        }
        assert (destination / "tox.ini").read_text(encoding="utf-8") == "current controller setup"
        assert (destination / "azext_iot/tests/_hub_phase_runner.py").read_text() == "current watchdog setup"
        assert (destination / "azext_iot/tests/_ado_pipeline.py").read_text() == "current protocol"
        compatibility.assert_called_once()
        assert "pytest.mark.timeout(2700, func_only=False)" in (destination / adu).read_text(encoding="utf-8")
        change, = staged["testCompatibility"].pop("files")
        assert change["path"] == adu and change["symbols"] == ["pytestmark"]
        assert staged["testCompatibility"] == {
            "version": 1, "sourceCommit": manifest["testSourceCommit"], "automationCommit": AUTOMATION,
        }
    with pytest.raises(ValueError, match="fresh"):
        adapter.stage(directory, destination)


@pytest.mark.parametrize("service", ["ADU", "ADR"])
def test_legacy_health_source_uses_matching_staged_plan_execution_and_cleanup_budgets(
        monitor, bundle, mocker, monkeypatch, tmp_path, service):
    from azext_iot.tests import _owned_resources as owned

    directory, manifest = bundle
    mocker.patch.dict("sys.modules", {"release_monitor": monitor})
    spec = importlib.util.spec_from_file_location("legacy_budget_adapter", ROOT / "scripts/release_monitor_adapter.py")
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    relative = "azext_iot/tests/ci_budgets.json"
    frozen = monitor.read_json(ROOT / relative)
    for budget in frozen.values():
        budget.pop("ado", None)
    monitor.write_json(directory / "source" / relative, frozen)
    for budget in frozen.values():
        (directory / "source" / budget["test_dir"]).mkdir(parents=True, exist_ok=True)
    monitor.write_json(directory / "source.json", {
        "commit": SOURCE, "files": monitor.source_files(directory / "source"),
    })
    manifest["sourceSha256"] = hashlib.sha256((directory / "source.json").read_bytes()).hexdigest()
    monitor.write_json(directory / "manifest.json", {**manifest, "slot": "ga"})
    for key, value in {
        "BUILD_SOURCEVERSION": AUTOMATION, "MONITOR_CLOUD": "public", "MONITOR_TRACK": "ga",
        "SYSTEM_JOBATTEMPT": "1",
    }.items():
        monkeypatch.setenv(key, value)
    destination = tmp_path / "staged-legacy"
    adapter.stage(directory, destination)
    spec = importlib.util.spec_from_file_location("staged_ado_budget", destination / "azext_iot/tests/_ado_pipeline.py")
    native = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(native)
    assert native.plan([service], ["3.13"], ["australiaeast"], native.TARGET["PUBLIC_ARM"])[0]["minutes"] == 210
    expected = deepcopy(frozen)
    donor = monitor.read_json(ROOT / relative)
    for name in ("ADU", "ADR"):
        expected[name]["ado"] = donor[name]["ado"]
    assert native.BUDGETS == expected
    assert monitor.read_json(directory / "source" / relative) == frozen

    context = {
        "service": service, "python": "3.13", "region": "australiaeast", "endpoint": "https://management.azure.com",
        "subscription": native.TARGET["SUBSCRIPTION"], "resource_group": "cli-int-test-rg", "wheel": "b" * 64,
    }
    selection, output, ownership = tmp_path / "selection.json", tmp_path / "phase", tmp_path / "ownership.json"
    native.RETRY["write"](selection, {
        "context": context, "phase": "tests", "nodes": ["case"], "expected": ["case"], "sequence": 1,
    })
    native.prepare_ownership(context, ownership, 1)
    monkeypatch.setenv(native.OWNERSHIP_MANIFEST, str(ownership))
    for key in native.GENERIC_PHASE_OVERRIDES:
        monkeypatch.delenv(key, raising=False)

    def execute(_command, env, _log, runtime, cleanup):
        assert runtime == (130 if service == "ADU" else 160) * 60
        assert cleanup == 600
        native.RETRY["write"](env["azext_iot_ado_receipt"], {
            "finished": True, "exitstatus": 0, "collected": ["case"], "expected": ["case"],
            "reports": {"case": {"setup": ["passed"], "call": ["passed"], "teardown": ["passed"]}},
            "retryableFailures": {},
        })
        return {"exit_code": 0, "timed_out": False, "interrupted": False}

    child = mocker.patch("azext_iot.tests._dps_phase_runner.child", side_effect=execute)
    cleanup = mocker.patch.object(owned, "cleanup")
    native.phase(selection, output)
    child.assert_called_once()
    cleanup.assert_called_once_with(
        output / "ownership.json", timeout=(60 if service == "ADU" else 25) * 60,
        dependency_reserve=(15 if service == "ADU" else 0) * 60,
    )
    assert native.RETRY["read"](output / "phase.json")["cleanupMode"] == "verified"


@pytest.mark.parametrize("relative", ["azext_iot/tests/dps/conftest.py", "azext_iot/tests/iothub/_sas_phase.py"])
def test_harness_compatibility_records_only_allowlisted_function_changes(monitor, mocker, monkeypatch, tmp_path, relative):
    mocker.patch.dict("sys.modules", {"release_monitor": monitor})
    spec = importlib.util.spec_from_file_location("monitor_harness_unit", ROOT / "scripts/release_monitor_adapter.py")
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    monkeypatch.setattr(adapter, "ROOT", tmp_path / "automation")
    output = tmp_path / "stage"
    source, donor = output / relative, adapter.ROOT / relative
    source.parent.mkdir(parents=True)
    donor.parent.mkdir(parents=True)
    header = '# Frozen header\n"""Frozen module."""\nfrom __future__ import annotations\n\n'
    methods = []
    symbols = adapter.COMPATIBILITY[relative]["symbols"] + adapter.COMPATIBILITY[relative].get("helpers", ())
    for symbol in symbols:
        prefix, name = ("    ", symbol.split(".")[1]) if "." in symbol else ("", symbol)
        methods.append(f"{prefix}def {name}(value):\n{prefix}    return 'original'\n\n")
    strict = "def test_required_assertion():\n    assert 1 == 2\n"
    original = header + ("class HubSasPhase:\n" if "iothub" in relative else "") + "".join(methods) + strict
    source.write_text(original, encoding="utf-8")
    donor.write_text(original.replace("'original'", "'adapted'").replace("assert 1 == 2", "assert True"), encoding="utf-8")
    result = adapter.adapt_harness(output, {"testSourceCommit": SOURCE, "automationCommit": AUTOMATION})
    changed = source.read_text(encoding="utf-8")
    assert changed.startswith(header)
    assert strict in changed and "assert True" not in changed
    assert "'original'" not in changed and "'adapted'" in changed
    change, = result["files"]
    assert change["originalSha256"] == hashlib.sha256(original.encode()).hexdigest()
    assert change["adaptedSha256"] == hashlib.sha256(changed.encode()).hexdigest()
    assert change["symbols"] == list(symbols)
    assert adapter.adapt_harness(output, {"testSourceCommit": SOURCE, "automationCommit": AUTOMATION})["files"] == []


@pytest.mark.parametrize("changed_decorator", [False, True])
def test_sas_report_adapter_requires_identical_hook_decorators(monitor, mocker, monkeypatch, tmp_path, changed_decorator):
    mocker.patch.dict("sys.modules", {"release_monitor": monitor})
    spec = importlib.util.spec_from_file_location("monitor_hook_unit", ROOT / "scripts/release_monitor_adapter.py")
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    relative = "azext_iot/tests/iothub/_sas_phase.py"
    monkeypatch.setattr(adapter, "ROOT", tmp_path / "automation")
    monkeypatch.setattr(adapter, "COMPATIBILITY", {relative: {
        "symbols": ("HubSasPhase.pytest_runtest_makereport",), "imports": (), "reason": "Preserve report metadata.",
    }})
    source, donor = tmp_path / "stage" / relative, adapter.ROOT / relative
    source.parent.mkdir(parents=True)
    donor.parent.mkdir(parents=True)
    original = (
        "class HubSasPhase:\n"
        "    @pytest.hookimpl(hookwrapper=True, tryfirst=True)\n"
        "    def pytest_runtest_makereport(self):\n"
        "        yield 'original'\n"
    )
    source.write_text(original, encoding="utf-8")
    replacement = original.replace("'original'", "'adapted'")
    if changed_decorator:
        replacement = replacement.replace("tryfirst=True", "tryfirst=False")
    donor.write_text(replacement, encoding="utf-8")
    if changed_decorator:
        with pytest.raises(ValueError, match="signature"):
            adapter.adapt_harness(tmp_path / "stage", {"testSourceCommit": SOURCE, "automationCommit": AUTOMATION})
        assert source.read_text() == original
    else:
        changes = adapter.adapt_harness(tmp_path / "stage", {"testSourceCommit": SOURCE, "automationCommit": AUTOMATION})
        assert source.read_text() == replacement
        assert changes["files"][0]["symbols"] == ["HubSasPhase.pytest_runtest_makereport"]


def test_harness_includes_missing_dps_authorization_helper(monitor, mocker, tmp_path):
    mocker.patch.dict("sys.modules", {"release_monitor": monitor})
    spec = importlib.util.spec_from_file_location("monitor_helper_unit", ROOT / "scripts/release_monitor_adapter.py")
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    relative = "azext_iot/tests/dps/conftest.py"
    original = (ROOT / relative).read_text()
    tree = ast.parse(original)
    helper = adapter.function(tree, "_dps_authorization_failed_response")
    lines = original.splitlines(keepends=True)
    del lines[helper.lineno - 1:helper.end_lineno]
    source = tmp_path / relative
    source.parent.mkdir(parents=True)
    source.write_text("".join(lines))
    result = adapter.adapt_harness(tmp_path, {"testSourceCommit": SOURCE, "automationCommit": AUTOMATION})
    staged = ast.parse(source.read_text())
    added = adapter.function(staged, "_dps_authorization_failed_response")
    assert ast.dump(added) == ast.dump(helper)
    namespace = {}
    exec(compile(ast.Module(body=[added], type_ignores=[]), str(source), "exec"), namespace)
    assert namespace["_dps_authorization_failed_response"](mocker.Mock(json=lambda: {
        "errorCode": 401002, "message": "Authorization failed for the request",
    }))
    assert "_dps_authorization_failed_response" in result["files"][0]["symbols"]
    assert adapter.adapt_harness(tmp_path, {"testSourceCommit": SOURCE, "automationCommit": AUTOMATION})["files"] == []


@pytest.mark.parametrize("replacement", ["def renamed(value):\n    pass\n", "def _readiness_http_error():\n    pass\n"])
def test_harness_compatibility_rejects_missing_or_changed_functions(monitor, mocker, monkeypatch, tmp_path, replacement):
    mocker.patch.dict("sys.modules", {"release_monitor": monitor})
    spec = importlib.util.spec_from_file_location("monitor_harness_rejection_unit", ROOT / "scripts/release_monitor_adapter.py")
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    monkeypatch.setattr(adapter, "ROOT", tmp_path / "automation")
    relative = "azext_iot/tests/dps/conftest.py"
    source, donor = tmp_path / "stage" / relative, adapter.ROOT / relative
    source.parent.mkdir(parents=True)
    donor.parent.mkdir(parents=True)
    source.write_text("def _readiness_http_error(value):\n    pass\n", encoding="utf-8")
    donor.write_text(replacement, encoding="utf-8")
    with pytest.raises(ValueError, match="adapter"):
        adapter.adapt_harness(tmp_path / "stage", {"testSourceCommit": SOURCE, "automationCommit": AUTOMATION})
    assert source.read_text() == "def _readiness_http_error(value):\n    pass\n"


@pytest.fixture
def source_manifest(monitor):
    return {
        **monitor.settings("azure-iot"), "schema": 2, "kind": "source", "cloudKey": "public", "cloud": "AzureCloud",
        "track": "ga", "slot": "ga", "automationCommit": AUTOMATION, "testSourceCommit": SOURCE,
        "source": {"branch": "refs/heads/dev", "commit": SOURCE, "version": "1.0.0"},
        "wheel": None, "runtime": None, "blockers": [], "releaseQualified": False,
    }


def test_source_selection_freezes_branch_and_retries_without_rediscovery(monitor, source_manifest, tmp_path):
    monitor.write_json(tmp_path / "source-selection-1/manifest.json", source_manifest)
    assert monitor.frozen_source_manifest(tmp_path, "public", "ga", "dev", AUTOMATION, 2) == source_manifest
    with pytest.raises(ValueError, match="identity changed"):
        monitor.frozen_source_manifest(tmp_path, "public", "ga", "preview", AUTOMATION, 2)
    with pytest.raises(ValueError, match="without its frozen"):
        monitor.frozen_source_manifest(tmp_path / "missing", "public", "preview", "preview", AUTOMATION, 2)
    source_manifest["track"] = source_manifest["slot"] = "preview"
    source_manifest["source"]["branch"] = "refs/heads/users/release-next"
    monitor.write_json(tmp_path / "source-selection-1/manifest.json", source_manifest)
    assert monitor.frozen_source_manifest(
        tmp_path, "public", "preview", "users/release-next", AUTOMATION, 2,
    ) == source_manifest
    with pytest.raises(ValueError, match="identity changed"):
        monitor.frozen_source_manifest(tmp_path, "public", "preview", "users/other", AUTOMATION, 2)


@pytest.mark.parametrize("override", [None, "region", "services", "cloud", "version", "branch"])
def test_health_overrides_preserve_selection_and_retry_identity(
        monitor, source_manifest, monkeypatch, override):
    config = monitor.read_json(ROOT / ".azure-devops/release-monitors.json")
    manifest = source_manifest
    if override == "cloud":
        manifest.update(cloudKey="fairfax", cloud="AzureUSGovernment")
    if override == "version":
        manifest.update(track="preview", slot="preview")
        manifest["source"]["branch"] = "refs/heads/release/1.2.0-preview"
    if override == "branch":
        manifest["source"]["branch"] = "refs/heads/users/test"
    selected = next(item["variables"] for item in monitor.configurations(config)
                    if item["variables"]["MonitorCloud"] == manifest["cloudKey"]
                    and item["variables"]["MonitorTrack"] == manifest["slot"])
    monkeypatch.setenv("MONITORCLOUD", "public")
    monkeypatch.setenv("MONITORTRACK", "ga")
    for key, value in selected.items():
        monkeypatch.setenv("TEST" + key.removeprefix("Monitor").upper(), value)
    if override == "region":
        monkeypatch.setenv("TESTREGION", "westus2")
    if override == "services":
        monkeypatch.setenv("TESTSERVICES", "DPS")
    monitor.bind_profile(manifest, config)
    if override:
        assert manifest["profile"]["configured"] != manifest["profile"]["selected"]
    title = monitor.run_title(manifest, "123")
    assert title.startswith(f"iot-123 ({manifest['source']['version']})")
    assert f"({manifest['profile']['selected']['region']})" in title
    assert "manual" not in title
    monkeypatch.setenv("TESTREGION", "eastus")
    with pytest.raises(ValueError, match="changed between attempts"):
        monitor.bind_profile(manifest, config)
    monkeypatch.setenv("TESTAZURESERVICECONNECTION", "unreviewed-connection")
    with pytest.raises(ValueError, match="reviewed cloud profile"):
        monitor.bind_profile(manifest, config)


@pytest.mark.parametrize("track,branch", [
    ("ga", "dev"),
    ("preview", "release/1.2.0-preview"),
    ("preview", "users/release-next"),
])
def test_source_selection_resolves_exact_branch_commit_and_literal_version(monitor, mocker, track, branch):
    git = monitor.subprocess.run
    version = "1.0.0" if track == "ga" else "1.2.0b1"

    def run(arguments, **kwargs):
        if arguments[1] == "ls-remote":
            assert arguments[-1] == f"refs/heads/{branch}"
            return mocker.Mock(stdout=f"{SOURCE}\trefs/heads/{branch}\n")
        return git(arguments, **kwargs)

    mocker.patch.object(monitor.subprocess, "run", side_effect=run)
    download = mocker.patch.object(monitor, "download", return_value=f"VERSION = '{version}'\n".encode())
    manifest = monitor.frozen_source_manifest(None, "fairfax", track, branch, AUTOMATION, 1)
    assert manifest["source"] == {
        "branch": f"refs/heads/{branch}", "commit": SOURCE, "version": version,
    }
    assert manifest["wheel"] is None
    download.assert_called_once_with(
        f"https://raw.githubusercontent.com/Azure/azure-iot-cli-extension/{SOURCE}/azext_iot/constants.py",
    )
    assert monitor.run_title(manifest, "123") == f"iot-123 ({version})"


def test_source_build_preserves_frozen_source_and_binds_wheel(monitor, source_manifest, bundle, mocker, tmp_path):
    directory, released = bundle
    wheel = directory / released["wheel"]["name"]
    wheel_bytes = wheel.read_bytes()
    wheel.unlink()
    source_manifest["sourceSha256"] = released["sourceSha256"]
    monitor.write_json(directory / "manifest.json", source_manifest)
    before = monitor.source_files(directory / "source")
    assert monitor.verify_bundle(directory, require_wheel=False) == source_manifest
    with pytest.raises(ValueError, match="has not produced"):
        monitor.verify_bundle(directory)
    git = monitor.subprocess.run

    def run(arguments, **kwargs):
        if "-m" in arguments and "build" in arguments:
            assert kwargs["cwd"] != directory / "source"
            wheel.write_bytes(wheel_bytes)
            (kwargs["cwd"] / "generated.txt").write_text("build output", encoding="utf-8")
            return mocker.Mock(returncode=0)
        return git(arguments, **kwargs)

    mocker.patch.object(monitor.subprocess, "run", side_effect=run)
    monitor.build_source(directory)
    built = monitor.verify_bundle(directory)
    assert built["source"] == source_manifest["source"]
    assert built["wheel"]["sha256"] == hashlib.sha256(wheel_bytes).hexdigest()
    assert monitor.source_files(directory / "source") == before
    assert built["releaseQualified"] is False
    with pytest.raises(ValueError, match="unbuilt"):
        monitor.build_source(directory)
    history = tmp_path / "history"
    retained = history / "health-bundle-1"
    retained.mkdir(parents=True)
    monitor.write_json(retained / "manifest.json", built)
    (retained / wheel.name).write_bytes(wheel_bytes)
    wheel.unlink()
    monitor.write_json(directory / "manifest.json", source_manifest)
    monitor.subprocess.run.reset_mock()
    monitor.build_source(directory, history)
    assert not any("-m" in call.args[0] and "build" in call.args[0]
                   for call in monitor.subprocess.run.call_args_list)
    assert wheel.read_bytes() == wheel_bytes
    assert monitor.verify_bundle(directory) == built
