let homeServiceOrder = [];
let homeStatuses = [];
let homeQueue = {active: null, pending: [], recent: []};
let homeQueueSignature = '';
let homeUpdateBatch = null;
let homeQueueRequest = null;
let homePreferencesLoaded = false;
let homeSubmitting = false;

let snapshotGeneration = 0;
let servicesRevision;
let snapshotLoaded = false;
let loadingFailed = false;
let queueAvailable = false;
let activeFilter = 'all';
const search = document.querySelector('#service-search');
const refresh = document.querySelector('#refresh-status');
const filters = document.querySelectorAll('[data-filter]');

function showLoadWarning(message = '') {
  const warning = document.querySelector('#load-warning');
  warning.hidden = !message;
  warning.querySelector('p').textContent = message;
  warning.querySelector('button').disabled = false;
}

function setChecking(checking) {
  setButtonBusy(refresh, checking);
  refresh.querySelector('span').textContent = checking ? tr('refreshRunning') : tr('refreshUpdates', 'Check for updates');
}

async function loadHome({preserveOrder = false, force = false} = {}) {
  const generation = ++snapshotGeneration;
  refresh.disabled = true;
  loadingFailed = false;
  showLoadWarning();
  // Neither queue polling nor a slow registry should block the local list.
  loadQueueSnapshot().catch(() => {});
  try {
    const preferences = homePreferencesLoaded ? null : loadLanguagePreference();
    const [result, language] = await Promise.allSettled([
      getJson(force ? '/api/status?refresh=true' : '/api/status?cached=true', force ? 45000 : 10000),
      preferences,
    ]);
    if (generation !== snapshotGeneration) return;
    if (language.status === 'rejected') throw language.reason;
    homePreferencesLoaded = true;
    if (result.status === 'rejected') throw result.reason;
    const statuses = result.value;
    applyHomeSnapshot(statuses, preserveOrder);
    if (!force && statuses.some(service => service.registry_status === 'pending')) {
      setChecking(true);
      const updated = await getJson('/api/status', 45000);
      if (generation === snapshotGeneration) applyHomeSnapshot(updated, preserveOrder);
    }
  } catch (error) {
    if (generation !== snapshotGeneration) return;
    loadingFailed = true;
    const message = snapshotLoaded ? tr('refreshFailed') : tr('statusLoadFailed', 'Could not load services.');
    showLoadWarning(message);
    if (!snapshotLoaded) {
      document.querySelector('#summary-services').textContent = '';
      document.querySelector('#services').replaceChildren();
    } else {
      for (const service of homeStatuses) {
        if (service.registry_status === 'pending') service.registry_status = 'unavailable';
      }
      renderServiceCards(homeStatuses);
    }
    console.error('Patchdeck status failed', error);
  } finally {
    if (generation === snapshotGeneration) {
      setChecking(false);
      document.querySelector('#services').removeAttribute('aria-busy');
      refreshIcons();
    }
  }
}

async function refreshAllServices() {
  setChecking(true);
  await loadHome({preserveOrder: true, force: true});
}

async function checkService(id) {
  const button = document.querySelector('[data-action="check-service"][data-service-id="' + CSS.escape(id) + '"]');
  const generation = snapshotGeneration;
  setButtonBusy(button, true);
  try {
    const status = await getJson('/api/services/' + encodeURIComponent(id) + '/status?refresh=true', 25000);
    if (generation !== snapshotGeneration) return;
    if (status.service_id !== id) throw new Error('Invalid service status');
    if (!loadingFailed) showLoadWarning();
    applyHomeSnapshot(homeStatuses.map(item => item.service_id === id ? status : item), true);
  } catch {
    if (generation === snapshotGeneration) showLoadWarning(tr('refreshFailed'));
  } finally {
    setButtonBusy(button, false);
  }
}

function applyHomeSnapshot(statuses, preserveOrder) {
  if (!Array.isArray(statuses) || statuses.some(item => !item?.service_id)) throw new Error('Invalid service status');
  homeStatuses = orderHomeServices(statuses, preserveOrder);
  snapshotLoaded = true;
  document.querySelector('#summary-services').textContent = serviceCountText(homeStatuses.length);
  const time = new Date().toLocaleTimeString(currentLanguage, {hour: '2-digit', minute: '2-digit'});
  document.querySelector('#snapshot-time').textContent = tr('asOf') + ' ' + time;
  document.querySelector('#services').removeAttribute('aria-busy');
  renderServiceCards(homeStatuses);
  refreshIcons();
}

function orderHomeServices(statuses, preserveOrder) {
  if (!preserveOrder || !homeServiceOrder.length) {
    homeServiceOrder = statuses.map(service => service.service_id);
    return statuses;
  }
  const byId = new Map(statuses.map(service => [service.service_id, service]));
  const ordered = homeServiceOrder.map(id => byId.get(id)).filter(Boolean);
  const newServices = statuses.filter(service => !homeServiceOrder.includes(service.service_id));
  homeServiceOrder.push(...newServices.map(service => service.service_id));
  return [...ordered, ...newServices];
}

function queueSignature(queue) {
  const jobs = [queue?.active, ...(queue?.pending || [])].filter(Boolean);
  return JSON.stringify(jobs.map(job => [
    job.id,
    job.service_id,
    job.state,
    job.phase,
    job.update_percentage,
  ]));
}

function queueJobs(queue) {
  return [queue?.active, ...(queue?.pending || [])].filter(Boolean);
}

function updateAllButton(statuses, queue = homeQueue) {
  const button = document.querySelector('#update-all');
  if (!button) return;
  const activeJobs = queue?.active ? [queue.active] : [];
  const pendingJobs = queue?.pending || [];
  const runningServices = statuses.filter(service => service.update_in_progress);
  const busy = Boolean(homeSubmitting || homeUpdateBatch || activeJobs.length || pendingJobs.length || runningServices.length);

  if (busy) {
    const runningCount = Math.max(
      activeJobs.length + pendingJobs.length,
      runningServices.length,
      1,
    );
    const completed = homeUpdateBatch ? (queue.recent || []).filter(job => homeUpdateBatch.jobIds.includes(job.id)).length : 0;
    const label = homeSubmitting || homeUpdateBatch?.starting
      ? tr('updateStartingAll')
      : (homeUpdateBatch ? completed + '/' + homeUpdateBatch.total + ' ' + tr('updatesCompleted')
        : runningCount + ' ' + (runningCount === 1 ? tr('updateRunningSingular') : tr('updateRunningPlural')));
    button.hidden = false;
    button.disabled = true;
    button.classList.add('is-busy');
    button.setAttribute('aria-busy', 'true');
    button.setAttribute('aria-label', label);
    if (!button.querySelector('.spinner')) button.innerHTML = '<span class="spinner" aria-hidden="true"></span><span></span>';
    button.lastElementChild.textContent = label;
    return;
  }

  button.classList.remove('is-busy');
  button.removeAttribute('aria-busy');
  const count = statuses.filter(service => service.update_available && service.update_enabled && matchesFilter(service)).length;
  button.hidden = count === 0;
  button.disabled = count === 0 || !queueAvailable;
  if (count) {
    const label = count === 1 ? tr('updateInstallSingle') : count + ' ' + tr('updatesInstall');
    button.setAttribute('aria-label', label);
    button.innerHTML = '<i data-lucide="list-restart" aria-hidden="true"></i><span>' + esc(label) + '</span>';
  }
}

async function runAllUpdates() {
  if (!queueAvailable || homeSubmitting || homeUpdateBatch || queueJobs(homeQueue).length) return;
  const serviceIds = homeStatuses
    .filter(service => matchesFilter(service) && service.update_available && service.update_enabled && !service.update_in_progress)
    .map(service => service.service_id);
  if (!serviceIds.length) return loadHome({preserveOrder: true});

  homeUpdateBatch = {total: serviceIds.length, starting: true, jobIds: []};
  showHomeFeedback('');
  updateAllButton(homeStatuses, homeQueue);
  try {
    const response = await api('/api/updates', {
      method: 'POST',
      body: JSON.stringify({service_ids: serviceIds}),
    });
    if (!response.ok) throw new Error('Updates could not be queued');
    const payload = await response.json();
    homeUpdateBatch.starting = false;
    homeUpdateBatch.jobIds = (payload.jobs || []).map(job => job.id).filter(Boolean);
    homeUpdateBatch.total = homeUpdateBatch.jobIds.length;
    applyQueueSnapshot({...homeQueue, pending: [...(homeQueue.pending || []), ...(payload.jobs || []).filter(job => job.state === 'queued')]});
    await waitForUpdateJobs(homeUpdateBatch.jobIds);
  } catch (error) {
    showHomeFeedback(tr('updateFailed'));
    console.error('Patchdeck update-all failed', error);
  } finally {
    homeUpdateBatch = null;
    updateAllButton(homeStatuses);
    await loadHome({preserveOrder: true});
  }
}

function updateJobForService(serviceId, queue = homeQueue) {
  if (queue?.active?.service_id === serviceId) {
    return {...queue.active, position: 0};
  }
  const index = (queue?.pending || []).findIndex(job => job.service_id === serviceId);
  return index === -1 ? null : {...queue.pending[index], position: index + 1};
}

function updateProgressHtml(service, job, running, queued) {
  if (!running && !queued) return '';
  const rawPercentage = job?.update_percentage ?? service.update_percentage;
  const percentage = rawPercentage != null && Number.isFinite(Number(rawPercentage))
    ? Math.max(0, Math.min(100, Number(rawPercentage)))
    : null;
  const label = running ? tr('updateRunning') : tr('updateQueued');
  const meta = percentage === null ? '' : '<strong>' + percentage + '%</strong>';
  const queueLabel = queued && job?.position ? ' · ' + tr('queuePosition') + ' ' + job.position : '';
  if (queued) return '<div class="queue-notice" role="status">' + esc(label + queueLabel) + '</div>';
  const phase = updatePhaseText(job?.phase || service.state);
  const value = percentage === null ? '' : ' value="' + percentage + '"';
  const progressLabel = (service.name || service.service_id) + ': ' + phase;
  return '<div class="update-progress" role="status">' +
    '<div class="update-progress-label"><span>' + esc(phase) + '</span>' + meta + '</div>' +
    '<progress class="progress-track" max="100"' + value + ' aria-label="' + esc(progressLabel) + '"></progress>' +
    '</div>';
}

function hasIssue(service) {
  return (service.update_available && !service.update_enabled) ||
    service.registry_status === 'unavailable' || !service.current_version ||
    !service.latest_version || ['stopped', 'exited', 'paused', 'restarting', 'unknown', 'dead'].includes(service.state) ||
    service.last_run?.ok === false;
}

function matchesFilter(service) {
  const query = search.value.trim().toLowerCase();
  const matches = !query || [service.name, service.container, service.image, service.service_id]
    .some(field => text(field).toLowerCase().includes(query));
  return matches && (activeFilter === 'all' || (activeFilter === 'updates' ? service.update_available : hasIssue(service)));
}

function filterServices() {
  const rows = document.querySelectorAll('#services [data-service]');
  let visible = 0;
  homeStatuses.forEach((service, index) => {
    const match = matchesFilter(service);
    rows[index].hidden = !match;
    if (match) visible++;
  });
  const counts = {
    all: homeStatuses.length,
    updates: homeStatuses.filter(service => service.update_available).length,
    issues: homeStatuses.filter(hasIssue).length,
  };
  filters.forEach(button => {
    button.setAttribute('aria-pressed', String(button.dataset.filter === activeFilter));
    button.querySelector('.count').textContent = counts[button.dataset.filter];
  });
  document.querySelector('.columns').hidden = !visible;
  document.querySelector('#no-results').hidden = !homeStatuses.length || visible > 0;
  document.querySelector('.service-toolbar').hidden = !homeStatuses.length;
  updateAllButton(homeStatuses);
  refreshIcons();
}

function clearFilters() {
  activeFilter = 'all';
  search.value = '';
  filterServices();
  search.focus();
}

filters.forEach(button => button.addEventListener('click', () => {
  activeFilter = button.dataset.filter;
  filterServices();
}));
search.addEventListener('input', filterServices);

function renderServiceCards(statuses, queue = homeQueue) {
  const target = document.querySelector('#services');
  const previous = new Map([...target.querySelectorAll('[data-service]')].map(row => [row.dataset.service, row]));
  if (!statuses.length) {
    target.innerHTML = '<section class="card empty-state"><h2>' + esc(tr('noServices')) + '</h2><p>' + esc(tr('noServicesHelp')) + '</p><a class="settings-link" href="/settings">' + esc(tr('settings')) + '</a></section>';
  } else {
    if (!previous.size) target.replaceChildren();
    // Keep unchanged DOM, including native disclosures, keyboard focus and loaded icons.
    statuses.forEach((service, index) => {
      const job = updateJobForService(service.service_id, queue);
      let row = previous.get(service.service_id);
      previous.delete(service.service_id);
      const markup = serviceRow(service, job);
      if (!row || row.renderedMarkup !== markup) {
        const expanded = row?.querySelector('details')?.open;
        const focus = row?.contains(document.activeElement) ? document.activeElement : null;
        const next = document.createElement('section');
        next.className = 'card service-row' + (job?.state === 'queued' ? ' is-queued' :
          service.update_in_progress || job?.state === 'running' ? ' is-updating' : '');
        next.dataset.service = service.service_id;
        next.renderedMarkup = markup;
        next.innerHTML = markup;
        if (expanded) next.querySelector('details').open = true;
        if (row) row.replaceWith(next);
        row = next;
        if (focus) {
          const control = focus.dataset.action && row.querySelector('[data-action="' + focus.dataset.action + '"]');
          (control || row.querySelector('summary')).focus({preventScroll: true});
        }
      }
      if (target.children[index] !== row) target.insertBefore(row, target.children[index] || null);
    });
    previous.forEach(row => row.remove());
  }
  filterServices();
}

function installHint(service) {
  if (service.update_enabled) return '';
  const reason = service.update_blocked_reason;
  if (!reason && !service.update_available) return '';
  const label = esc(tr('blocked_' + reason, tr('blocked_monitor_only')));
  if (reason === 'updates_disabled') {
    return '<a class="install-hint" href="/settings#service-' + encodeURIComponent(service.service_id) + '">' + label + '</a>';
  }
  return '<span class="install-hint">' + label + '</span>';
}

function serviceRow(service, job) {
  const id = esc(service.service_id);
  const name = esc(service.name || service.service_id);
  const queued = job?.state === 'queued';
  const running = !queued && Boolean(service.update_in_progress || job?.state === 'running');
  const busy = queued || running;
  const pending = service.registry_status === 'pending';
  const unavailable = service.registry_status === 'unavailable';
  const incomplete = unavailable || !service.latest_version || !service.current_version;
  const badgeClass = busy || pending ? 'progress' : service.update_available ? 'update' : incomplete ? 'warn' : 'ok';
  let badgeLabel = tr('upToDate');
  if (running) badgeLabel = tr('updateRunning');
  else if (queued) badgeLabel = tr('updateQueued');
  else if (service.update_available) badgeLabel = tr('updateAvailable');
  else if (pending) badgeLabel = tr('checking');
  else if (unavailable) badgeLabel = tr('registryFailed');
  else if (incomplete) badgeLabel = tr('incomplete');
  const badgeIcon = running || (pending && !service.update_available)
    ? '<span class="spinner" aria-hidden="true"></span>'
    : '<i data-lucide="' + (queued ? 'list-restart' : service.update_available ? 'download' : incomplete ? 'circle-alert' : 'check') + '" aria-hidden="true"></i>';
  const badge = '<span class="badge ' + badgeClass + '">' + badgeIcon + esc(badgeLabel) + '</span>' +
    (unavailable && service.update_available ? '<span class="failed">' + esc(tr('registryFailed')) + '</span>' : '');
  const action = service.update_available && service.update_enabled && !busy
    ? '<button type="button" class="install-update" aria-label="' + esc(tr('startUpdate')) + ': ' + name + '" data-action="run-update" data-service-id="' + id + '"' + (queueAvailable ? '' : ' disabled') + '>' + esc(tr('installUpdate')) + '</button>'
    : '';
  const latest = (unavailable || pending) && !service.update_available ? null : service.latest_version;
  const versionClass = service.update_available ? 'changed' : latest && latest === service.current_version ? 'same' : 'incomplete';
  const availableVersion = versionHtml(latest || '—', latest && service.release_notes_url);
  const state = queued ? tr('updateQueued') : running ? updatePhaseText(job?.phase || service.state) : containerStateText(service.state);
  const lastRun = service.last_run
    ? '<div><dt>' + esc(tr('lastUpdate')) + '</dt><dd>' + esc(service.last_run.ok ? tr('success') : tr('error')) + ' · ' + esc(formatTs(service.last_run.ts)) + '</dd></div>'
    : '';
  const check = service.image && !busy
    ? '<button type="button" class="secondary" data-action="check-service" data-service-id="' + id + '"><i data-lucide="refresh-cw" aria-hidden="true"></i>' + esc(tr('checkService')) + '</button>' : '';
  return '<div class="identity">' + logoHtml(service) + '<div><h2>' + name + '</h2>' +
      '<span class="runtime" data-role="container-state" data-state="' + esc(service.state) + '">' + esc(state || '—') + '</span></div></div>' +
    '<div class="versions ' + versionClass + '">' +
      '<div><span class="sr-only">' + esc(tr('installed')) + '</span>' + versionHtml(service.current_version || '—') + '</div>' +
      '<i data-lucide="arrow-right" aria-hidden="true"></i>' +
      '<div><span class="sr-only">' + esc(tr('available')) + '</span>' + availableVersion + '</div>' +
    '</div>' +
    '<div class="service-state">' + badge + (busy ? '' : installHint(service)) +
      (service.last_run?.ok === false ? '<span class="failed">' + esc(tr('updateJobFailedShort')) + '</span>' : '') + '</div>' +
    action + updateProgressHtml(service, job, running, queued) +
    '<details><summary aria-label="' + esc(tr('details')) + ': ' + name + '"><i data-lucide="chevron-down" aria-hidden="true"></i></summary>' +
    '<div class="row-details"><dl><div><dt>' + esc(tr('container')) + '</dt><dd>' + esc(service.container || '—') + '</dd></div>' +
    '<div><dt>' + esc(tr('image')) + '</dt><dd><code>' + esc(service.image || '—') + '</code></dd></div>' +
    '<div><dt>' + esc(tr('lastCheck')) + '</dt><dd>' + esc(formatTs(service.registry_checked_at)) + '</dd></div>' + lastRun +
    '</dl>' + check + '</div></details>';
}

function containerStateText(state) {
  const keys = {running: 'containerRunning', exited: 'containerStopped', stopped: 'containerStopped', restarting: 'containerRestarting', paused: 'containerPaused', unknown: 'containerUnknown'};
  return keys[state] ? tr(keys[state]) : state;
}

function updatePhaseText(phase) {
  const keys = {'Preparing update': 'updatePreparing', 'Pulling image': 'updatePulling', 'Recreating': 'updateRecreating'};
  return keys[phase] ? tr(keys[phase]) : (phase || tr('updateRunning'));
}

function formatTs(value) {
  if (!value) return '—';
  const locale = currentLanguage === 'de' ? 'de-DE' : 'en-US';
  return new Date(Number(value) * 1000).toLocaleString(locale, {dateStyle: 'short', timeStyle: 'short'});
}

function versionHtml(value, releaseUrl) {
  const label = /^sha256:[a-f0-9]{12}$/i.test(value)
    ? '<span title="' + esc(value) + '"><span class="sr-only">sha256:</span>' + esc(value.slice(7)) + '</span>' : esc(value);
  if (!/^https?:\/\//i.test(releaseUrl)) return label;
  return '<a class="version-link" href="' + esc(releaseUrl) + '" target="_blank" rel="noreferrer">' + label + '<i data-lucide="external-link" aria-hidden="true"></i></a>';
}

function showHomeFeedback(message, state = 'error') {
  const feedback = document.querySelector('#home-feedback');
  if (!feedback) return;
  feedback.hidden = !message;
  feedback.dataset.state = state;
  feedback.textContent = message || '';
}

async function runUpdate(id) {
  if (!queueAvailable || homeSubmitting || homeUpdateBatch || updateJobForService(id)) return;
  homeSubmitting = true;
  updateAllButton(homeStatuses, homeQueue);
  const card = document.querySelector('.card[data-service="' + CSS.escape(id) + '"]');
  const badge = card?.querySelector('.install-update');
  const state = card?.querySelector('[data-role="container-state"]');
  if (badge) {
    card.renderedMarkup = null;
    badge.disabled = true;
    badge.innerHTML = '<span class="spinner" aria-hidden="true"></span><span>' + esc(tr('updateRunning')) + '</span>';
  }
  if (state) state.textContent = tr('updateStarting');
  showHomeFeedback('');
  try {
    const response = await api('/api/services/' + encodeURIComponent(id) + '/update', {method: 'POST', body: '{}'});
    if (!response.ok) throw new Error('Update could not be queued');
    const payload = await response.json();
    homeSubmitting = false;
    applyQueueSnapshot({...homeQueue, pending: [...(homeQueue.pending || []), ...(payload.job?.state === 'queued' ? [payload.job] : [])]});
    await waitForUpdateJob(payload.job?.id);
  } catch (error) {
    showHomeFeedback(tr('updateFailed'));
    console.error('Patchdeck update failed', error);
  } finally {
    homeSubmitting = false;
    renderServiceCards(homeStatuses);
    await loadHome({preserveOrder: true});
  }
}

async function waitForUpdateJob(jobId) {
  await waitForUpdateJobs([jobId]);
}

async function loadQueueSnapshot() {
  if (homeQueueRequest) return homeQueueRequest;
  homeQueueRequest = (async () => {
    const queue = await getJson('/api/update-queue', 5000);
    if (!Array.isArray(queue.pending) || !Array.isArray(queue.recent)) throw new Error('Invalid queue');
    servicesRevision ??= queue.services_revision;
    queueAvailable = true;
    document.querySelector('#queue-warning').hidden = true;
    applyQueueSnapshot(queue);
    return queue;
  })();
  try { return await homeQueueRequest; }
  catch (error) {
    queueAvailable = false;
    document.querySelector('#queue-warning').hidden = false;
    homeQueueSignature = '';
    if (snapshotLoaded) renderServiceCards(homeStatuses);
    throw error;
  }
  finally { homeQueueRequest = null; }
}

function applyQueueSnapshot(queue) {
  if (!queue) return;
  const previousJobIds = new Set(queueJobs(homeQueue).map(job => job.id));
  homeQueue = queue;
  const busyIds = new Set(queueJobs(queue).map(job => job.service_id));
  homeStatuses.forEach(service => {
    const completed = (queue.recent || []).filter(job => job.service_id === service.service_id && previousJobIds.has(job.id)).at(-1);
    if (!busyIds.has(service.service_id) && completed) {
      service.update_in_progress = false;
      if (completed.state === 'succeeded') service.update_available = false;
    }
  });
  const signature = queueSignature(homeQueue);
  if (signature === homeQueueSignature) return;
  homeQueueSignature = signature;
  if (homeStatuses.length) {
    renderServiceCards(homeStatuses, homeQueue);
    refreshIcons();
  }
}

async function waitForUpdateJobs(jobIds) {
  const pending = new Set(jobIds.filter(Boolean));
  if (!pending.size) {
    try { await loadQueueSnapshot(); } catch { /* Patchdeck may be restarting. */ }
    return;
  }
  const deadline = Date.now() + 600000;
  let failed = false;
  let delay = 250;
  while (pending.size && Date.now() < deadline) {
    try {
      const queue = await loadQueueSnapshot();
      if (queue) {
        queueJobs(queue).concat(queue.recent || []).forEach(job => {
          if (job && pending.has(job.id) && (job.state === 'succeeded' || job.state === 'failed')) {
            if (job.state === 'failed') failed = true;
            pending.delete(job.id);
          }
        });
      }
    } catch (error) {
      // Patchdeck may briefly restart itself during a self-update.
    }
    if (!pending.size) break;
    await new Promise(resolve => setTimeout(resolve, delay));
    delay = Math.min(1500, delay + 250);
  }
  if (failed) showHomeFeedback(tr('updateJobFailed'));
  else if (pending.size) showHomeFeedback(tr('updateStillRunning'));
  else showHomeFeedback(tr('updatesFinished'), 'success');
}

async function pollHomeQueue() {
  try {
    if (!document.hidden && !homeSubmitting && !homeUpdateBatch) {
      if (loadingFailed) await loadHome({preserveOrder: true});
      const previousIds = new Set(queueJobs(homeQueue).map(job => job.id));
      const queue = await loadQueueSnapshot();
      if (queue && !refresh.disabled && (queue.services_revision !== servicesRevision ||
          queue.recent.some(job => previousIds.has(job.id)))) {
        servicesRevision = queue.services_revision;
        await loadHome({preserveOrder: true});
      }
    }
  } catch {
    // Keep retrying through brief self-update restarts and network outages.
  } finally {
    setTimeout(pollHomeQueue, queueJobs(homeQueue).length ? 1500 : !queueAvailable ? 5000 : 15000);
  }
}

refreshIcons();
loadHome();
setTimeout(pollHomeQueue, 1500);
window.addEventListener('online', () => loadHome({preserveOrder: true}));
