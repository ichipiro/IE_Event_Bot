import assert from "node:assert/strict";
import test from "node:test";

import { registerCalendarCommand } from "./register_discord_calendar.mjs";

const env = {
  DISCORD_TOKEN: "test-token",
  DISCORD_APPLICATION_ID: "123456789012345678",
  DISCORD_GUILD_ID: "234567890123456789",
};
const commandId = "345678901234567890";

test("対象サーバーへ年と月の任意引数を持つコマンドを新規登録する", async () => {
  const command = await registerCalendarCommand(env, async (url, options) => {
    assert.equal(url, "https://discord.com/api/v10/applications/123456789012345678/guilds/234567890123456789/commands");
    assert.equal(options.method, "POST");
    assert.equal(options.headers.Authorization, "Bot test-token");
    assert.equal(options.redirect, "error");

    const body = JSON.parse(options.body);
    assert.equal(body.name, "calendar");
    assert.equal(body.type, 1);
    assert.deepEqual(
      body.options.map(option => [option.type, option.name, option.name_localizations.ja,
        option.required, option.min_value, option.max_value]),
      [[4, "year", "年", false, 1900, 9998], [4, "month", "月", false, 1, 12]],
    );
    return Response.json({ name: "calendar", id: commandId }, { status: 201 });
  });
  assert.equal(command, commandId);
});

test("同名コマンドの更新応答を受け付ける", async () => {
  const command = await registerCalendarCommand(env, async () => {
    return Response.json({ name: "calendar", id: commandId }, { status: 200 });
  });
  assert.equal(command, commandId);
});

test("環境変数が不正なら通信前に失敗する", async () => {
  for (const [key, value] of [
    ["DISCORD_TOKEN", ""],
    ["DISCORD_APPLICATION_ID", "../"],
    ["DISCORD_GUILD_ID", "/other"],
  ]) {
    await assert.rejects(
      registerCalendarCommand({ ...env, [key]: value }, async () => assert.fail("外部通信を行った")),
      new RegExp(key),
    );
  }
});

test("Discord による拒否や通信失敗の詳細からトークンを出力しない", async () => {
  await assert.rejects(
    registerCalendarCommand(env, async () => new Response("test-token", { status: 403 })),
    { message: "Discord がコマンド登録を拒否しました（HTTP 403）" },
  );
  await assert.rejects(
    registerCalendarCommand(env, async () => { throw new Error("test-token"); }),
    { message: "Discord のコマンド登録 API に接続できませんでした" },
  );
});

test("Discord の成功応答でも登録結果が壊れている場合は失敗する", async () => {
  await assert.rejects(
    registerCalendarCommand(env, async () => Response.json({ name: "wrong", id: commandId }, { status: 201 })),
    { message: "Discord のコマンド登録結果を確認できませんでした" },
  );
});
