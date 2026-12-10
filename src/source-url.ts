/**
 * Source URL validation shared by the Worker (fail fast at enqueue) and
 * mirrored in the runner (which additionally resolves DNS before download).
 *
 * Rules: http/https only, no URL userinfo (credentials in a pasted link would
 * leak into logs and storage), no localhost / .local / .internal hostnames,
 * no private, loopback, link-local or reserved IP literals.
 */

const MAX_URL_LENGTH = 2048;

export type SourceUrlVerdict = { ok: true; url: URL } | { ok: false; reason: string };

function isPrivateIpv4(host: string): boolean {
  const parts = host.split(".");
  if (parts.length !== 4) {
    return false;
  }
  const nums = parts.map(Number);
  if (nums.some((num) => !Number.isInteger(num) || num < 0 || num > 255)) {
    return false;
  }
  const [a, b] = nums as [number, number, number, number];
  return (
    a === 0 ||
    a === 10 ||
    a === 127 ||
    (a === 172 && b >= 16 && b <= 31) ||
    (a === 192 && b === 168) ||
    (a === 169 && b === 254) ||
    (a === 100 && b >= 64 && b <= 127) ||
    a >= 224
  );
}

function isPrivateIpv6(host: string): boolean {
  const lower = host.toLowerCase();
  // Loopback, unspecified, unique-local fc00::/7, link-local fe80::/10,
  // multicast ff00::/8, documentation 2001:db8::/32, and IPv4-mapped forms
  // whose embedded IPv4 is private (dotted or hex spelling) are rejected.
  if (
    lower === "::1" ||
    lower === "::" ||
    lower.startsWith("fc") ||
    lower.startsWith("fd") ||
    lower.startsWith("fe8") ||
    lower.startsWith("fe9") ||
    lower.startsWith("fea") ||
    lower.startsWith("feb") ||
    lower.startsWith("ff") ||
    lower.startsWith("2001:db8:")
  ) {
    return true;
  }
  const mapped = lower.match(/::ffff:(\d+\.\d+\.\d+\.\d+)$/);
  if (mapped !== null) {
    return isPrivateIpv4(mapped[1] ?? "");
  }
  // Hex IPv4-mapped form (::ffff:7f00:1 == 127.0.0.1). URL parsers
  // normalize every mapped spelling to this form, so the dotted spelling
  // above rarely survives to reach this check.
  const hexMapped = lower.match(/(?:^|:)ffff:([0-9a-f]{1,4}):([0-9a-f]{1,4})$/);
  if (hexMapped !== null) {
    const hi = Number.parseInt(hexMapped[1] ?? "0", 16);
    const lo = Number.parseInt(hexMapped[2] ?? "0", 16);
    return isPrivateIpv4(`${hi >> 8}.${hi & 255}.${lo >> 8}.${lo & 255}`);
  }
  return false;
}

export function isPrivateOrLocalHost(hostname: string): boolean {
  const host = hostname.toLowerCase().replaceAll(/^\[|\]$/g, "");
  if (host === "localhost" || host.endsWith(".localhost")) {
    return true;
  }
  if (
    host.endsWith(".local") ||
    host.endsWith(".internal") ||
    host.endsWith(".intranet") ||
    host.endsWith(".home") ||
    host.endsWith(".corp")
  ) {
    return true;
  }
  if (host.split(":").length - 1 >= 2) {
    // IPv6 literal (url.hostname keeps the brackets, stripped above):
    // judge the address itself, including hex IPv4-mapped forms. Public
    // IPv6 literals are allowed; the runner DNS check still applies.
    return isPrivateIpv6(host);
  }
  if (!host.includes(".")) {
    // Bare hostnames (intranet names) are never public video sites.
    return true;
  }
  return isPrivateIpv4(host) || isPrivateIpv6(host);
}

export function validateSourceUrl(raw: string): SourceUrlVerdict {
  const trimmed = raw.trim();
  if (trimmed.length === 0 || trimmed.length > MAX_URL_LENGTH) {
    return { ok: false, reason: "URL is empty or too long." };
  }
  let url: URL;
  try {
    url = new URL(trimmed);
  } catch {
    return { ok: false, reason: "That does not look like a valid URL." };
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") {
    return { ok: false, reason: "Only http(s) links are supported." };
  }
  if (url.username !== "" || url.password !== "") {
    return {
      ok: false,
      reason: "Links with embedded credentials are not accepted.",
    };
  }
  if (isPrivateOrLocalHost(url.hostname)) {
    return {
      ok: false,
      reason: "Private or local addresses are not accepted.",
    };
  }
  return { ok: true, url };
}
