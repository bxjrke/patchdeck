const api = (path, options = {}) => fetch(path, {
  ...options,
  headers: {
    'Content-Type': 'application/json',
    ...(options.headers || {}),
    'X-Patchdeck-Request': '1'
  }
});
// Keep the deadline active until the response body has been read as well.
async function getJson(path, timeout = 8000, options = {}) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeout);
  try {
    const response = await api(path, {...options, signal: controller.signal, cache: 'no-store'});
    if (!response.ok) throw new Error(path + ' HTTP ' + response.status);
    return await response.json();
  } finally {
    clearTimeout(timer);
  }
}

const text = value => String(value ?? '');
const esc = value => text(value).replace(/[&<>"']/g, char => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char]));
const staticAssetVersion = document.documentElement.dataset.assetVersion;
const staticAssetUrl = path => path + '?' + encodeURIComponent(staticAssetVersion);
let currentLanguage = 'en';
const I18N = {};

async function loadTranslations(language) {
  if (I18N[language]) return;
  I18N[language] = await getJson(staticAssetUrl('/static/i18n/' + encodeURIComponent(language) + '.json'), 5000);
}

async function selectLanguage(language) {
  await loadTranslations('en');
  if (language && language !== 'en') {
    try {
      await loadTranslations(language);
      currentLanguage = language;
      return;
    } catch {
      currentLanguage = 'en';
      return;
    }
  }
  currentLanguage = 'en';
}

function tr(key, fallback = key) {
  return (I18N[currentLanguage] && I18N[currentLanguage][key]) || (I18N.en && I18N.en[key]) || fallback;
}

function applyI18n() {
  document.documentElement.lang = currentLanguage;
  document.querySelectorAll('[data-i18n-placeholder]').forEach(node => node.placeholder = tr(node.dataset.i18nPlaceholder, node.placeholder));
  document.querySelectorAll('[data-i18n]').forEach(node => node.textContent = tr(node.dataset.i18n, node.textContent));
  document.querySelectorAll('[data-i18n-title]').forEach(node => node.title = tr(node.dataset.i18nTitle, node.title));
  document.querySelectorAll('[data-i18n-aria-label]').forEach(node => node.setAttribute('aria-label', tr(node.dataset.i18nAriaLabel, node.getAttribute('aria-label'))));
}

function applyTheme(theme) {
  window.PatchdeckTheme.apply(theme);
}

function refreshIcons() {
  document.querySelectorAll('i[data-lucide]').forEach(icon => {
    const name = icon.dataset.lucide;
    if (!name || !/^[a-z0-9-]+$/.test(name)) return;
    const namespace = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(namespace, 'svg');
    const className = ['lucide', 'lucide-' + name, icon.getAttribute('class')].filter(Boolean).join(' ');
    svg.setAttribute('class', className);
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('fill', 'none');
    svg.setAttribute('stroke', 'currentColor');
    svg.setAttribute('stroke-width', '2');
    svg.setAttribute('stroke-linecap', 'round');
    svg.setAttribute('stroke-linejoin', 'round');
    svg.setAttribute('focusable', 'false');
    if (icon.getAttribute('aria-hidden')) svg.setAttribute('aria-hidden', 'true');
    const use = document.createElementNS(namespace, 'use');
    use.setAttribute('href', staticAssetUrl('/static/icons.svg') + '#' + name);
    svg.appendChild(use);
    icon.replaceWith(svg);
  });
}

function serviceCountText(count) {
  return count + ' ' + (count === 1 ? tr('serviceSingular') : tr('servicePlural'));
}

async function getServices() {
  const services = await getJson('/api/services');
  if (!Array.isArray(services)) throw new Error('Invalid services');
  return services;
}

function showActionFeedback(message) {
  const feedback = document.querySelector('#home-feedback');
  feedback.hidden = !message;
  feedback.dataset.state = 'error';
  feedback.textContent = message;
}

async function loadLanguagePreference(settings) {
  try {
    settings = settings || await getJson('/api/settings', 4000);
    applyTheme(settings.theme);
    await selectLanguage(settings.language || 'en');
    applyI18n();
  } catch {
    await selectLanguage('en');
    applyI18n();
  }
}

function logoHtml(service) {
  const slug = service.icon_slug === 'linuxserver' && (service.service_id || service.id) === 'grocy' ? 'grocy' : service.icon_slug;
  const iconSlug = slug ? encodeURIComponent(slug) : '';
  const iconUrl = service.logo_url || (iconSlug ? '/api/icons/lookup/' + iconSlug : '');
  if (iconUrl) {
    return '<span class="logo service-icon"><img class="service-icon-image" src="' + esc(iconUrl) + '" alt="" loading="lazy" referrerpolicy="no-referrer"></span>';
  }
  return '<div class="logo placeholder" aria-hidden="true"><i data-lucide="package"></i></div>';
}

document.addEventListener('error', event => {
  const image = event.target instanceof HTMLImageElement ? event.target : null;
  if (!image || !image.classList.contains('service-icon-image')) return;
  const wrapper = image.closest('.service-icon');
  if (wrapper) wrapper.outerHTML = '<div class="logo placeholder" aria-hidden="true"><i data-lucide="package"></i></div>';
  refreshIcons();
}, true);

function saveButton(action, labelKey = 'save') {
  const icon = labelKey === 'add' ? 'plus' : 'save';
  return '<button type="button" class="save-button" data-action="' + esc(action) + '"><i data-lucide="' + icon + '" aria-hidden="true"></i><span>' + esc(tr(labelKey)) + '</span></button>';
}

function setButtonBusy(button, busy) {
  button.disabled = busy;
  button.classList.toggle('spin-icon', busy);
  if (busy) button.setAttribute('aria-busy', 'true');
  else button.removeAttribute('aria-busy');
}

async function dispatchAction(target) {
  const serviceId = target.dataset.serviceId || '';
  switch (target.dataset.action) {
    case 'run-all-updates': await runAllUpdates(); break;
    case 'refresh-all-services': await refreshAllServices(); break;
    case 'retry-load': await loadHome({preserveOrder: true}); break;
    case 'clear-filters': clearFilters(); break;
    case 'check-service': await checkService(serviceId); break;
    case 'run-update': await runUpdate(serviceId); break;
    case 'create-service': await createService(); break;
    case 'retry-save': retrySave(target.closest('.autosave-status')); break;
    case 'toggle-service-settings': toggleServiceSettings(serviceId); break;
    case 'delete-service': await deleteService(serviceId); break;
    case 'undo-delete-service': await undoDeleteService(serviceId); break;
    case 'refresh-service': await refreshService(serviceId); break;
    case 'preview-release-notes': previewReleaseNotes(target.dataset.selector || ''); break;
    case 'scan-docker':
    case 'import-all':
    case 'import-candidate': await dockerAction(target); break;
    default: return;
  }
}

document.addEventListener('click', event => {
  const target = event.target instanceof Element ? event.target.closest('[data-action]') : null;
  if (!target || target.matches(':disabled')) return;
  const pending = ['refresh-service', 'create-service', 'retry-load'].includes(target.dataset.action);
  if (pending) setButtonBusy(target, true);
  dispatchAction(target).catch(error => {
    showActionFeedback(tr('actionFailed'));
    console.error('Patchdeck action failed', error);
  }).finally(() => { if (pending) setButtonBusy(target, false); });
});
