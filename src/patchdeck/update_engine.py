from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

from .docker_import import SELF_UPDATE_HELPER_PREFIX, docker_get, icon_slug_for_service, sync_containers
from .icon_cache import cache_service_icon
from .models import DockerSyncResult, ServiceConfig, ServiceStatus, Settings, UpdatePolicy
from .store import JsonStore, atomic_write_text

DOCKER_BIN = os.environ.get("PATCHDECK_DOCKER_BIN", "/usr/bin/docker")
COMPOSE_BIN = os.environ.get("PATCHDECK_COMPOSE_BIN", "/usr/libexec/docker/cli-plugins/docker-compose")
_MQTT_UNSET = object()
DOCKER_SYNC_INTERVAL = 300
SAFE_DOCKER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
SELF_UPDATE_JOB_ID_RE = re.compile(r"^[0-9]{10}-[a-f0-9]{8}$")
SELF_UPDATE_START_GRACE_SECONDS = 30


@dataclass
class UpdateRunResult:
    exit_code: int
    output: str
    deferred: bool = False
    message: str | None = None


@dataclass
class DockerStatusSnapshot:
    """Local Docker state collected once for one status request.

    The Docker CLI is convenient for exceptional operations, but starting it
    four times for every service makes the dashboard needlessly serial. The
    Engine API already exposes the same local state in two list requests.
    """

    containers: dict[str, dict[str, Any]]
    images_by_id: dict[str, dict[str, Any]]
    images_by_ref: dict[str, dict[str, Any]]

    def container(self, name: str) -> dict[str, Any] | None:
        return self.containers.get(name) or self.containers.get(name.lstrip("/"))

    def image(self, reference: str) -> dict[str, Any] | None:
        return self.images_by_ref.get(reference) or self.images_by_id.get(reference)


class UpdateEngine:
    def __init__(self, store: JsonStore) -> None:
        self.store = store
        self.state_dir = store.data_dir
        self.audit_log = self.state_dir / "audit.log"
        self.lock_file = self.state_dir / "update.lock"
        self.last_run_file = self.state_dir / "last-runs.json"
        self.self_update_state_file = self.state_dir / "self-update-state.json"
        self.release_cache_file = self.state_dir / "release-notes-cache.json"
        self.registry_cache_file = self.state_dir / "registry-cache.json"
        self.queue_file = self.state_dir / "update-queue.json"
        self._active_updates: dict[str, dict[str, Any]] = {}
        self._active_lock = threading.Lock()
        self._audit_lock = threading.Lock()
        self._last_run_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._docker_sync_lock = threading.Lock()
        self._docker_sync_wakeup = threading.Event()
        self._icons_pending = threading.Event()
        self.docker_sync_status: dict[str, Any] = {}
        self._background_threads: list[threading.Thread] = []
        self._mqtt_started = False
        self._mqtt_start_lock = threading.Lock()
        self._registry_cache_lock = threading.Lock()
        # Only the read/merge/write step needs the file lock. Limit concurrent
        # registry calls and serialize lookups for the same image.
        self._image_locks = [threading.Lock() for _ in range(32)]
        self._status_scan_lock = threading.Lock()
        self._queue_lock = threading.Condition(threading.Lock())
        self._queue_worker_started = False
        self._queue_worker_thread: threading.Thread | None = None
        self._queue_jobs = self._load_queue()

    def _load_queue(self) -> list[dict[str, Any]]:
        payload = load_json(self.queue_file, {})
        jobs = payload.get("jobs") if isinstance(payload, dict) else None
        if not isinstance(jobs, list):
            return []
        # An interrupted process never leaves a job marked as running forever.
        for job in jobs:
            if isinstance(job, dict) and job.get("state") == "running":
                job.update({"state": "queued", "phase": "Resuming after restart"})
        return [job for job in jobs if isinstance(job, dict)][-100:]

    def _save_queue_locked(self) -> None:
        atomic_json(self.queue_file, {"jobs": self._queue_jobs[-100:]})

    def queue_snapshot(self) -> dict[str, Any]:
        with self._queue_lock:
            jobs = [dict(job) for job in self._queue_jobs]
        active = next((job for job in jobs if job.get("state") == "running"), None)
        if active:
            progress = self.active_update(str(active.get("service_id") or ""))
            if progress:
                active.update(progress)
        # A detached self-update outlives its queue worker. Report the helper's
        # real result rather than treating successful helper launch as completion.
        helper = self.load_self_update_state()
        if helper:
            helper_job = next((job for job in reversed(jobs) if job.get("service_id") == "patchdeck"), None)
            if helper_job and (helper_job.get("started_at") or helper_job.get("created_at") or 0) <= helper.get("started_at", 0):
                if helper.get("in_progress"):
                    progress = self.active_update("patchdeck")
                    if progress:
                        helper_job.update({"state": "running", **progress})
                        active = helper_job
                    helper = self.load_self_update_state() or helper
                if not helper.get("in_progress") and "ok" in helper:
                    helper_job.update({
                        "state": "succeeded" if helper["ok"] else "failed",
                        "phase": helper.get("phase"),
                        "finished_at": helper.get("finished_at"),
                    })
                    if active is helper_job:
                        active = None
        pending = [job for job in jobs if job.get("state") == "queued"]
        return {"active": active, "pending": pending, "recent": [job for job in jobs if job.get("state") in {"succeeded", "failed"}][-20:]}

    def start_queue_worker(self) -> None:
        with self._queue_lock:
            if self._queue_worker_thread and self._queue_worker_thread.is_alive():
                return
            self._stop_event.clear()
            self._queue_worker_started = True
            self._queue_worker_thread = threading.Thread(
                target=self._queue_worker,
                daemon=True,
                name="patchdeck-update-queue",
            )
            self._queue_worker_thread.start()

    def enqueue_update(self, service: ServiceConfig, source: str) -> tuple[dict[str, Any], bool]:
        self.start_queue_worker()
        with self._queue_lock:
            for job in self._queue_jobs:
                if job.get("service_id") == service.id and job.get("state") in {"queued", "running"}:
                    return dict(job), False
            job = {"id": uuid.uuid4().hex, "service_id": service.id, "service_name": service.name, "source": source, "state": "queued", "phase": "Waiting in queue", "created_at": int(time.time())}
            self._queue_jobs.append(job)
            self._save_queue_locked()
            self._queue_lock.notify()
            self.audit("update_queued", service=service.id, source=source, job_id=job["id"])
            return dict(job), True

    def enqueue_all_updates(self, source: str, service_ids: list[str] | None = None) -> list[dict[str, Any]]:
        configured_services = {service.id: service for service in self.store.list_services()}
        if service_ids is None:
            # The dashboard sends its current candidates so the click stays
            # responsive. Keep the legacy API shape useful without forcing a
            # synchronous registry refresh for callers that omit them.
            statuses = {item.service_id: item for item in self.statuses()}
            services = [
                service
                for service in configured_services.values()
                if service_update_enabled(service)
                and statuses.get(service.id)
                and statuses[service.id].update_available
            ]
        else:
            services = [
                configured_services[service_id]
                for service_id in service_ids
                if service_id in configured_services
                and service_update_enabled(configured_services[service_id])
            ]
        # A self-update replaces this worker. Always perform it after every other service.
        services.sort(key=lambda service: service.id == "patchdeck")
        jobs = []
        seen: set[str] = set()
        for service in services:
            if service.id in seen:
                continue
            seen.add(service.id)
            job, _added = self.enqueue_update(service, source)
            jobs.append(job)
        return jobs

    def _queue_worker(self) -> None:
        try:
            while not self._stop_event.is_set():
                with self._queue_lock:
                    job = next((item for item in self._queue_jobs if item.get("state") == "queued"), None)
                    if not job:
                        self._queue_lock.wait(timeout=30)
                        continue
                    job.update({"state": "running", "phase": "Preparing update", "started_at": int(time.time())})
                    self._save_queue_locked()
                service_id = str(job.get("service_id") or "")
                try:
                    service = self.store.get_service(service_id)
                    if not service or not service_update_enabled(service):
                        ok, message = False, "Service is no longer enabled for updates."
                    else:
                        ok, message = self.perform_update(service, str(job.get("source") or "queue"))
                except Exception as exc:
                    ok = False
                    message = "Update failed because of an unexpected internal error."
                    try:
                        self.audit("update_worker_error", service=service_id, error=repr(exc), job_id=job.get("id"))
                    except Exception:
                        pass
                finally:
                    with self._queue_lock:
                        job.update({
                            "state": "succeeded" if ok else "failed",
                            "phase": message,
                            "finished_at": int(time.time()),
                        })
                        self._save_queue_locked()
                        self._queue_lock.notify_all()
        finally:
            with self._queue_lock:
                self._queue_worker_started = False
                self._queue_worker_thread = None

    def audit(self, event: str, **fields: object) -> None:
        with self._audit_lock:
            append_audit_log(self.state_dir, event, **fields)

    def statuses(self, force_registry_refresh: bool = False, *, cached_only: bool = False) -> list[ServiceStatus]:
        if cached_only:
            return self._statuses(cached_only=True)
        with self._status_scan_lock:
            return self._statuses(force_registry_refresh=force_registry_refresh)

    def _statuses(self, force_registry_refresh: bool = False, *, cached_only: bool = False) -> list[ServiceStatus]:
        snapshot = docker_status_snapshot()
        last_runs = self.load_last_runs()
        services = [service for service in self.store.list_services() if service.enabled]
        cache = load_json(self.registry_cache_file, {}) if cached_only else None

        def check(service: ServiceConfig) -> ServiceStatus:
            try:
                return self.service_status(
                    service, force_registry_refresh=force_registry_refresh,
                    docker_snapshot=snapshot, last_runs=last_runs, cached_only=cached_only,
                    registry_cache=cache,
                )
            except Exception as exc:
                self.audit("status_check_failed", service=service.id, error=str(exc))
                return ServiceStatus(
                    service_id=service.id, id=service.id, name=service.name,
                    container=service_container(service), image=service_image(service),
                    registry_status="unavailable",
                )

        if cached_only or len(services) < 2:
            return sort_statuses([check(service) for service in services])
        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="patchdeck-check") as pool:
            return sort_statuses(list(pool.map(check, services)))

    def service_status(
        self,
        service: ServiceConfig,
        force_registry_refresh: bool = False,
        docker_snapshot: DockerStatusSnapshot | None = None,
        last_runs: dict[str, Any] | None = None,
        *,
        cached_only: bool = False,
        registry_cache: dict[str, Any] | None = None,
    ) -> ServiceStatus:
        service_id = service.id
        active_update = self.active_update(service_id)
        mock = service.metadata.get("mock_status") if service.metadata else None
        if isinstance(mock, dict):
            current = mock.get("current_version")
            latest = mock.get("latest_version")
            mock_update_in_progress = bool(mock.get("update_in_progress"))
            mock_image = service_image(service)
            mock_icon_slug = service.icon_slug or service.metadata.get("icon_slug") or icon_slug_for_service(service.name, mock_image)
            return ServiceStatus(
                service_id=service_id,
                id=service_id,
                name=service.name,
                container=service_container(service),
                image=service_image(service),
                logo_url=service.logo_url or service.metadata.get("logo_url"),
                icon_slug=mock_icon_slug,
                state=mock.get("state", "demo"),
                current_version=current,
                latest_version=latest,
                release_notes_url=mock.get("release_notes_url"),
                update_available=bool(mock.get("update_available", current != latest)),
                update_enabled=False,
                update_in_progress=mock_update_in_progress,
                update_percentage=mock.get("update_percentage"),
                update_started_at=mock.get("update_started_at"),
                update_source=mock.get("update_source", "demo") if mock_update_in_progress else None,
                last_run=mock.get("last_run"),
                checked_at=int(time.time()),
            )

        image = service_image(service)
        container = service_container(service)
        detected_icon_slug = service.icon_slug or service.metadata.get("icon_slug") or icon_slug_for_service(service.name, image)
        labels, details, container_state = docker_status_from_snapshot(docker_snapshot, container)
        if details is None and not cached_only:
            labels, details = docker_labels_for_container(container)
        if container_state is None:
            container_state = "unknown" if cached_only else docker_container_state(container)
        current_label = label_version(labels)
        current_digest = comparable_image_digest(details, image)
        latest_label, latest_digest = (None, None)
        registry_status = None
        registry_checked_at = None
        if image:
            local_latest_labels, local_latest_details = docker_image_from_snapshot(docker_snapshot, image)
            if local_latest_details is None and not cached_only:
                local_latest_labels, local_latest_details = docker_image_details(image)
            latest_label = label_version(local_latest_labels)
            latest_digest = comparable_image_digest(local_latest_details, image)
            arch = (details or {}).get("Architecture") or (local_latest_details or {}).get("Architecture") or "amd64"
            os_name = (details or {}).get("Os") or (local_latest_details or {}).get("Os") or "linux"
            if not active_update:
                key = f"{image}|{os_name}|{arch}"
                if not cached_only:
                    remote_label, remote_digest = self.cached_latest_image_info(
                        image, arch, os_name, latest_digest, force_refresh=force_registry_refresh,
                    )
                    registry_cache = load_json(self.registry_cache_file, {})
                entry = registry_entry(registry_cache, key)
                registry_status = registry_cache_status(entry, latest_digest, self.store.get_settings())
                registry_checked_at = cache_timestamp(entry.get("refreshed_at")) or None
                if cached_only:
                    if not details or not local_latest_details:
                        registry_status = "pending"
                    remote_label, remote_digest = (entry.get("label"), entry.get("digest")) if (
                        registry_status == "fresh"
                    ) else (None, None)
                if service_id == "patchdeck" and older_patchdeck_version(current_label, remote_label):
                    # A local build may be ahead of the published channel. Never
                    # offer the older release as an upgrade to bulk/MQTT clients.
                    remote_label, remote_digest = current_label, current_digest
                if remote_digest and current_repo_digest(details, image):
                    if remote_digest != latest_digest:
                        # A missing remote label does not describe the old local tag.
                        latest_label = None
                    latest_digest = remote_digest
                if remote_label:
                    latest_label = remote_label

        update_available = False
        if current_digest and latest_digest:
            update_available = current_digest != latest_digest
        elif current_label and latest_label:
            update_available = current_label != latest_label
        current_display = current_label or short_digest(current_digest)
        latest_display = latest_label or short_digest(latest_digest)
        if current_digest and current_digest == latest_digest:
            latest_display = current_display or latest_display
        elif update_available and latest_display == current_display:
            # Rebuilds can carry an unchanged version label.
            latest_display = short_digest(latest_digest)
        return ServiceStatus(
            service_id=service_id,
            id=service_id,
            name=service.name,
            container=container,
            logo_url=service.logo_url or service.metadata.get("logo_url"),
            icon_slug=detected_icon_slug,
            image=image,
            state=(active_update or {}).get("phase") or container_state,
            current_version=current_display,
            latest_version=latest_display,
            current_digest=current_digest,
            latest_digest=latest_digest,
            registry_status=registry_status,
            registry_checked_at=registry_checked_at,
            release_notes_url=self.release_notes_url(
                service.release_notes or service.metadata.get("release_notes"), latest_label, cached_only=cached_only,
            ),
            update_available=update_available,
            update_enabled=service_update_enabled(service),
            update_in_progress=bool(active_update),
            update_percentage=(active_update or {}).get("update_percentage"),
            update_started_at=(active_update or {}).get("started_at"),
            update_source=(active_update or {}).get("source"),
            last_run=(last_runs if last_runs is not None else self.load_last_runs()).get(service_id),
            checked_at=int(time.time()),
        )

    def perform_update(self, service: ServiceConfig, source: str) -> tuple[bool, str]:
        service_id = service.id
        if self.self_update_in_progress():
            self.audit("update_busy", service=service_id, source=source, reason="self_update_in_progress")
            return False, "A Patchdeck self-update is already running. Please wait."
        self.state_dir.mkdir(parents=True, exist_ok=True)
        with self.lock_file.open("a+") as lock_handle:
            try:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                self.audit("update_busy", service=service_id, source=source)
                self.publish_service_state(service, in_progress=True)
                return False, "An update is already running. Please wait."
            self.mark_update_active(service_id, True, source, phase="Preparing update", update_percentage=0)
            keep_active = False
            try:
                self.audit("update_start", service=service_id, source=source)
                self.publish_service_state(service, in_progress=True, update_percentage=0)
                try:
                    result = self.run_update(service, source)
                except Exception as exc:
                    self.audit("update_exception", service=service_id, source=source, error=repr(exc))
                    result = UpdateRunResult(1, f"Unexpected internal error: {exc!r}")
                if result.deferred:
                    keep_active = True
                    self.audit("update_detached", service=service_id, source=source, output=result.output[-1200:])
                    return True, result.message or "Self-update started."
                ok = result.exit_code == 0
                self.save_last_run(
                    service_id,
                    {
                        "ts": int(time.time()),
                        "ok": ok,
                        "exit_code": result.exit_code,
                        "source": source,
                        "output": result.output[-2000:],
                    },
                )
                self.audit(
                    "update_done",
                    service=service_id,
                    source=source,
                    ok=ok,
                    exit_code=result.exit_code,
                    output=result.output[-1200:],
                )
                message = (
                    "Update completed."
                    if ok
                    else "Update failed. Details are available in the audit log."
                )
                return ok, message
            finally:
                if not keep_active:
                    self.mark_update_active(service_id, False)
                    self.publish_service_state(service, in_progress=False, update_percentage=None)

    def run_update(self, service: ServiceConfig, source: str = "unknown") -> UpdateRunResult:
        service_id = service.id
        compose_file = service.compose_file or service.metadata.get("compose_file") or ""
        project_dir = service.compose_project_dir or service.metadata.get("compose_project_dir") or service.metadata.get("compose_project") or ""
        compose_service = service.compose_service or service.metadata.get("compose_service") or service.id
        if not compose_file and project_dir and Path(project_dir).is_dir():
            for name in ("docker-compose.yml", "compose.yaml", "compose.yml"):
                candidate = Path(project_dir) / name
                if candidate.exists():
                    compose_file = str(candidate)
                    break
        if not project_dir and compose_file:
            try:
                project_dir = str(Path(split_compose_files(compose_file)[0]).parent)
            except ValueError:
                project_dir = ""
        if not compose_file or not compose_service:
            return UpdateRunResult(1, "Service is not fully configured.")
        if service_id == "patchdeck":
            return self.start_self_update_helper(service, source, compose_file, project_dir, compose_service)
        try:
            compose_files = split_compose_files(compose_file)
        except ValueError as exc:
            return UpdateRunResult(1, str(exc))
        pull = compose_command(compose_files, "pull", compose_service)
        up = compose_command(compose_files, "up", "-d", "--no-deps", compose_service)
        self.mark_update_active(service_id, True, phase="Pulling image", update_percentage=50)
        self.publish_service_state(service, in_progress=True, update_percentage=50)
        code1, out1 = run_cmd(pull, cwd=project_dir, timeout=300)
        if code1 != 0:
            return UpdateRunResult(code1, "$ " + " ".join(pull) + "\n" + out1)
        self.mark_update_active(service_id, True, phase="Recreating", update_percentage=90)
        self.publish_service_state(service, in_progress=True, update_percentage=90)
        code2, out2 = run_cmd(up, cwd=project_dir, timeout=300)
        return UpdateRunResult(code2, "$ " + " ".join(pull) + "\n" + out1 + "\n$ " + " ".join(up) + "\n" + out2)

    def load_last_runs(self) -> dict[str, Any]:
        return load_json(self.last_run_file, {})

    def save_last_run(self, service_id: str, payload: dict[str, Any]) -> None:
        with self._last_run_lock:
            data = self.load_last_runs()
            data[service_id] = payload
            atomic_json(self.last_run_file, data)

    def load_self_update_state(self) -> dict[str, Any] | None:
        state = load_json(self.self_update_state_file, None)
        return state if isinstance(state, dict) else None

    def save_self_update_state(self, payload: dict[str, Any]) -> None:
        atomic_json(self.self_update_state_file, payload)

    def self_update_in_progress(self) -> bool:
        state = self.load_self_update_state()
        if not (state and state.get("service_id") == "patchdeck" and state.get("in_progress")):
            return False
        helper_name = state.get("helper_container")
        started_at = state.get("started_at")
        if not isinstance(helper_name, str) or not SAFE_DOCKER_NAME_RE.fullmatch(helper_name):
            return False
        code, _ = run_cmd([DOCKER_BIN, "inspect", helper_name, "--format", "{{.State.Status}}"], timeout=15)
        if code == 0:
            return True
        if isinstance(started_at, int) and time.time() - started_at <= SELF_UPDATE_START_GRACE_SECONDS:
            return True
        failed = {
            **state,
            "in_progress": False,
            "phase": "Helper container stopped unexpectedly",
            "ok": False,
            "exit_code": 1,
            "finished_at": int(time.time()),
        }
        self.save_self_update_state(failed)
        self.save_last_run("patchdeck", {
            "ts": failed["finished_at"],
            "ok": False,
            "exit_code": 1,
            "source": state.get("source", "unknown"),
            "output": "Self-update helper container disappeared before writing a result.",
            "job_id": state.get("job_id"),
        })
        self.audit(
            "self_update_helper_disappeared",
            service="patchdeck",
            source=state.get("source", "unknown"),
            job_id=state.get("job_id"),
            helper_container=helper_name,
        )
        job_id = state.get("job_id")
        if isinstance(job_id, str) and SELF_UPDATE_JOB_ID_RE.fullmatch(job_id):
            try:
                (self.state_dir / f"self-update-job-{job_id}.json").unlink()
            except FileNotFoundError:
                pass
        return False

    def start_self_update_helper(
        self,
        service: ServiceConfig,
        source: str,
        compose_file: str,
        project_dir: str,
        compose_service: str,
    ) -> UpdateRunResult:
        helper_target = os.environ.get("PATCHDECK_CONTAINER") or os.environ.get("HOSTNAME") or ""
        if not helper_target or not SAFE_DOCKER_NAME_RE.fullmatch(helper_target):
            return UpdateRunResult(1, "Patchdeck self-update could not determine its runtime container identity.")
        details, error = docker_container_details(helper_target)
        if details is None:
            return UpdateRunResult(1, f"Patchdeck self-update could not inspect its current container: {error}")
        config = details.get("Config") or {}
        labels = config.get("Labels") or {}
        helper_image = str(config.get("Image") or "")
        detected_container = str(details.get("Name") or helper_target).lstrip("/")
        detected_compose_file = str(labels.get("com.docker.compose.project.config_files") or "")
        detected_project_dir = str(labels.get("com.docker.compose.project.working_dir") or "")
        detected_compose_service = str(labels.get("com.docker.compose.service") or "")
        if not helper_image:
            return UpdateRunResult(1, "Patchdeck self-update requires the current image reference.")
        if not SAFE_DOCKER_NAME_RE.fullmatch(detected_compose_service):
            return UpdateRunResult(1, "Patchdeck self-update requires a Docker Compose-managed container.")
        try:
            configured_files = split_compose_files(compose_file)
            detected_files = split_compose_files(detected_compose_file)
        except ValueError as exc:
            return UpdateRunResult(1, str(exc))
        if configured_files != detected_files or project_dir != detected_project_dir or compose_service != detected_compose_service:
            self.audit(
                "self_update_config_refreshed_from_runtime",
                service="patchdeck",
                configured_container=service.container,
                runtime_container=detected_container,
            )
        if not Path(project_dir).is_absolute() or any(not Path(item).is_absolute() for item in configured_files):
            return UpdateRunResult(1, "Patchdeck self-update requires absolute Compose paths.")

        job_id = f"{int(time.time())}-{secrets.token_hex(4)}"
        helper_name = f"{SELF_UPDATE_HELPER_PREFIX}{job_id}"
        started_at = int(time.time())
        job_file = self.state_dir / f"self-update-job-{job_id}.json"
        job = {
            "job_id": job_id,
            "helper_container": helper_name,
            "service_id": "patchdeck",
            "source": source,
            "started_at": started_at,
            "data_dir": str(self.state_dir),
            "container": detected_container,
            "compose_file": detected_compose_file,
            "compose_project_dir": detected_project_dir,
            "compose_service": detected_compose_service,
        }
        self.state_dir.mkdir(parents=True, exist_ok=True)
        atomic_json(job_file, job)
        self.mark_update_active(service.id, True, source=source, phase="Starting helper container", update_percentage=5)
        self.save_self_update_state({
            **job,
            "in_progress": True,
            "phase": "Starting helper container",
            "update_percentage": 5,
        })
        self.publish_service_state(service, in_progress=True, update_percentage=5)
        self.audit("self_update_helper_scheduled", service=service.id, source=source, job_id=job_id, helper_container=helper_name)
        cmd = [
            DOCKER_BIN,
            "run",
            "--rm",
            "--detach",
            "--name",
            helper_name,
            "--volumes-from",
            helper_target,
            "--entrypoint",
            "python",
            helper_image,
            "-m",
            "patchdeck.update_engine",
            "self-update-helper",
            str(job_file),
        ]
        code, out = run_cmd(cmd, timeout=90)
        if code != 0:
            try:
                job_file.unlink()
            except FileNotFoundError:
                pass
            self.save_self_update_state({
                **job,
                "in_progress": False,
                "phase": "Helper start failed",
                "update_percentage": 5,
                "ok": False,
                "exit_code": code,
                "finished_at": int(time.time()),
            })
            return UpdateRunResult(code, "$ " + " ".join(cmd) + "\n" + out)
        return UpdateRunResult(
            0,
            "$ " + " ".join(cmd) + "\n" + out,
            deferred=True,
            message="Self-update started. Patchdeck will restart and report the result after the health check.",
        )

    def mark_update_active(
        self,
        service_id: str,
        active: bool,
        source: str = "unknown",
        phase: str = "Starting update",
        update_percentage: int | None = None,
    ) -> None:
        with self._active_lock:
            if active:
                existing = self._active_updates.get(service_id) or {}
                self._active_updates[service_id] = {
                    "source": existing.get("source", source) if source == "unknown" else source,
                    "started_at": existing.get("started_at", int(time.time())),
                    "phase": phase,
                    "update_percentage": existing.get("update_percentage") if update_percentage is None else update_percentage,
                }
            else:
                self._active_updates.pop(service_id, None)

    def active_update(self, service_id: str) -> dict[str, Any] | None:
        if service_id == "patchdeck":
            state = self.load_self_update_state()
            if state and state.get("service_id") == service_id:
                if state.get("in_progress") and self.self_update_in_progress():
                    return {
                        "source": state.get("source"),
                        "started_at": state.get("started_at"),
                        "phase": state.get("phase"),
                        "update_percentage": state.get("update_percentage"),
                    }
                with self._active_lock:
                    self._active_updates.pop(service_id, None)
        with self._active_lock:
            state = self._active_updates.get(service_id)
            return dict(state) if state else None

    def cached_latest_image_info(
        self,
        image: str,
        arch: str = "amd64",
        os_name: str = "linux",
        known_local_digest: str | None = None,
        force_refresh: bool = False,
    ) -> tuple[str | None, str | None]:
        key = f"{image}|{os_name}|{arch}"
        with self._image_locks[hash(key) % len(self._image_locks)]:
            cached = registry_entry(load_json(self.registry_cache_file, {}), key)
            state = registry_cache_status(cached, known_local_digest, self.store.get_settings())
            if not force_refresh and state == "fresh":
                return cached.get("label"), cached.get("digest")
            if not force_refresh and state == "unavailable":
                return registry_fallback(cached, known_local_digest)
            return self._refresh_registry_entry(image, arch, os_name, known_local_digest, key, cached, force_refresh)

    def _refresh_registry_entry(
        self, image: str, arch: str, os_name: str, known_local_digest: str | None,
        key: str, cached: dict[str, Any], force_refresh: bool,
    ) -> tuple[str | None, str | None]:
        if force_refresh:
            self.audit("registry_cache_force_refresh", image=image, arch=arch, os=os_name)
        label, digest = latest_registry_version(image, self.audit, arch, os_name)
        entry: dict[str, Any] = {"image": image, "arch": arch, "os": os_name}
        if label or digest:
            entry.update({
                "label": label, "digest": digest, "local_digest": known_local_digest,
                "refresh_day": time.strftime("%Y-%m-%d", time.localtime()), "refreshed_at": int(time.time()),
            })
        else:
            entry.update(cached)
            entry.update({"failed_at": int(time.time()), "failed_local_digest": known_local_digest})
        with self._registry_cache_lock:
            cache = load_json(self.registry_cache_file, {})
            if not isinstance(cache, dict):
                cache = {}
            cache[key] = entry
            atomic_json(self.registry_cache_file, cache)
        if label or digest:
            self.audit("registry_cache_refreshed", image=image, arch=arch, os=os_name, label=label, digest=digest)
            return label, digest
        self.audit("registry_cache_refresh_failed", image=image, arch=arch, os=os_name)
        return registry_fallback(cached, known_local_digest)

    def release_notes_url(self, source: str | None, version: str | None, *, cached_only: bool = False) -> str | None:
        if not source:
            return None
        source = source.strip()
        if source == "homeassistant":
            return self.homeassistant_release_notes_url(version, cached_only=cached_only) if version else None
        if source.startswith(("https://", "http://")):
            if version:
                return format_release_notes_url(source, version)
            if "{" not in source and "}" not in source:
                return source
        return None

    def homeassistant_release_notes_url(self, version: str, *, cached_only: bool = False) -> str | None:
        match = re.match(r"^(\d{4})\.(\d+)(?:\.\d+)?$", version)
        if not match:
            return None
        year, month = match.group(1), int(match.group(2))
        slug = f"release-{year}{month}"
        cache_key = f"homeassistant:{year}.{month}"
        cache = load_json(self.release_cache_file, {})
        cached = cache.get(cache_key) if isinstance(cache, dict) else None
        if isinstance(cached, dict) and int(time.time()) - cache_timestamp(cached.get("ts")) < 7 * 24 * 3600:
            return cached.get("url")
        category_url = "https://www.home-assistant.io/blog/categories/release-notes/"
        if cached_only:
            return category_url
        url = category_url
        try:
            req = urllib.request.Request(category_url, headers={"User-Agent": "Mozilla/5.0 patchdeck/0.1"})
            with urllib.request.urlopen(req, timeout=12) as response:
                page_text = response.read().decode("utf-8", "replace")
            found = re.search(rf'href="(?P<path>/blog/{year}/\d{{2}}/\d{{2}}/{slug}/)"', page_text)
            if not found:
                found = re.search(rf"(?P<path>/blog/{year}/\d{{2}}/\d{{2}}/{slug}/)", page_text)
            if found:
                url = f"https://www.home-assistant.io{found.group('path')}"
        except Exception as exc:
            self.audit("release_notes_lookup_failed", kind="homeassistant", version=version, error=str(exc))
        with self._registry_cache_lock:
            cache = load_json(self.release_cache_file, {})
            if not isinstance(cache, dict):
                cache = {}
            cache[cache_key] = {"ts": int(time.time()), "url": url}
            atomic_json(self.release_cache_file, cache)
        return url

    def sync_docker(self, *, automatic: bool = False) -> DockerSyncResult:
        with self._docker_sync_lock:
            result = sync_containers(self.store, automatic=automatic)
            if result.added:
                self._icons_pending.set()
            self.audit("docker_sync", automatic=automatic, **result.model_dump())
            return result

    def _cache_import_icons(self) -> None:
        # A cold icon cache must never hold up a bulk import or the next scan.
        while not self._stop_event.is_set():
            self._icons_pending.wait()
            self._icons_pending.clear()
            seen: set[str] = set()
            for service in self.store.list_services():
                if self._stop_event.is_set():
                    return
                slug = service.icon_slug
                if not service.docker_managed or service.logo_url or not slug or slug in seen:
                    continue
                seen.add(slug)
                try:
                    cache_service_icon(service, self.state_dir)
                except Exception as exc:
                    self.audit("docker_icon_failed", service=service.id, error=str(exc))

    def request_docker_sync(self) -> None:
        self.docker_sync_status = {}
        self._docker_sync_wakeup.set()

    def _docker_sync_loop(self) -> None:
        while not self._stop_event.is_set():
            self._docker_sync_wakeup.clear()
            if self.store.get_settings().docker_auto_sync:
                try:
                    # An in-progress recreation may temporarily omit a container.
                    if self.queue_snapshot()["active"]:
                        self._docker_sync_wakeup.wait(5)
                        continue
                    result = self.sync_docker(automatic=True)
                    self.docker_sync_status = {"at": int(time.time()), "result": result.model_dump()}
                    if result.removed_ids:
                        removed = [ServiceStatus(service_id=sid) for sid in result.removed_ids]
                        mqtt_publish_cleanup(self.effective_settings(), removed, self.audit)
                except Exception as exc:
                    self.docker_sync_status = {"at": int(time.time()), "failed": True}
                    self.audit("docker_sync_failed", error=str(exc))
            if not self._stop_event.is_set():
                self._docker_sync_wakeup.wait(DOCKER_SYNC_INTERVAL)

    def start_background_tasks(self) -> None:
        self._stop_event.clear()
        self.start_queue_worker()
        with self._mqtt_start_lock:
            if self._mqtt_started:
                return
            self._mqtt_started = True
        threads = [
            threading.Thread(target=self._cache_import_icons, daemon=True, name="patchdeck-icons"),
            threading.Thread(target=self._docker_sync_loop, daemon=True, name="patchdeck-docker-sync"),
            threading.Thread(target=self._mqtt_publish_loop, daemon=True, name="patchdeck-mqtt-publish"),
            threading.Thread(target=self._mqtt_command_loop, daemon=True, name="patchdeck-mqtt-command"),
        ]
        self._background_threads = threads
        for thread in threads:
            thread.start()
        settings = self.effective_settings()
        if not mqtt_enabled(settings) and settings.mqtt_host:
            self.clear_mqtt_entities(force_mqtt_enabled(settings))
        self.audit("mqtt_background_tasks_started")

    def stop_background_tasks(self, join_timeout: float = 1.0) -> None:
        self._stop_event.set()
        self._icons_pending.set()
        self._docker_sync_wakeup.set()
        with self._queue_lock:
            self._queue_lock.notify_all()
        current = threading.current_thread()
        for thread in [self._queue_worker_thread, *self._background_threads]:
            if thread and thread is not current and thread.is_alive():
                thread.join(timeout=join_timeout)
        with self._mqtt_start_lock:
            self._mqtt_started = False

    def effective_settings(self) -> Settings:
        return effective_settings(self.store.get_settings())

    def clear_mqtt_entities(self, settings: Settings) -> None:
        statuses = [
            ServiceStatus(service_id=service.id, id=service.id, name=service.name)
            for service in self.store.list_services()
        ]
        ok = mqtt_publish_cleanup(settings, statuses, self.audit)
        self.audit("mqtt_entities_cleared", ok=ok, count=len(statuses))

    def publish_service_state(
        self,
        service: ServiceConfig,
        in_progress: bool | None = None,
        update_percentage: int | float | None | object = _MQTT_UNSET,
    ) -> None:
        settings = effective_settings(self.store.get_settings())
        if not mqtt_enabled(settings):
            return
        try:
            mqtt_publish_discovery(settings, [self.service_status(service)], self.audit, in_progress=in_progress, update_percentage=update_percentage)
        except Exception as exc:
            self.audit("mqtt_state_publish_failed", service=service.id, error=str(exc))

    def _mqtt_publish_loop(self) -> None:
        if self._stop_event.wait(15):
            return
        while not self._stop_event.is_set():
            try:
                settings = effective_settings(self.store.get_settings())
                if mqtt_enabled(settings):
                    mqtt_publish_discovery(settings, self.statuses(), self.audit)
            except Exception as exc:
                self.audit("mqtt_loop_error", error=str(exc))
            if self._stop_event.wait(300):
                return

    def _mqtt_command_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                settings = effective_settings(self.store.get_settings())
            except Exception as exc:
                self.audit("mqtt_settings_invalid", error=str(exc))
                if self._stop_event.wait(30):
                    return
                continue
            sock = mqtt_connect(settings, "patchdeck-sub", self.audit, keepalive=0)
            if not sock:
                if self._stop_event.wait(30):
                    return
                continue
            try:
                if not mqtt_subscribe(sock, f"{settings.mqtt_base_topic}/+/command", self.audit):
                    sock.close()
                    if self._stop_event.wait(30):
                        return
                    continue
                self.audit("mqtt_command_subscribed", topic=f"{settings.mqtt_base_topic}/+/command")
                while not self._stop_event.is_set():
                    if not mqtt_enabled(effective_settings(self.store.get_settings())):
                        self.audit("mqtt_command_unsubscribed", reason="disabled")
                        try:
                            sock.close()
                        except Exception:
                            pass
                        break
                    try:
                        packet = _mqtt_read_packet(sock)
                    except TimeoutError:
                        continue
                    if packet is None:
                        raise ConnectionError("MQTT connection closed")
                    packet_type = packet[0] >> 4
                    body = packet[1]
                    if packet_type == 3 and len(body) >= 2:
                        topic_len = struct.unpack("!H", body[:2])[0]
                        topic = body[2:2 + topic_len].decode("utf-8", "replace")
                        msg = body[2 + topic_len:]
                        self.handle_mqtt_command(topic, msg)
            except Exception as exc:
                self.audit("mqtt_command_loop_error", error=str(exc))
                try:
                    sock.close()
                except Exception:
                    pass
                if self._stop_event.wait(30):
                    return
            finally:
                try:
                    sock.close()
                except Exception:
                    pass


    def handle_mqtt_command(self, topic: str, payload: bytes) -> None:
        settings = effective_settings(self.store.get_settings())
        if not mqtt_enabled(settings):
            self.audit("mqtt_command_rejected", reason="mqtt_disabled")
            return
        text = payload.decode("utf-8", "replace").strip()
        match = re.fullmatch(rf"{re.escape(settings.mqtt_base_topic)}/([^/]+)/command", topic)
        if not match:
            return
        service_id = match.group(1)
        service = self.store.get_service(service_id)
        if text != "install":
            self.audit("mqtt_command_ignored", service=service_id, payload=text)
            return
        if not service or not service_update_enabled(service):
            self.audit("mqtt_command_rejected", service=service_id, reason="not_enabled")
            return
        job, added = self.enqueue_update(service, "mqtt")
        self.audit("mqtt_command_accepted", service=service_id, job_id=job["id"], added=added)


def service_container(service: ServiceConfig) -> str:
    return service.container_name


def service_image(service: ServiceConfig) -> str:
    return service.image or service.metadata.get("image") or ""


def service_update_enabled(service: ServiceConfig) -> bool:
    return bool(service.enabled and (service.update_enabled or service.metadata.get("update_action_enabled") or service.update_policy == UpdatePolicy.MANUAL))


def sort_statuses(statuses: list[ServiceStatus]) -> list[ServiceStatus]:
    return sorted(statuses, key=lambda service: not service.update_available)


def docker_command_env() -> dict[str, str]:
    env = os.environ.copy()
    env["DOCKER_CONFIG"] = "/tmp/docker-empty-config"
    env["DOCKER_CLI_PLUGIN_EXTRA_DIRS"] = str(Path(COMPOSE_BIN).parent)
    return env


def run_cmd(args: list[str], cwd: str | None = None, timeout: int = 45) -> tuple[int, str]:
    try:
        proc = subprocess.run(args, cwd=cwd or None, env=docker_command_env(), capture_output=True, text=True, timeout=timeout)
        return proc.returncode, "\n".join(part for part in [proc.stdout, proc.stderr] if part).strip()
    except Exception as exc:
        return 1, str(exc)


def split_compose_files(compose_file: str) -> list[str]:
    files = [item.strip() for item in compose_file.split(",") if item.strip()]
    if not files:
        raise ValueError("Compose file is not configured.")
    for item in files:
        if any(char in item for char in ("\x00", "\r", "\n")):
            raise ValueError("Compose file path contains invalid characters.")
    return files


def compose_command(compose_files: list[str], *args: str) -> list[str]:
    cmd = [DOCKER_BIN, "compose"]
    for item in compose_files:
        cmd.extend(["-f", item])
    cmd.extend(args)
    return cmd


def append_audit_log(state_dir: Path, event: str, **fields: object) -> None:
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    entry = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "event": event, **fields}
    path = state_dir / "audit.log"
    encoded = (json.dumps(entry, sort_keys=True) + "\n").encode("utf-8")
    descriptor = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        os.write(descriptor, encoded)
    finally:
        os.close(descriptor)
    path.chmod(0o600)


def save_last_run_file(path: Path, service_id: str, payload: dict[str, Any]) -> None:
    data = load_json(path, {})
    if not isinstance(data, dict):
        data = {}
    data[service_id] = payload
    atomic_json(path, data)


def docker_container_runtime_state(container: str) -> tuple[dict[str, Any] | None, str]:
    details, error = docker_container_details(container)
    if details is None:
        return None, error
    state = details.get("State")
    return state if isinstance(state, dict) else {}, ""


def docker_container_details(container: str) -> tuple[dict[str, Any] | None, str]:
    code, out = run_cmd([DOCKER_BIN, "inspect", container], timeout=15)
    if code != 0:
        return None, out
    try:
        payload = json.loads(out)
        details = payload[0] if isinstance(payload, list) and payload else {}
        return (details, "") if isinstance(details, dict) else (None, "Docker inspect returned an invalid payload.")
    except Exception as exc:
        return None, str(exc)


def wait_for_container_health(container: str, timeout: int = 300, poll_interval: float = 2.0) -> tuple[int, str]:
    deadline = time.time() + timeout
    last_state = "container not inspected yet"
    while time.time() < deadline:
        state, error = docker_container_runtime_state(container)
        if state is None:
            last_state = error or "container not found"
        else:
            status = str(state.get("Status") or "unknown")
            health = state.get("Health") or {}
            health_status = str(health.get("Status") or "")
            if health_status == "healthy":
                return 0, f"{container} is healthy."
            if health_status == "unhealthy":
                return 1, f"{container} is unhealthy."
            if not health_status and status == "running":
                return 0, f"{container} is running without Docker health status."
            if status in {"dead", "exited"}:
                return 1, f"{container} is {status}."
            last_state = f"status={status}, health={health_status or 'none'}"
        time.sleep(poll_interval)
    return 1, f"Timed out waiting for {container} health. Last state: {last_state}"


def validate_self_update_job(job: Any) -> dict[str, str]:
    if not isinstance(job, dict):
        raise ValueError("Self-update job payload is invalid.")
    validated: dict[str, str] = {}
    required_fields = (
        "job_id",
        "helper_container",
        "service_id",
        "source",
        "data_dir",
        "container",
        "compose_file",
        "compose_project_dir",
        "compose_service",
    )
    for field in required_fields:
        value = job.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"Self-update job field {field!r} is missing.")
        validated[field] = value.strip()
    if validated["service_id"] != "patchdeck":
        raise ValueError("Self-update helper may only update the patchdeck service.")
    if not SELF_UPDATE_JOB_ID_RE.fullmatch(validated["job_id"]):
        raise ValueError("Self-update job id is invalid.")
    if validated["helper_container"] != f"{SELF_UPDATE_HELPER_PREFIX}{validated['job_id']}":
        raise ValueError("Self-update helper container name is invalid.")
    for field in ("helper_container", "container", "compose_service"):
        if not SAFE_DOCKER_NAME_RE.fullmatch(validated[field]):
            raise ValueError(f"Self-update job field {field!r} is invalid.")
    split_compose_files(validated["compose_file"])
    for field in ("data_dir", "compose_project_dir"):
        if any(char in validated[field] for char in ("\x00", "\r", "\n")):
            raise ValueError(f"Self-update job field {field!r} contains invalid characters.")
        if not Path(validated[field]).is_absolute():
            raise ValueError(f"Self-update job field {field!r} must be an absolute path.")
    if any(not Path(item).is_absolute() for item in split_compose_files(validated["compose_file"])):
        raise ValueError("Self-update Compose files must use absolute paths.")
    started_at = job.get("started_at")
    if isinstance(started_at, int):
        validated["started_at"] = str(started_at)
    else:
        validated["started_at"] = str(int(time.time()))
    return validated


def fail_self_update_job(job_path: Path, raw_job: Any, error: str) -> int:
    state_dir = job_path.parent
    now = int(time.time())
    source = raw_job.get("source") if isinstance(raw_job, dict) and isinstance(raw_job.get("source"), str) else "unknown"
    job_id = raw_job.get("job_id") if isinstance(raw_job, dict) and isinstance(raw_job.get("job_id"), str) else None
    helper_container = raw_job.get("helper_container") if isinstance(raw_job, dict) and isinstance(raw_job.get("helper_container"), str) else None
    state = {
        "service_id": "patchdeck",
        "source": source,
        "job_id": job_id,
        "helper_container": helper_container,
        "started_at": raw_job.get("started_at", now) if isinstance(raw_job, dict) else now,
        "in_progress": False,
        "phase": "Validation failed",
        "update_percentage": 5,
        "ok": False,
        "exit_code": 1,
        "finished_at": now,
    }
    atomic_json(state_dir / "self-update-state.json", state)
    save_last_run_file(state_dir / "last-runs.json", "patchdeck", {
        "ts": now,
        "ok": False,
        "exit_code": 1,
        "source": source,
        "output": error[-2000:],
        "job_id": job_id,
    })
    append_audit_log(
        state_dir,
        "self_update_helper_invalid",
        error=error,
        job_file=str(job_path),
        job_id=job_id,
        helper_container=helper_container,
    )
    try:
        job_path.unlink()
    except FileNotFoundError:
        pass
    return 1


def run_self_update_helper(job_file: str) -> int:
    job_path = Path(job_file)
    raw_job = load_json(job_path, {})
    try:
        job = validate_self_update_job(raw_job)
    except Exception as exc:
        return fail_self_update_job(job_path, raw_job, str(exc))

    state_dir = Path(job["data_dir"])
    if job_path.parent.resolve() != state_dir.resolve():
        return fail_self_update_job(job_path, raw_job, "Job file is outside the Patchdeck data directory.")
    details, error = docker_container_details(job["container"])
    if details is None:
        return fail_self_update_job(job_path, raw_job, f"Target container inspection failed: {error}")
    labels = ((details.get("Config") or {}).get("Labels") or {})
    expected_files = split_compose_files(job["compose_file"])
    detected_files = split_compose_files(str(labels.get("com.docker.compose.project.config_files") or ""))
    if (
        detected_files != expected_files
        or str(labels.get("com.docker.compose.project.working_dir") or "") != job["compose_project_dir"]
        or str(labels.get("com.docker.compose.service") or "") != job["compose_service"]
    ):
        return fail_self_update_job(job_path, raw_job, "Target container Compose labels do not match the recorded job scope.")
    state_file = state_dir / "self-update-state.json"
    last_run_file = state_dir / "last-runs.json"
    started_at = int(job["started_at"])
    compose_files = split_compose_files(job["compose_file"])
    pull = compose_command(compose_files, "pull", job["compose_service"])
    up = compose_command(compose_files, "up", "-d", "--no-deps", job["compose_service"])

    def write_state(phase: str, update_percentage: int, in_progress: bool, **extra: object) -> None:
        atomic_json(state_file, {
            **job,
            "started_at": started_at,
            "in_progress": in_progress,
            "phase": phase,
            "update_percentage": update_percentage,
            **extra,
        })

    def finish(ok: bool, exit_code: int, phase: str, output: str) -> int:
        finished_at = int(time.time())
        write_state(
            phase,
            100 if ok else 95,
            False,
            ok=ok,
            exit_code=exit_code,
            finished_at=finished_at,
        )
        save_last_run_file(last_run_file, "patchdeck", {
            "ts": finished_at,
            "ok": ok,
            "exit_code": exit_code,
            "source": job["source"],
            "output": output[-2000:],
            "job_id": job["job_id"],
        })
        append_audit_log(
            state_dir,
            "update_done",
            service="patchdeck",
            source=job["source"],
            ok=ok,
            exit_code=exit_code,
            job_id=job["job_id"],
            helper_container=job["helper_container"],
            output=output[-1200:],
        )
        try:
            job_path.unlink()
        except FileNotFoundError:
            pass
        return exit_code

    append_audit_log(
        state_dir,
        "self_update_helper_started",
        service="patchdeck",
        source=job["source"],
        job_id=job["job_id"],
        helper_container=job["helper_container"],
    )
    write_state("Pulling image", 50, True)
    code1, out1 = run_cmd(pull, cwd=job["compose_project_dir"], timeout=300)
    if code1 != 0:
        return finish(False, code1, "Pull failed", "$ " + " ".join(pull) + "\n" + out1)

    write_state("Recreating", 90, True)
    code2, out2 = run_cmd(up, cwd=job["compose_project_dir"], timeout=300)
    if code2 != 0:
        return finish(False, code2, "Recreate failed", "$ " + " ".join(pull) + "\n" + out1 + "\n$ " + " ".join(up) + "\n" + out2)

    write_state("Waiting for healthy container", 95, True)
    code3, out3 = wait_for_container_health(job["container"], timeout=300)
    output = "$ " + " ".join(pull) + "\n" + out1 + "\n$ " + " ".join(up) + "\n" + out2 + "\n" + out3
    if code3 != 0:
        return finish(False, code3, "Health check failed", output)
    return finish(True, 0, "Completed", output)


def format_release_notes_url(template: str, version: str) -> str:
    parts = version.split(".")
    values = {
        "version": version,
        "version_url": quote(version, safe=""),
        "major": parts[0] if len(parts) > 0 else "",
        "minor": parts[1] if len(parts) > 1 else "",
        "patch": parts[2] if len(parts) > 2 else "",
    }
    url = template
    for key, value in values.items():
        url = url.replace("{" + key + "}", value)
    return url


def load_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def atomic_json(path: Path, data: Any) -> None:
    atomic_write_text(path, json.dumps(data, indent=2, sort_keys=True) + "\n")


def docker_status_snapshot() -> DockerStatusSnapshot | None:
    """Collect local Docker state once for one dashboard status request.

    A partial or unavailable Engine API must never make a status request less
    capable than before, so callers retain the existing per-item CLI fallback.
    """
    try:
        containers = docker_get("/containers/json?all=1")
        images = docker_get("/images/json?all=1")
    except Exception:
        return None
    if not isinstance(containers, list) or not isinstance(images, list):
        return None

    containers_by_name: dict[str, dict[str, Any]] = {}
    for item in containers:
        if not isinstance(item, dict):
            continue
        container_id = item.get("Id")
        if isinstance(container_id, str) and container_id:
            containers_by_name[container_id] = item
        for name in item.get("Names") or []:
            if isinstance(name, str) and name:
                containers_by_name[name.lstrip("/")] = item

    images_by_id: dict[str, dict[str, Any]] = {}
    images_by_ref: dict[str, dict[str, Any]] = {}
    for item in images:
        if not isinstance(item, dict):
            continue
        image_id = item.get("Id")
        if isinstance(image_id, str) and image_id:
            images_by_id[image_id] = item
            images_by_id[image_id.removeprefix("sha256:")] = item
        for reference in [*(item.get("RepoTags") or []), *(item.get("RepoDigests") or [])]:
            if isinstance(reference, str) and reference:
                images_by_ref[reference] = item

    return DockerStatusSnapshot(containers_by_name, images_by_id, images_by_ref)


def snapshot_image_details(item: dict[str, Any] | None, platform: dict[str, Any] | None = None) -> dict[str, Any] | None:
    if not item:
        return None
    labels = item.get("Labels")
    details: dict[str, Any] = {
        "Id": item.get("Id"),
        "RepoDigests": item.get("RepoDigests") or [],
        "Config": {"Labels": labels if isinstance(labels, dict) else {}},
    }
    if isinstance(platform, dict):
        details["Architecture"] = platform.get("architecture")
        details["Os"] = platform.get("os")
    return details


def docker_status_from_snapshot(
    snapshot: DockerStatusSnapshot | None,
    container: str,
) -> tuple[dict[str, str], dict[str, Any] | None, str | None]:
    if snapshot is None:
        return {}, None, None
    item = snapshot.container(container)
    if item is None:
        return {}, None, None
    image_id = item.get("ImageID") or item.get("Image")
    image = snapshot.image(str(image_id)) if image_id else None
    manifest = item.get("ImageManifestDescriptor")
    platform = manifest.get("platform") if isinstance(manifest, dict) else None
    details = snapshot_image_details(image, platform if isinstance(platform, dict) else None)
    labels = (details or {}).get("Config", {}).get("Labels") or {}
    state = item.get("State")
    return labels if isinstance(labels, dict) else {}, details, state if isinstance(state, str) and state else None


def docker_image_from_snapshot(
    snapshot: DockerStatusSnapshot | None,
    image: str,
) -> tuple[dict[str, str], dict[str, Any] | None]:
    if snapshot is None:
        return {}, None
    details = snapshot_image_details(snapshot.image(image))
    labels = (details or {}).get("Config", {}).get("Labels") or {}
    return (labels if isinstance(labels, dict) else {}), details


def docker_labels_for_container(container: str) -> tuple[dict[str, str], dict[str, Any] | None]:
    code, image_id = run_cmd([DOCKER_BIN, "inspect", container, "--format", "{{.Image}}"])
    if code != 0 or not image_id.strip():
        return {}, None
    code, raw = run_cmd([DOCKER_BIN, "image", "inspect", image_id.strip()])
    if code != 0:
        return {}, None
    try:
        details = json.loads(raw)[0]
    except Exception:
        return {}, None
    return details.get("Config", {}).get("Labels") or {}, details


def docker_image_details(image: str) -> tuple[dict[str, str], dict[str, Any] | None]:
    if not image:
        return {}, None
    code, raw = run_cmd([DOCKER_BIN, "image", "inspect", image])
    if code != 0:
        return {}, None
    try:
        details = json.loads(raw)[0]
    except Exception:
        return {}, None
    return details.get("Config", {}).get("Labels") or {}, details


def image_id_digest(details: dict[str, Any] | None) -> str | None:
    image_id = (details or {}).get("Id")
    return image_id if isinstance(image_id, str) and image_id else None


def comparable_image_digest(details: dict[str, Any] | None, image: str) -> str | None:
    return current_repo_digest(details, image) or image_id_digest(details)


def label_version(labels: dict[str, str]) -> str | None:
    return labels.get("io.hass.version") or labels.get("io.patchdeck.version") or labels.get("org.opencontainers.image.version")


def docker_container_state(container: str) -> str:
    code, out = run_cmd([DOCKER_BIN, "inspect", container, "--format", "{{.State.Status}}"])
    return out.strip() if code == 0 and out.strip() else "unknown"


def image_ref_parts(image: str) -> tuple[str, str, str]:
    image = image.split("@", 1)[0]
    tag = "latest"
    last = image.rsplit("/", 1)[-1]
    if ":" in last:
        image, tag = image.rsplit(":", 1)
    parts = image.split("/", 1)
    if len(parts) == 2 and ("." in parts[0] or ":" in parts[0] or parts[0] == "localhost"):
        registry, repo = parts[0], parts[1]
        # Docker accepts several names for Docker Hub, but its v2 API and
        # token endpoint live at registry-1.docker.io.  Treat explicit Hub
        # references exactly like their short-name equivalents.
        if registry in {"docker.io", "index.docker.io", "registry-1.docker.io"}:
            registry = "registry-1.docker.io"
            if "/" not in repo:
                repo = f"library/{repo}"
    else:
        registry = "registry-1.docker.io"
        repo = image if "/" in image else f"library/{image}"
    return registry, repo, tag


def older_patchdeck_version(current: str | None, candidate: str | None) -> bool:
    pattern = r"v?([0-9]+)\.([0-9]+)\.([0-9]+)"
    installed = re.fullmatch(pattern, current or "")
    remote = re.fullmatch(pattern, candidate or "")
    if installed is None or remote is None:
        return False
    return tuple(map(int, remote.groups())) < tuple(map(int, installed.groups()))


def cache_timestamp(value: Any) -> int:
    try:
        return int(value or 0)
    except (ValueError, TypeError, OverflowError):
        return 0


def registry_entry(cache: Any, key: str) -> dict[str, Any]:
    value = cache.get(key) if isinstance(cache, dict) else None
    return value if isinstance(value, dict) else {}


def registry_cache_status(
    entry: dict[str, Any], local_digest: str | None, settings: Settings,
) -> Literal["fresh", "pending", "unavailable"]:
    now = int(time.time())
    ttl = settings.update_interval_minutes * 60
    failed = cache_timestamp(entry.get("failed_at"))
    if failed and 0 <= now - failed < ttl and entry.get("failed_local_digest") == local_digest:
        return "unavailable"
    refreshed = cache_timestamp(entry.get("refreshed_at"))
    # The registry digest can differ precisely because an update is available.
    # Invalidate on a change to the observed local tag, not on a pending update.
    previous_local = entry.get("local_digest", entry.get("digest"))
    if refreshed and 0 <= now - refreshed < ttl and previous_local == local_digest:
        return "fresh"
    return "pending"


def registry_fallback(entry: dict[str, Any], local_digest: str | None) -> tuple[str | None, str | None]:
    if local_digest and entry.get("digest") != local_digest:
        return None, None
    return entry.get("label"), entry.get("digest")


def registry_token(registry: str, repo: str, audit: Any) -> str | None:
    try:
        # LinuxServer's public registry challenges use the GHCR token service.
        if registry in {"ghcr.io", "lscr.io"}:
            url = f"https://ghcr.io/token?service=ghcr.io&scope=repository:{repo}:pull"
        elif registry == "registry-1.docker.io":
            url = f"https://auth.docker.io/token?service=registry.docker.io&scope=repository:{repo}:pull"
        else:
            return None
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "patchdeck/0.1"}), timeout=15) as response:
            return json.load(response).get("token")
    except Exception as exc:
        audit("registry_token_failed", registry=registry, repo=repo, error=str(exc))
        return None


def registry_json(registry: str, repo: str, path: str, token: str | None, audit: Any, accept: str | None = None) -> tuple[Any | None, str | None]:
    headers = {"User-Agent": "patchdeck/0.1"}
    if accept:
        headers["Accept"] = accept
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        req = urllib.request.Request(f"https://{registry}/v2/{repo}/{path}", headers=headers)
        with urllib.request.urlopen(req, timeout=20) as response:
            digest = response.headers.get("Docker-Content-Digest")
            return json.load(response), digest
    except Exception as exc:
        audit("registry_json_failed", registry=registry, repo=repo, path=path, error=str(exc))
        return None, None


def latest_registry_version(image: str, audit: Any, arch: str = "amd64", os_name: str = "linux") -> tuple[str | None, str | None]:
    registry, repo, tag = image_ref_parts(image)
    token = registry_token(registry, repo, audit)
    accept = "application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json"
    manifest, top_digest = registry_json(registry, repo, f"manifests/{tag}", token, audit, accept)
    if not isinstance(manifest, dict):
        return None, top_digest
    selected = manifest
    media_type = str(manifest.get("mediaType") or "")
    if "index" in media_type or "manifest.list" in media_type or manifest.get("manifests"):
        digest = None
        for item in manifest.get("manifests") or []:
            if not isinstance(item, dict):
                continue
            platform = item.get("platform") or {}
            if isinstance(platform, dict) and platform.get("architecture") == arch and platform.get("os") == os_name:
                digest = item.get("digest")
                break
        if not digest:
            # Never use a different platform's manifest as a fallback. Its
            # digest can make an amd64 service appear out of date because an
            # arm64 image changed (and vice versa).
            audit("registry_platform_not_found", registry=registry, repo=repo, tag=tag, arch=arch, os=os_name)
            return None, None
        selected_candidate, _selected_digest = registry_json(
            registry, repo, f"manifests/{digest}", token, audit, accept
        )
        if not isinstance(selected_candidate, dict):
            return None, None
        selected = selected_candidate
    config_digest = ((selected or {}).get("config") or {}).get("digest")
    if not config_digest:
        return None, top_digest
    config, _config_digest = registry_json(registry, repo, f"blobs/{config_digest}", token, audit)
    labels = (((config or {}).get("config") or {}).get("Labels") or {})
    return label_version(labels), top_digest


def registry_refresh_allowed(settings: Settings, now: float | None = None) -> bool:
    local = time.localtime(now or time.time())
    current_minute = local.tm_hour * 60 + local.tm_min
    start_minute = settings.registry_refresh_hour * 60 + settings.registry_refresh_minute
    return start_minute <= current_minute < start_minute + settings.registry_refresh_window_minutes


def current_repo_digest(details: dict[str, Any] | None, image: str) -> str | None:
    if not details:
        return None
    registry, repo, _tag = image_ref_parts(image)
    candidates = {repo, f"{registry}/{repo}"}
    if registry == "registry-1.docker.io":
        candidates.add(repo.removeprefix("library/"))
    for item in details.get("RepoDigests") or []:
        if "@" not in item:
            continue
        name, digest = item.split("@", 1)
        if name in candidates or name.endswith("/" + repo) or name.endswith("/" + repo.removeprefix("library/")):
            return digest
    return None


def short_digest(digest: str | None) -> str | None:
    if not digest:
        return None
    return digest[:19]


def mqtt_enabled(settings: Settings) -> bool:
    return bool(settings.mqtt_enabled and settings.mqtt_host)


def force_mqtt_enabled(settings: Settings) -> Settings:
    data = settings.model_dump()
    data["mqtt_enabled"] = bool(settings.mqtt_host)
    return Settings.model_validate(data)


def env_bool(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}


def effective_settings(settings: Settings) -> Settings:
    data = settings.model_dump()
    env_map = {
        "mqtt_enabled": ("PATCHDECK_MQTT_ENABLED", "UPDATE_HUB_MQTT_ENABLED"),
        "mqtt_host": ("PATCHDECK_MQTT_HOST", "UPDATE_HUB_MQTT_HOST"),
        "mqtt_port": ("PATCHDECK_MQTT_PORT", "UPDATE_HUB_MQTT_PORT"),
        "mqtt_user": ("PATCHDECK_MQTT_USER", "UPDATE_HUB_MQTT_USER"),
        "mqtt_password": ("PATCHDECK_MQTT_PASSWORD", "UPDATE_HUB_MQTT_PASSWORD"),
        "mqtt_discovery_prefix": ("PATCHDECK_MQTT_DISCOVERY_PREFIX", "UPDATE_HUB_MQTT_DISCOVERY_PREFIX"),
        "mqtt_base_topic": ("PATCHDECK_MQTT_BASE_TOPIC", "UPDATE_HUB_MQTT_BASE_TOPIC"),
        "base_url": ("PATCHDECK_BASE_URL", "UPDATE_HUB_BASE_URL"),
    }
    for key, names in env_map.items():
        for name in names:
            value = os.environ.get(name)
            if value:
                if key == "mqtt_port":
                    data[key] = int(value)
                elif key == "mqtt_enabled":
                    data[key] = env_bool(value)
                else:
                    data[key] = value
                break
    cleanup = os.environ.get("PATCHDECK_MQTT_RETAINED_CLEANUP_TOPICS") or os.environ.get("UPDATE_HUB_MQTT_RETAINED_CLEANUP_TOPICS")
    if cleanup:
        data["mqtt_retained_cleanup_topics"] = [topic.strip() for topic in cleanup.split(",") if topic.strip()]
    return Settings.model_validate(data)


def mqtt_update_state_payload(
    s: ServiceStatus,
    in_progress: bool | None = None,
    update_percentage: int | float | None | object = _MQTT_UNSET,
) -> str:
    payload: dict[str, Any] = {
        "installed_version": s.current_version or "",
        "latest_version": (s.latest_version if s.update_available else s.current_version) or s.current_version or "",
        "title": s.name or s.id or "Update",
    }
    if s.release_notes_url:
        payload["release_url"] = s.release_notes_url
    if in_progress is None:
        in_progress = bool(s.update_in_progress)
    payload["in_progress"] = bool(in_progress)
    if update_percentage is _MQTT_UNSET and s.update_percentage is not None:
        payload["update_percentage"] = s.update_percentage
    elif update_percentage is not _MQTT_UNSET:
        payload["update_percentage"] = update_percentage
    return json.dumps(payload, separators=(",", ":"))


def mqtt_publish_discovery(
    settings: Settings,
    statuses: list[ServiceStatus],
    audit: Any,
    in_progress: bool | None = None,
    update_percentage: int | float | None | object = _MQTT_UNSET,
) -> None:
    if not mqtt_enabled(settings):
        return
    messages: list[tuple[str, str | bytes, bool]] = []
    for topic in settings.mqtt_retained_cleanup_topics:
        messages.append((topic, b"", True))
    for s in statuses:
        sid = s.id or s.service_id
        current = s.current_version or ""
        latest = (s.latest_version if s.update_available else current) or current
        base_topic = f"{settings.mqtt_base_topic}/{sid}"
        discovery_topic = f"{settings.mqtt_discovery_prefix}/update/patchdeck_{sid}/config"
        discovery_payload: dict[str, Any] = {
            "name": "Container Update",
            "unique_id": f"patchdeck_{sid}",
            "object_id": f"patchdeck_{sid}",
            "state_topic": f"{base_topic}/json",
            "latest_version_topic": f"{base_topic}/latest_version",
            "device_class": "firmware",
            "entity_category": "diagnostic",
            "display_precision": 0,
            "device": {
                "identifiers": [f"patchdeck_{sid}"],
                "name": s.name or sid,
                "manufacturer": "Patchdeck",
            },
        }
        if s.update_enabled:
            discovery_payload.update(command_topic=f"{base_topic}/command", payload_install="install")
        if settings.base_url:
            discovery_payload["configuration_url"] = settings.base_url
        if s.release_notes_url:
            discovery_payload["release_url"] = s.release_notes_url
        messages.append((f"{base_topic}/installed_version", b"", True))
        messages.append((discovery_topic, json.dumps(discovery_payload), True))
        messages.append((f"{base_topic}/state", current, True))
        messages.append((f"{base_topic}/json", mqtt_update_state_payload(s, in_progress, update_percentage), True))
        messages.append((f"{base_topic}/latest_version", latest or "", True))
    ok = mqtt_publish_batch(settings, messages, audit)
    audit("mqtt_discovery_published", ok=ok, count=len(statuses), cleanup_topics=len(settings.mqtt_retained_cleanup_topics))


def mqtt_cleanup_messages(settings: Settings, statuses: list[ServiceStatus]) -> list[tuple[str, str | bytes, bool]]:
    messages: list[tuple[str, str | bytes, bool]] = []
    for topic in settings.mqtt_retained_cleanup_topics:
        messages.append((topic, b"", True))
    for s in statuses:
        sid = s.id or s.service_id
        base_topic = f"{settings.mqtt_base_topic}/{sid}"
        discovery_topic = f"{settings.mqtt_discovery_prefix}/update/patchdeck_{sid}/config"
        legacy_discovery_topic = f"{settings.mqtt_discovery_prefix}/update/{sid}/config"
        messages.extend([
            (discovery_topic, b"", True),
            (legacy_discovery_topic, b"", True),
            (f"{base_topic}/state", b"", True),
            (f"{base_topic}/json", b"", True),
            (f"{base_topic}/latest_version", b"", True),
            (f"{base_topic}/installed_version", b"", True),
        ])
    return messages


def mqtt_publish_cleanup(settings: Settings, statuses: list[ServiceStatus], audit: Any) -> bool:
    if not mqtt_enabled(settings):
        return False
    messages = mqtt_cleanup_messages(settings, statuses)
    ok = mqtt_publish_batch(settings, messages, audit)
    audit("mqtt_cleanup_published", ok=ok, count=len(statuses), messages=len(messages))
    return ok


def _mqtt_encode_str(s: str) -> bytes:
    b = s.encode("utf-8")
    return struct.pack("!H", len(b)) + b


def _mqtt_remaining_length(length: int) -> bytes:
    out = b""
    while True:
        byte = length & 0x7F
        length >>= 7
        if length:
            byte |= 0x80
        out += bytes([byte])
        if not length:
            break
    return out


def mqtt_publish_batch(settings: Settings, messages: list[tuple[str, str | bytes, bool]], audit: Any) -> bool:
    if not mqtt_enabled(settings):
        return False
    try:
        sock = socket.create_connection((settings.mqtt_host, settings.mqtt_port), timeout=10)
    except Exception as exc:
        audit("mqtt_connect_failed", error=str(exc))
        return False
    try:
        client_id = b"patchdeck-pub"
        payload = _mqtt_encode_str("MQTT") + bytes([4, 0xC2, 0, 60])
        payload += _mqtt_encode_str(client_id.decode())
        payload += _mqtt_encode_str(settings.mqtt_user)
        payload += _mqtt_encode_str(settings.mqtt_password)
        sock.sendall(bytes([0x10]) + _mqtt_remaining_length(len(payload)) + payload)
        connack = sock.recv(4)
        if len(connack) < 4 or connack[0] != 0x20 or connack[3] != 0:
            audit("mqtt_connack_failed", code=list(connack))
            return False
        for topic, msg, retain in messages:
            if isinstance(msg, str):
                msg = msg.encode("utf-8")
            flags = 0x31 if retain else 0x30
            pkt_payload = _mqtt_encode_str(topic) + msg
            sock.sendall(bytes([flags]) + _mqtt_remaining_length(len(pkt_payload)) + pkt_payload)
        sock.sendall(b"\xe0\x00")
        return True
    except Exception as exc:
        audit("mqtt_publish_failed", error=str(exc))
        return False
    finally:
        try:
            sock.close()
        except Exception:
            pass


def _mqtt_read_packet(sock: socket.socket) -> tuple[int, bytes] | None:
    first = sock.recv(1)
    if not first:
        return None
    multiplier = 1
    remaining = 0
    while True:
        raw = sock.recv(1)
        if not raw:
            return None
        encoded = raw[0]
        remaining += (encoded & 127) * multiplier
        if not encoded & 128:
            break
        multiplier *= 128
        if multiplier > 128 * 128 * 128:
            raise ValueError("Malformed MQTT remaining length")
    payload = b""
    while len(payload) < remaining:
        chunk = sock.recv(remaining - len(payload))
        if not chunk:
            return None
        payload += chunk
    return first[0], payload


def mqtt_connect(settings: Settings, client_id: str, audit: Any, keepalive: int = 60) -> socket.socket | None:
    if not mqtt_enabled(settings):
        return None
    try:
        sock = socket.create_connection((settings.mqtt_host, settings.mqtt_port), timeout=15)
        sock.settimeout(max(15, keepalive + 10) if keepalive else 15)
        payload = _mqtt_encode_str("MQTT") + bytes([4, 0xC2]) + struct.pack("!H", keepalive)
        payload += _mqtt_encode_str(client_id)
        payload += _mqtt_encode_str(settings.mqtt_user)
        payload += _mqtt_encode_str(settings.mqtt_password)
        sock.sendall(bytes([0x10]) + _mqtt_remaining_length(len(payload)) + payload)
        packet = _mqtt_read_packet(sock)
        if not packet or packet[0] != 0x20 or len(packet[1]) < 2 or packet[1][1] != 0:
            audit("mqtt_connack_failed", client_id=client_id, code=list(packet[1]) if packet else [])
            sock.close()
            return None
        return sock
    except Exception as exc:
        audit("mqtt_connect_failed", client_id=client_id, error=str(exc))
        return None


def mqtt_subscribe(sock: socket.socket, topic: str, audit: Any) -> bool:
    packet_id = 1
    payload = struct.pack("!H", packet_id) + _mqtt_encode_str(topic) + bytes([0])
    sock.sendall(bytes([0x82]) + _mqtt_remaining_length(len(payload)))
    sock.sendall(payload)
    packet = _mqtt_read_packet(sock)
    ok = bool(packet and packet[0] == 0x90 and len(packet[1]) >= 3 and packet[1][-1] != 0x80)
    if not ok:
        audit("mqtt_subscribe_failed", topic=topic, packet=list(packet[1]) if packet else [])
    return ok


def main_cli(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) == 2 and args[0] == "self-update-helper":
        return run_self_update_helper(args[1])
    if args:
        print("Usage: python -m patchdeck.update_engine self-update-helper <job-file>", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main_cli())
