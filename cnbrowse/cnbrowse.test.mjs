import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { EventEmitter } from 'node:events';
import {
  parseArgs,
  resolveSites,
  CDP,
  Page,
  Runner,
} from './cnbrowse.mjs';

test('parseArgs parses --proxy, --no-risk, --max-rate, --target-traffic, --dwell', () => {
  const o = parseArgs([
    '--proxy', 'http://127.0.0.1:7890',
    '--no-risk',
    '--max-rate', '10',
    '--target-traffic', '500MB',
    '--dwell', '5-12',
  ]);
  assert.equal(o.proxy, 'http://127.0.0.1:7890');
  assert.equal(o.noRisk, true);
  assert.equal(o.maxRate, 10e6);
  assert.equal(o.targetBytes, 500 * 1024 * 1024);
  assert.equal(o.minDwell, 5);
  assert.equal(o.maxDwell, 12);
});

test('resolveSites filters --no-risk and loads external sites.json', () => {
  const dir = mkdtempSync(join(tmpdir(), 'cnbrowse-sites-'));
  try {
    const ext = join(dir, 'sites.json');
    writeFileSync(ext, JSON.stringify([
      { n: '测试站', u: 'https://example.test/', c: 'customtest', heavy: true },
      { n: '风险站', u: 'https://risk.test/', c: 'customtest', risk: true },
      { n: '重复新浪', u: 'https://www.sina.com.cn/', c: 'portal' },
    ]));
    const optsAll = parseArgs(['-c', 'customtest']);
    const allCustom = resolveSites(optsAll, ext);
    assert.equal(allCustom.length, 2);

    const optsNoRisk = parseArgs(['--no-risk']);
    const filtered = resolveSites(optsNoRisk, ext);
    assert.ok(filtered.every((s) => !s.risk));
    assert.ok(filtered.some((s) => s.u === 'https://example.test/'));
    assert.ok(!filtered.some((s) => s.u === 'https://risk.test/'));
    assert.equal(filtered.filter((s) => s.u === 'https://www.sina.com.cn/').length, 1);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('Runner.pace enforces bits/s accurately (no 8x unit bug) and stops promptly', async () => {
  const opts = parseArgs(['--max-rate', '10', '-q']);
  const runner = new Runner(opts, {});
  // Simulate 20 Mbps average rate (2.5 MB in 1s). Old buggy code broke immediately because 2.5e6 < 10e6.
  runner.traffic.t0 = Date.now() - 1000;
  runner.traffic.bytes = 2.5e6;
  let stoppedDuringWait = false;
  setTimeout(() => {
    stoppedDuringWait = true;
    runner.stopped = true;
  }, 150);
  const t0 = Date.now();
  await runner.pace();
  const waited = Date.now() - t0;
  assert.equal(stoppedDuringWait, true, 'pace() should wait instead of exiting immediately at 20 Mbps vs 10 Mbps limit');
  assert.ok(waited >= 120, `expected pace() to wait, waited ${waited}ms`);

  // When rate <= maxRate, pace() returns immediately
  const runnerOk = new Runner(parseArgs(['--max-rate', '10', '-q']), {});
  runnerOk.traffic.t0 = Date.now() - 1000;
  runnerOk.traffic.bytes = 1e6; // 8 Mbps <= 10 Mbps
  const t1 = Date.now();
  await runnerOk.pace();
  assert.ok(Date.now() - t1 < 100);
});

test('Runner.visit returns sec and browseOnce displays single-page rate in bits/s', async () => {
  const opts = parseArgs(['--no-video', '--depth', '0']);
  const runner = new Runner(opts, {});
  const logs = [];
  runner.logln = (m) => logs.push(m);
  const origRandom = Math.random;
  Math.random = () => 0.99; // avoid opening random extra tab
  try {
    const fakePage = {
      mark() {},
      async navigate() { await new Promise((r) => setTimeout(r, 120)); },
      async waitForQuiet() {},
      async scrollThrough() {},
      async stimulate() {},
      async title() { return 'Demo'; },
      takeDelta() { return { bytes: 125_000, requests: 5, failed: 0, byType: new Map(), hosts: new Map() }; },
    };
    const r = await runner.visit(fakePage, 'https://example.com/', 'Demo', false);
    assert.ok(r.sec >= 0.1, `expected sec >= 0.1, got ${r.sec}`);

    runner.visit = async () => ({
      bytes: 1_000_000, // 8 Mb in 2s -> 4.00 Mbps
      requests: 10,
      failed: 0,
      byType: new Map(),
      hosts: new Map(),
      title: 'RateTest',
      sec: 2,
    });
    await runner.browseOnce(fakePage, { n: '示例', u: 'https://example.com/', c: 'news' });
    assert.match(logs[0], /4\.00 Mbps/);
  } finally {
    Math.random = origRandom;
  }
});

test('Page.pickArticleLink awaits this.url() and filters to same-host links', async () => {
  const fakeCdp = { on: () => () => {}, send: async () => ({}) };
  const page = new Page({ cdp: fakeCdp, version: 'Chrome/159.0.0.0', opts: {} }, 't1', 's1');
  page.url = async () => 'https://www.example.com/index.html';
  page.evaluate = async () => ([
    { u: 'https://ads.other.com/click/1/2/3/4/5', t: '外部广告链接非常长', deep: 9, host: 'ads.other.com' },
    { u: 'https://www.example.com/news/2026/article.html', t: '本站新闻详情文章标题', deep: 6, host: 'www.example.com' },
  ]);
  const picked = await page.pickArticleLink(true, []);
  assert.ok(picked);
  assert.equal(picked.host, 'www.example.com');
});

test('Page.playPageVideo tracks ranked activeVideo symbol instead of raw first video', async () => {
  const capturedExprs = [];
  const fakeCdp = { on: () => () => {}, send: async () => ({}) };
  const page = new Page({ cdp: fakeCdp, version: 'Chrome/159.0.0.0', opts: {} }, 't1', 's1');
  page.probeVideos = async () => ([{
    ctxId: 1,
    vids: [
      { src: 'hidden.mp4', dur: 10, t: 0, paused: true, rs: 0, area: 0, vis: false, inView: false },
      { src: 'main.mp4', dur: 120, t: 0, paused: true, rs: 4, area: 300000, vis: true, inView: true },
    ],
  }]);
  let pollCount = 0;
  page.evaluate = async (expr) => {
    capturedExprs.push(expr);
    if (expr.includes('scrollIntoView')) return { ok: true, paused: false, dur: 120 };
    if (expr.includes('onScreen:')) return { w: 640, h: 360, muted: true, volume: 0, onScreen: true };
    pollCount++;
    return { t: pollCount * 2.5, paused: false, ended: pollCount >= 2, dur: 120 };
  };
  const res = await page.playPageVideo(3);
  assert.equal(res.played, true);
  assert.equal(res.duration, 120);
  assert.equal(res.onScreen, true);
  assert.ok(capturedExprs[0].includes("Symbol.for('cnbrowse.activeVideo')"));
  assert.ok(capturedExprs[1].includes("Symbol.for('cnbrowse.activeVideo')"));
});

test('Page deletes reqs entries on loadingFinished and loadingFailed', async () => {
  const handlers = new Map();
  const fakeCdp = {
    on(method, fn) {
      handlers.set(method, fn);
      return () => handlers.delete(method);
    },
    send: async () => ({}),
  };
  const page = new Page({ cdp: fakeCdp, version: 'Chrome/159.0.0.0', opts: {} }, 't1', 's1');
  await page.init();
  handlers.get('Network.responseReceived')({
    requestId: 'r1',
    type: 'Image',
    response: { url: 'https://example.com/1.png', status: 200, mimeType: 'image/png' },
  }, 's1');
  handlers.get('Network.responseReceived')({
    requestId: 'r2',
    type: 'Script',
    response: { url: 'https://example.com/2.js', status: 200, mimeType: 'application/javascript' },
  }, 's1');
  assert.equal(page.reqs.size, 2);

  handlers.get('Network.loadingFinished')({ requestId: 'r1', encodedDataLength: 1234 }, 's1');
  assert.equal(page.reqs.size, 1);
  assert.equal(page.bytes, 1234);

  handlers.get('Network.loadingFailed')({ requestId: 'r2' }, 's1');
  assert.equal(page.reqs.size, 0);
  assert.equal(page.failed, 1);
});

test('CDP rejects pending promises immediately when WebSocket closes', async () => {
  const origWs = globalThis.WebSocket;
  class FakeWebSocket extends EventEmitter {
    constructor() { super(); this.readyState = 1; }
    addEventListener(ev, fn, opts) { opts?.once ? this.once(ev, fn) : this.on(ev, fn); }
    send() {}
    close() { this.readyState = 3; this.emit('close'); }
  }
  globalThis.WebSocket = FakeWebSocket;
  try {
    const cdp = new CDP('ws://127.0.0.1:1/test');
    const p = cdp.send('Page.navigate', { url: 'https://example.com' });
    cdp.ws.emit('close');
    await assert.rejects(p, /CDP 连接已关闭/);
    await assert.rejects(cdp.send('Runtime.evaluate', { expression: '1' }), /CDP 连接已关闭/);
  } finally {
    globalThis.WebSocket = origWs;
  }
});

test('Runner puts repeatedly failing sites on cooldown and recreates crashed pages', async () => {
  const opts = parseArgs(['-n', '1', '--no-video', '-q']);
  const siteA = { n: 'A', u: 'https://a.example/', c: 'news' };
  const siteB = { n: 'B', u: 'https://b.example/', c: 'news' };
  opts._pool = [siteA, siteB];
  const runner = new Runner(opts, {});
  const now = Date.now();
  runner.noteSiteResult(siteA, false);
  runner.noteSiteResult(siteA, false);
  assert.equal(runner.visited.has('a.example'), false);
  runner.noteSiteResult(siteA, false);
  assert.ok(runner.visited.get('a.example') > now + 20 * 60 * 1000);

  let created = 0;
  let closed = 0;
  const fakeBrowser = {
    async newPage() {
      created++;
      return {
        crashed: created === 1,
        async close() { closed++; },
      };
    },
  };
  const crashOpts = parseArgs(['-n', '2', '--no-video', '-q']);
  crashOpts._pool = [siteB];
  const crashRunner = new Runner(crashOpts, fakeBrowser);
  let visits = 0;
  crashRunner.browseOnce = async () => {
    visits++;
    crashRunner.traffic.pages++;
  };
  await crashRunner.run();
  assert.equal(visits, 2);
  assert.equal(created, 2, 'should recreate page after crash');
  assert.ok(closed >= 2, 'should close crashed page and final page');
});
