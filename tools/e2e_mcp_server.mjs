import { spawn } from "node:child_process";
import { createHash } from "node:crypto";
import { appendFile, lstat, mkdir, readFile } from "node:fs/promises";
import { dirname, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { z } from "zod";


export const RUN_ID_PATTERN = /^E2E-\d{8}T\d{6}Z-[0-9a-f]{8}$/;
export const WORKER_NAME = "ie-event-bot-e2e";
export const TOOL_NAMES = [
  "preflight",
  "deploy_e2e",
  "seed_fixture",
  "trigger_sync",
  "trigger_webhook",
  "trigger_webhook_delivery",
  "trigger_webhook_change",
  "trigger_job",
  "read_status",
  "assert_external_state",
  "collect_evidence",
  "cleanup_run",
];

const MODULE_PATH = fileURLToPath(import.meta.url);
const REPO_ROOT = resolve(dirname(MODULE_PATH), "..");
const AUDIT_ROOT = resolve(REPO_ROOT, "test-results");
const AUDIT_DIR = resolve(AUDIT_ROOT, "e2e-mcp");
const CALENDAR_REGISTER_ROUTE = "/admin/e2e/calendar/register";
const CALENDAR_REGISTER_TOOL = "register_calendar";
const CALENDAR_REGISTER_ERRORS = new Set([
  "calendar_registration_application_id_invalid",
  "calendar_registration_guild_id_invalid",
  "calendar_registration_token_invalid",
  "calendar_registration_public_key_invalid",
  "calendar_registration_worker_origin_invalid",
  "calendar_registration_notion_database_unavailable",
  "calendar_registration_discord_metadata_failed",
  "calendar_registration_discord_application_mismatch",
  "calendar_registration_discord_public_key_mismatch",
  "calendar_registration_discord_activity_disabled",
  "calendar_registration_discord_endpoint_origin_mismatch",
  "calendar_registration_discord_endpoint_invalid",
  "calendar_registration_discord_endpoint_repair_failed",
  "calendar_registration_discord_rejected",
  "calendar_registration_discord_timeout",
  "calendar_registration_discord_failed",
  "calendar_registration_response_invalid",
  "e2e_mcp_configuration_invalid",
  "worker_request_failed",
  "worker_response_read_failed",
  "worker_version_mismatch",
]);
const MAX_RESPONSE_BYTES = 65_536;
const WORKER_TIMEOUT_MS = 60_000;
// Workerの全件phase上限90秒に、制御ロック解放と応答時間を加える。
const GOOGLE_SYNC_TIMEOUT_MS = 120_000;
const SCHEDULE_FEATURES_TIMEOUT_MS = 165_000;
const DEPLOY_TIMEOUT_MS = 300_000;
const MAX_DEPLOY_OUTPUT_BYTES = 65_536;
const MAX_DEPLOY_ERROR_CODES = 8;
const DEPLOY_VERIFY_ATTEMPTS = 20;
const DEPLOY_VERIFY_INTERVAL_MS = 3_000;

export const SCHEDULE_FEATURE_PHASES = Object.freeze([
  "prepare", "initial", "requests", "conflict", "reminder", "rollover",
]);
const SYNC_PHASES = Object.freeze([
  "run", "prepare_full", "prepare_notion_query", "prepare_notion_create",
  "prepare_notion_writeback", "prepare_boundary", "prepare_matrix", "prepare_all",
  "prepare_http", "prepare_webhook", "webhook_trigger", "http_advance", "inspect",
  "advance", "resume", ...SCHEDULE_FEATURE_PHASES,
]);

const SERVICE_ROUTES = Object.freeze({
  google: "/admin/e2e/google-crud",
  discord: "/admin/e2e/discord-crud",
  notion: "/admin/e2e/notion-crud",
});
const SCENARIO_ROUTES = Object.freeze({
  discord_google: "/admin/e2e/discord-google-sync",
  discord_notion: "/admin/e2e/discord-notion-sync",
  discord_delta: "/admin/e2e/discord-delta-sync",
  discord_state: "/admin/e2e/discord-state",
  discord_kv: "/admin/e2e/discord-kv",
  discord_batch: "/admin/e2e/discord-batch",
  discord_batch_google: "/admin/e2e/discord-batch-google",
  discord_batch_notification: "/admin/e2e/discord-batch-notification",
  sync_lock: "/admin/e2e/sync-lock",
  sync_faults: "/admin/e2e/sync-faults",
  google_sync: "/admin/e2e/google-sync",
  schedule_features: "/admin/e2e/schedule-features",
  google_discord: "/admin/e2e/google-discord-sync",
  google_notion: "/admin/e2e/google-notion-sync",
  qa_notification: "/admin/e2e/qa-notification",
  reminder: "/admin/e2e/reminder",
  notion_cleanup: "/admin/e2e/notion-cleanup",
  webhook_dispatch: "/admin/e2e/trigger-webhook",
  webhook_delivery: "/admin/e2e/google-webhook-delivery",
  webhook_change: "/admin/e2e/google-webhook-change",
});
const CLEANUP_ROUTES = Object.freeze({
  google: "/admin/e2e/google-crud/cleanup",
  discord: "/admin/e2e/discord-crud/cleanup",
  notion: "/admin/e2e/notion-crud/cleanup",
  discord_google: "/admin/e2e/discord-google-sync/cleanup",
  discord_notion: "/admin/e2e/discord-notion-sync/cleanup",
  discord_delta: "/admin/e2e/discord-delta-sync/cleanup",
  discord_state: "/admin/e2e/discord-state/cleanup",
  discord_kv: "/admin/e2e/discord-kv/cleanup",
  discord_batch: "/admin/e2e/discord-batch/cleanup",
  discord_batch_google: "/admin/e2e/discord-batch-google/cleanup",
  discord_batch_notification: "/admin/e2e/discord-batch-notification/cleanup",
  sync_lock: "/admin/e2e/sync-lock/cleanup",
  sync_faults: "/admin/e2e/sync-faults/cleanup",
  google_sync: "/admin/e2e/google-sync/cleanup",
  schedule_features: "/admin/e2e/schedule-features/cleanup",
  google_discord: "/admin/e2e/google-discord-sync/cleanup",
  google_notion: "/admin/e2e/google-notion-sync/cleanup",
  qa_notification: "/admin/e2e/qa-notification/cleanup",
  reminder: "/admin/e2e/reminder/cleanup",
  notion_cleanup: "/admin/e2e/notion-cleanup/cleanup",
  webhook_dispatch: "/admin/e2e/trigger-webhook/cleanup",
  webhook_delivery: "/admin/e2e/google-webhook-delivery/cleanup",
  webhook_change: "/admin/e2e/google-webhook-change/cleanup",
});
const JOB_ROUTES = Object.freeze({
  cleanup_normal_list_fail: "/admin/e2e/notion-cleanup-normal/list_fail",
  cleanup_normal_fail: "/admin/e2e/notion-cleanup-normal/fail",
  cleanup_normal_kv_prepare: "/admin/e2e/notion-cleanup-normal/kv_prepare",
  cleanup_normal_prepare: "/admin/e2e/notion-cleanup-normal/prepare",
  cleanup_normal_execute: "/admin/e2e/notion-cleanup-normal/execute",
  cleanup_normal_duplicate: "/admin/e2e/notion-cleanup-normal/duplicate",
  cleanup_normal_verify: "/admin/e2e/notion-cleanup-normal/verify",
  reminder_normal_fail: "/admin/e2e/reminder-normal/fail",
  reminder_normal_kv_prepare: "/admin/e2e/reminder-normal/kv_prepare",
  reminder_normal_prepare: "/admin/e2e/reminder-normal/prepare",
  reminder_normal_notify: "/admin/e2e/reminder-normal/notify",
  reminder_normal_duplicate: "/admin/e2e/reminder-normal/duplicate",
  reminder_normal_verify: "/admin/e2e/reminder-normal/verify",
  qa_normal_list_fail_first: "/admin/e2e/qa-normal/list_fail_first",
  qa_normal_list_fail: "/admin/e2e/qa-normal/list_fail",
  qa_normal_fail: "/admin/e2e/qa-normal/fail",
  qa_normal_kv_prepare: "/admin/e2e/qa-normal/kv_prepare",
  qa_normal_prepare: "/admin/e2e/qa-normal/prepare",
  qa_normal_first: "/admin/e2e/qa-normal/first",
  qa_normal_update: "/admin/e2e/qa-normal/update",
  qa_normal_notify: "/admin/e2e/qa-normal/notify",
  qa_normal_duplicate: "/admin/e2e/qa-normal/duplicate",
  qa_normal_verify: "/admin/e2e/qa-normal/verify",

  qa_check: "/admin/e2e/qa-notification",
  reminder: "/admin/e2e/reminder",
  cleanup: "/admin/e2e/notion-cleanup",
  run_all: "/jobs/run-all",
});
const REQUIRED_ENV_KEYS = [
  "notion_token",
  "notion_internal_db",
  "notion_qa_db",
  "google_calendar_id",
  "gcal_webhook_url",
  "gcal_webhook_token",
  "discord_token",
  "discord_guild_id",
  "discord_event_channel",
  "discord_event_role",
  "discord_qa_channel",
  "discord_reminder_channel",
  "discord_reminder_role",
];
const LAST_RESULT_KEYS = [
  "sync_all",
  "sync_discord_notion",
  "job_qa_check",
  "job_reminder",
  "job_cleanup",
  "job_run_all",
  "gcal_watch_ensure",
];

const runIdField = z
  .string()
  .regex(RUN_ID_PATTERN)
  .describe("E2E-<UTC timestamp>-<8 lowercase hex>形式のrun ID");
const serviceField = z.enum(["google", "discord", "notion"]);
const scenarioField = z.enum([
  "discord_google",
  "discord_notion",
  "discord_delta",
  "discord_state",
  "discord_kv",
  "discord_batch",
  "discord_batch_google",
  "discord_batch_notification",
  "sync_lock",
  "sync_faults",
  "google_sync",
  "schedule_features",
  "google_discord",
  "google_notion",
]);
const cleanupTargetField = z.enum([
  "google",
  "discord",
  "notion",
  "discord_google",
  "discord_notion",
  "discord_delta",
  "discord_state",
  "discord_kv",
  "discord_batch",
  "discord_batch_google",
  "discord_batch_notification",
  "sync_lock",
  "sync_faults",
  "google_sync",
  "schedule_features",
  "google_discord",
  "google_notion",
  "qa_notification",
  "reminder",
  "notion_cleanup",
  "webhook_dispatch",
  "webhook_delivery",
  "webhook_change",
]);
const jobField = z.enum(["cleanup_normal_list_fail", "cleanup_normal_fail", "cleanup_normal_kv_prepare", "cleanup_normal_prepare", "cleanup_normal_execute", "cleanup_normal_duplicate", "cleanup_normal_verify", "reminder_normal_fail", "reminder_normal_kv_prepare", "reminder_normal_prepare", "reminder_normal_notify", "reminder_normal_duplicate", "reminder_normal_verify", "qa_normal_list_fail_first", "qa_normal_list_fail", "qa_normal_fail", "qa_normal_kv_prepare", "qa_normal_prepare", "qa_normal_first", "qa_normal_update", "qa_normal_notify", "qa_normal_duplicate", "qa_normal_verify", "qa_check", "reminder", "cleanup", "run_all"]);


function safeErrorCode(value, fallback = "worker_operation_failed") {
  const text = String(value ?? "").trim();
  return /^[a-z0-9_]{1,96}$/.test(text) ? text : fallback;
}


function toolResult(payload, isError = false) {
  return {
    content: [{ type: "text", text: JSON.stringify(payload) }],
    isError,
  };
}


export function loadE2eEnvironment(env = process.env) {
  const issues = [];
  const rawWorkerUrl = String(env.E2E_WORKER_URL ?? "").trim();
  const expectedWorkerUrlSha256 = String(env.E2E_WORKER_URL_SHA256 ?? "")
    .trim()
    .toLowerCase();
  const internalApiToken = String(env.INTERNAL_API_TOKEN ?? "").trim();
  const cloudflareAccountId = String(env.CLOUDFLARE_ACCOUNT_ID ?? "").trim();
  const cloudflareApiToken = String(env.CLOUDFLARE_API_TOKEN ?? "").trim();
  let workerUrl = "";

  if (!rawWorkerUrl) {
    issues.push("missing_e2e_worker_url");
  } else {
    try {
      const parsed = new URL(rawWorkerUrl);
      const labels = parsed.hostname.toLowerCase().split(".");
      const isDedicatedWorker =
        labels.length >= 4 &&
        labels[0] === WORKER_NAME &&
        labels.at(-2) === "workers" &&
        labels.at(-1) === "dev";
      if (
        parsed.protocol !== "https:" ||
        parsed.username ||
        parsed.password ||
        parsed.pathname !== "/" ||
        parsed.search ||
        parsed.hash ||
        !isDedicatedWorker
      ) {
        issues.push("invalid_e2e_worker_url");
      } else {
        workerUrl = parsed.origin;
      }
    } catch {
      issues.push("invalid_e2e_worker_url");
    }
  }

  if (!expectedWorkerUrlSha256) {
    issues.push("missing_e2e_worker_url_sha256");
  } else if (!/^[0-9a-f]{64}$/.test(expectedWorkerUrlSha256)) {
    issues.push("invalid_e2e_worker_url_sha256");
  } else if (
    workerUrl &&
    createHash("sha256").update(workerUrl).digest("hex") !== expectedWorkerUrlSha256
  ) {
    issues.push("e2e_worker_url_fingerprint_mismatch");
  }

  if (!internalApiToken) {
    issues.push("missing_internal_api_token");
  } else if (/[\r\n]/.test(internalApiToken)) {
    issues.push("invalid_internal_api_token");
  }
  if (cloudflareAccountId && !/^[0-9a-fA-F]{32}$/.test(cloudflareAccountId)) {
    issues.push("invalid_cloudflare_account_id");
  }
  if (/\r|\n/.test(cloudflareApiToken)) {
    issues.push("invalid_cloudflare_api_token");
  }

  return {
    ok: issues.length === 0,
    issues,
    workerUrl,
    workerUrlSha256: expectedWorkerUrlSha256,
    internalApiToken,
    cloudflareAccountId,
    cloudflareApiToken,
  };
}


function publicEnvironmentStatus(config) {
  return {
    worker_url_configured: Boolean(config.workerUrl),
    worker_url_fingerprint_configured: Boolean(config.workerUrlSha256),
    internal_api_token_configured: Boolean(config.internalApiToken),
    cloudflare_account_id_configured: Boolean(config.cloudflareAccountId),
    cloudflare_api_token_configured: Boolean(config.cloudflareApiToken),
    configuration_errors: [...config.issues],
  };
}


async function assertSafeAuditPath(path, kind) {
  try {
    const stat = await lstat(path);
    if (stat.isSymbolicLink()) {
      throw new Error("audit_symlink_forbidden");
    }
    if (kind === "directory" && !stat.isDirectory()) {
      throw new Error("audit_directory_invalid");
    }
    if (kind === "file" && !stat.isFile()) {
      throw new Error("audit_file_invalid");
    }
  } catch (error) {
    if (error && error.code === "ENOENT") {
      return false;
    }
    throw error;
  }
  return true;
}


function versionEvidence(value) {
  const digest = (item) => typeof item === "string" && /^[0-9a-f]{64}$/.test(item) ? item : null;
  return {
    version_sha256: digest(value.version_sha256),
    previous_version_sha256: digest(value.previous_version_sha256),
  };
}


function sanitizeExecutionStatus(value) {
  return ["calendar_empty", "calendar_active", "calendar_deleted", "calendar_mixed", "partial", "prepared", "pending", "updated", "drained", "deleted", "retry_pending", "retried", "retry_drained", "already_completed", ...SCHEDULE_FEATURE_PHASES, "cleanup"].includes(value) ? value : null;
}


const TRANSPORT_CODES = new Set([
  "ECONNRESET", "ECONNREFUSED", "EPIPE", "ETIMEDOUT", "ENOTFOUND", "EAI_AGAIN",
  "UND_ERR_SOCKET", "UND_ERR_CONNECT_TIMEOUT", "UND_ERR_HEADERS_TIMEOUT", "UND_ERR_BODY_TIMEOUT",
  "CERT_HAS_EXPIRED", "ERR_TLS_CERT_ALTNAME_INVALID", "DEPTH_ZERO_SELF_SIGNED_CERT",
]);

function transportDiagnosticEvidence(entry) {
  const value = entry.transport_diagnostic;
  if (!["worker_request_failed", "worker_response_read_failed"].includes(entry.error) ||
      !value || !["fetch", "body"].includes(value.phase)) {
    return {};
  }
  return { transport_diagnostic: {
    phase: value.phase,
    name: ["Error", "TypeError", "TimeoutError", "AbortError"].includes(value.name) ? value.name : "other",
    code: TRANSPORT_CODES.has(value.code) ? value.code : "other",
  } };
}

function transportFailure(error, phase) {
  return transportDiagnosticEvidence({
    error: phase === "fetch" ? "worker_request_failed" : "worker_response_read_failed",
    transport_diagnostic: { phase, name: error?.name,
      code: TRANSPORT_CODES.has(error?.code) ? error.code : error?.cause?.code },
  });
}

function releaseDiagnosticEvidence(entry) {
  const value = entry.release_diagnostic;
  if (entry.error !== "google_sync_release_failed" || !value || typeof value !== "object"
      || !["release_rpc", "status_rpc", "release_response", "status_response", "lock_response", "owner_check"].includes(value.step)) {
    return {};
  }
  return { release_diagnostic: {
    step: value.step,
    exception: ["none", "timeout", "type_error", "runtime_error", "js_exception", "other"].includes(value.exception)
      ? value.exception : "other",
    release_ok: typeof value.release_ok === "boolean" ? value.release_ok : null,
    status_ok: typeof value.status_ok === "boolean" ? value.status_ok : null,
    owner_matches: typeof value.owner_matches === "boolean" ? value.owner_matches : null,
    ...(Object.hasOwn(value, "cause") ? {
      cause: ["connection_limit", "object_reset", "subrequest_limit", "storage_timeout", "overloaded",
        "cpu_limit", "memory_limit", "python_proxy", "io_context", "request_cancelled", "disconnected",
        "internal_error", "data_clone"].includes(value.cause) ? value.cause : "unknown",
      fresh_status_ok: typeof value.fresh_status_ok === "boolean" ? value.fresh_status_ok : null,
      fresh_owner_matches: typeof value.fresh_owner_matches === "boolean" ? value.fresh_owner_matches : null,
    } : {}),
  } };
}


const DEPLOY_CATEGORIES = Object.freeze({
  network: /fetch failed|ECONNRESET|ECONNREFUSED|ENOTFOUND|EAI_AGAIN|ETIMEDOUT|network.*(?:error|fail)|connection.*(?:reset|refused|timed out)/i,
  auth: /authentication|unauthorized|forbidden|invalid (?:api )?token|authorization (?:error|failed)/i,
  cpu: /exceededCpu|CPU.*(?:limit|exceed)|startup.*CPU/i,
  python_build: /(?:python|pyodide).*(?:build|error|fail)|(?:build|compil\w*).*(?:python|pyodide)/i,
  compatibility: /compatibility[ _-]*(?:date|flag)|python_workers.*(?:required|enabled|flag)/i,
  package: /npm (?:ERR|error)|package.*(?:not found|fail|error)|ModuleNotFoundError|could not resolve|no matching distribution/i,
  config: /invalid.*(?:wrangler|configuration|config)|(?:configuration|config).*(?:invalid|error)|binding.*(?:missing|invalid)/i,
});

function deploymentDiagnosticEvidence(entry) {
  const value = entry.deployment_diagnostic;
  if ((entry.tool && entry.tool !== "deploy_e2e") ||
      (entry.ok !== true && !["wrangler_deploy_failed", "wrangler_deploy_timeout", "wrangler_deploy_start_failed",
        "worker_version_propagation_timeout"].includes(entry.error)) ||
      !value || typeof value !== "object" || Array.isArray(value)) {
    return {};
  }
  const codes = Array.isArray(value.cloudflare_error_codes) ? value.cloudflare_error_codes : [];
  const categories = Array.isArray(value.categories) ? value.categories : [];
  const allowed = [...Object.keys(DEPLOY_CATEGORIES), "unknown"];
  const selected = [...new Set(categories.filter(category => allowed.includes(category)))];
  const diagnostic = entry.ok === true ? {} : {
    cloudflare_error_codes: [...new Set(codes.filter(code => Number.isInteger(code) && code >= 1000 && code <= 999999))]
      .slice(0, MAX_DEPLOY_ERROR_CODES),
    categories: selected.length ? selected : ["unknown"],
  };
  const hash = item => typeof item === "string" && /^[a-f0-9]{64}$/.test(item) ? item : null;
  const httpStatus = item => Number.isInteger(item) && item >= 100 && item <= 599 ? item : null;
  const errorCodes = items => [...new Set((Array.isArray(items) ? items : [])
    .filter(code => Number.isInteger(code) && code >= 1000 && code <= 999999))].slice(0, MAX_DEPLOY_ERROR_CODES);
  if (value.cli && typeof value.cli === "object" && !Array.isArray(value.cli)) {
    diagnostic.cli = {
      worker_url_sha256: hash(value.cli.worker_url_sha256),
      url_matches_expected: typeof value.cli.url_matches_expected === "boolean" ? value.cli.url_matches_expected : null,
      version_id_sha256: hash(value.cli.version_id_sha256),
      cancelled: value.cli.cancelled === true,
    };
  }
  if (entry.ok !== true && value.control_plane && typeof value.control_plane === "object") {
    const cp = value.control_plane;
    diagnostic.control_plane = {
      deployments_status: httpStatus(cp.deployments_status),
      cloudflare_error_codes: errorCodes(cp.cloudflare_error_codes),
      active_versions: (Array.isArray(cp.active_versions) ? cp.active_versions : []).slice(0, 2).map(item => ({
        http_status: httpStatus(item?.http_status),
        version_id_sha256: hash(item?.version_id_sha256),
        expected_tag_match: typeof item?.expected_tag_match === "boolean" ? item.expected_tag_match : null,
        traffic_percent: typeof item?.traffic_percent === "number" && Number.isFinite(item.traffic_percent)
          && item.traffic_percent > 0 && item.traffic_percent <= 100 ? item.traffic_percent : null,
      })),
      complete: cp.complete === true,
    };
  }
  return Object.keys(diagnostic).length ? { deployment_diagnostic: {
    ...diagnostic, output_truncated: value.output_truncated === true,
  } } : {};
}

function deploymentOutputDiagnostic(text, config, truncated, ok = false) {
  // 資格情報やHTTP headerは分類前にも除く。生出力はメモリ外へ渡さない。
  for (const value of [config.cloudflareApiToken, config.cloudflareAccountId, config.internalApiToken]) {
    if (typeof value === "string" && value) {
      text = text.split(value).join("");
    }
  }
  text = text.replace(/\u001b\[[0-9;]*m/g, "")
    .replace(/^\s*(?:authorization|proxy-authorization|cookie|set-cookie)\s*[:=].*$/gim, "");
  // Wranglerが表示するCloudflare APIの[code: N]形式だけを採用する。
  const codes = [...text.matchAll(/\[code:\s*(\d{4,6})\]/gi)].map(match => Number(match[1]));
  const categories = Object.entries(DEPLOY_CATEGORIES).filter(([, pattern]) => pattern.test(text)).map(([key]) => key);
  const urls = [...new Set([...text.matchAll(/^\s*(https:\/\/ie-event-bot-e2e\.[a-z0-9-]+\.workers\.dev)\/?\s*$/gim)]
    .map(match => new URL(match[1]).origin))];
  const version = text.match(/Current Version ID:\s*([a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})\b/i)?.[1];
  const cancelled = /Aborting deploy|(?:deployment|deploy)\s+(?:was\s+)?cancel(?:led|ed)|Operation cancelled/i.test(text);
  const digest = item => createHash("sha256").update(item).digest("hex");
  return deploymentDiagnosticEvidence({ ok, error: ok ? null : "wrangler_deploy_failed", deployment_diagnostic: {
    cloudflare_error_codes: codes, categories, output_truncated: truncated,
    ...(urls.length || version || cancelled ? { cli: {
      worker_url_sha256: urls.length === 1 ? digest(urls[0]) : null,
      url_matches_expected: urls.length === 1 ? urls[0] === config.workerUrl : null,
      version_id_sha256: version ? digest(version.toLowerCase()) : null,
      cancelled,
    } } : {}),
  } });
}


export async function appendAuditEntry(entry) {
  if (!RUN_ID_PATTERN.test(String(entry.run_id ?? ""))) {
    throw new Error("audit_run_id_invalid");
  }
  await mkdir(AUDIT_ROOT, { recursive: true, mode: 0o700 });
  await assertSafeAuditPath(AUDIT_ROOT, "directory");
  await mkdir(AUDIT_DIR, { recursive: true, mode: 0o700 });
  await assertSafeAuditPath(AUDIT_DIR, "directory");
  const auditPath = resolve(AUDIT_DIR, `${entry.run_id}.jsonl`);
  const existing = await assertSafeAuditPath(auditPath, "file");
  const safeEntry = {
    timestamp: new Date().toISOString(),
    run_id: entry.run_id,
    tool: entry.tool,
    target: entry.target,
    sync_phase: SYNC_PHASES.includes(entry.sync_phase) ? entry.sync_phase : null,
    phase: entry.phase,
    ok: Boolean(entry.ok),
    status: Number.isInteger(entry.status) ? entry.status : null,
    execution_status: sanitizeExecutionStatus(entry.execution_status),
    response_discarded: entry.response_discarded === true,
    ...versionEvidence(entry),
    ...releaseDiagnosticEvidence(entry),
    ...transportDiagnosticEvidence(entry),
    ...deploymentDiagnosticEvidence(entry),
    error: entry.error ? safeErrorCode(entry.error, "operation_failed") : null,
  };
  const options = {
    encoding: "utf8",
    flag: "a",
  };
  if (!existing) {
    options.mode = 0o600;
  }
  await appendFile(auditPath, `${JSON.stringify(safeEntry)}\n`, options);
}


export async function readAuditEntries(runId) {
  if (!RUN_ID_PATTERN.test(String(runId ?? ""))) {
    throw new Error("audit_run_id_invalid");
  }
  if (!(await assertSafeAuditPath(AUDIT_ROOT, "directory"))) {
    return [];
  }
  if (!(await assertSafeAuditPath(AUDIT_DIR, "directory"))) {
    return [];
  }
  const auditPath = resolve(AUDIT_DIR, `${runId}.jsonl`);
  if (!(await assertSafeAuditPath(auditPath, "file"))) {
    return [];
  }
  const text = await readFile(auditPath, "utf8");
  const entries = [];
  for (const line of text.split("\n")) {
    if (!line) {
      continue;
    }
    try {
      const entry = JSON.parse(line);
      if (
        entry &&
        entry.run_id === runId &&
        (TOOL_NAMES.includes(entry.tool) || entry.tool === CALENDAR_REGISTER_TOOL) &&
        /^(?:start|finish)$/.test(String(entry.phase ?? "")) &&
        /^[a-z0-9_-]{1,64}$/.test(String(entry.target ?? ""))
      ) {
        entries.push({
          timestamp: /^\d{4}-\d{2}-\d{2}T/.test(String(entry.timestamp ?? ""))
            ? String(entry.timestamp)
            : null,
          run_id: runId,
          tool: entry.tool,
          target: entry.target,
          sync_phase: SYNC_PHASES.includes(entry.sync_phase) ? entry.sync_phase : null,
          phase: entry.phase,
          ok: entry.ok === true,
          status: Number.isInteger(entry.status) ? entry.status : null,
          execution_status: sanitizeExecutionStatus(entry.execution_status),
          response_discarded: entry.response_discarded === true,
          ...versionEvidence(entry),
          ...releaseDiagnosticEvidence(entry),
          ...transportDiagnosticEvidence(entry),
          ...deploymentDiagnosticEvidence(entry),
          error: entry.error ? safeErrorCode(entry.error, "operation_failed") : null,
        });
      }
    } catch {
      continue;
    }
  }
  return entries.slice(-200);
}


export function deploymentEnvironment(env = process.env) {
  const allowedKeys = [
    "HOME",
    "LOGNAME",
    "PATH",
    "SHELL",
    "TERM",
    "USER",
    "XDG_CACHE_HOME",
    "XDG_CONFIG_HOME",
  ];
  const result = {};
  for (const key of allowedKeys) {
    if (typeof env[key] === "string" && env[key]) {
      result[key] = env[key];
    }
  }
  return result;
}


async function workerRequest(config, route, method, runId, fetchImpl, versionSha256 = null, responseMode = "read") {
  if (!config.ok) {
    return {
      ok: false,
      status: 0,
      error: "e2e_mcp_configuration_invalid",
      payload: {},
    };
  }
  const headers = {
    Authorization: `Bearer ${config.internalApiToken}`,
    Accept: "application/json",
    "Cache-Control": "no-cache, no-store",
  };
  if (runId) {
    headers["X-E2E-Run-ID"] = runId;
  }
  const scheduleFeatures = route.startsWith(`${SCENARIO_ROUTES.schedule_features}/`);
  if (method === "POST" && (scheduleFeatures || route === CALENDAR_REGISTER_ROUTE || route === "/sync/all" || route.startsWith("/admin/e2e/qa-normal/") || route.startsWith("/admin/e2e/reminder-normal/") || route.startsWith("/admin/e2e/notion-cleanup-normal/") || [SCENARIO_ROUTES.discord_delta, SCENARIO_ROUTES.discord_state, SCENARIO_ROUTES.discord_kv, SCENARIO_ROUTES.discord_batch, SCENARIO_ROUTES.discord_batch_google, SCENARIO_ROUTES.discord_batch_notification, SCENARIO_ROUTES.sync_lock, SCENARIO_ROUTES.sync_faults, SCENARIO_ROUTES.google_sync].some((prefix) => route.startsWith(prefix))) &&
      !route.endsWith("/cleanup")) {
    headers["X-E2E-Version-Tag"] = runId;
    if (versionSha256) {
      headers["X-E2E-Version-ID-SHA256"] = versionSha256;
    }
  }

  let response;
  try {
    response = await fetchImpl(`${config.workerUrl}${route}`, {
      method,
      headers,
      redirect: "error",
      signal: AbortSignal.timeout(
        scheduleFeatures ? SCHEDULE_FEATURES_TIMEOUT_MS
          : method === "POST" &&
            (route === "/sync/all" || ["", "/full", "/notion-query", "/notion-create", "/notion-writeback", "/boundary", "/matrix", "/all", "/http", "/watch", "/watch/trigger", "/advance", "/verify", "/cleanup"].some(suffix => route === `${SCENARIO_ROUTES.google_sync}${suffix}`))
            ? GOOGLE_SYNC_TIMEOUT_MS : WORKER_TIMEOUT_MS,
      ),
    });
  } catch (error) {
    return { ok: false, status: 0, error: "worker_request_failed", payload: {},
      ...transportFailure(error, "fetch") };
  }

  if (responseMode === "discard_after_headers" && response.status === 200) {
    try {
      if (!response.body) {
        throw new Error("response_body_missing");
      }
      await response.body.cancel();
    } catch {
      return { ok: false, status: 200, error: "worker_response_discard_failed", payload: {} };
    }
    return { ok: false, status: 200, error: "worker_response_discarded", response_discarded: true, payload: {} };
  }

  let text = "";
  try {
    text = await response.text();
  } catch (error) {
    return {
      ok: false,
      status: Number(response.status) || 0,
      error: "worker_response_read_failed",
      payload: {},
      ...transportFailure(error, "body"),
    };
  }
  if (Buffer.byteLength(text, "utf8") > MAX_RESPONSE_BYTES) {
    return {
      ok: false,
      status: Number(response.status) || 0,
      error: "worker_response_too_large",
      payload: {},
    };
  }

  let payload = {};
  if (text) {
    try {
      const parsed = JSON.parse(text);
      payload = parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : {};
    } catch {
      payload = {};
    }
  }
  const status = Number(response.status) || 0;
  return {
    ok: status >= 200 && status < 300,
    status,
    error: safeErrorCode(payload.error, status ? `worker_http_${status}` : "worker_request_failed"),
    payload,
  };
}


function sanitizeStages(value) {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return {};
  }
  const stages = {};
  for (const [key, status] of Object.entries(value)) {
    if (/^[a-z0-9_]{1,64}$/.test(key) && Number.isInteger(status)) {
      stages[key] = status;
    }
  }
  return stages;
}


function sanitizeFingerprints(value) {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return {};
  }
  const fingerprints = {};
  for (const [key, fingerprint] of Object.entries(value)) {
    const normalized = String(fingerprint ?? "").toLowerCase();
    if (
      /^[a-z][a-z0-9_]{0,62}_sha256$/.test(key) &&
      /^[0-9a-f]{64}$/.test(normalized)
    ) {
      fingerprints[key] = normalized;
    }
  }
  return fingerprints;
}


function sanitizeTimestamp(value) {
  const text = String(value ?? "");
  return /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$/.test(text)
    ? text
    : null;
}


function sanitizeOperation(response, runId) {
  const payload = response.payload;
  const cleanup = payload.cleanup && typeof payload.cleanup === "object" ? payload.cleanup : {};
  const executionStatus = /^[a-z_]{1,64}$/.test(String(payload.status ?? ""))
    ? String(payload.status)
    : null;
  const skipped = executionStatus === "cooldown_skip" || executionStatus === "in_progress_skip";
  const ok = response.ok && payload.ok !== false && !skipped;
  return {
    ok,
    status: response.status,
    execution_status: executionStatus,
    response_discarded: response.response_discarded === true,
    run_id: runId,
    dirty: response.response_discarded === true ? null : Boolean(payload.dirty),
    ...releaseDiagnosticEvidence(payload),
    ...transportDiagnosticEvidence(response),
    stages: sanitizeStages(payload.stages),
    cleanup: {
      ok: cleanup.ok === true,
      attempts: Number.isInteger(cleanup.attempts) ? cleanup.attempts : null,
    },
    error: ok
      ? null
      : skipped
        ? `worker_${executionStatus}`
        : safeErrorCode(payload.error, response.error),
  };
}


function validateScheduleFeatureOperation(response, result, runId, phase, dirty) {
  if (response.status !== 200 || response.payload.ok !== true ||
      response.payload.run_id !== runId || response.payload.stage !== phase ||
      response.payload.dirty !== dirty) {
    return { ...result, ok: false, error: "schedule_features_phase_mismatch" };
  }
  return { ...result, execution_status: phase };
}


export function isGoogleSyncRecoveryStage(owner) {
  return ["working", "ready", "cleanup"].includes(owner?.stage) ||
    (owner?.stage === "verified" && owner.stages?.watch_shared_step_0 === 200 &&
      owner.stages?.watch_shared_step_3 !== 200);
}


export function isScheduleFeaturesRecoveryStage(owner) {
  return ["preparing", ...SCHEDULE_FEATURE_PHASES.slice(0, -1)].includes(owner?.stage);
}


function sanitizeManifest(value) {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return { present: false, dirty: false, run_id: null };
  }
  const runId = String(value.run_id ?? "");
  return {
    present: Boolean(value.present),
    dirty: Boolean(value.dirty),
    run_id: RUN_ID_PATTERN.test(runId) ? runId : null,
    outcome: /^[a-z_]{1,40}$/.test(String(value.outcome ?? ""))
      ? String(value.outcome)
      : null,
    stage: /^[a-z_]{1,40}$/.test(String(value.stage ?? ""))
      ? String(value.stage)
      : null,
    cleanup_attempts: Number.isInteger(value.cleanup_attempts)
      ? value.cleanup_attempts
      : null,
    stages: sanitizeStages(value.stages),
    resource_fingerprints: sanitizeFingerprints(value.resource_fingerprints),
  };
}


function sanitizeStatus(response) {
  const payload = response.payload;
  const requiredEnvs = {};
  const rawRequiredEnvs =
    payload.required_envs && typeof payload.required_envs === "object"
      ? payload.required_envs
      : {};
  for (const key of REQUIRED_ENV_KEYS) {
    requiredEnvs[key] = Boolean(rawRequiredEnvs[key]);
  }

  const lastResults = {};
  const rawLastResults =
    payload.last_results && typeof payload.last_results === "object"
      ? payload.last_results
      : {};
  for (const key of LAST_RESULT_KEYS) {
    const value = rawLastResults[key];
    lastResults[key] = {
      present: value !== null && value !== undefined,
      ok: value && typeof value === "object" ? value.ok === true : null,
    };
  }

  const rawServices =
    payload.services && typeof payload.services === "object" ? payload.services : {};
  const services = {};
  for (const service of Object.keys(SERVICE_ROUTES)) {
    services[service] = sanitizeManifest(rawServices[service]);
  }
  const rawScenarios =
    payload.scenarios && typeof payload.scenarios === "object" ? payload.scenarios : {};
  const scenarios = {};
  for (const scenario of Object.keys(SCENARIO_ROUTES)) {
    scenarios[scenario] = sanitizeManifest(rawScenarios[scenario]);
  }

  const googleAuth =
    payload.google_auth && typeof payload.google_auth === "object" ? payload.google_auth : {};
  const googleCache =
    googleAuth.cache && typeof googleAuth.cache === "object" ? googleAuth.cache : {};
  const syncLock =
    payload.sync_lock && typeof payload.sync_lock === "object" ? payload.sync_lock : {};
  const rawRoutes =
    payload.routes_enabled && typeof payload.routes_enabled === "object"
      ? payload.routes_enabled
      : {};
  const rawScenarioRoutes =
    payload.scenario_routes_enabled && typeof payload.scenario_routes_enabled === "object"
      ? payload.scenario_routes_enabled
      : {};
  const rawWorkerVersion =
    payload.worker_version && typeof payload.worker_version === "object"
      ? payload.worker_version
      : {};
  const rawWatch = payload.watch && typeof payload.watch === "object" ? payload.watch : {};
  const rawLegacy =
    payload.legacy_manifests && typeof payload.legacy_manifests === "object"
      ? payload.legacy_manifests
      : {};

  return {
    ok: response.ok && payload.ok !== false,
    status: response.status,
    mode: /^[a-z0-9_]{1,32}$/.test(String(payload.mode ?? ""))
      ? String(payload.mode)
      : null,
    kv_enabled: Boolean(payload.kv_enabled ?? payload.kv_state_enabled),
    e2e_manifest_enabled: Boolean(payload.e2e_manifest_enabled),
    orchestrated_writes_enabled:
      typeof payload.orchestrated_writes_enabled === "boolean"
        ? payload.orchestrated_writes_enabled
        : null,
    legacy_manifest_check_complete: payload.legacy_manifest_check_complete === true,
    legacy_manifests: Object.fromEntries(
      Object.keys(SERVICE_ROUTES).map((service) => {
        const value =
          rawLegacy[service] && typeof rawLegacy[service] === "object"
            ? rawLegacy[service]
            : {};
        return [
          service,
          {
            present: value.present === true,
            dirty: value.dirty === true,
          },
        ];
      }),
    ),
    routes_enabled: Object.fromEntries(
      Object.keys(SERVICE_ROUTES).map((service) => [service, rawRoutes[service] === true]),
    ),
    scenario_routes_enabled: Object.fromEntries(
      Object.keys(SCENARIO_ROUTES).map((scenario) => [
        scenario,
        rawScenarioRoutes[scenario] === true,
      ]),
    ),
    required_envs: requiredEnvs,
    google_auth: {
      direct_env: Boolean(googleAuth.direct_env),
      broker_configured: Boolean(googleAuth.broker_configured),
      service_account_json_configured: Boolean(googleAuth.service_account_json_configured),
      cache_present: Boolean(googleCache.present),
      cache_valid: Boolean(googleCache.valid),
    },
    worker_version: {
      present: rawWorkerVersion.present === true,
      id_sha256: /^[0-9a-f]{64}$/.test(String(rawWorkerVersion.id_sha256 ?? ""))
        ? String(rawWorkerVersion.id_sha256)
        : null,
      tag: RUN_ID_PATTERN.test(String(rawWorkerVersion.tag ?? ""))
        ? String(rawWorkerVersion.tag)
        : null,
      timestamp: sanitizeTimestamp(rawWorkerVersion.timestamp),
    },
    watch: {
      present: rawWatch.present === true,
      ...sanitizeFingerprints(rawWatch),
    },
    last_results: lastResults,
    sync_lock: {
      enabled: Boolean(syncLock.enabled),
      ok: syncLock.ok === true,
      status: Number.isInteger(syncLock.status) ? syncLock.status : null,
    },
    services,
    scenarios,
    error: response.ok ? null : response.error,
  };
}


function preflightFailureCode(config, health, status, checks) {
  if (!config.ok) {
    return "e2e_mcp_configuration_invalid";
  }
  if (!health.ok) {
    return safeErrorCode(health.error, "worker_health_unavailable");
  }
  if (!status.ok) {
    return safeErrorCode(status.error, "worker_status_unavailable");
  }
  const failedCheck = Object.entries(checks)
    .find(([, ready]) => ready !== true)?.[0];
  return failedCheck ? `preflight_${failedCheck}_failed` : "preflight_failed";
}


export async function deployDedicatedWorker(config, versionTag, spawnImpl = spawn, options = {}) {
  if (!config.cloudflareAccountId) {
    return { ok: false, status: null, error: "missing_cloudflare_account_id" };
  }
  if (!config.cloudflareApiToken) {
    return { ok: false, status: null, error: "missing_cloudflare_api_token" };
  }
  if (!RUN_ID_PATTERN.test(String(versionTag ?? ""))) {
    return { ok: false, status: null, error: "invalid_worker_version_tag" };
  }
  const wranglerConfig = await readFile(
    resolve(REPO_ROOT, "workers", "wrangler.e2e.jsonc"),
    "utf8",
  );
  if (!new RegExp(`"name"\\s*:\\s*"${WORKER_NAME}"`).test(wranglerConfig)) {
    return { ok: false, status: null, error: "e2e_worker_name_not_fixed" };
  }

  return await new Promise((resolveResult) => {
    const child = spawnImpl(
      "npm",
      [
        "run",
        "wrangler",
        "--",
        "deploy",
        "--config",
        "workers/wrangler.e2e.jsonc",
        ...(options.keepVars ? ["--keep-vars"] : []),
        "--tag",
        versionTag,
      ],
      {
        cwd: REPO_ROOT,
        env: {
          ...deploymentEnvironment(),
          CLOUDFLARE_ACCOUNT_ID: config.cloudflareAccountId,
          CLOUDFLARE_API_TOKEN: config.cloudflareApiToken,
          WRANGLER_WRITE_LOGS: "false",
          WRANGLER_SEND_METRICS: "false",
        },
        shell: false,
        stdio: ["ignore", "pipe", "pipe"],
      },
    );
    let settled = false;
    const output = { stdout: Buffer.alloc(0), stderr: Buffer.alloc(0) };
    let truncated = false;
    const capture = (stream, chunk) => {
      if (settled || (!Buffer.isBuffer(chunk) && typeof chunk !== "string")) {
        return;
      }
      const bytes = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk, "utf8");
      truncated ||= output[stream].length + bytes.length > MAX_DEPLOY_OUTPUT_BYTES;
      const suffix = bytes.subarray(Math.max(0, bytes.length - MAX_DEPLOY_OUTPUT_BYTES));
      const keep = MAX_DEPLOY_OUTPUT_BYTES - suffix.length;
      // concatで上限以下だけをコピーし、大きいchunkのbacking bufferを保持しない。
      output[stream] = Buffer.concat([
        keep ? output[stream].subarray(Math.max(0, output[stream].length - keep)) : Buffer.alloc(0), suffix,
      ]);
    };
    child.stdout?.on("data", chunk => capture("stdout", chunk));
    child.stderr?.on("data", chunk => capture("stderr", chunk));
    const diagnostic = (ok = false) => deploymentOutputDiagnostic(
      `${output.stdout.toString("utf8")}\n${output.stderr.toString("utf8")}`, config, truncated, ok,
    );
    const finish = (result) => {
      if (!settled) {
        settled = true;
        clearTimeout(timeout);
        output.stdout = output.stderr = Buffer.alloc(0);
        resolveResult(result);
      }
    };
    const timeout = setTimeout(() => {
      child.kill("SIGTERM");
      finish({ ok: false, status: null, error: "wrangler_deploy_timeout", ...diagnostic() });
    }, DEPLOY_TIMEOUT_MS);
    child.once("error", () => {
      finish({ ok: false, status: null, error: "wrangler_deploy_start_failed", ...diagnostic() });
    });
    child.once("close", (code) => {
      finish({
        ok: code === 0,
        status: Number.isInteger(code) ? code : null,
        error: code === 0 ? null : "wrangler_deploy_failed",
        ...diagnostic(code === 0),
      });
    });
  });
}


async function controlPlaneDeploymentDiagnostic(config, runId, fetchImpl) {
  const result = { deployments_status: null, cloudflare_error_codes: [], active_versions: [], complete: false };
  if (!/^[a-f0-9]{32}$/i.test(config.cloudflareAccountId ?? "") || !config.cloudflareApiToken) {
    return result;
  }
  const base = `https://api.cloudflare.com/client/v4/accounts/${config.cloudflareAccountId}/workers/scripts/${WORKER_NAME}`;
  const uuid = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i;
  const get = async path => {
    let status = null;
    try {
      const response = await fetchImpl(`${base}/${path}`, { method: "GET", redirect: "error",
        headers: { Authorization: `Bearer ${config.cloudflareApiToken}` }, signal: AbortSignal.timeout(10_000) });
      status = Number.isInteger(response.status) && response.status >= 100 && response.status <= 599 ? response.status : null;
      const text = await response.text();
      if (Buffer.byteLength(text, "utf8") > MAX_RESPONSE_BYTES) {
        return { status, data: null };
      }
      const data = JSON.parse(text);
      const codes = Array.isArray(data?.errors) ? data.errors.map(item => item?.code) : [];
      result.cloudflare_error_codes = [...new Set([...result.cloudflare_error_codes, ...codes])]
        .filter(code => Number.isInteger(code) && code >= 1000 && code <= 999999).slice(0, MAX_DEPLOY_ERROR_CODES);
      return { status, data: status >= 200 && status < 300 && data?.success === true ? data.result : null };
    } catch {
      return { status, data: null };
    }
  };
  const deployments = await get("deployments?per_page=1");
  result.deployments_status = deployments.status;
  const versions = deployments.data?.deployments?.[0]?.versions;
  if (!Array.isArray(versions) || !versions.length || versions.length > 2 ||
      versions.some(item => !uuid.test(item?.version_id ?? "") || typeof item.percentage !== "number" ||
        !Number.isFinite(item.percentage) || item.percentage < 0 || item.percentage > 100) ||
      versions.reduce((sum, item) => sum + item.percentage, 0) !== 100) {
    return result;
  }
  let complete = true;
  for (const item of versions.filter(value => value.percentage > 0)) {
    const version = await get(`versions/${item.version_id}`);
    const valid = typeof version.data?.id === "string" && version.data.id.toLowerCase() === item.version_id.toLowerCase();
    complete &&= valid;
    result.active_versions.push({ http_status: version.status,
      version_id_sha256: createHash("sha256").update(item.version_id.toLowerCase()).digest("hex"),
      expected_tag_match: valid ? version.data.annotations?.["workers/tag"] === runId : null,
      traffic_percent: item.percentage });
  }
  result.complete = complete;
  return result;
}


async function waitForDeployedWorker(
  config,
  runId,
  fetchImpl,
  delayImpl,
  previousVersion = null,
) {
  for (let attempt = 1; attempt <= DEPLOY_VERIFY_ATTEMPTS; attempt += 1) {
    const response = await workerRequest(
      config,
      "/admin/e2e/status",
      "GET",
      runId,
      fetchImpl,
    );
    const status = sanitizeStatus(response);
    if (status.ok && status.worker_version.present && status.worker_version.id_sha256 &&
        status.worker_version.tag === runId && status.worker_version.id_sha256 !== previousVersion) {
      return { ok: true, attempts: attempt, version_sha256: status.worker_version.id_sha256 };
    }
    if (attempt < DEPLOY_VERIFY_ATTEMPTS) {
      await delayImpl(DEPLOY_VERIFY_INTERVAL_MS);
    }
  }
  return { ok: false, attempts: DEPLOY_VERIFY_ATTEMPTS };
}


async function runRepositoryCommand(args, spawnImpl = spawn) {
  return await new Promise((resolveResult) => {
    const child = spawnImpl("git", args, {
      cwd: REPO_ROOT,
      env: deploymentEnvironment(),
      shell: false,
      stdio: ["ignore", "pipe", "ignore"],
    });
    let stdout = "";
    let settled = false;
    const finish = (result) => {
      if (!settled) {
        settled = true;
        clearTimeout(timeout);
        resolveResult(result);
      }
    };
    const timeout = setTimeout(() => {
      child.kill("SIGTERM");
      finish({ ok: false, stdout: "" });
    }, 5_000);
    child.stdout?.on("data", (chunk) => {
      stdout += String(chunk);
      if (Buffer.byteLength(stdout, "utf8") > 1_048_576) {
        child.kill("SIGTERM");
        finish({ ok: false, stdout: "" });
      }
    });
    child.once("error", () => finish({ ok: false, stdout: "" }));
    child.once("close", (code) => {
      finish({ ok: code === 0, stdout: code === 0 ? stdout : "" });
    });
  });
}


export async function readRepositoryMetadata(spawnImpl = spawn) {
  const revision = await runRepositoryCommand(["rev-parse", "--verify", "HEAD"], spawnImpl);
  const status = await runRepositoryCommand(
    ["status", "--porcelain=v1", "--untracked-files=normal"],
    spawnImpl,
  );
  const gitSha = String(revision.stdout ?? "").trim().toLowerCase();
  if (!revision.ok || !status.ok || !/^[0-9a-f]{40,64}$/.test(gitSha)) {
    return { git_sha: null, dirty: null };
  }
  return { git_sha: gitSha, dirty: Boolean(String(status.stdout ?? "").trim()) };
}


function operationRoute(tool, target, syncPhase = "run") {
  if (tool === CALENDAR_REGISTER_TOOL && target === "calendar") {
    return CALENDAR_REGISTER_ROUTE;
  }
  if (tool === "seed_fixture") {
    return SERVICE_ROUTES[target] ?? null;
  }
  if (tool === "cleanup_run") {
    return CLEANUP_ROUTES[target] ?? null;
  }
  if (tool === "trigger_sync") {
    if (target === "schedule_features") {
      return SCHEDULE_FEATURE_PHASES.includes(syncPhase) ? `${SCENARIO_ROUTES.schedule_features}/${syncPhase}` : null;
    }
    if (target === "google_sync" && syncPhase === "inspect") {
      return `${SCENARIO_ROUTES.google_sync}/inspect`;
    }
    if (target === "google_sync" && syncPhase === "http_advance") {
      return "/sync/all";
    }
    if (target === "google_sync" && syncPhase === "prepare_webhook") {
      return `${SCENARIO_ROUTES.google_sync}/watch`;
    }
    if (target === "google_sync" && syncPhase === "webhook_trigger") {
      return `${SCENARIO_ROUTES.google_sync}/watch/trigger`;
    }
    if (target === "google_sync" && syncPhase === "prepare_http") {
      return `${SCENARIO_ROUTES.google_sync}/http`;
    }
    if (target === "google_sync" && syncPhase === "prepare_all") {
      return `${SCENARIO_ROUTES.google_sync}/all`;
    }
    if (target === "google_sync" && syncPhase === "prepare_boundary") {
      return `${SCENARIO_ROUTES.google_sync}/boundary`;
    }
    if (target === "google_sync" && syncPhase === "prepare_matrix") {
      return `${SCENARIO_ROUTES.google_sync}/matrix`;
    }
    if (target === "google_sync" && syncPhase === "prepare_notion_writeback") {
      return `${SCENARIO_ROUTES.google_sync}/notion-writeback`;
    }
    if (target === "google_sync" && syncPhase === "prepare_notion_create") {
      return `${SCENARIO_ROUTES.google_sync}/notion-create`;
    }
    if (target === "google_sync" && syncPhase === "prepare_notion_query") {
      return `${SCENARIO_ROUTES.google_sync}/notion-query`;
    }
    if (target === "google_sync" && syncPhase === "prepare_full") {
      return `${SCENARIO_ROUTES.google_sync}/full`;
    }
    if (["google_sync", "sync_faults", "sync_lock", "discord_state", "discord_kv", "discord_batch", "discord_batch_google", "discord_batch_notification"].includes(target) && syncPhase === "resume") {
      return `${SCENARIO_ROUTES[target]}/verify`;
    }
    if (["google_sync", "sync_faults", "discord_batch", "discord_batch_google", "discord_batch_notification"].includes(target) && syncPhase === "advance") {
      return `${SCENARIO_ROUTES[target]}/advance`;
    }
    if (target === "discord_delta" && ["prepare", "advance", "resume"].includes(syncPhase)) {
      return `${SCENARIO_ROUTES.discord_delta}/${syncPhase}`;
    }
    return SCENARIO_ROUTES[target] ?? null;
  }
  if (tool === "trigger_webhook") {
    return "/admin/e2e/trigger-webhook";
  }
  if (tool === "trigger_webhook_delivery") {
    return "/admin/e2e/google-webhook-delivery";
  }
  if (tool === "trigger_webhook_change") {
    return "/admin/e2e/google-webhook-change";
  }
  if (tool === "trigger_job") {
    return JOB_ROUTES[target] ?? null;
  }
  return null;
}


function buildRunManifest(runId, status, audit, repository, config) {
  const finished = audit
    .filter((entry) => entry.phase === "finish")
    .map((entry) => ({
      timestamp: sanitizeTimestamp(entry.timestamp),
      tool: entry.tool,
      target: entry.target,
      route: operationRoute(entry.tool, entry.target, entry.sync_phase),
      ok: entry.ok === true,
      status: Number.isInteger(entry.status) ? entry.status : null,
      execution_status: sanitizeExecutionStatus(entry.execution_status),
      response_discarded: entry.response_discarded === true,
      ...versionEvidence(entry),
      ...releaseDiagnosticEvidence(entry),
      ...transportDiagnosticEvidence(entry),
      ...deploymentDiagnosticEvidence(entry),
      error: entry.error ? safeErrorCode(entry.error, "operation_failed") : null,
    }));
  const allTimestamps = audit
    .map((entry) => sanitizeTimestamp(entry.timestamp))
    .filter((value) => value !== null)
    .sort();
  const completedTimestamps = finished
    .map((entry) => entry.timestamp)
    .filter((value) => value !== null)
    .sort();
  const cleanup = {};
  for (const operation of finished) {
    if (operation.tool === "cleanup_run" && Object.hasOwn(CLEANUP_ROUTES, operation.target)) {
      cleanup[operation.target] = {
        ok: operation.ok,
        status: operation.status,
        error: operation.error,
      };
    }
  }
  const gitSha = String(repository?.git_sha ?? "").toLowerCase();
  const repositorySummary = {
    git_sha: /^[0-9a-f]{40,64}$/.test(gitSha) ? gitSha : null,
    dirty: typeof repository?.dirty === "boolean" ? repository.dirty : null,
  };
  return {
    version: 1,
    run_id: runId,
    repository: repositorySummary,
    worker: {
      name: WORKER_NAME,
      environment: "e2e",
      url_sha256: config.workerUrl
        ? createHash("sha256").update(config.workerUrl).digest("hex")
        : null,
      version: status.worker_version,
    },
    started_at: allTimestamps.at(0) ?? null,
    completed_at: completedTimestamps.at(-1) ?? null,
    operations: finished,
    cleanup,
    services: status.services,
    scenarios: status.scenarios,
    watch: status.watch,
  };
}


async function runAudited(auditImpl, entry, operation) {
  try {
    await auditImpl({ ...entry, phase: "start", ok: true, status: null, error: null });
  } catch {
    return { ok: false, status: null, error: "audit_start_failed" };
  }

  let result;
  try {
    result = await operation();
  } catch {
    result = { ok: false, status: null, error: "operation_exception" };
  }
  try {
    await auditImpl({
      ...entry,
      phase: "finish",
      ok: result.ok === true,
      status: result.status,
      execution_status: sanitizeExecutionStatus(result.execution_status),
      response_discarded: result.response_discarded === true,
      ...versionEvidence({ ...entry, ...result }),
      ...releaseDiagnosticEvidence(result),
      ...transportDiagnosticEvidence(result),
      ...deploymentDiagnosticEvidence({ ...entry, ...result }),
      error: result.error,
    });
  } catch {
    return { ok: false, status: result.status ?? null, error: "audit_finish_failed" };
  }
  return result;
}


export async function registerE2eCalendar(runId, versionSha256, options = {}) {
  if (!RUN_ID_PATTERN.test(runId) || !/^[0-9a-f]{64}$/.test(versionSha256)) {
    return { ok: false, status: 0, error: "calendar_registration_version_invalid" };
  }
  const config = loadE2eEnvironment(options.env);
  const fetchImpl = options.fetchImpl ?? globalThis.fetch;
  const auditImpl = options.auditImpl ?? appendAuditEntry;
  return await runAudited(
    auditImpl,
    { run_id: runId, tool: CALENDAR_REGISTER_TOOL, target: "calendar", version_sha256: versionSha256 },
    async () => {
      const response = await workerRequest(config, CALENDAR_REGISTER_ROUTE, "POST", runId, fetchImpl, versionSha256);
      const { payload, status } = response;
      if (status === 200 && payload.ok === true && payload.run_id === runId && payload.command === "calendar") {
        return { ok: true, status, error: null, ...(payload.endpoint_repaired === true ? { endpoint_repaired: true } : {}) };
      }
      if (payload.error === "calendar_registration_discord_rejected" &&
          Number.isInteger(payload.discord_status) && payload.discord_status >= 300 && payload.discord_status <= 599) {
        return { ok: false, status, error: `calendar_registration_discord_http_${payload.discord_status}` };
      }
      if (status === 200) {
        return { ok: false, status, error: "calendar_registration_response_invalid" };
      }
      if (CALENDAR_REGISTER_ERRORS.has(response.error)) {
        return { ok: false, status, error: response.error };
      }
      return { ok: false, status, error: `calendar_registration_worker_http_${status}` };
    },
  );
}


export function createE2eMcpServer(options = {}) {
  const env = options.env ?? process.env;
  const fetchImpl = options.fetchImpl ?? globalThis.fetch;
  const auditImpl = options.auditImpl ?? appendAuditEntry;
  const readAuditImpl = options.readAuditImpl ?? readAuditEntries;
  const deployImpl = options.deployImpl ?? ((config, runId) => deployDedicatedWorker(config, runId, spawn, {
    keepVars: options.keepDeployVars,
  }));
  const delayImpl = options.delayImpl ?? ((milliseconds) => new Promise(
    (resolveDelay) => setTimeout(resolveDelay, milliseconds),
  ));
  const repositoryMetadataImpl = options.repositoryMetadataImpl ?? readRepositoryMetadata;
  const config = loadE2eEnvironment(env);
  const server = new McpServer({ name: "ie-event-bot-e2e", version: "1.0.0" });

  server.registerTool(
    "preflight",
    {
      description: "固定E2E Workerの設定、health、認証済み状態を値なしで確認する。",
      inputSchema: { run_id: runIdField },
      annotations: { readOnlyHint: true, idempotentHint: true, openWorldHint: true },
    },
    async ({ run_id: runId }) => {
      const health = await workerRequest(config, "/health", "GET", runId, fetchImpl);
      const e2eStatus = await workerRequest(
        config,
        "/admin/e2e/status",
        "GET",
        runId,
        fetchImpl,
      );
      const status = sanitizeStatus(e2eStatus);
      const checks = {
        configuration: config.ok,
        health:
          health.ok &&
          health.payload.ok === true &&
          health.payload.kv_state_enabled === true,
        mode: status.mode === "e2e",
        kv: status.kv_enabled,
        durable_manifest: status.e2e_manifest_enabled,
        legacy_manifests:
          status.legacy_manifest_check_complete &&
          Object.values(status.legacy_manifests).every((value) => value.present === false),
        clean_manifests: Object.values(status.services).every(
          (manifest) => manifest.dirty === false,
        ) && Object.values(status.scenarios).every(
          (manifest) => manifest.dirty === false,
        ),
        unowned_writes_blocked: status.orchestrated_writes_enabled === false,
        routes: Object.values(status.routes_enabled).every((enabled) => enabled === true),
        scenario_routes: Object.entries(status.scenario_routes_enabled).every(
          ([name, enabled]) => ["google_sync", "schedule_features", "sync_faults", "sync_lock", "discord_state", "discord_kv", "discord_batch", "discord_batch_google", "discord_batch_notification"].includes(name) || enabled === true,
        ),
        required_envs: REQUIRED_ENV_KEYS.every((key) => status.required_envs[key] === true),
        google_auth:
          status.google_auth.direct_env ||
          status.google_auth.broker_configured ||
          status.google_auth.service_account_json_configured ||
          status.google_auth.cache_valid,
        sync_lock: status.sync_lock.enabled && status.sync_lock.ok,
        worker_version:
          status.worker_version.present && Boolean(status.worker_version.id_sha256),
      };
      const payload = {
        ok: status.ok && Object.values(checks).every((ready) => ready === true),
        run_id: runId,
        configuration: publicEnvironmentStatus(config),
        health: { ok: health.ok, status: health.status },
        checks,
        e2e_status: status,
      };
      payload.error = payload.ok
        ? null
        : preflightFailureCode(config, health, status, checks);
      return toolResult(payload, !payload.ok);
    },
  );

  server.registerTool(
    "deploy_e2e",
    {
      description: "固定wrangler.e2e.jsoncを使い、ie-event-bot-e2eだけをdeployする。",
      inputSchema: {
        run_id: runIdField,
        confirmation: z.string().describe("deploy:ie-event-bot-e2e:<run ID>の完全一致"),
        previous_version_sha256: z.string().regex(/^[0-9a-f]{64}$/).optional(),
      },
      annotations: {
        readOnlyHint: false,
        destructiveHint: true,
        idempotentHint: false,
        openWorldHint: true,
      },
    },
    async ({ run_id: runId, confirmation, previous_version_sha256: previousVersion }) => {
      if (confirmation !== `deploy:${WORKER_NAME}:${runId}`) {
        return toolResult(
          { ok: false, run_id: runId, error: "deploy_confirmation_mismatch" },
          true,
        );
      }
      if (!config.ok) {
        return toolResult(
          { ok: false, run_id: runId, error: "e2e_mcp_configuration_invalid" },
          true,
        );
      }
      const result = await runAudited(
        auditImpl,
        { run_id: runId, tool: "deploy_e2e", target: WORKER_NAME, previous_version_sha256: previousVersion },
        async () => {
          if (previousVersion) {
            const response = await workerRequest(config, "/admin/e2e/status", "GET", runId, fetchImpl);
            const status = sanitizeStatus(response);
            const googleOwner = status.scenarios.google_sync;
            const googleRecovery = googleOwner?.dirty && googleOwner.run_id === runId &&
              isGoogleSyncRecoveryStage(googleOwner);
            const scheduleOwner = status.scenarios.schedule_features;
            const scheduleRecovery = scheduleOwner?.dirty && scheduleOwner.run_id === runId &&
              isScheduleFeaturesRecoveryStage(scheduleOwner);
            const target = googleRecovery ? "google_sync" : scheduleRecovery ? "schedule_features" : "discord_delta";
            const manifest = status.scenarios[target];
            if (!status.ok || status.mode !== "e2e" || !status.e2e_manifest_enabled ||
                status.orchestrated_writes_enabled !== false || !status.worker_version.present ||
                status.worker_version.tag !== runId ||
                status.worker_version.id_sha256 !== previousVersion || !manifest.present ||
                !manifest.dirty || manifest.run_id !== runId || (target === "discord_delta" && manifest.stage !== "delta_updated") ||
                Object.values(status.services).some((item) => item.dirty) ||
                Object.entries(status.scenarios).some(([key, item]) => key !== target && item.dirty)) {
              return { ok: false, status: 409, error: "redeploy_checkpoint_mismatch" };
            }
          }
          const attempt = await deployImpl(config, runId);
          const deployed = {
            ok: attempt.ok === true,
            status: Number.isInteger(attempt.status) ? attempt.status : null,
            error: attempt.ok === true ? null : safeErrorCode(attempt.error, "wrangler_deploy_failed"),
            ...deploymentDiagnosticEvidence(attempt),
          };
          if (deployed.ok !== true) {
            return deployed;
          }
          const verified = await waitForDeployedWorker(
            config,
            runId,
            fetchImpl,
            delayImpl,
            previousVersion,
          );
          if (!verified.ok) {
            const controlPlane = await controlPlaneDeploymentDiagnostic(config, runId, fetchImpl);
            return {
              ok: false,
              status: deployed.status ?? null,
              error: "worker_version_propagation_timeout",
              version_verified: false,
              verification_attempts: verified.attempts,
              ...deploymentDiagnosticEvidence({ ok: false, error: "worker_version_propagation_timeout",
                deployment_diagnostic: { ...deployed.deployment_diagnostic, control_plane: controlPlane } }),
            };
          }
          return {
            ...deployed,
            version_verified: true,
            verification_attempts: verified.attempts,
            version_sha256: verified.version_sha256,
            previous_version_sha256: previousVersion ?? null,
          };
        },
      );
      return toolResult({ ...result, run_id: runId }, !result.ok);
    },
  );

  server.registerTool(
    "seed_fixture",
    {
      description: "選択した専用サービスで自己cleanup型CRUD fixtureを実行する。",
      inputSchema: { run_id: runIdField, service: serviceField },
      annotations: {
        readOnlyHint: false,
        destructiveHint: true,
        idempotentHint: false,
        openWorldHint: true,
      },
    },
    async ({ run_id: runId, service }) => {
      const result = await runAudited(
        auditImpl,
        { run_id: runId, tool: "seed_fixture", target: service },
        async () => {
          const response = await workerRequest(
            config,
            SERVICE_ROUTES[service],
            "POST",
            runId,
            fetchImpl,
          );
          const sanitized = sanitizeOperation(response, runId);
          if (response.payload.run_id !== runId) {
            return {
              ...sanitized,
              ok: false,
              error: "worker_run_id_mismatch",
            };
          }
          return sanitized;
        },
      );
      return toolResult(result, !result.ok);
    },
  );

  server.registerTool(
    "trigger_sync",
    {
      description: "所有資源限定の適用とcleanupを行う。Discord差分はprepareで準備しadvanceで更新後に保存しresumeで完了する。",
      inputSchema: {
        run_id: runIdField, scenario: scenarioField,
        sync_phase: z.enum(SYNC_PHASES).default("run"),
        version_sha256: z.string().regex(/^[0-9a-f]{64}$/).optional(),
        response_mode: z.enum(["read", "discard_after_headers"]).default("read"),
      },
      annotations: {
        readOnlyHint: false,
        destructiveHint: true,
        idempotentHint: false,
        openWorldHint: true,
      },
    },
    async ({ run_id: runId, scenario, sync_phase: syncPhase, version_sha256: versionSha256, response_mode: responseMode }) => {
      if (responseMode !== "read" && (scenario !== "discord_delta" || syncPhase !== "advance" || !versionSha256)) {
        return toolResult({ ok: false, error: "response_mode_forbidden" }, true);
      }
      if ((scenario === "schedule_features" && (!SCHEDULE_FEATURE_PHASES.includes(syncPhase) || !versionSha256)) ||
          (scenario !== "schedule_features" && SCHEDULE_FEATURE_PHASES.slice(1).includes(syncPhase)) ||
          (["prepare_full", "prepare_notion_query", "prepare_notion_create", "prepare_notion_writeback", "prepare_boundary", "prepare_matrix", "prepare_all", "prepare_http", "prepare_webhook", "webhook_trigger", "http_advance", "inspect"].includes(syncPhase) && scenario !== "google_sync") ||
          (["sync_lock", "discord_state", "discord_kv"].includes(scenario) && (!["run", "prepare", "resume"].includes(syncPhase) || versionSha256)) ||
          (["google_sync", "sync_faults", "discord_batch", "discord_batch_google", "discord_batch_notification"].includes(scenario) && versionSha256) ||
          (!["google_sync", "schedule_features", "sync_faults", "sync_lock", "discord_delta", "discord_state", "discord_kv", "discord_batch", "discord_batch_google", "discord_batch_notification"].includes(scenario) && (syncPhase !== "run" || versionSha256))) {
        return toolResult({ ok: false, error: "sync_phase_forbidden" }, true);
      }
      const result = await runAudited(
        auditImpl,
        { run_id: runId, tool: "trigger_sync", target: scenario, sync_phase: syncPhase, version_sha256: versionSha256 },
        async () => {
          let response = await workerRequest(
            config,
            operationRoute("trigger_sync", scenario, syncPhase),
            "POST",
            runId,
            fetchImpl,
            versionSha256,
            responseMode,
          );
          // 両経路の409 version拒否は所有manifest・外部書込みに到達する前に返る。
          // 応答不明の通信失敗や通常の処理失敗は再送しない。
          for (let attempt = 1; ["discord_delta", "google_sync", "schedule_features"].includes(scenario) && attempt < DEPLOY_VERIFY_ATTEMPTS &&
               response.status === 409 && response.payload.error === "worker_version_mismatch"; attempt += 1) {
            await delayImpl(DEPLOY_VERIFY_INTERVAL_MS);
            response = await workerRequest(config, operationRoute("trigger_sync", scenario, syncPhase),
              "POST", runId, fetchImpl, versionSha256, responseMode);
          }
          const sanitized = sanitizeOperation(response, runId);
          if (sanitized.ok && scenario === "schedule_features") {
            return validateScheduleFeatureOperation(response, sanitized, runId, syncPhase, true);
          }
          if (sanitized.ok && ["discord_batch", "discord_batch_google", "discord_batch_notification"].includes(scenario) &&
              (response.payload.dirty !== true || (syncPhase === "resume"
                ? !(scenario === "discord_batch_notification"
                  ? ["batch_pending_verified", "batch_retry_verified", "batch_verified"]
                  : ["batch_pending_verified", "batch_verified"]).includes(response.payload.stage)
                : !(syncPhase === "advance"
                  ? (scenario === "discord_batch_notification" ? ["retry_drained", "drained"] : ["drained"])
                  : ["prepared"]).includes(response.payload.status)))) {
            return { ...sanitized, ok: false, error: `${scenario}_not_ready` };
          }
          if (scenario === "google_sync" && syncPhase === "inspect") {
            if (sanitized.ok && (response.payload.dirty !== false ||
                !["calendar_empty", "calendar_active", "calendar_deleted", "calendar_mixed"].includes(sanitized.execution_status))) {
              return { ...sanitized, ok: false, error: "google_sync_inspect_invalid" };
            }
            return sanitized;
          }
          if (sanitized.ok && scenario === "google_sync" &&
              (response.payload.dirty !== true || !(response.payload.status === "prepared" && ["prepare_boundary", "prepare_matrix", "prepare_all", "prepare_http", "prepare_webhook", "webhook_trigger", "http_advance", "advance", "resume"].includes(syncPhase)) && !["pending", "drained", "updated", "deleted", "retry_pending", "retried"].includes(response.payload.status) ||
               (syncPhase === "resume" && response.payload.stage !== `google_${response.payload.status}_verified`))) {
            return { ...sanitized, ok: false, error: "google_sync_not_ready" };
          }
          if (sanitized.ok && ["sync_lock", "sync_faults"].includes(scenario) &&
              (response.payload.dirty !== true || (syncPhase === "resume"
                ? response.payload.stage !== (scenario === "sync_lock" ? "lock_verified" : "fault_verified") : !(scenario === "sync_faults" ? ["partial", "prepared"] : ["prepared"]).includes(response.payload.status)))) {
            return { ...sanitized, ok: false, error: `${scenario}_not_ready` };
          }
          if (sanitized.ok && scenario === "discord_kv" &&
              (response.payload.dirty !== true || (syncPhase === "resume"
                ? response.payload.stage !== "kv_verified" : response.payload.status !== "prepared"))) {
            return { ...sanitized, ok: false, error: "discord_kv_not_ready" };
          }
          if (sanitized.ok && scenario === "discord_state" &&
              (response.payload.dirty !== true || response.payload.stage !==
                (syncPhase === "resume" ? "state_verified" : "state_prepared"))) {
            return { ...sanitized, ok: false, error: "discord_state_not_ready" };
          }
          if (sanitized.ok && scenario === "discord_delta" && syncPhase === "prepare" &&
              (response.payload.status !== "prepared" || response.payload.dirty !== true)) {
            return { ...sanitized, ok: false, error: "delta_prepare_not_ready" };
          }
          if (sanitized.ok && scenario === "discord_delta" && syncPhase === "advance" &&
              (response.payload.status !== "updated" || response.payload.dirty !== true)) {
            return { ...sanitized, ok: false, error: "delta_advance_not_ready" };
          }
          if (sanitized.ok && scenario === "discord_delta" && syncPhase === "resume" &&
              (response.payload.ok !== true || response.payload.dirty !== false)) {
            return { ...sanitized, ok: false, error: "delta_resume_incomplete" };
          }
          if (sanitized.ok && response.payload.run_id !== runId) {
            return {
              ...sanitized,
              ok: false,
              error: "worker_run_id_mismatch",
            };
          }
          return sanitized;
        },
      );
      return toolResult(result, !result.ok);
    },
  );

  server.registerTool(
    "trigger_webhook",
    {
      description: "所有資源限定のWebhook ingress認証・重複抑止simulationを実行する。",
      inputSchema: { run_id: runIdField },
      annotations: {
        readOnlyHint: false,
        destructiveHint: true,
        idempotentHint: false,
        openWorldHint: true,
      },
    },
    async ({ run_id: runId }) => {
      const result = await runAudited(
        auditImpl,
        { run_id: runId, tool: "trigger_webhook", target: "webhook_dispatch" },
        async () => {
          const response = await workerRequest(
            config,
            "/admin/e2e/trigger-webhook",
            "POST",
            runId,
            fetchImpl,
          );
          const sanitized = sanitizeOperation(response, runId);
          if (sanitized.ok && response.payload.run_id !== runId) {
            return {
              ...sanitized,
              ok: false,
              error: "worker_run_id_mismatch",
            };
          }
          return sanitized;
        },
      );
      return toolResult(result, !result.ok);
    },
  );

  server.registerTool(
    "trigger_webhook_delivery",
    {
      description: "短命なrun所有watchを作成し、Googleからの初回sync通知到達後に停止する。",
      inputSchema: { run_id: runIdField },
      annotations: {
        readOnlyHint: false,
        destructiveHint: true,
        idempotentHint: false,
        openWorldHint: true,
      },
    },
    async ({ run_id: runId }) => {
      const result = await runAudited(
        auditImpl,
        { run_id: runId, tool: "trigger_webhook_delivery", target: "webhook_delivery" },
        async () => {
          const response = await workerRequest(
            config,
            SCENARIO_ROUTES.webhook_delivery,
            "POST",
            runId,
            fetchImpl,
          );
          const sanitized = sanitizeOperation(response, runId);
          if (sanitized.ok && response.payload.run_id !== runId) {
            return {
              ...sanitized,
              ok: false,
              error: "worker_run_id_mismatch",
            };
          }
          return sanitized;
        },
      );
      return toolResult(result, !result.ok);
    },
  );

  server.registerTool(
    "trigger_webhook_change",
    {
      description: "Googleの実exists通知から所有eventだけを共通dispatchでNotionへ反映・回収する。",
      inputSchema: { run_id: runIdField },
      annotations: {
        readOnlyHint: false,
        destructiveHint: true,
        idempotentHint: false,
        openWorldHint: true,
      },
    },
    async ({ run_id: runId }) => {
      const result = await runAudited(
        auditImpl,
        { run_id: runId, tool: "trigger_webhook_change", target: "webhook_change" },
        async () => {
          const response = await workerRequest(
            config,
            SCENARIO_ROUTES.webhook_change,
            "POST",
            runId,
            fetchImpl,
          );
          const sanitized = sanitizeOperation(response, runId);
          if (sanitized.ok && response.payload.run_id !== runId) {
            return {
              ...sanitized,
              ok: false,
              error: "worker_run_id_mismatch",
            };
          }
          return sanitized;
        },
      );
      return toolResult(result, !result.ok);
    },
  );

  server.registerTool(
    "trigger_job",
    {
      description: "固定allowlistからrun所有資源に限定したE2E jobを1つ実行する。",
      inputSchema: { run_id: runIdField, job: jobField },
      annotations: {
        readOnlyHint: false,
        destructiveHint: true,
        idempotentHint: false,
        openWorldHint: true,
      },
    },
    async ({ run_id: runId, job }) => {
      const result = await runAudited(
        auditImpl,
        { run_id: runId, tool: "trigger_job", target: job },
        async () => {
          const response = await workerRequest(
            config,
            JOB_ROUTES[job],
            "POST",
            runId,
            fetchImpl,
          );
          return sanitizeOperation(response, runId);
        },
      );
      return toolResult(result, !result.ok);
    },
  );

  server.registerTool(
    "read_status",
    {
      description: "固定E2E Workerのマスク済み状態だけを読む。",
      inputSchema: { run_id: runIdField },
      annotations: { readOnlyHint: true, idempotentHint: true, openWorldHint: true },
    },
    async ({ run_id: runId }) => {
      const response = await workerRequest(
        config,
        "/admin/e2e/status",
        "GET",
        runId,
        fetchImpl,
      );
      const result = { ...sanitizeStatus(response), run_id: runId };
      return toolResult(result, !result.ok);
    },
  );

  server.registerTool(
    "assert_external_state",
    {
      description: "指定serviceの直近manifestが同じrun IDでcleanかを確認する。",
      inputSchema: { run_id: runIdField, service: cleanupTargetField },
      annotations: { readOnlyHint: true, idempotentHint: true, openWorldHint: true },
    },
    async ({ run_id: runId, service }) => {
      const response = await workerRequest(
        config,
        "/admin/e2e/status",
        "GET",
        runId,
        fetchImpl,
      );
      const status = sanitizeStatus(response);
      const manifest = status.services[service] ?? status.scenarios[service];
      const ok =
        status.ok && manifest.present && !manifest.dirty && manifest.run_id === runId;
      return toolResult(
        {
          ok,
          run_id: runId,
          service,
          manifest,
          error: ok ? null : "external_state_assertion_failed",
        },
        !ok,
      );
    },
  );

  server.registerTool(
    "collect_evidence",
    {
      description: "run IDのマスク済みWorker状態とローカル監査要約を集める。",
      inputSchema: { run_id: runIdField },
      annotations: { readOnlyHint: true, idempotentHint: true, openWorldHint: true },
    },
    async ({ run_id: runId }) => {
      const response = await workerRequest(
        config,
        "/admin/e2e/status",
        "GET",
        runId,
        fetchImpl,
      );
      let audit = [];
      try {
        audit = await readAuditImpl(runId);
      } catch {
        return toolResult(
          { ok: false, run_id: runId, error: "audit_read_failed" },
          true,
        );
      }
      let repository;
      try {
        repository = await repositoryMetadataImpl();
      } catch {
        return toolResult(
          { ok: false, run_id: runId, error: "repository_metadata_read_failed" },
          true,
        );
      }
      const status = sanitizeStatus(response);
      const manifest = buildRunManifest(runId, status, audit, repository, config);
      const repositoryReady =
        Boolean(manifest.repository.git_sha) &&
        typeof manifest.repository.dirty === "boolean";
      const result = {
        ok: status.ok && repositoryReady,
        run_id: runId,
        manifest,
        error: status.ok
          ? repositoryReady
            ? null
            : "repository_metadata_unavailable"
          : safeErrorCode(status.error, "worker_status_unavailable"),
      };
      return toolResult(result, !result.ok);
    },
  );

  server.registerTool(
    "cleanup_run",
    {
      description: "manifestとrun IDが一致するserviceまたはscenarioだけをcleanupする。",
      inputSchema: {
        run_id: runIdField,
        service: cleanupTargetField,
        confirmation: z.string().describe("cleanup:<service>:<run ID>の完全一致"),
      },
      annotations: {
        readOnlyHint: false,
        destructiveHint: true,
        idempotentHint: true,
        openWorldHint: true,
      },
    },
    async ({ run_id: runId, service, confirmation }) => {
      if (confirmation !== `cleanup:${service}:${runId}`) {
        return toolResult(
          { ok: false, run_id: runId, service, error: "cleanup_confirmation_mismatch" },
          true,
        );
      }
      const result = await runAudited(
        auditImpl,
        { run_id: runId, tool: "cleanup_run", target: service },
        async () => {
          const response = await workerRequest(
            config,
            CLEANUP_ROUTES[service],
            "POST",
            runId,
            fetchImpl,
          );
          const sanitized = sanitizeOperation(response, runId);
          return sanitized.ok && service === "schedule_features"
            ? validateScheduleFeatureOperation(response, sanitized, runId, "cleanup", false)
            : sanitized;
        },
      );
      return toolResult(result, !result.ok);
    },
  );

  return server;
}


async function main() {
  const server = createE2eMcpServer();
  await server.connect(new StdioServerTransport());
}


const isMain =
  process.argv[1] && pathToFileURL(resolve(process.argv[1])).href === import.meta.url;
if (isMain) {
  main().catch(() => {
    process.stderr.write("e2e_mcp_startup_failed\n");
    process.exitCode = 1;
  });
}
