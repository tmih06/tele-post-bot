import { describe, expect, test } from "bun:test";
import { extractUrlsAndCaption, parseUpdate } from "../src/telegram.ts";

describe("extractUrlsAndCaption", () => {
  test("slices url entities by UTF-16 offsets (emoji before the link)", () => {
    // 🎬 is two UTF-16 code units, plus a space: the URL starts at index 3
    // and spans 23 code units ("https://example.com/v/1").
    const text = "🎬 https://example.com/v/1 please";
    const result = extractUrlsAndCaption({
      message_id: 1,
      chat: { id: 99 },
      text,
      entities: [{ type: "url", offset: 3, length: 23 }],
    });
    expect(result.urls).toEqual(["https://example.com/v/1"]);
    expect(result.caption).toBe("🎬 please");
  });

  test("uses text_link entity URLs and strips the anchor text from the caption", () => {
    const result = extractUrlsAndCaption({
      message_id: 2,
      chat: { id: 99 },
      text: "post this one",
      entities: [
        { type: "text_link", offset: 5, length: 4, url: "https://example.com/hidden" },
      ],
    });
    expect(result.urls).toEqual(["https://example.com/hidden"]);
    expect(result.caption).toBe("post one");
  });

  test("falls back to bare URLs and never double-counts an entity URL", () => {
    const text = "a https://example.com/a and https://example.com/b.";
    const result = extractUrlsAndCaption({
      message_id: 3,
      chat: { id: 99 },
      text,
      entities: [{ type: "url", offset: 2, length: 21 }],
    });
    expect(result.urls).toEqual(["https://example.com/a", "https://example.com/b"]);
    expect(result.caption).toBe("a and");
  });

  test("reads caption_entities from media messages", () => {
    const result = extractUrlsAndCaption({
      message_id: 4,
      chat: { id: 99 },
      caption: "clip https://example.com/c",
      caption_entities: [{ type: "url", offset: 5, length: 21 }],
    });
    expect(result.urls).toEqual(["https://example.com/c"]);
    expect(result.caption).toBe("clip");
  });

  test("returns no urls and the plain text as caption when nothing matches", () => {
    const result = extractUrlsAndCaption({
      message_id: 5,
      chat: { id: 99 },
      text: "hello there",
    });
    expect(result.urls).toEqual([]);
    expect(result.caption).toBe("hello there");
  });
});

describe("parseUpdate", () => {
  test("accepts a minimal update and rejects garbage", () => {
    expect(parseUpdate({ update_id: 7 })?.update_id).toBe(7);
    expect(parseUpdate({})).toBeNull();
    expect(parseUpdate("nope")).toBeNull();
    expect(parseUpdate(null)).toBeNull();
  });
});
