// Run only against the disposable demo. All write requests are intercepted.
const assert = require('node:assert/strict');
const {chromium, webkit} = require('playwright');

const base = process.argv[2] || 'http://127.0.0.1:8767';

async function exercise(engine) {
  const browser = await engine.launch({headless: true});
  try {
    const page = await browser.newPage({viewport: {width: 390, height: 844}, isMobile: true, hasTouch: true});
    page.setDefaultTimeout(7000);
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    page.on('crash', () => errors.push('renderer crashed'));
    const health = await (await page.request.get(base + '/healthz')).json();
    assert.equal(health.mode, 'demo');
    const rows = await (await page.request.get(base + '/api/status')).json();
    assert.equal(rows.filter(row => row.update_available).length, 2, 'Restart demo for fresh candidates');
    const longName = 'Home Assistant ' + 'x'.repeat(120);
    const many = Array.from({length: 50}, (_, i) => ({
      ...rows[0], name: longName, service_id: 'p' + i, update_available: false, image: 'registry.example/' + i,
    }));
    const posts = [];
    await page.route('**/api/**', route => {
      if (route.request().method() === 'GET') return route.continue();
      posts.push(route.request().postDataJSON());
      return route.fulfill({status: 503, json: {}});
    });

    let fail = true;
    await page.route('**/api/status?cached=true', route => fail
      ? route.fulfill({status: 503, json: {}})
      : route.fulfill({json: rows}));
    await page.goto(base);
    const retry = page.locator('[data-action="retry-load"]');
    await retry.waitFor();
    assert.doesNotMatch(await page.locator('#snapshot-info').innerText(), /0 services|0 Dienste|Loading|geladen/);
    fail = false;
    await retry.click();
    await page.waitForSelector('.service-row');
    const visible = page.locator('.service-row:visible');
    assert.equal(await visible.count(), rows.length);
    await page.locator('[data-filter=issues]').click();
    assert.equal(await visible.count(), 1);
    await page.locator('[data-filter=updates]').click();
    assert.equal(await visible.count(), 2);
    const search = page.locator('#service-search');
    await search.fill('HOMEASSISTANT');
    assert.equal(await visible.count(), 1);
    await page.locator('#update-all').click();
    await page.waitForSelector('#home-feedback:not([hidden])');
    assert.deepEqual(posts, [{service_ids: ['homeassistant']}]);
    await search.fill('does-not-exist');
    assert.equal(await visible.count(), 0);
    await page.locator('[data-action=clear-filters]').click();
    assert.equal(await visible.count(), rows.length);

    const row = page.locator('[data-service=homeassistant]');
    await row.locator('summary').click();
    const check = row.locator('[data-action=check-service]');
    const checked = page.waitForResponse('**/api/services/homeassistant/status?refresh=true');
    await check.click();
    assert.equal((await checked).status(), 200);
    assert.ok(await check.isVisible());
    await page.route('**/api/status?refresh=true', route => route.fulfill({status: 503, json: {}}));
    await page.locator('#refresh-status').click();
    await retry.waitFor();
    assert.equal(await visible.count(), rows.length);
    assert.ok(await check.isVisible());

    // A hung registry and a failed queue must not block browsing, allow a
    // false green status or enable updates without known queue state.
    await page.route('**/api/status?cached=true', route => route.fulfill({
      json: [...rows.map(row => ({...row, registry_status: 'pending'})), ...many],
    }));
    let release;
    const pending = new Promise(resolve => { release = resolve; });
    await page.route('**/api/status', async route => { await pending; await route.fulfill({json: rows}); });
    await page.route('**/api/update-queue', route => route.fulfill({status: 503, json: {}}));
    await page.reload();
    await page.waitForSelector('#queue-warning');
    await page.waitForSelector('#refresh-status.spin-icon');
    const ring = await page.locator('#refresh-status').evaluate(button => {
      const style = getComputedStyle(button, '::before');
      const badge = getComputedStyle(document.querySelector('.badge .spinner'));
      return {
        arrow: getComputedStyle(button.querySelector('svg')).display,
        busy: button.getAttribute('aria-busy'),
        size: [style.width, style.height],
        origin: style.transformOrigin,
        animation: [style.animationName, badge.animationName],
      };
    });
    assert.deepEqual(ring, {arrow: 'none', busy: 'true', size: ['16px', '16px'],
      origin: '8px 8px', animation: ['spin', 'spin']});
    await page.emulateMedia({reducedMotion: 'reduce'});
    assert.equal(await page.locator('#refresh-status').evaluate(button =>
      getComputedStyle(button, '::before').animationName), 'none');
    await page.emulateMedia({reducedMotion: 'no-preference'});
    assert.equal(await visible.count(), rows.length + many.length);
    assert.ok(await page.locator('#update-all').isDisabled());
    assert.equal(await page.locator('[data-service=patchdeck] .badge.ok').count(), 0);
    for (const width of [320, 390, 430, 768, 1024, 1440]) {
      await page.setViewportSize({width, height: 844});
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
    }
    await page.unroute('**/api/update-queue');
    release();
    await page.waitForSelector('#refresh-status:enabled');
    assert.equal(await page.locator('#refresh-status').getAttribute('aria-busy'), null);
    assert.equal(await visible.count(), rows.length);
    await page.waitForSelector('#update-all:enabled');
    // Both rows still report available versions. Only the runnable one
    // contributes to the install action.
    const example = rows.filter(row => row.update_available);
    await page.route('**/api/status?cached=true', route => route.fulfill({json: [
      example[0],
      {...example[1], update_enabled: false, update_blocked_reason: 'compose_missing'},
      {...example[1], service_id: 'monitor', update_enabled: false, update_blocked_reason: 'updates_disabled'},
    ]}));
    await page.reload();
    await page.waitForSelector('#update-all:enabled');
    assert.equal(await page.locator('.install-update').count(), 1);
    assert.equal(await page.locator('.install-hint').count(), 2);
    assert.match(await page.locator('span.install-hint').innerText(), /Compose/);
    assert.equal(await page.locator('a.install-hint').getAttribute('href'), '/settings#service-monitor');
    for (const width of [320, 390, 768, 998, 1440]) {
      await page.setViewportSize({width, height: 844});
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
    }
    assert.deepEqual(errors, []);
    console.log('PASS', engine.name(), 'retry, filters, scoped updates, single check, offline queue, slow registry, long names');
  } finally {
    await browser.close();
  }
}

(async () => { for (const engine of [chromium, webkit]) await exercise(engine); })()
  .catch(error => { console.error(error); process.exitCode = 1; });
