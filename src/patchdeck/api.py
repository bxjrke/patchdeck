from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import FileResponse

from .assets import PATCHDECK_LOGO_URL
from .compose import apply_compose_defaults, update_blocked_reason
from .docker_import import assign_services, list_container_candidates, service_from_container
from .icon_cache import cache_service_icon, cached_icon_for_slug, safe_icon_slug
from .models import (
    DockerImportCandidate,
    DockerSyncResult,
    ServiceConfig,
    ServiceStatus,
    Settings,
    SettingsPatch,
    UpdateAllRequest,
    UpdatePolicy,
)
from .runtime import AppRuntime
from .update_engine import mqtt_enabled

router = APIRouter(prefix="/api")


def get_runtime(request: Request) -> AppRuntime:
    return request.app.state.runtime


RuntimeDependency = Annotated[AppRuntime, Depends(get_runtime)]


@router.get("/settings")
def get_settings(runtime: RuntimeDependency) -> Settings:
    return public_settings(runtime.store.get_settings())


@router.put("/settings")
def put_settings(settings: Settings, runtime: RuntimeDependency) -> Settings:
    # Preserve fields omitted by older clients instead of resetting them to
    # whatever defaults the currently running server happens to use.
    changes = settings.model_dump(include=settings.model_fields_set)
    return update_settings(runtime, changes)


@router.patch("/settings")
def patch_settings(settings: SettingsPatch, runtime: RuntimeDependency) -> Settings:
    changes = settings.model_dump(exclude_unset=True, exclude_none=True)
    return update_settings(runtime, changes)


@router.get("/services")
def list_services(runtime: RuntimeDependency) -> list[ServiceConfig]:
    # Configuration reads must stay cheap. Runtime/update ordering belongs to
    # /status and must not make this endpoint contact Docker registries.
    services = (apply_compose_defaults(s) for s in runtime.store.list_services())
    return sorted(services, key=lambda service: (service.name.casefold(), service.id))


@router.put("/services/{service_id}")
def put_service(service_id: str, service: ServiceConfig, runtime: RuntimeDependency) -> ServiceConfig:
    if service.id != service_id:
        raise HTTPException(status_code=400, detail="service id mismatch")
    existing = runtime.store.get_service(service_id)
    supplied = service.model_fields_set
    changing_permission = bool(supplied & {"update_policy", "update_enabled"})
    if existing:
        merged = existing.model_dump()
        merged.update(service.model_dump(include=supplied))
        if existing.docker_managed and merged["container"] != existing.container:
            merged["docker_managed"] = False
        service = ServiceConfig.model_validate(merged)
    elif not changing_permission and "use_compose_defaults" not in supplied:
        service.use_compose_defaults = service.adapter == "docker"
    if changing_permission:
        allowed = service.update_enabled if "update_enabled" in supplied else service.update_policy == UpdatePolicy.MANUAL
        # A client may PUT the complete service it read, including the old
        # default flag. An explicit switch change takes precedence.
        if existing and allowed != apply_compose_defaults(existing).update_enabled:
            service.use_compose_defaults = False
        service.metadata.pop("update_action_enabled", None)
        service.update_enabled = allowed
        service.update_policy = UpdatePolicy.MANUAL if allowed else UpdatePolicy.DISABLED
    service = enrich_service_from_docker(service)
    return persist_service(service, runtime)


@router.delete("/services/{service_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_service(service_id: str, runtime: RuntimeDependency) -> Response:
    if service_id == "patchdeck":
        raise HTTPException(status_code=403, detail="patchdeck service cannot be deleted")
    deleted = runtime.store.delete_service(service_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="service not found")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/status")
def get_status(runtime: RuntimeDependency, refresh: bool = False, cached: bool = False) -> list[ServiceStatus]:
    if cached and not refresh:
        return runtime.engine.statuses(cached_only=True)
    return runtime.engine.statuses(force_registry_refresh=refresh)


@router.get("/services/{service_id}/status")
def get_service_status(service_id: str, runtime: RuntimeDependency, refresh: bool = False) -> ServiceStatus:
    service = runtime.store.get_service(service_id)
    if not service or not service.enabled:
        raise HTTPException(status_code=404, detail="service not found")
    return runtime.engine.service_status(service, force_registry_refresh=refresh)


@router.post("/services/{service_id}/update", status_code=status.HTTP_202_ACCEPTED)
def update_service(service_id: str, runtime: RuntimeDependency) -> dict[str, object]:
    service = runtime.store.get_service(service_id)
    if not service:
        raise HTTPException(status_code=404, detail="service not found")
    blocked = update_blocked_reason(service)
    if blocked:
        raise HTTPException(status_code=403, detail=blocked)
    job, added = runtime.engine.enqueue_update(service, "web")
    return {"ok": True, "queued": added, "job": job}


@router.post("/updates", status_code=status.HTTP_202_ACCEPTED)
def update_all_services(runtime: RuntimeDependency, payload: UpdateAllRequest | None = None) -> dict[str, object]:
    jobs = runtime.engine.enqueue_all_updates("web", payload.service_ids if payload else None)
    return {"ok": True, "queued": len(jobs), "jobs": jobs}


@router.get("/update-queue")
def get_update_queue(runtime: RuntimeDependency) -> dict[str, object]:
    return {**runtime.engine.queue_snapshot(), "services_revision": runtime.store.services_revision}


@router.post("/services/{service_id}/refresh")
def refresh_service(service_id: str, runtime: RuntimeDependency) -> ServiceConfig:
    service = runtime.store.get_service(service_id)
    if not service:
        raise HTTPException(status_code=404, detail="service not found")
    if not service.container:
        raise HTTPException(status_code=400, detail="service has no container configured")
    try:
        refreshed = service_from_container(service.container, service)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Docker refresh unavailable: {exc}") from exc
    return persist_service(refreshed, runtime)


@router.get("/icons/{filename}")
def get_icon(filename: str, runtime: RuntimeDependency) -> FileResponse:
    icon_directory = (runtime.store.data_dir / "icons").resolve()
    path = (icon_directory / filename).resolve()
    if path.parent != icon_directory or not path.is_file():
        raise HTTPException(status_code=404, detail="icon not found")
    return FileResponse(path)


@router.get("/icons/lookup/{slug}")
def lookup_icon(slug: str, runtime: RuntimeDependency) -> FileResponse:
    """Serve an already cached icon for a detected service slug."""

    safe_slug = safe_icon_slug(slug)
    if safe_slug != slug:
        raise HTTPException(status_code=404, detail="icon not found")
    path = cached_icon_for_slug(runtime.store.data_dir / "icons", safe_slug)
    if not path and safe_slug == "grocy":
        path = Path(__file__).parent / "static" / "grocy.svg"
    if not path:
        raise HTTPException(status_code=404, detail="icon not found")
    if path.resolve().parent not in {
        (runtime.store.data_dir / "icons").resolve(),
        (Path(__file__).parent / "static").resolve(),
    }:
        raise HTTPException(status_code=404, detail="icon not found")
    return FileResponse(path)


@router.get("/import/docker")
def get_docker_import_candidates(runtime: RuntimeDependency) -> list[DockerImportCandidate]:
    try:
        return list_container_candidates(runtime.store.list_services())
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Docker import unavailable: {exc}") from exc


@router.get("/import/docker/status")
def docker_sync_status(runtime: RuntimeDependency) -> dict[str, Any]:
    return runtime.engine.docker_sync_status


@router.post("/import/docker/all")
def import_all_containers(runtime: RuntimeDependency) -> DockerSyncResult:
    try:
        return runtime.engine.sync_docker()
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Docker import unavailable") from exc


@router.post("/import/docker/{candidate_id}")
def import_docker_candidate(candidate_id: str, runtime: RuntimeDependency) -> ServiceConfig:
    candidates = get_docker_import_candidates(runtime)
    for candidate in candidates:
        if candidate.id == candidate_id:
            if candidate.already_configured:
                raise HTTPException(status_code=409, detail="container already configured")
            candidate.suggested_service = cache_service_icon(candidate.suggested_service, runtime.store.data_dir)
            with runtime.store.edit_services() as (services, _):
                assign_services(candidates, list(services.values()))
                if candidate.already_configured:
                    raise HTTPException(status_code=409, detail="container already configured")
                services[candidate.suggested_service.id] = candidate.suggested_service
            return candidate.suggested_service
    raise HTTPException(status_code=404, detail="candidate not found")


def update_settings(runtime: AppRuntime, changes: dict[str, Any]) -> Settings:
    previous = runtime.engine.effective_settings()
    updated = runtime.store.patch_settings(changes)
    current = runtime.engine.effective_settings()
    if current.docker_auto_sync != previous.docker_auto_sync:
        runtime.engine.request_docker_sync()
    if mqtt_enabled(previous) and not mqtt_enabled(current):
        runtime.engine.clear_mqtt_entities(previous)
    return public_settings(updated)


def public_settings(settings: Settings) -> Settings:
    # The effective secret can still be supplied through the environment. A
    # stored password is write-only over HTTP and never rendered into the page.
    return settings.model_copy(update={"mqtt_password": ""})


def persist_service(service: ServiceConfig, runtime: AppRuntime) -> ServiceConfig:
    return runtime.store.upsert_service(cache_service_icon(apply_compose_defaults(service), runtime.store.data_dir))


def ensure_self_service(runtime: AppRuntime) -> None:
    store = runtime.store
    existing = store.get_service("patchdeck")
    container = (
        (existing.container if existing and existing.container else "")
        or os.environ.get("PATCHDECK_CONTAINER")
        or os.environ.get("HOSTNAME")
        or "patchdeck"
    )
    base = existing or ServiceConfig(
        id="patchdeck",
        name="Patchdeck",
        enabled=True,
        update_policy=UpdatePolicy.MANUAL,
        update_enabled=True,
        container=container,
        release_notes="https://github.com/bxjrke/patchdeck/releases",
    )
    try:
        service = service_from_container(container, base)
    except Exception:
        if container == "patchdeck":
            return
        try:
            service = service_from_container("patchdeck", base)
        except Exception:
            return
    data = service.model_dump()
    data.update({
        "id": "patchdeck",
        "name": "Patchdeck",
        "enabled": True,
        "update_policy": base.update_policy,
        "update_enabled": base.update_enabled,
        "logo_url": PATCHDECK_LOGO_URL,
        "icon_slug": None,
        "release_notes": "https://github.com/bxjrke/patchdeck/releases",
    })
    store.upsert_service(ServiceConfig.model_validate(data))


def enrich_service_from_docker(service: ServiceConfig) -> ServiceConfig:
    runtime_container = (
        os.environ.get("PATCHDECK_CONTAINER") or os.environ.get("HOSTNAME")
        if service.id == "patchdeck"
        else None
    )
    container = runtime_container or service.container
    if not container:
        return service
    try:
        detected = service_from_container(container, service)
    except Exception:
        return service
    data = service.model_dump()
    detected_data = detected.model_dump()
    for key in ("image", "compose_file", "compose_project_dir", "compose_service"):
        if data.get(key) in (None, "") and detected_data.get(key) not in (None, ""):
            data[key] = detected_data[key]
    if detected.icon_slug and data.get("icon_slug") in (None, "", "docker", "linuxserver"):
        data["icon_slug"] = detected.icon_slug
    data["container"] = detected.container
    return ServiceConfig.model_validate(data)
