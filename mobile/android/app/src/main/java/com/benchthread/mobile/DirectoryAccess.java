package com.benchthread.mobile;

import java.io.ByteArrayInputStream;
import java.security.KeyStore;
import java.security.cert.CertificateFactory;
import java.security.cert.X509Certificate;
import java.util.Base64;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import javax.net.ssl.SSLContext;
import javax.net.ssl.TrustManagerFactory;
import javax.net.ssl.X509TrustManager;
import okhttp3.OkHttpClient;

/** A directory can suggest a temporary address. It cannot authenticate the computer. */
final class DirectoryAccess {
    private static final Pattern HTTPS = Pattern.compile("(https://[a-z0-9.-]+)(?::([1-9][0-9]{0,4}))?");
    private static final Pattern LOCAL = Pattern.compile(
        "https://(?:10\\.[0-9]+|172\\.(?:1[6-9]|2[0-9]|3[01])|192\\.168)\\.[0-9]+\\.[0-9]+");

    static boolean accepts(String value, boolean privateCA) {
        Matcher m = HTTPS.matcher(value);
        if (value.length() > 260 || !m.matches()) return false;
        if (m.group(2) != null && Integer.parseInt(m.group(2)) > 65535) return false;
        String host = m.group(1);
        if (host.equals("https://trycloudflare.com") || host.endsWith(".trycloudflare.com")) return false;
        if (host.matches(PhoneTransport.DOMAIN)) return true;
        if (!privateCA || !LOCAL.matcher(host).matches()) return false;
        for (String octet:host.substring(8).split("\\.")) {
            if (!octet.matches("0|[1-9][0-9]{0,2}") || Integer.parseInt(octet) > 255) return false;
        }
        return true;
    }

    /** Separate trust store for a lab's address lookup. Keep standard hostname checks. */
    static OkHttpClient forLookup(OkHttpClient base,String ca) throws Exception {
        if (ca.isEmpty()) return base;
        if (ca.length() > 11000) throw new IllegalArgumentException("Invalid CA");
        ByteArrayInputStream der = new ByteArrayInputStream(Base64.getDecoder().decode(ca));
        X509Certificate cert = (X509Certificate) CertificateFactory.getInstance("X.509").generateCertificate(der);
        if (der.available()!=0 || cert.getBasicConstraints() < 0) throw new IllegalArgumentException("Invalid CA");
        cert.checkValidity();
        KeyStore roots = KeyStore.getInstance(KeyStore.getDefaultType());
        roots.load(null,null);
        roots.setCertificateEntry("operator",cert);
        TrustManagerFactory manager = TrustManagerFactory.getInstance(TrustManagerFactory.getDefaultAlgorithm());
        manager.init(roots);
        X509TrustManager trust = (X509TrustManager)manager.getTrustManagers()[0];
        SSLContext ctx = SSLContext.getInstance("TLS");
        ctx.init(null,new X509TrustManager[]{trust},null);
        return base.newBuilder().sslSocketFactory(ctx.getSocketFactory(),trust).build();
    }
}
