from __future__ import annotations

import io
import json
import threading
import time

from fastapi.testclient import TestClient

from patchdeck import main, update_engine
from patchdeck.models import ServiceConfig
from patchdeck.update_engine import DockerStatusSnapshot, registry_token

IMAGE = "ghcr.io/home-assistant/home-assistant:stable"
KEY = f"{IMAGE}|linux|amd64"
SERVICE = ServiceConfig(id="homeassistant", name="Home Assistant", image=IMAGE, release_notes="homeassistant")
client = TestClient(main.app)


def snapshot(installed: str, tagged: str, current_digest: str = "old", tag_digest: str = "new") -> DockerStatusSnapshot:
    def image(version: str, digest: str) -> dict:
        return {
            "Id": f"sha256:{digest}",
            "Labels": {"io.hass.version": version},
            "RepoDigests": [f"ghcr.io/home-assistant/home-assistant@sha256:{digest}"],
        }

    return DockerStatusSnapshot(
        containers={"homeassistant": {"ImageID": "running", "State": "running"}},
        images_by_id={"running": image(installed, current_digest)},
        images_by_ref={IMAGE: image(tagged, tag_digest)},
    )


def test_local_dashboard_never_waits_for_registry_release_notes_or_cli(monkeypatch) -> None:
    main.store.upsert_service(SERVICE)
    local = snapshot("2026.12.3", "2026.12.4")
    monkeypatch.setattr(update_engine, "docker_status_snapshot", lambda: local)

    def unexpected(*args, **kwargs):
        raise AssertionError("cached dashboard made a blocking request")

    monkeypatch.setattr(update_engine, "run_cmd", unexpected)
    monkeypatch.setattr(update_engine.urllib.request, "urlopen", unexpected)
    monkeypatch.setattr(update_engine, "latest_registry_version", unexpected)
    result = client.get("/api/status?cached=true").json()[0]
    assert result["current_version"] == "2026.12.3"
    assert result["latest_version"] == "2026.12.4"
    assert result["update_available"]
    assert result["registry_status"] == "pending"
    assert not main.engine.registry_cache_file.exists()
    assert not main.engine.release_cache_file.exists()

    monkeypatch.setattr(update_engine, "docker_status_snapshot", lambda: None)
    result = client.get("/api/status?cached=true").json()[0]
    assert result["registry_status"] == "pending"
    assert not result["update_available"]
    assert result["state"] == "unknown"


def test_pending_remote_update_is_cached_until_the_local_tag_changes(monkeypatch) -> None:
    main.store.upsert_service(SERVICE.model_copy(update={"release_notes": None}))
    local = snapshot("2026.12.3", "2026.12.3", tag_digest="old")
    monkeypatch.setattr(update_engine, "docker_status_snapshot", lambda: local)
    calls = []

    def latest(image, *_):
        calls.append(image)
        return "2026.12.4", "sha256:new"

    monkeypatch.setattr(update_engine, "latest_registry_version", latest)
    for path in ("/api/status", "/api/status?cached=true", "/api/status"):
        row = client.get(path).json()[0]
        assert row["update_available"] and row["registry_status"] == "fresh"
        assert row["latest_version"] == "2026.12.4"
        assert row["registry_checked_at"]
    assert calls == [IMAGE]

    local = snapshot("2026.12.4", "2026.12.4", current_digest="new")
    assert not client.get("/api/status").json()[0]["update_available"]
    assert calls == [IMAGE, IMAGE]


def test_single_check_forces_only_the_requested_service(monkeypatch) -> None:
    main.store.upsert_service(SERVICE.model_copy(update={"release_notes": None}))
    main.store.upsert_service(ServiceConfig(id="disabled", name="Hidden", enabled=False))
    main.store.upsert_service(ServiceConfig(id="other", name="Other", image="example/other:latest"))
    local = snapshot("2026.12.3", "2026.12.3", tag_digest="old")
    monkeypatch.setattr(update_engine, "docker_labels_for_container",
                        lambda name: update_engine.docker_status_from_snapshot(local, name)[:2])
    monkeypatch.setattr(update_engine, "docker_container_state", lambda name: "running")
    monkeypatch.setattr(update_engine, "docker_image_details",
                        lambda image: update_engine.docker_image_from_snapshot(local, image))
    calls = []
    monkeypatch.setattr(update_engine, "latest_registry_version",
                        lambda image, *_: calls.append(image) or ("2026.12.4", "sha256:new"))
    for query in ("", "", "?refresh=true"):
        result = client.get("/api/services/homeassistant/status" + query).json()
        assert (result["current_version"], result["latest_version"]) == ("2026.12.3", "2026.12.4")
    assert calls == [IMAGE, IMAGE]
    for service_id in ("missing", "disabled"):
        assert client.get(f"/api/services/{service_id}/status").status_code == 404


def test_rebuild_or_missing_remote_label_never_repeats_installed_version(monkeypatch) -> None:
    local = snapshot("2026.12.3", "2026.12.3", tag_digest="old")
    for label in (None, "2026.12.3"):
        monkeypatch.setattr(update_engine, "latest_registry_version", lambda *_, version=label: (version, "sha256:new"))
        status = main.engine.service_status(SERVICE.model_copy(update={"release_notes": None}),
                                            docker_snapshot=local, force_registry_refresh=True)
        assert status.update_available
        assert status.current_version == "2026.12.3"
        assert status.latest_version == "sha256:new"


def test_registry_failure_does_not_restore_outdated_tag_on_second_read(monkeypatch) -> None:
    main.engine.registry_cache_file.write_text(json.dumps({
        KEY: {"label": "2026.12.2", "digest": "sha256:old", "refreshed_at": int(time.time())}
    }))
    monkeypatch.setattr(update_engine, "latest_registry_version", lambda *_: (None, None))
    for _ in range(2):
        assert main.engine.cached_latest_image_info(IMAGE, known_local_digest="sha256:new") == (None, None)


def test_image_checks_merge_concurrent_cache_writes_and_isolate_bad_service(monkeypatch) -> None:
    for service_id in ("first", "second", "broken"):
        main.store.upsert_service(ServiceConfig(id=service_id, name=service_id, image=f"example/{service_id}"))
    local = snapshot("1", "1")
    monkeypatch.setattr(update_engine, "docker_status_snapshot", lambda: local)
    monkeypatch.setattr(update_engine, "docker_status_from_snapshot", lambda *_: ({}, {}, "running"))
    monkeypatch.setattr(update_engine, "docker_image_from_snapshot", lambda *_: ({}, {}))

    def registry(image, *_):
        if image == "example/broken":
            raise ValueError("Malformed manifest")
        time.sleep(0.01)
        return "2", "sha256:latest"

    monkeypatch.setattr(update_engine, "latest_registry_version", registry)
    statuses = main.engine.statuses()
    assert [item.registry_status for item in statuses] == ["fresh", "fresh", "unavailable"]
    assert set(json.loads(main.engine.registry_cache_file.read_text())) == {
        "example/first|linux|amd64", "example/second|linux|amd64",
    }


def test_cached_dashboard_stays_responsive_during_forced_check(monkeypatch) -> None:
    main.store.upsert_service(SERVICE.model_copy(update={"release_notes": None}))
    local = snapshot("2026.12.3", "2026.12.4")
    monkeypatch.setattr(update_engine, "docker_status_snapshot", lambda: local)
    started, release = threading.Event(), threading.Event()

    def registry(*_):
        started.set()
        release.wait(5)
        return "2026.12.4", "sha256:new"

    monkeypatch.setattr(update_engine, "latest_registry_version", registry)
    worker = threading.Thread(target=main.engine.statuses, args=(True,))
    worker.start()
    try:
        assert started.wait(1)
        assert main.engine.statuses(cached_only=True)[0].latest_version == "2026.12.4"
        assert worker.is_alive()
    finally:
        release.set()
        worker.join(timeout=1)


def test_lscr_uses_public_ghcr_token(monkeypatch) -> None:
    requests = []

    def open_token(request, timeout):
        requests.append(request.full_url)
        return io.BytesIO(b'{"token": "public"}')

    monkeypatch.setattr(update_engine.urllib.request, "urlopen", open_token)
    assert registry_token("lscr.io", "linuxserver/radarr", main.engine.audit) == "public"
    assert requests == ["https://ghcr.io/token?service=ghcr.io&scope=repository:linuxserver/radarr:pull"]


def test_local_patchdeck_build_does_not_offer_older_upstream_release(monkeypatch) -> None:
    service = ServiceConfig(id="patchdeck", name="Patchdeck", image="ghcr.io/bxjrke/patchdeck:main")
    local = snapshot("0.10.0", "0.10.0", tag_digest="old")
    local.containers["patchdeck"] = local.containers.pop("homeassistant")
    local.images_by_ref[service.image] = local.images_by_ref.pop(IMAGE)
    for image in [*local.images_by_id.values(), *local.images_by_ref.values()]:
        image["RepoDigests"] = ["ghcr.io/bxjrke/patchdeck@sha256:old"]
    for version, available in [("0.9.9", False), ("0.10.0", True), ("0.10.1", True)]:
        monkeypatch.setattr(update_engine, "latest_registry_version", lambda *_, v=version: (v, "sha256:new"))
        status = main.engine.service_status(service, docker_snapshot=local, force_registry_refresh=True)
        assert status.update_available is available
