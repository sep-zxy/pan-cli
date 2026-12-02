import { randomBytes } from "node:crypto";
import { readFile, rename, writeFile } from "node:fs/promises";
import { homedir } from "node:os";
import { join } from "node:path";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import {
  executeConfirmedSave,
  previewSave,
  searchPan,
  stopPanWorker,
  warmPanWorker,
  type LibraryCategory,
  type PanSearchInput,
  type PanSearchResult,
  type RecommendedPick,
  type SavePreview,
} from "./business-tools.ts";
import { createPolling } from "./node_modules/@qusic/pi-telegram/src/polling.ts";

type Polling = Parameters<typeof createPolling>[0];
const expectedTools = [
  "pan_inspect",
  "pan_ls",
  "pan_recommend_card",
  "pan_save_preview",
  "pan_search",
  "vps_status",
];
const serviceOffline = "服务暂时不可用，请稍后再试。";
const healthPrompt = "/skill:vps-health 请巡检当前 VPS 并给出简报。";
const commands = {
  help: "查看操作说明",
  search: "搜索百度和夸克网盘，命令后加片名",
  health: "查看 VPS 和 Pool 健康状态",
  status: "查看助手是否在线",
  stop: "停止当前请求",
} as const;
const commandMenu = Object.entries(commands).map(([command, description]) => ({
  command,
  description,
}));
const methods = new Set([
  "getUpdates",
  "sendMessage",
  "sendChatAction",
  "setMyCommands",
  "setChatMenuButton",
  "answerCallbackQuery",
  "editMessageReplyMarkup",
]);
const helpText = [
  "可以直接用自然语言找片或转存：",
  "• 找片：「想看沙丘2」「搜一下周处除三害」「电影《流浪地球2》」",
  "• 转存：出结果后直接点卡片按钮，或发「存第一个」「把推荐的第一个存到电影」「存 c3」",
  "",
  "快捷命令：",
  "/search 片名 · 检索百度和夸克网盘",
  "/health · 查看 VPS 和 Pool 健康状态",
  "/status · 查看助手是否在线",
  "/stop · 停止当前请求",
].join("\n");

type SearchResult = PanSearchResult;
type MediaType = NonNullable<PanSearchInput["type"]>;
const startLimitMs = 15_000;
const agentLimitMs = 180_000;
const stopGraceMs = 8_000;
const agentTurnLimit = 7;

function searchKeyword(value: string): string | undefined {
  const title = value
    .trim()
    .replace(/[。！!？?]+$/u, "")
    .trim()
    .replace(/^《([^》]+)》$/u, "$1")
    .trim();
  return title && title.length <= 100 && !title.startsWith("-") && !/[\p{Cc}\p{Cf}]/u.test(title)
    ? title
    : undefined;
}

function parseMediaTypeHint(raw: string): { type: MediaType; rest: string } {
  const match = /^(电影|电视剧|剧集|美剧|韩剧|日剧|国产剧|动漫|动画|番剧|综艺)\s*(.+)$/u.exec(raw);
  if (!match) return { type: "all", rest: raw };
  const label = match[1];
  const rest = match[2].trim();
  if (label === "电影") return { type: "movie", rest };
  if (["电视剧", "剧集", "美剧", "韩剧", "日剧", "国产剧"].includes(label)) {
    return { type: "series", rest };
  }
  if (["动漫", "动画", "番剧"].includes(label)) return { type: "anime", rest };
  if (label === "综艺") return { type: "variety", rest };
  return { type: "all", rest: raw };
}

function extractFastSearch(input: string): PanSearchInput | undefined {
  const trimmed = input.trim();
  if (!trimmed || trimmed.startsWith("/")) return undefined;
  // Never hijack follow-up save/inspect/pagination or ops questions as a fresh search.
  if (
    /(?:转存|保存|存一下|存到|入库|看第|查第|继续找|下一批|换一批|怎么|如何|为什么|介绍|评分|演员|什么时候|服务器|防火墙|端口|日志|配置|磁盘|内存|进程|\bVPS\b|\bPool\b|\bsess_[a-f0-9]{8}\b|(?<![a-z0-9])c[1-9]\d{0,4}(?![a-z0-9]))/iu.test(
      trimmed,
    )
  ) {
    return undefined;
  }

  let drive: "all" | "baidu" | "quark" = "all";
  let body = "";

  const verbMatch =
    /^(?:(?:请(?:你)?|能不能|可不可以|麻烦|帮我|给我)\s*)*(?:在\s*(夸克|百度)(?:网盘)?(?:上|里)?\s*)?(?:找(?:一下|一找|找|下)?|搜(?:索|寻|一下|一搜|搜|下)?|查找|检索|想看|求(?:一部|个)?|有没有)\s*(.+)$/su.exec(
      trimmed,
    );
  if (verbMatch) {
    drive = verbMatch[1] === "夸克" ? "quark" : verbMatch[1] === "百度" ? "baidu" : "all";
    body = verbMatch[2].trim();
  } else {
    const bracketMatch = /^(?:(电影|电视剧|剧集|动漫|动画|番剧|综艺)\s*)?《([^》]{1,80})》[。！!？? ]*$/u.exec(
      trimmed,
    );
    if (!bracketMatch) return undefined;
    body = bracketMatch[1] ? `${bracketMatch[1]} ${bracketMatch[2]}` : bracketMatch[2];
  }

  body = body
    .replace(/(?:的)?(?:百度|夸克)?(?:网盘)?(?:资源|链接|分享|全集)?(?:吧|吗|呢)?[。！!？? ]*$/u, "")
    .trim();
  const { type, rest } = parseMediaTypeHint(body);
  const keyword = searchKeyword(rest);
  if (!keyword || keyword.length > 60) return undefined;
  return { keyword, drive, type, limit: 5 };
}

function compactCandidatesForModel(result: Extract<SearchResult, { ok: true }>): string {
  return result.candidates
    .map((item) => {
      const drive = item.drive === "baidu" ? "百度" : "夸克";
      const tags = [
        item.media.resolution,
        item.media.source,
        item.media.codec,
        ...item.media.dynamic_range,
        ...item.media.subtitle,
        item.size,
        item.video_count ? `${item.video_count}个视频` : "",
        item.has_subdirs ? "有子目录" : "",
      ]
        .filter(Boolean)
        .join("/");
      const warns = item.warnings.length ? ` 风险:${item.warnings.join(",")}` : "";
      return `${item.id} [${drive}] ${item.title || "未命名"} (${tags || "无标签"}) 来源:${item.sources.join("/")}${warns}`;
    })
    .join("\n");
}

function formatSearch(result: SearchResult): string {
  if (!result.ok) {
    if (result.error === "CLI_TIMEOUT") return "网盘搜索超时了，可以稍后再试。";
    if (result.error === "QUARK_COOKIE_EXPIRED") return "夸克登录已失效，需要在管理端重新授权。";
    if (result.error === "BDPAN_NOT_AUTHENTICATED") return "百度网盘需要重新授权。";
    return `这次没能完成网盘搜索（${result.error}）。`;
  }
  const lines = result.candidates.map((item, index) => {
    const drive = item.drive === "baidu" ? "百度" : item.drive === "quark" ? "夸克" : "网盘";
    const summary = [
      drive,
      item.sources.join("/") || "来源未知",
      item.media.resolution,
      item.media.source,
      item.media.codec,
      ...item.media.dynamic_range,
      ...item.media.subtitle,
      item.size,
      item.video_count ? `${item.video_count} 个视频` : "",
      item.has_subdirs ? "有子目录" : "",
    ]
      .filter(Boolean)
      .join(" · ");
    const riskLabels: Record<string, string> = {
      SUSPECTED_OBFUSCATED_NAME: "疑似文件名混淆",
      ENCRYPTED_ARCHIVE: "加密压缩包",
      SUBDIR_ONLY_NEEDS_INSPECT: "需查看子目录",
    };
    const risks = item.warnings.map((warning) => riskLabels[warning] ?? warning).join("、");
    return [
      `${index + 1}. ${item.title || "未命名分享"}（${item.id}）`,
      summary,
      risks ? `注意 ${risks}` : "",
      item.share_url ? `${item.share_url}${item.passcode ? `  提取码 ${item.passcode}` : ""}` : "",
    ]
      .filter(Boolean)
      .join("\n");
  });
  const slots = result.slot_stats
    .map(
      ({ slot, status, count }) =>
        `${slot} ${count ?? "未知"}${status && status !== "ok" ? `（${status}）` : ""}`,
    )
    .join("、");
  return [
    lines.length ? `全部验活候选（共 ${lines.length} 条）` : "本批没有验活候选。",
    ...lines,
    slots ? `来源插槽命中 ${slots}` : "",
    result.session_id
      ? `会话 ${result.session_id}。可直接点下方推荐按钮，或发「存第一个」「存 c4」「看第一个文件」。`
      : "",
    typeof result.remaining === "number" && result.remaining > 0
      ? `还有 ${result.remaining} 个待验活，可回复「继续找」。`
      : "",
  ]
    .filter(Boolean)
    .join("\n\n");
}

function buildSaveCard(
  result: SearchResult,
  nonce: string,
  picks?: RecommendedPick[],
) {
  if (
    !result.ok ||
    typeof result.session_id !== "string" ||
    !/^sess_[0-9a-f]{8}$/u.test(result.session_id) ||
    !/^[a-f0-9]{16}$/u.test(nonce)
  ) {
    return;
  }
  const byId = new Map(result.candidates.map((candidate) => [candidate.id, candidate]));
  const chosen: Array<{
    candidate: (typeof result.candidates)[number];
    reason?: string;
    category?: LibraryCategory;
  }> = [];

  if (picks?.length) {
    for (const pick of picks.slice(0, 3)) {
      const candidate = byId.get(pick.candidate_id);
      if (candidate && (candidate.drive === "baidu" || candidate.drive === "quark")) {
        chosen.push({ candidate, reason: pick.reason, category: pick.category });
      }
    }
  }
  if (!chosen.length) {
    for (const candidate of result.candidates.slice(0, 3)) {
      if (/^c[1-9]\d{0,4}$/u.test(candidate.id) && (candidate.drive === "baidu" || candidate.drive === "quark")) {
        chosen.push({ candidate });
      }
    }
  }
  if (!chosen.length) return;

  const lines = chosen.map(({ candidate, reason }, index) => {
    const drive = candidate.drive === "baidu" ? "百度" : "夸克";
    const title = Array.from(candidate.title || "未命名分享").slice(0, 42).join("");
    const meta = [candidate.id, title, drive, candidate.media.resolution, candidate.size]
      .filter(Boolean)
      .join(" · ");
    return reason ? `推荐 ${index + 1}：${meta}\n理由：${reason}` : `推荐 ${index + 1}：${meta}`;
  });

  const categories: Record<string, LibraryCategory | undefined> = {};
  const titles: Record<string, string> = {};
  for (const { candidate, category } of chosen) {
    categories[candidate.id] = category;
    titles[candidate.id] = candidate.title;
  }

  return {
    session: result.session_id,
    candidates: chosen.map(({ candidate }) => candidate.id),
    categories,
    titles,
    text: [
      `AI 推荐 Top ${chosen.length}（${result.session_id}）`,
      ...lines,
      "点下方按钮直接转存，也可以直接发自然语言指定任意候选（如「存 c4 到电影」）。",
    ].join("\n"),
    reply_markup: {
      inline_keyboard: chosen.map(({ candidate }, index) => {
        const drive = candidate.drive === "baidu" ? "百度" : "夸克";
        const spec = [candidate.media.resolution, candidate.size].filter(Boolean).join(" ");
        return [
          {
            text: `转存推荐${index + 1} · ${candidate.id} ${drive}${spec ? ` (${spec})` : ""}`,
            callback_data: `pan:${nonce}:${candidate.id}`,
          },
        ];
      }),
    },
  };
}

function defaultRename(rawTitle: string, year?: unknown): string | undefined {
  const cleaned = rawTitle
    .replace(/【[^】]*】|\[[^\]]*\]/gu, " ")
    .replace(/(?:4K|2160P|1080P|HDR|DV|杜比视界|高码|国粤双语|中字).*$/iu, "")
    .trim();
  if (!cleaned || cleaned.length > 80) return undefined;
  if (typeof year === "number" && year >= 1900 && year <= 2100 && !cleaned.includes(String(year))) {
    return `${cleaned} (${year})`;
  }
  return cleaned;
}

type Activity = {
  controller: AbortController;
  typingTimer?: ReturnType<typeof setInterval>;
  progressTimer?: ReturnType<typeof setTimeout>;
  typingRequest?: Promise<unknown>;
  searchToolId?: string;
  progressShown: boolean;
};

export default async function registerTelegram(pi: ExtensionAPI): Promise<void> {
  const credentialDir = process.env.CREDENTIALS_DIRECTORY;
  if (!credentialDir) throw new Error("Telegram credentials directory missing");
  const credential = JSON.parse(await readFile(join(credentialDir, "telegram.json"), "utf8"));
  const { botToken, allowedUserId } = credential;
  if (
    !/^\d{5,16}:[A-Za-z0-9_-]{20,100}$/.test(botToken) ||
    !Number.isSafeInteger(allowedUserId) ||
    allowedUserId <= 0
  ) {
    throw new Error("Invalid Telegram credentials");
  }

  const url = `https://api.telegram.org/bot${botToken}/`;
  const cursorPath = join(homedir(), ".pi", "agent", "telegram-cursor");
  const cursorFile = await readFile(cursorPath, "utf8").catch((error) => {
    if (error.code === "ENOENT") return "";
    throw error;
  });
  const [botId, savedCursor] = cursorFile.trim().split(" ");
  const cursor = botId === botToken.split(":")[0] ? Number(savedCursor) : undefined;
  let lastUpdateId = Number.isSafeInteger(cursor) ? cursor : undefined;
  const config = {
    get: () => ({ allowedUserId, lastUpdateId }),
    update: async (patch: { lastUpdateId?: number }) => {
      if (!Number.isSafeInteger(patch.lastUpdateId)) return;
      const temp = `${cursorPath}.${process.pid}.tmp`;
      await writeFile(temp, `${botToken.split(":")[0]} ${patch.lastUpdateId}\n`, { mode: 0o600 });
      await rename(temp, cursorPath);
      lastUpdateId = patch.lastUpdateId;
    },
  };

  const safeLog = (code: string) => process.stderr.write(`Telegram ${code}\n`);
  let connected = false;
  let unavailable = false;
  const callbackMessages = new WeakMap<object, { id: string; data: string; messageId: number }>();

  async function call<T>(
    method: string,
    payload: Record<string, unknown>,
    opts?: { signal?: AbortSignal },
  ): Promise<T> {
    const timeout = AbortSignal.timeout(
      method === "getUpdates" ? 40_000 : method === "sendChatAction" ? 3_500 : 8_000,
    );
    const signal = opts?.signal ? AbortSignal.any([opts.signal, timeout]) : timeout;
    const isPoll = method === "getUpdates";
    try {
      if (!methods.has(method)) throw new Error("Telegram method denied");
      const body = isPoll ? { ...payload, allowed_updates: ["message", "callback_query"] } : payload;
      const response = await fetch(new URL(method, url), {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(body),
        signal,
        redirect: "error",
      });
      const data = await response.json();
      if (!response.ok || data.ok !== true || data.result === undefined) {
        throw new Error("Telegram API rejected request");
      }
      if (isPoll && (!connected || unavailable)) safeLog("polling connected");
      if (isPoll) {
        connected = true;
        unavailable = false;
        return data.result.map(
          ({
            update_id,
            message,
            callback_query: callback,
          }: {
            update_id: number;
            message?: Record<string, any>;
            callback_query?: Record<string, any>;
          }) => {
            if (callback) {
              const origin = callback.message;
              if (
                callback.from?.id !== allowedUserId ||
                callback.from.is_bot ||
                origin?.chat?.type !== "private" ||
                origin.chat.id !== allowedUserId ||
                !Number.isSafeInteger(origin.message_id) ||
                typeof callback.id !== "string" ||
                typeof callback.data !== "string" ||
                (!callback.data.startsWith("pan:") && !callback.data.startsWith("cat:"))
              ) {
                return { update_id };
              }
              const synthetic = { chat: origin.chat, from: callback.from, text: "" };
              callbackMessages.set(synthetic, {
                id: callback.id,
                data: callback.data,
                messageId: origin.message_id,
              });
              return { update_id, message: synthetic };
            }
            if (
              message?.chat?.type !== "private" ||
              message.chat.id !== allowedUserId ||
              message.from?.id !== allowedUserId ||
              typeof message.text !== "string" ||
              message.text.length > 4096 ||
              message.from.is_bot
            ) {
              return { update_id };
            }
            return { update_id, message: { chat: message.chat, from: message.from, text: message.text } };
          },
        ) as T;
      }
      return data.result as T;
    } catch {
      if (isPoll && !opts?.signal?.aborted && !unavailable) {
        unavailable = true;
        safeLog("polling unavailable");
      }
      throw new Error("Telegram request failed");
    }
  }

  async function reply(
    text: string,
    replyMarkup?: Record<string, unknown>,
  ): Promise<number | undefined> {
    const compact = text.replaceAll(botToken, "[已隐藏]").trim();
    let remaining = compact || "本轮没有文本回复。";
    let lastMessageId: number | undefined;
    try {
      while (remaining) {
        let end = remaining.length;
        if (end > 3000) {
          const newline = remaining.lastIndexOf("\n", 3000);
          end = newline >= 1000 ? newline : 3000;
          if (/^[\uDC00-\uDFFF]$/u.test(remaining[end] ?? "")) --end;
        }
        const chunk = remaining.slice(0, end);
        remaining = remaining.slice(end).trimStart();
        const sent = await call<{ message_id: number }>("sendMessage", {
          chat_id: allowedUserId,
          text: chunk,
          link_preview_options: { is_disabled: true },
          ...(remaining === "" && replyMarkup ? { reply_markup: replyMarkup } : {}),
        });
        lastMessageId = sent.message_id;
      }
    } catch {
      safeLog("delivery failed");
    }
    return lastMessageId;
  }

  let abortTurn: (() => void) | undefined;
  let stopRequested = false;
  let failure = false;
  let shuttingDown = false;
  let pending = false;
  let finalText = "";
  let agentTurns = 0;
  let searchCalls = 0;
  let fastSearchedThisTurn = false;
  let searchReport = "";
  const inspectedCandidates = new Set<string>();
  let haltText = "";
  let stagedSave: SavePreview | undefined;
  let saveError = "";
  let saveInProgress = false;
  let activeCard:
    | {
        nonce: string;
        session: string;
        candidates: string[];
        categories: Record<string, LibraryCategory | undefined>;
        titles: Record<string, string>;
        expires: number;
        messageId: number;
      }
    | undefined;
  let categoryCard:
    | {
        nonce: string;
        session: string;
        candidateId: string;
        title: string;
        expires: number;
        messageId: number;
      }
    | undefined;
  let cardResult: SearchResult | undefined;
  let recommendedPicks: RecommendedPick[] | undefined;
  const knownSessions = new Map<string, string[]>();
  let lastSearch:
    | { session: string; candidates: string[]; summary: string; years: Record<string, unknown> }
    | undefined;
  let startDeadline: ReturnType<typeof setTimeout> | undefined;
  let runDeadline: ReturnType<typeof setTimeout> | undefined;
  let recoveryDeadline: ReturnType<typeof setTimeout> | undefined;
  let activity: Activity | undefined;
  const menuController = new AbortController();
  let menuRetry: ReturnType<typeof setTimeout> | undefined;

  async function registerMenu(attempt = 1): Promise<void> {
    const opts = { signal: menuController.signal };
    try {
      await call(
        "setMyCommands",
        { scope: { type: "chat", chat_id: allowedUserId }, commands: commandMenu },
        opts,
      );
      await call(
        "setChatMenuButton",
        { chat_id: allowedUserId, menu_button: { type: "commands" } },
        opts,
      );
      safeLog("commands registered");
    } catch {
      if (menuController.signal.aborted) return;
      if (attempt < 3) {
        menuRetry = setTimeout(() => {
          void registerMenu(attempt + 1);
        }, 5_000 * attempt);
      } else {
        safeLog("command registration failed");
      }
    }
  }

  function startActivity(): void {
    const current: Activity = { controller: new AbortController(), progressShown: false };
    activity = current;
    const pulse = () => {
      if (current.controller.signal.aborted || current.typingRequest) return;
      current.typingRequest = call(
        "sendChatAction",
        { chat_id: allowedUserId, action: "typing" },
        { signal: current.controller.signal },
      )
        .catch(() => {})
        .finally(() => {
          current.typingRequest = undefined;
        });
    };
    pulse();
    current.typingTimer = setInterval(pulse, 4_000);
  }

  function stopActivity(): void {
    if (!activity) return;
    clearInterval(activity.typingTimer);
    clearTimeout(activity.progressTimer);
    activity.controller.abort();
    activity = undefined;
  }

  function clearDeadlines(): void {
    clearTimeout(startDeadline);
    clearTimeout(runDeadline);
    clearTimeout(recoveryDeadline);
    startDeadline = runDeadline = recoveryDeadline = undefined;
  }

  function recover(ctx: Parameters<Polling["dispatch"]>[1]): void {
    if (!pending || shuttingDown) return;
    stopActivity();
    clearDeadlines();
    void reply(haltText || serviceOffline).finally(() =>
      ctx.ui.notify("PI_PERSONAL_RECOVER_RUNTIME", "error"),
    );
  }

  function haltAgent(ctx: Parameters<Polling["dispatch"]>[1], message: string): void {
    if (haltText || !pending) return;
    haltText = message;
    stopActivity();
    abortTurn?.();
    recoveryDeadline = setTimeout(() => recover(ctx), stopGraceMs);
  }

  function scheduleSearchProgress(current: Activity): void {
    if (current.progressShown || current.progressTimer) return;
    current.progressTimer = setTimeout(() => {
      current.progressTimer = undefined;
      if (current.controller.signal.aborted) return;
      current.progressShown = true;
      void call(
        "sendMessage",
        { chat_id: allowedUserId, text: "正在检索网盘，请稍候。" },
        { signal: current.controller.signal },
      ).catch(() => {});
    }, 2_200);
  }

  function rememberSearch(result: SearchResult): void {
    if (!result.ok || typeof result.session_id !== "string" || !/^sess_[0-9a-f]{8}$/u.test(result.session_id)) {
      return;
    }
    const ids = result.candidates
      .map(({ id }) => id)
      .filter((id) => /^c[1-9]\d{0,4}$/u.test(id));
    const existingIds = knownSessions.get(result.session_id) ?? [];
    knownSessions.set(result.session_id, [...new Set([...existingIds, ...ids])]);
    if (knownSessions.size > 30) {
      const oldest = knownSessions.keys().next().value;
      if (oldest) knownSessions.delete(oldest);
    }
    const years: Record<string, unknown> =
      lastSearch?.session === result.session_id ? { ...lastSearch.years } : {};
    const summary = result.candidates
      .map((item) => {
        years[item.id] = item.media.year;
        const drive = item.drive === "baidu" ? "百度" : "夸克";
        return `${item.id}(${drive}/${item.media.resolution || "未知"}/${item.title.slice(0, 24)})`;
      })
      .join("、");
    lastSearch = { session: result.session_id, candidates: ids, summary, years };
  }

  function clearSaveCard(): void {
    const previous = activeCard;
    activeCard = undefined;
    if (previous) {
      void call("editMessageReplyMarkup", {
        chat_id: allowedUserId,
        message_id: previous.messageId,
        reply_markup: { inline_keyboard: [] },
      }).catch(() => {});
    }
    const prevCategory = categoryCard;
    categoryCard = undefined;
    if (prevCategory) {
      void call("editMessageReplyMarkup", {
        chat_id: allowedUserId,
        message_id: prevCategory.messageId,
        reply_markup: { inline_keyboard: [] },
      }).catch(() => {});
    }
  }

  async function runConfirmedSave(plan: SavePreview): Promise<void> {
    saveInProgress = true;
    startActivity();
    let message: string;
    try {
      message = await executeConfirmedSave(plan);
    } catch {
      message = `转存结果暂无法确认，请先查看 ${plan.dest}。`;
    }
    stopActivity();
    if (!shuttingDown) await reply(message);
    saveInProgress = false;
  }

  async function directSaveFromCard(
    candidateId: string,
    sessionId: string,
    category: LibraryCategory,
    rawTitle: string,
  ): Promise<void> {
    saveInProgress = true;
    startActivity();
    try {
      const rename = defaultRename(rawTitle, lastSearch?.years[candidateId]);
      const preview = await previewSave({
        candidate_id: candidateId,
        session_id: sessionId,
        category,
        ...(rename ? { rename } : {}),
      });
      if (!preview.ok) {
        stopActivity();
        await reply(`无法预演转存（${preview.error}）。可以直接回复「存 ${candidateId} 到${category}」重试。`);
        saveInProgress = false;
        return;
      }
      const message = await executeConfirmedSave(preview.plan);
      stopActivity();
      if (!shuttingDown) await reply(message);
    } catch {
      stopActivity();
      if (!shuttingDown) await reply(`转存未能完成，请稍后查看网盘或回复「存 ${candidateId}」重试。`);
    } finally {
      saveInProgress = false;
    }
  }

  async function sendUnifiedResult(
    textBody: string,
    result?: SearchResult,
    picks?: RecommendedPick[],
  ): Promise<void> {
    const nonce = randomBytes(8).toString("hex");
    const card = result ? buildSaveCard(result, nonce, picks) : undefined;
    clearSaveCard();
    if (!card) {
      await reply(textBody);
      return;
    }
    const combined = [textBody, card.text].filter(Boolean).join("\n\n");
    const messageId = await reply(combined, card.reply_markup);
    if (messageId !== undefined && Number.isSafeInteger(messageId)) {
      activeCard = {
        nonce,
        session: card.session,
        candidates: card.candidates,
        categories: card.categories,
        titles: card.titles,
        messageId,
        expires: Date.now() + 10 * 60_000,
      };
    }
  }

  const dispatch: Polling["dispatch"] = async (messages, ctx) => {
    const message = messages[0];
    if (!message) return;
    const callback = callbackMessages.get(message);
    if (callback) {
      if (pending || saveInProgress || !ctx.isIdle()) {
        void call("answerCallbackQuery", {
          callback_query_id: callback.id,
          text: "还有请求正在处理，请稍后再点。",
        }).catch(() => {});
        return;
      }
      const panMatch = /^pan:([a-f0-9]{16}):(c[1-9]\d{0,4})$/u.exec(callback.data);
      if (panMatch && activeCard && Date.now() < activeCard.expires && activeCard.nonce === panMatch[1] && activeCard.messageId === callback.messageId && activeCard.candidates.includes(panMatch[2])) {
        const candidateId = panMatch[2];
        const session = activeCard.session;
        const category = activeCard.categories[candidateId];
        const title = activeCard.titles[candidateId] || "";
        clearSaveCard();
        void call("answerCallbackQuery", {
          callback_query_id: callback.id,
          text: category ? `正在转存 ${candidateId} 到${category}` : `已选 ${candidateId}，请选择分类`,
        }).catch(() => {});
        if (category) {
          await directSaveFromCard(candidateId, session, category, title);
          return;
        }
        const catNonce = randomBytes(8).toString("hex");
        const sent = await call<{ message_id: number }>("sendMessage", {
          chat_id: allowedUserId,
          text: `已选择 ${candidateId}（${session}），请点选入库分类：`,
          reply_markup: {
            inline_keyboard: [
              (["电影", "电视剧", "动漫", "综艺"] as const).map((cat) => ({
                text: cat,
                callback_data: `cat:${catNonce}:${candidateId}:${cat}`,
              })),
            ],
          },
        }).catch(() => undefined);
        if (sent && Number.isSafeInteger(sent.message_id)) {
          categoryCard = {
            nonce: catNonce,
            session,
            candidateId,
            title,
            messageId: sent.message_id,
            expires: Date.now() + 10 * 60_000,
          };
        }
        return;
      }

      const catMatch = /^cat:([a-f0-9]{16}):(c[1-9]\d{0,4}):(电影|电视剧|动漫|综艺)$/u.exec(callback.data);
      if (catMatch && categoryCard && Date.now() < categoryCard.expires && categoryCard.nonce === catMatch[1] && categoryCard.messageId === callback.messageId && categoryCard.candidateId === catMatch[2]) {
        const session = categoryCard.session;
        const title = categoryCard.title;
        clearSaveCard();
        void call("answerCallbackQuery", {
          callback_query_id: callback.id,
          text: `正在转存 ${catMatch[2]} 到${catMatch[3]}`,
        }).catch(() => {});
        await directSaveFromCard(catMatch[2], session, catMatch[3] as LibraryCategory, title);
        return;
      }

      void call("answerCallbackQuery", {
        callback_query_id: callback.id,
        text: "此卡片已失效，请选用最新搜索结果。",
      }).catch(() => {});
      return;
    }

    const input = message.text?.trim();
    if (!input) return;

    let prompt = input;
    let fastSearchInput: PanSearchInput | undefined;
    const commandInput =
      /^(?:停|停了吧|停一下|停下|停吧|停止(?:吧|当前(?:任务|请求))?|取消(?:吧|当前(?:任务|请求))?|别搜了|不用搜了|stop)[。！! ]*$/iu.test(
        input,
      )
        ? "/stop"
        : input;

    if (commandInput.startsWith("/")) {
      const parsed = /^\/([a-z0-9_]+)(?:@\w+)?(?:\s+([\s\S]*))?$/i.exec(commandInput);
      const name = parsed?.[1].toLowerCase();
      const args = parsed?.[2]?.trim() ?? "";
      if (name === "start" && !args) {
        await reply(helpText);
        return;
      }
      if (!name || !Object.hasOwn(commands, name)) {
        await reply("无法识别此命令。发送 /help 查看帮助。");
        return;
      }
      if (name !== "search" && args) {
        await reply(`用法 /${name}`);
        return;
      }
      switch (name) {
        case "help":
          await reply(helpText);
          return;
        case "status":
          await reply(
            saveInProgress
              ? "网盘正在处理已确认的转存。"
              : pending || !ctx.isIdle()
                ? "个人助手正在处理请求。"
                : "个人助手在线。",
          );
          return;
        case "stop": {
          const hadSelection = Boolean(activeCard || categoryCard);
          clearSaveCard();
          if (saveInProgress) {
            await reply("转存已提交网盘处理，请等待结果。");
            return;
          }
          if (pending) {
            stopRequested = true;
            haltAgent(ctx, "本轮已停止。");
          }
          await reply(
            pending ? "已请求停止。" : hadSelection ? "已取消本次转存选择。" : "当前没有正在处理的请求。",
          );
          return;
        }
        case "search": {
          const { type, rest } = parseMediaTypeHint(args);
          const keyword = searchKeyword(rest);
          if (!keyword) {
            await reply("用法 /search 片名（最多 100 字）");
            return;
          }
          fastSearchInput = { keyword, type, drive: "all", limit: 5 };
          break;
        }
        case "health":
          prompt = healthPrompt;
          break;
      }
    } else {
      fastSearchInput = extractFastSearch(input);
    }

    if (pending || saveInProgress || !ctx.isIdle()) {
      await reply("正在处理上一条消息，请稍后再发。");
      return;
    }

    stagedSave = undefined;
    saveError = "";
    pending = true;
    stopRequested = false;
    failure = false;
    finalText = "";
    agentTurns = searchCalls = 0;
    fastSearchedThisTurn = false;
    searchReport = haltText = "";
    cardResult = undefined;
    recommendedPicks = undefined;
    inspectedCandidates.clear();
    startActivity();

    if (fastSearchInput) {
      if (activity) scheduleSearchProgress(activity);
      const fastResult = await searchPan(fastSearchInput, activity?.controller.signal);
      if (activity?.progressTimer) {
        clearTimeout(activity.progressTimer);
        activity.progressTimer = undefined;
      }
      if (stopRequested || shuttingDown) {
        clearDeadlines();
        stopActivity();
        pending = false;
        if (!shuttingDown) await reply("本轮已停止。");
        return;
      }
      if (!fastResult.ok || !fastResult.candidates.length) {
        clearDeadlines();
        stopActivity();
        pending = false;
        await reply(formatSearch(fastResult));
        return;
      }
      fastSearchedThisTurn = true;
      searchCalls = 1;
      searchReport = formatSearch(fastResult);
      rememberSearch(fastResult);
      cardResult = fastResult;
      prompt = [
        `用户搜索了「${fastSearchInput.keyword}」，以下是已验活的候选（会话 ${fastResult.session_id}）：`,
        compactCandidatesForModel(fastResult),
        "请完成两件事：1) 调用一次 pan_recommend_card 选出你最推荐的 Top 3（附简短推荐理由和分类）；2) 用 1-3 句纯文本给出核心版本推荐对比即可，不要重列全部候选清单。",
      ].join("\n");
    } else if (commandInput !== "/health") {
      const recent = lastSearch
        ? `\n[当前最近搜索会话 ${lastSearch.session}，候选：${lastSearch.summary}]`
        : "";
      prompt = `${prompt}${recent}`;
    }

    startDeadline = setTimeout(() => recover(ctx), startLimitMs);
    runDeadline = setTimeout(
      () => haltAgent(ctx, searchReport || "本轮处理超时，已停止。可以稍后重试。"),
      agentLimitMs,
    );
    try {
      pi.sendUserMessage(prompt, { expandPromptTemplates: true });
    } catch {
      pending = false;
      clearDeadlines();
      stopActivity();
      await reply(serviceOffline);
    }
  };

  pi.on("session_start", (_event, ctx) => {
    if (
      JSON.stringify([...pi.getActiveTools()].sort()) !== JSON.stringify(expectedTools) ||
      ctx.model?.provider !== "pool" ||
      ctx.model.id !== "gpt-6.2-sol" ||
      !["vps-health", "pan-media-manager"].every((skill) =>
        pi.getCommands().some(({ name, source }) => name === `skill:${skill}` && source === "skill"),
      )
    ) {
      ctx.ui.notify("PI_PERSONAL_INVALID_RUNTIME", "error");
    } else {
      ctx.ui.notify("PI_PERSONAL_READY", "info");
      void registerMenu();
      void warmPanWorker();
    }
  });

  pi.on("agent_start", (_event, ctx) => {
    if (!pending) return;
    clearTimeout(startDeadline);
    abortTurn = () => ctx.abort();
    if (stopRequested) abortTurn();
  });

  pi.on("turn_start", (_event, ctx) => {
    if (pending && ++agentTurns > agentTurnLimit) {
      haltAgent(ctx, searchReport || "本轮调用次数已达上限，已停止。可以把请求拆开再试。");
    }
  });

  pi.on("tool_call", (event, ctx) => {
    if (!pending) return;
    if (event.toolName === "pan_save_preview") {
      const sid = String(event.input.session_id || "");
      const cid = String(event.input.candidate_id || "");
      const known = knownSessions.get(sid);
      if (!known) return { block: true, reason: "请使用本轮或最近一次真实搜索会话 ID。" };
      if (!known.includes(cid)) return { block: true, reason: `候选 ${cid} 不在会话 ${sid} 中。` };
      if (stagedSave) return { block: true, reason: "该转存已有预演，结束本轮。", terminate: true };
    }
    if (event.toolName === "pan_search") {
      if (fastSearchedThisTurn) {
        return { block: true, reason: "本轮已完成网盘检索，请直接调用 pan_recommend_card 并总结。" };
      }
      if (++searchCalls > 1) {
        haltAgent(ctx, searchReport || "本轮已检索。可以另发消息继续。");
        return { block: true, terminate: true, reason: "请使用已返回的结果。" };
      }
    }
    if (event.toolName === "pan_inspect") {
      const { candidate_id, session_id, sub_dir } = event.input;
      const key = JSON.stringify([session_id, candidate_id, sub_dir]);
      if (inspectedCandidates.has(key) || inspectedCandidates.size >= 3) {
        haltAgent(ctx, searchReport || "本轮候选检查已达上限，可以指定要继续查看的目录。");
        return { block: true, terminate: true, reason: "请汇报已检查的内容。" };
      }
      inspectedCandidates.add(key);
    }
  });

  pi.on("tool_execution_start", ({ toolName, toolCallId }) => {
    const current = activity;
    if (toolName !== "pan_search" || !current || current.progressShown || current.progressTimer) return;
    current.searchToolId = toolCallId;
    scheduleSearchProgress(current);
  });

  pi.on("tool_execution_end", ({ toolCallId, toolName, result }) => {
    const textPart = result?.content?.find?.((part: { type: string }) => part.type === "text")?.text;
    if (pending && toolName === "pan_save_preview" && !haltText && textPart) {
      try {
        const output = JSON.parse(textPart);
        if (output.ok && output.plan) stagedSave ??= output.plan;
        else if (typeof output.error === "string" && /^[A-Z_]{1,64}$/u.test(output.error)) {
          saveError = output.error;
        }
      } catch {
        // Ignore unstructured tool failures.
      }
    }
    if (pending && toolName === "pan_recommend_card" && !haltText && textPart) {
      try {
        const output = JSON.parse(textPart);
        if (output.ok && Array.isArray(output.picks)) {
          recommendedPicks = output.picks;
        }
      } catch {
        // Ignore malformed recommendation payload.
      }
    }
    if (pending && toolName === "pan_search" && !haltText && textPart) {
      try {
        const output: SearchResult = JSON.parse(textPart);
        searchReport = formatSearch(output);
        rememberSearch(output);
        if (output.ok) cardResult = output;
      } catch {
        // Ignore non-JSON tool failure.
      }
    }
    if (!activity || activity.searchToolId !== toolCallId) return;
    clearTimeout(activity.progressTimer);
    activity.progressTimer = undefined;
    activity.searchToolId = undefined;
  });

  pi.on("agent_end", (event) => {
    if (!pending) return;
    const assistant = event.messages.findLast((message) => message.role === "assistant");
    if (!assistant || assistant.role !== "assistant") {
      failure = true;
      return;
    }
    failure = assistant.stopReason === "error";
    finalText =
      assistant.stopReason === "aborted"
        ? "本轮已停止。"
        : assistant.content
            .filter((part) => part.type === "text")
            .map((part) => part.text)
            .join("\n");
  });

  pi.on("agent_settled", async () => {
    if (!pending || shuttingDown) return;
    const plan = stopRequested ? undefined : stagedSave;
    const result = stopRequested ? undefined : cardResult;
    const picks = stopRequested ? undefined : recommendedPicks;
    const answer = stopRequested
      ? "本轮已停止。"
      : saveError
        ? `无法预演转存（${saveError}）。可以核对候选编号和会话后重试。`
        : haltText ||
          [failure ? "" : finalText.trim(), searchReport].filter(Boolean).join("\n\n") ||
          serviceOffline;
    clearDeadlines();
    abortTurn = undefined;
    stopActivity();
    if (plan) {
      pending = false;
      clearSaveCard();
      await runConfirmedSave(plan);
      return;
    }
    try {
      await sendUnifiedResult(answer, result, picks);
    } finally {
      pending = false;
    }
  });

  pi.on("session_shutdown", () => {
    shuttingDown = true;
    clearDeadlines();
    stopActivity();
    stopPanWorker();
    clearTimeout(menuRetry);
    menuController.abort();
  });

  createPolling({ pi, config, api: { call } as Polling["api"], dispatch });
}
