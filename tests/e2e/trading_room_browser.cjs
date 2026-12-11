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
const periods = ['1m', '5m', '15m', '1h', '4h', '1d', '1w'];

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
  const args = ['apps.trading_room._archive_runner', minute, '--hours', hour, '--days', day, '--port', '0'];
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

function beijingMinute(opening, minute) {
  return new Date(Date.parse(opening) + (minute + 480) * 60_000)
    .toISOString().slice(0, 16).replace('T', ' ');
}

async function waitForReplayEnd(page) {
  await page.waitForFunction(() => document.querySelector('#play').textContent === '回放结束');
  assert.equal(await page.locator('#play').isEnabled(), false);
  assert.equal(await page.locator('#result, #restart, #randomize').count(), 0);
}

async function autoplayToEnd(page) {
  const remaining = await page.evaluate(() => state.remaining);
  await page.locator('#play').click();
  for (let step = 0; step < remaining; step++) {
    const {phase, revision} = await page.evaluate(() => ({phase: state.phase, revision: state.revision}));
    if (phase === 'finished') break;
    await page.clock.fastForward(1000);
    await page.waitForFunction(previous => state.revision > previous, revision);
  }
  await waitForReplayEnd(page);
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
    await page.clock.install();
    const url = await ready;
    const state = async () => (await page.request.get(url + '/api/state')).json();
    const initial = await state();
    assert.equal(initial.remaining, 52);
    assert.ok(initial.charts['1m'].closed.length >= 5 && initial.charts['1m'].closed.length <= 144);
    await page.goto(url);
    await page.waitForFunction(clock => document.querySelector('#replay-clock').textContent === clock,
      beijingMinute(initial.historical_start, 1));
    assert.equal(await page.locator('#play').getAttribute('data-mode'), 'pause');
    assert.equal(await page.getByRole('button', {name: '下一分钟'}).isEnabled(), false);
    await pause(page);
    assert.equal(await page.getByRole('button', {name: '下一分钟'}).isEnabled(), true);
    assert.equal((await state()).remaining, 51);
    await autoplayToEnd(page);
    const finished = await state();
    assert.equal(finished.phase, 'finished');
    assert.equal(finished.charts['1m'].closed.length, initial.charts['1m'].closed.length + 52);
    const randomized = await page.request.post(url + '/api/action', {
      data: {action: 'randomize', revision: finished.revision}
    });
    assert.equal(randomized.status(), 200);
    const next = await randomized.json();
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
    await page.clock.install();
    const url = await ready;
    const api = async () => (await page.request.get(url + '/api/state')).json();
    await page.goto(url);
    await pause(page);
    const initial = await api();
    assert.equal(initial.remaining, 52);
    assert.equal(initial.symbol, 'BTC/USDT');
    assert.equal(initial.historical_start, '2024-02-28T17:24:00+00:00');
    assert.equal(await page.locator('#replay-clock').innerText(), '2024-02-29 01:24');
    assert.equal(await page.locator('#chart-state, #chart-controls').count(), 0);
    assert.equal(await page.getByText('滚轮缩放 · 拖动平移 · 双击复位', {exact: true}).count(), 0);
    const attribution = page.locator('footer#chart-attribution a');
    assert.equal(await attribution.getAttribute('href'), 'https://www.tradingview.com/');
    assert.match(await attribution.innerText(), /TradingView Lightweight Charts™.*Copyright/);
    assert.equal(await page.locator('#chart a[href*="tradingview.com"]').count(), 0);
    const legendBox = await page.locator('#chart-legend').boundingBox();
    const chartBox = await page.locator('#chart').boundingBox();
    const chartPanel = await page.locator('.chart-panel').boundingBox();
    const attributionBox = await attribution.boundingBox();
    assert.ok(Math.abs(attributionBox.x + attributionBox.width - chartPanel.x - chartPanel.width) < 1);
    const ticket = page.getByRole('region', {name: '下单', exact: true});
    const ticketBox = await ticket.boundingBox();
    const account = page.locator('.account');
    const accountBox = await account.boundingBox();
    const fontSize = id => page.locator(id).evaluate(field => parseFloat(getComputedStyle(field).fontSize));
    assert.ok(await fontSize('#cash') > await fontSize('#equity'));
    assert.equal(legendBox.x, chartBox.x);
    assert.ok(legendBox.y + legendBox.height <= chartBox.y);
    assert.ok(ticketBox.x >= chartBox.x + chartBox.width);
    assert.equal(accountBox.x, ticketBox.x);
    assert.equal(accountBox.width, ticketBox.width);
    assert.ok(accountBox.y + accountBox.height <= ticketBox.y);
    const marketBox = await page.getByRole('complementary', {name: '行情', exact: true}).boundingBox();
    assert.ok(marketBox.x + marketBox.width <= chartBox.x);
    const instruments = page.getByRole('table', {name: '交易对象', exact: true});
    const listBox = await instruments.boundingBox();
    assert.ok(listBox.x + listBox.width <= chartBox.x);
    assert.equal(await instruments.getByRole('rowheader').innerText(), initial.symbol);
    assert.equal(await ticket.locator('#order-quote').innerText(), await instruments.locator('#quote').innerText());
    const controlsBox = await page.getByRole('group', {name: '回放控制'}).boundingBox();
    assert.ok(controlsBox.y >= chartBox.y + chartBox.height);
    assert.equal(await page.getByRole('group', {name: '回放控制'}).getByRole('combobox').count(), 0);
    const ledgerBox = await page.getByRole('region', {name: '交易记录', exact: true}).boundingBox();
    assert.ok(ledgerBox.y >= controlsBox.y + controlsBox.height);
    assert.ok(ledgerBox.x + ledgerBox.width <= ticketBox.x);
    const orderSize = ticket.getByRole('spinbutton', {name: '委托比例'});
    assert.equal(await orderSize.inputValue(), '50');
    assert.equal(await page.getByText('暂无持仓', {exact: true}).isVisible(), true);
    await page.locator('#tab-position').press('End');
    assert.equal(await page.locator('#tab-fills').getAttribute('aria-selected'), 'true');
    assert.equal(await page.getByRole('table', {name: '成交记录'}).isVisible(), true);
    assert.equal(await page.getByText('暂无成交', {exact: true}).isVisible(), true);
    await page.locator('#tab-fills').press('Home');
    await ticket.getByRole('button', {name: '卖出', exact: true}).click();
    assert.equal(await ticket.getByRole('button', {name: '卖出 BTC'}).isEnabled(), false);
    await ticket.getByRole('button', {name: '买入', exact: true}).click();
    for (const invalid of ['', '0', '1.5', '101']) {
      await orderSize.fill(invalid);
      assert.equal(await ticket.locator('#submit-order').isEnabled(), false);
    }
    await orderSize.fill('25');
    assert.equal(await ticket.locator('#submit-order').isEnabled(), true);
    assert.equal(await ticket.locator('#order-sizing').innerText(), '最多 2,500.00 USDT');
    await orderSize.fill('50');
    const price = new Intl.NumberFormat('zh-CN', {minimumFractionDigits: 2, maximumFractionDigits: 2});
    const volume = new Intl.NumberFormat('zh-CN', {maximumFractionDigits: 4});
    const labels = await page.evaluate(timestamp => {
      const {TickMarkType} = window.LightweightCharts;
      const format = replayChart.scale.options().tickMarkFormatter;
      return [
        format(timestamp - 60, TickMarkType.Time),
        format(timestamp - 60, TickMarkType.DayOfMonth),
        format(timestamp, TickMarkType.Year),
        format(timestamp - 84 * 60, TickMarkType.Time)
      ];
    }, Date.parse(initial.historical_start) / 1000);
    assert.deepEqual(labels, ['01:23', '02-29', '2024', '02-29']);
    assert.equal(await instruments.locator('#round-delta').innerText(), '0.00');
    assert.equal(await instruments.locator('#round-change').innerText(), '0.00%');
    for (const period of periods) {
      const tab = page.locator(`[data-period="${period}"]`);
      await tab.click();
      assert.equal(await tab.getAttribute('aria-pressed'), 'true');
      const {closed, forming} = initial.charts[period];
      assert.ok(closed.length > 0);
      const latest = forming || closed.at(-1);
      const readout = [
        beijingMinute(initial.historical_start, latest.start_minute),
        '开 ' + price.format(latest.open / 100), '高 ' + price.format(latest.high / 100),
        '低 ' + price.format(latest.low / 100), '收 ' + price.format(latest.close / 100),
        '量 ' + volume.format(latest.volume_units / 1e8) + ' BTC'
      ].join(' · ') + (forming ? ' · 未收盘' : '');
      await page.waitForFunction(({count, readout}) =>
        Number(document.querySelector('#chart').dataset.visibleBars) === count &&
        document.querySelector('#chart-legend').textContent === readout,
      {count: closed.length + Number(Boolean(forming)), readout});
      if (period === '1m') {
        const atLatest = await page.locator('#chart-legend').innerText();
        await page.mouse.move(chartBox.x + chartBox.width / 2, chartBox.y + chartBox.height / 3);
        await page.waitForFunction(text => document.querySelector('#chart-legend').textContent !== text, atLatest);
        await page.mouse.move(5, 5);
        await page.waitForFunction(text => document.querySelector('#chart-legend').textContent === text, atLatest);
      }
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
      let actionButton = page.locator('#' + id);
      if (id === 'buy' || id === 'sell') {
        await page.locator('#side-' + id).click();
        actionButton = page.locator('#submit-order');
      }
      const [response] = await Promise.all([
        page.waitForResponse(item => item.url().endsWith('/api/action')),
        actionButton.click()
      ]);
      assert.equal(response.status(), 200);
      return response.json();
    };
    await respond('buy');
    assert.match(await page.locator('#pending').innerText(), /买入 50%/);
    assert.equal(await ticket.locator('#submit-order').isEnabled(), false);
    await page.locator('#tab-orders').click();
    assert.equal(await page.locator('#open-size').innerText(), '50%');
    await respond('cancel');
    assert.equal((await api()).pending, null);
    assert.equal(await page.getByText('暂无委托', {exact: true}).isVisible(), true);
    await respond('buy');
    await page.getByRole('button', {name: '日线', exact: true}).click();
    const opened = await respond('step');
    assert.equal(opened.market_minute, 1);
    assert.equal(opened.charts['1d'].forming.close, opened.last_price_ticks);
    const delta = (opened.last_price_ticks - initial.last_price_ticks) / 100;
    const signedPrice = new Intl.NumberFormat('zh-CN', {
      minimumFractionDigits: 2, maximumFractionDigits: 2, signDisplay: 'exceptZero'
    });
    assert.equal(await instruments.locator('#round-delta').innerText(), signedPrice.format(delta));
    await page.locator('#tab-position').click();
    assert.match(await page.locator('#holding').innerText(), /BTC/);
    await page.locator('#tab-fills').click();
    assert.equal(await page.getByText('暂无成交', {exact: true}).isVisible(), false);
    assert.equal(await page.locator('#fills tr').count(), 1);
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
    const submit = ticket.locator('#submit-order');
    const submitAppearance = () => submit.evaluate(button => {
      const {backgroundColor, borderColor, color, opacity} = getComputedStyle(button);
      return {backgroundColor, borderColor, color, opacity};
    });
    const beforeStep = await submitAppearance();
    assert.equal(await submit.isEnabled(), true);
    await page.locator('#play').click();
    await Promise.race([
      stepHeld,
      page.waitForTimeout(2200).then(() => { throw new Error('播放未发出下一步请求'); })
    ]);
    try {
      assert.equal(await submit.getAttribute('aria-disabled'), 'true');
      assert.deepEqual(await submitAppearance(), beforeStep);
      assert.equal(await orderSize.isEnabled(), true);
      await page.locator('#play').click();
      assert.equal(await page.locator('#play').innerText(), '暂停中…');
      assert.equal(await page.locator('#replay-clock').innerText(), beijingMinute(initial.historical_start, 36));
    } finally {
      releaseStep();
    }
    await page.waitForFunction(() => document.querySelector('#play').textContent === '播放');
    assert.equal(await page.locator('#replay-clock').innerText(), beijingMinute(initial.historical_start, 37));
    assert.equal(await submit.isEnabled(), true);
    await page.clock.fastForward(1000);
    assert.equal(await page.locator('#replay-clock').innerText(), beijingMinute(initial.historical_start, 37));
    await autoplayToEnd(page);
    const result = await api();
    const expected = await expectedFromCsv(paths[0]);
    assert.equal(result.phase, 'finished');
    assert.equal(await instruments.getByRole('rowheader').innerText(), result.symbol);
    assert.equal(result.position_units, 0);
    assert.equal(result.net_pnl_units, expected.net);
    assert.equal(result.passed, expected.net > 0);
    assert.equal(result.fills.at(-1).reason, 'settlement');
    assert.deepEqual(result.fills.map(fill => fill.quantity_units), expected.units);
    assert.deepEqual(result.fills.map(fill => fill.fee_units), expected.fees);
    if (name === 'historical') await page.screenshot({path: join(output, 'trading-room-settled.png'), fullPage: true});

    const restarted = await page.request.post(url + '/api/action', {
      data: {action: 'restart', revision: result.revision}
    });
    assert.equal(restarted.status(), 200);
    const reset = await restarted.json();
    await page.reload();
    await pause(page);
    assert.deepEqual({...reset, revision: initial.revision}, initial);
    assert.equal(await instruments.getByRole('rowheader').innerText(), initial.symbol);
    await respond('buy');
    await respond('step');
    await respond('sell');
    await respond('step');
    await autoplayToEnd(page);
    const repeat = await api();
    assert.deepEqual({...repeat, revision: result.revision}, result);
    assert.deepEqual(errors, []);
    assert.deepEqual(externalRequests, []);
    if (name === 'historical') {
      await page.setViewportSize({width: 390, height: 844});
      const mobileChart = await page.locator('#chart').boundingBox();
      const mobileTicket = await ticket.boundingBox();
      const mobileAccount = await account.boundingBox();
      assert.ok(mobileAccount.y >= mobileChart.y + mobileChart.height);
      assert.ok(mobileAccount.y + mobileAccount.height <= mobileTicket.y);
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), 390);
      assert.ok(await page.locator('#pane-fills').evaluate(table => table.scrollWidth === table.clientWidth));
      await page.screenshot({path: join(output, 'trading-room-mobile.png'), fullPage: true});
    }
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
        if (width === 1 && height > 2 && ['#2ebd85', '#f6465d'].includes(this.fillStyle)) {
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
    const plotWidth = await chart.locator('canvas').evaluateAll(panes =>
      Math.max(...panes.map(pane => pane.clientWidth)));
    assert.ok(initialView.visible >= Math.floor(plotWidth / 0.5) - 6);
    assert.ok(initialView.visible < initial.charts['1m'].closed.length);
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
