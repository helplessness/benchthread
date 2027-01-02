import { test, before, after } from "node:test"
import assert from "node:assert/strict"
import { createHash, generateKeyPairSync, randomBytes, sign } from "node:crypto"
import { fileURLToPath } from "node:url"
import { readFileSync } from "node:fs"
import { Miniflare, convertV4MiniflareOptions } from "miniflare"

const asset = file => fileURLToPath(new URL("../../../tcode_agent/server/mobile/worker/" + file, import.meta.url))
const mf = new Miniflare(convertV4MiniflareOptions({cf:false, workers:[{
  name:"test", modules: true, script: readFileSync(asset("worker.mjs"), "utf8"), compatibilityDate: "2026-01-01",
  d1Databases: ["DB"], ratelimits: { LIMIT: { namespace_id:"1", simple:{ limit:60, period:60 } } }
}]}))
const hash = s => createHash("sha256").update(s).digest("hex")
const site = "https://lab.example"
const url = id => site + "/v1/routes/" + id
let db
before(async () => {
  db = await mf.getD1Database("DB")
  await db.prepare(readFileSync(asset("schema.sql"), "utf8")).run()
})
after(async () => await mf.dispose())

const first = "https://moss-one.trycloudflare.com"
const second = "https://moss-two.trycloudflare.com"
async function computer(measure = null) {
  const { publicKey, privateKey } = generateKeyPairSync("ec", { namedCurve:"P-256" })
  const key = publicKey.export({ type:"spki", format:"der" }).toString("base64url")
  const id = hash(key).slice(0,32), token = randomBytes(32).toString("base64url")
  const auth = { Authorization: "Bearer " + token }
  await db.prepare("INSERT INTO bt_routes_v1(token_hash,measured_publish_ms) VALUES (?,?)").bind(hash(token),measure).run()
  function body(origin, ms, method="PUT") {
    const line = ["BenchThread/v1", "route", method, id, String(ms), origin].join("\n")
    const signature = sign("sha256", Buffer.from(line), { key:privateKey,dsaEncoding:"ieee-p1363" }).toString("base64url")
    return { origin, key, signature, ms }
  }
  async function update(data, method="PUT", who=auth) {
    return (await mf.dispatchFetch(url(id),{ method, headers:{...who, "Content-Type":"application/json"},
      body:JSON.stringify(data) })).status
  }
  const check = () => mf.dispatchFetch(site+"/v1/check", {method:"POST",headers:auth})
  const locate = () => mf.dispatchFetch(url(id))
  const row = () => db.prepare("SELECT * FROM bt_routes_v1 WHERE token_hash=?").bind(hash(token)).first()
  return { body, update, check, locate, row, id, auth }
}

test("signed publication, instant address change, no stale overwrite or delayed withdrawal",async () => {
  const pc=await computer(0), t=Date.now()
  assert.deepEqual(await (await pc.check()).json(), {protocol:"worker-v1",bound:null})
  assert.equal((await pc.locate()).status,404)
  assert.equal(await pc.update(pc.body(first,t)),200)
  const a = await pc.locate()
  assert.match(a.headers.get("Cache-Control"),/no-store/)
  assert.deepEqual(await a.json(),{origin:first})
  assert.ok((await pc.row()).measured_lookup_ms)
  assert.equal(await pc.update(pc.body(second,t+1)),200)
  assert.equal((await pc.row()).measured_lookup_ms,null)
  assert.equal(await pc.update(pc.body(first,t)),409)
  assert.equal(await pc.update(pc.body(first,t+2,"DELETE"),"DELETE"),409)
  assert.deepEqual(await (await pc.locate()).json(),{origin:second})
  assert.equal(await pc.update(pc.body(second,t+3,"DELETE"),"DELETE"),200)
  assert.equal((await pc.locate()).status,404)
})

test("enrolment, ownership, authentication, key binding, replay and revocation",async () => {
  const a=await computer(), b=await computer(), t=Date.now()
  const input=a.body(first,t)
  assert.equal(await a.update(input,"PUT",{}),404)
  assert.equal(await a.update({...input,origin:second}),404)
  assert.equal(await a.update(b.body(first,t)),404)
  assert.equal(await a.update(a.body(first,t-120000)),404)
  assert.equal(await a.update(input),200)
  assert.equal(await a.update(input),409)
  assert.equal(await b.update(b.body(first,t+1),"PUT",a.auth),404)
  assert.equal(await a.update(a.body(second,t+1),"PUT",b.auth),409)
  assert.equal(await b.update(b.body(second,t+2)),200)
  assert.equal((await a.check()).status,200)
  assert.equal((await a.row()).measured_publish_ms,null)
  await db.prepare("DELETE FROM bt_routes_v1 WHERE route_id=?").bind(a.id).run()
  assert.equal(await a.update(a.body(first,t+3)),404)
  assert.equal((await a.locate()).status,404)
  assert.deepEqual(await (await b.locate()).json(),{origin:second})
  await db.prepare("UPDATE bt_routes_v1 SET expires_ms=1 WHERE route_id=?").bind(b.id).run()
  assert.equal((await b.locate()).status,404)
})

test("no other paths, payloads, query strings, cookies, custom origins or credentials on lookup",async () => {
  const pc=await computer(), t=Date.now()
  for (const origin of [first+"/",first+".example", "https://127.0.0.1", first+"?auth=1", "http://lab.trycloudflare.com"])
    assert.equal(await pc.update(pc.body(origin,t)),404)
  assert.equal(await pc.update({...pc.body(first,t),file:"demo"}),404)
  assert.equal(await pc.update({bad:"x".repeat(999)}),404)
  assert.equal(await pc.update(pc.body(first,t)),200)
  for (const target of [site+"/",url(""),url(pc.id)+"?extra=1",url(pc.id).replace("https:","http:")])
    assert.equal((await mf.dispatchFetch(target)).status,404)
  for (const headers of [pc.auth,{Cookie:"secret=example"}])
    assert.equal((await mf.dispatchFetch(url(pc.id),{headers})).status,404)
  assert.equal((await mf.dispatchFetch(site+"/v1/check",{method:"POST"})).status,404)
})
