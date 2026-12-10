import cloudflare from "@cloudflare/oxlint-config";
import { defineConfig } from "vite-plus";

export default defineConfig({
  lint: {
    extends: [cloudflare],
    env: cloudflare.env,
    ignorePatterns: [
      ...cloudflare.ignorePatterns,
      ".agents/**",
      ".claude/**",
      ".codex/**",
      ".cursor/**",
      ".opencode/**",
      "coverage/**",
      "dist/**",
      "node_modules/**",
    ],
    jsPlugins: [{ name: "vite-plus", specifier: "vite-plus/oxlint-plugin" }],
    options: { typeAware: true, typeCheck: true },
    overrides: [
      {
        files: ["scripts/**", "vite.config.ts", "tests/**", "src/handler.ts"],
        rules: {
          "no-console": "off",
        },
      },
    ],
    rules: {
      "vite-plus/prefer-vite-plus-imports": "error",
      // JSON boundary parsing (Telegram/runner payloads) needs guarded
      // assertions and open record types; the cloudflare preset's blanket
      // bans on those fight the boundary. Everything else stays on.
      "typescript/no-unsafe-type-assertion": "off",
      "quality/no-unsafe-dictionary-type": "off",
      "quality/no-unknown-returns": "off",
      "quality/no-known-value-widening": "off",
    },
  },
  fmt: {
    semi: true,
    singleQuote: false,
    trailingComma: "all",
    printWidth: 90,
    sortPackageJson: false,
    ignorePatterns: ["bun.lock", "migrations/**"],
  },
});
