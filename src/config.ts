/** Pure config parsing, unit-tested. */

export function parseUserIdAllowlist(raw: string | undefined): Set<string> {
  const ids = new Set<string>();
  for (const part of (raw ?? "").split(",")) {
    const trimmed = part.trim();
    if (trimmed !== "") {
      ids.add(trimmed);
    }
  }
  return ids;
}

export function parsePositiveInt(raw: string | undefined, fallback: number): number {
  const parsed = Number.parseInt(raw ?? "", 10);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : fallback;
}

/** Deterministic R2 key for a job. Stable across runner retries by design. */
export function r2KeyForJob(jobId: string): string {
  return `jobs/${jobId}/video.mp4`;
}
