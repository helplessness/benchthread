package com.benchthread.mobile;

import android.content.Context;
import android.net.nsd.NsdManager;
import android.net.nsd.NsdServiceInfo;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.TimeUnit;

/** A DNS-SD record is a hint, never proof of identity. Only Quick hostnames qualify. */
final class Discovery {
    private static final String SERVICE = "_bt-mobile._tcp.";
    @SuppressWarnings("deprecation")
    static String find(Context context, String id) {
        NsdManager manager = context.getSystemService(NsdManager.class);
        if (manager == null) return "";
        ArrayBlockingQueue<String> answer = new ArrayBlockingQueue<>(1);
        NsdManager.DiscoveryListener discovery = new NsdManager.DiscoveryListener() {
            public void onDiscoveryStarted(String type) {}
            public void onDiscoveryStopped(String type) {}
            public void onStartDiscoveryFailed(String type, int code) { answer.offer(""); }
            public void onStopDiscoveryFailed(String type, int code) {}
            public void onServiceLost(NsdServiceInfo service) {}
            public void onServiceFound(NsdServiceInfo service) {
                if (!service.getServiceName().equalsIgnoreCase("BenchThread-" + id)) return;
                try {
                    manager.resolveService(service, new NsdManager.ResolveListener() {
                        public void onResolveFailed(NsdServiceInfo ignored, int failure) { answer.offer(""); }
                        public void onServiceResolved(NsdServiceInfo info) {
                            byte[] value = info.getAttributes().get("host");
                            if (value == null || value.length > 128) return;
                            String origin = "https://" + new String(value,java.nio.charset.StandardCharsets.US_ASCII);
                            if (PhoneTransport.quick(origin)) answer.offer(origin);
                        }
                    });
                } catch (RuntimeException e) { answer.offer(""); }
            }
        };
        try {
            manager.discoverServices(SERVICE, NsdManager.PROTOCOL_DNS_SD, discovery);
            String found = answer.poll(2800, TimeUnit.MILLISECONDS);
            return found == null ? "" : found;
        } catch (InterruptedException ex) {
            Thread.currentThread().interrupt();
        } catch (RuntimeException ignored) {
            // Android local-network privacy controls, airplane mode or Wi-Fi disabled.
        } finally {
            try { manager.stopServiceDiscovery(discovery); } catch (RuntimeException ignored) {}
        }
        return "";
    }
}
