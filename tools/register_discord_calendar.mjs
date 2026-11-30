import { resolve } from "node:path";
import { pathToFileURL } from "node:url";

const DISCORD_API = "https://discord.com/api/v10";
const CHAT_INPUT = 1;
const INTEGER = 4;
const HTTP_OK = 200;
const HTTP_CREATED = 201;
const REQUEST_TIMEOUT_MS = 15_000;
const SNOWFLAKE = /^[1-9][0-9]{0,19}$/u;

const CALENDAR_COMMAND = {
  type: CHAT_INPUT,
  name: "calendar",
  description: "Show the calendar for a month.",
  description_localizations: { ja: "指定した月のカレンダーを表示します" },
  options: [
    {
      type: INTEGER,
      name: "year",
      name_localizations: { ja: "年" },
      description: "Year. Defaults to the current year in Japan.",
      description_localizations: { ja: "年。省略すると日本時間の現在年になります" },
      required: false,
      min_value: 1900,
      max_value: 9998,
    },
    {
      type: INTEGER,
      name: "month",
      name_localizations: { ja: "月" },
      description: "Month. Defaults to the current month in Japan.",
      description_localizations: { ja: "月。省略すると日本時間の現在月になります" },
      required: false,
      min_value: 1,
      max_value: 12,
    },
  ],
};

export async function registerCalendarCommand(env = process.env, request = fetch) {
  const token = env.DISCORD_TOKEN?.trim();
  const application = env.DISCORD_APPLICATION_ID?.trim();
  const guild = env.DISCORD_GUILD_ID?.trim();
  if (!token || /\s/u.test(token)) {
    throw new Error("DISCORD_TOKEN に有効な Bot トークンを設定してください");
  }
  if (!application || !SNOWFLAKE.test(application)) {
    throw new Error("DISCORD_APPLICATION_ID にアプリケーション ID を設定してください");
  }
  if (!guild || !SNOWFLAKE.test(guild)) {
    throw new Error("DISCORD_GUILD_ID に対象サーバーの ID を設定してください");
  }

  let response;
  try {
    // 同名のコマンドだけを更新する Discord の登録 API を使う。
    response = await request(`${DISCORD_API}/applications/${application}/guilds/${guild}/commands`, {
      method: "POST",
      headers: { Authorization: `Bot ${token}`, "Content-Type": "application/json" },
      body: JSON.stringify(CALENDAR_COMMAND),
      redirect: "error",
      signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
    });
  } catch {
    throw new Error("Discord のコマンド登録 API に接続できませんでした");
  }
  if (![HTTP_OK, HTTP_CREATED].includes(response.status)) {
    // 応答本文を表示せず、登録拒否の HTTP ステータスだけを返す。
    await response.body?.cancel().catch(() => {});
    throw new Error(`Discord がコマンド登録を拒否しました（HTTP ${response.status}）`);
  }
  const result = await response.json().catch(() => null);
  if (result?.name !== CALENDAR_COMMAND.name || typeof result.id !== "string" || !SNOWFLAKE.test(result.id)) {
    throw new Error("Discord のコマンド登録結果を確認できませんでした");
  }
  return result.id;
}

if (process.argv[1] && import.meta.url === pathToFileURL(resolve(process.argv[1])).href) {
  try {
    await registerCalendarCommand();
    console.log("対象サーバーに /calendar を登録しました");
  } catch (error) {
    console.error(error.message);
    process.exitCode = 1;
  }
}
