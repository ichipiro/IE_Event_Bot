import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import { generateKeyPairSync, sign } from 'node:crypto';
import { once } from 'node:events';
import { cp, mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { createServer } from 'node:net';
import { test } from 'node:test';
import { setTimeout as delay } from 'node:timers/promises';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { chromium } from 'playwright';

const root = fileURLToPath(new URL('../', import.meta.url));
const host = '127.0.0.1';
const browserTimeout = 5_000;
const workerStartupTimeout = 60_000;
const applicationId = '800';
const discordOrigin = 'https://discord.com';
const activityProxyOrigin = `https://${applicationId}.discordsays.com`;
const activityFrameId = 'calendar-frame';
const activityInstanceId = 'i-300-gc-100-200';
const activityChannelId = '200';

async function localPort() {
  const server = createServer().listen(0, host);
  await once(server, 'listening');
  const { port } = server.address();
  await new Promise((resolve) => server.close(resolve));
  return port;
}

async function startWorker(t, publicKey, api, { activity = false } = {}) {
  const port = await localPort();
  const origin = `https://${host}:${port}`;
  const temp = join(root, '.tmp');
  await mkdir(temp, { recursive: true });
  const stage = await mkdtemp(join(temp, 'calendar-browser-e2e-'));
  let worker;
  let exit = Promise.resolve();
  t.after(async () => {
    if (worker?.pid && worker.exitCode === null) {
      try {
        process.kill(-worker.pid, 'SIGTERM');
      } catch (error) {
        if (error.code !== 'ESRCH') {
          throw error;
        }
      }
    }
    await exit;
    await rm(stage, { recursive: true, force: true });
  });
  await cp(join(root, 'workers/src'), join(stage, 'src'), {
    recursive: true,
    filter: (file) => !file.endsWith('__pycache__'),
  });
  await cp(join(root, 'workers/requirements.txt'), join(stage, 'requirements.txt'));
  await cp(join(root, 'tools/fixtures/calendar_browser/entry.py'), join(stage, 'src/calendar_browser_e2e.py'));
  await writeFile(join(stage, 'wrangler.json'), JSON.stringify({
    name: 'calendar-browser-e2e',
    main: 'src/calendar_browser_e2e.py',
    compatibility_date: '2026-03-07',
    compatibility_flags: ['python_workers'],
    ...(activity ? {
      kv_namespaces: [{ binding: 'STATE_KV', id: '0'.repeat(32), remote: false }],
      durable_objects: {
        bindings: [{ name: 'SYNC_COORDINATOR', class_name: 'SyncCoordinator' }],
      },
      migrations: [{ tag: 'v1-sync-coordinator', new_sqlite_classes: ['SyncCoordinator'] }],
    } : {}),
    vars: {
      DISCORD_APPLICATION_PUBLIC_KEY: publicKey,
      DISCORD_GUILD_ID: '100',
      DISCORD_CALENDAR_ORIGIN: origin,
      EXTERNAL_EVENT_EXCLUDE_THROUGH_YEAR: '2025',
      ...(activity ? {
        DISCORD_APPLICATION_ID: applicationId,
        DISCORD_CALENDAR_ACTIVITY_ENABLED: 'true',
        EVENT_SETTINGS_ENABLED: 'true',
        EVENT_SETTINGS_ROLE_IDS: '401,402',
        GOOGLE_RECURRING_NEXT_ONLY: 'true',
        GOOGLE_CALENDAR_ID: 'calendar-browser-test',
        DISCORD_TOKEN: 'calendar-browser-test-discord',
        NOTION_DISCORD_CALENDAR_ID: '3'.repeat(32),
      } : {}),
      NOTION_EVENT_ID: '1'.repeat(32),
      NOTION_EVENT_INTERNAL_ID: '2'.repeat(32),
      NOTION_TOKEN: 'calendar-browser-test-notion',
    },
  }));
  worker = spawn(join(root, 'node_modules/.bin/wrangler'), [
    'dev', '--config', 'wrangler.json', '--local', '--local-protocol', 'https',
    '--ip', host, '--port', String(port),
  ], {
    cwd: stage,
    env: {
      ...process.env,
      CLOUDFLARE_LOAD_DEV_VARS_FROM_DOT_ENV: 'false',
      CLOUDFLARE_INCLUDE_PROCESS_ENV: 'false',
      WRANGLER_SEND_METRICS: 'false',
    },
    stdio: ['ignore', 'pipe', 'pipe'],
    detached: true,
  });
  let logs = '';
  worker.stdout.on('data', (chunk) => { logs = (logs + chunk).slice(-4_000); });
  worker.stderr.on('data', (chunk) => { logs = (logs + chunk).slice(-4_000); });
  exit = new Promise((resolve) => {
    worker.once('exit', resolve);
    worker.once('error', (error) => {
      logs += error.message;
      resolve();
    });
  });
  const deadline = Date.now() + workerStartupTimeout;
  while (Date.now() < deadline && worker.pid && worker.exitCode === null) {
    // Wrangler の HTTPS が待ち受けを始める前は接続に失敗する。
    const response = await api.get(`${origin}/health`, { timeout: 1_000 }).catch(() => null);
    if (response?.ok()) {
      return origin;
    }
    await delay(250);
  }
  throw new Error(`ローカル Worker を起動できませんでした。\n${logs}`);
}

async function sendInteraction(api, origin, privateKey, payload) {
  const body = JSON.stringify(payload);
  const timestamp = String(Math.floor(Date.now() / 1_000));
  const signature = sign(null, Buffer.from(timestamp + body), privateKey).toString('hex');
  const interaction = await api.post(`${origin}/discord/interactions`, {
    data: body,
    headers: {
      'Content-Type': 'application/json',
      'X-Signature-Timestamp': timestamp,
      'X-Signature-Ed25519': signature,
    },
  });
  assert.equal(interaction.status(), 200);
  return interaction.json();
}

async function waitDiscordMessage(api, origin, token) {
  const deadline = Date.now() + browserTimeout;
  while (Date.now() < deadline) {
    const reply = await api.get(`${origin}/test/discord-message/${token}`);
    if (reply.status() === 200) {
      return reply.json();
    }
    assert.equal(reply.status(), 404);
    await delay(100);
  }
  throw new Error('Discord のメッセージが更新されませんでした。');
}

function sendCalendarCommand(api, origin, privateKey, channel, token, month = 12) {
  return sendInteraction(api, origin, privateKey, {
    type: 2,
    token,
    application_id: applicationId,
    guild_id: '100',
    channel_id: channel,
    member: { user: { id: '999' }, permissions: '1024' },
    data: {
      type: 1,
      name: 'calendar',
      options: [{ name: 'year', type: 4, value: 2026 }, { name: 'month', type: 4, value: month }],
    },
  });
}

async function discordCalendar(api, origin, privateKey, channel, token) {
  const response = await sendCalendarCommand(api, origin, privateKey, channel, token);
  assert.deepEqual(response, { type: 5, data: { flags: 64 } });

  const message = await waitDiscordMessage(api, origin, token);
  assert.equal(message.embeds[0].title, '2026年12月');
  return message;
}

function publicCalendarUrl(message, origin) {
  const button = calendarOpenButton(message);
  assert.equal(button.style, 5);
  const url = new URL(button.url);
  assert.equal(url.origin, origin);
  assert.equal(url.pathname, '/calendar');
  assert.deepEqual(Object.fromEntries(url.searchParams), { year: '2026', month: '12' });
  return url.toString();
}

function calendarOpenButton(message) {
  const button = message.components.flatMap((row) => row.components)
    .find((component) => component.type === 2 && component.label === 'カレンダーを開く');
  assert.ok(button);
  return button;
}

function activityParentPage() {
  const launch = new URL(activityProxyOrigin);
  launch.search = new URLSearchParams({
    frame_id: activityFrameId,
    instance_id: activityInstanceId,
    guild_id: '100',
    channel_id: activityChannelId,
    platform: 'desktop',
  });
  return `<!doctype html>
    <title>Discord Activity テスト</title>
    <script>
      const activityOrigin = ${JSON.stringify(activityProxyOrigin)};
      const activity = document.createElement("iframe");
      activity.title = "Discord Activity";
      activity.setAttribute("sandbox", "allow-scripts allow-same-origin");
      activity.style = "width: 1080px; height: 760px";
      window.addEventListener("message", (event) => {
        if (event.source !== activity.contentWindow || event.origin !== activityOrigin || !Array.isArray(event.data)) {
          return;
        }
        const [opcode, payload] = event.data;
        if (opcode === 0) {
          window.activityHandshake = payload;
        }
      });
      window.sendActivityReady = () => {
        activity.contentWindow.postMessage([1, {cmd: "DISPATCH", evt: "READY", data: {}}], activityOrigin);
      };
      activity.src = ${JSON.stringify(launch.toString())};
      window.addEventListener("DOMContentLoaded", () => document.body.append(activity));
    </script>`;
}

async function installActivityProxy(context, origin) {
  await context.route('**/*', async (route) => {
    const target = new URL(route.request().url());
    if (target.origin === discordOrigin && target.pathname === `/channels/100/${activityChannelId}`) {
      await route.fulfill({ contentType: 'text/html; charset=utf-8', body: activityParentPage() });
      return;
    }
    if (target.origin === activityProxyOrigin) {
      const response = await route.fetch({
        url: new URL(target.pathname + target.search, origin).toString(),
        maxRedirects: 0,
      });
      await route.fulfill({ response });
      return;
    }
    await route.abort('blockedbyclient');
  });
}

function discordDayMenu(message, day) {
  const menu = message.components.flatMap((row) => row.components)
    .find((component) => component.type === 3 && component.options.some((option) => option.value === day));
  assert.ok(menu, `Discord の日付選択に ${day} 日がありません。`);
  return menu;
}

async function discordDayDetails(api, origin, privateKey, channel, calendar) {
  const day = '18';
  const menu = discordDayMenu(calendar, day);
  assert.match(menu.options.find((option) => option.value === day).label, /・2件$/u);
  const token = `day-details-${channel}`;
  const payload = {
    type: 3,
    token,
    application_id: applicationId,
    guild_id: '100',
    channel_id: channel,
    member: { user: { id: '999' }, permissions: '1024' },
    message: { flags: 64 },
    data: { component_type: 3, custom_id: menu.custom_id, values: [day] },
  };
  const response = await sendInteraction(api, origin, privateKey, payload);
  assert.deepEqual(response, { type: 6 });
  const message = await waitDiscordMessage(api, origin, token);
  const description = message.embeds[0].description;
  assert.match(description, /定例会/u);
  assert.match(description, /内部確認会/u);
  assert.match(description, /内部会議室/u);
  assert.doesNotMatch(description, /残存した旧定例会|冬の交流会|第2会議室/u);
}

async function launchChromium() {
  const executablePath = process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE;
  if (executablePath) {
    return chromium.launch({ executablePath });
  }
  try {
    return await chromium.launch();
  } catch (error) {
    if (process.platform !== 'linux' || !error.message.includes("Executable doesn't exist")) {
      throw error;
    }
    const systemChromium = spawnSync('sh', ['-c', 'command -v chromium'], { encoding: 'utf8' }).stdout?.trim();
    if (!systemChromium) {
      throw error;
    }
    return chromium.launch({ executablePath: systemChromium });
  }
}

async function assertSundayFirstDecember(calendar) {
  const grid = calendar.getByRole('group', { name: '日付を選択' });
  assert.equal(await grid.getByRole('button').count(), 31);
  assert.deepEqual(await grid.locator('.weekday').allTextContents(), ['日', '月', '火', '水', '木', '金', '土']);
  assert.equal(await grid.locator('.weekday.sunday').textContent(), '日');
  assert.equal(await grid.locator('.weekday.saturday').textContent(), '土');
  const columns = await grid.evaluate((element) => {
    const headings = Array.from(element.querySelectorAll('.weekday'), (cell) => cell.getBoundingClientRect().left);
    return [1, 6].map((day) => {
      const left = element.querySelector(`button[data-day="${day}"]`).getBoundingClientRect().left;
      return headings.findIndex((heading) => Math.abs(heading - left) < 1);
    });
  });
  assert.deepEqual(columns, [2, 0]);
  assert.equal(await grid.getByRole('button', { name: /^12月1日（火）/u }).count(), 1);
  assert.equal(await grid.getByRole('button', { name: /^12月6日（日）/u }).count(), 1);
}

function colorLuminance(color) {
  const rgb = /^rgb\((\d+), (\d+), (\d+)\)$/u.exec(color);
  assert.ok(rgb, `computed color: ${color}`);
  const [red, green, blue] = rgb.slice(1).map((value) => {
    const channel = Number(value) / 255;
    return channel <= 0.04045 ? channel / 12.92 : ((channel + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * red + 0.7152 * green + 0.0722 * blue;
}

test('カレンダーのブラウザー E2E', { timeout: 90_000 }, async (t) => {
  const browser = await launchChromium();
  t.after(() => browser.close());
  const browserOptions = { ignoreHTTPSErrors: true };
  const desktop = await browser.newContext({ ...browserOptions, viewport: { width: 1240, height: 820 } });
  desktop.setDefaultTimeout(browserTimeout);
  const { privateKey, publicKey } = generateKeyPairSync('ed25519');
  const publicKeyHex = Buffer.from(publicKey.export({ format: 'jwk' }).x, 'base64url').toString('hex');
  const origin = await startWorker(t, publicKeyHex, desktop.request);
  const ordinary = await discordCalendar(desktop.request, origin, privateKey, '200', 'member-calendar');
  const ordinaryUrl = publicCalendarUrl(ordinary, origin);

  await t.test('通常チャンネルで内部予定を表示し、リンク先では外部公開予定だけを見られる', async () => {
    await discordDayDetails(desktop.request, origin, privateKey, '200', ordinary);
    const page = await desktop.newPage();
    const view = await page.goto(ordinaryUrl);
    assert.equal(view.status(), 200);
    assert.equal(page.url(), ordinaryUrl);
    assert.equal(view.request().redirectedFrom(), null);
    assert.deepEqual(await desktop.cookies(), []);
    await page.getByRole('heading', { name: '2026年12月', exact: true }).waitFor();
    await assertSundayFirstDecember(page);
    assert.equal(await page.locator('html').evaluate((element) => getComputedStyle(element).colorScheme), 'light');
    assert.equal(
      await page.locator('html').evaluate((element) => getComputedStyle(element).backgroundColor),
      'rgb(245, 246, 250)',
    );

    const emptyDate = page.getByRole('button', { name: /^12月4日/ });
    const details = page.getByRole('complementary', { name: '日別の予定' }).locator('[data-day-panel]:visible');
    await emptyDate.click();
    await details.getByText('予定なし', { exact: true }).waitFor();
    await emptyDate.press('ArrowRight');
    await page.keyboard.press('Enter');
    await details.getByText('オープンキャンパス', { exact: true }).waitFor();

    await page.getByRole('button', { name: /^12月18日/ }).click();
    await details.getByText('冬の交流会', { exact: true }).waitFor();
    await details.getByText('15:00〜16:30', { exact: true }).waitFor();
    await details.getByText('第2会議室', { exact: true }).waitFor();
    await details.getByText('ボードゲーム会', { exact: true }).waitFor();
    await details.getByText('残存した旧定例会', { exact: true }).waitFor();
    assert.doesNotMatch(await page.content(), /内部確認会|内部会議室/u);
    assert.equal(new URL(page.url()).searchParams.get('day'), '18');
    await page.getByRole('link', { name: '更新', exact: true }).click();
    await details.getByText('冬の交流会', { exact: true }).waitFor();
    assert.equal(new URL(page.url()).searchParams.get('day'), '18');
    await page.getByRole('link', { name: '翌月', exact: true }).click();
    await page.getByRole('heading', { name: '2027年1月', exact: true }).waitFor();
    await details.getByText('予定なし', { exact: true }).waitFor();
  });

  await t.test('別チャンネルでも同じ公開リンクを表示し、匿名端末で開ける', async () => {
    const mobile = await browser.newContext({ ...browserOptions, viewport: { width: 360, height: 800 } });
    mobile.setDefaultTimeout(browserTimeout);
    try {
      const meeting = await discordCalendar(mobile.request, origin, privateKey, '201', 'meeting-calendar');
      assert.equal(publicCalendarUrl(meeting, origin), ordinaryUrl);
      await discordDayDetails(mobile.request, origin, privateKey, '201', meeting);
      const page = await mobile.newPage();
      const view = await page.goto(`${origin}/calendar?year=2026&month=12&day=18`);
      assert.equal(view.status(), 200);
      assert.equal(view.request().redirectedFrom(), null);
      assert.deepEqual(await mobile.cookies(), []);
      const details = page.getByRole('complementary', { name: '日別の予定' }).locator('[data-day-panel]:visible');
      await details.getByText('冬の交流会', { exact: true }).waitFor();
      await details.getByText('残存した旧定例会', { exact: true }).waitFor();
      assert.doesNotMatch(await page.content(), /内部確認会|内部会議室/u);
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), 360);
    } finally {
      await mobile.close();
    }
  });

  await t.test('Discord Activity で手動テスト用の予定を表示する', async (activityTest) => {
    const activityOrigin = await startWorker(activityTest, publicKeyHex, desktop.request, { activity: true });
    await activityTest.test('署名付きのシリーズ設定をローカル DO へ保存して読み直す', async () => {
      const api = desktop.request;
      assert.equal((await api.post(`${activityOrigin}/test/series`)).status(), 200);
      const member = { user: { id: '999' }, permissions: '0', roles: ['402'] };
      async function interact(token, data) {
        const component = Boolean(data.custom_id);
        const reply = await sendInteraction(api, activityOrigin, privateKey, {
          type: component ? 3 : 2, token, application_id: applicationId, guild_id: '100', member, data,
          ...(component ? { message: { flags: 64 } } : {}),
        });
        assert.deepEqual(reply, component ? { type: 6 } : { type: 5, data: { flags: 64 } });
        return waitDiscordMessage(api, activityOrigin, token);
      }
      const list = await interact('series-list', { type: 1, name: 'event-settings' });
      const menu = list.components[0].components[0];
      const selection = { component_type: 3, custom_id: menu.custom_id, values: [menu.options[0].value] };
      const view = await interact('series-open', selection);
      assert.match(view.content, /作成・日程変更：ON/u);
      const toggle = view.components[0].components.find((control) => control.label === '作成通知をOFF');
      const updated = await interact('series-save', { component_type: 2, custom_id: toggle.custom_id });
      assert.match(updated.content, /保存しました/u);
      assert.match(updated.content, /照合待ち/u);
      const reopened = await interact('series-reopen', selection);
      assert.match(reopened.content, /作成・日程変更：OFF/u);
      assert.match(reopened.content, /照合待ち/u);
    });
    const activityCommand = await sendCalendarCommand(desktop.request, activityOrigin, privateKey, activityChannelId, 'activity-calendar');
    assert.deepEqual(activityCommand, { type: 12 });
    const otherCommand = await sendCalendarCommand(desktop.request, activityOrigin, privateKey, '201', 'other-activity-calendar', 11);
    assert.deepEqual(otherCommand, { type: 12 });
    const otherActivity = await desktop.request.get(
      `${activityOrigin}/activity?instance_id=i-303-gc-100-201&channel_id=${activityChannelId}`,
    );
    assert.equal(otherActivity.status(), 200);
    assert.match(await otherActivity.text(), /<h1>2026年11月<\/h1>/u);

    for (const prefix of ['/', '/activity']) {
      const view = await desktop.request.get(`${activityOrigin}${prefix}?year=2026&month=12`);
      assert.equal(view.status(), 401);
      assert.doesNotMatch(await view.text(), /内部確認会|内部会議室|手動確認会|手動テスト会場|定例会/u);
    }
    for (const instanceId of ['i-301-gc-100-200', 'i-302-gc-999-200']) {
      const inactive = await desktop.request.get(
        `${activityOrigin}/activity?instance_id=${instanceId}&channel_id=${activityChannelId}&year=2026&month=12`,
      );
      assert.equal(inactive.status(), 401);
      assert.doesNotMatch(await inactive.text(), /内部確認会|内部会議室|手動確認会|手動テスト会場|定例会/u);
    }
    const publicView = await desktop.request.get(`${activityOrigin}/calendar?year=2026&month=12`);
    assert.equal(publicView.status(), 200);
    const publicCalendar = await publicView.text();
    assert.match(publicCalendar, /冬の交流会/u);
    assert.match(publicCalendar, /残存した旧定例会/u);
    assert.doesNotMatch(publicCalendar, /内部確認会|内部会議室|手動確認会|手動テスト会場|手動定例会/u);

    await activityTest.test('起動中の Activity を照合して指定月の予定を取得する', async (calendarTest) => {
      const embedded = await browser.newContext({ ...browserOptions, viewport: { width: 1240, height: 820 } });
      embedded.setDefaultTimeout(browserTimeout);
      calendarTest.after(() => embedded.close());
      await installActivityProxy(embedded, activityOrigin);
      const page = await embedded.newPage();
      const hostPage = `${discordOrigin}/channels/100/${activityChannelId}`;
      const [launchResponse, hostResponse] = await Promise.all([
        page.waitForResponse((response) => {
          const target = new URL(response.url());
          return target.origin === activityProxyOrigin && target.pathname === '/';
        }),
        page.goto(hostPage),
      ]);
      assert.equal(hostResponse.status(), 200);
      assert.equal(launchResponse.status(), 200);
      assert.doesNotMatch(await launchResponse.text(), /手動確認会|手動定例会/u);
      const activity = page.frameLocator('iframe[title="Discord Activity"]');
      await page.waitForFunction(() => window.activityHandshake);
      assert.deepEqual(await page.evaluate(() => window.activityHandshake), {
        v: 1,
        encoding: 'json',
        client_id: applicationId,
        frame_id: activityFrameId,
      });
      const isActivityResponse = (response) => {
        const target = new URL(response.url());
        return target.origin === activityProxyOrigin && target.pathname === '/activity';
      };
      const [calendarResponse] = await Promise.all([
        page.waitForResponse(isActivityResponse),
        page.evaluate(() => window.sendActivityReady()),
      ]);
      assert.equal(calendarResponse.status(), 200);
      const calendarParameters = new URL(calendarResponse.url()).searchParams;
      assert.equal(calendarParameters.get('instance_id'), activityInstanceId);
      await activity.getByRole('heading', { name: '2026年12月', exact: true }).waitFor();
      await assertSundayFirstDecember(activity);
      const activityTheme = await activity.locator('html').evaluate((element) => {
        const { colorScheme, backgroundColor } = getComputedStyle(element);
        return { colorScheme, backgroundColor };
      });
      assert.deepEqual(activityTheme, { colorScheme: 'dark', backgroundColor: 'rgb(26, 27, 30)' });
      assert.equal(
        await activity.locator('.month-grid').evaluate((element) => getComputedStyle(element).backgroundColor),
        'rgb(36, 37, 42)',
      );
      const dateButton = activity.getByRole('button', { name: /^12月18日（金）/u });
      await dateButton.click();
      assert.equal(await dateButton.getAttribute('aria-pressed'), 'true');
      const selectedColors = await dateButton.evaluate((element) => {
        const dayNumber = element.querySelector('.day-number');
        return [getComputedStyle(dayNumber).color, getComputedStyle(element).backgroundColor];
      });
      const [dark, light] = selectedColors.map(colorLuminance).sort((a, b) => a - b);
      assert.ok((light + 0.05) / (dark + 0.05) >= 4.5, '選択した日付の文字に十分なコントラストがある');
      const details = activity.getByRole('complementary', { name: '日別の予定' }).locator('[data-day-panel]:visible');
      await details.getByText('手動確認会', { exact: true }).waitFor();
      await details.getByText('17:00〜18:00', { exact: true }).waitFor();
      await details.getByText('手動テスト会場', { exact: true }).waitFor();
      await details.getByText('手動定例会', { exact: true }).waitFor();
      assert.equal(await activity.getByText('定例会', { exact: true }).count(), 0);
      assert.doesNotMatch(await activity.locator('main').textContent(), /内部確認会|内部会議室|冬の交流会|第2会議室|残存した旧定例会/u);
      const [nextMonth] = await Promise.all([
        page.waitForResponse(isActivityResponse),
        activity.getByRole('button', { name: '翌月', exact: true }).click(),
      ]);
      assert.equal(nextMonth.status(), 200);
      assert.equal(new URL(nextMonth.url()).searchParams.get('instance_id'), activityInstanceId);
      await activity.getByRole('heading', { name: '2027年1月', exact: true }).waitFor();
      await details.getByText('予定なし', { exact: true }).waitFor();
      assert.equal(page.url(), hostPage);
      assert.equal(embedded.pages().length, 1);
      assert.deepEqual(await embedded.cookies(), []);
      const viewUrl = new URL(page.frames().find((frame) => frame.parentFrame() === page.mainFrame()).url());
      assert.equal(viewUrl.origin, activityProxyOrigin);
      assert.equal(viewUrl.pathname, '/');
      assert.equal(viewUrl.searchParams.get('frame_id'), activityFrameId);
      assert.equal(viewUrl.searchParams.get('year'), '2027');
      assert.equal(viewUrl.searchParams.get('month'), '1');
    });
  });
});
