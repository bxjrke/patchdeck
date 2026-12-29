from __future__ import annotations

import json
import threading
import time

from fastapi.testclient import TestClient

from patchdeck import api, docker_import, main, update_engine
from patchdeck.models import AdapterKind, ServiceConfig, ServiceStatus, Settings
from patchdeck.store import JsonStore
from patchdeck.update_engine import service_update_enabled

client = TestClient(main.app, headers={"X-Patchdeck-Request": "1"})


def container(name, number, *, image="app:latest", state="running", compose="web"):
    return {
        "Id": f"{number:012x}" + "b" * 52,
        "Names": ["/" + name],
        "Image": image,
        "State": state,
        "Labels": {"com.docker.compose.service": compose} if compose else {},
    }


def inventory(monkeypatch, rows):
    def get(path, socket_path):
        assert path == "/containers/json?all=1"
        return rows

    monkeypatch.setattr(docker_import, "docker_get", get)


def test_all_adds_once_with_no_install_rights_or_external_downloads(tmp_path, monkeypatch):
    prior = ServiceConfig(id="photos", name="My title", container="photos-api", image="custom:tag", update_enabled=True)
    main.store.upsert_service(prior)
    rows = [container("photos-api", 1), container("photos", 2), container("media-web-1", 3),
            container("a", 4, compose=None, state="exited"), container("patchdeck-self-update-helper-123", 5),
            container("db.web", 6), container("db-web", 7), container("x" * 75, 8), container("x" * 74 + "y", 9)]
    inventory(monkeypatch, rows)
    monkeypatch.setattr(api, "cache_service_icon", lambda *_: (_ for _ in ()).throw(AssertionError()))
    assert not client.get("/api/settings").json()["docker_auto_sync"]
    assert TestClient(main.app).post("/api/import/docker/all").status_code == 403
    scan = client.get("/api/import/docker").json()
    assert [s["name"] for s in scan if s["already_configured"]] == ["photos-api"]
    revision = main.store.services_revision
    result = client.post("/api/import/docker/all").json()
    assert result == {"total": 8, "added": 7, "refreshed": 0, "removed": 0, "excluded": 0}
    assert main.store.services_revision == revision + 1
    assert client.post("/api/import/docker/all").json()["added"] == 0
    assert main.store.services_revision == revision + 1
    assert client.get("/api/update-queue").json()["services_revision"] == revision + 1
    assert all(c["already_configured"] for c in client.get("/api/import/docker").json())
    assert client.post("/api/import/docker/" + rows[0]["Id"][:12]).status_code == 409
    reloaded = JsonStore(tmp_path)
    assert reloaded.get_service("photos") == prior
    assert len(reloaded.list_services()) == 8
    for service in reloaded.list_services():
        if service.id != "photos":
            assert not service_update_enabled(service)
            assert client.post(f"/api/services/{service.id}/update").status_code == 403


def test_auto_sync_removes_missing_docker_services_only_and_saves_snapshot(tmp_path, monkeypatch):
    main.store.upsert_service(ServiceConfig(id="patchdeck", name="Patchdeck", container="self"))
    main.store.upsert_service(ServiceConfig(id="custom", name="Custom", container="local", adapter=AdapterKind.CUSTOM))
    main.store.upsert_service(ServiceConfig(id="other", name="Other"))
    main.store.upsert_service(ServiceConfig(id="old", name="Old", container="removed"))
    rows = [container("cache", 11), container("db", 12), container("temporary", 13)]
    inventory(monkeypatch, rows)
    assert main.engine.sync_docker().removed == 0
    service = main.store.get_service("cache")
    main.store.upsert_service(service.model_copy(update={"name": "Custom title", "update_enabled": True}))
    rows[:] = [container("cache", 15, image="app:v2"), container("db", 12, state="exited"), container("new", 17)]
    assert main.engine.sync_docker(automatic=True).added == 0
    assert main.store.get_service("temporary")
    client.patch("/api/settings", json={"docker_auto_sync": True}).raise_for_status()
    result = main.engine.sync_docker(automatic=True)
    assert result.added == 1 and result.removed == 2 and result.refreshed == 1
    assert set(result.removed_ids) == {"old", "temporary"}
    assert {s["id"] for s in client.get("/api/services").json()} == {"cache", "db", "new", "patchdeck", "custom", "other"}
    assert JsonStore(tmp_path).get_service("old") is None
    assert "temporary" in {s["id"] for s in json.loads((tmp_path / "services.before-docker-sync.json").read_text())}
    saved = main.store.get_service("cache")
    assert (saved.name, saved.image, saved.update_enabled) == ("Custom title", "app:v2", True)
    assert main.engine.sync_docker(automatic=True).removed == 0
    assert client.delete("/api/services/new").status_code == 204
    assert JsonStore(tmp_path).get_settings().docker_sync_excluded == ["new"]
    assert main.engine.sync_docker(automatic=True).excluded == 1
    assert not main.store.get_service("new")
    assert main.engine.sync_docker().added == 1


def test_invalid_or_failed_scan_never_prunes_or_partially_commits(monkeypatch):
    main.store.patch_settings({"docker_auto_sync": True})
    prior = ServiceConfig(id="safe", name="Safe", container="preserve-me")
    main.store.upsert_service(prior)
    for invalid in [None, {}, [container("added", 3), {}], [{"Id": "123", "Names": []}]]:
        inventory(monkeypatch, invalid)
        assert client.post("/api/import/docker/all").status_code == 503
        assert main.store.list_services() == [prior]


def test_setting_changed_during_scan_and_concurrent_manual_edits_are_respected(monkeypatch):
    main.store.patch_settings({"docker_auto_sync": True})
    prior = ServiceConfig(id="existing", name="Preserve me", container="keep")

    def get(path, socket_path):
        main.store.upsert_service(prior)
        main.store.patch_settings({"docker_auto_sync": False})
        return [container("candidate", 2)]

    monkeypatch.setattr(docker_import, "docker_get", get)
    assert not main.engine.sync_docker(automatic=True).added
    assert main.store.list_services() == [prior]


def test_background_sync_wakes_retries_and_stops(monkeypatch):
    calls = []
    first = threading.Event()
    retry = threading.Event()
    rows = [container("new", 5)]

    def get(path, socket_path):
        calls.append(path)
        if len(calls) == 1:
            first.set()
            raise OSError("Docker unavailable")
        retry.set()
        return rows

    monkeypatch.setattr(update_engine, "DOCKER_SYNC_INTERVAL", 0.1)
    monkeypatch.setattr(docker_import, "docker_get", get)
    worker = threading.Thread(target=main.engine._docker_sync_loop)
    worker.start()
    try:
        assert not first.wait(0.15)
        client.patch("/api/settings", json={"docker_auto_sync": True}).raise_for_status()
        assert first.wait(1)
        assert retry.wait(2)
        deadline = time.monotonic() + 2
        while not main.engine.docker_sync_status.get("result") and time.monotonic() < deadline:
            time.sleep(0.01)
        assert main.store.get_service("new") is not None
        assert client.get("/api/import/docker/status").json()["result"]["total"] == 1
        client.patch("/api/settings", json={"docker_auto_sync": False}).raise_for_status()
        rows.clear()
        retry.clear()
        assert not retry.wait(0.25)
        assert main.store.get_service("new")
    finally:
        main.engine.stop_background_tasks()
        worker.join(timeout=1)
    assert not worker.is_alive()


def test_monitoring_only_does_not_offer_mqtt_install(monkeypatch):
    messages = []
    monkeypatch.setattr(update_engine, "mqtt_publish_batch", lambda _, batch, audit: messages.extend(batch))
    settings = Settings(mqtt_host="example", mqtt_enabled=True)
    update_engine.mqtt_publish_discovery(settings, [
        ServiceStatus(service_id="readonly"), ServiceStatus(service_id="manual", update_enabled=True),
    ], lambda *args, **kwargs: None)
    discovery = {json.loads(data)["unique_id"]: json.loads(data) for topic, data, _ in messages if topic.endswith("/config") and data}
    assert "command_topic" not in discovery["patchdeck_readonly"]
    assert discovery["patchdeck_manual"]["command_topic"] == "patchdeck/manual/command"
