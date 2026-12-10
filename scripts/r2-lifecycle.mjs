#!/usr/bin/env bun
/**
 * Apply the 7-day expiration lifecycle rule to the videos bucket.
 *
 * Uses wrangler (`r2 bucket lifecycle add`) so no extra cloud credentials
 * are needed beyond the usual `wrangler login`. Idempotent: if a rule with
 * the same name already exists for the `jobs/` prefix, it is left alone.
 *
 * Usage:
 *   bun scripts/r2-lifecycle.mjs [--bucket tele-post-bot-videos] [--days 7] [--dry-run]
 */
import { spawnSync } from "node:child_process";

const args = process.argv.slice(2);
function flagValue(name, fallback) {
  const index = args.indexOf(name);
  if (index === -1 || args[index + 1] === undefined) {
    return fallback;
  }
  return args[index + 1];
}

const bucket = flagValue("--bucket", "tele-post-bot-videos");
const days = flagValue("--days", "7");
const ruleName = "tele-post-bot-expire-jobs";
const prefix = "jobs/";
const dryRun = args.includes("--dry-run");

const wrangler = ["bun", "x", "wrangler"];

function runWrangler(wranglerArgs) {
  const result = spawnSync(wrangler[0], [...wrangler.slice(1), ...wranglerArgs], {
    encoding: "utf8",
    stdio: ["ignore", "pipe", "pipe"],
  });
  return {
    status: result.status ?? 1,
    stdout: result.stdout ?? "",
    stderr: result.stderr ?? "",
  };
}

if (dryRun) {
  console.log(
    JSON.stringify(
      {
        dryRun: true,
        command: [
          ...wrangler,
          "r2",
          "bucket",
          "lifecycle",
          "add",
          bucket,
          ruleName,
          prefix,
          "--expire-days",
          days,
          "--force",
        ],
      },
      null,
      2,
    ),
  );
  process.exit(0);
}

const list = runWrangler(["r2", "bucket", "lifecycle", "list", bucket]);
if (list.status === 0 && list.stdout.includes(ruleName)) {
  console.log(`Lifecycle rule ${ruleName} already present on ${bucket}; nothing to do.`);
  process.exit(0);
}

const add = runWrangler([
  "r2",
  "bucket",
  "lifecycle",
  "add",
  bucket,
  ruleName,
  prefix,
  "--expire-days",
  days,
  "--force",
]);
process.stdout.write(add.stdout);
process.stderr.write(add.stderr);
if (add.status !== 0) {
  console.error(`wrangler r2 bucket lifecycle add failed with exit ${add.status}`);
  process.exit(add.status);
}
console.log(
  `Lifecycle rule ${ruleName} applied to ${bucket}: objects under ${prefix} expire after ${days} days.`,
);
