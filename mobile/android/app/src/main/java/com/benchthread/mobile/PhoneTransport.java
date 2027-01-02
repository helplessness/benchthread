package com.benchthread.mobile;

import android.content.Context;
import com.getcapacitor.JSObject;
import java.io.File;
import java.io.IOException;
import java.io.InputStream;
import java.io.ByteArrayOutputStream;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.TimeUnit;
import java.util.regex.Pattern;
import org.json.JSONObject;
import okhttp3.Call;
import okhttp3.ConnectionPool;
import okhttp3.Cookie;
import okhttp3.MediaType;
import okhttp3.OkHttpClient;
import okhttp3.Request;
import okhttp3.RequestBody;
import okhttp3.Response;
import okhttp3.WebSocket;
import okhttp3.WebSocketListener;

/** The WebView gets the original phone API, never an HTTP proxy, cookies or signing material. */
final class PhoneTransport {
    static final int FILE_LIMIT = 25 * 1024 * 1024;
    static final Pattern TOKEN = Pattern.compile("[A-Za-z0-9_-]{43}");
    static final String COOKIE = "__Host-tcode-phone";
    static final String DOMAIN = "https://(?:[a-z0-9][a-z0-9-]{0,62}\\.)+[a-z]{2,63}";
    private static final MediaType JSON = MediaType.get("application/json");
    private static final MediaType BINARY = MediaType.get("application/octet-stream");
    private static final Pattern OPERATIONS = Pattern.compile(
        "view|ticket|logout|pair|poll|activate|files|file|uploaded|upload|app|computer|frame|cancel|approve|pause|resume|" +
        "review-delete|delete|references|library|open|new|models|send|steer|queue|stop|continue|receipt");
    private volatile OkHttpClient http = new OkHttpClient.Builder().retryOnConnectionFailure(false)
        .followRedirects(false).followSslRedirects(false).connectTimeout(7,TimeUnit.SECONDS)
        .readTimeout(35,TimeUnit.SECONDS).callTimeout(85,TimeUnit.SECONDS).build();
    private volatile OkHttpClient bootstrap = http.newBuilder().callTimeout(6,TimeUnit.SECONDS).build();
    private final Context context;
    private final DeviceStore store;
    private final LocalFiles files;
    private volatile String origin = "", cookie = "", invite = "";
    private volatile String suggested = "";
    private String appKey, desktopKey;
    private volatile long epoch;
    private WebSocket events;
    private volatile boolean known;

    PhoneTransport(Context context, DeviceStore store, LocalFiles files) {
        this.context = context;
        this.store = store;
        this.files = files;
    }
    // A TCP connection from the previous Wi-Fi or cellular route may not
    // report failure until its read timeout. Keep ownership of in-flight
    // requests (especially uploads and mutations), without reusing sockets.
    static OkHttpClient onNewRoute(OkHttpClient previous) {
        return previous.newBuilder().connectionPool(new ConnectionPool()).build();
    }
    synchronized void routeChanged() {
        OkHttpClient previous = http;
        http = onNewRoute(previous);
        bootstrap = http.newBuilder().callTimeout(6,TimeUnit.SECONDS).build();
        previous.connectionPool().evictAll();
    }
    static boolean quick(String value) {
        return value.matches("https://[a-z0-9-]{1,63}\\.trycloudflare\\.com");
    }
    private static boolean isOrigin(String value) {
        return value.length() < 260 && value.matches(DOMAIN);
    }
    static String pairingOrigin(String url) throws IOException {
        if (url == null || !url.matches(DOMAIN + "/#invite=[A-Za-z0-9_-]{43}"))
            throw new IOException("Not a pairing invitation");
        return url.substring(0,url.indexOf("/#invite="));
    }
    synchronized void scan(String url) throws Exception {
        String next = pairingOrigin(url);
        if (store.profile() != null) throw new IOException("Already paired");
        reset();
        origin = next;
        invite = url.substring(url.indexOf("#invite=")+8);
    }
    synchronized JSObject info() throws Exception {
        JSONObject profile = store.profile();
        known = profile != null;
        if (profile != null && origin.isEmpty()) origin = profile.getString("origin");
        return new JSObject().put("known",known).put("origin",origin).put("invited",!invite.isEmpty())
                .put("directory",known && !profile.optString("directory").isEmpty())
                .put("expired",known && profile.optLong("expires") * 1000L <= System.currentTimeMillis());
    }
    synchronized void reset() {
        ++epoch;
        disconnect();
        http.dispatcher().cancelAll();
        files.clear();
        known = false;
        origin = cookie = invite = suggested = "";
        appKey = desktopKey = null;
    }
    synchronized void forget() throws Exception {
        reset();
        store.clear();
    }
    static byte[] read(InputStream stream, int limit) throws IOException {
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        byte[] block = new byte[16384];
        int n;
        while ((n=stream.read(block)) != -1) {
            if (out.size()+n>limit) throw new IOException("Response is too large");
            out.write(block,0,n);
        }
        return out.toByteArray();
    }
    private static String json(Response response, int max) throws IOException {
        if (response.body() == null || response.body().contentLength()>max)
            throw new IOException("Response not available");
        return new String(read(response.body().byteStream(), max), StandardCharsets.UTF_8);
    }
    private static String cookie(Response response) throws IOException {
        for (String value:response.headers("set-cookie")) {
            Cookie c = Cookie.parse(response.request().url(),value);
            if (c!=null && COOKIE.equals(c.name()) && c.secure() && c.hostOnly() && c.httpOnly()
                    && "/".equals(c.path()) && TOKEN.matcher(c.value()).matches())
                return COOKIE + "=" + c.value();
        }
        throw new IOException("Phone session missing");
    }
    private Request.Builder request(String url, String op) throws IOException {
        if (!isOrigin(url)) throw new IOException("Invalid origin");
        return new Request.Builder().url(url+"/mobile/"+op)
                .header("Origin",url).header("X-TCode-Mobile","1").header("Cache-Control","no-store");
    }
    private Response submit(String url, String op, JSONObject body) throws IOException {
        Request r = request(url,op).post(jsonBody(body)).build();
        return bootstrap.newCall(r).execute();
    }
    // Keep the exact Content-Type used by the browser and the desktop gateway.
    private static RequestBody jsonBody(JSONObject body) {
        return RequestBody.create(body.toString().getBytes(StandardCharsets.UTF_8),JSON);
    }
    private String lookup(JSONObject profile, String id) {
        String directory=profile.optString("directory"), ca=profile.optString("directoryCA");
        if (!DirectoryAccess.accepts(directory,!ca.isEmpty())) return "";
        try {
            Request r = new Request.Builder().url(directory+"/v1/routes/"+id).get().header("Cache-Control","no-store").build();
            try (Response reply = DirectoryAccess.forLookup(bootstrap,ca).newCall(r).execute()) {
                if (!reply.isSuccessful()) return "";
                String hint = new JSONObject(json(reply,1024)).getString("origin");
                return quick(hint) ? hint : "";
            }
        } catch (Exception ignored) { return ""; }
    }
    // Only a signed answer to this exact nonce and HTTPS origin can unlock the second step.
    private String verify(String url, JSONObject profile, long generation) {
        if (generation != epoch) return "offline";
        try {
            String nonce = DeviceStore.nonce();
            String device = profile.getString("device");
            JSONObject start = new JSONObject().put("nonce",nonce);
            try (Response reply = submit(url,"challenge", start)) {
                if (!reply.isSuccessful()) return "offline";
                JSONObject challenge = new JSONObject(json(reply,2048));
                String c = challenge.getString("challenge");
                if (!TOKEN.matcher(c).matches() || !DeviceStore.trusted(profile.getString("key"),
                        challenge.getString("signature"),"desktop",url,nonce,c)) return "offline";
                if (generation != epoch) return "offline";
                start.put("device",device).put("challenge",c).put("signature",
                        store.sign("android",url,nonce,c,device));
            }
            try (Response reply = submit(url,"reconnect",start)) {
                if (reply.code()==401) return "revoked";
                if (reply.code()==423) return "locked";
                if (!reply.isSuccessful()) return "offline";
                JSONObject result = new JSONObject(json(reply,2048));
                if (!result.optBoolean("active") || !device.equals(result.optString("device"))) return "offline";
                String secret = cookie(reply);
                synchronized (this) {
                    if (generation!=epoch) return "offline";
                    if (!url.equals(profile.optString("origin")))
                        store.save("profile",profile.put("origin",url).toString());
                    origin=url;
                    cookie=secret;
                    return "ready";
                }
            }
        } catch (Exception ignored) { return "offline"; }
    }
    // Manual fallback for isolated Wi-Fi networks. This never accepts an
    // arbitrary URL, logs out the device or trusts an address as an identity.
    synchronized void suggest(String tag) throws Exception {
        JSONObject p=store.profile();
        if (p==null || !quick(p.getString("origin")) || !tag.matches("[a-z0-9-]{1,63}"))
            throw new IOException("Not a temporary route");
        suggested="https://"+tag+".trycloudflare.com";
    }
    String reconnect() throws Exception {
        long generation=epoch;
        if (!cookie.isEmpty()) return "ready";
        JSONObject p = store.profile();
        if (p==null) return "empty";
        String saved = p.getString("origin");
        String extra = suggested;
        if (!extra.isEmpty() && quick(saved) && !extra.equals(saved)) {
            String resolved=verify(extra,p,generation);
            if (!"offline".equals(resolved)) {
                suggested="";
                return resolved;
            }
        }
        String state = verify(saved,p,generation);
        if (!"offline".equals(state) || !quick(saved) || epoch!=generation) return state;
        String id=DeviceStore.hash(p.getString("key")).substring(0,32);
        String hint=lookup(p,id);
        if (!hint.isEmpty() && !hint.equals(saved) && !hint.equals(extra)) {
            state=verify(hint,p,generation);
            if (!"offline".equals(state)) return state;
        }
        if (epoch!=generation) return "offline";
        String local=Discovery.find(context,id);
        if (local.isEmpty() || local.equals(saved) || local.equals(hint) || local.equals(extra)) return "offline";
        return verify(local,p,generation);
    }
    private static JSObject result(int code, String data) {
        return new JSObject().put("status",code).put("body",data);
    }
    JSObject post(String op, JSONObject body, String file) throws Exception {
        if (!OPERATIONS.matcher(op).matches()) throw new IOException("Operation unavailable");
        long generation = epoch;
        String host = origin, auth = cookie, token=invite;
        if (host.isEmpty()) return result(401,"{}");
        Request.Builder request = request(host,op);
        if (op.equals("pair")) {
            synchronized (this) {
                if (generation!=epoch || token.isEmpty() || known || !auth.isEmpty() || store.profile()!=null)
                    throw new IOException("No invitation");
                appKey = store.newPhoneKey();
                body = new JSONObject().put("invite",token).put("name","Android").put("appKey",appKey);
            }
        } else if (!auth.isEmpty()) request.header("Cookie",auth);
        else if (!op.equals("poll")) return result(401,"{}");
        File temp = null;
        if (op.equals("upload")) {
            temp = files.take(file);
            request.header("X-TCode-Focus",body.getString("focus"))
                   .header("X-TCode-Filename",body.getString("name"))
                   .header("X-TCode-Upload",body.getString("request"))
                   .post(RequestBody.create(temp,BINARY));
        } else {
            request.post(jsonBody(body));
        }
        OkHttpClient client = http;
        Call call = client.newCall(request.build());
        if (op.equals("view") || op.equals("ticket")) call.timeout().timeout(12,TimeUnit.SECONDS);
        try (Response reply = call.execute()) {
            if (epoch!=generation) throw new IOException("Connection changed");
            if (reply.isSuccessful() && (op.equals("frame") || op.equals("file"))) {
                if (reply.body()==null) throw new IOException("Empty file");
                String download=files.receive(reply.body().byteStream());
                return new JSObject().put("status",200).put("transfer",download)
                    .put("mime",reply.header("Content-Type","application/octet-stream"));
            }
            String value=json(reply,12*1024*1024);
            JSONObject data=new JSONObject(value);
            synchronized (this) {
                if (epoch!=generation || !host.equals(origin)) throw new IOException("Connection changed");
                if (!reply.isSuccessful()) {
                    if (reply.code()==401 && client==http && auth.equals(cookie)) cookie="";
                    return result(reply.code(),value);
                }
                switch (op) {
                    case "pair":
                        desktopKey = data.getString("desktopKey");
                        String code = DeviceStore.code(token, appKey, desktopKey, data.getString("request"));
                        if (!code.equals(data.getString("code"))) throw new IOException("Pairing mismatch");
                        data.remove("desktopKey");
                        value = data.toString();
                        break;
                    case "poll":
                        if (data.optBoolean("approved")) cookie = cookie(reply);
                        break;
                    case "activate":
                        if (data.optBoolean("remembered") && desktopKey!=null) {
                            String home=data.optString("directory");
                            String ca=data.optString("directoryCA");
                            if (!home.isEmpty() && (!quick(host) || !DirectoryAccess.accepts(home,!ca.isEmpty())))
                                throw new IOException("Invalid directory");
                            if (!ca.isEmpty()) DirectoryAccess.forLookup(bootstrap,ca);
                            data.remove("directoryCA");
                            value=data.toString();
                            store.save("profile",new JSONObject().put("origin",host).put("directory",home).put("directoryCA",ca)
                                .put("key",desktopKey).put("device",data.getString("device"))
                                .put("expires",data.getLong("expires")).toString());
                            known=true;
                        }
                        invite="";
                        break;
                    case "logout": forget(); break;
                }
                return result(reply.code(),value);
            }
        } catch (Exception ex) {
            if (known && generation==epoch && client==http && auth.equals(cookie)) cookie="";
            throw ex;
        } finally {
            if (temp!=null) temp.delete();
        }
    }
    synchronized void disconnect() {
        if (events!=null) events.cancel();
        events=null;
    }
    synchronized void stream(String ticket, WebSocketListener listener) throws IOException {
        if (!TOKEN.matcher(ticket).matches() || cookie.isEmpty() || !isOrigin(origin))
            throw new IOException("Connection lost");
        disconnect();
        Request request = new Request.Builder().url(origin+"/mobile/events")
            .header("Origin",origin).header("Cookie",cookie)
            .header("Sec-WebSocket-Protocol","tcode-phone-v1, "+ticket).build();
        events=http.newWebSocket(request,listener);
    }
    synchronized boolean current(WebSocket socket) { return socket==events; }
    synchronized void lost(WebSocket socket) {
        if (socket==events && known) cookie="";
    }
}
