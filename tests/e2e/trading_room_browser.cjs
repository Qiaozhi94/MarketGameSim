const assert = require('node:assert/strict');
const { createHash } = require('node:crypto');
const { spawn, execFileSync } = require('node:child_process');
const fs = require('node:fs/promises');
const { join, resolve } = require('node:path');
const { chromium } = require('playwright');

if (process.argv.length !== 4) {
  throw new Error('用法：node tests/e2e/trading_room_browser.cjs <行情目录> <输出目录>');
}
const [history, output] = process.argv.slice(2).map(path => resolve(path));
const project = resolve(__dirname, '../..');
const python = process.env.REPLAY_PYTHON || join(project, '.venv/bin/python');
const env = {...process.env, PYTHONPATH: 'src', PYTHONDONTWRITEBYTECODE: '1'};
const periods = ['1m', '5m', '1h', '4h', '1w'];

function startServer(args) {
  const server = spawn(python, ['-u', '-m', ...args], {
    cwd: project, env,
    stdio: ['ignore', 'pipe', 'inherit']
  });
  const url = new Promise((resolve, reject) => {
    server.once('error', reject);
    server.once('exit', code => reject(new Error('Server exited with status ' + code)));
    let output = '';
    server.stdout.on('data', chunk => {
      output += chunk.toString();
      const address = output.match(/http:\/\/127\.0\.0\.1:\d+(?=\s)/);
      if (address) resolve(address[0]);
    });
  });
  return [server, url];
}

function start(paths, fixedOpening = true) {
  const [minute, hour, day] = paths;
  const args = ['apps.trading_room', minute, '--hours', hour, '--days', day, '--port', '0'];
  if (fixedOpening) args.push('--warmup', '144');
  return startServer(args);
}

async function expectedFromCsv(path) {
  const file = await fs.readFile(path, 'utf8');
  const rows = file.trim().split(/\r?\n/).slice(1).map(line => line.split(','));
  const cents = value => {
    const [whole, fractional = ''] = value.split('.');
    return BigInt(whole + fractional.padEnd(2, '0').slice(0, 2));
  };
  const start = BigInt(1000000000);
  const buy = cents(rows[144][1]);
  const sell = cents(rows[145][1]);
  const end = cents(rows.at(-1)[4]);
  // Independently maximize the units whose fee-inclusive cost remains within 50%.
  const fee = amount => (amount + 999n) / 1000n;
  let units = start / 2n / buy;
  while (buy * units + fee(buy * units) > start / 2n) units--;
  const half = units / 2n;
  const notional = [buy * units, sell * half, end * (units - half)];
  const amounts = notional.map(fee);
  const pnl = -notional[0] + notional[1] + notional[2] - amounts.reduce((a, b) => a + b);
  return {net: Number(pnl), units: [units, half, units - half].map(Number), fees: amounts.map(Number)};
}

async function pause(page) {
  await page.waitForFunction(() => document.querySelector('#play').textContent === '暂停');
  await page.locator('#play').click();
  await page.waitForFunction(() => document.querySelector('#play').textContent === '播放');
}

function viewport(chart) {
  return chart.evaluate(canvas => ({
    left: Number(canvas.dataset.leftSlot),
    spacing: Number(canvas.dataset.barSpacing),
    visible: Number(canvas.dataset.visibleBars),
    priceRange: Number(canvas.dataset.priceSpan)
  }));
}

async function drag(page, x, y, dx, dy = 0) {
  await page.mouse.move(x, y);
  await page.mouse.down();
  await page.mouse.move(x + dx, y + dy, {steps: 4});
  await page.mouse.up();
}

async function checkChartNavigation(page, selector = '#chart') {
  const chart = page.locator(selector);
  const box = await chart.boundingBox();
  const x = box.x + box.width / 2, y = box.y + box.height / 2;
  const initial = await viewport(chart);
  assert.ok(initial.visible > 0);
  const before = await chart.screenshot();
  await drag(page, x, y, 72);
  const panned = await viewport(chart);
  assert.ok(panned.left < initial.left, 'dragging must work before zooming');
  assert.notDeepEqual(await chart.screenshot(), before);
  const latest = page.getByRole('button', {name: '回到最新'});
  await latest.click();
  await page.waitForFunction(({selector, left}) =>
    Math.abs(Number(document.querySelector(selector).dataset.leftSlot) - left) < 0.1,
  {selector, left: initial.left});

  await page.mouse.move(x, y);
  await page.mouse.wheel(0, -180);
  await page.waitForFunction(({selector, spacing}) =>
    Number(document.querySelector(selector).dataset.barSpacing) > spacing,
  {selector, spacing: initial.spacing});
  const zoomed = await viewport(chart);
  await drag(page, x, y, 80);
  await page.waitForFunction(({selector, left}) =>
    Number(document.querySelector(selector).dataset.leftSlot) < left,
  {selector, left: zoomed.left});
  const moved = await viewport(chart);
  await page.mouse.move(x, y);
  await page.mouse.wheel(45, 0);
  await page.waitForFunction(({selector, left}) =>
    Number(document.querySelector(selector).dataset.leftSlot) > left,
  {selector, left: moved.left});

  const legend = page.locator(selector + '-legend');
  assert.match(await legend.innerText(), /开 .*高 .*低 .*收 .*量 /);
  const priceX = box.x + box.width - 30;
  const priceY = box.y + 60;
  const scaleBefore = await viewport(chart);
  await drag(page, priceX, priceY, 0, 36);
  await page.waitForFunction(({selector, range}) =>
    Number(document.querySelector(selector).dataset.priceSpan) !== range,
  {selector, range: scaleBefore.priceRange});
  await chart.dblclick({position: {x: box.width - 30, y: 60}});
  await chart.dblclick();
  await page.waitForFunction(({selector, spacing}) =>
    Math.abs(Number(document.querySelector(selector).dataset.barSpacing) - spacing) < 0.01,
  {selector, spacing: initial.spacing});
}

async function checkOwnerChart(browser, replayPaths) {
  const [owner, ownerReady] = startServer([
    'market_game_sim.experiment.h2.owner_web', '--stage', 'free', '--port', '0'
  ]);
  const [replay, replayReady] = start(replayPaths);
  const page = await browser.newPage({viewport: {width: 1320, height: 850}});
  page.setDefaultTimeout(12000);
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  try {
    const url = await ownerReady;
    const api = url + '/api/v1/h2/owner/session';
    const snapshot = await (await page.request.get(api)).json();
    await page.route(api, route => route.fulfill({json: snapshot}));
    await page.goto(url);
    await page.waitForFunction(() => document.querySelector('#kline').dataset.macd === 'true');
    assert.match(await page.locator('#kline-macd').innerText(), /MACD 12 26 9/);
    assert.equal(await page.evaluate(() => window.LightweightCharts.version()), '5.4.0');
    assert.equal(await page.locator('.chart-attribution a').getAttribute('href'), 'https://www.tradingview.com/');
    if (snapshot.history_available) {
      await page.waitForFunction(() =>
        Boolean(state.hist[state.tf]?.length) && Number(document.querySelector('#kline').dataset.visibleBars) >= 89);
    }
    await checkChartNavigation(page, '#kline');
    assert.deepEqual(errors, []);
    const script = [
      await page.locator('#lightweight-charts-vendor').textContent(),
      await page.locator('#candlestick-chart').textContent()
    ].join('\n');
    const asset = await page.request.get((await replayReady) + '/candlestick-chart.js');
    assert.equal(asset.status(), 200);
    assert.equal(await asset.text(), script);
  } finally {
    await page.close();
    owner.kill();
    replay.kill();
  }
}

async function checkRandomAutoplay(browser, paths) {
  const [server, ready] = start(paths, false);
  const page = await browser.newPage({viewport: {width: 1320, height: 850}});
  try {
    const url = await ready;
    const state = async () => (await page.request.get(url + '/api/state')).json();
    const initial = await state();
    assert.equal(initial.remaining, 52);
    assert.ok(initial.charts['1m'].closed.length >= 5 && initial.charts['1m'].closed.length <= 144);
    await page.goto(url);
    await page.waitForFunction(() => document.querySelector('#remaining').textContent === '51');
    await pause(page);
    assert.equal((await state()).remaining, 51);
    await page.locator('#speed').selectOption('100');
    await page.locator('#play').click();
    await page.locator('#result').waitFor({state: 'visible'});
    const finished = await state();
    assert.equal(finished.phase, 'finished');
    assert.equal(finished.charts['1m'].closed.length, initial.charts['1m'].closed.length + 52);
    await page.locator('#randomize').click();
    await pause(page);
    const next = await state();
    assert.equal(next.remaining, 52);
    assert.notEqual(next.charts['1m'].closed.length, initial.charts['1m'].closed.length);
  } finally {
    await page.close();
    server.kill();
  }
}

async function run(browser, name, paths) {
  const [server, ready] = start(paths);
  const page = await browser.newPage({viewport: {width: 1320, height: 850}});
  page.setDefaultTimeout(12000);
  const errors = [];
  const externalRequests = [];
  page.on('pageerror', error => errors.push(error.message));
  page.on('request', request => {
    if (!request.url().startsWith('http://127.0.0.1:')) externalRequests.push(request.url());
  });
  try {
    const url = await ready;
    const api = async () => (await page.request.get(url + '/api/state')).json();
    await page.goto(url);
    await pause(page);
    const initial = await api();
    assert.equal(initial.remaining, 52);
    assert.equal(initial.symbol, null);
    for (const period of periods) {
      const tab = page.locator(`[data-period="${period}"]`);
      await tab.click();
      assert.equal(await tab.getAttribute('aria-pressed'), 'true');
      const count = initial.charts[period].closed.length;
      assert.ok(count > 0);
      await page.waitForFunction(count =>
        document.querySelector('#chart-state').textContent.startsWith(count + ' 根已收盘'), count);
      if (period !== '1m') assert.match(await page.locator('#chart-state').innerText(), /形成中/);
      await checkChartNavigation(page);
    }
    assert.deepEqual(await api(), initial);
    assert.equal(initial.charts['1h'].forming.close, name === 'historical' ? 6295802 : 24400);
    assert.equal(await page.evaluate(() => window.LightweightCharts.version()), '5.4.0');
    const canvas = await page.locator('#chart').evaluate(el => [...el.querySelectorAll('canvas')].some(tile => {
      const pixels = tile.getContext('2d').getImageData(0, 0, tile.width, tile.height).data;
      return pixels.some((value, index) => index % 4 === 3 && value > 0);
    }));
    assert.equal(canvas, true);
    await page.locator('[data-period="1m"]').click();
    if (name === 'historical') await page.screenshot({path: join(output, 'trading-room-live.png'), fullPage: true});

    const respond = async id => {
      const [response] = await Promise.all([
        page.waitForResponse(item => item.url().endsWith('/api/action')),
        page.locator('#' + id).click()
      ]);
      assert.equal(response.status(), 200);
      return response.json();
    };
    await respond('buy');
    assert.match(await page.locator('#pending').innerText(), /买入 50%/);
    await respond('cancel');
    assert.equal((await api()).pending, null);
    await respond('buy');
    await respond('step');
    await respond('sell');
    await respond('step');

    await page.locator('[data-period="1h"]').click();
    for (let index = 2; index < 36; index++) await respond('step');
    const atHour = await api();
    assert.equal(atHour.remaining, 16);
    assert.equal(atHour.charts['1h'].forming, null);
    const hourlyClose = atHour.charts['1h'].closed.at(-1).close;
    assert.equal(hourlyClose, name === 'historical' ? 6135860 : 28000);
    let releaseStep;
    let seeInFlightStep;
    const stepHeld = new Promise(resolve => { seeInFlightStep = resolve; });
    const stepReleased = new Promise(resolve => { releaseStep = resolve; });
    await page.route('**/api/action', async route => {
      if (route.request().postDataJSON().action === 'step') {
        seeInFlightStep();
        await stepReleased;
      }
      await route.continue();
    }, {times: 1});
    await page.locator('#speed').selectOption('250');
    await page.locator('#play').click();
    await Promise.race([
      stepHeld,
      page.waitForTimeout(1500).then(() => { throw new Error('播放未发出下一步请求'); })
    ]);
    try {
      await page.locator('#play').click();
      assert.equal(await page.locator('#play').innerText(), '暂停中…');
      assert.equal(await page.locator('#remaining').innerText(), '16');
    } finally {
      releaseStep();
    }
    await page.waitForFunction(() => document.querySelector('#play').textContent === '播放');
    assert.equal(await page.locator('#remaining').innerText(), '15');
    await page.waitForTimeout(320);
    assert.equal(await page.locator('#remaining').innerText(), '15');
    await page.locator('#speed').selectOption('100');
    await page.locator('#play').click();
    await page.locator('#result').waitFor({state: 'visible'});
    const result = await api();
    const expected = await expectedFromCsv(paths[0]);
    assert.equal(result.phase, 'finished');
    assert.equal(result.position_units, 0);
    assert.equal(result.net_pnl_units, expected.net);
    assert.equal(result.passed, expected.net > 0);
    assert.equal(result.fills.at(-1).reason, 'settlement');
    assert.deepEqual(result.fills.map(fill => fill.quantity_units), expected.units);
    assert.deepEqual(result.fills.map(fill => fill.fee_units), expected.fees);
    assert.match(await page.locator('#outcome').innerText(), expected.net > 0 ? /盈利 · 通关/ : /亏损 · 未通关/);
    if (name === 'historical') await page.screenshot({path: join(output, 'trading-room-settled.png'), fullPage: true});

    const reset = await respond('restart');
    await pause(page);
    assert.deepEqual({...reset, revision: initial.revision}, initial);
    await respond('buy');
    await respond('step');
    await respond('sell');
    await respond('step');
    await page.locator('#play').click();
    await page.locator('#result').waitFor({state: 'visible'});
    const repeat = await api();
    assert.deepEqual({...repeat, revision: result.revision}, result);
    assert.deepEqual(errors, []);
    assert.deepEqual(externalRequests, []);
    return {
      inputSha256: await Promise.all(paths.map(async path => createHash('sha256').update(await fs.readFile(path)).digest('hex'))),
      counts: Object.fromEntries(periods.map(period => [period, initial.charts[period].closed.length])),
      initialHourlyCloseTicks: initial.charts['1h'].forming.close,
      hourlyCloseTicks: hourlyClose,
      identicalReplay: true,
      netPnlCashUnits: result.net_pnl_units,
      fills: result.fills
    };
  } finally {
    await page.close();
    server.kill();
  }
}

async function openingScreenshots(browser, paths) {
  const [server, ready] = start(paths);
  const page = await browser.newPage({viewport: {width: 1320, height: 850}});
  try {
    await page.goto(await ready);
    await pause(page);
    const charts = [];
    for (const period of periods) {
      await page.locator(`[data-period="${period}"]`).click();
      charts.push(await page.locator('#chart').screenshot());
    }
    return charts;
  } finally {
    await page.close();
    server.kill();
  }
}

async function checkDenseHistory(browser, paths) {
  const [server, ready] = start(paths, false);
  const page = await browser.newPage({viewport: {width: 1920, height: 1000}, deviceScaleFactor: 1});
  try {
    const url = await ready;
    await page.addInitScript(() => {
      const fillRect = CanvasRenderingContext2D.prototype.fillRect;
      CanvasRenderingContext2D.prototype.fillRect = function (x, y, width, height) {
        if (width === 1 && height > 2 && ['#73dbb3', '#ff9c94'].includes(this.fillStyle)) {
          window.sawOnePixelCandle = true;
        }
        return fillRect.call(this, x, y, width, height);
      };
    });
    await page.goto(url);
    await pause(page);
    const initial = await (await page.request.get(url + '/api/state')).json();
    const chart = page.locator('#chart');
    const initialView = await viewport(chart);
    assert.ok(initial.charts['1m'].closed.length >= 4320);
    assert.ok(initialView.visible > 2800 && initialView.visible < initial.charts['1m'].closed.length);
    assert.equal(initialView.spacing, 0.5);
    await page.waitForFunction(() => window.sawOnePixelCandle === true);
    const box = await chart.boundingBox();
    await drag(page, box.x + box.width / 2, box.y + 120, 175);
    assert.ok((await viewport(chart)).left < initialView.left);
    await page.getByRole('button', {name: '回到最新'}).click();
    await page.waitForFunction(left =>
      Math.abs(Number(document.querySelector('#chart').dataset.leftSlot) - left) < 0.1, initialView.left);
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
    await page.mouse.wheel(0, -650);
    await page.waitForFunction(spacing =>
      Number(document.querySelector('#chart').dataset.barSpacing) > spacing, initialView.spacing);
    const zoomed = await viewport(chart);
    assert.ok(zoomed.visible < initialView.visible);
    await page.mouse.wheel(0, 650);
    await page.waitForFunction(spacing =>
      Number(document.querySelector('#chart').dataset.barSpacing) < spacing, zoomed.spacing);
    assert.ok((await viewport(chart)).visible > zoomed.visible);
    await page.mouse.wheel(0, 650);
    await page.waitForFunction(() => Number(document.querySelector('#chart').dataset.barSpacing) === 0.5);
    await chart.dblclick();
    await page.mouse.move(5, 5);
    await page.screenshot({path: join(output, 'trading-room-dense.png'), fullPage: true});
    assert.deepEqual(await (await page.request.get(url + '/api/state')).json(), initial);
    return {minuteBars: initialView.visible, barSpacingPixels: initialView.spacing,
      candleDevicePixels: 1, availableMinuteBars: initial.charts['1m'].closed.length,
      weeklyBars: initial.charts['1w'].closed.length};
  } finally {
    await page.close();
    server.kill();
  }
}

async function main() {
  await fs.mkdir(output, {recursive: true});
  const fixtures = await fs.mkdtemp(join(output, 'fixtures-'));
  const reference = join(fixtures, 'reference');
  const altered = join(fixtures, 'altered');
  execFileSync(python, ['-c', [
    'import runpy, sys',
    'from pathlib import Path',
    'fixture = runpy.run_path("tests/e2e/test_trading_room_terminal.py")',
    "fixture['make_replay'](Path(sys.argv[1]))",
    "fixture['make_replay'](Path(sys.argv[2]), change_future=True)"
  ].join('\n'), reference, altered], {cwd: project, env, stdio: 'inherit'});
  const fixturePaths = directory => ['minutes', 'hours', 'days']
    .map(period => join(directory, period + '.csv'));
  const historical = ['1m', '1h', '1d']
    .map(period => join(history, `btcusdt-${period}-opening.csv`));

  const browser = await chromium.launch({executablePath: process.env.REPLAY_CHROMIUM});
  try {
    const originalScreens = await openingScreenshots(browser, fixturePaths(reference));
    const changedScreens = await openingScreenshots(browser, fixturePaths(altered));
    assert.deepEqual(changedScreens, originalScreens);
    await checkRandomAutoplay(browser, historical);
    await checkOwnerChart(browser, historical);
    const report = {
      sharedOwnerAndReplayChart: true,
      randomAutoplayAndChartNavigation: true,
      openingChartsUnchangedWithDifferentFuture: true,
      synthetic: await run(browser, 'synthetic', fixturePaths(reference)),
      historical: await run(browser, 'historical', historical)
    };
    if (process.env.REPLAY_EXTENDED_HISTORY) {
      const extended = ['1m', '1h', '1d'].map(period =>
        join(process.env.REPLAY_EXTENDED_HISTORY, 'btcusdt-' + period + '-opening.csv'));
      report.denseHistoricalChart = await checkDenseHistory(browser, extended);
    }
    await fs.writeFile(join(output, 'journey-results.json'), JSON.stringify(report, null, 2) + '\n');
    console.log(JSON.stringify(report));
  } finally {
    await browser.close();
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
