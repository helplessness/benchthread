// Address directory only. No proxy, arbitrary destinations, browser cookies or public signup.
const ttl = 15 * 60_000
const enc = new TextEncoder()
const headers = { "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff" }
const result = (status, body = {}) => Response.json(body, { status, headers })
const miss = () => result(404)
const hex = async text => Array.from(new Uint8Array(await crypto.subtle.digest(
  "SHA-256", enc.encode(text))), b => b.toString(16).padStart(2, "0")).join("")
const binary = text => Uint8Array.from(atob(text.replaceAll("_", "/").replaceAll("-", "+")), c => c.charCodeAt(0))

async function proof(request, id, now) {
  const length = Number(request.headers.get("Content-Length"))
  if (!(length > 0 && length <= 768) || request.headers.has("Content-Encoding") ||
      request.headers.get("Content-Type") !== "application/json") return
  const body = await request.json()
  if (!body || Object.keys(body).sort().join() !== "key,ms,origin,signature") return
  const { origin, ms, key, signature } = body
  if (typeof origin !== "string" || !/^https:\/\/[a-z0-9][a-z0-9-]{0,61}[a-z0-9]\.trycloudflare\.com$/.test(origin) ||
      !Number.isSafeInteger(ms) || Math.abs(ms - now) > 90_000 ||
      typeof key !== "string" || !/^[\w-]{122}$/.test(key) ||
      typeof signature !== "string" || !/^[\w-]{86}$/.test(signature) ||
      (await hex(key)).slice(0, 32) !== id) return
  const publicKey = await crypto.subtle.importKey("spki", binary(key), { name: "ECDSA", namedCurve: "P-256" }, false, ["verify"])
  const transcript = ["BenchThread/v1", "route", request.method, id, String(ms), origin].join("\n")
  if (await crypto.subtle.verify({ name: "ECDSA", hash: "SHA-256" }, publicKey, binary(signature), enc.encode(transcript)))
    return { origin, ms }
}

async function lookup(env, id, now) {
  const row = await env.DB.prepare(
    "SELECT origin,measured_publish_ms,measured_lookup_ms FROM bt_routes_v1 WHERE route_id=? AND expires_ms>? AND origin IS NOT NULL"
  ).bind(id, now).first()
  if (!row) return miss()
  if (row.measured_publish_ms && !row.measured_lookup_ms) {
    // Only for a publisher explicitly enrolled for synthetic timings, once per origin change.
    await env.DB.prepare("UPDATE bt_routes_v1 SET measured_lookup_ms=? WHERE route_id=? AND measured_publish_ms=? AND measured_lookup_ms IS NULL")
      .bind(now, id, row.measured_publish_ms).run()
  }
  return result(200, { origin: row.origin })
}

async function publish(request, env, id, now) {
  const token = /^Bearer ([\w-]{43})$/.exec(request.headers.get("Authorization") ?? "")
  if (!token) return miss()
  const hash = await hex(token[1])
  const owner = await env.DB.prepare("SELECT route_id FROM bt_routes_v1 WHERE token_hash=?").bind(hash).first()
  if (!owner || (owner.route_id && owner.route_id !== id)) return miss()
  let signed
  try { signed = await proof(request, id, now) } catch { return miss() }
  if (!signed) return miss()
  const { origin, ms } = signed
  // Re-check ownership atomically. A late withdrawal cannot remove a newer address.
  const change = request.method === "DELETE"
    ? env.DB.prepare("UPDATE bt_routes_v1 SET origin=NULL,expires_ms=0,last_ms=? WHERE token_hash=? AND route_id=? AND origin=? AND last_ms<?")
      .bind(ms, hash, id, origin, ms)
    : env.DB.prepare("UPDATE OR IGNORE bt_routes_v1 SET "+
        "measured_publish_ms=CASE WHEN measured_publish_ms IS NOT NULL AND origin IS NOT ?1 THEN ?2 ELSE measured_publish_ms END, "+
        "measured_lookup_ms=CASE WHEN origin IS NOT ?1 THEN NULL ELSE measured_lookup_ms END, "+
        "route_id=?3,origin=?1,expires_ms=?4,last_ms=?5 "+
        "WHERE token_hash=?6 AND (route_id IS NULL OR route_id=?3) AND last_ms<?5")
      .bind(origin, now, id, now + ttl, ms, hash)
  return (await change.run()).meta.changes === 1 ? result(200) : result(409)
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url)
    const id = /^\/v1\/routes\/([a-f0-9]{32})$/.exec(url.pathname)?.[1]
    const check = url.pathname === "/v1/check" && request.method === "POST"
    if (url.protocol !== "https:" || url.search || request.headers.has("Cookie") ||
        (!check && (!id || !["GET", "PUT", "DELETE"].includes(request.method)))) return miss()
    const reading = request.method === "GET"
    if (reading && (request.headers.has("Authorization") || request.body)) return miss()
    try {
      // Local edge quotas protect D1. They do not impose a global billing cap.
      const source = request.headers.get("CF-Connecting-IP") || "unknown"
      if (!(await env.LIMIT.limit({ key: (reading ? "read:" : "write:") + source })).success)
        return result(429)
      if (check) {
        const token = /^Bearer ([\w-]{43})$/.exec(request.headers.get("Authorization") ?? "")
        if (!token || Number(request.headers.get("Content-Length") || 0) !== 0) return miss()
        const row = await env.DB.prepare("SELECT route_id FROM bt_routes_v1 WHERE token_hash=?")
          .bind(await hex(token[1])).first()
        return row ? result(200, { protocol: "worker-v1", bound: row.route_id }) : miss()
      }
      return await (reading ? lookup(env, id, Date.now()) : publish(request, env, id, Date.now()))
    } catch { return result(503) }
  }
}
