/**
 * Telegram update parsing (pure, unit-tested).
 *
 * Message entities carry `offset` and `length` in UTF-16 code units.
 * JavaScript strings are indexed by UTF-16 code units, so String.slice with
 * the raw entity offsets is correct; converting through code points would
 * break slicing after emoji.
 */

export interface TelegramEntity {
  type: string;
  offset: number;
  length: number;
  url?: string;
}

export interface TelegramMessage {
  message_id: number;
  chat: { id: number; type?: string };
  from?: { id: number; is_bot?: boolean; first_name?: string };
  text?: string;
  caption?: string;
  entities?: Array<TelegramEntity>;
  caption_entities?: Array<TelegramEntity>;
}

export interface TelegramUpdate {
  update_id: number;
  message?: TelegramMessage;
}

export interface ExtractedMessage {
  urls: Array<string>;
  /** User text with the video URLs removed, trimmed. Empty when none left. */
  caption: string;
}

export function parseUpdate(value: unknown): TelegramUpdate | null {
  if (typeof value !== "object" || value === null) {
    return null;
  }
  const record = value as Record<string, unknown>;
  const updateId = record.update_id;
  if (typeof updateId !== "number" || !Number.isFinite(updateId)) {
    return null;
  }
  const message = record.message as TelegramMessage | undefined;
  return { update_id: updateId, message };
}

const BARE_URL_PATTERN = /https?:\/\/[^\s<>"']+/g;

function stripTrailingPunctuation(url: string): string {
  // Sentences typed around a pasted link ("watch this: https://x/y.") should
  // not glue trailing prose punctuation onto the URL.
  return url.replaceAll(/[.,;:!?)\]]+$/g, "");
}

export function extractUrlsAndCaption(message: TelegramMessage): ExtractedMessage {
  const text = message.text ?? message.caption ?? "";
  const entities = [...(message.entities ?? []), ...(message.caption_entities ?? [])];

  const found: Array<{ index: number; url: string }> = [];
  const coveredSpans: Array<{ start: number; end: number }> = [];

  for (const entity of entities) {
    if (entity.type === "url") {
      const slice = text.slice(entity.offset, entity.offset + entity.length);
      if (slice !== "") {
        found.push({ index: entity.offset, url: stripTrailingPunctuation(slice) });
        coveredSpans.push({ start: entity.offset, end: entity.offset + entity.length });
      }
    } else if (entity.type === "text_link" && typeof entity.url === "string") {
      found.push({ index: entity.offset, url: entity.url.trim() });
      coveredSpans.push({ start: entity.offset, end: entity.offset + entity.length });
    }
  }

  // Fallback for links Telegram did not turn into entities (for example a
  // truncated preview or some clients). Bare matches already covered by an
  // entity span are skipped so URLs are never counted twice.
  for (const match of text.matchAll(BARE_URL_PATTERN)) {
    const start = match.index;
    const covered = coveredSpans.some((span) => start >= span.start && start < span.end);
    if (!covered) {
      found.push({ index: start, url: stripTrailingPunctuation(match[0]) });
    }
  }

  found.sort((a, b) => a.index - b.index);
  const urls: Array<string> = [];
  for (const entry of found) {
    if (entry.url !== "" && !urls.includes(entry.url)) {
      urls.push(entry.url);
    }
  }

  // Caption: drop every covered span and every bare URL occurrence, then
  // collapse the whitespace that removal leaves behind.
  let caption = "";
  let cursor = 0;
  const removals = [...coveredSpans].sort((a, b) => a.start - b.start);
  for (const span of removals) {
    if (span.start > cursor) {
      caption += text.slice(cursor, span.start);
    }
    cursor = Math.max(cursor, span.end);
  }
  caption += text.slice(cursor);
  caption = caption.replaceAll(BARE_URL_PATTERN, " ");
  caption = caption.replaceAll(/\s+/g, " ").trim();

  return { urls, caption };
}
