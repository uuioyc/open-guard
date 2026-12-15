/**
 * OpenGuard 轻量零依赖 JavaScript / Node.js 18+ ESM SDK（3 行接入全模态内容安全审核）
 *
 * 示例：
 *   import { OpenGuardClient } from "./sdk/js/openguard-sdk.mjs";
 *   const og = new OpenGuardClient("http://127.0.0.1:8000", { apiKey: "og_live_xxx" });
 *   const res = await og.moderateSync("测试评论内容");
 */

export class OpenGuardClient {
  constructor(baseUrl, { apiKey = "", fetchImpl = globalThis.fetch } = {}) {
    this.baseUrl = String(baseUrl).replace(/\/+$/, "");
    this.apiKey = apiKey;
    this._fetch = fetchImpl;
  }

  _headers(extra = {}) {
    const headers = { ...extra };
    if (this.apiKey) headers["X-API-Key"] = this.apiKey;
    return headers;
  }

  async _requestJson(path, init = {}) {
    const resp = await this._fetch(`${this.baseUrl}${path}`, init);
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      const msg = data.detail || `HTTP ${resp.status}`;
      const err = new Error(`OpenGuard API error (${resp.status}): ${msg}`);
      err.status = resp.status;
      err.body = data;
      throw err;
    }
    return data;
  }

  /** 同步快审（评论 / 弹幕 / 私信，毫秒级返回） */
  async moderateSync(payload, { scene = "public_feed", forceDeep = false } = {}) {
    return this._requestJson("/api/v1/moderate/sync", {
      method: "POST",
      headers: this._headers({ "Content-Type": "application/json" }),
      body: JSON.stringify({ payload, scene, force_deep: forceDeep }),
    });
  }

  /** 异步投递（远程 OSS 视频 URL / 长图文，审完自动推送 Webhook） */
  async moderateAsync(
    payload,
    { scene = "public_feed", queue = "audit.fast", forceDeep = false, callbackUrl = null } = {}
  ) {
    const body = { payload, scene, queue, force_deep: forceDeep };
    if (callbackUrl) body.callback_url = callbackUrl;
    return this._requestJson("/api/v1/moderate/async", {
      method: "POST",
      headers: this._headers({ "Content-Type": "application/json" }),
      body: JSON.stringify(body),
    });
  }

  /** 查询单个审核任务状态与报告 */
  async getTask(taskId) {
    return this._requestJson(`/api/v1/tasks/${encodeURIComponent(taskId)}`, {
      method: "GET",
      headers: this._headers(),
    });
  }

  /** 轮询等待异步审核完成 */
  async waitTask(taskId, { timeoutMs = 30000, pollIntervalMs = 200 } = {}) {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      const data = await this.getTask(taskId);
      if (data.status === "completed" || data.status === "failed") return data;
      await new Promise((r) => setTimeout(r, pollIntervalMs));
    }
    throw new Error(`OpenGuard task ${taskId} timed out after ${timeoutMs}ms`);
  }
}

/**
 * Node.js 业务端 Webhook HMAC-SHA256 验签辅助方法
 * @param {string|Buffer} rawBody 原始 HTTP 请求体
 * @param {string} secret OPENGUARD_WEBHOOK_SECRET
 * @param {string} signature 请求头 X-OpenGuard-Signature
 */
export async function verifyWebhookSignature(rawBody, secret, signature) {
  const crypto = await import("node:crypto");
  const expected =
    "sha256=" + crypto.createHmac("sha256", secret).update(rawBody).digest("hex");
  const a = Buffer.from(expected, "utf8");
  const b = Buffer.from(String(signature || ""), "utf8");
  if (a.length !== b.length) return false;
  return crypto.timingSafeEqual(a, b);
}
