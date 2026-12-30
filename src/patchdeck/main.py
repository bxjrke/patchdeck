from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import __version__
from .api import ensure_self_service as ensure_runtime_self_service
from .api import router as api_router
from .assets import (
    PATCHDECK_APPLE_ICON_URL,
    PATCHDECK_FAVICON_URL,
    PATCHDECK_SVG_FAVICON_URL,
    STATIC_ASSET_VERSION,
)
from .runtime import AppRuntime

UNSAFE_HTTP_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
WRITE_REQUEST_HEADER = "X-Patchdeck-Request"


def add_security_headers(response: Response, *, no_store: bool = False) -> Response:
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    if no_store:
        response.headers["Cache-Control"] = "no-store"
    return response


def create_app(
    runtime_instance: AppRuntime | None = None,
    *,
    start_background_tasks: bool = True,
) -> FastAPI:
    runtime_instance = runtime_instance or AppRuntime.create()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        ensure_runtime_self_service(runtime_instance)
        if start_background_tasks:
            runtime_instance.engine.start_background_tasks()
        try:
            yield
        finally:
            runtime_instance.engine.stop_background_tasks()

    application = FastAPI(title="Patchdeck", version=__version__, lifespan=lifespan)
    application.state.runtime = runtime_instance
    application.include_router(api_router)
    application.mount("/static", StaticFiles(packages=[("patchdeck", "static")]), name="static")

    @application.middleware("http")
    async def security_boundary(request: Request, call_next):
        is_api_request = request.url.path.startswith("/api/")
        if (
            is_api_request
            and request.method in UNSAFE_HTTP_METHODS
            and request.headers.get(WRITE_REQUEST_HEADER) != "1"
        ):
            return add_security_headers(
                JSONResponse(
                    status_code=403,
                    content={
                        "detail": (
                            f"{WRITE_REQUEST_HEADER}: 1 is required for "
                            "state-changing API requests."
                        )
                    },
                ),
                no_store=True,
            )
        response = await call_next(request)
        if request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"
        return add_security_headers(response, no_store=is_api_request)

    @application.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        return page_response("home")

    @application.get("/settings", response_class=HTMLResponse)
    def settings_page() -> HTMLResponse:
        return page_response("settings")

    @application.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return application


def page_response(active: str) -> HTMLResponse:
    response = HTMLResponse(page_html(active))
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self'; "
        "img-src 'self' data: https:; "
        "connect-src 'self'; "
        "object-src 'none'; "
        "base-uri 'none'; "
        "frame-ancestors 'none'; "
        "form-action 'self'"
    )
    return response


runtime = AppRuntime.create()
store = runtime.store
engine = runtime.engine
app = create_app(runtime)


def ensure_self_service() -> None:
    """Backward-compatible helper for callers that use the module runtime."""

    ensure_runtime_self_service(AppRuntime(store=store, engine=engine))


def page_html(active: str) -> str:
    if active not in {"home", "settings"}:
        raise ValueError(f"Unknown page: {active}")
    content = HOME_VIEW if active == "home" else SETTINGS_VIEW
    script_name = "home.js" if active == "home" else "settings.js"
    nav_href, nav_icon, nav_key, nav_label = (
        ("/settings", "settings", "settings", "Settings")
        if active == "home"
        else ("/", "arrow-left", "overview", "Overview")
    )
    return f'''<!doctype html>
<html lang="en" data-theme="system" data-asset-version="{STATIC_ASSET_VERSION}">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover, interactive-widget=resizes-content">
  <meta name="theme-color" media="(prefers-color-scheme: light)" content="#f6f8fb">
  <meta name="theme-color" media="(prefers-color-scheme: dark)" content="#0f172a">
  <meta name="color-scheme" content="light dark">
  <meta name="description" content="Your Docker Compose services, versions and manual updates in one place.">
  <title>{"Settings · " if active == "settings" else ""}Patchdeck</title>
  <link rel="icon" type="image/png" sizes="32x32" href="{PATCHDECK_FAVICON_URL}">
  <link rel="icon" type="image/svg+xml" href="{PATCHDECK_SVG_FAVICON_URL}">
  <link rel="apple-touch-icon" sizes="180x180" href="{PATCHDECK_APPLE_ICON_URL}">
  <script src="/static/theme.js?{STATIC_ASSET_VERSION}"></script>
  <link rel="stylesheet" href="/static/app.css?{STATIC_ASSET_VERSION}">
</head>
<body>
  <a class="skip-link" href="#content" data-i18n="skipToContent">Skip to content</a>
  <main class="shell">
    <header class="topbar">
      <div class="brand-row">
        <a class="title-link" href="/" aria-label="Patchdeck home" data-i18n-aria-label="patchdeckHome"><h1>Patchdeck</h1></a>
        <a class="settings-link icon-button" href="{nav_href}" data-i18n-aria-label="{nav_key}" aria-label="{nav_label}"><i data-lucide="{nav_icon}" aria-hidden="true"></i><span data-i18n="{nav_key}">{nav_label}</span></a>
      </div>
      <div id="home-feedback" class="feedback" role="status" aria-live="polite" hidden></div>
    </header>

    <div id="content" tabindex="-1">{content}</div>

    <footer class="footer"><span class="version" aria-label="Patchdeck version">Patchdeck {__version__}</span></footer>
  </main>
  <script defer src="/static/common.js?{STATIC_ASSET_VERSION}"></script>
  <script defer src="/static/{script_name}?{STATIC_ASSET_VERSION}"></script>
</body>
</html>'''


HOME_VIEW = '''
    <section id="home-view">
      <div class="summary">
        <div class="page-intro">
          <h2 data-i18n="overview">Overview</h2>
          <p id="snapshot-info" role="status"><span id="summary-services" data-i18n="loadingServices">Loading services…</span><span id="snapshot-time"></span></p>
        </div>
        <div class="summary-actions" role="group" aria-label="Service overview actions" data-i18n-aria-label="serviceOverviewActions">
          <button type="button" id="refresh-status" class="secondary badge-action" data-action="refresh-all-services" disabled><i data-lucide="refresh-cw" aria-hidden="true"></i><span data-i18n="refreshUpdates">Check for updates</span></button>
          <button type="button" id="update-all" class="badge-action" data-action="run-all-updates" hidden></button>
        </div>
      </div>
      <div id="load-warning" class="feedback" role="alert" hidden>
        <p></p><button class="secondary" type="button" data-action="retry-load" data-i18n="retry">Try again</button>
      </div>
      <p class="feedback" id="queue-warning" role="status" data-i18n="queueFailed" hidden>Update queue unavailable. Installation paused until reconnected.</p>
      <div class="service-toolbar" hidden>
        <div class="filters" role="group" aria-label="Filter services" data-i18n-aria-label="filterServices">
          <button type="button" data-filter="all" aria-pressed="true"><span data-i18n="allServices">All</span><span class="count"></span></button>
          <button type="button" data-filter="updates" aria-pressed="false"><span data-i18n="updates">Updates</span><span class="count"></span></button>
          <button type="button" data-filter="issues" aria-pressed="false"><span data-i18n="issues">Issues</span><span class="count"></span></button>
        </div>
        <label class="search"><i data-lucide="search" aria-hidden="true"></i><input id="service-search" type="search" aria-label="Search services" data-i18n-aria-label="searchServices" data-i18n-placeholder="searchServices" placeholder="Search services" autocomplete="off"></label>
      </div>
      <div class="service-list">
        <div class="columns" hidden aria-hidden="true">
          <span data-i18n="serviceHeading">Service</span>
          <span data-i18n="installed">Installed</span>
          <span data-i18n="available">Available</span>
          <span data-i18n="status">Status</span>
        </div>
        <div id="services" aria-busy="true">
          <div class="skeleton" aria-hidden="true"><div></div><div></div><div></div></div>
        </div>
        <div id="no-results" class="empty-state" hidden>
          <p role="status" data-i18n="noResults">No matching services.</p>
          <button type="button" class="secondary" data-action="clear-filters" data-i18n="clearFilters">Clear filters</button>
        </div>
      </div>
    </section>
'''


SETTINGS_VIEW = '''
    <section id="settings-view" aria-busy="true" inert>
      <div class="page-intro"><h2 data-i18n="settings">Settings</h2><p data-i18n="settingsIntro">Manage your services and preferences. Changes are saved automatically.</p></div>
      <section class="card">
        <div class="card-head">
          <div class="identity">
            <div class="logo placeholder" aria-hidden="true"><i data-lucide="sliders-horizontal"></i></div>
            <h2 data-i18n="settingsGeneral">General</h2>
          </div>
        </div>
        <div class="grid settings-grid general-fields">
          <label><span data-i18n="updateInterval">Update check interval</span><span class="input-suffix"><input id="update-interval" type="number" min="1" max="10080" required inputmode="numeric"><span>min</span></span></label>
          <label><span data-i18n="baseUrl">Base URL</span><input id="base-url" type="url" inputmode="url" autocapitalize="none" spellcheck="false" placeholder="https://patchdeck.example"></label>
          <label><span data-i18n="language">Language</span><select id="language"><option value="en">English</option><option value="de">Deutsch</option></select></label>
          <label><span data-i18n="theme">Color scheme</span><select id="theme"><option value="system" data-i18n="themeSystem">System</option><option value="dark" data-i18n="themeDark">Dark</option><option value="light" data-i18n="themeLight">Light</option></select></label>
        </div>
        <div id="settings-save-status" class="autosave-status" role="status" aria-live="polite" hidden></div>
      </section>

      <section class="card">
        <div class="card-head">
          <div class="identity">
            <div class="logo placeholder" aria-hidden="true"><i data-lucide="radio-tower"></i></div>
            <h2>MQTT</h2>
          </div>
        </div>
        <label class="toggle-row mqtt-toggle"><span id="mqtt-toggle-label" data-i18n="enableMqtt">Enable MQTT</span><span id="mqtt-state-label" aria-hidden="true">Inactive</span><input id="mqtt-enabled" type="checkbox" role="switch" aria-labelledby="mqtt-toggle-label" aria-describedby="mqtt-help"></label>
        <p id="mqtt-help" class="section-help" data-i18n="mqttHelp">Publish service update status to Home Assistant through your MQTT broker.</p>
        <div id="mqtt-fields" class="grid settings-grid">
          <label><span data-i18n="mqttHost">MQTT Host</span><input id="mqtt-host" autocapitalize="none" spellcheck="false" placeholder="mosquitto"></label>
          <label><span data-i18n="mqttPort">MQTT Port</span><input id="mqtt-port" type="number" min="1" max="65535" inputmode="numeric"></label>
          <label><span data-i18n="mqttUser">MQTT User</span><input id="mqtt-user" autocapitalize="none" spellcheck="false" autocomplete="username"></label>
          <label><span data-i18n="mqttPassword">MQTT password</span><input id="mqtt-password" type="password" autocomplete="new-password"></label>
          <label><span data-i18n="mqttPrefix">MQTT Discovery Prefix</span><input id="mqtt-prefix"></label>
          <label><span data-i18n="mqttTopic">MQTT Base Topic</span><input id="mqtt-topic"></label>
        </div>
      </section>

      <section class="card" id="docker-import">
        <div class="card-head">
          <div class="identity">
            <div class="logo placeholder" aria-hidden="true"><i data-lucide="container"></i></div>
            <h2 data-i18n="dockerImport">Docker Import</h2>
          </div>
        </div>
        <div class="docker-options">
          <div>
            <p data-i18n="dockerImportIntro">Add running and stopped containers at once. Manual updates are enabled by default when Patchdeck can read the Compose file.</p>
            <div class="actions">
              <button type="button" data-action="import-all"><i data-lucide="plus" aria-hidden="true"></i><span data-i18n="dockerAddAll">Add all</span></button>
              <button type="button" class="secondary" data-action="scan-docker" aria-controls="docker-candidates" aria-expanded="false"><i data-lucide="scan-line" aria-hidden="true"></i><span data-i18n="scanDocker">Choose individually</span></button>
            </div>
            <p id="docker-result" role="status" hidden></p>
          </div>
          <div>
            <label class="toggle-row docker-toggle">
              <span id="docker-toggle-label" data-i18n="dockerAutoSync">Keep services in sync</span>
              <input id="docker-auto-sync" type="checkbox" role="switch" aria-labelledby="docker-toggle-label" aria-describedby="docker-sync-help">
            </label>
            <p id="docker-sync-help" data-i18n="dockerSyncHelp">Patchdeck checks now and every 5 minutes. It adds new containers and removes services from the list when their containers are deleted.</p>
            <p id="docker-sync-status" role="status" hidden></p>
          </div>
        </div>
        <div id="docker-candidates" class="notice import-list" hidden></div>
      </section>

      <section class="card">
        <div class="card-head">
          <div class="identity">
            <div class="logo placeholder" aria-hidden="true"><i data-lucide="server"></i></div>
            <h2 data-i18n="services">Services</h2>
          </div>
        </div>
        <div class="settings-links"><a href="#docker-import"><i data-lucide="container" aria-hidden="true"></i><span data-i18n="dockerImport">Docker import</span></a><a href="#new-service"><i data-lucide="plus" aria-hidden="true"></i><span data-i18n="createService">Create service</span></a></div>
        <p class="section-help" data-i18n="serviceRemovalHelp">Removing a service only removes its Patchdeck configuration. The container keeps running.</p>
        <p class="section-help" id="docker-excluded" data-i18n="dockerExcluded" hidden>Manually removed services stay excluded from automatic sync.</p>
        <div id="service-undo" class="undo-list" aria-live="polite"></div>
        <div id="service-settings" class="details-stack notice" data-i18n="loadingServices">Loading services...</div>
      </section>

      <section class="card" id="new-service">
        <div class="card-head">
          <div class="identity">
            <div class="logo placeholder" aria-hidden="true"><i data-lucide="plus"></i></div>
            <h2 data-i18n="createService">Create service</h2>
          </div>
        </div>
        <div class="grid settings-grid">
          <label><span>ID</span><input id="service-id" required pattern="[a-z0-9]([a-z0-9_]|-){1,63}" autocapitalize="none" spellcheck="false" placeholder="homeassistant"></label>
          <label><span data-i18n="name">Display name</span><input id="service-name" required placeholder="Home Assistant"></label>
          <label class="toggle-row"><span data-i18n="manualUpdateAction">Allow manual Compose updates</span><input id="service-update-action" type="checkbox" role="switch" checked></label>
          <label><span data-i18n="container">Container name</span><input id="service-container" placeholder="homeassistant"></label>
          <label class="wide"><span data-i18n="iconPath">Icon path</span><input id="service-logo-url" placeholder="/data/icons/homeassistant.svg or https://example/icon.svg"></label>
          <label class="wide"><span data-i18n="releaseNotesField">Release notes source</span><input id="service-release-notes" placeholder="homeassistant"><small data-i18n="releaseNotesHelp">Optional. Use homeassistant for the built-in Home Assistant lookup, or enter a URL. URLs may include {version}, which is replaced with the detected version.</small><button type="button" class="secondary release-notes-preview" data-action="preview-release-notes" data-selector="#service-release-notes"><i data-lucide="external-link" aria-hidden="true"></i><span data-i18n="previewReleaseNotes">Preview link</span></button></label>
          <div class="field-help wide"><span data-i18n="iconHelpTitle">Icons</span><strong data-i18n="iconHelp">Patchdeck detects icons from container and image automatically and stores found files locally. Set an icon path when you want to override it.</strong></div>
        </div>
        <div class="actions" data-save-action="create-service"></div>
      </section>
    </section>
'''
