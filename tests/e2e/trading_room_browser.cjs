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

function start(paths) {
  const [minute, hour, day] = paths;
  const server = spawn(python, ['-m', 'apps.trading_room', minute, '--hours', hour,
    '--days', day, '--port', '0'], {
    cwd: project, env,
    stdio: ['ignore', 'pipe', 'inherit']
  });
  const url = new Promise((resolve, reject) => {
    server.once('error', reject);
    server.once('exit', code => reject(new Error(`Replay server exited with status ${code}`)));
    server.stdout.once('data', row => resolve(row.toString().trim().split(' ').at(-1)));
  });
  return [server, url];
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

async function run(browser, name, paths) {
  const [server, ready] = start(paths);
  const page = await browser.newPage({viewport: {width: 1320, height: 850}});
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  try {
    const url = await ready;
    const api = async () => (await page.request.get(url + '/api/state')).json();
    await page.goto(url);
    await page.waitForFunction(() => document.querySelector('#remaining').textContent === '52');
    const initial = await api();
    assert.equal(initial.symbol, null);
    for (const period of periods) {
      const tab = page.locator(`[data-period="${period}"]`);
      await tab.click();
      assert.equal(await tab.getAttribute('aria-pressed'), 'true');
      assert.match(await page.locator('#chart-state').innerText(), /^24 根已收盘/);
      if (period !== '1m') assert.match(await page.locator('#chart-state').innerText(), /形成中/);
      assert.equal(initial.charts[period].closed.length, 24);
    }
    assert.deepEqual(await api(), initial);
    assert.equal(initial.charts['1h'].forming.close, name === 'historical' ? 6295802 : 24400);
    const canvas = await page.locator('#chart').evaluate(el => {
      const pixels = el.getContext('2d').getImageData(0, 0, el.width, el.height).data;
      return pixels.some((value, index) => index % 4 === 3 && value > 0);
    });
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
    await page.locator('#speed').selectOption('84');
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
    await page.waitForFunction(() => document.querySelector('#remaining').textContent === '52');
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
    const report = {
      openingChartsUnchangedWithDifferentFuture: true,
      synthetic: await run(browser, 'synthetic', fixturePaths(reference)),
      historical: await run(browser, 'historical', historical)
    };
    await fs.writeFile(join(output, 'journey-results.json'), JSON.stringify(report, null, 2) + '\n');
    console.log(JSON.stringify(report));
  } finally {
    await browser.close();
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
