/**
 * Constant-time string comparison for webhook and runner secrets.
 * Both values are hashed first so the comparison cost does not depend on
 * length or on the position of the first mismatch.
 */
async function sha256Digest(value: string): Promise<Uint8Array> {
  const hash = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(value));
  return new Uint8Array(hash);
}

export async function secretsEqual(a: string, b: string): Promise<boolean> {
  if (a === "" || b === "") {
    return false;
  }
  const left = await sha256Digest(a);
  const right = await sha256Digest(b);
  let diff = 0;
  for (let i = 0; i < left.length; i += 1) {
    diff |= (left[i] ?? 0) ^ (right[i] ?? 0);
  }
  return diff === 0;
}

export function bearerToken(request: Request): string {
  const header = request.headers.get("authorization") ?? "";
  const match = /^Bearer\s+(.+)$/i.exec(header.trim());
  return match?.[1]?.trim() ?? "";
}
