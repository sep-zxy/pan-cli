import { randomBytes } from "node:crypto";
import { readFile, rename, writeFile } from "node:fs/promises";
import { homedir } from "node:os";
import { join } from "node:path";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import {
  executeConfirmedSave,
  getResearchArtifact,
  previewSave,
  stopPanWorker,
  warmPanWorker,
  type LibraryCategory,
  type PanSearchResult,
  type RecommendedPick,
  type SavePreview,
} from "./business-tools.ts";
import { createPolling } from "./node_modules/@qusic/pi-telegram/src/polling.ts";

type Polling = Parameters<typeof createPolling>[0];
const expectedTools = [
  "pan_inspect",
  "pan_ls",
  "pan_research",
  "pan_save_preview",
  "vps_status",
];
const serviceOffline = "服务暂时不可用，请稍后再试。";
const healthPrompt = "/skill:vps-health 请巡检当前 VPS 并给出简报。";
const compactPercentThreshold = 65;
const compactTokenThreshold = 130_000;
const compactInstructions = [
  "请高保真压缩对话历史，务必完整保留以下信息：",
  "1) 用户的长期偏好（网盘偏好、画质偏好、影视库分类习惯）；",
  "2) 最近几次检索过的作品名称、纠偏后的真实片名、对应的 session_id、关键候选编号 cN 与核心规格结论；",
  "3) 尚未完成或用户刚提出的追问、待转存目标与上下文指代关系。",
  "丢弃中间过程里的冗长调试描述与无关寒暄。",
].join("\n");

const commands = {
  help: "查看操作说明",
  search: "搜索百度和夸克网盘，命令后加片名",
  compact: "整理压缩当前对话记忆",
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
  "**可以直接用自然语言连续对话：**",
  "- 找片：「想看关于我转生变成史莱姆这档事 苍海之泪」「把转身改成转生搜一下」",
  "- 转存：出结果后点推荐卡片按钮，或发「存第一个」「把推荐的第一个存到动漫」「存 `c3`」",
  "",
  "**快捷命令：**",
  "- `/search 片名` · 搜索百度和夸克网盘",
  "- `/compact` · 整理压缩对话记忆",
  "- `/health` · 查看 VPS 和 Pool 健康状态",
  "- `/status` · 查看助手是否在线",
  "- `/stop` · 停止当前请求",
].join("\n");

type SearchResult = PanSearchResult;
const startLimitMs = 15_000;
const agentLimitMs = 210_000;
const stopGraceMs = 8_000;
const agentTurnLimit = 7;

function escapeHtml(value: string): string {
  return value.replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;");
}

function escapeAttr(value: string): string {
  return escapeHtml(value).replaceAll('"', "&quot;");
}

function formatInlineMarkdown(raw: string): string {
  const placeholders: string[] = [];
  const hold = (html: string) => {
    const idx = placeholders.length;
    placeholders.push(html);
    return `\u0000${idx}\u0000`;
  };

  let text = raw.replace(/`([^`\n]+)`/g, (_m, code: string) =>
    hold(`<code>${escapeHtml(code)}</code>`),
  );
  text = text.replace(/\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/g, (_m, label: string, href: string) =>
    hold(`<a href="${escapeAttr(href)}">${escapeHtml(label)}</a>`),
  );
  text = escapeHtml(text);
  text = text.replace(/\*\*([^*\n]+?)\*\*/g, "<b>$1</b>");
  text = text.replace(/__([^_\n]+?)__/g, "<b>$1</b>");
  text = text.replace(/~~([^~\n]+?)~~/g, "<s>$1</s>");
  text = text.replace(/(^|[^\w*])\*([^*\n]+?)\*(?!\*)/g, "$1<i>$2</i>");

  return text.replace(/\u0000(\d+)\u0000/g, (_m, idx: string) => placeholders[Number(idx)] ?? "");
}

export function markdownToTelegramHtml(input: string): string {
  const blocks: string[] = [];
  const holdBlock = (html: string) => {
    const idx = blocks.length;
    blocks.push(html);
    return `\u0001${idx}\u0001`;
  };

  const normalized = input.replace(/\r\n?/g, "\n");
  const withCodeBlocks = normalized.replace(
    /```([a-zA-Z0-9_+-]*)\n?([\s\S]*?)```/g,
    (_m, _lang: string, code: string) => holdBlock(`<pre><code>${escapeHtml(code.replace(/\n+$/, ""))}</code></pre>`),
  );

  const lines = withCodeBlocks.split("\n");
  const out: string[] = [];
  let quoteLines: string[] = [];
  const flushQuote = () => {
    if (!quoteLines.length) return;
    out.push(`<blockquote>${quoteLines.map(formatInlineMarkdown).join("\n")}</blockquote>`);
    quoteLines = [];
  };

  for (const line of lines) {
    const placeholderMatch = /^\u0001(\d+)\u0001$/u.exec(line.trim());
    if (placeholderMatch) {
      flushQuote();
      out.push(blocks[Number(placeholderMatch[1])] ?? "");
      continue;
    }
    const quoteMatch = /^>\s?(.*)$/.exec(line);
    if (quoteMatch) {
      quoteLines.push(quoteMatch[1]);
      continue;
    }
    flushQuote();
    const headingMatch = /^#{1,6}\s+(.+)$/.exec(line);
    if (headingMatch) {
      out.push(`<b>${formatInlineMarkdown(headingMatch[1])}</b>`);
      continue;
    }
    const bulletMatch = /^(\s*)[-*]\s+(.+)$/.exec(line);
    if (bulletMatch) {
      const indent = bulletMatch[1].length >= 2 ? "   " : "";
      out.push(`${indent}• ${formatInlineMarkdown(bulletMatch[2])}`);
      continue;
    }
    out.push(formatInlineMarkdown(line));
  }
  flushQuote();

  return out
    .join("\n")
    .replace(/\u0001(\d+)\u0001/g, (_m, idx: string) => blocks[Number(idx)] ?? "");
}

function formatSearch(result: SearchResult): string {
  if (!result.ok) {
    if (result.error === "CLI_TIMEOUT") return "网盘搜索超时了，可以稍后再试。";
    if (result.error === "QUARK_COOKIE_EXPIRED") return "夸克登录已失效，需要在管理端重新授权。";
    if (result.error === "BDPAN_NOT_AUTHENTICATED") return "百度网盘需要重新授权。";
    return `这次没能完成网盘搜索（${result.error}）。`;
  }
  const riskLabels: Record<string, string> = {
    CONTAINS_AD_FILES: "含广告文件（转存自动清理）",
    SUSPECTED_OBFUSCATED_NAME: "疑似文件名混淆",
    ENCRYPTED_ARCHIVE: "加密压缩包",
    SUBDIR_ONLY_NEEDS_INSPECT: "根目录仅文件夹",
  };
  const lines = result.candidates.map((item, index) => {
    const drive = item.drive === "baidu" ? "百度" : item.drive === "quark" ? "夸克" : "网盘";
    const specParts = [
      item.media.resolution,
      item.media.source,
      ...item.media.dynamic_range,
      item.media.codec,
      ...item.media.subtitle,
      item.size && item.size !== "0 B" ? item.size : "",
    ].filter(Boolean);
    const specText = specParts.join(" · ") || "规格待核对";
    const safeTitle = (item.title || "未命名分享").replaceAll("`", "'");

    const videos = item.files_preview.filter((f) => f.is_video === true && f.name);
    const firstFile = videos[0]?.name || item.files_preview[0]?.name;
    const countSuffix =
      typeof item.video_count === "number" && item.video_count > 0
        ? `（${item.video_count} 个视频）`
        : item.has_subdirs
          ? "（含子目录）"
          : "";
    const fileLine = firstFile
      ? `   文件：\`${firstFile.replaceAll("`", "'")}\`${countSuffix}`
      : countSuffix
        ? `   文件：${countSuffix.replace(/[（）]/g, "")}`
        : "";

    const risks = item.warnings.map((warning) => riskLabels[warning] ?? warning).join("、");
    const linkLine = item.share_url
      ? `   链接：[打开分享](${item.share_url})${item.passcode ? ` · 提取码 \`${item.passcode}\`` : ""}`
      : "";

    return [
      `${index + 1}. **[${drive}] \`${item.id}\`** ｜ **${specText}**`,
      `   片名：${safeTitle}`,
      fileLine,
      risks ? `   注意：⚠️ ${risks}` : "",
      linkLine,
    ]
      .filter(Boolean)
      .join("\n");
  });
  const totalHits = result.slot_stats.reduce(
    (sum, s) => sum + (typeof s.count === "number" ? s.count : 0),
    0,
  );
  return [
    lines.length ? `**📦 全部候选（共 ${lines.length} 条）**` : "本批没有验活候选。",
    ...lines,
    result.session_id
      ? `会话 \`${result.session_id}\`${totalHits ? `（源站共命中 ${totalHits} 条）` : ""} · 可点下方按钮转存，或直接发「存 \`c1\`」「看 \`c2\` 文件」。`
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
      if (
        /^c[1-9]\d{0,4}$/u.test(candidate.id) &&
        (candidate.drive === "baidu" || candidate.drive === "quark")
      ) {
        chosen.push({ candidate });
      }
    }
  }
  if (!chosen.length) return;

  const lines = chosen.map(({ candidate, reason }, index) => {
    const drive = candidate.drive === "baidu" ? "百度" : "夸克";
    const title = Array.from((candidate.title || "未命名分享").replaceAll("`", "'"))
      .slice(0, 48)
      .join("");
    const spec = [
      candidate.media.resolution,
      ...candidate.media.dynamic_range,
      candidate.media.source,
      candidate.size && candidate.size !== "0 B" ? candidate.size : "",
    ]
      .filter(Boolean)
      .join(" · ");
    const header = `**${index + 1}. [${drive}] \`${candidate.id}\`**${spec ? ` ｜ **${spec}**` : ""}`;
    return reason ? `${header}\n${title}\n> ${reason}` : `${header}\n${title}`;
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
      `**🏆 AI 推荐 Top ${chosen.length}**（\`${result.session_id}\`）`,
      "",
      lines.join("\n\n"),
      "",
      "点下方按钮直接转存，也可发自然语言指定任意候选（如「存 `c4` 到电影」）。",
    ].join("\n"),
    reply_markup: {
      inline_keyboard: chosen.map(({ candidate }, index) => {
        const drive = candidate.drive === "baidu" ? "百度" : "夸克";
        const spec = [
          candidate.media.resolution,
          candidate.size && candidate.size !== "0 B" ? candidate.size : "",
        ]
          .filter(Boolean)
          .join(" ");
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
        if (end > 2600) {
          const para = remaining.lastIndexOf("\n\n", 2600);
          const newline = remaining.lastIndexOf("\n", 2600);
          end = para >= 800 ? para : newline >= 800 ? newline : 2600;
          if (/^[\uDC00-\uDFFF]$/u.test(remaining[end] ?? "")) --end;
        }
        const chunk = remaining.slice(0, end);
        remaining = remaining.slice(end).trimStart();
        const extraMarkup = remaining === "" && replyMarkup ? { reply_markup: replyMarkup } : {};
        const html = markdownToTelegramHtml(chunk);
        let sent: { message_id: number };
        try {
          sent = await call<{ message_id: number }>("sendMessage", {
            chat_id: allowedUserId,
            text: html,
            parse_mode: "HTML",
            link_preview_options: { is_disabled: true },
            ...extraMarkup,
          });
        } catch {
          sent = await call<{ message_id: number }>("sendMessage", {
            chat_id: allowedUserId,
            text: chunk,
            link_preview_options: { is_disabled: true },
            ...extraMarkup,
          });
        }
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
  let compacting = false;
  let finalText = "";
  let agentTurns = 0;
  let researchCalls = 0;
  let researchedThisTurn = false;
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
  const candidateYears: Record<string, unknown> = {};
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
        { chat_id: allowedUserId, text: "正在并行检索百度与夸克并核验包内文件，请稍候。" },
        { signal: current.controller.signal },
      ).catch(() => {});
    }, 3_000);
  }

  function rememberSearch(result: SearchResult): void {
    if (
      !result.ok ||
      typeof result.session_id !== "string" ||
      !/^sess_[0-9a-f]{8}$/u.test(result.session_id)
    ) {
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
    for (const item of result.candidates) {
      candidateYears[item.id] = item.media.year;
    }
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
      const rename = defaultRename(rawTitle, candidateYears[candidateId]);
      const preview = await previewSave({
        candidate_id: candidateId,
        session_id: sessionId,
        category,
        ...(rename ? { rename } : {}),
      });
      if (!preview.ok) {
        stopActivity();
        await reply(
          `无法预演转存（${preview.error}）。可以直接回复「存 ${candidateId} 到${category}」重试。`,
        );
        saveInProgress = false;
        return;
      }
      const message = await executeConfirmedSave(preview.plan);
      stopActivity();
      if (!shuttingDown) await reply(message);
    } catch {
      stopActivity();
      if (!shuttingDown) {
        await reply(`转存未能完成，请稍后查看网盘或回复「存 ${candidateId}」重试。`);
      }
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

  function triggerCompaction(
    ctx: Parameters<Polling["dispatch"]>[1],
    manual = false,
  ): boolean {
    if (compacting) return false;
    const usage = ctx.getContextUsage();
    const shouldCompact =
      manual ||
      (usage !== undefined &&
        ((usage.percent !== null && usage.percent >= compactPercentThreshold) ||
          (usage.tokens !== null && usage.tokens >= compactTokenThreshold)));
    if (!shouldCompact) return false;
    compacting = true;
    process.stderr.write(
      `Context compaction triggered (manual=${manual}, tokens=${usage?.tokens ?? "unknown"}, percent=${usage?.percent ?? "unknown"})\n`,
    );
    ctx.compact({
      customInstructions: compactInstructions,
      onComplete: (result) => {
        compacting = false;
        process.stderr.write(`Context compacted (tokensBefore=${result.tokensBefore})\n`);
        if (manual && !shuttingDown) {
          void reply(`已完成记忆压缩（压缩前约 ${result.tokensBefore} tokens）。`);
        }
      },
      onError: (err) => {
        compacting = false;
        process.stderr.write(`Context compaction error: ${err.message}\n`);
        if (manual && !shuttingDown) {
          void reply("当前对话较短或暂无需压缩，记忆已保持。");
        }
      },
    });
    return true;
  }

  const dispatch: Polling["dispatch"] = async (messages, ctx) => {
    const message = messages[0];
    if (!message) return;
    const callback = callbackMessages.get(message);
    if (callback) {
      if (pending || saveInProgress || compacting || !ctx.isIdle()) {
        void call("answerCallbackQuery", {
          callback_query_id: callback.id,
          text: "还有请求正在处理，请稍后再点。",
        }).catch(() => {});
        return;
      }
      const panMatch = /^pan:([a-f0-9]{16}):(c[1-9]\d{0,4})$/u.exec(callback.data);
      if (
        panMatch &&
        activeCard &&
        Date.now() < activeCard.expires &&
        activeCard.nonce === panMatch[1] &&
        activeCard.messageId === callback.messageId &&
        activeCard.candidates.includes(panMatch[2])
      ) {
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

      const catMatch = /^cat:([a-f0-9]{16}):(c[1-9]\d{0,4}):(电影|电视剧|动漫|综艺)$/u.exec(
        callback.data,
      );
      if (
        catMatch &&
        categoryCard &&
        Date.now() < categoryCard.expires &&
        categoryCard.nonce === catMatch[1] &&
        categoryCard.messageId === callback.messageId &&
        categoryCard.candidateId === catMatch[2]
      ) {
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
        case "status": {
          const usage = ctx.getContextUsage();
          const memInfo =
            usage?.percent !== null && usage?.percent !== undefined
              ? `（当前记忆占用 ${usage.percent.toFixed(1)}%）`
              : "";
          await reply(
            saveInProgress
              ? "网盘正在处理已确认的转存。"
              : compacting
                ? "正在整理压缩对话记忆。"
                : pending || !ctx.isIdle()
                  ? "个人助手正在处理请求。"
                  : `个人助手在线${memInfo}。`,
          );
          return;
        }
        case "compact": {
          if (pending || saveInProgress || compacting || !ctx.isIdle()) {
            await reply("当前有任务正在执行，请稍后再试 /compact。");
            return;
          }
          if (triggerCompaction(ctx, true)) {
            await reply("已开始压缩对话记忆，保留关键上下文，请稍候。");
          } else {
            await reply("当前已经在压缩中。");
          }
          return;
        }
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
        case "search":
          if (!args) {
            await reply("用法 /search 片名");
            return;
          }
          prompt = `请调用 pan_research 搜索影视资源：${args}`;
          break;
        case "health":
          prompt = healthPrompt;
          break;
      }
    }

    if (pending || saveInProgress || compacting || !ctx.isIdle()) {
      await reply(compacting ? "正在整理对话记忆，请稍等几秒再发。" : "正在处理上一条消息，请稍后再发。");
      return;
    }

    stagedSave = undefined;
    saveError = "";
    pending = true;
    stopRequested = false;
    failure = false;
    finalText = "";
    agentTurns = researchCalls = 0;
    researchedThisTurn = false;
    searchReport = haltText = "";
    cardResult = undefined;
    recommendedPicks = undefined;
    inspectedCandidates.clear();
    startActivity();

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
      if (known && !known.includes(cid)) {
        return { block: true, reason: `候选 ${cid} 不在会话 ${sid} 中。` };
      }
      if (stagedSave) return { block: true, reason: "该转存已有预演，结束本轮。", terminate: true };
    }
    if (event.toolName === "pan_research" && ++researchCalls > 2) {
      haltAgent(ctx, searchReport || "本轮检索已达上限。可以另发消息继续。");
      return { block: true, terminate: true, reason: "请基于已有检索结果回复用户。" };
    }
    if (event.toolName === "pan_inspect") {
      if (researchedThisTurn) {
        return {
          block: true,
          reason: "pan_research 已在子代理内完成文件核验，请直接基于返回结果用 1-3 句 Markdown 回复用户。",
        };
      }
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
    if (toolName !== "pan_research" || !current || current.progressShown || current.progressTimer) {
      return;
    }
    current.searchToolId = toolCallId;
    scheduleSearchProgress(current);
  });

  pi.on("tool_execution_end", ({ toolCallId, toolName, result }) => {
    const textPart = result?.content?.find?.((part: { type: string }) => part.type === "text")?.text;
    if (pending && toolName === "pan_research") {
      researchedThisTurn = true;
    }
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
    if (pending && toolName === "pan_research" && !haltText && textPart) {
      try {
        const output = JSON.parse(textPart);
        if (!output.ok && typeof output.error === "string") {
          searchReport = formatSearch({ ok: false, error: output.error });
        } else if (typeof output.session_id === "string") {
          const artifact = getResearchArtifact(output.session_id);
          if (artifact) {
            searchReport = formatSearch(artifact.result);
            rememberSearch(artifact.result);
            cardResult = artifact.result;
            recommendedPicks = artifact.picks;
          }
        }
      } catch {
        // Ignore malformed subagent payload.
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

  pi.on("agent_settled", async (_event, ctx) => {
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
      triggerCompaction(ctx, false);
      return;
    }
    try {
      await sendUnifiedResult(answer, result, picks);
    } finally {
      pending = false;
    }
    triggerCompaction(ctx, false);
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
