import { describe, expect, test } from "bun:test";
import { validateSourceUrl } from "../src/source-url.ts";

describe("validateSourceUrl", () => {
  test("accepts ordinary public https links", () => {
    expect(validateSourceUrl("https://www.tiktok.com/@someone/video/123").ok).toBe(true);
    expect(validateSourceUrl("https://youtu.be/dQw4w9WgXcQ?t=42").ok).toBe(true);
  });

  test("rejects private, loopback, and local hosts", () => {
    for (const url of [
      "http://192.168.1.20/video.mp4",
      "http://10.0.0.5/clip",
      "http://172.16.0.9/clip",
      "http://127.0.0.1/admin",
      "http://[::1]/clip",
      "http://localhost:8787/hook",
      "http://printer.local/status",
      "http://nas.internal/share",
      "http://intranet-server/clip",
    ]) {
      const verdict = validateSourceUrl(url);
      expect(verdict.ok).toBe(false);
      expect(`bad:${url}`).toContain("bad:");
    }
  });

  test("rejects hex IPv4-mapped IPv6 private addresses", () => {
    for (const url of [
      "http://[::ffff:7f00:1]/clip",
      "http://[::ffff:7f00:0001]/clip",
      "http://[::ffff:a9fe:a9fe]/clip",
      "http://[::ffff:c0a8:101]/clip",
      "http://[::ffff:0a00:0001]/clip",
    ]) {
      expect(`bad:${url}:${validateSourceUrl(url).ok}`).toBe(`bad:${url}:false`);
    }
  });

  test("accepts public IPv6 literals including public mapped forms", () => {
    expect(validateSourceUrl("http://[2606:4700:4700::1111]/clip").ok).toBe(true);
    expect(validateSourceUrl("http://[::ffff:808:808]/clip").ok).toBe(true);
  });

  test("rejects credentials, non-http schemes, and garbage", () => {
    expect(validateSourceUrl("https://user:pass@example.com/v").ok).toBe(false);
    expect(validateSourceUrl("ftp://example.com/v.mp4").ok).toBe(false);
    expect(validateSourceUrl("not a url").ok).toBe(false);
    expect(validateSourceUrl("").ok).toBe(false);
  });
});
