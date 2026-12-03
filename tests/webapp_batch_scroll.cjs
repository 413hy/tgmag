// Run with a locally installed Playwright: node tests/webapp_batch_scroll.cjs
const { chromium } = require('playwright');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');

const staticDir = path.join(__dirname, '../app/webapp/static');
const html = fs.readFileSync(path.join(staticDir, 'index.html'), 'utf8')
  .replace(/<script\b[^>]*>[\s\S]*?<\/script>/g, '')
  .replace(/<link\b[^>]*>/g, '');
const script = fs.readFileSync(path.join(staticDir, 'app.js'), 'utf8');
const functions = script.slice(0, script.lastIndexOf('qsa(".tab").forEach'));

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox'],
    ...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH ? { executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH } : {}) });
  try {
    for (const viewport of [{ width: 390, height: 844 }, { width: 1440, height: 900 }]) {
      const page = await browser.newPage({ viewport });
      await page.setContent(html);
      await page.addStyleTag({ content: fs.readFileSync(path.join(staticDir, 'styles.css'), 'utf8') });
      await page.addScriptTag({ content: functions });
      await page.evaluate(() => {
        loadBatchLogs = async () => {};
        loadJobs = async () => {};
        switchView('actions');
        switchActionPane('batch');
        state.batchTrackedId = 14;
        window.fixture = [{
          id: 14, type: 'webapp_send', status: 'running', total: 60,
          items: Array.from({ length: 40 }, (_, index) => ({
            account_id: index + 1, status: 'ok', target: '@test',
            result: { message_id: index + 100 },
          })),
          remaining_accounts: Array.from({ length: 20 }, (_, index) => index + 41),
        }];
        renderBatchLogs(window.fixture);
      });
      // Wait for the navigation's smooth scroll to finish before simulating reading.
      await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
      const original = await page.evaluate(() => {
        const detail = document.querySelector('#batchLogs details');
        const items = detail.querySelector('.batch-log-items');
        items.scrollTop = 650;
        const shell = document.querySelector('.shell');
        const scrollPage = innerWidth <= 920 ? shell : document.scrollingElement;
        scrollPage.scrollTop = 300;
        window.saved = { detail, items, scrollPage };
        window.observer = new MutationObserver(() => {});
        window.observer.observe(detail, { childList: true, subtree: true });
        return { items: items.scrollTop, page: scrollPage.scrollTop };
      });
      assert(original.items > 0, 'fixture must scroll inside the log');
      assert(original.page > 0, 'fixture must scroll on the page');
      const unchanged = await page.evaluate(() => {
        for (let i = 0; i < 5; i++) renderBatchLogs(window.fixture);
        return {
          sameDetail: document.querySelector('#batchLogs details') === saved.detail,
          sameItems: document.querySelector('.batch-log-items') === saved.items,
          items: saved.items.scrollTop, page: saved.scrollPage.scrollTop,
          mutations: observer.takeRecords().length,
        };
      });
      assert.deepEqual(unchanged, {
        sameDetail: true, sameItems: true, ...original, mutations: 0,
      }, 'unchanged polling must preserve DOM nodes and scroll position');
      const changed = await page.evaluate(() => {
        fixture[0].items.push({ account_id: 41, status: 'failed', error: 'no access <script>' });
        fixture[0].remaining_accounts.shift();
        renderBatchLogs(fixture);
        return {
          sameItems: document.querySelector('.batch-log-items') === saved.items,
          items: saved.items.scrollTop, page: saved.scrollPage.scrollTop,
          escaped: saved.items.innerHTML.includes('&lt;script&gt;'),
        };
      });
      assert.deepEqual(changed, { sameItems: true, ...original, escaped: true },
        'new results must update without resetting either scroll position');
      const collapsed = await page.evaluate(() => {
        saved.detail.open = false;
        renderBatchLogs(fixture);
        return saved.detail.open;
      });
      assert.equal(collapsed, false, 'polling must respect manually collapsed tracked jobs');
      console.log(`Batch log scroll checks passed (${viewport.width}px).`);
      await page.close();
    }
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
