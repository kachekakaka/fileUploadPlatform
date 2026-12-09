"""Pure-Python Bilibili configuration, capability, collection-name, and bridge validation tests."""

from dataclasses import replace
import json
from pathlib import Path
import sys

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import insert

from conftest import save_manifest
from upload_platform.adapters.bilibili.config import EngineConfig
from upload_platform.api.app import create_app
from upload_platform.application.service import Service
from upload_platform.application.submissions import version
from upload_platform.domain.core import Problem, uid
from upload_platform.execution.leases import ExecutionStore
from upload_platform.execution.runtime import Supervisor
from upload_platform.infrastructure import database as db


BUILD = "core-protocol-v1-fixture"


def make_capabilities(**overrides):
    base = {
        "protocol_version": 1,
        "engine_build_id": BUILD,
        "submit_api": "web",
        "upload_ready": True,
        "supports_self_only": True,
        "supports_hide_in_space": True,
        "verified_publish_modes": ["public", "self_only"],
        "verified_hide_in_space": True,
        "login_interaction": {
            "version": 1,
            "modes": ["terminal", "machine"],
            "image_type": "image/png",
        },
        "metadata_limits": {
            "title": 80,
            "part_title": 80,
            "description": 2000,
            "tag": 20,
            "tag_count": 10,
            "part_count": 100,
        },
    }
    base.update(overrides)
    return base


def make_fixture_engine(tmp_path, **cap_overrides):
    caps_file = tmp_path / "capabilities.json"
    caps = make_capabilities(**cap_overrides)
    caps_file.write_text(json.dumps(caps), encoding="utf-8")
    engine = EngineConfig(
        Path(sys.executable),
        BUILD,
        tmp_path / "private-engine",
        caps_file,
        True,
        (str(Path(__file__).parents[1] / "helpers/bilibili_fixture.py"),),
    )
    return engine, caps_file, caps


@pytest.fixture
def bilibili_api(config, tmp_path, work_factory, monkeypatch):
    engine, _, _ = make_fixture_engine(tmp_path)
    control = tmp_path / "control.json"
    control.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("BUE_FIXTURE_CONTROL", str(control))
    cfg = replace(config, bilibili=engine)
    database = db.Database(cfg)
    database.initialize()
    with database.transaction() as conn:
        conn.execute(
            insert(db.accounts).values(
                id=uid(),
                platform="bilibili",
                reference="bilibili:42",
                display_name="fixture",
                status="ACTIVE",
                concurrency_limit=3,
                remote_user_id="42",
                credential_reference="42-00000000-0000-0000-0000-000000000001.json",
            )
        )
    service = Service(database)

    def make_work(**options):
        directory, manifest = work_factory()
        manifest["work"]["tags"] = ["test"]
        for video in manifest["assets"]["videos"]:
            video.pop("subtitles", None)
        opts = {"category_id": 171, "copyright": 1, "publish_mode": "public", **options}
        for unit in manifest["upload_units"]:
            unit["targets"] = [{"platform": "bilibili", "account": "bilibili:42", "options": opts}]
        save_manifest(directory, manifest)
        return directory, manifest

    app = create_app(cfg, database, service)
    with TestClient(
        app, base_url=cfg.api_url, headers={"X-Upload-Platform-Client": "cli-v1"}
    ) as client:
        yield client, service, database, make_work
    database.close()


def post(client, path, body, key=None):
    return client.post("/api/v1" + path, json=body, headers={"Idempotency-Key": key or uid()})


def test_engine_config_rejects_test_engine_when_disallowed(tmp_path):
    engine, _, _ = make_fixture_engine(tmp_path)
    with pytest.raises(Problem, match="测试引擎"):
        replace(engine, allow_test_engine=False)


@pytest.mark.parametrize("raw_value", ["C:/legacy/allowlist.json", None], ids=["path", "null"])
def test_engine_config_rejects_retired_b18_allowlist_file(tmp_path, raw_value):
    _, caps_file, _ = make_fixture_engine(tmp_path)
    config_file = tmp_path / "engine.json"
    config_file.write_text(
        json.dumps(
            {
                "executable": sys.executable,
                "build_id": BUILD,
                "state_root": str(tmp_path / "private-engine"),
                "capabilities_file": str(caps_file),
                "allow_test_engine": True,
                "test_arguments": [str(Path(__file__).parents[1] / "helpers/bilibili_fixture.py")],
                "b18_allowlist_file": raw_value,
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(Problem, match="b18_allowlist_file.*已退役") as exc:
        EngineConfig.load(config_file)
    assert exc.value.code == "configuration"


@pytest.mark.parametrize(
    ("options", "permissions", "disabled", "error_code"),
    [
        (
            {"publish_mode": "self_only", "hide_in_space": True},
            {"allow_self_only": True, "allow_hide_in_space": True},
            {"upload_ready": False},
            "UNSUPPORTED_OPTION",
        ),
        (
            {"publish_mode": "self_only"},
            {},
            {"verified_publish_modes": ["public"]},
            "UNSUPPORTED_OPTION",
        ),
        (
            {"publish_mode": "self_only"},
            {"allow_self_only": True},
            {"supports_self_only": False},
            "UNSUPPORTED_OPTION",
        ),
        (
            {"hide_in_space": True},
            {"allow_hide_in_space": True},
            {"supports_hide_in_space": False},
            "UNSUPPORTED_OPTION",
        ),
        ({"hide_in_space": True}, {}, {"verified_hide_in_space": False}, "UNSUPPORTED_OPTION"),
        ({}, {}, {"engine_build_id": "different-fixture"}, "engine_incompatible"),
    ],
    ids=[
        "uploads-closed",
        "mode-not-verified",
        "private-unsupported",
        "hide-unsupported",
        "hide-not-verified",
        "wrong-build",
    ],
)
def test_ordinary_posting_checks_capabilities_at_each_stage(
    bilibili_api,
    monkeypatch,
    options,
    permissions,
    disabled,
    error_code,
):
    client, service, database, make_work = bilibili_api
    config = database.config
    deployment = replace(config.bilibili, **permissions)
    monkeypatch.setattr(database, "config", replace(config, bilibili=deployment))
    caps_file = database.config.bilibili.capabilities_file
    enabled_caps = caps_file.read_text(encoding="utf-8")
    disabled_caps = json.dumps({**json.loads(enabled_caps), **disabled})
    directory, manifest = make_work(**options)
    route = f"/works/{manifest['work']['id']}"
    registration = {"directory": str(directory), "manifest": manifest}

    def require_denial(path, body):
        response = post(client, path, body)
        assert response.status_code == 409 and response.json()["code"] == error_code, response.text

    caps_file.write_text(disabled_caps, encoding="utf-8")
    require_denial("/works", registration)
    assert client.get("/api/v1/works").json()["items"] == []

    caps_file.write_text(enabled_caps, encoding="utf-8")
    assert post(client, "/works", registration).status_code == 201
    caps_file.write_text(disabled_caps, encoding="utf-8")
    require_denial(f"{route}/preview", {})
    require_denial(f"{route}/submit", {})
    assert client.get("/api/v1/tasks").json()["items"] == []

    caps_file.write_text(enabled_caps, encoding="utf-8")
    response = post(client, f"{route}/submit", {})
    assert response.status_code == 201
    [created] = response.json()["tasks"]
    caps_file.write_text(disabled_caps, encoding="utf-8")
    store = ExecutionStore(database)
    store.register()
    Supervisor(store).execute(store.claim())
    denied = service.task(created["task_id"])
    assert denied["status"] == "FAILED" and denied["attempt"]["error"] == error_code
    assert denied["attempt"]["handed_off_at"] is None and denied["receipt"] is None


@pytest.mark.parametrize("name", [None, "  ", 42])
def test_invalid_collection_name_rejected(bilibili_api, name):
    client, _, _, make_work = bilibili_api
    directory, manifest = make_work()
    manifest["work"]["collection_name"] = name
    save_manifest(directory, manifest)
    path = directory / "upload.yaml"
    response = post(
        client,
        "/submissions",
        {
            "manifest_path": str(path),
            "asset_root": str(directory),
            "expected_version": version(path.read_bytes()),
        },
    )
    assert response.status_code == 422 and "collection_name" in response.text


def test_gui_bridge_rejects_browser_headers_import_and_legacy_engine(config, tmp_path):
    engine, caps_file, caps = make_fixture_engine(tmp_path)
    cfg = replace(config, bilibili=engine)
    app = create_app(cfg)
    with TestClient(
        app, base_url=cfg.api_url, headers={"X-Upload-Platform-Client": "gui-bridge-v1"}
    ) as client:
        for header in ({"Origin": "http://localhost"}, {"Sec-Fetch-Site": "same-origin"}):
            assert client.get("/api/v1/account-login-sessions", headers=header).status_code == 403
        rejected = post(client, "/account-login-sessions", {"import_file": "C:/private.json"})
        assert rejected.status_code == 422
        del caps["login_interaction"]
        caps_file.write_text(json.dumps(caps), encoding="utf-8")
        assert not client.get("/api/v1/system/capabilities").json()["gui_login"]["available"]
        assert post(client, "/account-login-sessions", {"platform": "bilibili"}).status_code == 409
