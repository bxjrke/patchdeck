from __future__ import annotations

import json
import re
import socket
from typing import Any
from urllib.parse import quote

from .compose import apply_compose_defaults
from .models import AdapterKind, DockerImportCandidate, DockerSyncResult, ServiceConfig, UpdatePolicy
from .store import JsonStore

SELF_UPDATE_HELPER_PREFIX = "patchdeck-self-update-helper-"
DOCKER_SOCKET = "/var/run/docker.sock"
GENERIC_ICON_SLUGS = {"docker", "linuxserver"}


def slug(value: str) -> str:
    normalized = re.sub(r"[^a-z0-9_-]+", "-", value.lower()).strip("-_")
    if len(normalized) == 1:
        return f"container-{normalized}"
    return normalized[:64] or "container"


def icon_slug_for_service(name: str, image: str) -> str | None:
    haystack = f"{name} {image}".lower()
    matches = {
        "homeassistant": ("homeassistant", "home-assistant", "homeassistant"),
        "adguard": ("adguard", "adguardhome", "adguard"),
        "infisical": ("infisical",),
        "bazarr": ("bazarr",),
        "filebrowser": ("filebrowser", "file-browser", "file browser"),
        "grocy": ("grocy",),
        "jellyfin": ("jellyfin",),
        "jellyseerr": ("jellyseerr",),
        "radarr": ("radarr",),
        "sonarr": ("sonarr",),
        "prowlarr": ("prowlarr",),
        "lidarr": ("lidarr",),
        "qbittorrent": ("qbittorrent", "qbit"),
        "sabnzbd": ("sabnzbd",),
        "portainer": ("portainer",),
        "vaultwarden": ("vaultwarden", "bitwarden"),
        "paperless-ngx": ("paperless", "paperless-ngx"),
        "immich": ("immich",),
        "nextcloud": ("nextcloud",),
        "uptime-kuma": ("uptime-kuma", "uptimekuma"),
        "docker": ("docker",),
        "linuxserver": ("linuxserver",),
        "watchtower": ("watchtower",),
        "nginx": ("nginx",),
        "postgresql": ("postgres", "postgresql"),
        "mariadb": ("mariadb",),
        "redis": ("redis",),
        "grafana": ("grafana",),
        "prometheus": ("prometheus",),
    }
    for icon_slug, needles in matches.items():
        if any(needle in haystack for needle in needles):
            return icon_slug
    return None


def preferred_icon_slug(base: ServiceConfig | None, detected: str | None) -> str | None:
    existing = base.icon_slug if base else None
    if detected and (not existing or existing in GENERIC_ICON_SLUGS):
        return detected
    return existing or detected


def service_from_container(container: str, base: ServiceConfig | None = None, socket_path: str = DOCKER_SOCKET) -> ServiceConfig:
    details = docker_get(f"/containers/{quote(container, safe='')}/json", socket_path=socket_path)
    name = str(details.get("Name") or container).lstrip("/") or container
    config = details.get("Config") or {}
    labels = config.get("Labels") or {}
    image = str(config.get("Image") or details.get("Image") or "")
    compose_service = labels.get("com.docker.compose.service")
    compose_file = labels.get("com.docker.compose.project.config_files")
    compose_project_dir = labels.get("com.docker.compose.project.working_dir")
    service_id = base.id if base else slug(compose_service or name)
    display_name = (compose_service or name).replace("-", " ").replace("_", " ").title()
    detected_icon = icon_slug_for_service(compose_service or name, image)
    service = ServiceConfig(
        id=service_id,
        name=(base.name if base and base.name else display_name),
        adapter=base.adapter if base else AdapterKind.DOCKER,
        enabled=True if base is None else base.enabled,
        update_policy=base.update_policy if base else UpdatePolicy.DISABLED,
        description=base.description if base else None,
        logo_url=base.logo_url if base else None,
        icon_slug=preferred_icon_slug(base, detected_icon),
        container=name,
        image=image,
        repo=base.repo if base else None,
        compose_file=compose_file or (base.compose_file if base else None),
        compose_project_dir=compose_project_dir or (base.compose_project_dir if base else None),
        compose_service=compose_service or (base.compose_service if base else None),
        release_notes=base.release_notes if base else None,
        update_enabled=base.update_enabled if base else False,
        docker_managed=bool(base and base.docker_managed),
        use_compose_defaults=base.use_compose_defaults if base else True,
        metadata=base.metadata if base else {},
    )
    return apply_compose_defaults(service)


def docker_get(path: str, socket_path: str = DOCKER_SOCKET) -> Any:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(5)
        sock.connect(socket_path)
        request = f"GET {path} HTTP/1.1\r\nHost: docker\r\nConnection: close\r\n\r\n"
        sock.sendall(request.encode("ascii"))
        chunks: list[bytes] = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        sock.close()

    raw = b"".join(chunks)
    header, _, body = raw.partition(b"\r\n\r\n")
    header_lines = header.splitlines()
    status_line = header_lines[0].decode("ascii", errors="replace") if header_lines else ""
    if " 200 " not in status_line:
        raise RuntimeError(status_line or "Docker API returned no status")
    headers = {
        key.decode("ascii", errors="ignore").lower(): value.decode("ascii", errors="ignore").strip().lower()
        for line in header_lines[1:]
        if b":" in line
        for key, value in [line.split(b":", 1)]
    }
    if headers.get("transfer-encoding") == "chunked":
        body = decode_chunked(body)
    return json.loads(body.decode("utf-8"))


def decode_chunked(body: bytes) -> bytes:
    decoded = bytearray()
    cursor = 0
    while True:
        line_end = body.find(b"\r\n", cursor)
        if line_end == -1:
            break
        size_line = body[cursor:line_end].split(b";", 1)[0]
        size = int(size_line, 16)
        cursor = line_end + 2
        if size == 0:
            break
        decoded.extend(body[cursor:cursor + size])
        cursor += size + 2
    return bytes(decoded)


def list_container_candidates(configured: list[ServiceConfig], socket_path: str = DOCKER_SOCKET) -> list[DockerImportCandidate]:
    containers = docker_get("/containers/json?all=1", socket_path=socket_path)
    if not isinstance(containers, list):
        raise ValueError("Invalid Docker container list")
    candidates: list[DockerImportCandidate] = []
    for item in containers:
        names = item.get("Names")
        if not item.get("Id") or not isinstance(names, list) or not names or not names[0]:
            raise ValueError("Incomplete Docker container list")
        name = str(names[0]).lstrip("/")
        if not name or not item.get("Image"):
            raise ValueError("Incomplete Docker container data")
        if name.startswith(SELF_UPDATE_HELPER_PREFIX):
            continue
        labels = item.get("Labels") or {}
        compose_service = labels.get("com.docker.compose.service")
        image = str(item.get("Image") or "")
        if re.fullmatch(r"(?:sha256:)?[0-9a-f]{64}", image):
            # Docker sometimes lists the local ID after a tag moves.
            details = docker_get(f"/containers/{quote(item['Id'], safe='')}/json", socket_path=socket_path)
            image = str(details["Config"]["Image"])
        service = ServiceConfig(
            id=slug(name),
            name=name.replace("-", " ").replace("_", " ").title(),
            adapter=AdapterKind.DOCKER,
            update_policy=UpdatePolicy.DISABLED,
            container=name,
            image=image,
            icon_slug=icon_slug_for_service(compose_service or name, image),
            compose_file=labels.get("com.docker.compose.project.config_files"),
            compose_project_dir=labels.get("com.docker.compose.project.working_dir"),
            compose_service=compose_service,
            use_compose_defaults=True,
        )
        candidates.append(DockerImportCandidate(
            id=item["Id"][:12], name=name, image=image,
            state=str(item.get("State") or "unknown"),
            compose_project=labels.get("com.docker.compose.project"),
            compose_service=compose_service, suggested_service=apply_compose_defaults(service),
        ))
    candidates.sort(key=lambda candidate: candidate.name.casefold())
    assign_services(candidates, configured)
    return candidates


def assign_services(candidates: list[DockerImportCandidate], configured: list[ServiceConfig]) -> None:
    """Match by Docker identity, never by a potentially shared Compose service label."""
    by_container = {service.container_name: service for service in configured}
    by_id = {name[:12]: service for name, service in by_container.items() if re.fullmatch("[a-f0-9]{12,64}", name)}
    used = {"patchdeck", *(service.id for service in configured)}
    for candidate in candidates:
        existing = by_container.get(candidate.name) or by_id.get(candidate.id)
        candidate.already_configured = existing is not None
        if existing:
            candidate.suggested_service.id = existing.id
            continue
        base = slug(candidate.name)
        service_id = base
        index = 2
        while service_id in used:
            suffix = f"-{index}"
            service_id = base[:64 - len(suffix)] + suffix
            index += 1
        used.add(service_id)
        candidate.suggested_service.id = service_id


def sync_containers(store: JsonStore, *, automatic: bool) -> DockerSyncResult:
    # Docker I/O happens before the transaction. Recheck identities and opt-in
    # inside it so an edit or a switch-off during the scan always takes effect.
    candidates = list_container_candidates([])
    result = DockerSyncResult(total=len(candidates))
    with store.edit_services() as (services, settings):
        if automatic and not settings.docker_auto_sync:
            return result
        assign_services(candidates, list(services.values()))
        seen = {candidate.name for candidate in candidates}
        seen_ids = {candidate.id for candidate in candidates}
        for candidate in candidates:
            detected = candidate.suggested_service
            existing = services.get(detected.id)
            if existing is None:
                if automatic and candidate.name in settings.docker_sync_excluded:
                    result.excluded += 1
                    continue
                services[detected.id] = detected.model_copy(update={"docker_managed": True})
                result.added += 1
            elif existing.docker_managed:
                changes = detected.model_dump(include={"image", "compose_service", "compose_file", "compose_project_dir"})
                updated = apply_compose_defaults(existing.model_copy(update=changes))
                if updated != existing:
                    services[existing.id] = updated
                    result.refreshed += 1
        if automatic:
            for service_id in list(services):
                service = services[service_id]
                if service_id == "patchdeck" or service.adapter != AdapterKind.DOCKER:
                    continue
                if service.container_name in seen or service.container_name[:12] in seen_ids:
                    continue
                if service.container or service.metadata.get("container"):
                    del services[service_id]
                    result.removed_ids.append(service_id)
            result.removed = len(result.removed_ids)
    return result
