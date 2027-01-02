package com.benchthread.mobile;

import android.content.Context;
import android.content.SharedPreferences;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;
import android.util.Base64;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.security.KeyFactory;
import java.security.KeyPairGenerator;
import java.security.KeyStore;
import java.security.MessageDigest;
import java.security.PrivateKey;
import java.security.PublicKey;
import java.security.SecureRandom;
import java.security.Signature;
import java.security.spec.ECGenParameterSpec;
import java.security.spec.X509EncodedKeySpec;
import java.util.Arrays;
import java.util.Locale;
import javax.crypto.Cipher;
import javax.crypto.KeyGenerator;
import javax.crypto.SecretKey;
import javax.crypto.spec.GCMParameterSpec;
import org.json.JSONObject;

/** Android only. The signing key never leaves this app's hardware/OS protected key store. */
final class DeviceStore {
    private static final int B64 = Base64.URL_SAFE | Base64.NO_WRAP | Base64.NO_PADDING;
    private static final String SIGN = "BenchThread.phone.v1", CACHE = "BenchThread.private.v1";
    private final SharedPreferences prefs;

    DeviceStore(Context context) {
        prefs = context.getSharedPreferences("pairedPC", Context.MODE_PRIVATE);
    }
    private KeyStore keys() throws Exception {
        KeyStore ks = KeyStore.getInstance("AndroidKeyStore");
        ks.load(null);
        return ks;
    }
    synchronized String newPhoneKey() throws Exception {
        clear();
        KeyPairGenerator gen = KeyPairGenerator.getInstance("EC", "AndroidKeyStore");
        gen.initialize(new KeyGenParameterSpec.Builder(SIGN, KeyProperties.PURPOSE_SIGN)
            .setAlgorithmParameterSpec(new ECGenParameterSpec("secp256r1"))
            .setDigests(KeyProperties.DIGEST_SHA256).build());
        return Base64.encodeToString(gen.generateKeyPair().getPublic().getEncoded(), B64);
    }
    static String nonce() {
        byte[] data = new byte[32];
        new SecureRandom().nextBytes(data);
        return Base64.encodeToString(data, B64);
    }
    static String hash(String value) throws Exception {
        byte[] result = MessageDigest.getInstance("SHA-256").digest(value.getBytes(StandardCharsets.UTF_8));
        StringBuilder encoded = new StringBuilder();
        for (byte b : result) encoded.append(String.format(Locale.ROOT, "%02x", b & 255));
        return encoded.toString();
    }
    static String transcript(String... fields) {
        return "BenchThread/v1\n" + String.join("\n", fields);
    }
    static String code(String invite, String publicKey, String pcKey, String claim) throws Exception {
        String hash = hash(transcript("pair", invite, publicKey, pcKey, claim));
        return String.format(Locale.ROOT, "%06d", Long.parseLong(hash.substring(0, 8), 16) % 1000000);
    }
    static boolean trusted(String remoteKey, String signature, String... fields) throws Exception {
        PublicKey pc = KeyFactory.getInstance("EC").generatePublic(new X509EncodedKeySpec(Base64.decode(remoteKey,B64)));
        Signature verifier = Signature.getInstance("SHA256withECDSA");
        verifier.initVerify(pc);
        verifier.update(transcript(fields).getBytes(StandardCharsets.UTF_8));
        return verifier.verify(Base64.decode(signature,B64));
    }
    String sign(String... fields) throws Exception {
        Signature proof = Signature.getInstance("SHA256withECDSA");
        proof.initSign((PrivateKey) keys().getKey(SIGN, null));
        proof.update(transcript(fields).getBytes(StandardCharsets.UTF_8));
        return Base64.encodeToString(proof.sign(), B64);
    }
    private SecretKey secret() throws Exception {
        KeyStore ks = keys();
        if (ks.containsAlias(CACHE)) return (SecretKey) ks.getKey(CACHE, null);
        KeyGenerator generator = KeyGenerator.getInstance("AES","AndroidKeyStore");
        generator.init(new KeyGenParameterSpec.Builder(CACHE, KeyProperties.PURPOSE_ENCRYPT | KeyProperties.PURPOSE_DECRYPT)
            .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
            .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE).build());
        return generator.generateKey();
    }
    synchronized String read(String name) throws Exception {
        String data = prefs.getString(name, null);
        if (data == null) return "";
        byte[] raw = Base64.decode(data, B64);
        Cipher c = Cipher.getInstance("AES/GCM/NoPadding");
        c.init(Cipher.DECRYPT_MODE, secret(), new GCMParameterSpec(128, raw, 0, 12));
        c.updateAAD(name.getBytes(StandardCharsets.UTF_8));
        return new String(c.doFinal(raw,12,raw.length - 12), StandardCharsets.UTF_8);
    }
    synchronized JSONObject profile() throws Exception {
        String data = read("profile");
        return data.isEmpty() ? null : new JSONObject(data);
    }
    synchronized void save(String name, String plain) throws Exception {
        if (plain.isEmpty()) {
            prefs.edit().remove(name).apply();
            return;
        }
        Cipher c = Cipher.getInstance("AES/GCM/NoPadding");
        c.init(Cipher.ENCRYPT_MODE, secret());
        c.updateAAD(name.getBytes(StandardCharsets.UTF_8));
        byte[] payload = c.doFinal(plain.getBytes(StandardCharsets.UTF_8));
        byte[] bundle = Arrays.copyOf(c.getIV(), 12 + payload.length);
        System.arraycopy(payload,0,bundle,12,payload.length);
        if (!prefs.edit().putString(name, Base64.encodeToString(bundle,B64)).commit())
            throw new IOException("Cannot retain phone state");
    }
    synchronized void clear() throws Exception {
        KeyStore ks = keys();
        for (String id : new String[]{SIGN, CACHE}) if (ks.containsAlias(id)) ks.deleteEntry(id);
        if (!prefs.edit().clear().commit()) throw new IOException("Unable to remove device");
    }
}
