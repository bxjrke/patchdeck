"""Resolve the same Compose target for discovery, the dashboard and the update worker."""

from __future__ import annotations

import os
import re
from pathlib import Path

from .models import ServiceConfig, UpdatePolicy

SAFE_DOCKER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
COMPOSE_FILENAMES = ("docker-compose.yml", "compose.yaml", "compose.yml", "docker-compose.yaml")


def split_compose_files(compose_file: str) -> list[str]:
    files = [item.strip() for item in compose_file.split(",") if item.strip()]
    if not files:
        raise ValueError("Compose file is not configured.")
    for item in files:
        if any(char in item for char in ("\x00", "\r", "\n")):
            raise ValueError("Compose file path contains invalid characters.")
    return files


def compose_target(service: ServiceConfig) -> tuple[list[str], str, str]:
    meta = service.metadata
    raw = service.compose_file or meta.get("compose_file") or ""
    directory = service.compose_project_dir or meta.get("compose_project_dir") or meta.get("compose_project") or ""
    name = service.compose_service or meta.get("compose_service") or ""
    if not raw and directory:
        for filename in COMPOSE_FILENAMES:
            candidate = Path(directory) / filename
            if candidate.is_file():
                raw = str(candidate)
                break
    files = split_compose_files(raw) if raw else []
    if files and not directory:
        directory = str(Path(files[0]).parent)
    return files, directory, name


def compose_problem(service: ServiceConfig) -> str | None:
    try:
        files, directory, name = compose_target(service)
        if not files:
            return "compose_missing"
        if not all(Path(path).is_file() and os.access(path, os.R_OK) for path in files):
            return "compose_unreadable"
        if not Path(directory).is_dir() or not os.access(directory, os.X_OK):
            return "compose_directory_unavailable"
        if not name or not SAFE_DOCKER_NAME_RE.fullmatch(name):
            return "compose_service_missing"
    except (OSError, ValueError, TypeError):
        return "compose_invalid"
    return None


def apply_compose_defaults(service: ServiceConfig) -> ServiceConfig:
    """Only follow Docker metadata until the operator explicitly changes the switch."""
    if not service.use_compose_defaults:
        return service
    allowed = compose_problem(service) is None
    return service.model_copy(update={
        "update_enabled": allowed,
        "update_policy": UpdatePolicy.MANUAL if allowed else UpdatePolicy.DISABLED,
    })


def update_blocked_reason(service: ServiceConfig) -> str | None:
    if not service.enabled:
        return "service_disabled"
    if service.metadata.get("mock_status"):
        return "monitor_only"
    problem = compose_problem(service)
    if problem:
        return problem
    if not (service.use_compose_defaults or service.update_enabled or service.metadata.get("update_action_enabled")
            or service.update_policy == UpdatePolicy.MANUAL):
        return "updates_disabled"
    return None
