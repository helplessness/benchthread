package com.benchthread.mobile;

import java.io.ByteArrayInputStream;
import java.io.IOException;
import okhttp3.OkHttpClient;
import org.junit.Test;
import static org.junit.Assert.*;

public class PhoneTransportTest {
    @Test public void newRouteDoesNotReplayOrLoseOwnershipOfPendingRequests() {
        OkHttpClient old = new OkHttpClient.Builder().followRedirects(false).retryOnConnectionFailure(false).build();
        OkHttpClient next = PhoneTransport.onNewRoute(old);
        assertNotSame(old.connectionPool(), next.connectionPool());
        assertSame(old.dispatcher(), next.dispatcher());
        assertFalse(next.retryOnConnectionFailure());
        assertFalse(next.followRedirects());
    }
    @Test public void onlyValidInvitationsAreAccepted() throws Exception {
        String secret="a".repeat(43), suffix="/#invite="+secret;
        String host="https://desk.example.test";
        assertEquals(host,PhoneTransport.pairingOrigin(host+suffix));
        for(String value:new String[]{"http://desk.example.test"+suffix,
            "https://localhost"+suffix,host+":8443"+suffix,"https://u:p@desk.example.test"+suffix,
            host+"/mobile"+suffix,host+"/?invite="+secret,host+suffix+"/",host+suffix.substring(1),
            host+suffix.substring(0,suffix.length()-1),"https://192.168.1.1"+suffix}) {
            assertThrows(IOException.class,()->PhoneTransport.pairingOrigin(value));
        }
    }
    @Test public void discoveryIsConfinedToOneQuickSubdomain() {
        String host="https://demo-11.trycloudflare.com";
        assertTrue(PhoneTransport.quick(host));
        assertFalse(PhoneTransport.quick(host+".example.org"));
        assertFalse(PhoneTransport.quick("https://desk.example.org"));
        assertFalse(PhoneTransport.quick(host+"/admin"));
    }
    @Test public void pairingCodeMatchesThePythonDesktop() throws Exception {
        assertEquals("532015",DeviceStore.code("invite","android","pc","request"));
        assertNotEquals("532015",DeviceStore.code("invite","pc","android","request"));
    }
    @Test public void responsesAreSizeBounded() throws Exception {
        assertEquals(42,PhoneTransport.read(new ByteArrayInputStream(new byte[42]),42).length);
        assertThrows(IOException.class,()->PhoneTransport.read(new ByteArrayInputStream(new byte[43]),42));
    }
    @Test public void operatorLookupIsNotAnArbitraryProxy() {
        assertTrue(DirectoryAccess.accepts("https://lab.example.org:8443",false));
        assertTrue(DirectoryAccess.accepts("https://192.168.20.7:33443",true));
        assertFalse(DirectoryAccess.accepts("https://192.168.20.7:33443",false));
        for(String url:new String[]{"https://lab.example.org:65536","https://10.10.300.8:34",
                "https://127.0.0.1:4412","https://169.254.169.254","https://go.trycloudflare.com:8443",
                "http://lab.example.org","https://lab.example.org/x","https://u:p@host.example.org",
                "https://a.example.org#1234","https://10.00.2.1"}) {
            assertFalse(DirectoryAccess.accepts(url,true));
        }
    }
}
