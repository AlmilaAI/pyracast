// Takes reports about encrypted mail delivery (RFC 8460) and keeps a summary of each. They carry
// no signature: what they say is a lead, never a proof. The policy itself is a file in `public/`.
const DOMAIN = "pyracast.app";
const LARGEST_BODY = 256 * 1024;
const LARGEST_REPORT = 1024 * 1024;
const KEPT_SECONDS = 90 * 24 * 60 * 60;

class Refused extends Error {
  constructor(status) {
    super();
    this.status = status;
  }
}

async function read(stream, limit) {
  const parts = [];
  let size = 0;
  for await (const part of stream) {
    size += part.byteLength;
    if (size > limit) throw new Refused(413);
    parts.push(part);
  }
  return new Blob(parts);
}

async function parsed(request) {
  try {
    let body = await read(request.body ?? [], LARGEST_BODY);
    const start = new Uint8Array(await body.slice(0, 2).arrayBuffer());
    if (start[0] === 0x1f && start[1] === 0x8b) {
      body = await read(body.stream().pipeThrough(new DecompressionStream("gzip")), LARGEST_REPORT);
    }
    return JSON.parse(await body.text());
  } catch (error) {
    throw error instanceof Refused ? error : new Refused(400);
  }
}

const text = (value) => (typeof value === "string" ? value.slice(0, 120) : "");
const count = (value) => (Number.isSafeInteger(value) && value >= 0 ? value : null);
const list = (value) => (Array.isArray(value) ? value : []);

function summary(report) {
  const policies = list(report?.policies).filter(
    (entry) => entry?.policy?.["policy-domain"] === DOMAIN,
  );
  const reporter = text(report?.["organization-name"]);
  const end = Date.parse(report?.["date-range"]?.["end-datetime"]);
  if (!policies.length || !reporter || Number.isNaN(end)) throw new Refused(400);
  return {
    reporter,
    id: text(report["report-id"]),
    day: new Date(end).toISOString().slice(0, 10),
    policies: policies.slice(0, 10).map((entry) => ({
      type: text(entry.policy["policy-type"]),
      sent: count(entry.summary?.["total-successful-session-count"]),
      failed: count(entry.summary?.["total-failure-session-count"]),
      failures: list(entry["failure-details"])
        .slice(0, 10)
        .map((detail) => ({
          reason: text(detail?.["result-type"]),
          server: text(detail?.["receiving-mx-hostname"]),
          sessions: count(detail?.["failed-session-count"]),
        })),
    })),
  };
}

export default {
  async fetch(request, env) {
    if (new URL(request.url).pathname !== "/tls-reports" || request.method !== "POST") {
      return new Response(null, { status: 404 });
    }
    let row;
    try {
      row = summary(await parsed(request));
    } catch (error) {
      if (error instanceof Refused) return new Response(null, { status: error.status });
      throw error;
    }
    const kept = JSON.stringify(row);
    const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(kept));
    const key = `${row.day}/${new Uint8Array(digest).slice(0, 8).toHex()}`;
    await env.REPORTS.put(key, kept, { expirationTtl: KEPT_SECONDS });
    return new Response(null, { status: 200 });
  },
};
