import json
import threading
from pathlib import Path

from fastapi.testclient import TestClient

from patchdeck import __version__, docker_import, icon_cache, main, update_engine
from patchdeck import api as api_module
from patchdeck.assets import STATIC_ASSET_VERSION
from patchdeck.docker_import import icon_slug_for_service, preferred_icon_slug
from patchdeck.main import app
from patchdeck.models import ServiceConfig, ServiceStatus, Settings
from patchdeck.runtime import AppRuntime
from patchdeck.store import JsonStore
from patchdeck.update_engine import (
    UpdateEngine,
    UpdateRunResult,
    effective_settings,
    format_release_notes_url,
    mqtt_cleanup_messages,
    mqtt_enabled,
    mqtt_publish_discovery,
    run_self_update_helper,
)

client = TestClient(app, headers={"X-Patchdeck-Request": "1"})


def use_test_store(tmp_path, monkeypatch) -> JsonStore:
    test_store = JsonStore(tmp_path)
    test_engine = UpdateEngine(test_store)
    test_runtime = AppRuntime(store=test_store, engine=test_engine)
    monkeypatch.setattr(main, "store", test_store)
    monkeypatch.setattr(main, "engine", test_engine)
    monkeypatch.setattr(main, "runtime", test_runtime)
    monkeypatch.setattr(main.app.state, "runtime", test_runtime)
    return test_store


def test_healthz() -> None:
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_html_pages() -> None:
    index_response = client.get("/")
    settings_response = client.get("/settings")
    common_response = client.get("/static/common.js")
    home_js_response = client.get("/static/home.js")
    settings_js_response = client.get("/static/settings.js")
    for asset_response in (common_response, home_js_response, settings_js_response):
        assert asset_response.status_code == 200
    settings_source = settings_response.text + common_response.text + settings_js_response.text
    home_source = index_response.text + common_response.text + home_js_response.text

    assert index_response.status_code == 200
    assert 'id="docker-candidates"' not in home_source
    assert settings_response.status_code == 200
    assert "Update check interval" in settings_source
    assert "Update-Check-Intervall Minuten" not in settings_source
    assert "min" in settings_source
    assert 'id="mqtt-enabled" type="checkbox" role="switch"' in settings_source
    assert 'id="mqtt-fields"' in settings_source
    assert 'id="language"' in settings_source
    assert "Release notes source" in settings_source
    assert "Docker-Scan Importvorschläge" not in settings_source
    assert "Icon path" in settings_source
    assert "stores found files locally" in settings_source
    assert "Hinzufügen" not in settings_source
    assert "{version}" in settings_source
    assert 'let currentLanguage = \'en\';' in settings_source
    assert "/static/i18n/" in settings_source
    assert "const I18N = {};" in settings_source
    assert "Vorschauversion" not in settings_source
    assert "saveButton(\"saveExistingService" not in settings_source
    assert "cdn.simpleicons.org" not in settings_source
    assert "save-button" in settings_source
    assert 'data-save-action="settings"' not in settings_source
    assert 'id="settings-save-status"' in settings_source
    assert 'data-service-save-status=' in settings_source
    assert "function showSaveStatus(target, state, field = null)" in settings_source
    assert "function showSaveFeedback(field)" in settings_source
    assert "save-success" in settings_source
    assert "function retrySave(target)" in settings_source
    assert "saveExistingService(id, version)" in settings_source
    assert 'id="mqtt-state-label"' in settings_source
    assert "lucide" in settings_source
    assert "Docker Import" in settings_source
    assert 'data-action="import-all"' in settings_source
    assert 'id="docker-auto-sync" type="checkbox" role="switch"' in settings_source
    assert 'class="footer"' in settings_source
    assert 'data-i18n="footer"' not in settings_source
    assert 'aria-label="Patchdeck version"' in settings_source
    assert f"Patchdeck {__version__}" in settings_source
    assert f'/static/favicon.png?{STATIC_ASSET_VERSION}' in home_source
    assert f'/static/favicon.svg?{STATIC_ASSET_VERSION}' in home_source
    assert f'/static/apple-touch-icon.png?{STATIC_ASSET_VERSION}' in home_source
    assert '<img class="brand-logo"' not in home_source
    assert 'data-i18n="settings">Settings</span>' in home_source
    assert 'id="summary-state"' not in home_source
    assert 'id="refresh-status"' in home_source
    assert 'id="update-all"' in home_source
    assert 'button.hidden = count === 0' in home_source
    assert "count + ' ' + tr('updatesInstall')" in home_source
    assert 'data-lucide="refresh-cw"' in home_source
    assert 'data-i18n="refreshUpdates"' in home_source
    assert 'refreshAllServices()' in home_source
    assert "'/api/status?refresh=true'" in home_source
    assert "'/api/status?cached=true'" in home_source
    assert 'id="service-search"' in home_source
    assert 'data-action="retry-load"' in home_source
    assert 'spin-icon' in home_source
    assert "service.update_available ? 'download'" in home_source
    assert "'circle-alert' : 'check'" in home_source
    assert 'badge-action' in home_source
    assert 'version-link' in home_source
    assert 'Release Notes</a>' not in home_source
    assert 'repullCurrent' not in home_source
    assert "service-policy" not in settings_source
    assert "Konfigurieren" not in home_source
    assert 'data-action="preview-release-notes"' in settings_source
    assert "function previewReleaseNotes(selector)" in settings_source
    assert "releaseNotesPreviewInvalid" in settings_source
    assert "function waitForUpdateJob(jobId)" in home_source
    assert "function waitForUpdateJobs(jobIds)" in home_source
    assert "/api/update-queue" in home_source
    assert "/preview-update" not in home_source
    assert "function orderHomeServices(statuses, preserveOrder)" in home_source
    assert "await loadHome({preserveOrder: true})" in home_source
    assert "onclick=" not in settings_source + home_source
    assert "unpkg.com" not in settings_source + home_source
    assert "X-Patchdeck-Request" in common_response.text
    assert "/static/icons.svg" in common_response.text
    assert "mqtt_password" not in settings_js_response.text.split("if (mqttPasswordDirty)")[0].split("function readSettingsPayload()")[-1]


def test_static_icons() -> None:
    for path in ("/static/settings.svg", "/static/patchdeck.svg", "/static/favicon.svg"):
        response = client.get(path)

        assert response.status_code == 200
        assert "image/svg+xml" in response.headers["content-type"]


def test_png_favicons() -> None:
    for path in ("/static/favicon.png", "/static/apple-touch-icon.png"):
        response = client.get(path)

        assert response.status_code == 200
        assert "image/png" in response.headers["content-type"]


def test_i18n_assets() -> None:
    en_response = client.get("/static/i18n/en.json")
    de_response = client.get("/static/i18n/de.json")

    assert en_response.status_code == 200
    assert de_response.status_code == 200
    assert "application/json" in en_response.headers["content-type"]
    assert "application/json" in de_response.headers["content-type"]

    en = en_response.json()
    de = de_response.json()
    assert en["settings"] == "Settings"
    assert de["settings"] == "Einstellungen"
    assert en["updatesInstall"] == "updates to install"
    assert de["updatesInstall"] == "Updates installieren"
    assert en["changesSaved"] == "Changes saved."
    assert de["changesSaved"] == "Änderungen gespeichert."
    assert set(en) == set(de)
    assert "Hinzufügen" not in client.get("/settings").text


def test_service_crud(tmp_path, monkeypatch) -> None:
    use_test_store(tmp_path, monkeypatch)
    payload = {
        "id": "homeassistant",
        "name": "Home Assistant",
        "adapter": "docker",
        "enabled": True,
        "update_policy": "manual",
        "container": "homeassistant",
        "icon_slug": "homeassistant",
        "logo_url": "https://example.test/homeassistant.svg",
    }

    put_response = client.put("/api/services/homeassistant", json=payload)
    assert put_response.status_code == 200

    list_response = client.get("/api/services")
    assert list_response.status_code == 200
    assert list_response.json()[0]["id"] == "homeassistant"

    status_response = client.get("/api/status")
    assert status_response.status_code == 200
    assert status_response.json()[0]["service_id"] == "homeassistant"
    assert status_response.json()[0]["icon_slug"] == "homeassistant"


def test_service_refresh_from_docker(tmp_path, monkeypatch) -> None:
    use_test_store(tmp_path, monkeypatch)

    def fake_download_icon(icon_dir: Path, slug: str) -> Path:
        icon_dir.mkdir(parents=True, exist_ok=True)
        target = icon_dir / f"{slug}.svg"
        target.write_text("<svg xmlns='http://www.w3.org/2000/svg'/>", encoding="utf-8")
        return target

    monkeypatch.setattr(icon_cache, "download_icon", fake_download_icon)
    main.store.upsert_service(ServiceConfig(id="bazarr", name="Bazarr", container="bazarr"))

    def fake_service_from_container(container: str, base: ServiceConfig | None = None) -> ServiceConfig:
        assert container == "bazarr"
        assert base is not None
        return ServiceConfig(
            id=base.id,
            name=base.name,
            container="bazarr",
            image="lscr.io/linuxserver/bazarr:latest",
            compose_file="/srv/patchdeck/examples/media/docker-compose.yml",
            compose_project_dir="/srv/patchdeck/examples/media",
            compose_service="bazarr",
            icon_slug="bazarr",
        )

    monkeypatch.setattr(api_module, "service_from_container", fake_service_from_container)

    response = client.post("/api/services/bazarr/refresh")

    assert response.status_code == 200
    assert response.json()["image"] == "lscr.io/linuxserver/bazarr:latest"
    assert response.json()["compose_service"] == "bazarr"
    assert response.json()["icon_slug"] == "bazarr"


def test_filebrowser_icon_is_detected() -> None:
    assert icon_slug_for_service("filebrowser", "filebrowser/filebrowser:s6") == "filebrowser"


def test_grocy_icon_is_detected() -> None:
    assert icon_slug_for_service("Grocy", "lscr.io/linuxserver/grocy:latest") == "grocy"


def test_grocy_icon_is_available_for_existing_services(tmp_path, monkeypatch) -> None:
    use_test_store(tmp_path, monkeypatch)
    response = client.get("/api/icons/lookup/grocy")

    assert response.status_code == 200
    assert "image/svg+xml" in response.headers["content-type"]
    assert "<svg" in response.text


def test_icon_lookup_does_not_serve_files_outside_icon_directory(tmp_path, monkeypatch) -> None:
    use_test_store(tmp_path, monkeypatch)
    icon_dir = tmp_path / "icons"
    icon_dir.mkdir()
    outside = tmp_path / "private.svg"
    outside.write_text("private", encoding="utf-8")
    (icon_dir / "demo.svg").symlink_to(outside)

    assert client.get("/api/icons/lookup/demo").status_code == 404


def test_docker_import_enables_updates_with_compose(monkeypatch, compose_file) -> None:
    def fake_docker_get(path: str, socket_path: str = docker_import.DOCKER_SOCKET):
        assert path == "/containers/json?all=1"
        return [
            {
                "Id": "abcdef1234567890",
                "Names": ["/filebrowser"],
                "Image": "filebrowser/filebrowser:s6",
                "State": "running",
                "Labels": {
                    "com.docker.compose.service": "web",
                    "com.docker.compose.project.config_files": compose_file,
                },
            }
        ]

    monkeypatch.setattr(docker_import, "docker_get", fake_docker_get)

    candidates = docker_import.list_container_candidates([])

    assert candidates[0].suggested_service.update_enabled is True
    assert candidates[0].suggested_service.update_policy == "manual"
    assert candidates[0].suggested_service.icon_slug == "filebrowser"


def test_self_service_is_created_from_current_container(tmp_path, monkeypatch) -> None:
    test_store = use_test_store(tmp_path, monkeypatch)
    monkeypatch.setenv("HOSTNAME", "abc123")

    def fake_service_from_container(container: str, base: ServiceConfig | None = None) -> ServiceConfig:
        assert container == "abc123"
        assert base is not None
        return ServiceConfig(
            id=base.id,
            name=base.name,
            container="patchdeck",
            image="ghcr.io/bxjrke/patchdeck:main",
            compose_file="/srv/patchdeck/docker-compose.yml",
            compose_project_dir="/srv/patchdeck",
            compose_service="patchdeck",
            update_enabled=base.update_enabled,
            update_policy=base.update_policy,
        )

    monkeypatch.setattr(api_module, "service_from_container", fake_service_from_container)

    main.ensure_self_service()

    service = test_store.get_service("patchdeck")
    assert service is not None
    assert service.name == "Patchdeck"
    assert service.logo_url == f"/static/patchdeck.svg?{STATIC_ASSET_VERSION}"
    assert service.icon_slug is None
    assert service.update_enabled is True
    assert service.update_policy == "manual"
    assert service.compose_service == "patchdeck"
    assert service.release_notes == "https://github.com/bxjrke/patchdeck/releases"


def test_patchdeck_service_cannot_be_deleted(tmp_path, monkeypatch) -> None:
    test_store = use_test_store(tmp_path, monkeypatch)
    test_store.upsert_service(ServiceConfig(id="patchdeck", name="Patchdeck"))

    response = client.delete("/api/services/patchdeck")

    assert response.status_code == 403
    assert test_store.get_service("patchdeck") is not None


def test_update_queue_runs_services_strictly_in_order(tmp_path, monkeypatch, compose_file) -> None:
    store = JsonStore(tmp_path)
    engine = UpdateEngine(store)
    first = ServiceConfig(id="first-service", name="First", update_enabled=True, compose_file=compose_file, compose_service="web")
    second = first.model_copy(update={"id": "second-service", "name": "Second"})
    store.upsert_service(first)
    store.upsert_service(second)
    calls: list[str] = []
    done = threading.Event()

    def fake_perform(service: ServiceConfig, source: str) -> tuple[bool, str]:
        calls.append(service.id)
        if len(calls) == 2:
            done.set()
        return True, "Update completed."

    monkeypatch.setattr(engine, "perform_update", fake_perform)
    engine.enqueue_update(first, "test")
    engine.enqueue_update(second, "test")

    assert done.wait(2)
    assert calls == ["first-service", "second-service"]
    queue = engine.queue_snapshot()
    assert not queue["pending"]
    assert [job["state"] for job in queue["recent"][-2:]] == ["succeeded", "succeeded"]


def test_update_endpoint_queues_instead_of_running_inline(tmp_path, monkeypatch, compose_file) -> None:
    store = use_test_store(tmp_path, monkeypatch)
    service = ServiceConfig(id="queued-service", name="Queued", update_enabled=True, compose_file=compose_file, compose_service="web")
    store.upsert_service(service)
    queued: list[tuple[str, str]] = []

    def fake_enqueue(item: ServiceConfig, source: str):
        queued.append((item.id, source))
        return {"id": "job-1", "service_id": item.id, "state": "queued"}, True

    monkeypatch.setattr(main.engine, "enqueue_update", fake_enqueue)
    response = client.post("/api/services/queued-service/update", json={})

    assert response.status_code == 202
    assert response.json()["job"]["state"] == "queued"
    assert queued == [("queued-service", "web")]


def test_service_icon_is_cached_on_save(tmp_path, monkeypatch) -> None:
    use_test_store(tmp_path, monkeypatch)

    def fake_download_icon(icon_dir: Path, slug: str) -> Path:
        icon_dir.mkdir(parents=True, exist_ok=True)
        target = icon_dir / f"{slug}.svg"
        target.write_text("<svg xmlns='http://www.w3.org/2000/svg'/>", encoding="utf-8")
        return target

    monkeypatch.setattr(icon_cache, "download_icon", fake_download_icon)
    payload = {"id": "filebrowser", "name": "Filebrowser", "icon_slug": "filebrowser"}

    put_response = client.put("/api/services/filebrowser", json=payload)
    icon_response = client.get("/api/icons/filebrowser.svg")

    assert put_response.status_code == 200
    assert put_response.json()["logo_url"] == "/api/icons/filebrowser.svg"
    assert icon_response.status_code == 200


def test_service_icon_is_inferred_from_name_and_image(tmp_path, monkeypatch) -> None:
    use_test_store(tmp_path, monkeypatch)

    def fake_download_icon(icon_dir: Path, slug: str) -> Path:
        icon_dir.mkdir(parents=True, exist_ok=True)
        target = icon_dir / f"{slug}.svg"
        target.write_text("<svg xmlns='http://www.w3.org/2000/svg'/>", encoding="utf-8")
        return target

    monkeypatch.setattr(icon_cache, "download_icon", fake_download_icon)
    response = client.put(
        "/api/services/grocy",
        json={
            "id": "grocy",
            "name": "Grocy",
            "image": "lscr.io/linuxserver/grocy:latest",
        },
    )

    assert response.status_code == 200
    assert response.json()["icon_slug"] == "grocy"
    assert response.json()["logo_url"] == "/api/icons/grocy.svg"


def test_update_all_endpoint_uses_dashboard_candidates(tmp_path, monkeypatch) -> None:
    use_test_store(tmp_path, monkeypatch)
    captured: list[tuple[str, list[str] | None]] = []

    def fake_enqueue_all(source: str, service_ids: list[str] | None = None):
        captured.append((source, service_ids))
        return [{"id": "job-1", "service_id": "grocy", "state": "queued"}]

    monkeypatch.setattr(main.engine, "enqueue_all_updates", fake_enqueue_all)
    response = client.post("/api/updates", json={"service_ids": ["grocy", "homeassistant"]})

    assert response.status_code == 202
    assert captured == [("web", ["grocy", "homeassistant"])]
    assert response.json()["queued"] == 1


def test_generic_icon_slug_is_replaced_by_specific_detection() -> None:
    base = ServiceConfig(id="bazarr", name="Bazarr", container="bazarr", icon_slug="linuxserver")

    assert preferred_icon_slug(base, "bazarr") == "bazarr"


def test_services_with_updates_are_sorted_first(tmp_path, monkeypatch) -> None:
    test_store = use_test_store(tmp_path, monkeypatch)
    test_store.upsert_service(
        ServiceConfig(
            id="stable-service",
            name="Stable Service",
            metadata={
                "mock_status": {
                    "current_version": "1.0.0",
                    "latest_version": "1.0.0",
                    "update_available": False,
                },
            },
        )
    )
    test_store.upsert_service(
        ServiceConfig(
            id="needs-update",
            name="Needs Update",
            metadata={
                "mock_status": {
                    "current_version": "1.0.0",
                    "latest_version": "1.1.0",
                    "update_available": True,
                },
            },
        )
    )

    list_response = client.get("/api/services")
    status_response = client.get("/api/status")

    assert list_response.status_code == 200
    assert [service["id"] for service in list_response.json()] == ["needs-update", "stable-service"]
    assert status_response.status_code == 200
    assert [service["service_id"] for service in status_response.json()] == ["needs-update", "stable-service"]


def test_registry_cache_refreshes_when_local_digest_changed(tmp_path, monkeypatch) -> None:
    test_store = JsonStore(tmp_path)
    test_store.update_settings(Settings(registry_refresh_hour=23, registry_refresh_minute=59, registry_refresh_window_minutes=1))
    engine = UpdateEngine(test_store)
    engine.registry_cache_file.write_text(json.dumps({
        "example/demo:latest|linux|amd64": {
            "image": "example/demo:latest",
            "arch": "amd64",
            "os": "linux",
            "label": "main",
            "digest": "sha256:old",
            "refresh_day": "2026-06-05",
            "refreshed_at": 1780631276,
        }
    }), encoding="utf-8")

    monkeypatch.setattr(update_engine, "latest_registry_version", lambda image, audit, arch="amd64", os_name="linux": ("0.2.0", "sha256:new"))

    label, digest = engine.cached_latest_image_info("example/demo:latest", "amd64", "linux", "sha256:new")

    assert label == "0.2.0"
    assert digest == "sha256:new"
    cache = json.loads(engine.registry_cache_file.read_text(encoding="utf-8"))
    assert cache["example/demo:latest|linux|amd64"]["label"] == "0.2.0"
    assert cache["example/demo:latest|linux|amd64"]["digest"] == "sha256:new"


def test_registry_cache_refreshes_after_update_interval(tmp_path, monkeypatch) -> None:
    test_store = JsonStore(tmp_path)
    test_store.update_settings(Settings(update_interval_minutes=1))
    engine = UpdateEngine(test_store)
    monkeypatch.setattr(update_engine.time, "time", lambda: 1780659600)
    engine.registry_cache_file.write_text(json.dumps({
        "ghcr.io/bxjrke/patchdeck:main|linux|amd64": {
            "image": "ghcr.io/bxjrke/patchdeck:main",
            "arch": "amd64",
            "os": "linux",
            "label": "0.1.1",
            "digest": "sha256:current",
            "refresh_day": "2026-06-05",
            "refreshed_at": 1780659300,
        }
    }), encoding="utf-8")

    monkeypatch.setattr(update_engine, "latest_registry_version", lambda image, audit, arch="amd64", os_name="linux": ("0.2.0", "sha256:new"))

    label, digest = engine.cached_latest_image_info("ghcr.io/bxjrke/patchdeck:main", "amd64", "linux", "sha256:current")

    assert label == "0.2.0"
    assert digest == "sha256:new"
    cache = json.loads(engine.registry_cache_file.read_text(encoding="utf-8"))
    assert cache["ghcr.io/bxjrke/patchdeck:main|linux|amd64"]["label"] == "0.2.0"
    assert cache["ghcr.io/bxjrke/patchdeck:main|linux|amd64"]["digest"] == "sha256:new"


def test_registry_cache_is_reused_within_update_interval(tmp_path, monkeypatch) -> None:
    test_store = JsonStore(tmp_path)
    test_store.update_settings(Settings(update_interval_minutes=5))
    engine = UpdateEngine(test_store)
    monkeypatch.setattr(update_engine.time, "time", lambda: 1780659600)
    engine.registry_cache_file.write_text(json.dumps({
        "ghcr.io/bxjrke/patchdeck:main|linux|amd64": {
            "image": "ghcr.io/bxjrke/patchdeck:main",
            "arch": "amd64",
            "os": "linux",
            "label": "0.1.1",
            "digest": "sha256:current",
            "refresh_day": "2026-06-05",
            "refreshed_at": 1780659500,
        }
    }), encoding="utf-8")
    calls = []

    def fake_latest_registry_version(image, audit, arch="amd64", os_name="linux"):
        calls.append(image)
        return "0.2.0", "sha256:new"

    monkeypatch.setattr(update_engine, "latest_registry_version", fake_latest_registry_version)

    label, digest = engine.cached_latest_image_info("ghcr.io/bxjrke/patchdeck:main", "amd64", "linux", "sha256:current")

    assert label == "0.1.1"
    assert digest == "sha256:current"
    assert calls == []


def test_registry_cache_force_refresh_bypasses_update_interval(tmp_path, monkeypatch) -> None:
    test_store = JsonStore(tmp_path)
    test_store.update_settings(Settings(update_interval_minutes=60))
    engine = UpdateEngine(test_store)
    monkeypatch.setattr(update_engine.time, "time", lambda: 1780659600)
    engine.registry_cache_file.write_text(json.dumps({
        "ghcr.io/bxjrke/patchdeck:main|linux|amd64": {
            "image": "ghcr.io/bxjrke/patchdeck:main",
            "arch": "amd64",
            "os": "linux",
            "label": "0.3.1",
            "digest": "sha256:current",
            "refresh_day": "2026-06-05",
            "refreshed_at": 1780659500,
        }
    }), encoding="utf-8")
    calls = []

    def fake_latest_registry_version(image, audit, arch="amd64", os_name="linux"):
        calls.append(image)
        return "0.3.2", "sha256:new"

    monkeypatch.setattr(update_engine, "latest_registry_version", fake_latest_registry_version)

    label, digest = engine.cached_latest_image_info(
        "ghcr.io/bxjrke/patchdeck:main",
        "amd64",
        "linux",
        "sha256:current",
        force_refresh=True,
    )

    assert label == "0.3.2"
    assert digest == "sha256:new"
    assert calls == ["ghcr.io/bxjrke/patchdeck:main"]
    cache = json.loads(engine.registry_cache_file.read_text(encoding="utf-8"))
    assert cache["ghcr.io/bxjrke/patchdeck:main|linux|amd64"]["label"] == "0.3.2"
    assert cache["ghcr.io/bxjrke/patchdeck:main|linux|amd64"]["digest"] == "sha256:new"


def test_registry_cache_force_refresh_falls_back_to_cached_value(tmp_path, monkeypatch) -> None:
    test_store = JsonStore(tmp_path)
    test_store.update_settings(Settings(update_interval_minutes=60))
    engine = UpdateEngine(test_store)
    monkeypatch.setattr(update_engine.time, "time", lambda: 1780659600)
    engine.registry_cache_file.write_text(json.dumps({
        "ghcr.io/bxjrke/patchdeck:main|linux|amd64": {
            "image": "ghcr.io/bxjrke/patchdeck:main",
            "arch": "amd64",
            "os": "linux",
            "label": "0.3.1",
            "digest": "sha256:current",
            "refresh_day": "2026-06-05",
            "refreshed_at": 1780659500,
        }
    }), encoding="utf-8")

    monkeypatch.setattr(
        update_engine,
        "latest_registry_version",
        lambda image, audit, arch="amd64", os_name="linux": (None, None),
    )

    label, digest = engine.cached_latest_image_info(
        "ghcr.io/bxjrke/patchdeck:main",
        "amd64",
        "linux",
        "sha256:current",
        force_refresh=True,
    )

    assert label == "0.3.1"
    assert digest == "sha256:current"


def test_registry_cache_temporarily_caches_failed_lookup(tmp_path, monkeypatch) -> None:
    test_store = JsonStore(tmp_path)
    test_store.update_settings(Settings(update_interval_minutes=5))
    engine = UpdateEngine(test_store)
    monkeypatch.setattr(update_engine.time, "time", lambda: 1780659600)
    calls = []

    def unavailable_registry(image, audit, arch="amd64", os_name="linux"):
        calls.append(image)
        return None, None

    monkeypatch.setattr(update_engine, "latest_registry_version", unavailable_registry)

    assert engine.cached_latest_image_info("lscr.io/linuxserver/radarr:latest", "amd64", "linux", "sha256:current") == (None, None)
    assert engine.cached_latest_image_info("lscr.io/linuxserver/radarr:latest", "amd64", "linux", "sha256:current") == (None, None)

    assert calls == ["lscr.io/linuxserver/radarr:latest"]
    cache = json.loads(engine.registry_cache_file.read_text(encoding="utf-8"))
    entry = cache["lscr.io/linuxserver/radarr:latest|linux|amd64"]
    assert entry["failed_at"] == 1780659600
    assert entry["failed_local_digest"] == "sha256:current"


def test_image_ref_parts_normalizes_explicit_docker_hub_references() -> None:
    assert update_engine.image_ref_parts("nginx:1.27") == ("registry-1.docker.io", "library/nginx", "1.27")
    assert update_engine.image_ref_parts("docker.io/nginx:1.27") == ("registry-1.docker.io", "library/nginx", "1.27")
    assert update_engine.image_ref_parts("index.docker.io/library/nginx:1.27") == ("registry-1.docker.io", "library/nginx", "1.27")
    assert update_engine.image_ref_parts("ghcr.io/acme/widget:2.0") == ("ghcr.io", "acme/widget", "2.0")


def test_registry_does_not_fall_back_to_another_platform_manifest(monkeypatch) -> None:
    calls = []
    events = []
    index = {
        "mediaType": "application/vnd.oci.image.index.v1+json",
        "manifests": [{
            "digest": "sha256:arm64",
            "platform": {"architecture": "arm64", "os": "linux"},
        }],
    }

    def fake_registry_json(registry, repo, path, token, audit, accept=None):
        calls.append(path)
        if path == "manifests/latest":
            return index, "sha256:index"
        raise AssertionError(f"unexpected registry request: {path}")

    monkeypatch.setattr(update_engine, "registry_token", lambda registry, repo, audit: None)
    monkeypatch.setattr(update_engine, "registry_json", fake_registry_json)

    result = update_engine.latest_registry_version(
        "ghcr.io/acme/widget:latest",
        lambda event, **fields: events.append((event, fields)),
        arch="amd64",
        os_name="linux",
    )

    assert result == (None, None)
    assert calls == ["manifests/latest"]
    assert events == [("registry_platform_not_found", {
        "registry": "ghcr.io",
        "repo": "acme/widget",
        "tag": "latest",
        "arch": "amd64",
        "os": "linux",
    })]


def test_current_repo_digest_ignores_unrelated_repo_digests() -> None:
    details = {"RepoDigests": ["ghcr.io/acme/other@sha256:other"]}

    assert update_engine.current_repo_digest(details, "ghcr.io/acme/widget:latest") is None


def test_status_endpoint_forwards_manual_refresh(monkeypatch) -> None:
    calls = []

    monkeypatch.setattr(main.engine, "statuses", lambda force_registry_refresh=False: calls.append(force_registry_refresh) or [])

    response = client.get("/api/status?refresh=true")

    assert response.status_code == 200
    assert response.json() == []
    assert calls == [True]


def test_status_endpoint_uses_normal_cache_by_default(monkeypatch) -> None:
    calls = []

    monkeypatch.setattr(main.engine, "statuses", lambda force_registry_refresh=False: calls.append(force_registry_refresh) or [])

    response = client.get("/api/status")

    assert response.status_code == 200
    assert response.json() == []
    assert calls == [False]


def test_release_notes_url_templates(tmp_path, monkeypatch) -> None:
    use_test_store(tmp_path, monkeypatch)
    engine = UpdateEngine(main.store)

    assert format_release_notes_url("https://example.test/releases/{version}", "1.2.3") == "https://example.test/releases/1.2.3"
    assert format_release_notes_url("https://example.test/{major}/{minor}/{patch}", "1.2.3") == "https://example.test/1/2/3"
    assert engine.release_notes_url("https://example.test/releases/{version_url}", "2026.6 beta") == "https://example.test/releases/2026.6%20beta"
    assert engine.release_notes_url("https://example.test/changelog", "1.2.3") == "https://example.test/changelog"
    assert engine.release_notes_url("https://example.test/changelog", None) == "https://example.test/changelog"
    assert engine.release_notes_url("unsupported", "1.2.3") is None


def test_status_detects_update_when_local_tag_points_to_newer_image(tmp_path, monkeypatch) -> None:
    test_store = use_test_store(tmp_path, monkeypatch)
    engine = UpdateEngine(test_store)
    old_image = {
        "Id": "sha256:old",
        "RepoDigests": [],
        "Config": {"Labels": {"org.opencontainers.image.version": "1.0.0"}},
    }
    new_image = {
        "Id": "sha256:new",
        "RepoDigests": [],
        "Config": {"Labels": {"org.opencontainers.image.version": "1.1.0"}},
    }

    def fake_run_cmd(args: list[str], cwd: str | None = None, timeout: int = 45) -> tuple[int, str]:
        if args == [update_engine.DOCKER_BIN, "inspect", "demo", "--format", "{{.Image}}"]:
            return 0, "sha256:old"
        if args == [update_engine.DOCKER_BIN, "image", "inspect", "sha256:old"]:
            return 0, json.dumps([old_image])
        if args == [update_engine.DOCKER_BIN, "image", "inspect", "example/demo:latest"]:
            return 0, json.dumps([new_image])
        if args == [update_engine.DOCKER_BIN, "inspect", "demo", "--format", "{{.State.Status}}"]:
            return 0, "running"
        return 1, "unexpected command"

    monkeypatch.setattr(update_engine, "run_cmd", fake_run_cmd)
    monkeypatch.setattr(engine, "cached_latest_image_info", lambda image, arch="amd64", os_name="linux", known_local_digest=None, force_refresh=False: (None, None))

    status = engine.service_status(ServiceConfig(id="demo", name="Demo", container="demo", image="example/demo:latest"))

    assert status.current_version == "1.0.0"
    assert status.latest_version == "1.1.0"
    assert status.current_digest == "sha256:old"
    assert status.latest_digest == "sha256:new"
    assert status.update_available is True


def test_statuses_use_one_docker_socket_snapshot_for_all_services(tmp_path, monkeypatch) -> None:
    store = JsonStore(tmp_path)
    store.upsert_service(ServiceConfig(id="first", name="First", container="first", image="example/first:latest"))
    store.upsert_service(ServiceConfig(id="second", name="Second", container="second", image="example/second:latest"))
    engine = UpdateEngine(store)
    calls: list[str] = []

    containers = [
        {
            "Id": "container-first",
            "Names": ["/first"],
            "ImageID": "sha256:first-current",
            "State": "running",
            "ImageManifestDescriptor": {"platform": {"architecture": "amd64", "os": "linux"}},
        },
        {
            "Id": "container-second",
            "Names": ["/second"],
            "ImageID": "sha256:second-current",
            "State": "exited",
            "ImageManifestDescriptor": {"platform": {"architecture": "amd64", "os": "linux"}},
        },
    ]
    images = [
        {
            "Id": "sha256:first-current",
            "RepoDigests": ["example/first@sha256:first-current"],
            "Labels": {"org.opencontainers.image.version": "1.0.0"},
        },
        {
            "Id": "sha256:first-latest",
            "RepoTags": ["example/first:latest"],
            "RepoDigests": ["example/first@sha256:first-latest"],
            "Labels": {"org.opencontainers.image.version": "1.1.0"},
        },
        {
            "Id": "sha256:second-current",
            "RepoDigests": ["example/second@sha256:second-current"],
            "Labels": {"org.opencontainers.image.version": "2.0.0"},
        },
        {
            "Id": "sha256:second-latest",
            "RepoTags": ["example/second:latest"],
            "RepoDigests": ["example/second@sha256:second-latest"],
            "Labels": {"org.opencontainers.image.version": "2.1.0"},
        },
    ]

    def fake_docker_get(path: str):
        calls.append(path)
        return containers if path == "/containers/json?all=1" else images

    monkeypatch.setattr(update_engine, "docker_get", fake_docker_get)
    monkeypatch.setattr(update_engine, "run_cmd", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("CLI fallback should not run")))
    monkeypatch.setattr(engine, "cached_latest_image_info", lambda *args, **kwargs: (None, None))

    statuses = engine.statuses()

    assert calls == ["/containers/json?all=1", "/images/json?all=1"]
    assert [(item.service_id, item.state, item.current_version, item.latest_version, item.update_available) for item in statuses] == [
        ("first", "running", "1.0.0", "1.1.0", True),
        ("second", "exited", "2.0.0", "2.1.0", True),
    ]


def test_status_snapshot_falls_back_to_cli_when_socket_is_unavailable(tmp_path, monkeypatch) -> None:
    store = JsonStore(tmp_path)
    store.upsert_service(ServiceConfig(id="demo", name="Demo", container="demo", image="example/demo:latest"))
    engine = UpdateEngine(store)
    current = {
        "Id": "sha256:current",
        "RepoDigests": ["example/demo@sha256:current"],
        "Config": {"Labels": {"org.opencontainers.image.version": "1.0.0"}},
        "Architecture": "amd64",
        "Os": "linux",
    }
    latest = {
        "Id": "sha256:latest",
        "RepoDigests": ["example/demo@sha256:latest"],
        "Config": {"Labels": {"org.opencontainers.image.version": "1.1.0"}},
        "Architecture": "amd64",
        "Os": "linux",
    }

    monkeypatch.setattr(update_engine, "docker_get", lambda path: (_ for _ in ()).throw(OSError("socket unavailable")))

    def fake_run_cmd(args: list[str], cwd: str | None = None, timeout: int = 45) -> tuple[int, str]:
        if args == [update_engine.DOCKER_BIN, "inspect", "demo", "--format", "{{.Image}}"]:
            return 0, "sha256:current"
        if args == [update_engine.DOCKER_BIN, "image", "inspect", "sha256:current"]:
            return 0, json.dumps([current])
        if args == [update_engine.DOCKER_BIN, "image", "inspect", "example/demo:latest"]:
            return 0, json.dumps([latest])
        if args == [update_engine.DOCKER_BIN, "inspect", "demo", "--format", "{{.State.Status}}"]:
            return 0, "running"
        return 1, "unexpected command"

    monkeypatch.setattr(update_engine, "run_cmd", fake_run_cmd)
    monkeypatch.setattr(engine, "cached_latest_image_info", lambda *args, **kwargs: (None, None))

    status = engine.statuses()[0]

    assert status.state == "running"
    assert status.update_available is True


def test_active_update_status_skips_registry_lookup(tmp_path, monkeypatch) -> None:
    engine = UpdateEngine(JsonStore(tmp_path))
    service = ServiceConfig(id="demo", name="Demo", container="demo", image="example/demo:latest")
    current = {
        "Id": "sha256:current",
        "RepoDigests": ["example/demo@sha256:current"],
        "Config": {"Labels": {"org.opencontainers.image.version": "1.0.0"}},
        "Architecture": "amd64",
        "Os": "linux",
    }
    latest = {
        "Id": "sha256:latest",
        "RepoDigests": ["example/demo@sha256:latest"],
        "Config": {"Labels": {"org.opencontainers.image.version": "1.1.0"}},
        "Architecture": "amd64",
        "Os": "linux",
    }
    monkeypatch.setattr(update_engine, "docker_status_from_snapshot", lambda snapshot, container: (current["Config"]["Labels"], current, "running"))
    monkeypatch.setattr(update_engine, "docker_image_from_snapshot", lambda snapshot, image: (latest["Config"]["Labels"], latest))
    monkeypatch.setattr(engine, "cached_latest_image_info", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("registry lookup while update is active")))
    engine.mark_update_active("demo", True, phase="Recreating", update_percentage=90)

    status = engine.service_status(service, docker_snapshot=object())

    assert status.update_in_progress is True
    assert status.state == "Recreating"
    assert status.latest_version == "1.1.0"



def test_patchdeck_image_version_label_is_used_for_display(tmp_path, monkeypatch) -> None:
    test_store = use_test_store(tmp_path, monkeypatch)
    engine = UpdateEngine(test_store)
    image_details = {
        "Id": "sha256:current",
        "RepoDigests": ["ghcr.io/bxjrke/patchdeck@sha256:current"],
        "Config": {"Labels": {"org.opencontainers.image.version": "0.2.0"}},
    }

    def fake_run_cmd(args: list[str], cwd: str | None = None, timeout: int = 45) -> tuple[int, str]:
        if args == [update_engine.DOCKER_BIN, "inspect", "patchdeck", "--format", "{{.Image}}"]:
            return 0, "sha256:current"
        if args == [update_engine.DOCKER_BIN, "image", "inspect", "sha256:current"]:
            return 0, json.dumps([image_details])
        if args == [update_engine.DOCKER_BIN, "image", "inspect", "ghcr.io/bxjrke/patchdeck:main"]:
            return 0, json.dumps([image_details])
        if args == [update_engine.DOCKER_BIN, "inspect", "patchdeck", "--format", "{{.State.Status}}"]:
            return 0, "running"
        return 1, "unexpected command"

    monkeypatch.setattr(update_engine, "run_cmd", fake_run_cmd)
    monkeypatch.setattr(engine, "cached_latest_image_info", lambda image, arch="amd64", os_name="linux", known_local_digest=None, force_refresh=False: ("0.2.0", "sha256:current"))

    status = engine.service_status(ServiceConfig(id="patchdeck", name="Patchdeck", container="patchdeck", image="ghcr.io/bxjrke/patchdeck:main", release_notes="https://github.com/bxjrke/patchdeck/releases"))

    assert status.current_version == "0.2.0"
    assert status.latest_version == "0.2.0"
    assert status.release_notes_url == "https://github.com/bxjrke/patchdeck/releases"


def test_patchdeck_self_update_runs_in_ephemeral_helper_container(tmp_path, monkeypatch) -> None:
    engine = UpdateEngine(JsonStore(tmp_path))
    commands = []
    published = []
    monkeypatch.setenv("PATCHDECK_CONTAINER", "patchdeck-runtime-id")

    def fake_run_cmd(args: list[str], cwd: str | None = None, timeout: int = 45) -> tuple[int, str]:
        commands.append((args, cwd, timeout))
        if args == [update_engine.DOCKER_BIN, "inspect", "patchdeck-runtime-id"]:
            return 0, json.dumps([{
                "Name": "/patchdeck",
                "Config": {
                    "Image": "ghcr.io/bxjrke/patchdeck:main",
                    "Labels": {
                        "com.docker.compose.project.config_files": "/srv/patchdeck/docker-compose.yml",
                        "com.docker.compose.project.working_dir": "/srv/patchdeck",
                        "com.docker.compose.service": "patchdeck",
                    },
                },
            }])
        return 0, "helper-123"

    monkeypatch.setattr(update_engine, "run_cmd", fake_run_cmd)
    monkeypatch.setattr(engine, "publish_service_state", lambda service, **state: published.append((service.id, state)))

    result = engine.run_update(
        ServiceConfig(
            id="patchdeck",
            name="Patchdeck",
            container="patchdeck",
            image="ghcr.io/bxjrke/patchdeck:main",
            compose_file="/srv/patchdeck/docker-compose.yml",
            compose_project_dir="/srv/patchdeck",
            compose_service="patchdeck",
        ),
        source="web",
    )

    assert result.exit_code == 0
    assert result.deferred is True
    assert "self-update-helper" in result.output
    cmd, cwd, timeout = commands[1]
    assert cwd is None
    assert timeout == 90
    assert cmd[:8] == [
        update_engine.DOCKER_BIN,
        "run",
        "--rm",
        "--detach",
        "--name",
        cmd[5],
        "--volumes-from",
        "patchdeck-runtime-id",
    ]
    assert cmd[5].startswith("patchdeck-self-update-helper-")
    assert cmd[8:] == [
        "--entrypoint",
        "python",
        "ghcr.io/bxjrke/patchdeck:main",
        "-m",
        "patchdeck.update_engine",
        "self-update-helper",
        cmd[-1],
    ]
    job = json.loads(Path(cmd[-1]).read_text(encoding="utf-8"))
    assert job["service_id"] == "patchdeck"
    assert job["compose_service"] == "patchdeck"
    assert job["compose_project_dir"] == "/srv/patchdeck"
    state = json.loads((tmp_path / "self-update-state.json").read_text(encoding="utf-8"))
    assert state["in_progress"] is True
    assert state["phase"] == "Starting helper container"
    assert published == [
        ("patchdeck", {"in_progress": True, "update_percentage": 5}),
    ]


def test_patchdeck_self_update_ignores_retargeted_stored_container(tmp_path, monkeypatch) -> None:
    engine = UpdateEngine(JsonStore(tmp_path))
    commands = []
    monkeypatch.setenv("PATCHDECK_CONTAINER", "real-patchdeck-id")

    def fake_run_cmd(args: list[str], cwd: str | None = None, timeout: int = 45) -> tuple[int, str]:
        commands.append(args)
        if args == [update_engine.DOCKER_BIN, "inspect", "real-patchdeck-id"]:
            return 0, json.dumps([{
                "Name": "/patchdeck",
                "Config": {
                    "Image": "ghcr.io/bxjrke/patchdeck:main",
                    "Labels": {
                        "com.docker.compose.project.config_files": "/srv/patchdeck/docker-compose.yml",
                        "com.docker.compose.project.working_dir": "/srv/patchdeck",
                        "com.docker.compose.service": "patchdeck",
                    },
                },
            }])
        return 0, "helper-id"

    monkeypatch.setattr(update_engine, "run_cmd", fake_run_cmd)
    monkeypatch.setattr(engine, "publish_service_state", lambda *args, **kwargs: None)

    result = engine.run_update(
        ServiceConfig(
            id="patchdeck",
            name="Patchdeck",
            container="foreign-database",
            image="example/foreign:latest",
            compose_file="/srv/foreign/compose.yml",
            compose_project_dir="/srv/foreign",
            compose_service="database",
        ),
        source="web",
    )

    assert result.exit_code == 0
    docker_run = commands[1]
    assert docker_run[docker_run.index("--volumes-from") + 1] == "real-patchdeck-id"
    job = json.loads(Path(docker_run[-1]).read_text(encoding="utf-8"))
    assert job["container"] == "patchdeck"
    assert job["compose_service"] == "patchdeck"
    assert job["compose_file"] == "/srv/patchdeck/docker-compose.yml"


def test_compose_update_publishes_phase_progress(tmp_path, monkeypatch) -> None:
    engine = UpdateEngine(JsonStore(tmp_path))
    published = []
    commands = []

    def fake_run_cmd(args: list[str], cwd: str | None = None, timeout: int = 45) -> tuple[int, str]:
        commands.append(args)
        return 0, "ok"

    monkeypatch.setattr(update_engine, "run_cmd", fake_run_cmd)
    monkeypatch.setattr(engine, "publish_service_state", lambda service, **state: published.append((service.id, state)))

    result = engine.run_update(
        ServiceConfig(
            id="homeassistant",
            name="Home Assistant",
            compose_file="/srv/homeassistant/compose.yaml",
            compose_project_dir="/srv/homeassistant",
            compose_service="homeassistant",
        )
    )

    assert result.exit_code == 0
    assert "$ " + " ".join(commands[0]) in result.output
    assert commands == [
        [update_engine.DOCKER_BIN, "compose", "-f", "/srv/homeassistant/compose.yaml", "pull", "homeassistant"],
        [update_engine.DOCKER_BIN, "compose", "-f", "/srv/homeassistant/compose.yaml", "up", "-d", "--no-deps", "homeassistant"],
    ]
    assert published == [
        ("homeassistant", {"in_progress": True, "update_percentage": 50}),
        ("homeassistant", {"in_progress": True, "update_percentage": 90}),
    ]


def test_mqtt_host_env_does_not_enable_mqtt_when_disabled(monkeypatch) -> None:
    monkeypatch.setenv("PATCHDECK_MQTT_HOST", "mosquitto")

    settings = effective_settings(Settings(mqtt_enabled=False))

    assert settings.mqtt_host == "mosquitto"
    assert settings.mqtt_enabled is False
    assert mqtt_enabled(settings) is False


def test_mqtt_can_be_enabled_explicitly_from_env(monkeypatch) -> None:
    monkeypatch.setenv("PATCHDECK_MQTT_ENABLED", "true")
    monkeypatch.setenv("PATCHDECK_MQTT_HOST", "mosquitto")

    settings = effective_settings(Settings(mqtt_enabled=False))

    assert settings.mqtt_enabled is True
    assert mqtt_enabled(settings) is True


def test_mqtt_command_is_rejected_when_disabled(tmp_path) -> None:
    test_store = JsonStore(tmp_path)
    test_store.update_settings(Settings(mqtt_enabled=False, mqtt_host="mosquitto"))
    test_store.upsert_service(ServiceConfig(id="homeassistant", name="Home Assistant", update_enabled=True))
    engine = UpdateEngine(test_store)
    calls = []

    def fake_perform_update(service: ServiceConfig, source: str) -> tuple[bool, str]:
        calls.append((service.id, source))
        return True, "ok"

    engine.perform_update = fake_perform_update  # type: ignore[method-assign]

    engine.handle_mqtt_command("patchdeck/homeassistant/command", b"install")

    assert calls == []


def test_mqtt_cleanup_messages_clear_home_assistant_discovery() -> None:
    settings = Settings(mqtt_enabled=True, mqtt_host="mosquitto")
    messages = mqtt_cleanup_messages(settings, [ServiceStatus(service_id="homeassistant", id="homeassistant", name="Home Assistant")])

    assert ("homeassistant/update/patchdeck_homeassistant/config", b"", True) in messages
    assert ("homeassistant/update/homeassistant/config", b"", True) in messages
    assert ("patchdeck/homeassistant/state", b"", True) in messages
    assert ("patchdeck/homeassistant/json", b"", True) in messages
    assert ("patchdeck/homeassistant/latest_version", b"", True) in messages


def test_mqtt_discovery_uses_json_state_and_keeps_plain_state_compatible(monkeypatch) -> None:
    settings = Settings(mqtt_enabled=True, mqtt_host="mosquitto")
    status = ServiceStatus(
        service_id="homeassistant",
        id="homeassistant",
        name="Home Assistant",
        current_version="2026.6.1",
        latest_version="2026.6.2",
        update_available=True,
    )
    published = []

    def fake_publish_batch(settings, messages, audit) -> bool:
        published.extend(messages)
        return True

    monkeypatch.setattr(update_engine, "mqtt_publish_batch", fake_publish_batch)

    mqtt_publish_discovery(settings, [status], lambda *args, **kwargs: None, in_progress=True, update_percentage=42)

    discovery = next(
        json.loads(payload)
        for topic, payload, retain in published
        if topic == "homeassistant/update/patchdeck_homeassistant/config"
    )
    assert discovery["state_topic"] == "patchdeck/homeassistant/json"
    assert discovery["latest_version_topic"] == "patchdeck/homeassistant/latest_version"
    assert ("patchdeck/homeassistant/state", "2026.6.1", True) in published

    json_payload = next(
        json.loads(payload)
        for topic, payload, retain in published
        if topic == "patchdeck/homeassistant/json"
    )
    assert json_payload["installed_version"] == "2026.6.1"
    assert json_payload["latest_version"] == "2026.6.2"
    assert json_payload["in_progress"] is True
    assert json_payload["update_percentage"] == 42


def test_mqtt_discovery_does_not_reset_unknown_progress(monkeypatch) -> None:
    settings = Settings(mqtt_enabled=True, mqtt_host="mosquitto")
    status = ServiceStatus(
        service_id="homeassistant",
        id="homeassistant",
        name="Home Assistant",
        current_version="2026.6.1",
        latest_version="2026.6.2",
        update_available=True,
        update_in_progress=True,
    )
    published = []

    monkeypatch.setattr(
        update_engine,
        "mqtt_publish_batch",
        lambda settings, messages, audit: published.extend(messages) or True,
    )

    mqtt_publish_discovery(settings, [status], lambda *args, **kwargs: None)

    json_payload = next(
        json.loads(payload)
        for topic, payload, retain in published
        if topic == "patchdeck/homeassistant/json"
    )
    assert json_payload["in_progress"] is True
    assert "update_percentage" not in json_payload


def test_update_lifecycle_publishes_mqtt_progress(tmp_path, monkeypatch) -> None:
    test_store = JsonStore(tmp_path)
    service = ServiceConfig(id="homeassistant", name="Home Assistant", update_enabled=True)
    engine = UpdateEngine(test_store)
    published = []

    monkeypatch.setattr(engine, "publish_service_state", lambda service, **state: published.append((service.id, state)))
    monkeypatch.setattr(engine, "run_update", lambda service, source="unknown": UpdateRunResult(0, "updated"))

    ok, message = engine.perform_update(service, "mqtt")

    assert ok is True
    assert message == "Update completed."
    assert published == [
        ("homeassistant", {"in_progress": True, "update_percentage": 0}),
        ("homeassistant", {"in_progress": False, "update_percentage": None}),
    ]


def test_patchdeck_active_update_reads_persistent_helper_state(tmp_path, monkeypatch) -> None:
    engine = UpdateEngine(JsonStore(tmp_path))
    (tmp_path / "self-update-state.json").write_text(json.dumps({
        "job_id": "1782200000-a1b2c3d4",
        "helper_container": "patchdeck-self-update-helper-1782200000-a1b2c3d4",
        "service_id": "patchdeck",
        "source": "web",
        "started_at": 1782200000,
        "phase": "Waiting for healthy container",
        "update_percentage": 95,
        "in_progress": True,
    }), encoding="utf-8")
    monkeypatch.setattr(update_engine, "run_cmd", lambda *args, **kwargs: (0, "running"))

    assert engine.active_update("patchdeck") == {
        "source": "web",
        "started_at": 1782200000,
        "phase": "Waiting for healthy container",
        "update_percentage": 95,
    }


def test_self_update_helper_persists_success_result(tmp_path, monkeypatch) -> None:
    job_file = tmp_path / "self-update-job.json"
    job_file.write_text(json.dumps({
        "job_id": "1782200000-a1b2c3d4",
        "helper_container": "patchdeck-self-update-helper-1782200000-a1b2c3d4",
        "service_id": "patchdeck",
        "source": "web",
        "started_at": 123,
        "data_dir": str(tmp_path),
        "container": "patchdeck",
        "compose_file": "/srv/patchdeck/docker-compose.yml",
        "compose_project_dir": "/srv/patchdeck",
        "compose_service": "patchdeck",
    }), encoding="utf-8")
    inspect_calls = {"count": 0}

    def fake_run_cmd(args: list[str], cwd: str | None = None, timeout: int = 45) -> tuple[int, str]:
        if args == [update_engine.DOCKER_BIN, "compose", "-f", "/srv/patchdeck/docker-compose.yml", "pull", "patchdeck"]:
            return 0, "pulled"
        if args == [update_engine.DOCKER_BIN, "compose", "-f", "/srv/patchdeck/docker-compose.yml", "up", "-d", "--no-deps", "patchdeck"]:
            return 0, "recreated"
        if args == [update_engine.DOCKER_BIN, "inspect", "patchdeck"]:
            inspect_calls["count"] += 1
            health = "starting" if inspect_calls["count"] == 1 else "healthy"
            return 0, json.dumps([{
                "Config": {
                    "Labels": {
                        "com.docker.compose.project.config_files": "/srv/patchdeck/docker-compose.yml",
                        "com.docker.compose.project.working_dir": "/srv/patchdeck",
                        "com.docker.compose.service": "patchdeck",
                    },
                },
                "State": {"Status": "running", "Health": {"Status": health}},
            }])
        raise AssertionError(f"unexpected command: {args}")

    monkeypatch.setattr(update_engine, "run_cmd", fake_run_cmd)
    monkeypatch.setattr(update_engine.time, "sleep", lambda _seconds: None)

    code = run_self_update_helper(str(job_file))

    assert code == 0
    state = json.loads((tmp_path / "self-update-state.json").read_text(encoding="utf-8"))
    assert state["in_progress"] is False
    assert state["ok"] is True
    assert state["phase"] == "Completed"
    last_runs = json.loads((tmp_path / "last-runs.json").read_text(encoding="utf-8"))
    assert last_runs["patchdeck"]["ok"] is True
    assert "docker compose -f /srv/patchdeck/docker-compose.yml pull patchdeck" in last_runs["patchdeck"]["output"]
    assert job_file.exists() is False


def test_self_update_helper_validation_failure_finalizes_state(tmp_path) -> None:
    job_file = tmp_path / "self-update-job-invalid.json"
    job_file.write_text(json.dumps({
        "job_id": "not-valid",
        "helper_container": "patchdeck-self-update-helper-not-valid",
        "service_id": "patchdeck",
        "source": "web",
        "started_at": 123,
    }), encoding="utf-8")

    code = run_self_update_helper(str(job_file))

    assert code == 1
    assert job_file.exists() is False
    state = json.loads((tmp_path / "self-update-state.json").read_text(encoding="utf-8"))
    assert state["in_progress"] is False
    assert state["ok"] is False
    assert state["phase"] == "Validation failed"
    last_runs = json.loads((tmp_path / "last-runs.json").read_text(encoding="utf-8"))
    assert last_runs["patchdeck"]["ok"] is False


def test_disabling_mqtt_clears_retained_entities(tmp_path, monkeypatch) -> None:
    test_store = use_test_store(tmp_path, monkeypatch)
    test_store.update_settings(Settings(mqtt_enabled=True, mqtt_host="mosquitto"))
    test_store.upsert_service(ServiceConfig(id="homeassistant", name="Home Assistant"))
    cleared = []

    def fake_clear(settings: Settings) -> None:
        cleared.append(settings)

    monkeypatch.setattr(main.engine, "clear_mqtt_entities", fake_clear)

    response = client.put(
        "/api/settings",
        json={
            "update_interval_minutes": 60,
            "language": "de",
            "mqtt_enabled": False,
            "mqtt_host": "mosquitto",
            "mqtt_port": 1883,
            "mqtt_discovery_prefix": "homeassistant",
            "mqtt_base_topic": "patchdeck",
            "theme": "system",
        },
    )

    assert response.status_code == 200
    assert len(cleared) == 1
    assert cleared[0].mqtt_enabled is True
    assert cleared[0].mqtt_host == "mosquitto"


def test_settings_roundtrip() -> None:
    payload = {
        "update_interval_minutes": 30,
        "language": "en",
        "mqtt_enabled": True,
        "mqtt_discovery_prefix": "homeassistant",
        "mqtt_base_topic": "patchdeck",
        "theme": "dark",
    }

    put_response = client.put("/api/settings", json=payload)
    assert put_response.status_code == 200

    get_response = client.get("/api/settings")
    assert get_response.status_code == 200
    assert get_response.json()["theme"] == "dark"
    assert get_response.json()["language"] == "en"


def test_settings_accepts_documented_language_codes() -> None:
    payload = {
        "update_interval_minutes": 30,
        "language": "fr",
        "mqtt_enabled": False,
        "mqtt_discovery_prefix": "homeassistant",
        "mqtt_base_topic": "patchdeck",
        "theme": "system",
    }

    put_response = client.put("/api/settings", json=payload)
    assert put_response.status_code == 200
    assert client.get("/api/settings").json()["language"] == "fr"


def test_container_workflow_overrides_branch_version_label() -> None:
    workflow = Path(".github/workflows/container.yml").read_text(encoding="utf-8")

    assert "Read project version" in workflow
    assert "pyproject.toml" in workflow
    assert "org.opencontainers.image.version=${{ steps.project.outputs.version }}" in workflow
    assert "io.patchdeck.version=${{ steps.project.outputs.version }}" in workflow
