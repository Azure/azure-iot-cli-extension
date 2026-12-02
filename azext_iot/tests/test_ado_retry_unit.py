# coding=utf-8
# --------------------------------------------------------------------------------------------
# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License. See License.txt in the project root for license information.
# --------------------------------------------------------------------------------------------

"""Offline proofs for manual retry ancestry, exact selection and the real diagnostic subprocess."""

from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
from string import Template
from types import SimpleNamespace
from unittest.mock import Mock
import xml.etree.ElementTree as ET
from zipfile import ZipFile

import pytest
import yaml

from azext_iot.tests import _ado_retry as retry
from azext_iot.tests import _ado_pipeline as pipeline
from azext_iot.tests import _focused_live as focused
from azext_iot.tests import _refresh_ci_auth as auth

ROOT = Path(__file__).resolve().parents[2]
CONTEXT = {
    "build": "offline-123", "definition": "147", "commit": "a" * 40, "wheel": "b" * 64,
    "dependencies": "c" * 64, "service": "ADR", "python": "3.13", "region": "australiaeast",
    "endpoint": "https://management.azure.com", "subscription": pipeline.TARGET["SUBSCRIPTION"],
    "resource_group": "cli-int-test-rg", "diagnostic": "false",
}


@pytest.fixture(autouse=True)
def isolated_pipeline_definition(monkeypatch):
    monkeypatch.setenv("SYSTEM_DEFINITIONID", CONTEXT["definition"])


@pytest.fixture
def isolated_phase_environment(monkeypatch):
    for name in pipeline.GENERIC_PHASE_OVERRIDES:
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize("region,endpoint", [
    ("usgovvirginia", pipeline.TARGET["GOVERNMENT_ARM"]), ("chinaeast2", pipeline.TARGET["CHINA_ARM"]),
])
def test_sovereign_plan_and_cohorts_preserve_exact_existing_cases(monkeypatch, region, endpoint):
    monkeypatch.setenv("azext_iot_test_subscription", "00000000-0000-0000-0000-000000000001")
    monkeypatch.setenv("azext_iot_testrg", "sovereign-tests")
    jobs = pipeline.plan(["DPS", "HubControl", "HubData"], ["3.13"], [region], endpoint)
    for job in jobs:
        assert job["subscription"] == "00000000-0000-0000-0000-000000000001"
        assert job["resource_group"] == "sovereign-tests"
        original = pipeline.owned_nodes(job["service"])
        cohort = pipeline.owned_nodes(job["service"], endpoint)
        assert cohort and cohort != original
        for phase, nodes in cohort.items():
            assert nodes and set(nodes) <= set(original[phase])
            assert focused.select(job["service"], phase, nodes)["requestedNodes"] == nodes
    with pytest.raises(ValueError, match="only"):
        pipeline.plan(["ADR"], ["3.13"], [region], endpoint)
    with pytest.raises(ValueError, match="not public release"):
        pipeline.plan(["DPS"], ["3.13"], [region], endpoint, release_build_id="123")


def test_new_pipeline_id_remains_bound_to_the_running_definition(monkeypatch):
    monkeypatch.setenv("SYSTEM_DEFINITIONID", "999")
    context = dict(CONTEXT, definition="999")
    retry.validate_context(context)
    with pytest.raises(ValueError, match="different pipeline"):
        retry.validate_context(CONTEXT)
    monkeypatch.setenv("SYSTEM_DEFINITIONID", "1000")
    with pytest.raises(ValueError, match="different pipeline"):
        retry.validate_context(context)


def test_mooncake_dps_excludes_managed_identity_linked_fixtures_without_skipping_dps():
    china = pipeline.owned_nodes("DPS", pipeline.TARGET["CHINA_ARM"])
    fairfax = pipeline.owned_nodes("DPS", pipeline.TARGET["GOVERNMENT_ARM"])
    assert set(china) == {"local-auth-toggle"}
    assert all("test_dps_disable_local_auth_int.py::" in node for nodes in china.values() for node in nodes)
    assert any("management_happy_paths" in node for node in fairfax["regular"])
    assert any("/enrollment/" in node for node in fairfax["regular"])


@pytest.mark.parametrize("endpoint,region", [
    (pipeline.TARGET["PUBLIC_ARM"], "australiaeast"),
    (pipeline.TARGET["GOVERNMENT_ARM"], "usgovvirginia"),
    (pipeline.TARGET["CHINA_ARM"], "chinaeast2"),
])
def test_dps_tls_exclusion_preserves_management_tests_and_other_clouds(endpoint, region, tmp_path):
    phase = "local-auth-toggle"
    enabled = pipeline.owned_nodes("DPS", endpoint)[phase]
    exclusions = pipeline.phase_exclusions("DPS", endpoint, phase)
    assert focused.DPS_LOCAL_AUTH_MANAGEMENT_NODES <= set(enabled)
    if endpoint == pipeline.TARGET["CHINA_ARM"]:
        assert exclusions == {focused.DPS_MOONCAKE_TLS_NODE: focused.DPS_MOONCAKE_TLS_REASON}
        assert set(enabled) == focused.DPS_LOCAL_AUTH_MANAGEMENT_NODES
    else:
        assert not exclusions
        assert focused.DPS_MOONCAKE_TLS_NODE in enabled
    context = dict(CONTEXT, service="DPS", endpoint=endpoint, region=region)
    record = attempt(dict.fromkeys(enabled, "passed"))
    record["context"] = context
    record["phases"] = {phase: {
        "expected": enabled, "safe": True, "receipt": receipt(dict.fromkeys(enabled, "passed")),
        "excluded": list(exclusions), "exclusionReasons": exclusions,
    }}
    assert retry.junit([record], context, tmp_path / "final.xml") == 0
    report = ET.parse(tmp_path / "final.xml").getroot()
    assert int(report.get("tests")) == 3
    assert int(report.get("skipped")) == len(exclusions)
    assert len(report.findall("testcase[skipped]")) == len(exclusions)
    if exclusions:
        assert report.find("testcase[skipped]").get("name") == focused.DPS_MOONCAKE_TLS_NODE
        assert report.find("testcase/skipped").get("message") == focused.DPS_MOONCAKE_TLS_REASON


@pytest.mark.parametrize("defect", [None, "missing-skip", "wrong-reason", "missing-management"])
def test_mooncake_gate_requires_management_coverage_and_exact_skip(tmp_path, monkeypatch, defect):
    phase = "local-auth-toggle"
    endpoint = pipeline.TARGET["CHINA_ARM"]
    enabled = pipeline.owned_nodes("DPS", endpoint)[phase]
    exclusions = pipeline.phase_exclusions("DPS", endpoint, phase)
    if defect == "missing-management":
        enabled = enabled[:1]
    if defect == "missing-skip":
        exclusions = {}
    if defect == "wrong-reason":
        exclusions = {focused.DPS_MOONCAKE_TLS_NODE: "Different exception"}
    context = dict(CONTEXT, service="DPS", endpoint=endpoint, region="chinaeast2",
                   wheel=pipeline.hashlib.sha256(b"wheel").hexdigest())
    record = attempt(dict.fromkeys(enabled, "passed"))
    record["context"] = context
    record["phases"] = {phase: {
        "expected": enabled, "safe": True, "receipt": receipt(dict.fromkeys(enabled, "passed")),
        "excluded": list(exclusions), "exclusionReasons": exclusions,
    }}
    for key, value in {
        "BUILD_BUILDID": context["build"], "BUILD_SOURCEVERSION": context["commit"],
        "azext_iot_test_subscription": context["subscription"], "azext_iot_testrg": context["resource_group"],
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("AZEXT_IOT_MONITOR_MANIFEST", raising=False)
    retry.write(tmp_path / "integration-plan-1/plan.json", [context])
    wheel = tmp_path / "integration-wheel-1/test.whl"
    wheel.parent.mkdir()
    wheel.write_bytes(b"wheel")
    output = tmp_path / "attempt-DPS"
    retry.write(output / phase / "phase.json", record["phases"][phase])
    record["evidence"] = retry.evidence(output)
    retry.write(output / "attempt.json", record)
    if defect:
        message = "authoritative service manifest" if defect == "missing-management" else "skip evidence"
        with pytest.raises(ValueError, match=message):
            pipeline.gate(tmp_path)
    else:
        pipeline.gate(tmp_path)


def receipt(results):
    return {
        "finished": True, "exitstatus": int("failed" in results.values()), "collected": list(results),
        "reports": {node: {"setup": ["passed"], "call": [outcome], "teardown": ["passed"]}
                    for node, outcome in results.items()},
        "retryableFailures": {node: True for node, outcome in results.items() if outcome == "failed"},
    }


def attempt(results, previous=None):
    return {
        "schema": 3, "context": CONTEXT.copy(), "sequence": previous["sequence"] + 1 if previous else 1,
        "mode": "full" if previous is None or set(results) == {"a", "b", "c"} else "cases",
        "nativeAttempt": previous["nativeAttempt"] + 1 if previous else 1,
        "parent": retry.digest(previous) if previous else None, "executionErrors": [],
        "phases": {"tests": {"expected": ["a", "b", "c"], "safe": True, "receipt": receipt(results)}},
    }


def test_exact_retry_preserves_passes_and_records_recovery(tmp_path):
    first = attempt({"a": "passed", "b": "failed", "c": "passed"})
    assert retry.pending([first], CONTEXT) == {"tests": ["b"]}
    second = attempt({"b": "passed"}, first)
    expected, effective, recovered = retry.evaluate([first, second], CONTEXT)
    assert expected == {"tests": ("a", "b", "c")}
    assert effective == {"tests": {"a": "passed", "b": "passed", "c": "passed"}}
    assert recovered == {("tests", "b")}
    assert retry.junit([first, second], CONTEXT, tmp_path / "final.xml") == 0
    assert "Passed on manual retry" in (tmp_path / "final.xml").read_text()


@pytest.mark.parametrize("other", [None, "e" * 64])
def test_monitor_history_cannot_qualify_an_ordinary_run_or_another_release(other):
    context = dict(CONTEXT, monitor="d" * 64)
    first = attempt({"a": "passed", "b": "passed", "c": "passed"})
    first["context"] = context
    assert retry.pending([first], context) == {}
    foreign = dict(CONTEXT)
    if other is not None:
        foreign["monitor"] = other
    with pytest.raises(ValueError):
        retry.evaluate([first], foreign)


@pytest.mark.parametrize("defect", [
    "parent", "commit", "wheel", "dependencies", "region", "endpoint", "build", "definition",
    "sequence", "missing", "extra", "rerun-pass", "skip", "setup", "teardown", "incomplete",
    "cleanup", "auth", "collection", "duplicate-stage", "exit-code", "phase", "native-attempt", "unsafe-call", "exclusions",
])
def test_bad_evidence_never_recovers_a_run(defect):
    first = attempt({"a": "passed", "b": "failed", "c": "passed"})
    second = attempt({"b": "passed"}, first)
    phase = second["phases"]["tests"]
    reports = phase["receipt"]["reports"]
    if defect in CONTEXT:
        second["context"][defect] = "foreign"
    elif defect == "parent":
        second["parent"] = "foreign"
    elif defect == "sequence":
        second["sequence"] = 3
    elif defect == "missing":
        phase["receipt"] = receipt({})
    elif defect in ("extra", "rerun-pass"):
        phase["receipt"] = receipt({"b": "passed", "a": "passed"})
    elif defect == "skip":
        reports["b"]["call"] = ["skipped"]
    elif defect in ("setup", "teardown"):
        reports["b"][defect] = ["failed"]
    elif defect == "incomplete":
        phase["receipt"]["finished"] = False
    elif defect == "cleanup":
        phase["safe"] = False
    elif defect == "auth":
        second["executionErrors"] = ["Credential refresher stopped unexpectedly."]
    elif defect == "collection":
        phase["expected"] = ["b"]
    elif defect == "duplicate-stage":
        reports["b"]["call"].append("passed")
    elif defect == "exit-code":
        phase["receipt"]["exitstatus"] = 1
    elif defect == "phase":
        second["phases"]["other"] = second["phases"].pop("tests")
    elif defect == "native-attempt":
        second["nativeAttempt"] = 3
    elif defect == "unsafe-call":
        first["phases"]["tests"]["receipt"]["retryableFailures"]["b"] = False
        second["parent"] = retry.digest(first)
    elif defect == "exclusions":
        phase["excluded"] = ["new"]
    if defect in ("missing", "skip", "setup", "teardown", "incomplete", "auth", "duplicate-stage", "exit-code"):
        assert retry.recovery_plan([first, second], CONTEXT)["mode"] == "full"
    else:
        with pytest.raises(ValueError):
            retry.evaluate([first, second], CONTEXT)


def test_failed_retry_stays_failed_and_incomplete_first_attempt_cannot_be_erased():
    first = attempt({"a": "passed", "b": "failed", "c": "passed"})
    second = attempt({"b": "failed"}, first)
    assert retry.pending([first, second], CONTEXT) == {"tests": ["b"]}
    first["executionErrors"] = ["Credential refresher stopped unexpectedly."]
    second = attempt({"b": "passed"}, first)
    with pytest.raises(ValueError):
        retry.evaluate([first, second], CONTEXT)


@pytest.mark.parametrize("service", retry.SERVICES)
@pytest.mark.parametrize("failure", ["call", "setup", "teardown", "call-cleanup"])
@pytest.mark.parametrize("cleanup_verified", [False, True])
def test_cross_service_retry_scope_is_independent_of_cleanup_completion(service, failure, cleanup_verified):
    first = attempt({"a": "passed", "b": "failed", "c": "passed"})
    first["context"]["service"] = service
    ctx = first["context"]
    phase = first["phases"]["tests"]
    phase["cleanupVerified"] = cleanup_verified
    report = phase["receipt"]["reports"]["b"]
    if failure == "setup":
        report["setup"] = ["failed"]
        del report["call"]
    elif failure == "teardown":
        report.update(call=["passed"], teardown=["failed"])
    elif failure == "call-cleanup":
        phase["receipt"]["retryableFailures"]["b"] = False
    selected = ["b"] if failure == "call" else ["a", "b", "c"]
    assert retry.recovery_plan([first], ctx)["mode"] == ("cases" if failure == "call" else "full")
    assert retry.pending([first], ctx) == {"tests": selected}
    second = attempt(dict.fromkeys(selected, "passed"), first)
    second["context"] = ctx.copy()
    assert not retry.pending([first, second], ctx)
    assert retry.evaluate([first, second], ctx)[2] == {("tests", "b")}
    if failure != "call":
        second["phases"]["tests"]["receipt"] = receipt({"b": "passed"})
        with pytest.raises(ValueError, match="exactly"):
            retry.evaluate([first, second], ctx)


def test_phase_retry_new_failure_is_not_hidden_by_retained_passing_results():
    first = attempt({"a": "passed", "b": "passed", "c": "passed"})
    first["context"]["service"] = "HubControl"
    phase = first["phases"]["tests"]
    phase["cleanupVerified"] = True
    phase["receipt"]["reports"]["b"]["teardown"] = ["failed"]
    phase["receipt"]["exitstatus"] = 1
    second = attempt({"a": "failed", "b": "passed", "c": "passed"}, first)
    second["context"] = first["context"].copy()
    assert retry.pending([first, second], first["context"]) == {"tests": ["a"]}
    third = attempt({"a": "passed"}, second)
    third["context"] = first["context"].copy()
    assert not retry.pending([first, second, third], first["context"])


@pytest.mark.parametrize("service", retry.SERVICES)
@pytest.mark.parametrize("failure", ["setup", "worker-crash", "timeout", "empty-collection", "before-collection"])
def test_incomplete_execution_requires_full_service_including_passing_phases(service, failure):
    first = attempt({"a": "passed", "b": "failed", "c": "passed"})
    first["context"]["service"] = service
    ctx = first["context"]
    first["phases"]["passing-phase"] = deepcopy(attempt(dict.fromkeys(("a", "b", "c"), "passed"))["phases"]["tests"])
    value = first["phases"]["tests"]["receipt"]
    if failure == "setup":
        value["reports"]["b"] = {"setup": ["failed"], "teardown": ["passed"]}
    elif failure == "worker-crash":
        value["workerErrors"] = ["worker terminated"]
    elif failure == "timeout":
        first["executionErrors"] = ["test process timed out and was terminated"]
    elif failure == "empty-collection":
        value.update(collected=[], reports={})
    else:
        first.update(phases={}, executionErrors=["login failed"])
    assert retry.recovery_plan([first], ctx)["mode"] == "full"
    second = attempt(dict.fromkeys(("a", "b", "c"), "passed"), first)
    second["context"] = ctx.copy()
    second["phases"]["passing-phase"] = deepcopy(second["phases"]["tests"])
    assert not retry.pending([first, second], ctx)
    second["phases"]["passing-phase"]["receipt"] = receipt({"a": "passed", "b": "failed", "c": "passed"})
    assert retry.pending([first, second], ctx) == {"passing-phase": ["b"]}


def test_reuse_cannot_hide_new_execution_errors():
    first = attempt(dict.fromkeys(("a", "b", "c"), "passed"))
    second = attempt({}, first)
    second.update(mode="reuse", phases={}, executionErrors=["authentication failed"])
    with pytest.raises(ValueError, match="fully passing"):
        retry.evaluate([first, second], CONTEXT)


def test_identity_rejection_identifies_changed_field_without_values():
    first = attempt({"a": "passed", "b": "failed", "c": "passed"})
    first["context"]["dependencies"] = "private-dependency-data"
    with pytest.raises(ValueError, match="identity changed: dependencies") as error:
        retry.pending([first], CONTEXT)
    assert "private-dependency-data" not in str(error.value)


def test_rejected_attempt_cannot_be_ignored_by_final_gate(tmp_path):
    pipeline.reject(tmp_path / "attempt", "Prior teardown is unproven.")
    with pytest.raises(ValueError, match="immutable identity"):
        pipeline.gate(tmp_path)


@pytest.mark.parametrize("error", [None, {"type": "ResourceNotFoundError", "message": "private diagnostic"}])
def test_dps_controller_failure_is_not_masked_by_missing_phase_files(tmp_path, error):
    retry.write(tmp_path / "dps-phases.json", {"error": error, "phases": [{"status": "blocked"}]})
    with pytest.raises(ValueError, match="DPS phase controller failed") as captured:
        pipeline.dps_evidence(tmp_path, {"phase": "regular"}, CONTEXT)
    assert "private diagnostic" not in str(captured.value)


def test_child_rejection_keeps_evidence_without_forwarding_logging_commands(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    pipeline.reject("child", "Phase failed.", recoverable=True, publish_summary=False)
    assert (tmp_path / "child/summary.md").is_file()
    assert "##vso[" not in capsys.readouterr().out
    pipeline.reject("parent", "Phase failed.", recoverable=True)
    assert f"##vso[task.uploadsummary]{tmp_path / 'parent/summary.md'}" in capsys.readouterr().out


def test_cleanup_report_reuses_immutable_generic_snapshot(tmp_path):
    from azext_iot.tests import _owned_resources as owned

    manifest = tmp_path / "tests/ownership.json"
    identity = pipeline.ownership_identity(CONTEXT, 1)
    owned.create_context(manifest, **identity)
    journal = owned.Journal(manifest)
    resource = journal.group + "/providers/microsoft.deviceupdate/accounts/test-account"
    journal.record(resource, "2023-07-01", cleanup="absent")
    first = pipeline.cleanup_report(tmp_path)
    snapshot = (tmp_path / "cleanup-status.json").read_bytes()
    assert "Cleanup absent: 1" in first
    assert pipeline.cleanup_report(tmp_path) == first
    assert (tmp_path / "cleanup-status.json").read_bytes() == snapshot


@pytest.mark.parametrize("kind", ["hub", "sas"])
@pytest.mark.parametrize("complete", [False, True])
def test_cleanup_report_dispatches_hub_receipts_without_generic_journal(tmp_path, kind, complete):
    prefix = f"/subscriptions/{CONTEXT['subscription']}/resourceGroups/{CONTEXT['resource_group']}/providers/"
    hub = prefix + "Microsoft.Devices/IotHubs/test-hub"
    manifest = tmp_path / "phase/hub-phases/phase/ownership.json"
    if kind == "hub":
        retry.write(manifest, {"schemaVersion": 1, "runId": "run", "resources": {hub: {}}})
        if complete:
            child = hub + "/eventHubEndpoints/events/ConsumerGroups/test"
            retry.write(manifest.with_name("cleanup.json"), {
                "runId": "run", "ownedIds": [hub], "absentIds": [hub],
                "descendantIds": [child], "absentDescendantIds": [child],
            })
        count = 2 if complete else 1
    else:
        storage = prefix + "Microsoft.Storage/storageAccounts/teststorage"
        ids = {"hub": hub, "storage": storage, "container": storage + "/blobServices/default/containers/devices",
               "role": hub + "/providers/Microsoft.Authorization/roleAssignments/role"}
        retry.write(manifest, {"phase": "local-auth", "runUid": "run", "ids": ids,
                               "absent": list(ids) if complete else []})
        count = 4
    report = pipeline.cleanup_report(tmp_path)
    assert f"Cleanup {'absent' if complete else 'pending'}: {count}" in report
    assert pipeline.cleanup_report(tmp_path) == report


def test_cleanup_report_rejects_mismatched_hub_absence_receipt(tmp_path):
    manifest = tmp_path / "phase/ownership.json"
    retry.write(manifest, {"schemaVersion": 1, "runId": "run", "resources": {}})
    retry.write(manifest.with_name("cleanup.json"), {"runId": "another-run"})
    with pytest.raises(ValueError, match="another run"):
        pipeline.cleanup_report(tmp_path)
    assert not (tmp_path / "cleanup-status.json").exists()


@pytest.mark.parametrize("reported", [False, True])
def test_real_incomplete_execution_report_is_failing_and_never_overwrites_results(tmp_path, reported):
    original = '<testsuite tests="1"><testcase name="test_original" /></testsuite>'
    if reported:
        (tmp_path / "final.xml").write_text(original, encoding="utf-8")
    completed = subprocess.run(
        [sys.executable, "-I", str(ROOT / "azext_iot/tests/_ado_pipeline.py"),
         "report-incomplete", "--output", str(tmp_path)],
        cwd=tmp_path, capture_output=True, text=True, timeout=30, check=False,
    )
    assert completed.returncode == int(not reported), completed.stdout + completed.stderr
    if reported:
        assert (tmp_path / "final.xml").read_text() == original
        assert not (tmp_path / "rejection.json").exists()
    else:
        assert 'errors="1"' in (tmp_path / "final.xml").read_text()
        assert retry.read(tmp_path / "rejection.json")["qualifies"] is False
        assert "installation, login or execution" in (tmp_path / "summary.md").read_text()
    assert ET.parse(tmp_path / "published.xml").getroot().get("tests") == str(int(reported))


@pytest.mark.parametrize("layout", [
    "tests/pytest.json", "regular/hub-phases/regular/pytest.json", "regular/dps-phases/regular/receipts/pytest.json",
])
def test_rejected_attempt_publishes_actual_cases_without_qualifying(tmp_path, layout):
    nodes = {
        outcome: f"test_cases.py::test_{outcome}[secret-parameter]"
        for outcome in ("passed", "failed", "error", "skipped", "incomplete", "not_run")
    }
    reports = {node: dict.fromkeys(retry.STAGES, ["passed"]) for outcome, node in nodes.items() if outcome != "not_run"}
    reports[nodes["failed"]]["call"] = ["failed"]
    reports[nodes["error"]] = {"setup": ["failed"], "teardown": ["passed"]}
    reports[nodes["skipped"]] = {"setup": ["skipped"], "teardown": ["passed"]}
    reports[nodes["incomplete"]] = {"setup": ["passed"]}
    retry.write(tmp_path / layout, {"collected": list(nodes.values()), "reports": reports})
    pipeline.reject(tmp_path, "Cleanup remains unproven.", recoverable=True)
    original = (tmp_path / "final.xml").read_bytes()
    completed = subprocess.run(
        [sys.executable, "-I", str(ROOT / "azext_iot/tests/_ado_pipeline.py"),
         "report-incomplete", "--output", str(tmp_path)],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    result = ET.parse(tmp_path / "published.xml").getroot()
    assert {key: result.get(key) for key in ("tests", "failures", "errors", "skipped")} == {
        "tests": "6", "failures": "1", "errors": "3", "skipped": "1",
    }
    assert "secret-parameter" not in (tmp_path / "published.xml").read_text()
    assert "Attempt execution evidence" not in (tmp_path / "published.xml").read_text()
    assert (tmp_path / "final.xml").read_bytes() == original
    assert retry.read(tmp_path / "rejection.json")["qualifies"] is False


def test_published_results_remove_only_synthetic_recovery_case(tmp_path):
    first = attempt({"a": "passed", "b": "failed", "c": "passed"})
    first["phases"]["tests"]["receipt"]["reports"]["b"] = {"setup": ["failed"], "teardown": ["passed"]}
    assert retry.junit([first], CONTEXT, tmp_path / "final.xml") > 0
    original = (tmp_path / "final.xml").read_bytes()
    retry.published_junit(tmp_path / "final.xml", tmp_path / "published.xml")
    result = ET.parse(tmp_path / "published.xml").getroot()
    assert result.get("tests") == "3" and result.get("failures") == "1"
    assert "Full-service recovery required" not in (tmp_path / "published.xml").read_text()
    assert (tmp_path / "final.xml").read_bytes() == original
    assert retry.pending([first], CONTEXT) == {"tests": ["a", "b", "c"]}


@pytest.mark.parametrize("region,node,condition,reason,excluded", [
    ("australiaeast", "regional", True, "regional", True),
    ("centraluseuap", "regional", True, "regional", False),
    ("", "regional", True, "regional", False),
    ("australiaeast", "other", True, "regional", False),
    ("australiaeast", "regional", False, "regional", False),
    ("australiaeast", "regional", True, "other", False),
])
def test_regional_exclusion_is_limited_to_the_exact_case_and_marker(monkeypatch, region, node, condition, reason, excluded):
    from azext_iot.tests import _ado_retry_plugin as plugin

    monkeypatch.setenv("TEST_REGION", region)
    item = Mock(nodeid=plugin.ADR_REGIONAL_NODE if node == "regional" else "test_other.py::test_other")
    item.iter_markers.return_value = [pytest.mark.skipif(
        condition, reason=plugin.ADR_REGIONAL_REASON if reason == "regional" else "A different precondition",
    ).mark]
    assert plugin.regional_exclusion(item) == (plugin.ADR_REGIONAL_REASON if excluded else None)


@pytest.mark.parametrize("region", ["australiaeast", "centraluseuap"])
def test_real_parallel_plugin_records_regional_exclusion(tmp_path, region):
    from azext_iot.tests import _ado_retry_plugin as plugin

    source = tmp_path / plugin.ADR_REGIONAL_NODE.split("::", 1)[0]
    source.parent.mkdir(parents=True)
    source.write_text(
        "import os\nimport pytest\n"
        "@pytest.mark.xdist_group('adr-g4-mixed-delete-su')\n"
        f"@pytest.mark.skipif(os.environ['TEST_REGION'] != 'centraluseuap', reason={plugin.ADR_REGIONAL_REASON!r})\n"
        "class TestADRLinkDeletedHubIdentityChanges:\n"
        "    def test_adr_link_deleted_hub_identity_changes(self):\n"
        "        pass\n"
        "def test_other():\n"
        "    pass\n",
        encoding="utf-8",
    )
    path = tmp_path / "receipt.json"
    result = subprocess.run(
        [sys.executable, "-m", "pytest", str(source), "--rootdir", str(tmp_path), "-q", "-n", "2",
         "--dist=loadgroup", "-p", "azext_iot.tests._ado_retry_plugin"],
        cwd=tmp_path, capture_output=True, text=True, timeout=60, check=False,
        env=dict(os.environ, TEST_REGION=region, azext_iot_ado_receipt=str(path), PYTEST_ADDOPTS="",
                 PYTHONPATH=os.pathsep.join(dict.fromkeys([str(ROOT), *map(os.path.abspath, sys.path)]))),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    value = retry.read(path)
    assert len(retry.outcomes(value)) == (1 if region == "australiaeast" else 2)
    assert list(value["exclusionReasons"].values()) == (
        [plugin.ADR_REGIONAL_REASON] if region == "australiaeast" else []
    )
    assert set(value["exclusionReasons"]) == set(value["excluded"])


def test_parameter_case_hashes_preserve_identity_without_persisting_secrets():
    assert retry.case_id("test[secret-one]") != retry.case_id("test[secret-two]")
    assert "secret" not in retry.case_id("test[secret-one]")


@pytest.mark.parametrize("names", [
    None, {}, {"a" * 64: "test_case[private-secret]"}, {"b" * 64: "test_case"},
])
def test_invalid_display_names_cannot_publish_parameter_values(names):
    value = receipt({"a" * 64: "passed"})
    value.update(expected=["a" * 64], caseNames=names)
    with pytest.raises(ValueError, match="parameter-free test names") as error:
        retry.outcomes(value)
    assert "private-secret" not in str(error.value)


def test_junit_rejects_conflicting_names_for_the_same_full_hash(tmp_path):
    node = "a" * 64
    first = attempt({node: "failed"})
    first["phases"]["tests"]["expected"] = [node]
    first["phases"]["tests"]["receipt"].update(expected=[node], caseNames={node: "test_original"})
    second = attempt({node: "passed"}, first)
    second["phases"]["tests"]["expected"] = [node]
    second["phases"]["tests"]["receipt"].update(expected=[node], caseNames={node: "test_changed"})
    with pytest.raises(ValueError, match="name changed"):
        retry.junit([first, second], CONTEXT, tmp_path / "final.xml")
    assert not (tmp_path / "final.xml").exists()


def test_invalid_collected_name_is_not_saved_in_the_failure_receipt(tmp_path):
    (tmp_path / "test_cases.py").write_text("def test_case():\n    pass\n", encoding="utf-8")
    (tmp_path / "conftest.py").write_text(
        "def pytest_collection_modifyitems(items):\n"
        "    items[0].originalname = 'test_case[private-parameter]'\n",
        encoding="utf-8",
    )
    path = tmp_path / "receipt.json"
    result = subprocess.run(
        [sys.executable, "-m", "pytest", str(tmp_path), "-q", "-p", "azext_iot.tests._ado_retry_plugin"],
        cwd=tmp_path, capture_output=True, text=True, timeout=60, check=False,
        env=dict(os.environ, azext_iot_ado_receipt=str(path), PYTEST_ADDOPTS="",
                 PYTHONPATH=os.pathsep.join(dict.fromkeys([str(ROOT), *map(os.path.abspath, sys.path)]))),
    )
    assert result.returncode != 0, result.stdout + result.stderr
    assert "private-parameter" not in path.read_text()
    with pytest.raises(ValueError):
        retry.outcomes(retry.read(path))


@pytest.mark.parametrize("services,versions,regions,endpoint", [
    (["Central"], ["3.13"], ["westus"], pipeline.TARGET["PUBLIC_ARM"]),
    (["DPS", "DPS"], ["3.13"], ["westus"], pipeline.TARGET["PUBLIC_ARM"]),
    (["DPS"], ["3.9"], ["westus"], pipeline.TARGET["PUBLIC_ARM"]),
    (["DPS"], ["3.13"], ["westus"], pipeline.TARGET["CANARY_ARM"]),
    (["DPS"], ["3.13"], ["westus", "westus"], pipeline.TARGET["PUBLIC_ARM"]),
])
def test_plan_rejects_unsupported_or_duplicate_configuration(services, versions, regions, endpoint):
    with pytest.raises(ValueError):
        pipeline.plan(services, versions, regions, endpoint)


def test_release_child_plan_fits_every_cohort_in_every_region():
    regions = ["australiaeast", "japaneast", "centralus", "uksouth", "westus", "westus3", "eastus", "westeurope"]
    args = list(retry.SERVICES), ["3.10", "3.13"], regions, pipeline.TARGET["PUBLIC_ARM"]
    assert len(pipeline.plan(*args, release_build_id="900")) == 80
    with pytest.raises(ValueError, match="at most 40"):
        pipeline.plan(*args)


def test_plan_has_all_github_services_and_no_legacy_services():
    jobs = pipeline.plan(list(retry.SERVICES), ["3.10", "3.13"], ["australiaeast"], pipeline.TARGET["PUBLIC_ARM"])
    assert len(jobs) == 10
    assert {job["service"] for job in jobs} == set(retry.SERVICES)
    assert next(job["minutes"] for job in jobs if job["service"] == "ADR") == 210


@pytest.mark.parametrize("kind,parent", [("integration", "0"), ("integration", "456"), ("health", "0")])
@pytest.mark.parametrize("services,scope", [
    (["ADR", "HubData", "DPS", "ADU", "HubControl"], "DPS, Hub, ADU +1"),
    (["HubControl", "ADR"], "HubControl, ADR"),
    (["HubData"], "HubData"),
    (["ADU"], "ADU"),
])
def test_run_title_uses_distinct_planned_services_not_matrix_combinations(kind, parent, services, scope):
    jobs = pipeline.plan(services, ["3.10", "3.13"], ["australiaeast"], pipeline.TARGET["PUBLIC_ARM"])
    assert pipeline.run_title(jobs, kind, "Integration tests", "123", parent, version="1.0.1") == (
        f"iot-123 (1.0.1) ({scope}) (australiaeast)"
    )


@pytest.mark.parametrize("parent", ["0", "456"])
def test_run_title_keeps_target_region_without_option_labels(parent):
    jobs = pipeline.plan(["ADU"], ["3.13"], ["centraluseuap"], pipeline.TARGET["CANARY_ARM"])
    assert pipeline.run_title(jobs, "integration", "Dry run", "123", parent, version="1.0.1") == (
        "iot-123 (1.0.1) (ADU) (centraluseuap)"
    )
    assert pipeline.run_title(jobs, "integration", "Integration tests", "123", parent, version="1.0.1") == (
        "iot-123 (1.0.1) (ADU) (centraluseuap)"
    )


@pytest.mark.parametrize("wheels,version", [
    (["azure_iot-0.25.0-py3-none-any.whl"], "0.25.0"),
    (["azure_iot-0.26.0b1-py3-none-any.whl"], "0.26.0b1"),
    ([], "unknown"),
    (["azure_iot-0.25.0-py3-none-any.whl", "azure_iot-0.26.0-py3-none-any.whl"], "unknown"),
])
def test_results_title_names_service_cli_version_region_python_and_attempt(tmp_path, monkeypatch, wheels, version):
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    for name in wheels:
        (candidate / name).write_bytes(b"wheel")
    monkeypatch.setenv("SYSTEM_JOBATTEMPT", "2")
    completed = subprocess.run(
        [sys.executable, "-I", str(ROOT / "azext_iot/tests/_ado_pipeline.py"), "results-title",
         "--service", "HubData", "--python", "3.13", "--region", "usgovvirginia", "--wheel", "candidate"],
        cwd=tmp_path, capture_output=True, text=True, timeout=30, check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert completed.stdout.splitlines() == [
        f"##vso[task.setvariable variable=testRunTitle]HubData/{version}/usgovvirginia/py3.13/#2"
    ]


def test_results_title_normalizes_values_that_could_break_logging_commands(tmp_path):
    title = pipeline.results_title("DPS", "3.13", "east us;]x", tmp_path / "missing", "1")
    assert title == "DPS/unknown/east-us--x/py3.13/#1"


def test_run_title_compacts_whole_regions_and_retains_unique_build():
    regions = [f"region{index:02d}" + "x" * 56 for index in range(40)]
    jobs = pipeline.plan(["DPS"], ["3.13"], regions, pipeline.TARGET["PUBLIC_ARM"])
    title = pipeline.run_title(jobs, "integration", "Integration tests", "123", version="1.0.1")
    assert title == f"iot-123 (1.0.1) (DPS) ({regions[0]} +39)"
    assert len(title) <= 255


@pytest.mark.parametrize("damage", ["region", "service", "build", "empty"])
def test_run_title_rejects_invalid_plan_values(damage):
    jobs = pipeline.plan(["DPS"], ["3.13"], ["australiaeast"], pipeline.TARGET["PUBLIC_ARM"])
    build = "123"
    if damage in ("region", "service"):
        jobs[0][damage] = "bad\n##vso[task.complete result=Succeeded]"
    elif damage == "build":
        build = "123\ninjected"
    else:
        jobs = []
    with pytest.raises(ValueError):
        pipeline.run_title(jobs, "health", "Integration tests", build)


@pytest.mark.parametrize("with_wheel", [False, True])
def test_title_command_preserves_plan_json_and_does_not_append_on_retry(tmp_path, monkeypatch, capsys, with_wheel):
    path = tmp_path / "plan.json"
    jobs = pipeline.plan(["DPS", "ADR"], ["3.13"], ["australiaeast"], pipeline.TARGET["PUBLIC_ARM"])
    path.write_text(json.dumps(jobs))
    original = path.read_bytes()
    monkeypatch.setenv("BUILD_BUILDID", "123")
    args = [
        "planner", "title", "--plan", str(path), "--kind", "integration", "--mode", "Dry run",
    ]
    expected = "iot-123"
    if with_wheel:
        wheel = tmp_path / "candidate.whl"
        with ZipFile(wheel, "w") as archive:
            archive.writestr("azext_iot/__init__.py", "")
            archive.writestr("azure_iot-1.0.1.dist-info/METADATA", "Name: azure-iot\nVersion: 1.0.1\n")
        args += ["--wheel", str(wheel)]
        expected = "iot-123 (1.0.1) (DPS, ADR) (australiaeast)"
    monkeypatch.setattr(sys, "argv", args)
    for number in ("iot-integration-20261031.1", "iot-integration-123 (australiaeast) (DPS,ADR) (dry-run)"):
        monkeypatch.setenv("BUILD_BUILDNUMBER", number)
        assert pipeline.main() == 0
        assert capsys.readouterr().out.strip() == f"##vso[build.updatebuildnumber]{expected}"
        assert path.read_bytes() == original


def test_live_run_starts_auth_without_admission_requests(tmp_path, mocker, monkeypatch):
    mocker.patch.object(pipeline, "context", return_value=CONTEXT.copy())
    monkeypatch.setenv("SYSTEM_JOBATTEMPT", "1")
    args = SimpleNamespace(
        service="ADR", python="3.13", region="australiaeast", endpoint=CONTEXT["endpoint"],
        wheel=tmp_path, diagnostic=False, history=tmp_path / "history",
    )
    (tmp_path / "candidate.whl").write_bytes(b"offline")
    get = mocker.patch("requests.get", side_effect=AssertionError("Unexpected admission lookup"))
    execute = mocker.patch.object(
        pipeline.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "auth"),
    )
    with pytest.raises(subprocess.CalledProcessError):
        pipeline.run_attempt(args, tmp_path / "attempt")
    execute.assert_called_once()
    assert execute.call_args.args[0][1].endswith("_refresh_ci_auth.py")
    get.assert_not_called()


def test_attempt_selection_is_separate_from_nonqualifying_debug():
    node = pipeline.owned_nodes("DPS")["regular"][0]
    selection = focused.attempt("DPS", "regular", [node], "a" * 64)
    evidence = focused.provenance(selection)
    assert evidence["mode"] == "attempt"
    assert not focused.matches(evidence, None)
    assert not focused.matches(evidence, focused.select("DPS", "regular", [node]))
    assert focused.from_environment({focused.ENV: json.dumps(selection)}, "DPS", "regular") == selection


def test_ado_federation_uses_job_and_service_connection_without_github_token(mocker, monkeypatch):
    names = ("SYSTEM_TEAMPROJECTID", "SYSTEM_PLANID", "SYSTEM_JOBID", "AZURESUBSCRIPTION_SERVICE_CONNECTION_ID")
    for index, name in enumerate(names, 1):
        monkeypatch.setenv(name, f"00000000-0000-0000-0000-{index:012d}")
    monkeypatch.setenv("AZEXT_IOT_CI_AUTH", "ado")
    monkeypatch.setenv("SYSTEM_ACCESSTOKEN", "offline-secret")
    response = Mock(status_code=200)
    response.json.return_value = {"oidcToken": "offline-assertion"}
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    post = mocker.patch.object(auth.requests, "post", return_value=response)
    get = mocker.patch.object(auth.requests, "get", side_effect=AssertionError("GitHub must not be used"))
    assert auth.assertion() == "offline-assertion"
    assert post.call_args.kwargs["params"]["serviceConnectionId"] == os.environ[names[-1]]
    assert post.call_args.kwargs["allow_redirects"] is False
    assert "/jobs/" + os.environ["SYSTEM_JOBID"] + "/oidctoken" in post.call_args.args[0]
    get.assert_not_called()


def test_yaml_exposes_manual_only_integration_default_and_all_services_preset():
    entry_text = (ROOT / ".azure-devops/integration_tests.yml").read_text()
    entry = yaml.safe_load(entry_text)
    parameters = {value["name"]: value for value in entry["parameters"]}
    assert entry["trigger"] == entry["pr"] == "none"
    assert entry["name"] == "iot-$(Build.BuildId)"
    assert entry["appendCommitMessageToRunName"] is False
    assert parameters["mode"]["default"] == "Integration tests"
    assert parameters["mode"]["values"] == ["Dry run", "Integration tests"]
    assert len(entry["stages"]) == 2
    assert entry["stages"][0]["stage"] == "Plan"
    assert [job["job"] for job in entry["stages"][0]["jobs"]] == ["Plan"]
    plan_steps = entry["stages"][0]["jobs"][0]["steps"]
    assert not any("_ado_pipeline.py title" in step.get("bash", "") for step in plan_steps)
    assert "${{ if eq(parameters.mode, 'Integration tests') }}" in entry["stages"][1]
    live_stages = entry["stages"][1]["${{ if eq(parameters.mode, 'Integration tests') }}"]
    build = next(stage for stage in live_stages if stage["stage"] == "Build")
    assert build["variables"]["planArtifact"] == "$[ stageDependencies.Plan.Plan.outputs['plan.artifact'] ]"
    title_step = build["jobs"][0]["steps"][-1]
    assert title_step["displayName"] == "Name run from frozen candidate"
    assert '_ado_pipeline.py title' in title_step["bash"] and '--wheel "$wheel"' in title_step["bash"]
    assert title_step["env"] == {
        "TITLE_PLAN": "$(Pipeline.Workspace)/title-plan/plan.json",
        "RELEASE_CANDIDATE": "$(Pipeline.Workspace)/release-candidate-$(System.JobAttempt)",
        "RUN_MODE": "${{ parameters.mode }}", "RELEASE_BUILD_ID": "$(ReleaseCandidateBuildId)",
    }
    assert parameters["services"]["default"] == list(retry.SERVICES)
    assert parameters["services"]["values"] == list(retry.SERVICES)
    assert parameters["pythonVersions"]["type"] == "stringList"
    text = (ROOT / ".azure-devops/templates/integration-service.yml").read_text()
    assert "RetrySelfTest" not in entry_text + text
    assert "--diagnostic" not in entry_text + text
    assert "continueOnError" not in text and "retryCountOnTaskFailure" not in text
    assert "System.JobAttempt" in text and "failTaskOnMissingResultsFile: true" in text
    assert "indexOf(" not in (ROOT / ".azure-devops/integration_tests.yml").read_text()
    assert "smoke-tests.yml" not in (ROOT / ".azure-devops/integration_tests.yml").read_text()
    template = yaml.safe_load(text)
    steps = template["stages"][0]["jobs"][0]["steps"]
    assert "diagnostic" not in {value["name"] for value in template["parameters"]}
    live = next(step for step in steps if step.get("task") == "AzureCLI@2")
    assert live["env"]["PYTHONPATH"] == "$(testSourceDirectory)"
    assert template["stages"][0]["jobs"][0]["variables"]["${{ else }}"] == {
        "testSourceDirectory": "$(Build.SourcesDirectory)",
    }


def test_service_preset_uses_one_expansion_for_plan_stages_and_gate():
    entry = yaml.safe_load((ROOT / ".azure-devops/integration_tests.yml").read_text())
    services = next(value for value in entry["variables"] if value.get("name") == "servicesCsv")
    assert services == {"name": "servicesCsv", "value": "${{ join(',', parameters.services) }}"}
    plan = next(step for step in entry["stages"][0]["jobs"][0]["steps"] if "bash" in step)
    assert plan["env"]["SERVICES"] == "${{ replace(variables.servicesCsv, ',', ' ') }}"
    assert plan["env"]["REGIONS"] == "${{ replace(variables.TestRegion, ',', ' ') }}"
    integration = entry["stages"][1]["${{ if eq(parameters.mode, 'Integration tests') }}"]
    nonempty = "${{ if ne(variables.servicesCsv, '') }}"
    each = "${{ each service in split(variables.servicesCsv, ',') }}"
    stages = next(value[nonempty] for value in integration if nonempty in value)
    assert stages == [{each: [{
        "template": "templates/integration-service.yml",
        "parameters": {
            "service": "${{ service }}", "pythonVersions": "${{ join(' ', parameters.pythonVersions) }}",
            "regions": "${{ split(variables.TestRegion, ',') }}",
            "subscription": "${{ variables.TestSubscription }}", "resourceGroup": "${{ variables.TestResourceGroup }}",
            "armResource": "${{ variables.TestArmResource }}",
            "azureServiceConnection": "${{ variables.TestAzureServiceConnection }}",
        },
    }]}]
    gate = next(value for value in integration if value.get("stage") == "Qualify")
    assert gate["dependsOn"] == ["Plan", "Build", "Lint", "Unit", {nonempty: [{each: ["${{ service }}"]}]}]


def test_cloud_profile_fixes_sovereign_regions_independently_of_public_selection():
    entry = yaml.safe_load((ROOT / ".azure-devops/integration_tests.yml").read_text())
    profile = next(value for value in entry["variables"] if "template" in value)
    assert profile["parameters"]["cloud"] == "${{ lower(parameters.cloud) }}"
    assert profile["parameters"]["region"] == "${{ join(',', parameters.regions) }}"
    template = yaml.safe_load((ROOT / ".azure-devops/templates/integration-profile.yml").read_text())
    for cloud, region in {
        "public": "${{ lower(replace(parameters.region, ' ', '')) }}",
        "fairfax": "usgovvirginia", "mooncake": "chinaeast2",
    }.items():
        settings = next(value["${{ if eq(parameters.cloud, '" + cloud + "') }}"]
                        for value in template["variables"] if "${{ if eq(parameters.cloud, '" + cloud + "') }}" in value)
        assert next(value["value"] for value in settings if value["name"] == "TestRegion") == region


@pytest.mark.parametrize("step_name", ["install", "live"])
def test_standalone_runners_and_children_inherit_candidate_dependencies(tmp_path, step_name):
    template = yaml.safe_load((ROOT / ".azure-devops/templates/integration-service.yml").read_text())
    steps = template["stages"][0]["jobs"][0]["steps"]
    install = next(step["bash"] for step in steps if "bash" in step)
    live = next(step["inputs"]["inlineScript"] for step in steps if step.get("task") == "AzureCLI@2")
    export = 'export PYTHONPATH="$PYTHONPATH:$AZURE_EXTENSION_DIR/azure-iot"'
    assert export in install and export in live
    probe = '"from azext_iot import _factory; from azext_iot.tests import _ado_retry_plugin"'
    assert install.index(export) < install.index("python -c " + probe)
    assert 'PYTHONPATH="$PYTHONPATH:$extension" .tox/DPS-int/bin/python -c' in install
    assert live.index(export) < live.index("python azext_iot/tests/_ado_pipeline.py run")

    checkout = tmp_path / "checkout"
    extension_root = tmp_path / "extensions"
    dependency_dir = extension_root / "azure-iot"
    checkout.mkdir()
    dependency_dir.mkdir(parents=True)
    (checkout / "ado_runtime_probe.py").write_text("ORIGIN = 'checkout'\n", encoding="utf-8")
    (dependency_dir / "ado_runtime_probe.py").write_text("ORIGIN = 'candidate'\n", encoding="utf-8")
    (dependency_dir / "ado_runtime_dependency.py").write_text("AVAILABLE = True\n", encoding="utf-8")
    script = install if step_name == "install" else live
    assignment = next(line.strip() for line in script.splitlines() if line.strip().startswith("export PYTHONPATH="))
    parts = assignment.split("=", 1)[1].strip('"').split(":")
    pythonpath = os.pathsep.join(Template(part).substitute(
        PYTHONPATH=str(checkout), AZURE_EXTENSION_DIR=str(extension_root),
    ) for part in parts)
    environment = dict(os.environ, PYTHONPATH=pythonpath, PYTHONNOUSERSITE="1")
    check = (
        "import ado_runtime_probe, ado_runtime_dependency;"
        "assert ado_runtime_probe.ORIGIN == 'checkout';"
        "assert ado_runtime_dependency.AVAILABLE"
    )
    command = [
        sys.executable, "-S", "-c", check + ";import subprocess,sys;"
        f"subprocess.run([sys.executable,'-S','-c',{check!r}],check=True)",
    ]
    result = subprocess.run(command, cwd=tmp_path, env=environment, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    environment["PYTHONPATH"] = str(checkout)
    missing = subprocess.run(command, cwd=tmp_path, env=environment, capture_output=True, text=True, check=False)
    assert missing.returncode != 0 and "ModuleNotFoundError" in missing.stderr


# Release children skip Lint/Unit; every other run still requires both to pass.
SOURCE_CHECKS = (
    "or(and(eq(dependencies.Lint.result, 'Succeeded'), eq(dependencies.Unit.result, 'Succeeded')), "
    "and(ne(variables['ReleaseCandidateBuildId'], '0'), "
    "eq(dependencies.Lint.result, 'Skipped'), eq(dependencies.Unit.result, 'Skipped')))"
)
# Service stages wait only for Lint, so they run in parallel with Unit.
LINT_CHECK = (
    "or(eq(dependencies.Lint.result, 'Succeeded'), "
    "and(ne(variables['ReleaseCandidateBuildId'], '0'), eq(dependencies.Lint.result, 'Skipped')))"
)


def test_unit_follows_lint_and_source_stages_keep_artifacts():
    entry = yaml.safe_load((ROOT / ".azure-devops/integration_tests.yml").read_text())
    integration = entry["stages"][1]["${{ if eq(parameters.mode, 'Integration tests') }}"]
    stages = {stage["stage"]: stage for stage in integration if "stage" in stage}
    assert list(stages) == ["Build", "Lint", "Unit", "Qualify"]
    assert stages["Build"]["dependsOn"] == stages["Lint"]["dependsOn"] == "Plan"
    assert stages["Unit"]["dependsOn"] == ["Plan", "Lint"]
    for name in ("Build", "Lint", "Unit"):
        assert [job["job"] for job in stages[name]["jobs"]] == ([name, "UnitGate"] if name == "Unit" else [name])
    build_steps = stages["Build"]["jobs"][0]["steps"]
    published = [step for step in build_steps if step.get("artifact") == "integration-wheel-$(System.JobAttempt)"]
    assert len(published) == 2
    assert {step["condition"] for step in published} == {
        f"and(succeeded(), {comparison}(variables['ReleaseCandidateBuildId'], '0'))" for comparison in ("eq", "ne")
    }
    lint = next(step["bash"] for step in stages["Lint"]["jobs"][0]["steps"] if "bash" in step)
    unit_steps = stages["Unit"]["jobs"][0]["steps"]
    unit = next(step["bash"] for step in unit_steps if "bash" in step)
    assert "python -m tox r -e lint -vv" in lint
    assert "python-azcur-unit" not in lint
    assert "python -m tox r -e python-azcur-unit -vv" in unit
    assert "lint" not in unit
    publish = next(step for step in unit_steps if step.get("task") == "PublishTestResults@2")
    assert publish["inputs"]["failTaskOnFailedTests"] is True
    assert publish["inputs"]["failTaskOnMissingResultsFile"] is True
    assert any(step.get("artifact") == "integration-unit-coverage-$(System.JobAttempt)"
               for step in stages["Unit"]["jobs"][1]["steps"])
    assert stages["Qualify"]["dependsOn"][:4] == ["Plan", "Build", "Lint", "Unit"]
    for name in ("Lint", "Unit"):
        assert stages[name]["condition"] == "and(succeeded(), eq(variables['ReleaseCandidateBuildId'], '0'))"
    assert " ".join(stages["Qualify"]["condition"].split()) == (
        "and(not(canceled()), not(failed()), "
        "eq(dependencies.Plan.result, 'Succeeded'), eq(dependencies.Build.result, 'Succeeded'), " + SOURCE_CHECKS + ")"
    )


@pytest.mark.parametrize("service", ["DPS", "HubControl", "ADU"])
@pytest.mark.parametrize("missing", [False, True])
@pytest.mark.skipif(sys.platform != "linux", reason="Executes the Ubuntu AzureCLI Bash step offline.")
def test_live_dps_keeps_its_own_constraint_and_rejects_missing_snapshot(tmp_path, service, missing):
    template = yaml.safe_load((ROOT / ".azure-devops/templates/integration-service.yml").read_text())
    steps = template["stages"][0]["jobs"][0]["steps"]
    live = next(step["inputs"]["inlineScript"] for step in steps if step.get("task") == "AzureCLI@2")
    locks = tmp_path / "dependency-lock"
    locks.mkdir()
    constraint = locks / "dps.txt"
    if not missing:
        constraint.write_text("azure-cli==2.93.0\n", encoding="utf-8")
    probe = tmp_path / "constraint-used"
    environment = dict(
        os.environ, SERVICE=service, servicePrincipalId="offline", tenantId="offline",
        TEST_ENDPOINT="https://management.usgovcloudapi.net", PYTHONPATH="", AZURE_EXTENSION_DIR=str(tmp_path),
        TEST_PYTHON="3.13", TEST_REGION="usgovvirginia", HISTORY=str(tmp_path), PROBE=str(probe),
    )
    environment.pop("PIP_CONSTRAINT", None)
    result = subprocess.run(
        ["bash", "-c", 'python() { printf "%s" "${PIP_CONSTRAINT-}" > "$PROBE"; }\n' + live],
        cwd=tmp_path, env=environment, capture_output=True, text=True, timeout=30, check=False,
    )
    if service == "DPS" and missing:
        assert result.returncode != 0 and not probe.exists()
        assert "dps.txt" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert probe.read_text() == (str(constraint) if service == "DPS" else "")


def test_pipeline_adapts_shared_four_shards_and_unit_gate_without_cross_job_cache():
    entry = yaml.safe_load((ROOT / ".azure-devops/integration_tests.yml").read_text())
    stages = entry["stages"][1]["${{ if eq(parameters.mode, 'Integration tests') }}"]
    unit = next(stage for stage in stages if stage.get("stage") == "Unit")
    job, gate = unit["jobs"]
    assert "$(" not in job["displayName"]
    assert job["strategy"]["maxParallel"] == 4
    assert {value["shard"] for value in job["strategy"]["matrix"].values()} == {1, 2, 3, 4}
    assert gate["dependsOn"] == "Unit" and "condition" not in gate
    assert any(step.get("artifact") == "unit-shard-$(shard)-$(System.JobAttempt)" for step in job["steps"])
    run = next(step for step in job["steps"] if "bash" in step)
    assert "--unit-shard" in run["bash"] and "--unit-shard-output" in run["bash"]
    assert run["env"]["COVERAGE_FILE"].endswith("/coverage.dat")
    assert run["env"]["UNIT_RUN_ID"] == "$(Build.BuildId)"
    assert run["env"]["UNIT_COMMIT"] == "$(Build.SourceVersion)"
    assert run["env"]["UNIT_ATTEMPT"] == "$(System.JobAttempt)"
    combine = next(step for step in gate["steps"] if "bash" in step)
    assert "_unit_shards.py" in combine["bash"]
    assert combine["env"] == {name: run["env"][name] for name in ("UNIT_RUN_ID", "UNIT_COMMIT")}
    assert not (ROOT / ".azure-devops/templates/pip-cache.yml").exists()
    assert "PIP_CACHE_DIR" not in run["env"]
    assert "pip-cache" not in str(stages) and "Cache@2" not in str(stages)
    assert "condition" not in run


def test_service_stages_require_all_prechecks_but_remain_independent_retry_targets():
    template = yaml.safe_load((ROOT / ".azure-devops/templates/integration-service.yml").read_text())
    stage, = template["stages"]
    assert stage["stage"] == "${{ parameters.service }}"
    assert stage["${{ else }}"]["dependsOn"] == ["Build", "Lint"]
    assert " ".join(stage["${{ else }}"]["condition"].split()) == (
        "and(not(canceled()), eq(dependencies.Build.result, 'Succeeded'), " + LINT_CHECK + ")"
    )
    monitor = stage["${{ if parameters.monitor }}"]
    assert monitor["dependsOn"] == ["Prepare", "Build", "Lint"]
    assert "dependencies.Unit" not in json.dumps(monitor)
    assert stage["jobs"][0]["strategy"]["maxParallel"] == 0
    assert "$(" not in stage["jobs"][0]["displayName"]
    steps = stage["jobs"][0]["steps"]
    fallback = next(step for step in steps if "report-incomplete" in step.get("bash", ""))
    publish = next(step for step in steps if step.get("publish") == "$(testSourceDirectory)/attempt")
    assert steps.index(fallback) < steps.index(publish)
    assert fallback["condition"] == publish["condition"] == "always()"
    assert fallback["env"]["PYTHONPATH"] == "$(testSourceDirectory)"


@pytest.mark.parametrize("service", ["DPS", "HubControl", "HubData"])
def test_native_owned_phases_require_absence_and_restore_ambient_handoff(tmp_path, mocker, monkeypatch, service):
    selection = tmp_path / "selection.json"
    retry.write(selection, {"context": dict(CONTEXT, service=service)})
    monkeypatch.setenv("azext_iot_cleanup_handoff", "original")

    def execute(_selection, _output):
        assert "azext_iot_cleanup_handoff" not in os.environ
        raise ValueError("phase failed")

    mocker.patch.object(pipeline, "_phase", side_effect=execute)
    with pytest.raises(ValueError, match="phase failed"):
        pipeline.phase(selection, tmp_path / "phase")
    assert os.environ["azext_iot_cleanup_handoff"] == "original"


@pytest.mark.parametrize("field,value", [
    ("resourceGroup", "foreign-group"), ("attempt", 2), ("identity", {"build": "foreign"}),
])
@pytest.mark.usefixtures("isolated_phase_environment")
def test_generic_ownership_manifest_is_bound_before_any_execution(tmp_path, mocker, monkeypatch, field, value):
    from azext_iot.tests import _owned_resources as owned

    selection = tmp_path / "selection.json"
    retry.write(selection, {"context": CONTEXT, "phase": "tests", "nodes": [], "expected": [], "sequence": 1})
    manifest = tmp_path / "manifest.json"
    identity = pipeline.ownership_identity(CONTEXT, 1)
    identity[field] = value
    owned.create_context(manifest, **identity)
    monkeypatch.setenv(pipeline.OWNERSHIP_MANIFEST, str(manifest))
    monkeypatch.setenv("SYSTEM_JOBATTEMPT", "1")
    execute = mocker.patch("azext_iot.tests._dps_phase_runner.child")
    cleanup = mocker.patch.object(owned, "cleanup")
    with pytest.raises(ValueError, match="another job attempt"):
        pipeline.phase(selection, tmp_path / "phase")
    execute.assert_not_called()
    cleanup.assert_not_called()


def test_ownership_manifest_is_published_before_service_credentials_are_used():
    template = yaml.safe_load((ROOT / ".azure-devops/templates/integration-service.yml").read_text())
    steps = template["stages"][0]["jobs"][0]["steps"]
    condition = "${{ if or(eq(parameters.service, 'ADU'), eq(parameters.service, 'ADR')) }}"
    group = next(step for step in steps if condition in step)
    prepare, publish = group[condition]
    execution = next(step for step in steps if step.get("task") == "AzureCLI@2")
    assert "ownership --service" in prepare["bash"]
    assert publish["publish"] == "$(testSourceDirectory)/resource-ownership"
    assert steps.index(group) < steps.index(execution)
    assert execution["env"][pipeline.OWNERSHIP_MANIFEST].startswith(publish["publish"] + "/")


@pytest.mark.parametrize("service", ["ADR", "ADU"])
@pytest.mark.parametrize("teardown_failed", [False, True])
@pytest.mark.parametrize("cleanup_failed", [False, True])
@pytest.mark.parametrize("execution_state", [(False, False), (False, True), (True, False)])
@pytest.mark.usefixtures("isolated_phase_environment")
def test_generic_phase_verifies_owned_cleanup(
        tmp_path, mocker, monkeypatch, service, teardown_failed, cleanup_failed, execution_state):
    monkeypatch.delenv("azext_iot_ado_resource_scope", raising=False)
    output = tmp_path / "phase"
    selection = tmp_path / "selection.json"
    ctx = dict(CONTEXT, service=service)
    retry.write(selection, {
        "context": ctx, "phase": "tests", "nodes": [],
        "expected": [], "sequence": 1,
    })
    manifest = tmp_path / "manifest.json"
    pipeline.prepare_ownership(ctx, manifest, 1)
    monkeypatch.setenv(pipeline.OWNERSHIP_MANIFEST, str(manifest))
    monkeypatch.setenv("SYSTEM_JOBATTEMPT", "1")
    cleanup = mocker.patch("azext_iot.tests._owned_resources.cleanup")
    if cleanup_failed:
        cleanup.side_effect = RuntimeError("Owned cleanup incomplete")

    def execute(command, env, _log, runtime, cleanup):
        assert [arg for arg in command if arg.startswith("--timeout")] == ["--timeout=900"]
        assert "faulthandler_timeout=960" in command
        assert runtime == (130 if service == "ADU" else 160) * 60
        assert cleanup == 600
        assert "azext_iot_ado_resource_scope" not in env
        assert env["AZEXT_TEST_OWNERSHIP"] == str(output / "ownership.json")
        assert "azext_iot.tests._ado_ownership_plugin" in command
        value = receipt({"case": "passed"})
        value["expected"] = ["case"]
        if teardown_failed:
            value["reports"]["case"]["teardown"] = ["failed"]
            value["exitstatus"] = 1
        retry.write(env["azext_iot_ado_receipt"], value)
        return {"exit_code": value["exitstatus"], "timed_out": execution_state[0], "interrupted": execution_state[1]}

    mocker.patch("azext_iot.tests._dps_phase_runner.child", side_effect=execute)
    if cleanup_failed:
        with pytest.raises(RuntimeError, match="Owned cleanup incomplete"):
            pipeline.phase(selection, output)
        assert not (output / "phase.json").exists()
    elif any(execution_state):
        with pytest.raises(ValueError, match="interrupted execution"):
            pipeline.phase(selection, output)
        assert not (output / "phase.json").exists()
    else:
        pipeline.phase(selection, output)
        assert retry.read(output / "phase.json")["safe"]
        assert retry.read(output / "phase.json")["cleanupMode"] == "verified"
    cleanup_seconds = 540 if any(execution_state) else (60 if service == "ADU" else 25) * 60
    cleanup.assert_called_once_with(output / "ownership.json", timeout=cleanup_seconds,
                                    dependency_reserve=cleanup_seconds // 4 if service == "ADU" else 0)
    budget = pipeline.BUDGETS[service]["ado"]
    assert budget["test_minutes"] + 10 + budget["cleanup_minutes"] + 10 <= budget["phase_minutes"]
    assert retry.read(output / "ownership.json") == retry.read(manifest)


@pytest.mark.parametrize("name", pipeline.GENERIC_PHASE_OVERRIDES)
@pytest.mark.usefixtures("isolated_phase_environment")
def test_generic_phase_still_rejects_external_fixture_and_selection_overrides(tmp_path, monkeypatch, name):
    monkeypatch.setenv(name, "sentinel")
    selection = tmp_path / "selection.json"
    retry.write(selection, {
        "context": CONTEXT, "phase": "tests", "nodes": [], "expected": [], "sequence": 1,
    })
    with pytest.raises(ValueError, match="Fresh service attempts reject"):
        pipeline.phase(selection, tmp_path / "phase")


@pytest.mark.parametrize("workers", ["0", "2"])
def test_real_plugin_records_outcomes_without_intercepting_http(tmp_path, workers):
    scope = {key: CONTEXT[key] for key in ("subscription", "resource_group")}
    for name, provider in (("hub", "Microsoft.Devices"), ("adu", "Microsoft.DeviceUpdate")):
        url = (f"https://management.azure.com/subscriptions/{scope['subscription']}"
               f"/providers/{provider}/checkNameAvailability?api-version=1&sig=private-secret")
        (tmp_path / f"test_{name}.py").write_text(
            "import requests\n"
            "def test_resource(monkeypatch):\n"
            "    sent = []\n"
            "    def send(adapter, request, **kwargs):\n"
            "        sent.append(request.method)\n"
            "        response = requests.Response()\n"
            "        response.status_code = 200\n"
            "        return response\n"
            "    monkeypatch.setattr(requests.adapters.HTTPAdapter, 'send', send)\n"
            f"    requests.post({url!r})\n"
            "    for method in ('PUT', 'PATCH', 'DELETE'):\n"
            "        requests.request(method, 'https://management.azure.com/subscriptions/other/'\n"
            "                          'resourceGroups/other/providers/Microsoft.Resources/deployments/test')\n"
            "    assert sent == ['POST', 'PUT', 'PATCH', 'DELETE']\n",
            encoding="utf-8",
        )
    path = tmp_path / "receipt.json"
    result = subprocess.run(
        [sys.executable, "-m", "pytest", str(tmp_path), "-q", "-n", workers, "--dist=loadfile",
         "-p", "azext_iot.tests._ado_retry_plugin"],
        cwd=tmp_path, capture_output=True, text=True, timeout=60, check=False,
        env=dict(os.environ, azext_iot_ado_receipt=str(path), azext_iot_ado_resource_scope=json.dumps(scope),
                 PYTEST_ADDOPTS="", PYTHONPATH=os.pathsep.join(dict.fromkeys([str(ROOT), *map(os.path.abspath, sys.path)]))),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    value = retry.read(path)
    assert "resourceScope" not in value and "resourceRoots" not in value
    assert "private-secret" not in path.read_text()
    assert len(retry.outcomes(value)) == 2


@pytest.mark.skipif(sys.platform != "linux", reason="ADO controller uses Linux process groups")
@pytest.mark.usefixtures("isolated_phase_environment")
def test_real_offline_first_failure_then_manual_exact_case_recovery(tmp_path, monkeypatch, capsys):
    wheel = tmp_path / "wheel"
    wheel.mkdir()
    (wheel / "offline.whl").write_bytes(b"offline candidate hash only")
    history = tmp_path / "history"
    history.mkdir()
    retry.write(history / "integration-plan-1/plan.json", [{
        "service": "RetrySelfTest", "python": "3.13", "region": "australiaeast",
        "endpoint": pipeline.TARGET["PUBLIC_ARM"],
    }])
    original = history / "integration-wheel-1"
    original.mkdir()
    (original / "offline.whl").write_bytes((wheel / "offline.whl").read_bytes())
    monkeypatch.setenv("BUILD_BUILDID", "offline-123")
    monkeypatch.setenv("BUILD_SOURCEVERSION", "a" * 40)
    environment = dict(
        os.environ, BUILD_BUILDID="offline-123", SYSTEM_DEFINITIONID="147", BUILD_SOURCEVERSION="a" * 40,
        SYSTEM_JOBATTEMPT="1", AZURE_TEST_RUN_LIVE="False",
        PYTHONPATH=os.pathsep.join(dict.fromkeys([str(ROOT), *map(os.path.abspath, sys.path)])),
    )
    command = [
        sys.executable, str(ROOT / "azext_iot/tests/_ado_pipeline.py"), "run",
        "--service", "RetrySelfTest", "--python", "3.13", "--region", "australiaeast",
        "--endpoint", pipeline.TARGET["PUBLIC_ARM"], "--wheel", str(wheel), "--history", str(history), "--diagnostic",
    ]
    first = subprocess.run(command + ["--output", str(history / "first")], env=environment,
                           cwd=ROOT, capture_output=True, text=True, timeout=120, check=False)
    assert first.returncode == 1, first.stdout + first.stderr
    record = retry.read(history / "first/attempt.json")
    assert record["executionErrors"] == [], first.stdout + first.stderr
    assert len(record["phases"]["tests"]["receipt"]["collected"]) == 3
    assert len(retry.pending([record], record["context"])["tests"]) == 1
    with pytest.raises(ValueError, match="Unresolved"):
        pipeline.gate(history)
    environment["SYSTEM_JOBATTEMPT"] = "2"
    second = subprocess.run(command + ["--output", str(history / "second")], env=environment,
                            cwd=ROOT, capture_output=True, text=True, timeout=120, check=False)
    assert second.returncode == 0, second.stdout + second.stderr
    recovered = retry.read(history / "second/attempt.json")
    assert len(recovered["phases"]["tests"]["receipt"]["collected"]) == 1
    assert not retry.pending([record, recovered], record["context"])
    assert record == retry.read(history / "first/attempt.json")
    pipeline.gate(history)
    assert "NOT release qualification" in capsys.readouterr().out
    environment["SYSTEM_JOBATTEMPT"] = "3"
    third = subprocess.run(command + ["--output", str(history / "third")], env=environment,
                           cwd=ROOT, capture_output=True, text=True, timeout=120, check=False)
    assert third.returncode == 0, third.stdout + third.stderr
    assert retry.read(history / "third/attempt.json")["mode"] == "reuse"
    assert not (history / "third/tests").exists()
    pipeline.gate(history)
    monkeypatch.setenv("SYSTEM_JOBATTEMPT", "4")
    pipeline.reject(history / "fourth", "login did not complete", recoverable=True,
                    service="RetrySelfTest", python="3.13", region="australiaeast")
    with pytest.raises(ValueError, match="full-service recovery"):
        pipeline.gate(history)
    environment["SYSTEM_JOBATTEMPT"] = "5"
    fifth = subprocess.run(command + ["--output", str(history / "fifth")], env=environment,
                           cwd=ROOT, capture_output=True, text=True, timeout=120, check=False)
    assert fifth.returncode == 0, fifth.stdout + fifth.stderr
    full = retry.read(history / "fifth/attempt.json")
    assert full["mode"] == "full" and full["missingAttempts"] == [4]
    assert len(full["phases"]["tests"]["receipt"]["collected"]) == 3
    pipeline.gate(history)


def test_final_gate_requires_every_scheduled_combination(tmp_path, monkeypatch):
    monkeypatch.setenv("BUILD_BUILDID", CONTEXT["build"])
    monkeypatch.setenv("BUILD_SOURCEVERSION", CONTEXT["commit"])
    retry.write(tmp_path / "integration-plan-1/plan.json", [
        {"service": service, "python": "3.13", "region": "australiaeast", "endpoint": CONTEXT["endpoint"]}
        for service in ("ADR", "ADU")
    ])
    retry.write(tmp_path / "attempt-ADR/attempt.json", attempt(dict.fromkeys(("a", "b", "c"), "passed")))
    with pytest.raises(ValueError, match="combinations"):
        pipeline.gate(tmp_path)


def test_duplicate_attempt_artifacts_rejected(tmp_path):
    record = attempt({"a": "passed", "b": "failed", "c": "passed"})
    retry.write(tmp_path / "one/attempt.json", record)
    retry.write(tmp_path / "two/attempt.json", deepcopy(record))
    with pytest.raises(ValueError):
        retry.load_history(tmp_path, CONTEXT)


@pytest.mark.parametrize("changed", ["deleted", "modified", "ledger"])
def test_raw_artifacts_are_required_and_immutable(tmp_path, changed):
    record = attempt({"a": "passed", "b": "passed", "c": "passed"})
    path = tmp_path / "tests/phase.json"
    retry.write(path, record["phases"]["tests"])
    record["evidence"] = retry.evidence(tmp_path)
    retry.verify_artifacts(tmp_path / "attempt.json", record)
    if changed == "deleted":
        path.unlink()
    elif changed == "modified":
        path.write_text("{}")
    else:
        record["phases"]["tests"]["safe"] = False
    with pytest.raises(ValueError):
        retry.verify_artifacts(tmp_path / "attempt.json", record)


def test_missing_intermediate_native_attempt_forces_full_service(tmp_path, monkeypatch, mocker):
    first = attempt({"a": "passed", "b": "failed", "c": "passed"})
    ctx = dict(CONTEXT, service="RetrySelfTest", diagnostic="true")
    first["context"] = ctx
    mocker.patch.object(pipeline, "context", return_value=ctx)
    monkeypatch.setitem(pipeline.RETRY, "load_history", lambda *_: [first])
    monkeypatch.setenv("SYSTEM_JOBATTEMPT", "3")
    args = SimpleNamespace(
        service="RetrySelfTest", python="3.13", region="australiaeast", endpoint=CONTEXT["endpoint"],
        wheel=tmp_path, diagnostic=True, history=tmp_path / "history", output=tmp_path / "attempt",
    )
    (tmp_path / "candidate.whl").write_bytes(b"offline")

    def execute(command, _env, _log, *_args):
        selection = retry.read(command[command.index("--selection") + 1])
        assert selection["nodes"] == []
        assert selection["expected"] == ["a", "b", "c"]
        folder = Path(command[command.index("--output") + 1])
        retry.write(folder / "phase.json", {
            "expected": ["a", "b", "c"], "safe": True, "receipt": receipt(dict.fromkeys(("a", "b", "c"), "passed")),
        })
        return {"exit_code": 0, "timed_out": False, "interrupted": False}

    mocker.patch("azext_iot.tests._dps_phase_runner.child", side_effect=execute)
    assert pipeline.run(args) == 0
    record = retry.read(args.output / "attempt.json")
    assert record["mode"] == "full" and record["missingAttempts"] == [2]
    assert not retry.pending([first, record], ctx)


@pytest.mark.parametrize("reporting_failure", [False, True])
def test_controller_keeps_all_completed_sibling_phases_when_one_fails(tmp_path, monkeypatch, mocker, reporting_failure):
    ctx = dict(CONTEXT, service="RetrySelfTest", diagnostic="true")
    mocker.patch.object(pipeline, "context", return_value=ctx)
    mocker.patch.object(pipeline, "owned_nodes", return_value={name: ["case"] for name in ("bad", "one", "two")})
    monkeypatch.setenv("SYSTEM_JOBATTEMPT", "1")
    args = SimpleNamespace(
        service="RetrySelfTest", python="3.13", region="australiaeast", endpoint=ctx["endpoint"],
        wheel=tmp_path, diagnostic=True, history=tmp_path / "history", output=tmp_path / "attempt",
    )
    (tmp_path / "candidate.whl").write_bytes(b"offline")
    if reporting_failure:
        mocker.patch.object(pipeline, "cleanup_report", side_effect=ValueError("Invalid cleanup evidence"))

    def execute(command, _env, _log, *_args):
        folder = Path(command[command.index("--output") + 1])
        code = int(folder.name == "bad")
        if not code:
            retry.write(folder / "phase.json", {"expected": ["case"], "safe": True, "receipt": receipt({"case": "passed"})})
        else:
            pipeline.reject(folder, "Independent cleanup proof is missing.")
        return {"exit_code": code, "timed_out": False, "interrupted": False}

    mocker.patch("azext_iot.tests._dps_phase_runner.child", side_effect=execute)
    with pytest.raises(ValueError, match="bad:"):
        pipeline.run(args)
    record = retry.read(args.output / "attempt.json")
    assert set(record["phases"]) == {"one", "two"}
    assert record["executionErrors"] == [
        "bad: Independent cleanup proof is missing.",
        *(["Cleanup reporting failed (ValueError)."] if reporting_failure else []),
    ]
    retry.verify_artifacts(args.output / "attempt.json", record)
    assert (args.output / "rejection.json").is_file()
    assert (args.output / "final.xml").is_file()
    if reporting_failure:
        assert "Cleanup reporting also failed" in (args.output / "summary.md").read_text()


def test_full_fallback_dispatches_every_service_phase(tmp_path, monkeypatch, mocker):
    ctx = dict(CONTEXT, service="RetrySelfTest", diagnostic="true")
    first = attempt({"a": "passed", "b": "failed", "c": "passed"})
    first["context"] = ctx
    first["phases"]["tests"]["receipt"]["reports"]["b"] = {"setup": ["failed"], "teardown": ["passed"]}
    first["phases"]["passing-phase"] = deepcopy(attempt(dict.fromkeys(("a", "b", "c"), "passed"))["phases"]["tests"])
    manifests = dict.fromkeys(first["phases"], ["a", "b", "c"])
    mocker.patch.object(pipeline, "context", return_value=ctx)
    mocker.patch.object(pipeline, "owned_nodes", return_value=manifests)
    monkeypatch.setitem(pipeline.RETRY, "load_history", lambda *_: [first])
    monkeypatch.setenv("SYSTEM_JOBATTEMPT", "2")
    (tmp_path / "candidate.whl").write_bytes(b"offline")
    args = SimpleNamespace(
        service="RetrySelfTest", python="3.13", region="australiaeast", endpoint=ctx["endpoint"],
        wheel=tmp_path, diagnostic=True, history=tmp_path / "history", output=tmp_path / "attempt",
    )

    def execute(command, _env, _log, *_args):
        selection = retry.read(command[command.index("--selection") + 1])
        assert selection["nodes"] == ["a", "b", "c"]
        folder = Path(command[command.index("--output") + 1])
        retry.write(folder / "phase.json", {
            "expected": ["a", "b", "c"], "safe": True, "receipt": receipt(dict.fromkeys(("a", "b", "c"), "passed")),
        })
        return {"exit_code": 0, "timed_out": False, "interrupted": False}

    child = mocker.patch("azext_iot.tests._dps_phase_runner.child", side_effect=execute)
    assert pipeline.run(args) == 0
    assert child.call_count == 2
    record = retry.read(args.output / "attempt.json")
    assert record["mode"] == "full" and set(record["phases"]) == set(manifests)


@pytest.mark.parametrize("primary_failure", [False, True])
def test_actual_cleanup_ledger_never_promotes_failed_cleanup(primary_failure):
    from azext_iot.tests.adr._helpers import CleanupLedger

    def failed_cleanup():
        raise TimeoutError("Original cleanup confirmation failed.")

    with pytest.raises(AssertionError) as captured:
        with CleanupLedger() as ledger:
            ledger.register("offline-owned", failed_cleanup)
            assert not primary_failure, "Original test assertion."
    assert not retry.retryable_failure(captured.value)
    if primary_failure:
        assert str(captured.value).startswith("Original test assertion.")
        assert type(captured.value) is AssertionError
    else:
        assert isinstance(captured.value, retry.InfrastructureFailure)


def test_actual_full_infra_finally_cleanup_marks_the_original_assertion(mocker):
    from azext_iot.tests.adr._helpers import ADRFullInfraHelper
    helper = ADRFullInfraHelper()
    helper._owned_resources = {("namespace", "offline-owned", "offline-rg"): None}
    mocker.patch.object(helper, "_cleanup_owned_resource", side_effect=TimeoutError("Cleanup confirmation failed"))
    with pytest.raises(AssertionError) as captured:
        try:
            assert False, "Primary test failure"
        finally:
            helper.cleanup_full_infra()
    assert type(captured.value) is AssertionError
    assert "Primary test failure" in str(captured.value)
    assert not retry.retryable_failure(captured.value)


def test_wrapped_cleanup_failure_cannot_be_misclassified_as_a_test_failure():
    with pytest.raises(RuntimeError) as captured:
        try:
            raise retry.CleanupFailure("private cleanup detail")
        except retry.CleanupFailure:
            raise RuntimeError("wrapped") from None
    assert not retry.retryable_failure(captured.value)
    captured.value.__context__.__context__ = captured.value
    assert not retry.retryable_failure(captured.value)


@pytest.mark.parametrize("classification", [None, "true", 1, []])
@pytest.mark.parametrize("cleanup_verified", [False, True])
def test_missing_or_malformed_failure_classification_never_becomes_cleanup_recovery(classification, cleanup_verified):
    value = receipt({"failed": "failed"})
    value["retryableFailures"]["failed"] = classification
    with pytest.raises(ValueError, match="classification is missing"):
        retry.outcomes(value, allow_fixture_failures=cleanup_verified)


@pytest.mark.parametrize("owned", [False, True])
@pytest.mark.parametrize("expression", [
    "raise UnauthorizedError('private-auth-details')",
    "raise TimeoutError('private-timeout-details')",
    "raise RuntimeError('private-infrastructure-details')",
    "raise InfrastructureFailure('private-link-readiness-details')",
    "pytest.fail('private-explicit-test-failure')",
    "try:\n        raise RuntimeError('private-cause')\n    except RuntimeError:\n        assert False",
])
def test_real_completed_call_failures_can_be_retried_without_erasing_failure(tmp_path, expression, owned):
    source = tmp_path / "test_unsafe.py"
    source.write_text(
        "import pytest\nfrom azure.cli.core.azclierror import UnauthorizedError\n"
        "from azext_iot.tests._ado_retry import InfrastructureFailure\n"
        "def test_unsafe():\n    " + expression + "\n", encoding="utf-8",
    )
    path = tmp_path / "receipt.json"
    command = [sys.executable, "-m", "pytest", str(source), "-q", "-p", "azext_iot.tests._ado_retry_plugin"]
    if owned:
        script = (
            "import pytest\nfrom pathlib import Path\n"
            "from azext_iot.tests._hub_suite_plugin import PhaseReceipt\n"
            f"plugin=PhaseReceipt('DPS','regular',['test_unsafe.py::test_unsafe'],Path({str(path)!r}),'offline',"
            "debug={'attempt':'a'*64})\n"
            "raise SystemExit(pytest.main(['test_unsafe.py::test_unsafe','-q'],plugins=[plugin]))\n"
        )
        command = [sys.executable, "-c", script]
    result = subprocess.run(
        command,
        cwd=tmp_path, capture_output=True, text=True, timeout=60, check=False,
        env=dict(os.environ, azext_iot_ado_receipt=str(path), PYTEST_ADDOPTS="",
                 PYTHONPATH=os.pathsep.join(dict.fromkeys([str(ROOT), *map(os.path.abspath, sys.path)]))),
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "private-" not in path.read_text()
    value = retry.read(path)
    assert list(retry.outcomes(value).values()) == ["failed"]
    assert list(value["retryableFailures"].values()) == [True]


@pytest.mark.parametrize("workers,distribution", [("0", "load"), ("2", "loadgroup"), ("2", "loadfile")])
def test_real_plugin_selects_exact_parameterized_failures_with_xdist(tmp_path, workers, distribution):
    source = tmp_path / "test_cases.py"
    source.write_text(
        "import os\nimport pytest\nimport unittest\n"
        "@pytest.mark.xdist_group('shared')\n"
        "@pytest.mark.parametrize('value', ['secret-one', 'secret-two::test_private_name', "
        "pytest.param('disabled', marks=pytest.mark.skip(reason='checked-in exclusion'))])\n"
        "def test_case(value):\n"
        "    assert not value.startswith('secret-two') or os.environ.get('OFFLINE_RECOVER') == 'yes'\n"
        "class TestMethods(unittest.TestCase):\n"
        "    def test_method(self):\n"
        "        pass\n",
        encoding="utf-8",
    )
    path = tmp_path / "receipt.json"
    environment = dict(
        os.environ, azext_iot_ado_receipt=str(path),
        PYTHONPATH=os.pathsep.join(dict.fromkeys([str(ROOT), *map(os.path.abspath, sys.path)])),
        PYTEST_ADDOPTS="",
    )
    command = [
        sys.executable, "-m", "pytest", str(source), "-q", "-p", "azext_iot.tests._ado_retry_plugin",
        "-n", workers, "--dist=" + distribution,
    ]
    first = subprocess.run(command, cwd=tmp_path, env=environment, capture_output=True, text=True, timeout=60, check=False)
    assert first.returncode == 1, first.stdout + first.stderr
    value = retry.read(path)
    assert len(retry.outcomes(value)) == 3
    assert len(value["excluded"]) == 1
    assert "secret-" not in path.read_text()
    assert set(value["caseNames"]) == set(value["expected"] + value["excluded"])
    assert set(value["caseNames"].values()) == {"test_case", "test_method"}
    selected = [node for node, outcome in retry.outcomes(value).items() if outcome == "failed"]
    environment.update(
        OFFLINE_RECOVER="yes", azext_iot_ado_selected=json.dumps(selected),
        azext_iot_ado_expected=json.dumps(value["expected"]), azext_iot_ado_receipt=str(tmp_path / "retry.json"),
    )
    second = subprocess.run(command, cwd=tmp_path, env=environment, capture_output=True, text=True, timeout=60, check=False)
    assert second.returncode == 0, second.stdout + second.stderr
    retried = retry.read(tmp_path / "retry.json")
    assert retry.outcomes(retried) == {selected[0]: "passed"}
    assert retried["caseNames"] == value["caseNames"]
    first_record = attempt({})
    first_record["phases"]["tests"].update(expected=value["expected"], receipt=value, excluded=value["excluded"])
    second_record = attempt({}, first_record)
    second_record["phases"]["tests"].update(expected=value["expected"], receipt=retried, excluded=value["excluded"])
    assert retry.pending([first_record], CONTEXT) == {"tests": selected}
    assert retry.junit([first_record, second_record], CONTEXT, tmp_path / "final.xml") == 0
    cases = list(ET.parse(tmp_path / "final.xml").getroot().iter("testcase"))
    assert {case.get("name") for case in cases} == {
        f"{name} [sha256:{node}]" for node, name in value["caseNames"].items()
    }
    assert sum(case.find("skipped") is not None for case in cases) == 1
    assert "secret-" not in (tmp_path / "final.xml").read_text()


@pytest.mark.parametrize("defect", ["worker-exit", "worker-finish", "controller-finish", "exclusions"])
def test_generic_parallel_receipt_rejects_worker_and_finish_failures(tmp_path, defect):
    (tmp_path / "test_cases.py").write_text(
        "import os\nimport pytest\n"
        "def test_case():\n"
        "    if os.environ['PROOF_DEFECT'] == 'worker-exit':\n"
        "        os._exit(3)\n"
        "def test_other():\n"
        "    pass\n",
        encoding="utf-8",
    )
    (tmp_path / "conftest.py").write_text(
        "import os\nimport pytest\n"
        "def pytest_sessionfinish(session):\n"
        "    defect = os.environ['PROOF_DEFECT']\n"
        "    worker = hasattr(session.config, 'workerinput')\n"
        "    if (defect == 'worker-finish' and worker) or (defect == 'controller-finish' and not worker):\n"
        "        raise RuntimeError('private worker detail')\n"
        "def pytest_collection_modifyitems(items):\n"
        "    if os.environ['PROOF_DEFECT'] == 'exclusions' and os.environ.get('PYTEST_XDIST_WORKER') == 'gw1':\n"
        "        items[-1].add_marker(pytest.mark.skip(reason='inconsistent exclusion'))\n",
        encoding="utf-8",
    )
    path = tmp_path / "receipt.json"
    result = subprocess.run(
        [sys.executable, "-m", "pytest", str(tmp_path), "-q", "-n", "2", "--max-worker-restart=0",
         "-p", "azext_iot.tests._ado_retry_plugin"],
        cwd=tmp_path, capture_output=True, text=True, timeout=60, check=False,
        env=dict(os.environ, azext_iot_ado_receipt=str(path), PROOF_DEFECT=defect, PYTEST_ADDOPTS="",
                 PYTHONPATH=os.pathsep.join(dict.fromkeys([str(ROOT), *map(os.path.abspath, sys.path)]))),
    )
    assert result.returncode != 0, result.stdout + result.stderr
    value = retry.read(path)
    with pytest.raises(ValueError):
        retry.outcomes(value)
    assert "private worker detail" not in path.read_text()
