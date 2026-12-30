# Patchdeck

Patchdeck helps you check and update Docker Compose services on a Linux server. Compare installed and available versions, review release notes, and choose which updates to install. You can also manage updates from Home Assistant over MQTT.

[Quick start](#quick-start) · [Docker import and sync](#docker-import-and-service-sync) · [Mobile screenshots](#on-your-phone) · [Home Assistant](#mqtt-and-home-assistant)

![Patchdeck dashboard comparing installed and available versions for five services, with updates for Home Assistant and Grocy](docs/screenshots/overview.png)

*Screenshots show the development build with sample data. Patchdeck installs updates only on request, one service at a time.*

> [!WARNING]
> Patchdeck has no built-in sign-in. Mounting the Docker socket gives it administrative control over the host. Keep it on a trusted network or behind authenticated access.

## Quick Start

Create a Compose file using the versioned image below. To try the dashboard and Docker sync shown here, change the image to `ghcr.io/bxjrke/patchdeck:main`. That tag tracks the development branch.

```yaml
services:
  patchdeck:
    image: ghcr.io/bxjrke/patchdeck:0.6.3
    container_name: patchdeck
    restart: unless-stopped
    ports:
      - "8000:8000"
    volumes:
      - /your/own/path/patchdeck:/data
      - /var/run/docker.sock:/var/run/docker.sock
      - /your/compose/files:/your/compose/files
```

Replace the two example host paths, then start Patchdeck:

```bash
docker compose up -d
```

Open `http://SERVER:8000` and go to **Settings → Docker import**. Choose individual containers or use **Add all** on the development build.

The Compose-files mount is optional for discovery and update-status checks, but required before Patchdeck can run Compose updates. Keep host and container paths identical where possible because Docker Compose labels normally contain absolute host paths.

See the [Docker deployment guide](docs/DOCKER.md) for volume details, MQTT setup, image tags, architectures, and deployment guidance.

## Docker import and service sync

![Docker import settings with Add all, individual selection, and a switch showing the last sync with two additions and one removal](docs/screenshots/docker-import.png)

In **Settings → Docker import** on `main`, choose how Patchdeck maintains your list.

- **Add all** imports missing containers once, including stopped containers. Existing names and update permissions are preserved. You can still choose containers individually.
- **Keep services in sync** is off by default. When enabled, Patchdeck checks Docker immediately, on startup and every five minutes. It adds new containers and removes entries for deleted containers, including previously configured Docker services with an explicit container. Patchdeck itself and custom adapters stay in the list. Switch it off to keep the current list as it is.

Manual installation is enabled by default for imported containers with a Compose service name, readable Compose files and an accessible project directory. This also applies to services previously added by bulk import or sync. Turn off **Updates allowed** in a service's settings to keep it read-only across future scans and restarts. Sync never installs updates or starts, stops or deletes a Docker container.

The overview explains why installation is unavailable. For example, a standalone container can have a newer image but no Compose file. If the file exists on the host, check that Patchdeck can read it at the same path inside the container. When updates are disabled in settings, the message links directly to the service's switch.

Removing a service by hand during sync excludes its container from later automatic imports. Use **Add all** or choose the container individually to include it again. Before automatic removal, Patchdeck saves the previous list in `services.before-docker-sync.json` in the data directory. Each removal batch replaces this snapshot.

## On your phone

Search for a service and expand it to see its image, version and last registry check. During a batch update, the dashboard shows which image is downloading and which service is next.

<p align="center">
  <a href="docs/screenshots/service-details.png"><img src="docs/screenshots/service-details.png" width="43%" align="top" alt="Light theme on mobile with Home Assistant expanded and its Check again button"></a>
  &nbsp;
  <a href="docs/screenshots/update-progress.png"><img src="docs/screenshots/update-progress.png" width="43%" align="top" alt="German dark theme on mobile with Home Assistant at 64 percent and Grocy next in the queue"></a>
</p>

## Features

- Service overview with installed and latest image versions where they can be detected.
- Search by service, container, or image and filter by pending updates or issues. The bulk action applies to visible, update-enabled services.
- Expand a row to check a single service, review its image and last update, or see when the registry last responded successfully.
- Manual updates through `docker compose pull` and `docker compose up -d --no-deps`.
- Docker scan/import with automatic Compose project, file, service, image, and container detection.
- Safe Patchdeck self-updates through an ephemeral helper container.
- Persistent update progress, last-run results, audit log, and global update lock.
- Registry-result caching and manual forced refresh.
- Home Assistant MQTT discovery with one `update` entity per configured service.
- MQTT install commands, installed/latest versions, release-note links, and update progress.
- Local icon cache with optional per-service icon overrides.
- Optional release-note URLs and version-based URL templates.
- Release-note link testing.
- English UI with German translation.
- Multi-architecture images for `linux/amd64` and `linux/arm64`.

## Translations

Patchdeck's default UI copy is English. Translations live in standalone JSON files under `src/patchdeck/static/i18n/`, with one file per language code, for example `en.json` and `de.json`.

To add a language by pull request:

1. Copy `src/patchdeck/static/i18n/en.json` to a new file named with a simple language code such as `fr.json` or `pt-BR.json`.
2. Translate every value, keep every key unchanged, and make sure the new file has the same key set as `en.json`.
3. Add an option for the language in the settings page language selector in `src/patchdeck/main.py`.
4. Run the test suite before opening the pull request.

## Self-Updates

Patchdeck updates itself without a second permanent service or a separate host installation.

When a self-update is requested, Patchdeck starts a temporary container named:

```text
patchdeck-self-update-helper-<job-id>
```

The helper inherits Patchdeck's existing mounts, validates the running Patchdeck container and its Compose labels, pulls the image, recreates only the Patchdeck Compose service, waits for the replacement container to become healthy, and writes the result to `/data`. It then removes itself automatically.

The helper runs independently from the Patchdeck app container, so stopping the old app container does not interrupt the Compose recreate operation.

Self-updates require:

- the Docker socket mounted read-write;
- Patchdeck itself running as a Docker Compose service;
- absolute Compose file and project paths in Docker's Compose labels;
- Patchdeck's Compose files available inside the container at those same paths;
- persistent `/data` storage.

## MQTT and Home Assistant

MQTT is optional and disabled by default. Enable it in the settings UI or set:

```text
PATCHDECK_MQTT_ENABLED=true
PATCHDECK_MQTT_HOST=your-mqtt-broker
```

A configured MQTT host alone does not enable publishing.

When active, Patchdeck publishes one Home Assistant `update` entity per configured service. Entities can report the installed version, latest version, update availability, release-note URL, and update progress. If updates are enabled for the service, Home Assistant can trigger the same manual update action.

Default topics:

```text
homeassistant/update/patchdeck_<service-id>/config
patchdeck/<service-id>/state
patchdeck/<service-id>/latest_version
patchdeck/<service-id>/json
patchdeck/<service-id>/command
```

The JSON topic is the Home Assistant entity state topic and includes `in_progress` and `update_percentage`. The plain-string `/state` topic remains available for compatibility with other consumers.

When MQTT is disabled after being active, Patchdeck clears its retained discovery and state messages so stale Home Assistant entities do not linger.

## Release Notes

Each service can optionally provide a release-notes source:

- Empty: no release-notes link.
- `homeassistant`: Patchdeck's built-in Home Assistant release-notes lookup.
- A fixed `https://` or `http://` URL.
- A URL template containing `{version}`, `{version_url}`, `{major}`, `{minor}`, or `{patch}`.

Examples:

```text
homeassistant
https://github.com/example/app/releases/tag/{version}
https://example.test/changelog/{major}/{minor}
```

## Security

Mounting `/var/run/docker.sock` gives Patchdeck effective control over the host Docker daemon. Treat access to Patchdeck like administrative access to the server.

Recommended deployment:

- Keep Patchdeck on a private LAN or VPN.
- Use a reverse proxy with authentication if more than trusted operators can reach it.
- Do not expose Patchdeck directly to the public internet.
- Enable update actions only for services you intend Patchdeck to manage.
- Back up `/data` before major upgrades.

Patchdeck intentionally does not implement its own user or permission system. The bundled UI sends a custom header on every state-changing API call, and stored MQTT passwords are write-only over HTTP. These are defense-in-depth measures, not authentication.

## Development

Patchdeck supports Python 3.11 and 3.12 and uses [uv](https://docs.astral.sh/uv/) for a reproducible development environment:

```bash
uv sync --locked --extra dev
uv run --no-sync pytest -q
uv run --no-sync ruff check src tests
uv run --no-sync mypy src/patchdeck
```

Optional browser regression checks and the HIG review are documented in [the UI review](docs/UI_REVIEW.md).

The test bootstrap always redirects `PATCHDECK_DATA_DIR` to a temporary directory. Running the suite therefore cannot modify the checked-out `data/` directory.

Read [the architecture guide](docs/ARCHITECTURE.md) before changing persistence, update execution, or runtime ownership. Dependency changes must update `uv.lock`.

## Container Images

Images are published at:

```text
ghcr.io/bxjrke/patchdeck
```

Use a versioned tag for normal installations. The `main` tag tracks unreleased development and is intended for testing.

Release and deployment details:

- [Architecture guide](docs/ARCHITECTURE.md)
- [Docker deployment guide](docs/DOCKER.md)
- [Release history](https://github.com/bxjrke/patchdeck/releases)
- [Roadmap](ROADMAP.md)

## License

Patchdeck is released under the [MIT License](LICENSE).
