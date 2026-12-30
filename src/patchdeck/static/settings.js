let settingsLoaded = false;
let settingsSaveTimer = null;
let settingsSaveVersion = 0;
let settingsSaveField = null;
let mqttPasswordDirty = false;
const serviceSaveRequests = new Map();
const removingServices = new Set();
const deletedServices = new Map();

async function loadSettingsPage() {
  await loadSettings();
  await loadServiceSettings();
  renderSaveButtons();
  wireAutosaveSettings();
  settingsLoaded = true;
  dockerToggle.addEventListener('change', saveDockerSync);
  monitorDockerSync();
  const view = document.querySelector('#settings-view');
  view.removeAttribute('aria-busy');
  view.removeAttribute('inert');
  refreshIcons();
  const serviceId = location.hash.match(/^#service-([a-z0-9][a-z0-9_-]{1,63})$/)?.[1];
  if (serviceId) {
    toggleServiceSettings(serviceId);
    const control = document.getElementById('edit-update-action-' + serviceId);
    control?.focus({preventScroll: true});
    control?.closest('.service-config')?.scrollIntoView({block: 'center'});
  }
}

async function loadSettings() {
  const data = await getJson('/api/settings');
  applyTheme(data.theme);
  dockerToggle.checked = Boolean(data.docker_auto_sync);
  await selectLanguage(data.language || 'en');
  applyI18n();
  document.querySelector('#update-interval').value = data.update_interval_minutes;
  document.querySelector('#language').value = currentLanguage;
  document.querySelector('#mqtt-enabled').checked = Boolean(data.mqtt_enabled);
  document.querySelector('#mqtt-host').value = data.mqtt_host || '';
  document.querySelector('#mqtt-port').value = data.mqtt_port || 1883;
  document.querySelector('#mqtt-user').value = data.mqtt_user || '';
  document.querySelector('#mqtt-password').value = '';
  mqttPasswordDirty = false;
  document.querySelector('#mqtt-prefix').value = data.mqtt_discovery_prefix;
  document.querySelector('#mqtt-topic').value = data.mqtt_base_topic;
  document.querySelector('#base-url').value = data.base_url || '';
  document.querySelector('#theme').value = data.theme;
  updateMqttVisibility();
  refreshIcons();
}

function renderSaveButtons() {
  document.querySelector('[data-save-action="create-service"]').innerHTML = saveButton('create-service', 'add');
}

function wireAutosaveSettings() {
  document.querySelector('#language').addEventListener('change', async event => {
    await selectLanguage(event.target.value);
    applyI18n();
    updateMqttVisibility();
    renderSaveButtons();
    renderDeletedServices();
    closeDockerCandidates();
    dockerResult.hidden = true;
    monitorDockerSync();
    loadServiceSettings().catch(() => showActionFeedback(tr('statusLoadFailed')));
    saveSettingsSoon(0, event.target);
  });
  document.querySelector('#theme').addEventListener('change', event => {
    applyTheme(event.target.value);
    saveSettingsSoon(0, event.target);
  });
  document.querySelector('#mqtt-enabled').addEventListener('change', event => {
    updateMqttVisibility();
    saveSettingsSoon(0, event.target);
  });
  document.querySelectorAll('#update-interval, #base-url, #mqtt-host, #mqtt-port, #mqtt-user, #mqtt-prefix, #mqtt-topic').forEach(node => {
    node.addEventListener('input', event => saveSettingsSoon(500, event.target));
    node.addEventListener('change', event => saveSettingsSoon(0, event.target));
  });
  const mqttPassword = document.querySelector('#mqtt-password');
  mqttPassword.addEventListener('input', event => { mqttPasswordDirty = true; saveSettingsSoon(500, event.target); });
  mqttPassword.addEventListener('change', event => { mqttPasswordDirty = true; saveSettingsSoon(0, event.target); });
}

function updateMqttVisibility() {
  const enabled = document.querySelector('#mqtt-enabled').checked;
  document.querySelector('#mqtt-fields').hidden = !enabled;
  document.querySelector('#mqtt-state-label').textContent = enabled ? tr('active') : tr('inactive');
}

function saveSettingsSoon(delay = 500, field = null) {
  if (!settingsLoaded) return;
  clearTimeout(settingsSaveTimer);
  settingsSaveField = field || settingsSaveField;
  const version = ++settingsSaveVersion;
  if (!validateFields(document.querySelectorAll('#update-interval, #base-url, #mqtt-port'))) {
    showSaveStatus(document.querySelector('#settings-save-status'), 'invalid');
    return;
  }
  showSaveStatus(document.querySelector('#settings-save-status'), 'saving');
  settingsSaveTimer = setTimeout(() => saveSettings(version), delay);
}

function validateFields(fields, focus = false) {
  let firstInvalid = null;
  for (const field of fields) {
    field.setCustomValidity(field.required && !field.value.trim() ? tr('fieldRequired') : '');
    const valid = field.checkValidity();
    const errorId = field.id + '-error';
    let error = document.getElementById(errorId);
    field.setAttribute('aria-invalid', String(!valid));
    if (!valid) {
      firstInvalid ||= field;
      if (!error) {
        error = document.createElement('small');
        error.id = errorId;
        error.className = 'field-error';
        field.closest('label').appendChild(error);
      }
      const state = field.validity;
      error.textContent = state.rangeUnderflow || state.rangeOverflow
        ? tr('fieldRange').replace('{min}', field.min).replace('{max}', field.max)
        : (state.typeMismatch ? tr('fieldUrl') : (state.patternMismatch ? tr('serviceIdHelp') : field.validationMessage));
      error.hidden = false;
      const descriptions = new Set((field.getAttribute('aria-describedby') || '').split(' ').filter(Boolean));
      descriptions.add(errorId);
      field.setAttribute('aria-describedby', [...descriptions].join(' '));
    } else if (error) {
      error.hidden = true;
    }
  }
  if (focus && firstInvalid) firstInvalid.focus();
  return !firstInvalid;
}

function readSettingsPayload() {
  const payload = {
    update_interval_minutes: Number(document.querySelector('#update-interval').value),
    language: document.querySelector('#language').value,
    mqtt_enabled: document.querySelector('#mqtt-enabled').checked,
    mqtt_host: document.querySelector('#mqtt-host').value.trim(),
    mqtt_port: Number(document.querySelector('#mqtt-port').value || 1883),
    mqtt_user: document.querySelector('#mqtt-user').value.trim(),
    mqtt_discovery_prefix: document.querySelector('#mqtt-prefix').value,
    mqtt_base_topic: document.querySelector('#mqtt-topic').value,
    base_url: document.querySelector('#base-url').value.trim(),
    theme: document.querySelector('#theme').value
  };
  if (mqttPasswordDirty) payload.mqtt_password = document.querySelector('#mqtt-password').value;
  return payload;
}

function showSaveFeedback(field) {
  const target = field?.closest('label') || field;
  if (!target) return;
  clearTimeout(target.saveFeedbackTimer);
  target.classList.remove('save-success');
  void target.offsetWidth;
  target.classList.add('save-success');
  target.saveFeedbackTimer = setTimeout(() => target.classList.remove('save-success'), 1900);
}

function showSaveStatus(target, state, field = null) {
  if (!target) return;
  clearTimeout(target.saveStatusTimer);
  target.hidden = false;
  target.dataset.state = state;
  if (state === 'error') {
    target.innerHTML = '<span>' + esc(tr('saveFailed')) + '</span><button type="button" class="secondary" data-action="retry-save">' + esc(tr('retry')) + '</button>';
    return;
  }
  if (state === 'invalid') {
    target.textContent = tr('checkFields');
    return;
  }
  if (state === 'saved') {
    target.textContent = tr('changesSaved');
    showSaveFeedback(field);
    return;
  }
  target.textContent = tr('saving');
}

function retrySave(target) {
  const id = target?.dataset.serviceSaveStatus;
  if (id) {
    saveExistingServiceSoon(id, 0);
    return;
  }
  saveSettingsSoon(0);
}

async function saveSettings(version = settingsSaveVersion) {
  try {
    const response = await api('/api/settings', {method: 'PATCH', body: JSON.stringify(readSettingsPayload())});
    if (!response.ok) throw new Error('Settings save failed');
    if (version === settingsSaveVersion) {
      document.querySelector('#mqtt-password').value = '';
      mqttPasswordDirty = false;
      showSaveStatus(document.querySelector('#settings-save-status'), 'saved', settingsSaveField);
    }
  } catch {
    if (version === settingsSaveVersion) showSaveStatus(document.querySelector('#settings-save-status'), 'error');
  }
}

async function loadServiceSettings(preserveEdits = false) {
  const services = await getServices();
  const target = document.querySelector('#service-settings');
  target.removeAttribute('data-i18n');
  if (!services.length) {
    target.textContent = tr('noServices');
    return;
  }
  target.classList.remove('notice');
  const existing = new Map([...target.querySelectorAll('.service-config')].map(row => [row.dataset.serviceConfig, row]));
  if (!existing.size) target.replaceChildren();
  services.forEach((service, index) => {
    let row = existing.get(service.id);
    existing.delete(service.id);
    const markup = serviceDetails(service);
    const editing = row && (row.querySelector('[aria-expanded="true"]') || row.contains(document.activeElement));
    if (!row || !preserveEdits || (!editing && row.renderedMarkup !== markup)) {
      const template = document.createElement('template');
      template.innerHTML = markup;
      const next = template.content.firstElementChild;
      next.renderedMarkup = markup;
      row?.replaceWith(next);
      row = next;
    }
    if (target.children[index] !== row) target.insertBefore(row, target.children[index] || null);
  });
  for (const row of existing.values()) row.remove();
  wireServiceAutosave();
  refreshIcons();
}

function serviceDetails(service) {
  return '<section class="service-config" data-service-config="' + esc(service.id) + '" data-icon-slug="' + esc(service.icon_slug || '') + '" data-image="' + esc(service.image || '') + '" data-compose-file="' + esc(service.compose_file || '') + '" data-compose-project-dir="' + esc(service.compose_project_dir || '') + '" data-compose-service="' + esc(service.compose_service || '') + '">' +
    '<div class="service-summary">' +
      '<div class="identity">' + logoHtml(service) + '<span class="summary-title"><strong>' + esc(service.name) + '</strong><span>' + esc(service.id) + '</span></span></div>' +
      '<div class="service-actions">' +
        '<button type="button" class="secondary icon-only service-settings-toggle" title="' + esc(tr('edit')) + '" aria-label="' + esc(tr('edit') + ': ' + service.name) + '" aria-controls="details-' + esc(service.id) + '" aria-expanded="false" data-action="toggle-service-settings" data-service-id="' + esc(service.id) + '"><i data-lucide="settings" aria-hidden="true"></i></button>' +
        '<button type="button" class="danger icon-only" title="' + esc(tr('delete')) + '" aria-label="' + esc(tr('delete') + ': ' + service.name) + '" data-action="delete-service" data-service-id="' + esc(service.id) + '" ' + (service.id === 'patchdeck' ? 'disabled aria-disabled="true"' : '') + '><i data-lucide="trash-2" aria-hidden="true"></i></button>' +
      '</div>' +
    '</div>' +
    '<div class="details-body" id="details-' + esc(service.id) + '" hidden>' +
      '<div class="grid settings-grid">' +
        '<label><span>' + esc(tr('name')) + '</span><input id="edit-name-' + esc(service.id) + '" required value="' + esc(service.name) + '"></label>' +
        '<label class="toggle-row"><span>' + esc(tr('updateAllowed')) + '</span><input id="edit-update-action-' + esc(service.id) + '" type="checkbox" role="switch" ' + checked(Boolean(service.update_enabled)) + '></label>' +
        '<label><span>' + esc(tr('container')) + '</span><input id="edit-container-' + esc(service.id) + '" value="' + esc(service.container || '') + '"></label>' +
        '<label class="wide"><span>' + esc(tr('iconPath')) + '</span><input id="edit-logo-url-' + esc(service.id) + '" value="' + esc(service.logo_url || '') + '"></label>' +
        '<label class="wide"><span>' + esc(tr('releaseNotesField')) + '</span><input id="edit-release-notes-' + esc(service.id) + '" value="' + esc(service.release_notes || '') + '"><small>' + esc(tr('releaseNotesHelp')) + '</small></label>' +
      '</div>' +
      '<details class="technical-details"><summary>' + esc(tr('technicalDetails')) + '</summary>' +
        '<div class="docker-detail-list">' +
          dockerDetail(tr('iconSlug'), service.icon_slug || '-') +
          dockerDetail(tr('image'), service.image || '-') +
          dockerDetail(tr('composeFile'), service.compose_file || '-') +
          dockerDetail(tr('composeProject'), service.compose_project_dir || '-') +
          dockerDetail(tr('composeService'), service.compose_service || '-') +
        '</div>' +
      '</details>' +
      '<div class="actions">' +
        '<button type="button" class="secondary" data-action="refresh-service" data-service-id="' + esc(service.id) + '"><i data-lucide="refresh-cw" aria-hidden="true"></i><span>' + esc(tr('refresh')) + '</span></button>' +
      '</div>' +
      '<div class="autosave-status service-save-status" data-service-save-status="' + esc(service.id) + '" role="status" aria-live="polite" hidden></div>' +
    '</div>' +
  '</section>';
}

function checked(value) {
  return value ? 'checked' : '';
}

function dockerDetail(label, value) {
  return '<div><span>' + esc(label) + '</span><strong>' + esc(value) + '</strong></div>';
}

function toggleServiceSettings(id) {
  const section = document.querySelector('.service-config[data-service-config="' + CSS.escape(id) + '"]');
  const body = section?.querySelector('.details-body');
  const button = section?.querySelector('.service-settings-toggle');
  if (!body || !button) return;
  const expanded = body.hasAttribute('hidden');
  body.toggleAttribute('hidden', !expanded);
  button.setAttribute('aria-expanded', String(expanded));
}

function readServicePayload(id, prefix, existingId) {
  const section = existingId ? document.querySelector('.service-config[data-service-config="' + CSS.escape(existingId) + '"]') : null;
  return {
    id: existingId || document.querySelector('#service-id').value.trim(),
    name: document.querySelector(prefix + 'name-' + id).value.trim(),
    adapter: 'docker',
    update_policy: document.querySelector(prefix + 'update-action-' + id).checked ? 'manual' : 'disabled',
    update_enabled: document.querySelector(prefix + 'update-action-' + id).checked,
    container: document.querySelector(prefix + 'container-' + id).value.trim(),
    icon_slug: section?.dataset.iconSlug || '',
    image: section?.dataset.image || '',
    compose_file: section?.dataset.composeFile || '',
    compose_project_dir: section?.dataset.composeProjectDir || '',
    compose_service: section?.dataset.composeService || '',
    logo_url: document.querySelector(prefix + 'logo-url-' + id)?.value.trim() || '',
    release_notes: document.querySelector(prefix + 'release-notes-' + id)?.value.trim() || ''
  };
}

function previewReleaseNotes(selector) {
  const source = document.querySelector(selector)?.value.trim();
  if (!source) {
    window.alert(tr('releaseNotesPreviewMissing'));
    return;
  }
  const url = source === 'homeassistant'
    ? 'https://www.home-assistant.io/blog/categories/release-notes/'
    : source.replaceAll('{version_url}', encodeURIComponent('1.2.3')).replaceAll('{version}', '1.2.3').replaceAll('{major}', '1').replaceAll('{minor}', '2').replaceAll('{patch}', '3');
  try {
    const parsed = new URL(url);
    if (!['http:', 'https:'].includes(parsed.protocol)) throw new Error('unsupported protocol');
    window.open(parsed.href, '_blank', 'noopener,noreferrer');
  } catch (_error) {
    window.alert(tr('releaseNotesPreviewInvalid'));
  }
}

const serviceSaveTimers = {};
const serviceSaveVersions = {};
const serviceSaveFields = {};

function wireServiceAutosave() {
  document.querySelectorAll('.service-config').forEach(section => {
    if (section.dataset.wired) return;
    section.dataset.wired = 'true';
    const id = section.dataset.serviceConfig;
    section.querySelectorAll('input').forEach(node => {
      node.addEventListener('input', event => saveExistingServiceSoon(id, 500, event.target));
      node.addEventListener('change', event => saveExistingServiceSoon(id, 0, event.target));
    });
  });
}

function saveExistingServiceSoon(id, delay = 500, field = null) {
  if (removingServices.has(id)) return;
  clearTimeout(serviceSaveTimers[id]);
  serviceSaveFields[id] = field || serviceSaveFields[id];
  const version = (serviceSaveVersions[id] || 0) + 1;
  serviceSaveVersions[id] = version;
  const section = document.querySelector('[data-service-config="' + CSS.escape(id) + '"]');
  if (!validateFields(section.querySelectorAll('input:not([type="checkbox"])'))) {
    showSaveStatus(document.querySelector('[data-service-save-status="' + CSS.escape(id) + '"]'), 'invalid');
    return;
  }
  showSaveStatus(document.querySelector('[data-service-save-status="' + CSS.escape(id) + '"]'), 'saving');
  serviceSaveTimers[id] = setTimeout(() => saveExistingService(id, version), delay);
}

async function saveExistingService(id, version = serviceSaveVersions[id]) {
  const previous = serviceSaveRequests.get(id) || Promise.resolve();
  const request = previous.catch(() => {}).then(() => performServiceSave(id, version));
  serviceSaveRequests.set(id, request);
  try {
    await request;
  } finally {
    if (serviceSaveRequests.get(id) === request) serviceSaveRequests.delete(id);
  }
}

async function performServiceSave(id, version) {
  try {
    const payload = readServicePayload(id, '#edit-', id);
    const response = await api('/api/services/' + encodeURIComponent(id), {method: 'PUT', body: JSON.stringify(payload)});
    if (!response.ok) throw new Error('Service save failed');
    const service = await response.json();
    const section = document.querySelector('.service-config[data-service-config="' + CSS.escape(id) + '"]');
    if (section) {
      section.dataset.iconSlug = service.icon_slug || '';
      section.dataset.image = service.image || '';
      section.dataset.composeFile = service.compose_file || '';
      section.dataset.composeProjectDir = service.compose_project_dir || '';
      section.dataset.composeService = service.compose_service || '';
    }
    if (version === serviceSaveVersions[id]) showSaveStatus(document.querySelector('[data-service-save-status="' + CSS.escape(id) + '"]'), 'saved', serviceSaveFields[id]);
  } catch {
    if (version === serviceSaveVersions[id]) showSaveStatus(document.querySelector('[data-service-save-status="' + CSS.escape(id) + '"]'), 'error');
  }
}

async function createService() {
  if (!validateFields(document.querySelectorAll('#service-id, #service-name'), true)) return;
  const id = document.querySelector('#service-id').value.trim();
  const payload = {
    id,
    name: document.querySelector('#service-name').value.trim(),
    adapter: 'docker',
    enabled: true,
    use_compose_defaults: document.querySelector('#service-update-action').checked,
    update_policy: 'disabled',
    update_enabled: false,
    container: document.querySelector('#service-container').value.trim(),
    release_notes: document.querySelector('#service-release-notes').value.trim(),
    logo_url: document.querySelector('#service-logo-url').value.trim(),
    metadata: {}
  };
  const response = await api('/api/services/' + encodeURIComponent(id), {method: 'PUT', body: JSON.stringify(payload)});
  if (!response.ok) throw new Error('Could not create service');
  await loadServiceSettings();
}

async function refreshService(id) {
  const response = await api('/api/services/' + encodeURIComponent(id) + '/refresh', {method: 'POST', body: '{}'});
  if (!response.ok) throw new Error('Could not refresh service');
  await loadServiceSettings();
}

async function deleteService(id) {
  if (removingServices.has(id)) return;
  removingServices.add(id);
  clearTimeout(serviceSaveTimers[id]);
  try {
    // A pending autosave must finish before DELETE, or it could recreate the service.
    await serviceSaveRequests.get(id);
    const snapshotResponse = await api('/api/services');
    if (!snapshotResponse.ok) throw new Error('Could not read service configuration');
    const snapshot = (await snapshotResponse.json()).find(service => service.id === id);
    if (!snapshot) throw new Error('Service no longer exists');
    const response = await api('/api/services/' + encodeURIComponent(id), {method: 'DELETE'});
    if (!response.ok) throw new Error('Could not delete service');
    deletedServices.set(id, snapshot);
    renderDeletedServices();
    await loadServiceSettings();
    if (!dockerCandidates.hidden) closeDockerCandidates();
    document.querySelector('[data-action="undo-delete-service"][data-service-id="' + CSS.escape(id) + '"]').focus();
  } finally {
    removingServices.delete(id);
  }
}

function renderDeletedServices() {
  document.querySelector('#service-undo').innerHTML = [...deletedServices.values()].map(service =>
    '<div class="undo-notice"><p>' + esc(service.name + ' · ' + tr('serviceRemoved')) + '</p>' +
    '<button type="button" class="secondary" data-action="undo-delete-service" data-service-id="' + esc(service.id) + '" aria-label="' + esc(tr('undo') + ': ' + service.name) + '">' + esc(tr('undo')) + '</button><p class="field-error" data-undo-error hidden></p></div>'
  ).join('');
}

async function undoDeleteService(id) {
  const snapshot = deletedServices.get(id);
  if (!snapshot) return;
  const button = document.querySelector('[data-action="undo-delete-service"][data-service-id="' + CSS.escape(id) + '"]');
  const feedback = button.closest('.undo-notice').querySelector('[data-undo-error]');
  button.disabled = true;
  feedback.hidden = true;
  try {
    const currentResponse = await api('/api/services');
    if (!currentResponse.ok) throw new Error('Could not read services');
    if ((await currentResponse.json()).some(service => service.id === id)) {
      feedback.textContent = tr('undoConflict');
      feedback.hidden = false;
      return;
    }
    const response = await api('/api/services/' + encodeURIComponent(id), {method: 'PUT', body: JSON.stringify(snapshot)});
    if (!response.ok) throw new Error('Could not restore service');
    deletedServices.delete(id);
    await loadServiceSettings();
    renderDeletedServices();
    document.querySelector('[data-action="toggle-service-settings"][data-service-id="' + CSS.escape(id) + '"]').focus();
  } catch (error) {
    feedback.textContent = tr('undoFailed');
    feedback.hidden = false;
    console.error('Patchdeck undo failed', error);
  } finally {
    button.disabled = false;
  }
}

const dockerToggle = document.querySelector('#docker-auto-sync');
const dockerCandidates = document.querySelector('#docker-candidates');
const dockerResult = document.querySelector('#docker-result');
const dockerStatus = document.querySelector('#docker-sync-status');
const dockerScan = document.querySelector('[data-action="scan-docker"]');
let syncTimer;
let syncGeneration = 0;
let lastSync;

function dockerMessage(target, message, error = false) {
  target.hidden = !message;
  target.toggleAttribute('data-error', error);
  target.textContent = message;
}

function dockerSummary(result) {
  if (!result.total) return tr('noContainers');
  if (!result.added && !result.excluded) return tr('dockerNoChanges');
  return tr('dockerAdded').replace('{added}', result.added).replace('{total}', result.total);
}

async function saveDockerSync() {
  clearTimeout(syncTimer);
  ++syncGeneration;
  dockerToggle.disabled = true;
  dockerResult.hidden = true;
  try {
    const saved = await getJson('/api/settings', 8000, {
      method: 'PATCH', body: JSON.stringify({docker_auto_sync: dockerToggle.checked}),
    });
    dockerToggle.checked = saved.docker_auto_sync;
    lastSync = null;
    closeDockerCandidates();
    monitorDockerSync(true);
  } catch {
    dockerToggle.checked = !dockerToggle.checked;
    dockerMessage(dockerResult, tr('dockerSaveFailed'), true);
    monitorDockerSync();
  } finally {
    dockerToggle.disabled = false;
  }
}

async function monitorDockerSync(justEnabled = false) {
  clearTimeout(syncTimer);
  const generation = ++syncGeneration;
  document.querySelector('#docker-excluded').hidden = !dockerToggle.checked;
  dockerStatus.hidden = !dockerToggle.checked;
  if (!dockerToggle.checked) return;
  let delay = 30000;
  try {
    const status = await getJson('/api/import/docker/status');
    if (generation !== syncGeneration) return;
    if (!status.at) {
      delay = 1000;
      dockerStatus.innerHTML = '<span class="sync-pending"><span class="spinner" aria-hidden="true"></span>' + esc(tr('dockerSyncWaiting')) + '</span>';
    } else if (status.failed) {
      dockerMessage(dockerStatus, tr('dockerSyncFailed'), true);
    } else {
      const time = new Date(status.at * 1000).toLocaleTimeString(currentLanguage, {hour: '2-digit', minute: '2-digit'});
      const result = status.result;
      const summary = tr('dockerSyncCounts').replace('{added}', result.added).replace('{removed}', result.removed);
      dockerMessage(dockerStatus, tr('dockerSyncAt').replace('{time}', time) + ' · ' + summary);
      if (justEnabled || (lastSync !== status.at && (result.added || result.refreshed || result.removed))) {
        await loadServiceSettings(true);
      }
      lastSync = status.at;
      justEnabled = false;
    }
  } catch {
    if (generation === syncGeneration) dockerMessage(dockerStatus, tr('dockerScanFailed'), true);
  }
  if (generation === syncGeneration) syncTimer = setTimeout(() => monitorDockerSync(justEnabled), delay);
}

function closeDockerCandidates() {
  dockerCandidates.hidden = true;
  dockerCandidates.replaceChildren();
  dockerScan.setAttribute('aria-expanded', 'false');
  dockerScan.querySelector('span').textContent = tr('scanDocker');
}

async function dockerAction(button) {
  dockerResult.hidden = true;
  if (button === dockerScan && !dockerCandidates.hidden) return closeDockerCandidates();
  const controls = [...document.querySelectorAll('#docker-import button:enabled, #docker-import input:enabled')];
  for (const control of controls) control.disabled = true;
  setButtonBusy(button, true);
  try {
    if (button === dockerScan) {
      await loadDockerCandidates();
    } else if (button.dataset.action === 'import-all') {
      const result = await getJson('/api/import/docker/all', 20000, {method: 'POST'});
      closeDockerCandidates();
      dockerMessage(dockerResult, dockerSummary(result));
      await loadServiceSettings(true);
    } else {
      await getJson('/api/import/docker/' + encodeURIComponent(button.dataset.serviceId), 45000, {method: 'POST'});
      await Promise.all([loadServiceSettings(true), loadDockerCandidates()]);
    }
  } catch {
    dockerMessage(dockerResult, tr('dockerScanFailed'), true);
  } finally {
    setButtonBusy(button, false);
    for (const control of controls) control.disabled = false;
  }
}

async function loadDockerCandidates() {
  const target = dockerCandidates;
  const candidates = await getJson('/api/import/docker', 15000);
  if (!candidates.length) {
    closeDockerCandidates();
    dockerMessage(dockerResult, tr('noContainers'));
    return;
  }
  target.hidden = false;
  dockerScan.setAttribute('aria-expanded', 'true');
  dockerScan.querySelector('span').textContent = tr('dockerClose');
  candidates.sort((a, b) => Number(a.already_configured) - Number(b.already_configured));
  target.innerHTML = candidates.map(candidate =>
    '<div class="candidate">' +
      '<div><span>' + esc(tr('container')) + '</span><strong>' + esc(candidate.name) + '</strong><code>' + esc(candidate.id) + '</code></div>' +
      '<div><span>' + esc(tr('image')) + '</span><strong>' + esc(candidate.image) + '</strong></div>' +
      '<div><span>' + esc(tr('compose')) + '</span><strong>' + esc(candidate.compose_project || '-') + '</strong><code>' + esc(candidate.compose_service || '-') + '</code></div>' +
      '<button type="button" ' + (candidate.already_configured ? 'disabled' : '') + ' data-action="import-candidate" data-service-id="' + esc(candidate.id) + '"><i data-lucide="' + (candidate.already_configured ? 'check' : 'download') + '" aria-hidden="true"></i><span>' + (candidate.already_configured ? esc(tr('imported')) : esc(tr('import'))) + '</span></button>' +
    '</div>'
  ).join('');
  refreshIcons();
}

loadSettingsPage().catch(error => {
  document.querySelector('#settings-view').hidden = true;
  showActionFeedback(tr('settingsFailed', 'Could not load settings. Reload the page to try again.'));
  const retry = document.createElement('a');
  retry.href = '/settings';
  retry.textContent = tr('retry', 'Try again');
  document.querySelector('#home-feedback').append(' ', retry);
  console.error('Patchdeck settings failed', error);
});
