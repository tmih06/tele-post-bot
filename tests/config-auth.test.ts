import { describe, expect, test } from "bun:test";
import { bearerToken, secretsEqual } from "../src/auth.ts";
import { parsePositiveInt, parseUserIdAllowlist, r2KeyForJob } from "../src/config.ts";

describe("parseUserIdAllowlist", () => {
  test("trims, drops empties, and dedupes", () => {
    const ids = parseUserIdAllowlist(" 42, 7,,42 , ");
    expect([...ids].sort()).toEqual(["42", "7"]);
  });

  test("undefined means deny everyone (empty set)", () => {
    expect(parseUserIdAllowlist(undefined).size).toBe(0);
    expect(parseUserIdAllowlist("").size).toBe(0);
  });
});

describe("parsePositiveInt", () => {
  test("falls back on missing or invalid values", () => {
    expect(parsePositiveInt(undefined, 1800)).toBe(1800);
    expect(parsePositiveInt("abc", 1800)).toBe(1800);
    expect(parsePositiveInt("-5", 1800)).toBe(1800);
    expect(parsePositiveInt("60", 1800)).toBe(60);
  });
});

describe("r2KeyForJob", () => {
  test("is stable across retries", () => {
    expect(r2KeyForJob("abc-123")).toBe("jobs/abc-123/video.mp4");
  });
});

describe("secretsEqual and bearerToken", () => {
  test("compares secrets without length leaks", async () => {
    expect(await secretsEqual("s3cr3t", "s3cr3t")).toBe(true);
    expect(await secretsEqual("s3cr3t", "s3cr3X")).toBe(false);
    expect(await secretsEqual("s3cr3t", "s3cr3t-longer")).toBe(false);
    expect(await secretsEqual("", "")).toBe(false);
  });

  test("extracts bearer tokens case-insensitively", () => {
    expect(
      bearerToken(
        new Request("https://x.test", { headers: { authorization: "Bearer abc" } }),
      ),
    ).toBe("abc");
    expect(
      bearerToken(
        new Request("https://x.test", { headers: { authorization: "bearer abc" } }),
      ),
    ).toBe("abc");
    expect(bearerToken(new Request("https://x.test"))).toBe("");
  });
});
