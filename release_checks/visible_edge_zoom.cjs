// Run on a disposable macOS CI desktop with playwright-core and Edge installed.
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const { createServer } = require('node:http');
const os = require('node:os');
const path = require('node:path');
const { chromium } = require('playwright-core');

async function metrics(page) {
  return page.evaluate(() => ({
    dpr: devicePixelRatio, width: innerWidth, outer: outerWidth,
    scale: visualViewport.scale, keys: window.keyCount,
  }));
}

async function shortcut(session, reset = false) {
  const key = reset
    ? { key: '0', code: 'Digit0', nativeVirtualKeyCode: 29, windowsVirtualKeyCode: 48 }
    : { key: '=', code: 'Equal', nativeVirtualKeyCode: 24, windowsVirtualKeyCode: 187 };
  const event = { ...key, modifiers: 4, text: key.key, unmodifiedText: key.key };
  await session.send('Input.dispatchKeyEvent', { ...event, type: 'rawKeyDown' });
  await session.send('Input.dispatchKeyEvent', { ...event, type: 'keyUp' });
}

async function main() {
  assert.equal(process.env.GITHUB_ACTIONS, 'true');
  assert.equal(process.platform, 'darwin');
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'edge-window-'));
  const server = createServer((_, res) => {
    res.setHeader('Content-Type', 'text/html');
    res.end('<title>Zoom test</title><script>window.keyCount=0;addEventListener("keydown",()=>keyCount++)</script>');
  });
  let context;
  try {
    await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
    const url = 'http://127.0.0.1:' + server.address().port;
    const ext = path.join(dir, 'scope');
    await fs.mkdir(ext);
    await fs.writeFile(path.join(ext, 'manifest.json'), JSON.stringify({
      manifest_version: 3, name: 'Fixture zoom scope', version: '1',
      host_permissions: ['http://127.0.0.1/*'], background: { service_worker: 'scope.js' },
    }));
    // The extension only configures the scope. The shortcuts change the zoom.
    await fs.writeFile(path.join(ext, 'scope.js'), 'chrome.runtime.onInstalled.addListener(()=>{});');
    context = await chromium.launchPersistentContext(path.join(dir, 'profile'), {
      channel: 'msedge', headless: false, viewport: null,
      args: ['--load-extension=' + ext, '--disable-extensions-except=' + ext],
    });
    const target = context.pages()[0];
    const session = await context.newCDPSession(target);
    const created = context.waitForEvent('page');
    await session.send('Target.createTarget', { url: 'about:blank', newWindow: true });
    const witness = await created;
    const otherSession = await context.newCDPSession(witness);
    const windowId = async s => (await s.send('Browser.getWindowForTarget')).windowId;
    assert.notEqual(await windowId(session), await windowId(otherSession));
    await target.goto(url + '/target');
    await witness.goto(url + '/witness');
    const worker = context.serviceWorkers()[0] || await context.waitForEvent('serviceworker');
    const scope = await worker.evaluate(async url => {
      const tabs = (await chrome.tabs.query({})).filter(tab => tab.url === url);
      if (tabs.length !== 1) throw Error('Expected one fixture tab');
      await chrome.tabs.setZoomSettings(tabs[0].id, { mode: 'automatic', scope: 'per-tab' });
      return (await chrome.tabs.getZoomSettings(tabs[0].id)).scope;
    }, target.url());
    assert.equal(scope, 'per-tab');

    await target.bringToFront();
    const initial = await metrics(target);
    const other = await metrics(witness);
    for (let i = 0; i < 5; i++) {
      const before = await metrics(target);
      await shortcut(session);
      await target.waitForFunction(dpr => devicePixelRatio > dpr, before.dpr);
    }
    const zoomed = await metrics(target);
    assert.equal(zoomed.dpr / initial.dpr, 2);
    assert(Math.abs(2 * zoomed.width - initial.width) <= 2);
    assert.equal(zoomed.outer, initial.outer);
    assert.equal(zoomed.scale, initial.scale);
    assert.deepEqual(await metrics(witness), other);

    await witness.bringToFront();
    await shortcut(otherSession);
    await witness.waitForFunction(dpr => devicePixelRatio > dpr, other.dpr);
    const marker = await metrics(witness);
    await shortcut(session);
    await target.waitForFunction(n => window.keyCount > n, zoomed.keys);
    assert(await witness.evaluate(() => document.hasFocus()));
    assert.deepEqual(await metrics(witness), marker);
    await target.bringToFront();
    await shortcut(session, true);
    await target.waitForFunction(dpr => devicePixelRatio === dpr, initial.dpr);
    assert.deepEqual(await metrics(witness), marker);
    console.log(JSON.stringify({ edge: context.browser().version(), initial, zoomed, other, marker }));
  } finally {
    try {
      if (context) await context.close();
    } finally {
      server.close();
      await fs.rm(dir, { recursive: true, force: true });
    }
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
