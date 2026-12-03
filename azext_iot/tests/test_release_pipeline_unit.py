# coding=utf-8
# --------------------------------------------------------------------------------------------
# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License. See License.txt in the project root for license information.
# --------------------------------------------------------------------------------------------

import base64
from copy import deepcopy
from datetime import datetime, timezone
import importlib.util
from io import BytesIO
import json
import os
from pathlib import Path
import sys
from unittest.mock import MagicMock, Mock
from urllib.error import HTTPError, URLError
import zipfile

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("release_pipeline", ROOT / "scripts/release_pipeline.py")
release = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release)
SOURCE_SHA = "b" * 40
AUTOMATION_SHA = "a" * 40
PROJECT = "9c543948-e573-4146-832a-bf16b1531204"
ALL_SERVICES = ["DPS", "HubControl", "HubData", "ADU", "ADR"]
JOB = "44444444-4444-4444-8444-444444444444"
OWNERSHIP_READER = release.publication_ownership


@pytest.fixture
def candidate(tmp_path, monkeypatch):
    for name, value in {
        "SYSTEM_DEFINITIONID": "161", "BUILD_BUILDID": "900", "BUILD_SOURCEVERSION": AUTOMATION_SHA,
        "BUILD_SOURCEBRANCH": "refs/heads/dev", "BUILD_REPOSITORY_NAME": release.REPOSITORY,
        "SYSTEM_TEAMPROJECTID": PROJECT, "SYSTEM_JOBATTEMPT": "1",
        "SYSTEM_JOBID": JOB,
        "RELEASE_SOURCE_BRANCH": "release/1.2.0-preview", "RELEASE_SOURCE_COMMIT": SOURCE_SHA,
        "PIP_INDEX_URL": release.FEED.replace("https://", "https://build:offline-placeholder@"),
        "RELEASE_MODE": "Release", "RELEASE_CREATE_INDEX_PR": "false",
        "RELEASE_SKIP_INTEGRATION_TESTS": "false",
        "RELEASE_UPLOAD_WHEEL_TO_BLOB": "false",
        "RELEASE_REGION": "australiaeast",
        "RELEASE_GITHUB_TOKEN": "offline-test-placeholder", "INDEX_FORK_REPOSITORY": "test-bot/azure-cli-extensions",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(release, "ado", Mock(side_effect=AssertionError("Unexpected ADO request")))
    monkeypatch.setattr(release, "github", Mock(side_effect=AssertionError("Unexpected GitHub request")))
    ownership = Mock(return_value=None)
    monkeypatch.setattr(release, "publication_ownership", ownership)
    # Never emit a real ADO attachment command from a test, including under ADO CI.
    monkeypatch.setattr(release, "attach_publication_receipt", Mock(
        side_effect=lambda path: setattr(ownership, "return_value", release.read(path)),
    ))
    directory = tmp_path / "candidate"
    directory.mkdir()
    filename = "azure_iot-1.1.0b1-py3-none-any.whl"
    with zipfile.ZipFile(directory / filename, "w") as wheel:
        wheel.writestr("azure_iot-1.1.0b1.dist-info/METADATA", "Name: azure-iot\nVersion: 1.1.0b1\n")
        wheel.writestr("azext_iot/__init__.py", "")
    with zipfile.ZipFile(directory / "SBOM.zip", "w") as sbom:
        sbom.writestr("_manifest/spdx_2.2/manifest.spdx.json", '{"spdxVersion": "SPDX-2.2"}')
    value = {
        "schema": 1, "repository": release.REPOSITORY, "sourceBranch": "refs/heads/release/1.2.0-preview",
        "sourceCommit": SOURCE_SHA, "producer": {"definition": "161", "build": "900", "commit": AUTOMATION_SHA},
        "cohorts": release.integration_cohorts(),
        "wheel": {"file": filename, "sha256": release.digest(directory / filename), "version": "1.1.0b1"},
        "sbom": {"file": "SBOM.zip", "sha256": release.digest(directory / "SBOM.zip")},
    }
    release.write(directory / "candidate.json", value)
    release.write(tmp_path / "publication.json", {
        "candidate": value, "prerelease": True, "indexEntry": {
            "downloadUrl": f"https://github.com/{release.REPOSITORY}/releases/download/v1.1.0b1/{filename}",
            "sha256Digest": value["wheel"]["sha256"], "filename": filename,
            "metadata": {"version": "1.1.0b1"},
        },
    })
    return directory, value


def integration_build(value, result="succeeded"):
    return {
        "id": 901, "definition": {"id": 147}, "project": {"id": PROJECT},
        "repository": {"id": release.REPOSITORY, "type": "GitHub"},
        "sourceVersion": value["sourceCommit"], "sourceBranch": value["sourceBranch"],
        "status": "completed", "result": result,
        "parameters": json.dumps({"ReleaseCandidateBuildId": value["producer"]["build"]}),
        "templateParameters": {
            **{key: item for key, item in release.integration_parameters(value).items()
               if key != "releaseBuildId"},
            "services": json.dumps(ALL_SERVICES, indent=2),
            "pythonVersions": '["3.10", "3.13"]',
        },
    }


def public_release(value, draft=False):
    return {
        "id": 10, "tag_name": "v1.1.0b1", "target_commitish": SOURCE_SHA, "draft": draft, "prerelease": True,
        "assets": [{"name": item["file"], "digest": "sha256:" + item["sha256"]}
                   for item in (value["wheel"], value["sbom"])],
    }


def owned_release(value, release_id=10):
    release.publication_ownership.return_value = release.ownership_record(value, release_id, JOB)


@pytest.mark.parametrize("value", ["", "$(unresolved)", "0", "-1", "1.5", True, "1\n2"])
def test_invalid_identifiers(value):
    with pytest.raises(ValueError):
        release.identifier(value)


@pytest.mark.parametrize("value", [
    "refs/tags/v1", "refs/pull/1/head", "dev;echo bad", "dev\n", "../dev", "dev//test", "dev.lock", "-dev",
    "", None, 1, "topic/.hidden", "topic.lock/next", "topic@{1}", "topic~1", "topic:next",
    "topic[1]", "topic\\next", "topic\x7f", "refs/heads/", "/topic",
])
def test_invalid_source_branches(value):
    with pytest.raises(ValueError):
        release.branch(value)


@pytest.mark.parametrize("value", [
    "dev", "release/1.1.1-preview", "_next/2027+beta", "users/test/fix#123", "releases/\u6d4b\u8bd5", "@",
])
def test_source_branch_names_follow_git_syntax_without_release_naming_rules(value):
    release.subprocess.run(["git", "check-ref-format", "--branch", value], check=True, capture_output=True)
    expected = "refs/heads/" + value
    assert release.branch(value) == expected
    assert release.branch(expected) == expected


def test_validate_options_default_without_publication_credentials(candidate, monkeypatch, capsys):
    monkeypatch.delenv("RELEASE_MODE")
    monkeypatch.delenv("RELEASE_GITHUB_TOKEN")
    monkeypatch.delenv("SYSTEM_ACCESSTOKEN", raising=False)
    monkeypatch.delenv("RELEASE_UPLOAD_WHEEL_TO_BLOB")
    monkeypatch.setattr(sys, "argv", ["release_pipeline.py", "options"])
    release.main()
    assert json.loads(capsys.readouterr().out) == {
        "mode": "Validate", "createIndexPr": False, "skipIntegrationTests": False, "uploadWheelToBlob": False,
    }
    release.ado.assert_not_called()
    release.github.assert_not_called()
    monkeypatch.setattr(sys, "argv", ["release_pipeline.py", "plan"])
    with pytest.raises(SystemExit) as caught:
        release.main()
    assert caught.value.code == 2


@pytest.mark.parametrize("upload", [False, True])
def test_validate_rejects_github_publication_and_index_opt_in(candidate, tmp_path, monkeypatch, upload):
    monkeypatch.setenv("RELEASE_MODE", "Validate")
    monkeypatch.setenv("RELEASE_UPLOAD_WHEEL_TO_BLOB", str(upload))
    with pytest.raises(ValueError, match="explicit Release"):
        release.publish(candidate[0], tmp_path / "release.json", tmp_path / "publication.json")
    monkeypatch.setenv("RELEASE_CREATE_INDEX_PR", "True")
    with pytest.raises(ValueError, match="createIndexPr requires Release"):
        release.release_options()
    release.github.assert_not_called()


def test_release_modes_are_exact_and_plan_is_removed(candidate, monkeypatch):
    for mode in ("Validate", "Draft", "Release"):
        monkeypatch.setenv("RELEASE_MODE", mode)
        assert release.release_options() == (mode, False)
    for mode in ("Plan", "Upload wheel only", "upload wheel only", "Upload", "", "$(mode)"):
        monkeypatch.setenv("RELEASE_MODE", mode)
        with pytest.raises(ValueError, match="Invalid release mode"):
            release.release_options()


@pytest.fixture
def storage(candidate, monkeypatch):
    monkeypatch.setenv("RELEASE_MODE", "Validate")
    monkeypatch.setenv("RELEASE_UPLOAD_WHEEL_TO_BLOB", "true")
    directory, value = candidate
    value["uploadWheelToBlob"] = True
    release.write(directory / "candidate.json", value)
    monkeypatch.delenv("RELEASE_GITHUB_TOKEN")
    monkeypatch.setattr(release.subprocess, "run", Mock(return_value=Mock(
        returncode=0, stdout='{"accessToken":"secret-offline-storage-token"}',
    )))
    monkeypatch.setattr(release.time, "sleep", Mock())
    return candidate


def blob_response(body=b"", status=200, length=None):
    response = MagicMock(status=status, headers={"Content-Length": str(len(body) if length is None else length)})
    response.read1.side_effect = BytesIO(body).read1
    response.__enter__.return_value = response
    return response


def blob_transport(monkeypatch, responses):
    transport = Mock()
    transport.open.side_effect = responses
    monkeypatch.setattr(release, "build_opener", Mock(return_value=transport))
    return transport.open


def blob_error(code):
    return HTTPError(release.BLOB_CONTAINER + "wheel.whl", code, "offline error", {}, None)


@pytest.mark.parametrize("skipped", [False, True])
@pytest.mark.parametrize("mode", ["Validate", "Draft", "Release"])
@pytest.mark.parametrize("source", [
    "dev", "release/1.2.0-preview", "release/1.1.1-preview", "users/test/release-validation",
])
def test_blob_upload_exact_candidate_without_github(storage, monkeypatch, tmp_path, capsys, skipped, source, mode):
    directory, value = storage
    monkeypatch.setenv("RELEASE_MODE", mode)
    monkeypatch.setenv("RELEASE_SOURCE_BRANCH", source)
    value["sourceBranch"] = "refs/heads/" + source
    if skipped:
        monkeypatch.setenv("RELEASE_SKIP_INTEGRATION_TESTS", "true")
        value.update(skipIntegrationTests=True, cohorts={})
    release.write(directory / "candidate.json", value)
    data = (directory / value["wheel"]["file"]).read_bytes()
    opened = blob_transport(monkeypatch, [blob_error(404), blob_response(status=201), blob_response(data)])
    receipt = tmp_path / "receipt.json"
    result = release.upload_wheel(directory, receipt)
    assert release.read(receipt) == result
    assert result == {
        "mode": mode, "status": "uploaded",
        "wheelUrl": release.BLOB_CONTAINER + value["wheel"]["file"],
        "sha256": value["wheel"]["sha256"], "length": len(data), "candidate": value,
    }
    requests = [call.args[0] for call in opened.call_args_list]
    assert [request.method for request in requests] == ["GET", "PUT", "GET"]
    assert all(request.full_url == result["wheelUrl"] for request in requests)
    assert requests[1].data == data
    assert requests[1].get_header("If-none-match") == "*"
    assert requests[1].get_header("X-ms-blob-type") == "BlockBlob"
    assert all(request.get_header("Authorization") == "Bearer secret-offline-storage-token" for request in requests)
    assert all(call.kwargs == {"timeout": 60} for call in opened.call_args_list)
    assert all(isinstance(call.args[0], release.NoRedirect) for call in release.build_opener.call_args_list)
    auth = release.subprocess.run.call_args
    assert auth.args[0] == [
        "az", "account", "get-access-token", "--resource", "https://storage.azure.com/",
        "--output", "json", "--only-show-errors",
    ]
    assert auth.kwargs == {"capture_output": True, "text": True, "timeout": 60, "check": False}
    assert "secret-offline-storage-token" not in capsys.readouterr().out + receipt.read_text()
    release.github.assert_not_called()
    release.ado.assert_not_called()


@pytest.mark.parametrize("content", ["identical", "different", "shorter"])
def test_blob_existing_content_is_verified_without_overwrite(storage, monkeypatch, tmp_path, content):
    directory, value = storage
    data = (directory / value["wheel"]["file"]).read_bytes()
    existing = data if content == "identical" else b"x" * (len(data) - (content == "shorter"))
    opened = blob_transport(monkeypatch, [blob_response(existing)])
    receipt = tmp_path / "receipt.json"
    if content == "identical":
        assert release.upload_wheel(directory, receipt)["status"] == "already-present"
    else:
        with pytest.raises(release.BlobUploadError, match="refusing overwrite"):
            release.upload_wheel(directory, receipt)
        assert not receipt.exists()
    assert [call.args[0].method for call in opened.call_args_list] == ["GET"]


@pytest.mark.parametrize("code", [409, 412])
@pytest.mark.parametrize("content", ["identical", "different", "missing"])
def test_blob_create_race_verifies_bytes_with_bounded_reads(storage, monkeypatch, tmp_path, code, content):
    directory, value = storage
    data = (directory / value["wheel"]["file"]).read_bytes()
    final = [blob_error(404)] * 2 if content == "missing" else [
        blob_response(data if content == "identical" else b"x" * len(data)),
    ]
    opened = blob_transport(monkeypatch, [blob_error(404), blob_error(code), blob_error(404)] + final)
    receipt = tmp_path / "receipt.json"
    if content == "identical":
        assert release.upload_wheel(directory, receipt)["status"] == "already-present"
    else:
        with pytest.raises((ValueError, RuntimeError), match="refusing overwrite|bounded reads"):
            release.upload_wheel(directory, receipt)
        assert not receipt.exists()
    methods = [call.args[0].method for call in opened.call_args_list]
    assert methods.count("PUT") == 1
    assert methods.count("GET") <= 4
    assert release.time.sleep.call_count == (2 if content == "missing" else 1)


@pytest.mark.parametrize("name,value", [
    ("BUILD_SOURCEBRANCH", "refs/heads/feature/upload"),
    ("BUILD_SOURCEBRANCH", "refs/pull/42/merge"),
    ("RELEASE_SOURCE_BRANCH", "refs/tags/v1"), ("RELEASE_SOURCE_BRANCH", "dev;echo bad"),
    ("BUILD_REPOSITORY_NAME", "another/repo"),
    ("RELEASE_MODE", "Upload wheel only"), ("RELEASE_MODE", "Plan"),
    ("RELEASE_UPLOAD_WHEEL_TO_BLOB", "false"),
])
def test_blob_production_guard_precedes_authentication(storage, monkeypatch, tmp_path, capsys, name, value):
    monkeypatch.setenv(name, value)
    receipt = tmp_path / "receipt.json"
    verifier = Mock(side_effect=AssertionError("Guard must run before candidate validation"))
    monkeypatch.setattr(release, "verify_candidate", verifier)
    monkeypatch.setattr(sys, "argv", [
        "release_pipeline.py", "upload", "--directory", str(storage[0]), "--record", str(receipt),
    ])
    with pytest.raises(SystemExit) as caught:
        release.main()
    assert caught.value.code == 1
    output = capsys.readouterr().out
    assert "task.logissue type=error;code=RELEASE_CANDIDATE_INVALID" in output
    assert "Upload validation failed:" in receipt.with_suffix(".md").read_text()
    assert not receipt.exists()
    verifier.assert_not_called()
    release.subprocess.run.assert_not_called()
    release.github.assert_not_called()


@pytest.mark.parametrize("name,value", [
    ("BUILD_SOURCEBRANCH", "refs/pull/42/merge"),
    ("RELEASE_SOURCE_BRANCH", "refs/pull/42/head"), ("BUILD_REPOSITORY_NAME", "another/repo"),
])
def test_blob_resolve_rejects_invalid_context_before_checkout(storage, monkeypatch, tmp_path, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError):
        release.checkout(tmp_path / "source", resolving=True)
    release.subprocess.run.assert_not_called()


@pytest.mark.parametrize("value", ["", "yes", "1", "$(uploadWheelToBlob)"])
def test_blob_upload_option_rejects_invalid_values_before_side_effects(storage, monkeypatch, tmp_path, value):
    monkeypatch.setenv("RELEASE_UPLOAD_WHEEL_TO_BLOB", value)
    with pytest.raises(ValueError, match="uploadWheelToBlob"):
        release.release_options()
    with pytest.raises(release.BlobUploadError, match="uploadWheelToBlob"):
        release.upload_wheel(storage[0], tmp_path / "receipt.json")
    release.subprocess.run.assert_not_called()
    release.github.assert_not_called()


@pytest.mark.parametrize("upload", [False, "true", 1])
def test_blob_upload_intent_is_bound_to_candidate(storage, tmp_path, upload):
    directory, value = storage
    value["uploadWheelToBlob"] = upload
    release.write(directory / "candidate.json", value)
    with pytest.raises(release.BlobUploadError, match="Blob upload option"):
        release.upload_wheel(directory, tmp_path / "blob-upload.json")
    release.subprocess.run.assert_not_called()


@pytest.mark.parametrize("mutation", ["wheel", "source", "waiver", "size"])
def test_blob_rejects_unqualified_candidate_before_authentication(storage, monkeypatch, tmp_path, mutation):
    directory, value = storage
    if mutation == "wheel":
        (directory / value["wheel"]["file"]).write_bytes(b"changed")
    elif mutation == "source":
        monkeypatch.setenv("RELEASE_SOURCE_COMMIT", "c" * 40)
    elif mutation == "waiver":
        monkeypatch.setenv("RELEASE_SKIP_INTEGRATION_TESTS", "true")
    else:
        monkeypatch.setattr(release, "MAX_BLOB_BYTES", 1)
    with pytest.raises(release.BlobUploadError):
        release.upload_wheel(directory, tmp_path / "receipt.json")
    release.subprocess.run.assert_not_called()


@pytest.mark.parametrize("phase", ["get", "put", "verify"])
@pytest.mark.parametrize("code", [301, 307, 401, 403, 500])
def test_blob_http_failures_never_publish_receipt(storage, monkeypatch, tmp_path, phase, code):
    responses = [] if phase == "get" else [blob_error(404)]
    if phase == "verify":
        responses.append(blob_response(status=201))
    opened = blob_transport(monkeypatch, responses + [blob_error(code)])
    receipt = tmp_path / "receipt.json"
    with pytest.raises(RuntimeError, match=f"HTTP {code}"):
        release.upload_wheel(storage[0], receipt)
    assert not receipt.exists()
    assert opened.call_count == len(responses) + 1


@pytest.mark.parametrize("error", [URLError("secret-offline-storage-token"), TimeoutError("secret")])
def test_blob_network_errors_do_not_leak_tokens(storage, monkeypatch, tmp_path, error):
    blob_transport(monkeypatch, [error])
    with pytest.raises(RuntimeError, match="Blob network request failed") as caught:
        release.upload_wheel(storage[0], tmp_path / "receipt.json")
    assert "secret" not in str(caught.value)


@pytest.mark.parametrize("url", [
    "http://azedgecli.blob.core.windows.net/drop/wheel.whl",
    "https://other.blob.core.windows.net/drop/wheel.whl",
    "https://azedgecli.blob.core.windows.net/other/wheel.whl",
    "https://user@azedgecli.blob.core.windows.net/drop/wheel.whl",
    "https://azedgecli.blob.core.windows.net/drop/a%2Fb.whl",
    "https://azedgecli.blob.core.windows.net/drop/wheel.whl?sig=secret",
    "https://azedgecli.blob.core.windows.net/drop/wheel.whl#fragment",
])
def test_blob_destination_is_fixed_without_relaxing_generic_api(monkeypatch, url):
    opened = blob_transport(monkeypatch, [])
    with pytest.raises(ValueError, match="Unapproved Blob"):
        release.blob_request(url, "token", size=1)
    with pytest.raises(ValueError, match="Unapproved API"):
        release.api(release.BLOB_CONTAINER + "wheel.whl", "token")
    opened.assert_not_called()


@pytest.mark.parametrize("body", [b"too long", b"x"])
def test_blob_download_rejects_truncated_or_oversized_content(monkeypatch, body):
    blob_transport(monkeypatch, [blob_response(body, length=4)])
    with pytest.raises(release.BlobUploadError, match="length"):
        release.blob_request(release.BLOB_CONTAINER + "wheel.whl", "token", size=4)


def test_blob_download_deadline_is_bounded(monkeypatch):
    blob_transport(monkeypatch, [blob_response(b"data")])
    monkeypatch.setattr(release.time, "monotonic", Mock(side_effect=[0, 121]))
    with pytest.raises(RuntimeError, match="download deadline"):
        release.blob_request(release.BLOB_CONTAINER + "wheel.whl", "token", size=4)


def test_blob_readback_mismatch_after_creation_never_publishes_receipt(storage, monkeypatch, tmp_path):
    directory, value = storage
    size = (directory / value["wheel"]["file"]).stat().st_size
    opened = blob_transport(monkeypatch, [
        blob_error(404), blob_response(status=201), blob_response(b"x" * size),
    ])
    receipt = tmp_path / "receipt.json"
    with pytest.raises(release.BlobUploadError, match="Upload was accepted") as caught:
        release.upload_wheel(directory, receipt)
    assert caught.value.code == "RELEASE_BLOB_UNVERIFIED"
    assert not receipt.exists()
    assert [call.args[0].method for call in opened.call_args_list] == ["GET", "PUT", "GET"]


@pytest.mark.parametrize("response", [
    Mock(returncode=1, stdout="secret", stderr="secret"),
    Mock(returncode=0, stdout="secret"),
    Mock(returncode=0, stdout='{"accessToken":"secret\\ninvalid"}'),
    Mock(returncode=0, stdout='{"accessToken":null}'),
    UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
])
def test_blob_authentication_errors_are_sanitized(storage, monkeypatch, tmp_path, capsys, response):
    monkeypatch.setattr(release.subprocess, "run", Mock(side_effect=[response]))
    with pytest.raises(RuntimeError, match="Storage authentication failed") as caught:
        release.upload_wheel(storage[0], tmp_path / "receipt.json")
    assert "secret" not in str(caught.value) + capsys.readouterr().out


def test_upload_preparation_freezes_standalone_tooling_without_index_generation(storage, tmp_path):
    tooling = tmp_path / "frozen"
    release.prepare_upload(storage[0], tooling)
    assert [path.name for path in tooling.iterdir()] == ["release_pipeline.py"]
    assert (tooling / "release_pipeline.py").read_bytes() == (ROOT / "scripts/release_pipeline.py").read_bytes()
    release.subprocess.run.assert_not_called()
    release.github.assert_not_called()


@pytest.mark.parametrize("scenario,code", [
    ("uploaded", None), ("identical", None), ("race-identical", None),
    ("different", "RELEASE_BLOB_CONFLICT"), ("shorter", "RELEASE_BLOB_CONFLICT"),
    ("race-different", "RELEASE_BLOB_CONFLICT"), ("missing", "RELEASE_BLOB_UNVERIFIED"),
    ("auth", "RELEASE_BLOB_AUTH"), ("network-after-put", "RELEASE_BLOB_UNVERIFIED"),
    ("post-create-different", "RELEASE_BLOB_UNVERIFIED"), ("post-create-shorter", "RELEASE_BLOB_UNVERIFIED"),
])
def test_blob_main_reports_links_outcome_and_recovery(storage, monkeypatch, tmp_path, capsys, scenario, code):
    directory, value = storage
    wheel = value["wheel"]
    data = (directory / wheel["file"]).read_bytes()
    different = b"x" * len(data)
    responses = {
        "uploaded": [blob_error(404), blob_response(status=201), blob_response(data)],
        "identical": [blob_response(data)],
        "race-identical": [blob_error(404), blob_error(412), blob_response(data)],
        "different": [blob_response(different)],
        "shorter": [blob_response(different[:-1])],
        "race-different": [blob_error(404), blob_error(409), blob_response(different)],
        "missing": [blob_error(404), blob_response(status=201)] + [blob_error(404)] * 3,
        "auth": [blob_error(403)],
        "network-after-put": [blob_error(404), blob_response(status=201), URLError("secret-offline-storage-token")],
        "post-create-different": [blob_error(404), blob_response(status=201), blob_response(different)],
        "post-create-shorter": [blob_error(404), blob_response(status=201), blob_response(different[:-1])],
    }
    blob_transport(monkeypatch, responses[scenario])
    receipt = tmp_path / "publication" / "blob-upload.json"
    monkeypatch.setattr(sys, "argv", [
        "release_pipeline.py", "upload", "--directory", str(directory), "--record", str(receipt),
    ])
    if code:
        with pytest.raises(SystemExit) as caught:
            release.main()
        assert caught.value.code == 1
        assert not receipt.exists()
    else:
        release.main()
        assert release.read(receipt)["status"] == ("uploaded" if scenario == "uploaded" else "already-present")
    output = capsys.readouterr().out
    summary = receipt.with_suffix(".md").read_text()
    url = release.BLOB_CONTAINER + wheel["file"]
    assert url in output and f"]({url})" in summary
    assert wheel["sha256"] in output and wheel["sha256"] in summary
    assert "Candidate artifact (release-candidate)" in output
    assert "_build/results?buildId=900&view=artifacts" in summary
    assert f"##vso[task.uploadsummary]{receipt.with_suffix('.md')}" in output
    assert "secret-offline-storage-token" not in output + summary
    assert "Traceback" not in output
    if code:
        assert f"##vso[task.logissue type=error;code={code}]" in output
        assert "cannot proceed to release or index publication" in summary
        if code == "RELEASE_BLOB_CONFLICT":
            assert "Existing wheel" in summary and "bump the extension version" in summary
            assert "original pipeline run" in summary and "approved wheel artifact" in summary
            assert "was not overwritten" in summary
            assert f"Existing: {len(data) - (scenario == 'shorter')} bytes" in output
            if scenario == "shorter":
                assert "not computed: size differs" in summary
            else:
                assert release.hashlib.sha256(different).hexdigest() in summary
        elif code == "RELEASE_BLOB_AUTH":
            assert "sc-cli-release-storage" in summary
        else:
            assert "contents not verified" in output
            if scenario.startswith("post-create-"):
                assert "Upload was accepted" in summary and "Observed blob:" in summary
                assert "Existing wheel" not in summary and "RELEASE_BLOB_CONFLICT" not in output
                assert "Investigate the unexpected stored content" in summary
                assert "A retry cannot repair different bytes" in summary
            else:
                assert "blob may already exist" in summary
    else:
        assert "task.logissue type=error" not in output
        expected = ("Wheel uploaded and verified." if scenario == "uploaded"
                    else "Identical wheel already exists; upload skipped.")
        assert expected in output and expected in summary
    release.github.assert_not_called()
    release.ado.assert_not_called()


@pytest.mark.parametrize("mutation,reason", [
    ("wheel", "Candidate asset digest mismatch."),
    ("source", "Configure RELEASE_SOURCE_COMMIT explicitly"),
    ("waiver", "Candidate integration waiver does not match this release run."),
    ("missing", "A required candidate artifact file is missing or unreadable."),
    ("zip", "The candidate wheel is not a valid ZIP archive."),
])
def test_blob_main_reports_invalid_candidate_without_authentication(
    storage, monkeypatch, tmp_path, capsys, mutation, reason,
):
    directory, value = storage
    if mutation in {"wheel", "zip"}:
        (directory / value["wheel"]["file"]).write_bytes(b"changed")
        if mutation == "zip":
            value["wheel"]["sha256"] = release.digest(directory / value["wheel"]["file"])
            release.write(directory / "candidate.json", value)
    elif mutation == "source":
        monkeypatch.setenv("RELEASE_SOURCE_COMMIT", "$(sourceCommit)")
    elif mutation == "waiver":
        value["skipIntegrationTests"] = True
        release.write(directory / "candidate.json", value)
    else:
        (directory / "candidate.json").unlink()
    receipt = tmp_path / "blob-upload.json"
    monkeypatch.setattr(sys, "argv", [
        "release_pipeline.py", "upload", "--directory", str(directory), "--record", str(receipt),
    ])
    with pytest.raises(SystemExit) as caught:
        release.main()
    assert caught.value.code == 1
    output = capsys.readouterr().out
    assert "RELEASE_CANDIDATE_INVALID" in output
    summary = receipt.with_suffix(".md").read_text()
    assert reason in output and reason.replace("_", r"\_") in summary
    assert "pipeline variables" in output and "release-candidate manifest" in output
    assert "Candidate artifact (release-candidate)" in summary
    assert not receipt.exists()
    release.subprocess.run.assert_not_called()


@pytest.mark.parametrize("path,bad_value,reason", [
    ((), {}, "field 'schema'"), ((), [], "must be a JSON object"),
    ((), "private-manifest-value", "must be a JSON object"),
    (("wheel",), None, "field 'wheel'"), (("wheel",), {}, "field 'file'"),
    (("wheel", "file"), None, "field 'file'"), (("wheel", "sha256"), [], "field 'sha256'"),
    (("wheel", "version"), 1, "field 'version'"), (("sbom",), {}, "field 'file'"),
    (("sbom", "file"), {}, "field 'file'"), (("sbom", "sha256"), None, "field 'sha256'"),
    (("producer",), [], "field 'producer'"), (("cohorts",), [], "cohort inventory"),
])
def test_blob_main_reports_malformed_manifest_without_authentication(
    storage, monkeypatch, tmp_path, capsys, path, bad_value, reason,
):
    directory, manifest = storage
    if path:
        parent = manifest
        for field in path[:-1]:
            parent = parent[field]
        parent[path[-1]] = bad_value
    else:
        manifest = bad_value
    release.write(directory / "candidate.json", manifest)
    receipt = tmp_path / "blob-upload.json"
    opened = blob_transport(monkeypatch, [])
    monkeypatch.setattr(sys, "argv", [
        "release_pipeline.py", "upload", "--directory", str(directory), "--record", str(receipt),
    ])
    with pytest.raises(SystemExit) as caught:
        release.main()
    assert caught.value.code == 1
    output = capsys.readouterr().out
    summary = receipt.with_suffix(".md").read_text()
    assert reason in output and reason in summary
    assert "task.logissue type=error;code=RELEASE_CANDIDATE_INVALID" in output
    assert "pipeline variables" in summary and "release-candidate manifest" in summary
    assert "private-manifest-value" not in output + summary
    assert not receipt.exists()
    release.subprocess.run.assert_not_called()
    opened.assert_not_called()
    release.github.assert_not_called()


@pytest.mark.parametrize("attribute,value,reason", [
    ("flag_bits", 1, "Encrypted wheel METADATA is not supported."),
    ("compress_type", 99, "Wheel METADATA uses unsupported ZIP features or compression."),
    ("compress_type", zipfile.ZIP_DEFLATED, "Wheel METADATA contains corrupt DEFLATE data."),
])
def test_blob_main_reports_unreadable_wheel_metadata(storage, monkeypatch, tmp_path, capsys, attribute, value, reason):
    getinfo = zipfile.ZipFile.getinfo

    def unreadable_metadata(archive, name):
        info = getinfo(archive, name)
        if name.endswith(".dist-info/METADATA"):
            setattr(info, attribute, value)
        return info

    monkeypatch.setattr(zipfile.ZipFile, "getinfo", unreadable_metadata)
    receipt = tmp_path / "blob-upload.json"
    opened = blob_transport(monkeypatch, [])
    monkeypatch.setattr(sys, "argv", [
        "release_pipeline.py", "upload", "--directory", str(storage[0]), "--record", str(receipt),
    ])
    with pytest.raises(SystemExit) as caught:
        release.main()
    assert caught.value.code == 1
    output = capsys.readouterr().out
    summary = receipt.with_suffix(".md").read_text()
    assert release.ado_escape(reason) in output and reason in summary
    assert "task.logissue type=error;code=RELEASE_CANDIDATE_INVALID" in output
    assert "Candidate artifact (release-candidate)" in summary
    assert not receipt.exists()
    release.subprocess.run.assert_not_called()
    opened.assert_not_called()


def test_blob_main_reports_unsupported_zip_version(storage, monkeypatch, tmp_path, capsys):
    directory, manifest = storage
    wheel = directory / manifest["wheel"]["file"]
    data = bytearray(wheel.read_bytes())
    entry = data.index(b"PK\x01\x02")
    data[entry + 6:entry + 8] = (64).to_bytes(2, "little")
    wheel.write_bytes(data)
    manifest["wheel"]["sha256"] = release.digest(wheel)
    release.write(directory / "candidate.json", manifest)
    receipt = tmp_path / "blob-upload.json"
    opened = blob_transport(monkeypatch, [])
    monkeypatch.setattr(sys, "argv", [
        "release_pipeline.py", "upload", "--directory", str(directory), "--record", str(receipt),
    ])
    with pytest.raises(SystemExit) as caught:
        release.main()
    assert caught.value.code == 1
    output = capsys.readouterr().out
    reason = "Wheel archive uses unsupported ZIP features."
    assert reason in output and reason in receipt.with_suffix(".md").read_text()
    assert "task.logissue type=error;code=RELEASE_CANDIDATE_INVALID" in output
    assert not receipt.exists()
    release.subprocess.run.assert_not_called()
    opened.assert_not_called()


@pytest.mark.parametrize("fault,reason", [
    ("sbom-name", "Invalid candidate asset identity."),
    ("manifest-directory", "A required candidate artifact file is missing or unreadable."),
    ("wheel-removed", "Candidate wheel could not be read before upload."),
])
def test_blob_main_reports_candidate_file_errors(storage, monkeypatch, tmp_path, capsys, fault, reason):
    directory, manifest = storage
    if fault == "sbom-name":
        manifest["sbom"]["file"] = ".."
        release.write(directory / "candidate.json", manifest)
    elif fault == "manifest-directory":
        (directory / "candidate.json").unlink()
        (directory / "candidate.json").mkdir()
    else:
        monkeypatch.setattr(release, "verify_candidate", Mock(return_value=manifest))
        (directory / manifest["wheel"]["file"]).unlink()
    receipt = tmp_path / "blob-upload.json"
    opened = blob_transport(monkeypatch, [])
    monkeypatch.setattr(sys, "argv", [
        "release_pipeline.py", "upload", "--directory", str(directory), "--record", str(receipt),
    ])
    with pytest.raises(SystemExit) as caught:
        release.main()
    assert caught.value.code == 1
    output = capsys.readouterr().out
    assert reason in output and "task.logissue type=error;code=RELEASE_CANDIDATE_INVALID" in output
    assert not receipt.exists()
    release.subprocess.run.assert_not_called()
    opened.assert_not_called()


def test_blob_main_reports_receipt_save_failure_after_verified_upload(storage, monkeypatch, tmp_path, capsys):
    directory, manifest = storage
    blob_transport(monkeypatch, [blob_response((directory / manifest["wheel"]["file"]).read_bytes())])
    (tmp_path / "blocked").write_text("not a directory")
    receipt = tmp_path / "blocked" / "blob-upload.json"
    monkeypatch.setattr(sys, "argv", [
        "release_pipeline.py", "upload", "--directory", str(directory), "--record", str(receipt),
    ])
    with pytest.raises(SystemExit) as caught:
        release.main()
    assert caught.value.code == 1
    output = capsys.readouterr().out
    assert "task.logissue type=error;code=RELEASE_BLOB_RECEIPT" in output
    assert "Verified wheel: " in output and "rerun this upload job" in output
    assert "Could not write the Blob upload summary" in output


@pytest.mark.parametrize("paths", [
    {"--record": "blob-upload.json"}, {"--directory": "candidate"},
    {"--directory": "candidate", "--record": ""}, {"--directory": "candidate", "--record": "."},
    {"--directory": "candidate", "--record": "/"}, {"--directory": "candidate", "--record": "receipt.MD"},
])
def test_blob_main_requires_upload_paths(storage, monkeypatch, capsys, paths):
    monkeypatch.chdir(storage[0].parent)
    monkeypatch.setattr(sys, "argv", ["release_pipeline.py", "upload", *[v for item in paths.items() for v in item]])
    opened = blob_transport(monkeypatch, [])
    with pytest.raises(SystemExit) as caught:
        release.main()
    assert caught.value.code == 2
    assert "upload requires --directory and --record" in capsys.readouterr().err
    release.subprocess.run.assert_not_called()
    opened.assert_not_called()


def test_wheel_metadata_parses_headers_only(storage, tmp_path):
    directory, manifest = storage
    source = directory / manifest["wheel"]["file"]
    wheel = tmp_path / source.name
    nested = "".join(f'Content-Type: multipart/mixed; boundary="b{i}"\n\n--b{i}\n' for i in range(1200))
    with zipfile.ZipFile(source) as original, zipfile.ZipFile(wheel, "w") as rebuilt:
        for name in original.namelist():
            data = original.read(name)
            rebuilt.writestr(name, data + nested.encode() if name.endswith(".dist-info/METADATA") else data)
    assert release.wheel_metadata(wheel) == manifest["wheel"]["version"]


def test_blob_main_preserves_unexpected_reader_error(storage, monkeypatch, tmp_path):
    monkeypatch.setattr(zipfile.ZipFile, "read", Mock(side_effect=RuntimeError("unexpected reader defect")))
    receipt = tmp_path / "blob-upload.json"
    monkeypatch.setattr(sys, "argv", [
        "release_pipeline.py", "upload", "--directory", str(storage[0]), "--record", str(receipt),
    ])
    with pytest.raises(RuntimeError, match="unexpected reader defect"):
        release.main()
    assert not receipt.exists()
    assert not receipt.with_suffix(".md").exists()
    release.subprocess.run.assert_not_called()


@pytest.mark.parametrize("length", [None, "invalid-secret-header", "9" * 5000])
def test_blob_invalid_content_length_is_unverified_not_conflict(monkeypatch, length):
    response = blob_response(b"x")
    response.headers = {} if length is None else {"Content-Length": length}
    blob_transport(monkeypatch, [response])
    with pytest.raises(release.BlobUploadError) as caught:
        release.blob_request(release.BLOB_CONTAINER + "wheel.whl", "token", size=4)
    assert caught.value.code == "RELEASE_BLOB_UNVERIFIED"
    assert "secret" not in str(caught.value)


def test_blob_summary_write_failure_preserves_primary_error(storage, monkeypatch, tmp_path, capsys):
    directory, value = storage
    size = (directory / value["wheel"]["file"]).stat().st_size
    blob_transport(monkeypatch, [blob_response(b"x" * size)])
    receipt = tmp_path / "blob-upload.json"
    monkeypatch.setattr(sys, "argv", [
        "release_pipeline.py", "upload", "--directory", str(directory), "--record", str(receipt),
    ])
    monkeypatch.setattr(Path, "write_text", Mock(side_effect=OSError("offline disk error")))
    with pytest.raises(SystemExit) as caught:
        release.main()
    assert caught.value.code == 1
    output = capsys.readouterr().out
    assert "code=RELEASE_BLOB_CONFLICT" in output
    assert "Could not write the Blob upload summary" in output
    assert "task.uploadsummary" not in output
    assert not receipt.exists()


def test_blob_summary_write_failure_keeps_verified_upload_successful(storage, monkeypatch, tmp_path, capsys):
    directory, value = storage
    data = (directory / value["wheel"]["file"]).read_bytes()
    blob_transport(monkeypatch, [blob_response(data)])
    receipt = tmp_path / "blob-upload.json"
    monkeypatch.setattr(sys, "argv", [
        "release_pipeline.py", "upload", "--directory", str(directory), "--record", str(receipt),
    ])
    receipt.with_suffix(".md").mkdir()
    release.main()
    output = capsys.readouterr().out
    assert release.read(receipt)["status"] == "already-present"
    assert "Identical wheel already exists" in output
    assert "Could not write the Blob upload summary" in output
    assert "task.uploadsummary" not in output


@pytest.mark.parametrize("error_type", [AssertionError, KeyError, TypeError, RuntimeError, NotImplementedError])
def test_blob_main_does_not_hide_unexpected_errors(storage, monkeypatch, tmp_path, error_type):
    monkeypatch.setattr(release, "verify_candidate", Mock(side_effect=error_type("unexpected defect")))
    monkeypatch.setattr(sys, "argv", [
        "release_pipeline.py", "upload", "--directory", str(storage[0]), "--record", str(tmp_path / "receipt.json"),
    ])
    with pytest.raises(error_type, match="unexpected defect"):
        release.main()
    release.subprocess.run.assert_not_called()


def test_blob_summary_escapes_attachment_path_and_preserves_encoded_wheel_link(storage, tmp_path, capsys):
    wheel = {**storage[1]["wheel"], "file": "wheel+local.whl"}
    result = {"candidate": {"wheel": wheel}, "length": 4, "status": "already-present"}
    receipt = tmp_path / "upload];%.json"
    release.report_blob_upload(receipt, result=result)
    output = capsys.readouterr().out
    assert "upload%5D%3B%AZP25.md" in output
    assert "##vso[task.uploadsummary]" + str(receipt.with_suffix(".md")) not in output
    url = release.BLOB_CONTAINER + "wheel%2Blocal.whl"
    assert f"Verified wheel: {url}" in output
    assert f"[Verified wheel]({url})" in receipt.with_suffix(".md").read_text()


def test_index_default_off_rejects_direct_invocation(candidate, tmp_path, monkeypatch):
    monkeypatch.delenv("RELEASE_CREATE_INDEX_PR")
    assert release.release_options() == ("Release", False)
    with pytest.raises(ValueError, match="explicit createIndexPr"):
        release.index_pull_request(candidate[0], tmp_path / "receipt", tmp_path / "work", tmp_path / "prepared")
    release.github.assert_not_called()


def test_draft_rejects_index_opt_in(candidate, monkeypatch):
    monkeypatch.setenv("RELEASE_MODE", "Draft")
    monkeypatch.setenv("RELEASE_CREATE_INDEX_PR", "true")
    with pytest.raises(ValueError, match="createIndexPr requires Release"):
        release.release_options()
    release.github.assert_not_called()


@pytest.mark.parametrize("value", ["", "yes", "1", "$(skipIntegrationTests)"])
def test_invalid_waiver_is_not_silently_disabled(candidate, monkeypatch, value):
    monkeypatch.setenv("RELEASE_SKIP_INTEGRATION_TESTS", value)
    with pytest.raises(ValueError, match="explicit boolean"):
        release.release_options()


def test_waiver_is_bound_to_candidate_and_prevents_child_execution(candidate, monkeypatch, tmp_path):
    directory, value = candidate
    monkeypatch.setenv("RELEASE_SKIP_INTEGRATION_TESTS", "true")
    with pytest.raises(ValueError, match="waiver"):
        release.verify_candidate(directory)
    value.update(skipIntegrationTests=True, cohorts={})
    release.write(directory / "candidate.json", value)
    assert release.verify_candidate(directory) == value
    with pytest.raises(ValueError, match="waived"):
        release.integrate(directory, tmp_path / "receipt")
    release.ado.assert_not_called()
    monkeypatch.setenv("RELEASE_SKIP_INTEGRATION_TESTS", "false")
    with pytest.raises(ValueError, match="waiver"):
        release.verify_candidate(directory)


@pytest.mark.parametrize("mode,source,upload", [
    ("Release", "release/1.2.0-preview", False), ("Draft", "release/1.2.0-preview", False),
    ("Validate", "users/test/release-validation", False),
    ("Validate", "release/1.1.1-preview", True), ("Draft", "release/1.1.1-preview", False),
    ("Release", "users/test/release-validation", False), ("Draft", "users/test/release-validation", False),
    ("Validate", "users/test/release-validation", True),
    ("Draft", "_next/2027+beta", False), ("Release", "releases/\u6d4b\u8bd5", True),
])
@pytest.mark.parametrize("skipped", [False, True])
def test_resolve_freezes_branch_tip_and_downstream_ignores_later_pushes(
        candidate, tmp_path, monkeypatch, capsys, mode, source, upload, skipped):
    monkeypatch.setenv("RELEASE_MODE", mode)
    monkeypatch.setenv("RELEASE_UPLOAD_WHEEL_TO_BLOB", str(upload))
    monkeypatch.setenv("RELEASE_SKIP_INTEGRATION_TESTS", str(skipped))
    monkeypatch.setenv("RELEASE_SOURCE_BRANCH", source)
    repository = tmp_path / "source-repository"
    release.subprocess.run(["git", "init", "--quiet", "--initial-branch=" + source, str(repository)],
                           check=True)
    for relative in (
        ".azure-devops/templates/integration-service.yml", ".azure-devops/integration_tests.yml",
        "azext_iot/tests/_ado_pipeline.py", "scripts/check_index_compatibility.py", "scripts/select-openssl.sh",
    ):
        if skipped and not relative.startswith("scripts/"):
            continue
        path = repository / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("ReleaseCandidateBuildId\n", encoding="utf-8")
    (repository / "azext_iot/constants.py").parent.mkdir(parents=True, exist_ok=True)
    (repository / "azext_iot/constants.py").write_text('VERSION = "1.2.3"\n', encoding="utf-8")
    release.subprocess.run(["git", "add", "."], cwd=repository, check=True)
    commit_command = ["git", "-c", "user.name=Release Test", "-c", "user.email=release-test@example.invalid",
                      "commit", "--quiet", "-m",
                      "Test release source\n\nCo-authored-by: Copilot <223556219+Copilot@users.noreply.github.com>"]
    release.subprocess.run(commit_command, cwd=repository, check=True)
    initial = release.command(["git", "rev-parse", "HEAD"], repository)
    original_run = release.subprocess.run
    fetches = []

    def local_run(args, **kwargs):
        if args[:4] == ["git", "remote", "add", "origin"]:
            assert args[4] == "https://github.com/Azure/azure-iot-cli-extension.git"
            args = args[:4] + [repository.as_uri()]
        if args[:2] == ["git", "fetch"]:
            fetches.append(args[-1])
        return original_run(args, **kwargs)

    monkeypatch.setattr(release.subprocess, "run", local_run)
    monkeypatch.setenv("RELEASE_SOURCE_COMMIT", "no-longer-a-source-override")
    resolved = release.checkout(tmp_path / "resolve", resolving=True)
    assert resolved == initial
    output = capsys.readouterr().out
    assert f"##vso[task.setvariable variable=commit;isOutput=true]{initial}" in output
    expected = "iot-900 (1.2.3)" + ("" if skipped else " (DPS, Hub, ADU +1) (australiaeast)") + f" ({mode.lower()})"
    assert f"##vso[build.updatebuildnumber]{expected}" in output.splitlines()

    changed = repository / "scripts/select-openssl.sh"
    changed.write_text("new branch tip\n", encoding="utf-8")
    release.subprocess.run(["git", "add", "."], cwd=repository, check=True)
    release.subprocess.run(commit_command, cwd=repository, check=True)
    assert release.command(["git", "rev-parse", "HEAD"], repository) != resolved

    monkeypatch.setenv("RELEASE_SOURCE_COMMIT", resolved)
    downstream = tmp_path / "downstream"
    assert release.checkout(downstream) == resolved
    assert (downstream / "scripts/select-openssl.sh").read_text(encoding="utf-8") == "ReleaseCandidateBuildId\n"
    assert fetches == ["refs/heads/" + source, resolved]


@pytest.mark.parametrize("source", ["refs/tags/v1", "refs/pull/42/head", "https://github.com/other/repo", "../dev"])
def test_invalid_source_cannot_be_resolved_or_published(candidate, tmp_path, monkeypatch, source):
    monkeypatch.setenv("RELEASE_SOURCE_BRANCH", source)
    with pytest.raises(ValueError, match="safe branch name"):
        release.checkout(tmp_path / "checkout", resolving=True)
    assert not (tmp_path / "checkout").exists()
    with pytest.raises(ValueError, match="safe branch name"):
        release.publish(candidate[0], tmp_path / "release.json", tmp_path / "publication.json")
    monkeypatch.setenv("RELEASE_CREATE_INDEX_PR", "true")
    with pytest.raises(ValueError, match="safe branch name"):
        release.index_pull_request(candidate[0], tmp_path / "receipt", tmp_path / "work", tmp_path / "publication.json")
    release.github.assert_not_called()


def test_downstream_checkout_requires_internal_resolved_commit(candidate, tmp_path, monkeypatch):
    monkeypatch.delenv("RELEASE_SOURCE_COMMIT")
    with pytest.raises(ValueError, match="RELEASE_SOURCE_COMMIT"):
        release.checkout(tmp_path / "downstream")


def test_valid_candidate_keeps_distinct_automation_and_source(candidate):
    directory, value = candidate
    assert release.verify_candidate(directory) == value
    assert value["producer"]["commit"] != value["sourceCommit"]


@pytest.mark.parametrize("field,new_value", [
    ("schema", True), ("schema", 2), ("repository", "other/repo"), ("sourceCommit", AUTOMATION_SHA),
    ("sourceBranch", "refs/heads/dev"), ("producer", {"definition": "999", "build": "900", "commit": AUTOMATION_SHA}),
])
def test_candidate_provenance_rejected(candidate, field, new_value):
    directory, value = candidate
    value[field] = new_value
    release.write(directory / "candidate.json", value)
    with pytest.raises(ValueError):
        release.verify_candidate(directory)


@pytest.mark.parametrize("asset", ["wheel", "sbom"])
def test_candidate_asset_tampering_rejected(candidate, asset):
    directory, value = candidate
    (directory / value[asset]["file"]).write_bytes(b"tampered")
    with pytest.raises(ValueError, match="digest mismatch"):
        release.verify_candidate(directory)


@pytest.mark.parametrize("filename", ["../candidate.whl", "/tmp/other.whl", "azure_iot-x\\other.whl"])
def test_candidate_path_traversal_rejected(candidate, filename):
    directory, value = candidate
    value["wheel"]["file"] = filename
    release.write(directory / "candidate.json", value)
    with pytest.raises(ValueError):
        release.verify_candidate(directory)


def test_candidate_extra_file_rejected(candidate):
    directory, _ = candidate
    (directory / "another.whl").touch()
    with pytest.raises(ValueError, match="three declared"):
        release.verify_candidate(directory)


def test_candidate_accepts_governed_metadata_but_rejects_additional_wheels(candidate):
    directory, value = candidate
    metadata = directory / "_manifest/spdx_2.2/manifest.spdx.json"
    metadata.parent.mkdir(parents=True)
    metadata.write_text('{"spdxVersion": "SPDX-2.2"}', encoding="utf-8")
    assert release.verify_candidate(directory) == value
    (metadata.parent / value["wheel"]["file"]).write_bytes(b"extra wheel")
    with pytest.raises(ValueError, match="Unsafe governed"):
        release.verify_candidate(directory)


def test_candidate_rejects_governed_metadata_symlinks(candidate):
    directory, _ = candidate
    try:
        (directory / "_manifest").symlink_to(directory.parent, target_is_directory=True)
    except OSError:
        pytest.skip("Symlinks are unavailable on this platform.")
    with pytest.raises(ValueError, match="Unsafe governed"):
        release.verify_candidate(directory)


@pytest.mark.parametrize("regions", ["australiaeast", "westus,eastus"])
@pytest.mark.parametrize("already_versioned", [False, True])
@pytest.mark.parametrize("skipped", [False, True])
@pytest.mark.parametrize("upload", [False, True])
def test_candidate_creation_preserves_wheel_and_packages_runtime_sbom(
        candidate, tmp_path, monkeypatch, capsys, regions, already_versioned, skipped, upload):
    directory, value = candidate
    monkeypatch.setenv("RELEASE_REGION", regions)
    monkeypatch.setenv("RELEASE_SKIP_INTEGRATION_TESTS", str(skipped))
    monkeypatch.setenv("RELEASE_UPLOAD_WHEEL_TO_BLOB", str(upload))
    title = "iot-release-20261104.1"
    versioned_title = f"{title} ({value['wheel']['version']})"
    monkeypatch.setenv("BUILD_BUILDNUMBER", versioned_title if already_versioned else title)
    source = tmp_path / "source"
    dist = source / "dist"
    manifest = dist / "_manifest/spdx_2.2/manifest.spdx.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text('{"spdxVersion":"SPDX-2.2"}', encoding="utf-8")
    (dist / value["wheel"]["file"]).write_bytes((directory / value["wheel"]["file"]).read_bytes())
    monkeypatch.setattr(release, "command", Mock(return_value=SOURCE_SHA))
    monkeypatch.setattr(release.subprocess, "run", Mock())
    output = tmp_path / "generated"
    generated = release.create_candidate(source, output)
    assert generated["wheel"] == value["wheel"]
    assert generated["producer"] == value["producer"]
    assert generated["cohorts"] == ({} if skipped else release.integration_cohorts(regions))
    assert generated["skipIntegrationTests"] is skipped
    assert generated["uploadWheelToBlob"] is upload
    lines = capsys.readouterr().out.splitlines()
    expected = f"iot-900 ({value['wheel']['version']})"
    if not skipped:
        expected += f" (DPS, Hub, ADU +1) ({', '.join(sorted(regions.split(',')))})"
    assert lines[0] == f"##vso[build.updatebuildnumber]{expected} (release)"
    assert not any("variable=matrix" in line for line in lines)
    with zipfile.ZipFile(output / "SBOM.zip") as archive:
        assert archive.read("_manifest/spdx_2.2/manifest.spdx.json") == manifest.read_bytes()
    assert release.verify_candidate(output) == generated


@pytest.mark.parametrize("regions", [
    "", "westus,", "westus,westus", "westus, eastus", "chinaeast2", "usgovvirginia", "westus2",
])
def test_release_regions_reject_invalid_or_sovereign_selection(regions):
    with pytest.raises(ValueError, match="distinct public Azure regions"):
        release.integration_cohorts(regions)


@pytest.mark.parametrize("regions", ["australiaeast", "westus,eastus"])
def test_service_coordinators_preserve_full_suite_and_endpoint_routing(regions):
    cohorts = release.integration_cohorts(regions)
    assert {key: value["services"] for key, value in cohorts.items()} == {
        "DPS": ["DPS"], "Hub": ["HubControl", "HubData"], "ADU": ["ADU"], "ADR": ["ADR"],
    }
    for parameters in cohorts.values():
        assert parameters["mode"] == "Integration tests"
        assert parameters["pythonVersions"] == ["3.10", "3.13"]
        assert parameters["regions"] == regions
        assert parameters["cloud"] == "public"


def test_release_dropdown_selections_round_trip_through_child_request(candidate, monkeypatch):
    directory, value = candidate
    integration = yaml.safe_load((ROOT / ".azure-devops/integration_tests.yml").read_text())
    pipeline, _ = all_stages()
    regions = next(item for item in pipeline["parameters"] if item["name"] == "regions")
    child_regions = next(item for item in integration["parameters"] if item["name"] == "regions")
    assert {key: value for key, value in regions.items() if key != "displayName"} == {
        key: value for key, value in child_regions.items() if key != "displayName"
    }
    assert regions["type"] == "stringList"
    selected = regions["values"]
    canonical = ",".join(region.replace(" ", "").lower() for region in selected)
    monkeypatch.setenv("RELEASE_REGION", canonical)
    value["cohorts"] = release.integration_cohorts()
    release.write(directory / "candidate.json", value)
    release.verify_candidate(directory)
    request = release.integration_parameters(value)
    assert request["regions"] == selected
    assert request["cloud"] == "Public"
    assert request["services"] == ALL_SERVICES
    build = integration_build(value)
    build["templateParameters"]["regions"] = json.dumps(request["regions"])
    release.validate_integration(build, value)
    build["templateParameters"]["regions"] = json.dumps(selected[:-1])
    with pytest.raises(ValueError, match="exact release"):
        release.validate_integration(build, value)


@pytest.mark.parametrize("change", ["python", "regions", "duplicate"])
def test_single_child_request_rejects_divergent_cohorts(candidate, change):
    _, value = candidate
    if change == "python":
        value["cohorts"]["ADU"]["pythonVersions"] = ["3.13"]
    elif change == "regions":
        value["cohorts"]["ADR"]["regions"] = "westus"
    else:
        value["cohorts"]["ADR"]["services"] = ["DPS"]
    with pytest.raises(ValueError, match="share one integration request|repeat a service"):
        release.integration_parameters(value)


@pytest.mark.parametrize("change", ["missing", "python", "endpoint", "services", "omitted"])
def test_candidate_rejects_missing_or_tampered_target_cohorts(candidate, monkeypatch, change):
    directory, value = candidate
    monkeypatch.setenv("RELEASE_REGION", "westus,eastus")
    value["cohorts"] = release.integration_cohorts()
    if change == "missing":
        del value["cohorts"]["ADR"]
    elif change == "python":
        value["cohorts"]["DPS"]["pythonVersions"].remove("3.10")
    elif change == "endpoint":
        value["cohorts"]["Hub"]["armEndpoint"] = "canary"
    elif change == "services":
        value["cohorts"]["Hub"]["services"].remove("HubData")
    else:
        del value["cohorts"]
    release.write(directory / "candidate.json", value)
    with pytest.raises(ValueError, match="cohort inventory"):
        release.verify_candidate(directory)


@pytest.mark.parametrize("url", [
    "http://feed.invalid/simple", "https://user:password@feed.invalid/simple",
    "https://feed.invalid/simple?token=x", "https://feed.invalid/simple#x", "https://feed.invalid:80/simple",
])
def test_invalid_feed_configuration_rejected(monkeypatch, url):
    monkeypatch.setenv("PIP_INDEX_URL", url)
    with pytest.raises(ValueError, match="PipAuthenticate"):
        release.feed_environment()


def test_native_feed_disables_fallbacks_and_does_not_print_credentials(candidate, monkeypatch, capsys):
    monkeypatch.setenv("PIP_EXTRA_INDEX_URL", "https://unapproved.invalid/simple/")
    monkeypatch.setenv("PIP_TRUSTED_HOST", "unapproved.invalid")
    monkeypatch.setenv("PIP_CONFIG_FILE", "unapproved-pip.conf")
    configured = release.feed_environment()
    assert configured["PIP_CONFIG_FILE"] == os.devnull
    assert configured["PIP_EXTRA_INDEX_URL"] == ""
    assert configured["PIP_KEYRING_PROVIDER"] == "disabled"
    assert "PIP_TRUSTED_HOST" not in configured
    release.configure_feed()
    output = capsys.readouterr().out
    assert "offline-placeholder" not in output and "PIP_INDEX_URL" not in output
    assert "##vso[task.setvariable variable=PIP_TRUSTED_HOST]\n" in output
    assert "unapproved" not in output


@pytest.mark.parametrize("change", [
    "missing-auth", "other-host", "other-feed", "query", "bad-port", "whitespace",
])
def test_native_feed_rejects_wrong_auth_destination_without_leaking_tokens(candidate, monkeypatch, capsys, change):
    valid = os.environ["PIP_INDEX_URL"]
    values = {
        "missing-auth": release.FEED,
        "other-host": valid.replace("pkgs.dev.azure.com", "other.invalid"),
        "other-feed": valid.replace("/_packaging/pip/", "/_packaging/other/"),
        "query": valid + "?token=not-for-logs",
        "bad-port": valid.replace("pkgs.dev.azure.com", "pkgs.dev.azure.com:invalid"),
        "whitespace": valid + "\n",
    }
    monkeypatch.setenv("PIP_INDEX_URL", values[change])
    with pytest.raises(ValueError, match="PipAuthenticate") as error:
        release.configure_feed()
    assert "offline-placeholder" not in str(error.value)
    assert not any(capsys.readouterr())


def test_build_uses_native_feed_without_azure_token_retrieval(candidate, tmp_path, monkeypatch, capsys):
    directory, value = candidate
    source = tmp_path / "source"
    dist = source / "dist"
    dist.mkdir(parents=True)
    (dist / value["wheel"]["file"]).write_bytes((directory / value["wheel"]["file"]).read_bytes())
    (tmp_path / ("sbom-tool.exe" if os.name == "nt" else "sbom-tool")).touch()
    secret = "offline-placeholder"
    token_command = Mock(side_effect=AssertionError("Azure token retrieval must not be used"))
    monkeypatch.setattr(release, "command", token_command)
    run = Mock()
    monkeypatch.setattr(release.subprocess, "run", run)
    monkeypatch.setattr(release.subprocess, "check_output", Mock(return_value="runtime-dependency==1.0\n"))
    monkeypatch.setattr(release, "digest", Mock(return_value=(
        "625767b371b7fdd58f40f618b8a86da0247a33c89e419039c86b4edba1dad4b5" if os.name == "nt"
        else "bf5d4f99bc98c119d549d08fc02ae92598a7a42772f17317c01031a92632e05b")))
    release.build_candidate(source, tmp_path)
    token_command.assert_not_called()
    for call in run.call_args_list:
        assert secret not in json.dumps(call.args)
        if "env" in call.kwargs:
            assert secret in call.kwargs["env"]["PIP_INDEX_URL"]
            assert call.kwargs["env"]["PIP_EXTRA_INDEX_URL"] == ""
    assert secret not in capsys.readouterr().out
    assert not (dist / "requirements.txt").exists()


def test_prepare_publication_uses_official_metadata_without_publishing(candidate, tmp_path, monkeypatch):
    directory, value = candidate
    monkeypatch.delenv("RELEASE_GITHUB_TOKEN")
    metadata = Mock(return_value={"version": value["wheel"]["version"], "name": "azure-iot"})
    monkeypatch.setattr(release, "index_metadata", metadata)
    tooling = tmp_path / "tooling"
    release.prepare_publication(directory, tooling, tmp_path / "preparation")
    metadata.assert_called_once_with(directory / value["wheel"]["file"], tmp_path / "preparation/index-metadata")
    assert (tooling / "release_pipeline.py").read_bytes() == (ROOT / "scripts/release_pipeline.py").read_bytes()
    actual, prepared = release.verify_publication_inputs(directory, tooling / "publication.json")
    assert actual == value and prepared["prerelease"] is True
    assert prepared["indexEntry"]["downloadUrl"].endswith("/v1.1.0b1/" + value["wheel"]["file"])
    release.github.assert_not_called()


def test_index_metadata_requires_activated_virtualenv(monkeypatch, tmp_path):
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    with pytest.raises(ValueError, match="VIRTUAL_ENV"):
        release.index_metadata(tmp_path / "wheel.whl", tmp_path / "metadata")
    monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / "not-active"))
    with pytest.raises(ValueError, match="activated"):
        release.index_metadata(tmp_path / "wheel.whl", tmp_path / "metadata")


@pytest.mark.parametrize("field,value", [
    ("filename", "other.whl"), ("downloadUrl", "https://other.invalid/candidate.whl"),
    ("sha256Digest", "0" * 64), ("metadata", {"version": "1.2.0"}),
])
def test_prepared_metadata_must_match_candidate(candidate, tmp_path, field, value):
    directory, _ = candidate
    prepared = tmp_path / "publication.json"
    payload = release.read(prepared)
    payload["indexEntry"][field] = value
    release.write(prepared, payload)
    with pytest.raises(ValueError, match="Prepared publication"):
        release.verify_publication_inputs(directory, prepared)


@pytest.mark.parametrize("change", ["candidate", "prerelease"])
def test_invalid_preparation_blocks_publication_before_network(candidate, tmp_path, change):
    directory, _ = candidate
    prepared = tmp_path / "publication.json"
    payload = release.read(prepared)
    if change == "candidate":
        payload["candidate"]["producer"]["build"] = "901"
    else:
        payload["prerelease"] = "false"
    release.write(prepared, payload)
    with pytest.raises(ValueError, match="Prepared publication"):
        release.publish(directory, tmp_path / "release.json", prepared)
    release.github.assert_not_called()


def test_real_ado_repository_and_serialized_parameter_shape(candidate):
    _, value = candidate
    release.validate_integration(integration_build(value), value)


@pytest.mark.parametrize("variables", [
    None, "[]", "invalid-json", {}, {"ReleaseCandidateBuildId": "899"},
    {"ReleaseCandidateBuildId": "0900"}, {"ReleaseCandidateBuildId": True},
])
def test_internal_candidate_identity_fails_closed(candidate, variables):
    _, value = candidate
    build = integration_build(value)
    build["parameters"] = variables
    with pytest.raises(ValueError):
        release.validate_integration(build, value)


@pytest.mark.parametrize("field,bad", [
    ("definition", {"id": 11}), ("repository", {"id": "other/repo", "type": "GitHub"}),
    ("project", {"id": "other-project"}), ("sourceVersion", AUTOMATION_SHA),
    ("sourceBranch", "refs/heads/dev"),
])
def test_wrong_integration_identity_rejected(candidate, field, bad):
    _, value = candidate
    build = integration_build(value)
    build[field] = bad
    with pytest.raises(ValueError):
        release.validate_integration(build, value)


@pytest.mark.parametrize("field,bad", [
    ("mode", "Dry run"), ("releaseBuildId", "899"), ("services", '["DPS"]'),
    ("pythonVersions", '["3.13"]'), ("regions", "westus"), ("armEndpoint", "canary"),
])
def test_wrong_integration_scope_rejected(candidate, field, bad):
    _, value = candidate
    build = integration_build(value)
    build["templateParameters"][field] = bad
    with pytest.raises(ValueError):
        release.validate_integration(build, value)


def test_existing_child_is_found_by_parent_not_latest_build(candidate, monkeypatch):
    _, value = candidate
    owned = integration_build(value)
    unrelated = integration_build(value)
    unrelated["parameters"] = json.dumps({"ReleaseCandidateBuildId": "899"})
    responses = [
        {"definition": {"id": 161}, "sourceVersion": AUTOMATION_SHA, "queueTime": "2026-10-08T00:00:00Z"},
        {"value": [unrelated, owned]},
    ]
    mocked = Mock(side_effect=responses)
    monkeypatch.setattr(release, "ado", mocked)
    assert release.existing_integration(value) == owned
    assert "minTime=" in mocked.call_args_list[1].args[0]
    assert "%24top=1000" in mocked.call_args_list[1].args[0]


def test_duplicate_child_ownership_rejected(candidate, monkeypatch):
    _, value = candidate
    monkeypatch.setattr(release, "ado", Mock(side_effect=[
        {"definition": {"id": 161}, "sourceVersion": AUTOMATION_SHA, "queueTime": "2026-10-08T00:00:00Z"},
        {"value": [integration_build(value), integration_build(value)]},
    ]))
    with pytest.raises(ValueError, match="Multiple children"):
        release.existing_integration(value)


@pytest.mark.parametrize("regions", ["australiaeast", "westus,eastus"])
@pytest.mark.parametrize("services", [None, ["DPS"], ["HubControl", "HubData"], ALL_SERVICES[:-1]])
def test_one_child_owns_every_service(candidate, monkeypatch, regions, services):
    _, value = candidate
    value["cohorts"] = release.integration_cohorts(regions)
    build = integration_build(value)
    if services:
        # A per-cohort child from the former layout cannot qualify the whole release.
        build["templateParameters"]["services"] = json.dumps(services)
    monkeypatch.setattr(release, "ado", Mock(side_effect=[
        {"definition": {"id": 161}, "sourceVersion": AUTOMATION_SHA, "queueTime": "2026-10-08T00:00:00Z"},
        {"value": [build]},
    ]))
    if services:
        with pytest.raises(ValueError, match="unexpected release request"):
            release.existing_integration(value)
    else:
        assert release.existing_integration(value) == build


@pytest.mark.parametrize("hour", [8, 13])
def test_integration_queues_exact_candidate_once_without_admission(candidate, tmp_path, monkeypatch, hour):
    directory, value = candidate
    monkeypatch.setattr(release, "existing_integration", Mock(return_value=None))
    monkeypatch.setattr(
        release, "datetime", Mock(now=Mock(return_value=datetime(2026, 10, 29, hour, tzinfo=timezone.utc))),
        raising=False,
    )
    monkeypatch.setattr(release.time, "sleep", Mock(side_effect=AssertionError("Unexpected admission wait")))
    mocked = Mock(side_effect=[{"id": 901}, integration_build(value)])
    monkeypatch.setattr(release, "ado", mocked)
    record = tmp_path / "child.json"
    assert release.integrate(directory, record) == "901"
    payload = mocked.call_args_list[0].kwargs["data"]
    assert mocked.call_args_list[0].args == ("build/builds",)
    assert payload["definition"] == {"id": 147}
    assert payload["sourceBranch"] == value["sourceBranch"]
    assert payload["sourceVersion"] == SOURCE_SHA
    assert json.loads(payload["parameters"]) == {"ReleaseCandidateBuildId": "900"}
    assert "releaseBuildId" not in payload["templateParameters"]
    assert json.loads(payload["templateParameters"]["services"]) == ALL_SERVICES
    assert json.loads(payload["templateParameters"]["pythonVersions"]) == ["3.10", "3.13"]
    assert release.read(record) == {"id": "901", "producer": value["producer"]}
    assert mocked.call_count == 2
    assert mocked.call_args_list[1].args == ("build/builds/901",)
    release.time.sleep.assert_not_called()


def test_retry_reattaches_without_queuing(candidate, tmp_path, monkeypatch):
    directory, value = candidate
    monkeypatch.setenv("SYSTEM_JOBATTEMPT", "2")
    monkeypatch.setattr(release, "existing_integration", Mock(return_value=integration_build(value)))
    mocked = Mock(return_value=integration_build(value))
    monkeypatch.setattr(release, "ado", mocked)
    assert release.integrate(directory, tmp_path / "child.json") == "901"
    mocked.assert_called_once_with("build/builds/901")


def test_uncertain_retry_does_not_create_another_cohort(candidate, tmp_path, monkeypatch):
    directory, _ = candidate
    monkeypatch.setenv("SYSTEM_JOBATTEMPT", "2")
    monkeypatch.setattr(release, "existing_integration", Mock(return_value=None))
    with pytest.raises(ValueError, match="uncertain prior"):
        release.integrate(directory, tmp_path / "child.json")
    release.ado.assert_not_called()


@pytest.mark.parametrize("result", ["failed", "canceled", "partiallySucceeded", "skipped", None])
def test_only_succeeded_child_qualifies(candidate, tmp_path, monkeypatch, result):
    directory, value = candidate
    build = integration_build(value, result)
    monkeypatch.setattr(release, "existing_integration", Mock(return_value=build))
    monkeypatch.setattr(release, "ado", Mock(return_value=build))
    with pytest.raises(RuntimeError, match="finished"):
        release.integrate(directory, tmp_path / "child.json")


def test_timeout_cancels_only_owned_child(candidate, tmp_path, monkeypatch):
    directory, value = candidate
    build = integration_build(value)
    build["status"] = "inProgress"
    build["result"] = None
    monkeypatch.setattr(release, "existing_integration", Mock(return_value=build))
    mocked = Mock(return_value=build)
    monkeypatch.setattr(release, "ado", mocked)
    with pytest.raises(TimeoutError):
        release.integrate(directory, tmp_path / "child.json", timeout=0)
    patches = [call for call in mocked.call_args_list if call.kwargs.get("method") == "PATCH"]
    assert patches
    assert all(call.args == ("build/builds/901",) and call.kwargs["data"] == {"status": "cancelling"}
               for call in patches)


def test_cancellation_rejects_other_parent_receipt(candidate, tmp_path):
    directory, value = candidate
    record = tmp_path / "child.json"
    release.write(record, {"id": "901", "producer": {**value["producer"], "build": "899"}})
    with pytest.raises(ValueError, match="another release"):
        release.cancel_integration(record, directory)
    release.ado.assert_not_called()


@pytest.mark.parametrize("asset", ["wheel", "sbom", "cohorts"])
def test_integration_artifact_proof_requires_original_bytes_and_manifest(candidate, tmp_path, asset):
    directory, value = candidate
    artifacts = tmp_path / "artifacts"
    wheel_dir = artifacts / "integration-wheel-1"
    wheel_dir.mkdir(parents=True)
    (wheel_dir / value["wheel"]["file"]).write_bytes((directory / value["wheel"]["file"]).read_bytes())
    (wheel_dir / "SBOM.zip").write_bytes((directory / "SBOM.zip").read_bytes())
    release.write(wheel_dir / "candidate.json", value)
    release.verify_integration_artifacts(directory, artifacts)
    if asset == "cohorts":
        value["cohorts"] = release.integration_cohorts("eastus")
        release.write(wheel_dir / "candidate.json", value)
    else:
        (wheel_dir / value[asset]["file"]).write_bytes(b"rebuilt")
    with pytest.raises(ValueError, match="exact release candidate|provenance"):
        release.verify_integration_artifacts(directory, artifacts)


@pytest.mark.parametrize("source_branch", [
    "refs/heads/feature/test", "refs/heads/preview", "refs/heads/release/1.1.1-preview", "refs/tags/v1",
])
@pytest.mark.parametrize("mode", ["Draft", "Release"])
def test_feature_automation_cannot_publish(candidate, tmp_path, monkeypatch, source_branch, mode):
    directory, _ = candidate
    monkeypatch.setenv("RELEASE_MODE", mode)
    monkeypatch.setenv("BUILD_SOURCEBRANCH", source_branch)
    with pytest.raises(ValueError, match="reviewed release automation"):
        release.publish(directory, tmp_path / "release.json", tmp_path / "publication.json")
    release.github.assert_not_called()


@pytest.mark.parametrize("mode", ["Validate", "Draft", "Release"])
def test_release_mode_fails_before_checkout_on_feature_automation(candidate, tmp_path, monkeypatch, mode):
    monkeypatch.setenv("RELEASE_MODE", mode)
    monkeypatch.setenv("RELEASE_UPLOAD_WHEEL_TO_BLOB", "true")
    monkeypatch.setenv("BUILD_SOURCEBRANCH", "refs/heads/feature/test")
    with pytest.raises(ValueError, match="reviewed release automation"):
        release.checkout(tmp_path / "checkout", resolving=True)


def test_existing_public_release_is_reused_without_writes(candidate, tmp_path, monkeypatch):
    directory, value = candidate
    owned_release(value)
    published = public_release(value)
    monkeypatch.setattr(release, "tag_commit", Mock(return_value=SOURCE_SHA))
    monkeypatch.setattr(release, "find_release", Mock(return_value=published))
    mocked = Mock(return_value=published)
    monkeypatch.setattr(release, "github", mocked)
    result = release.publish(directory, tmp_path / "release.json", tmp_path / "publication.json")
    assert result["candidate"] == value
    assert result["tag"] == "v1.1.0b1"
    assert all("method" not in call.kwargs for call in mocked.call_args_list)


@pytest.mark.parametrize("problem", ["tag", "release-tag", "digest", "missing-digest", "missing-asset", "prerelease"])
def test_existing_release_conflicts_are_never_overwritten(candidate, tmp_path, monkeypatch, problem):
    directory, value = candidate
    owned_release(value)
    published = public_release(value)
    if problem in ("digest", "missing-digest"):
        published["assets"][0]["digest"] = "sha256:wrong" if problem == "digest" else None
    if problem == "missing-asset":
        published["assets"] = []
    if problem == "prerelease":
        published["prerelease"] = False
    if problem == "release-tag":
        published["tag_name"] = "v9.9.9"
    monkeypatch.setattr(release, "tag_commit", Mock(return_value=AUTOMATION_SHA if problem == "tag" else SOURCE_SHA))
    monkeypatch.setattr(release, "find_release", Mock(return_value=published))
    with pytest.raises(ValueError):
        release.publish(directory, tmp_path / "release.json", tmp_path / "publication.json")
    release.github.assert_not_called()


@pytest.mark.parametrize("mode", ["Draft", "Release"])
@pytest.mark.parametrize("skipped", [False, True])
@pytest.mark.parametrize("upload_blob", [False, True])
@pytest.mark.parametrize("source", [
    "release/1.2.0-preview", "release/1.1.1-preview", "users/test/release-validation",
])
def test_draft_is_only_published_after_both_verified_uploads(
        candidate, tmp_path, monkeypatch, mode, skipped, upload_blob, source):
    directory, value = candidate
    monkeypatch.setenv("RELEASE_MODE", mode)
    monkeypatch.setenv("RELEASE_SKIP_INTEGRATION_TESTS", str(skipped))
    monkeypatch.setenv("RELEASE_UPLOAD_WHEEL_TO_BLOB", str(upload_blob))
    monkeypatch.setenv("RELEASE_SOURCE_BRANCH", source)
    value["sourceBranch"] = release.branch(source)
    value["uploadWheelToBlob"] = upload_blob
    if skipped:
        value.update(skipIntegrationTests=True, cohorts={})
    release.write(directory / "candidate.json", value)
    prepared = release.read(tmp_path / "publication.json")
    prepared["candidate"] = value
    release.write(tmp_path / "publication.json", prepared)
    staged = public_release(value, draft=True)
    staged["assets"] = []
    events = []
    monkeypatch.setattr(release, "find_release", Mock(return_value=None))
    monkeypatch.setattr(release, "tag_commit", Mock(side_effect=[None, None, SOURCE_SHA]))

    def github(resource, method="GET", data=None):
        events.append((method, resource, data))
        if method == "PATCH":
            assert len(staged["assets"]) == 2
            staged.update(data)
        if method == "POST" and resource.endswith("/releases"):
            staged.update(data)
        return staged

    def upload(_url, _token, **kwargs):
        release.attach_publication_receipt.assert_called_once()
        assert release.read(release.attach_publication_receipt.call_args.args[0]) == (
            release.ownership_record(value, staged["id"], JOB)
        )
        expected = next(item for item in (value["wheel"], value["sbom"])
                        if release.hashlib.sha256(kwargs["data"]).hexdigest() == item["sha256"])
        asset = {"name": expected["file"], "digest": "sha256:" + expected["sha256"]}
        staged["assets"].append(asset)
        return asset

    monkeypatch.setattr(release, "github", github)
    monkeypatch.setattr(release, "api", upload)
    blob_receipt = tmp_path / "blob-upload.json"
    if upload_blob:
        monkeypatch.setattr(release, "storage_token", Mock(return_value="offline-storage-token"))
        monkeypatch.setattr(release, "blob_request", Mock(return_value={
            "status": 200, "sha256": value["wheel"]["sha256"],
            "length": (directory / value["wheel"]["file"]).stat().st_size,
        }))
        assert release.upload_wheel(directory, blob_receipt)["status"] == "already-present"
        assert not events
    result = release.publish(directory, tmp_path / "release.json", tmp_path / "publication.json")
    assert result["candidate"] == value
    assert blob_receipt.exists() is upload_blob
    if upload_blob:
        assert release.read(blob_receipt)["candidate"] == release.read(tmp_path / "release.json")["candidate"]
        assert release.read(blob_receipt)["status"] == "already-present"
    assert ("Integration tests skipped" in staged["body"]) is skipped
    if mode == "Draft":
        assert [method for method, _, _ in events] == ["POST", "GET"]
        assert result["draft"] is True
        assert staged["draft"] is True
        assert "wheelUrl" not in result
        monkeypatch.setattr(release, "find_release", Mock(return_value=staged))
        monkeypatch.setattr(release, "tag_commit", Mock(return_value=None))
        monkeypatch.setattr(release, "api", Mock(side_effect=AssertionError("Unexpected duplicate upload")))
        events.clear()
        assert release.publish(directory, tmp_path / "retry.json", tmp_path / "publication.json") == result
        assert [method for method, _, _ in events] == ["GET"]
    else:
        assert [method for method, _, _ in events] == ["POST", "POST", "PATCH", "GET"]
        assert events[1][2] == {"ref": "refs/tags/v1.1.0b1", "sha": SOURCE_SHA}
        assert result["draft"] is False


@pytest.mark.parametrize("mode", ["Draft", "Release"])
def test_bad_upload_never_promotes_draft(candidate, tmp_path, monkeypatch, mode):
    monkeypatch.setenv("RELEASE_MODE", mode)
    directory, value = candidate
    owned_release(value)
    staged = public_release(value, draft=True)
    staged["assets"] = []
    monkeypatch.setattr(release, "find_release", Mock(return_value=staged))
    monkeypatch.setattr(release, "tag_commit", Mock(return_value=None))
    monkeypatch.setattr(release, "api", Mock(return_value={"digest": "sha256:wrong"}))
    with pytest.raises(ValueError, match="remains a draft"):
        release.publish(directory, tmp_path / "release.json", tmp_path / "publication.json")
    release.github.assert_not_called()


def test_draft_mode_rejects_already_public_release(candidate, tmp_path, monkeypatch):
    monkeypatch.setenv("RELEASE_MODE", "Draft")
    monkeypatch.setattr(release, "find_release", Mock(return_value=public_release(candidate[1])))
    monkeypatch.setattr(release, "tag_commit", Mock(return_value=SOURCE_SHA))
    with pytest.raises(ValueError, match="already published"):
        release.publish(candidate[0], tmp_path / "receipt", tmp_path / "publication.json")
    release.github.assert_not_called()


@pytest.mark.parametrize("draft", [False, True])
def test_waiver_updates_existing_draft_notes_but_never_public_notes(candidate, tmp_path, monkeypatch, draft):
    directory, value = candidate
    monkeypatch.setenv("RELEASE_MODE", "Draft" if draft else "Release")
    monkeypatch.setenv("RELEASE_SKIP_INTEGRATION_TESTS", "true")
    value.update(skipIntegrationTests=True, cohorts={})
    release.write(directory / "candidate.json", value)
    prepared = release.read(tmp_path / "publication.json")
    prepared["candidate"] = value
    release.write(tmp_path / "publication.json", prepared)
    owned_release(value)
    staged = public_release(value, draft=draft)
    staged["body"] = "Existing notes."
    monkeypatch.setattr(release, "tag_commit", Mock(return_value=SOURCE_SHA))
    monkeypatch.setattr(release, "find_release", Mock(return_value=staged))

    def github(_resource, method="GET", data=None):
        if method == "PATCH":
            assert set(data) == {"body"}
            staged.update(data)
        return staged

    network = Mock(side_effect=github)
    monkeypatch.setattr(release, "github", network)
    if draft:
        result = release.publish(directory, tmp_path / "receipt", tmp_path / "publication.json")
        assert result["draft"] is True
        assert staged["body"] == "Integration tests skipped by release waiver.\n\nExisting notes."
        assert [call.kwargs.get("method", "GET") for call in network.call_args_list] == ["PATCH", "GET"]
    else:
        with pytest.raises(ValueError, match="refusing to edit"):
            release.publish(directory, tmp_path / "receipt", tmp_path / "publication.json")
        network.assert_not_called()


@pytest.mark.parametrize("change", [
    {"draft": False}, {"target_commitish": "f" * 40}, {"assets": []}, {"tag_name": "v9.9.9"},
])
def test_draft_requires_fresh_identity_and_asset_verification(candidate, tmp_path, monkeypatch, change):
    monkeypatch.setenv("RELEASE_MODE", "Draft")
    owned_release(candidate[1])
    staged = public_release(candidate[1], draft=True)
    monkeypatch.setattr(release, "find_release", Mock(return_value=staged))
    monkeypatch.setattr(release, "tag_commit", Mock(return_value=None))
    network = Mock(return_value={**staged, **change})
    monkeypatch.setattr(release, "github", network)
    with pytest.raises(ValueError):
        release.publish(candidate[0], tmp_path / "receipt", tmp_path / "publication.json")
    assert not (tmp_path / "receipt").exists()
    assert all("method" not in call.kwargs for call in network.call_args_list)


@pytest.mark.parametrize("mode,draft", [("Draft", True), ("Release", True), ("Release", False)])
@pytest.mark.parametrize("assets", [0, 1, 2])
def test_new_run_cannot_adopt_an_existing_version_even_when_assets_match(
        candidate, tmp_path, monkeypatch, mode, draft, assets):
    directory, value = candidate
    monkeypatch.setenv("RELEASE_MODE", mode)
    existing = public_release(value, draft=draft)
    existing["assets"] = existing["assets"][:assets]
    monkeypatch.setattr(release, "find_release", Mock(return_value=existing))
    monkeypatch.setattr(release, "tag_commit", Mock(return_value=None if draft else SOURCE_SHA))
    writes = Mock(side_effect=AssertionError("No API writes permitted"))
    monkeypatch.setattr(release, "api", writes)
    with pytest.raises(ValueError, match="another run or ownership is unknown") as error:
        release.publish(directory, tmp_path / "receipt.json", tmp_path / "publication.json")
    assert f"https://github.com/{release.REPOSITORY}/releases/tag/v{value['wheel']['version']}" in str(error.value)
    release.github.assert_not_called()
    release.attach_publication_receipt.assert_not_called()
    writes.assert_not_called()


@pytest.mark.parametrize("assets", [0, 1, 2])
def test_original_run_can_resume_partial_draft_without_replacing_assets(
        candidate, tmp_path, monkeypatch, assets):
    directory, value = candidate
    monkeypatch.setenv("RELEASE_MODE", "Draft")
    owned_release(value)
    staged = public_release(value, draft=True)
    staged["assets"] = staged["assets"][:assets]
    monkeypatch.setattr(release, "find_release", Mock(return_value=staged))
    monkeypatch.setattr(release, "tag_commit", Mock(return_value=None))
    monkeypatch.setattr(release, "github", Mock(return_value=staged))

    def upload(_url, _token, **kwargs):
        item = next(item for item in (value["wheel"], value["sbom"])
                    if release.hashlib.sha256(kwargs["data"]).hexdigest() == item["sha256"])
        asset = {"name": item["file"], "digest": "sha256:" + item["sha256"]}
        staged["assets"].append(asset)
        return asset

    transport = Mock(side_effect=upload)
    monkeypatch.setattr(release, "api", transport)
    assert release.publish(directory, tmp_path / "receipt.json", tmp_path / "publication.json")["draft"]
    assert transport.call_count == 2 - assets
    assert all("method" not in call.kwargs for call in release.github.call_args_list)
    release.attach_publication_receipt.assert_not_called()


@pytest.mark.parametrize("existing", [None, 11])
def test_owned_release_cannot_be_replaced_or_silently_recreated(candidate, tmp_path, monkeypatch, existing):
    owned_release(candidate[1])
    found = {**public_release(candidate[1], draft=True), "id": existing} if existing else None
    monkeypatch.setattr(release, "find_release", Mock(return_value=found))
    monkeypatch.setattr(release, "tag_commit", Mock(return_value=None))
    with pytest.raises(ValueError, match="no longer present|another run"):
        release.publish(candidate[0], tmp_path / "receipt.json", tmp_path / "publication.json")
    release.github.assert_not_called()
    release.attach_publication_receipt.assert_not_called()


def test_existing_matching_tag_without_release_is_not_a_duplicate(candidate, tmp_path, monkeypatch):
    directory, value = candidate
    staged = public_release(value, draft=True)
    staged["assets"] = []
    monkeypatch.setattr(release, "tag_commit", Mock(return_value=SOURCE_SHA))
    monkeypatch.setattr(release, "find_release", Mock(return_value=None))

    def github(resource, method="GET", data=None):
        assert not resource.endswith("/git/refs")
        if method in ("POST", "PATCH"):
            staged.update(data)
        return staged

    def upload(_url, _token, **kwargs):
        item = next(item for item in (value["wheel"], value["sbom"])
                    if release.hashlib.sha256(kwargs["data"]).hexdigest() == item["sha256"])
        asset = {"name": item["file"], "digest": "sha256:" + item["sha256"]}
        staged["assets"].append(asset)
        return asset

    monkeypatch.setattr(release, "github", Mock(side_effect=github))
    monkeypatch.setattr(release, "api", Mock(side_effect=upload))
    assert release.publish(directory, tmp_path / "receipt.json", tmp_path / "publication.json")["draft"] is False
    release.attach_publication_receipt.assert_called_once()


def ownership_timeline(start, attempt):
    ids = [str(release.UUID(int=value)) for value in range(start, start + 5)]
    timeline, stage, phase, job, task = ids
    return {
        "id": timeline, "records": [
            {"id": stage, "type": "Stage", "identifier": "Publish", "previousAttempts": []},
            {"id": phase, "type": "Phase", "parentId": stage},
            {"id": job, "type": "Job", "identifier": release.PUBLICATION_JOB,
             "parentId": phase, "attempt": attempt, "state": "completed", "previousAttempts": []},
            {"id": task, "type": "Task", "name": release.PUBLICATION_TASK, "parentId": job},
        ],
    }


@pytest.mark.parametrize("history", ["current", "job-retry", "stage-retry"])
@pytest.mark.parametrize("problem", [
    None, "missing", "foreign-producer", "candidate", "wrong-task", "wrong-stage",
    "foreign-build", "conflicting-receipts", "previous-active", "foreign-task",
])
def test_ownership_receipts_are_bound_to_this_run_and_protected_task(
        candidate, monkeypatch, history, problem):
    value = candidate[1]
    current, previous = ownership_timeline(1, 2), ownership_timeline(20, 1)
    current_job, current_task = current["records"][2:]
    current_job["state"] = "inProgress"
    monkeypatch.setenv("SYSTEM_JOBID", current_job["id"])
    monkeypatch.setenv("SYSTEM_JOBATTEMPT", "2")
    if history == "job-retry":
        current_job["previousAttempts"] = [{
            "timelineId": previous["id"], "recordId": previous["records"][2]["id"], "attempt": 1,
        }]
    elif history == "stage-retry":
        current["records"][0]["previousAttempts"] = [{
            "timelineId": previous["id"], "recordId": previous["records"][0]["id"], "attempt": 1,
        }]
    origin = current if history == "current" else previous
    origin_job, origin_task = origin["records"][2:]
    evidence = release.ownership_record(deepcopy(value), 10, origin_job["id"])
    if problem == "foreign-producer":
        evidence["candidate"]["producer"]["build"] = "899"
    elif problem == "candidate":
        evidence["candidate"]["wheel"]["sha256"] = "d" * 64
    elif problem == "wrong-task":
        origin_task["name"] = "Untrusted qualification output"
    elif problem == "wrong-stage":
        origin["records"][0]["identifier"] = "Unit"
    elif problem == "previous-active":
        previous["records"][2]["state"] = "inProgress"

    def attachment_path(timeline, task):
        return (f"build/builds/900/{timeline['id']}/{task['id']}/attachments/"
                f"{release.OWNERSHIP_ATTACHMENT}/{release.OWNERSHIP_FILE}")

    attachments = {} if problem == "missing" else {attachment_path(origin, origin_task): evidence}
    if problem == "foreign-task":
        foreign = ownership_timeline(40, 1)
        foreign["records"][0]["identifier"] = "Unit"
        foreign["records"][2]["identifier"] = "Unit.Unit.__default"
        origin["records"].extend(foreign["records"])
        attachments = {attachment_path(origin, foreign["records"][3]): evidence}
    if problem == "conflicting-receipts":
        current_job["previousAttempts"] = [{
            "timelineId": previous["id"], "recordId": previous["records"][2]["id"], "attempt": 1,
        }]
        attachments[attachment_path(current, current_task)] = release.ownership_record(value, 10, current_job["id"])
        attachments[attachment_path(previous, previous["records"][3])] = release.ownership_record(
            value, 11, previous["records"][2]["id"],
        )

    def ado(resource, **kwargs):
        if resource == "build/builds/900":
            return {
                "id": 899 if problem == "foreign-build" else 900,
                "definition": {"id": int(value["producer"]["definition"])},
                "project": {"id": PROJECT}, "repository": {"id": release.REPOSITORY, "type": "GitHub"},
                "sourceVersion": AUTOMATION_SHA, "sourceBranch": "refs/heads/dev",
            }
        if resource == "build/builds/900/timeline":
            return current
        if resource == f"build/builds/900/timeline/{previous['id']}":
            return previous
        assert resource.endswith("/" + release.OWNERSHIP_FILE) and kwargs == {"missing": True}
        return deepcopy(attachments.get(resource))

    network = Mock(side_effect=ado)
    monkeypatch.setattr(release, "ado", network)
    if (problem in ("foreign-producer", "candidate", "wrong-stage", "foreign-build", "conflicting-receipts")
            or problem == "wrong-task" and history == "current"
            or problem == "previous-active" and history != "current"):
        with pytest.raises(ValueError):
            OWNERSHIP_READER(value)
    elif problem in ("missing", "wrong-task", "foreign-task"):
        assert OWNERSHIP_READER(value) is None
    else:
        assert OWNERSHIP_READER(value) == evidence
    assert all("method" not in call.kwargs for call in network.call_args_list)
    release.github.assert_not_called()
    release.attach_publication_receipt.assert_not_called()


def test_ownership_attachment_file_is_never_overwritten(candidate, tmp_path):
    directory, value = candidate
    receipt = tmp_path / "receipt.json"
    release.retain_publication_ownership(value, 10, receipt)
    path = release.attach_publication_receipt.call_args.args[0]
    original = path.read_bytes()
    release.attach_publication_receipt.reset_mock()
    with pytest.raises(ValueError, match="different evidence"):
        release.retain_publication_ownership(value, 11, receipt)
    assert path.read_bytes() == original
    assert path not in directory.iterdir()
    release.attach_publication_receipt.assert_not_called()


def test_required_index_check_overrides_advisory_summary(candidate, tmp_path, monkeypatch):
    directory, value = candidate
    work = tmp_path / "compat"
    (work / "wheels").mkdir(parents=True)
    (work / "wheels" / value["wheel"]["file"]).write_bytes((directory / value["wheel"]["file"]).read_bytes())
    release.write(work / "reports/report.json", {"result": "Passed with MEDIUM warnings", "error": ""})
    check = Mock(return_value=0)
    monkeypatch.setattr(release.runpy, "run_path", Mock(return_value={"check": check}))
    release.index_check(tmp_path / "source", directory, work)
    assert "Required release" in (work / "reports/summary.md").read_text(encoding="utf-8")
    check.return_value = 1
    with pytest.raises(RuntimeError, match="Required index compatibility failed"):
        release.index_check(tmp_path / "source", directory, work)


@pytest.fixture
def index_context(candidate, tmp_path, monkeypatch):
    monkeypatch.setenv("RELEASE_CREATE_INDEX_PR", "True")
    directory, value = candidate
    published = public_release(value)
    monkeypatch.setattr(release, "find_release", Mock(return_value=published))
    monkeypatch.setattr(release, "tag_commit", Mock(return_value=SOURCE_SHA))
    receipt = tmp_path / "release.json"
    url = f"https://github.com/{release.REPOSITORY}/releases/download/v1.1.0b1/{value['wheel']['file']}"
    release.write(receipt, {"release": 10, "tag": "v1.1.0b1", "wheelUrl": url, "candidate": value})
    work = tmp_path / "submission"
    index = work / "index.json"
    before = {"extensions": {"azure-iot": [{
        "metadata": {"version": "0.31.0"}, "downloadUrl": "https://example.invalid/old.whl",
        "filename": "old.whl", "sha256Digest": "c" * 64,
    }], "other": [{"metadata": {"version": "1.0"}}]}}
    release.write(index, before)
    entry = {"metadata": {"version": "1.1.0b1"}, "downloadUrl": url,
             "filename": value["wheel"]["file"], "sha256Digest": value["wheel"]["sha256"]}

    def contents(repository, _ref):
        return json.dumps(before).encode() if repository == release.INDEX_REPOSITORY else index.read_bytes()

    monkeypatch.setattr(release, "github_contents", Mock(side_effect=contents))
    monkeypatch.setattr(release.subprocess, "run", Mock(side_effect=AssertionError("No production tool execution")))
    monkeypatch.setattr(release, "command", Mock(side_effect=AssertionError("No production checkout")))
    return directory, receipt, work, index, entry


def test_index_submission_preserves_versions_and_never_merges(index_context, monkeypatch):
    directory, receipt, work, index, _ = index_context
    writes = []

    def github(resource, method="GET", **kwargs):
        if method != "GET":
            writes.append((resource, method, kwargs["data"]))
            return {"html_url": "https://github.com/Azure/azure-cli-extensions/pull/123"}
        if resource == "repos/test-bot/azure-cli-extensions":
            return {"fork": True, "parent": {"full_name": release.INDEX_REPOSITORY}}
        if resource == "repos/Azure/azure-cli-extensions/git/ref/heads/main":
            return {"object": {"sha": "c" * 40}}
        if "/git/ref/heads/" in resource:
            return None
        if "/contents/" in resource:
            return {"sha": "old-index-sha"}
        if "/pulls?" in resource:
            return []
        raise AssertionError(resource)

    monkeypatch.setattr(release, "github", github)
    result = release.index_pull_request(directory, receipt, work, directory.parent / "publication.json")
    assert result["status"] == "review-required"
    assert len(release.read(index)["extensions"]["azure-iot"]) == 2
    assert index.read_text(encoding="utf-8") == json.dumps(release.read(index), indent=4, sort_keys=True)
    assert [method for _, method, _ in writes] == ["POST", "PUT", "POST"]
    assert all("/merge" not in resource for resource, _, _ in writes)
    assert writes[1][0].startswith("repos/test-bot/")
    assert writes[2][0] == "repos/Azure/azure-cli-extensions/pulls"
    assert writes[2][2]["base"] == "main"


@pytest.mark.parametrize("unrelated", [None, "file", "commit"])
def test_index_identical_branch_requires_validation_before_reuse(index_context, monkeypatch, unrelated):
    directory, receipt, work, index, _ = index_context

    def github(resource, **kwargs):
        assert "method" not in kwargs
        if resource == "repos/test-bot/azure-cli-extensions":
            return {"fork": True, "parent": {"full_name": release.INDEX_REPOSITORY}}
        if resource == "repos/Azure/azure-cli-extensions/git/ref/heads/main":
            return {"object": {"sha": "c" * 40}}
        if "/git/ref/heads/" in resource:
            return {"object": {"sha": "d" * 40}}
        if "/contents/" in resource:
            return {"encoding": "base64", "content": base64.b64encode(index.read_bytes()).decode()}
        if "/pulls?" in resource:
            return [{"html_url": "https://github.com/Azure/azure-cli-extensions/pull/123"}]
        if "/compare/" in resource:
            return {
                "ahead_by": 2 if unrelated == "commit" else 1,
                "files": [{"filename": "other.py" if unrelated == "file" else "src/index.json"}],
                "commits": [{"parents": [{"sha": "c" * 40}]}],
                "merge_base_commit": {"sha": "c" * 40},
            }
        raise AssertionError(resource)

    monkeypatch.setattr(release, "github", github)
    if unrelated:
        with pytest.raises(ValueError, match="unrelated commits or files"):
            release.index_pull_request(directory, receipt, work, directory.parent / "publication.json")
    else:
        assert release.index_pull_request(
            directory, receipt, work, directory.parent / "publication.json")["status"] == "review-required"


def test_index_existing_version_cannot_point_elsewhere(index_context, monkeypatch):
    directory, receipt, work, index, entry = index_context
    before = release.read(index)
    before["extensions"]["azure-iot"].append({**entry, "sha256Digest": "wrong"})
    release.write(index, before)
    monkeypatch.setattr(release, "github_contents", Mock(return_value=index.read_bytes()))
    monkeypatch.setattr(release, "github", Mock(side_effect=[
        {"fork": True, "parent": {"full_name": release.INDEX_REPOSITORY}}, {"object": {"sha": "c" * 40}},
    ]))
    with pytest.raises(ValueError, match="conflicting metadata"):
        release.index_pull_request(directory, receipt, work, directory.parent / "publication.json")


def test_large_index_content_uses_blob_api(monkeypatch):
    data = b'{"extensions": {}}'
    mocked = Mock(side_effect=[
        {"encoding": "none", "sha": "blob-sha", "content": ""},
        {"encoding": "base64", "content": base64.b64encode(data).decode()},
    ])
    monkeypatch.setattr(release, "github", mocked)
    assert release.github_contents("test/repo", "main") == data
    assert mocked.call_args_list[-1].args == ("repos/test/repo/git/blobs/blob-sha",)


def test_existing_index_branch_can_be_reused_after_unrelated_main_updates(monkeypatch):
    before = {"extensions": {"azure-iot": [], "other": []}}
    entry = {"metadata": {"version": "1.1.0b1"}, "sha256Digest": "a" * 64}
    after = deepcopy(before)
    after["extensions"]["azure-iot"] = [entry]
    monkeypatch.setattr(release, "github", Mock(return_value={
        "ahead_by": 1, "behind_by": 3, "files": [{"filename": "src/index.json"}],
        "commits": [{"parents": [{"sha": "base-sha"}]}], "merge_base_commit": {"sha": "base-sha"},
    }))
    monkeypatch.setattr(release, "github_contents", Mock(return_value=json.dumps(before).encode()))
    release.verify_existing_index_branch("test-bot/azure-cli-extensions", "release/azure-iot-1.1.0b1",
                                         json.dumps(after).encode(), entry)
    after["extensions"]["other"].append({"unrelated": True})
    with pytest.raises(ValueError, match="more than"):
        release.verify_existing_index_branch("test-bot/azure-cli-extensions", "release/azure-iot-1.1.0b1",
                                             json.dumps(after).encode(), entry)


def test_existing_index_branch_unrelated_files_are_rejected(monkeypatch):
    monkeypatch.setattr(release, "github", Mock(return_value={
        "ahead_by": 1, "files": [{"filename": "other.py"}],
        "commits": [{"parents": [{"sha": "base-sha"}]}], "merge_base_commit": {"sha": "base-sha"},
    }))
    with pytest.raises(ValueError, match="unrelated commits or files"):
        release.verify_existing_index_branch("test-bot/azure-cli-extensions", "release/test", b"{}", {})


def test_api_does_not_retry_writes_or_follow_redirects(monkeypatch):
    opener = Mock()
    opener.open.side_effect = HTTPError("https://api.github.com/test", 503, "unavailable", {}, None)
    monkeypatch.setattr(release, "build_opener", Mock(return_value=opener))
    with pytest.raises(RuntimeError, match="no automatic write retry"):
        release.api("https://api.github.com/test", "offline-placeholder", method="POST", data={})
    opener.open.assert_called_once()
    assert release.NoRedirect().redirect_request(None, None, 302, "", {}, "https://other.invalid") is None


def all_stages():
    pipeline = yaml.safe_load((ROOT / ".azure-devops/release.yml").read_text(encoding="utf-8"))
    template = yaml.safe_load((ROOT / ".azure-devops/templates/release-stages.yml").read_text(encoding="utf-8"))
    stages = [template["stages"][0]]
    for group in template["stages"][1:]:
        stages.extend(next(iter(group.values())))
    return pipeline, {stage["stage"]: stage for stage in stages}


def test_yaml_is_manual_validate_by_default_and_never_continues_on_error():
    pipeline, stages = all_stages()
    assert pipeline["trigger"] == "none"
    assert pipeline["pr"] == "none"
    assert pipeline["parameters"][0]["default"] == "Validate"
    assert {parameter["name"] for parameter in pipeline["parameters"]} == {
        "mode", "sourceBranch", "createIndexPr", "regions", "skipIntegrationTests", "uploadWheelToBlob",
    }
    assert "RELEASE_SOURCE_COMMIT" not in json.dumps(stages["Resolve"])
    assert set(stages) == {
        "Resolve", "Build", "Unit", "Security", "CommandLint", "IndexCompatibility", "Integration", "Upload", "Publish",
    }
    text = json.dumps(stages)
    assert "continueOnError" not in text
    assert "azure/login" not in text
    assert "ADO_PAT" not in text


def test_yaml_preserves_all_twelve_unit_style_combinations():
    _, stages = all_stages()
    template = yaml.safe_load((ROOT / ".azure-devops/templates/release-unit.yml").read_text(encoding="utf-8"))
    assert "$(" not in template["jobs"][0]["displayName"]
    matrix = template["jobs"][0]["strategy"]["matrix"]
    assert all(name == "py" + leg["python"].replace(".", "") for name, leg in matrix.items())
    assert {(job["parameters"]["platform"], leg["python"])
            for job in stages["Unit"]["jobs"] for leg in matrix.values()} == {
        (image, version) for image in ("Linux", "Windows", "MacOS")
        for version in ("3.10", "3.11", "3.12", "3.13")
    }
    steps = template["jobs"][0]["steps"]
    commands = [step["script"] for step in steps if "script" in step]
    assert any(script.startswith("tox run --skip-pkg-install") for script in commands)
    for script in commands:
        if script.startswith("tox run"):
            assert 'testenv:python-azcur-unit.pass_env+=PIP_*' in script
            assert 'testenv:lint.pass_env+=PIP_*' in script


def test_yaml_selects_compliant_images_and_windows_source_analysis():
    pipeline, stages = all_stages()
    linux = {
        "name": "iotupx-1espt-release-probe", "image": "iotupx-1espt-ubuntu2404", "os": "linux",
    }
    windows = {
        "name": "iotupx-1espt-release-probe", "image": "iotupx-1espt-windows2025", "os": "windows",
    }
    parameters = pipeline["extends"]["parameters"]
    assert parameters["pool"] == linux
    assert parameters["sdl"]["sourceAnalysisPool"] == windows
    assert "containers" not in parameters
    template = yaml.safe_load((ROOT / ".azure-devops/templates/release-unit.yml").read_text(encoding="utf-8"))
    job = template["jobs"][0]
    assert job["${{ if eq(parameters.platform, 'Linux') }}"] == {"pool": linux}
    assert job["${{ if eq(parameters.platform, 'Windows') }}"] == {"pool": windows}
    assert job["${{ if eq(parameters.platform, 'MacOS') }}"]["pool"] == {
        "name": "Azure Pipelines", "image": "macOS-15", "os": "macOS",
    }
    assert stages["Security"]["jobs"][0]["pool"] == windows
    assert "container" not in stages["Security"]["jobs"][0]


def test_yaml_publication_requires_explicit_mode_and_waiver_only_removes_integration():
    pipeline, stages = all_stages()
    parameters = {parameter["name"]: parameter for parameter in pipeline["parameters"]}
    order = [parameter["name"] for parameter in pipeline["parameters"]]
    region_index = order.index("regions")
    assert order[region_index + 1:region_index + 4] == [
        "uploadWheelToBlob", "skipIntegrationTests", "createIndexPr",
    ]
    assert parameters["skipIntegrationTests"]["default"] is False
    assert parameters["mode"]["values"] == ["Validate", "Draft", "Release"]
    assert parameters["uploadWheelToBlob"]["default"] is False
    assert pipeline["variables"]["RELEASE_UPLOAD_WHEEL_TO_BLOB"] == "${{ parameters.uploadWheelToBlob }}"
    assert pipeline["extends"]["parameters"]["stages"][0]["parameters"]["uploadWheelToBlob"] == (
        "${{ parameters.uploadWheelToBlob }}"
    )
    assert pipeline["variables"]["RELEASE_SKIP_INTEGRATION_TESTS"] == "${{ parameters.skipIntegrationTests }}"
    assert pipeline["extends"]["parameters"]["stages"][0]["parameters"]["skipIntegrationTests"] == (
        "${{ parameters.skipIntegrationTests }}"
    )
    template = yaml.safe_load((ROOT / ".azure-devops/templates/release-stages.yml").read_text(encoding="utf-8"))
    assert list(template["stages"][-2]) == [
        "${{ if and(eq(parameters.mode, 'Validate'), parameters.uploadWheelToBlob) }}"
    ]
    assert list(template["stages"][-3]) == [
        "${{ if not(parameters.skipIntegrationTests) }}"
    ]
    publication = template["stages"][-1]
    assert list(publication) == ["${{ if in(parameters.mode, 'Draft', 'Release') }}"]
    assert [stage["stage"] for stage in next(iter(publication.values()))] == ["Publish"]
    nonpublishing = json.dumps(template["stages"][:-1])
    assert "aziotcli_release_publish" not in nonpublishing
    assert "IndexPrGitHubPat" not in nonpublishing
    assert "INDEX_FORK_REPOSITORY" not in nonpublishing
    assert "Integration" not in stages["Publish"]["dependsOn"]
    assert "dependencies.Integration" not in stages["Publish"]["condition"]


def test_yaml_upload_uses_only_storage_wif_and_frozen_verified_artifacts():
    _, stages = all_stages()
    stage = stages["Upload"]
    assert stage["dependsOn"] == stages["Publish"]["dependsOn"]
    assert "refs/heads/dev" in stage["condition"]
    assert release.REPOSITORY in stage["condition"]
    assert "dependencies.Integration" not in stage["condition"]
    assert "group" not in stage["variables"]
    job = stage["jobs"][0]
    context = job["templateContext"]
    assert context["type"] == "releaseJob" and context["isProduction"]
    assert {item["artifactName"] for item in context["inputs"]} == {"release-candidate", "release-tooling"}
    upload_steps = yaml.safe_load((ROOT / ".azure-devops/templates/release-upload.yml").read_text())["steps"]
    assert job["steps"][-1] == {
        "template": "release-upload.yml", "parameters": {
            "mode": "${{ parameters.mode }}", "sourceBranch": "${{ parameters.sourceBranch }}",
            "uploadWheelToBlob": "${{ parameters.uploadWheelToBlob }}",
        },
    }
    publish_steps = stages["Publish"]["jobs"][0]["steps"]
    upload_index = next(i for i, step in enumerate(publish_steps) if "${{ if parameters.uploadWheelToBlob }}" in step)
    assert publish_steps[upload_index]["${{ if parameters.uploadWheelToBlob }}"] == [job["steps"][-1]]
    assert publish_steps[upload_index + 1]["displayName"] == "Mint GitHub App token"
    assert publish_steps[upload_index + 2]["displayName"] == "Stage draft or publish release"
    assert publish_steps[upload_index + 2].get("condition", "succeeded()") == "succeeded()"
    for name in ("Upload", "Publish"):
        assert "outputs" not in stages[name]["jobs"][0]["templateContext"]
    for steps, filename in ((upload_steps, "blob-upload.json"), (publish_steps, "release.json")):
        receipt = next(step for step in steps if "task.uploadfile" in step.get("bash", ""))
        assert receipt["env"]["RELEASE_RECEIPT"] == "$(Agent.TempDirectory)/publication/" + filename
        assert 'if [ ! -s "$RELEASE_RECEIPT" ]' in receipt["bash"]
        assert "task.logissue type=error" in receipt["bash"] and "exit 1" in receipt["bash"]
        assert receipt.get("condition", "succeeded()") == "succeeded()"
    assert next(i for i, step in enumerate(publish_steps) if "task.uploadfile" in step.get("bash", "")) < next(
        i for i, step in enumerate(publish_steps) if "${{ if parameters.createIndexPr }}" in step
    )
    assert [step["checkout"] for step in job["steps"] if "checkout" in step] == ["none"]
    task = upload_steps[0]
    assert task["inputs"]["azureSubscription"] == "sc-cli-release-storage"
    assert task["inputs"]["visibleAzLogin"] is False
    assert 'release-tooling/release_pipeline.py" upload' in task["inputs"]["inlineScript"]
    assert task["env"]["RELEASE_MODE"] == "${{ parameters.mode }}"
    assert task["env"]["RELEASE_UPLOAD_WHEEL_TO_BLOB"] == "${{ parameters.uploadWheelToBlob }}"
    assert "blob-upload.json" in task["inputs"]["inlineScript"]
    assert task.get("condition", "succeeded()") == "succeeded()"
    assert not task.get("continueOnError", False)
    assert "RELEASE_GITHUB_TOKEN" not in task["env"]
    for forbidden in ("IndexPrGitHubPat", "RELEASE_GITHUB_TOKEN", "aziotcli_release_publish", "ManualValidation",
                      "environment", "pip install", "git clone", "--prepared"):
        assert forbidden not in json.dumps(stage) + json.dumps(upload_steps)
    build = stages["Build"]["jobs"][0]["steps"]
    condition = "${{ if and(eq(parameters.mode, 'Validate'), parameters.uploadWheelToBlob) }}"
    preparation = next(step[condition] for step in build if condition in step)
    assert len(preparation) == 1 and "prepare-upload" in preparation[0]["script"]
    assert "prepare-publication" not in json.dumps(preparation)


def test_publish_uses_a_scoped_github_app_token_and_revokes_it():
    steps = all_stages()[1]["Publish"]["jobs"][0]["steps"]
    names = [step.get("displayName") for step in steps]
    assert names.count("Stage draft or publish release") == 1
    mint = steps[names.index("Mint GitHub App token")]
    publish = steps[names.index("Stage draft or publish release")]
    revoke = steps[names.index("Revoke GitHub App token")]
    assert names.index("Mint GitHub App token") + 1 == names.index("Stage draft or publish release")
    assert names.index("Retain publication receipt in task logs") < names.index("Revoke GitHub App token")
    assert mint["task"] == "AzureCLI@2"
    assert mint["inputs"]["azureSubscription"] == "sc-cli-release-storage"
    assert mint["inputs"]["visibleAzLogin"] is False
    assert mint.get("condition", "succeeded()") == "succeeded()"
    assert mint["env"] == {
        "APP_CLIENT_ID": "$(ReleaseAppClientId)", "KV_NAME": "$(ReleaseAppKeyVault)",
        "KV_KEY": "$(ReleaseAppKeyName)",
    }
    script = mint["inputs"]["inlineScript"]
    owner, name = release.REPOSITORY.split("/")
    assert f"$api/repos/{owner}/{name}/installation" in script
    assert '-d \'{"repositories":["' + name + '"],"permissions":{"contents":"write","workflows":"write"}}\'' in script
    assert '/sign?api-version=7.4"' in script and '"alg":"RS256"' in script
    assert "##vso[task.setvariable variable=GitHubAppToken;issecret=true]$tok" in script
    assert "set -x" not in script and "IndexPrGitHubPat" not in json.dumps(mint)
    assert publish["env"]["RELEASE_GITHUB_TOKEN"] == "$(GitHubAppToken)"
    assert revoke["condition"] == "always()"
    assert revoke["env"] == {"GH_APP_TOKEN": "$(GitHubAppToken)"}
    assert "-X DELETE" in revoke["bash"] and "https://api.github.com/installation/token" in revoke["bash"]
    assert "|| true" not in revoke["bash"] and "for attempt in 1 2 3" in revoke["bash"]
    assert "204|401) exit 0" in revoke["bash"]
    assert "##vso[task.complete result=SucceededWithIssues;]" in revoke["bash"]
    index = next(step for step in steps if "${{ if parameters.createIndexPr }}" in step)
    assert index["${{ if parameters.createIndexPr }}"][0]["env"]["RELEASE_GITHUB_TOKEN"] == "$(IndexPrGitHubPat)"
    assert "ReleaseGitHubToken" not in json.dumps(steps)


@pytest.mark.parametrize("name", ["Integration", "Upload", "Publish"])
def test_yaml_requires_every_dependency_to_succeed_not_skip_or_partial(name):
    _, stages = all_stages()
    stage = stages[name]
    for dependency in stage["dependsOn"]:
        if isinstance(dependency, dict):
            continue
        assert f"eq(dependencies.{dependency}.result, 'Succeeded')" in stage["condition"]
    assert "not(canceled())" in stage["condition"]


def test_yaml_exact_candidate_and_narrow_credential_mapping():
    _, stages = all_stages()
    outputs = stages["Build"]["jobs"][0]["templateContext"]["outputs"]
    assert {output["artifact"] for output in outputs} == {"release-candidate", "release-tooling"}
    assert all(output["output"] == "pipelineArtifact" and output.get("isProduction", True) for output in outputs)
    security = stages["Security"]["jobs"][0]["steps"]
    assert any("git checkout --detach" in step.get("pwsh", "") for step in security)
    scanner = next(step for step in security if step.get("task") == "MicrosoftSecurityDevOps@1")
    assert scanner["inputs"] == {
        "break": True, "publish": True, "artifactName": "release-security-$(System.JobAttempt)",
    }
    integration = stages["Integration"]["jobs"][0]["steps"]
    download = next(step for step in integration if step.get("task") == "DownloadPipelineArtifact@2")
    assert download["inputs"]["pipelineId"] == "$(integrationBuildId)"
    assert download["inputs"]["definition"] == "147"
    for name, stage in stages.items():
        if name != "Publish":
            assert "IndexPrGitHubPat" not in json.dumps(stage)
    assert "refs/heads/dev" in stages["Publish"]["condition"]
    assert stages["Publish"]["variables"][0] == {"group": "aziotcli_release_publish"}


def test_yaml_runs_one_frozen_child_independently_of_unit():
    pipeline, stages = all_stages()
    assert pipeline["variables"]["RELEASE_REGION"] == "${{ lower(replace(join(',', parameters.regions), ' ', '')) }}"
    job, = stages["Integration"]["jobs"]
    assert "$(" not in job["displayName"]
    assert "strategy" not in job
    assert stages["Unit"]["dependsOn"] == ["Resolve", "CommandLint"]
    assert stages["Integration"]["dependsOn"] == ["Resolve", "Build", "Security", "CommandLint", "IndexCompatibility"]
    assert "dependencies.Unit" not in stages["Integration"]["condition"]
    assert stages["Publish"]["dependsOn"] == ["Resolve", "Build", "Security", "CommandLint", "IndexCompatibility"]
    for name in ("Upload", "Publish"):
        assert "dependencies.Unit" not in stages[name]["condition"]
        assert "dependencies.Integration" not in stages[name]["condition"]
    assert job["timeoutInMinutes"] >= 9 * 60 + 7 * 60
    assert job["templateContext"]["outputs"][0]["artifact"] == "release-integration-$(System.JobAttempt)"
    assert "cohort" not in json.dumps(job).lower()


def test_yaml_extends_official_template_without_governance_bypasses():
    pipeline, stages = all_stages()
    assert pipeline["resources"]["repositories"] == [{
        "repository": "governedTemplates", "type": "git",
        "name": "1ESPipelineTemplates/1ESPipelineTemplates", "ref": "refs/tags/stable",
    }]
    assert pipeline["extends"]["template"] == "v1/1ES.Official.PipelineTemplate.yml@governedTemplates"
    assert "featureFlags" not in pipeline["extends"]["parameters"]
    assert "breakGlass" not in json.dumps(stages)
    assert "publish" not in {
        key for stage in stages.values() for job in stage["jobs"] for step in job.get("steps", []) for key in step
    }


def test_production_publication_consumes_scanned_artifacts_without_source_checkout():
    _, stages = all_stages()
    job = stages["Publish"]["jobs"][0]
    context = job["templateContext"]
    assert context["type"] == "releaseJob"
    assert context["isProduction"] is True
    assert {item["artifactName"] for item in context["inputs"]} == {"release-candidate", "release-tooling"}
    assert "outputs" not in context
    assert [step["checkout"] for step in job["steps"] if "checkout" in step] == ["none"]
    scripts = [step["script"] for step in job["steps"] if "script" in step]
    assert 'release-tooling/release_pipeline.py" publish' in scripts[-1]
    conditional = job["steps"][-1]
    assert list(conditional) == ["${{ if parameters.createIndexPr }}"]
    index = conditional["${{ if parameters.createIndexPr }}"][0]
    assert 'release-tooling/release_pipeline.py" index' in index["script"]
    assert index["env"]["RELEASE_CREATE_INDEX_PR"] == "${{ parameters.createIndexPr }}"
    assert not any("INDEX_FORK_REPOSITORY" in step.get("env", {}) for step in job["steps"])
    assert all("--prepared" in script for script in scripts)
    assert "pip install" not in json.dumps(job)
    assert "git clone" not in json.dumps(job)
    python = next(step for step in job["steps"] if step.get("task") == "UsePythonVersion@0")
    assert python["inputs"]["disableDownloadFromRegistry"] is True


def test_every_release_dependency_install_uses_native_feed_authentication():
    _, stages = all_stages()
    feed = yaml.safe_load((ROOT / ".azure-devops/templates/release-feed.yml").read_text(encoding="utf-8"))
    assert feed["steps"][0] == {
        "task": "PipAuthenticate@1", "displayName": "Authenticate feed",
        "inputs": {"artifactFeeds": "aziotcli/pip", "onlyAddExtraIndex": False},
    }
    for name in ("Build", "CommandLint", "IndexCompatibility"):
        steps = stages[name]["jobs"][0]["steps"]
        assert {"template": "release-feed.yml"} in steps
    unit = yaml.safe_load((ROOT / ".azure-devops/templates/release-unit.yml").read_text(encoding="utf-8"))
    assert {"template": "release-feed.yml"} in unit["jobs"][0]["steps"]
    assert "ReleaseAzureServiceConnection" not in json.dumps(stages)
    assert "ReleasePipFeedUrl" not in json.dumps(stages)
    condition = "${{ if not(and(eq(parameters.mode, 'Validate'), parameters.uploadWheelToBlob)) }}"
    preparation_steps = next(step[condition] for step in stages["Build"]["jobs"][0]["steps"] if condition in step)
    preparation = next(step for step in preparation_steps
                       if "prepare-publication" in step.get("bash", ""))
    assert '/publication-venv/bin/activate"' in preparation["bash"]
    assert "azdev==0.2.13" in preparation["bash"]


def test_interpreter_bootstrap_cannot_install_pip_before_feed_authentication():
    _, stages = all_stages()
    source = yaml.safe_load((ROOT / ".azure-devops/templates/release-source.yml").read_text(encoding="utf-8"))
    bootstrap = source["steps"][1]
    assert bootstrap["task"] == "UsePythonVersion@0"
    assert bootstrap["inputs"] == {"versionSpec": "3.13", "disableDownloadFromRegistry": True}
    assert {parameter["name"] for parameter in source["parameters"]} == {"sourceBranch"}
    unit = yaml.safe_load((ROOT / ".azure-devops/templates/release-unit.yml").read_text(encoding="utf-8"))
    for steps, version in (
        (unit["jobs"][0]["steps"], "$(python)"),
        (stages["IndexCompatibility"]["jobs"][0]["steps"], "3.14"),
    ):
        feed_index = next(index for index, step in enumerate(steps) if step.get("template") == "release-feed.yml")
        selection_index = next(index for index, step in enumerate(steps)
                               if step.get("task") == "UsePythonVersion@0")
        assert feed_index < selection_index
        assert steps[selection_index]["inputs"]["versionSpec"] == version


def test_command_linter_does_not_mix_unit_tooling_dependency_pins():
    _, stages = all_stages()
    steps = stages["CommandLint"]["jobs"][0]["steps"]
    script = next(step["bash"] for step in steps if "bash" in step)
    assert 'source "$AGENT_TEMPDIRECTORY/lint-venv/bin/activate"' in script
    assert "python -m pip install azdev==0.2.13" in script
    assert "dev_requirements" not in script
    assert "--no-deps" not in script
    assert "azdev linter --include-whl-extensions azure-iot --min-severity medium" in script
