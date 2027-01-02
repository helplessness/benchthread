package com.benchthread.mobile;

import android.os.Bundle;
import android.content.Intent;
import android.net.Uri;
import android.view.ViewGroup;
import android.webkit.WebView;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import androidx.activity.OnBackPressedCallback;
import androidx.core.graphics.Insets;
import androidx.core.view.ViewCompat;
import androidx.core.view.WindowInsetsCompat;
import androidx.core.view.WindowCompat;
import androidx.core.view.WindowInsetsControllerCompat;
import androidx.webkit.WebViewFeature;
import com.getcapacitor.Bridge;
import com.getcapacitor.BridgeActivity;
import com.getcapacitor.BridgeWebViewClient;
import java.io.ByteArrayInputStream;
import java.io.IOException;
import java.util.Collections;

/** Only installed resources may run in the privileged WebView. */
public class MainActivity extends BridgeActivity {
    @Override protected void onCreate(Bundle state) {
        registerPlugin(PhoneLink.class);
        super.onCreate(state);
        if (android.os.Build.VERSION.SDK_INT >= 33) setRecentsScreenshotEnabled(false);
        WebView web = bridge.getWebView();
        if (!WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER)) {
            web.stopLoading();
            web.removeJavascriptInterface("androidBridge");
            web.getSettings().setJavaScriptEnabled(false);
            web.loadDataWithBaseURL(null, "<meta charset=utf-8><p>请更新 Android System WebView 后重新打开 BenchThread。</p>",
                "text/html","utf-8",null);
            return;
        }
        // Capacitor 7's automatic margins consume IME insets without using them.
        // Resize the whole WebView once, including cutouts, navigation and the
        // keyboard. Do not estimate IME height from a hard-coded viewport size.
        WindowCompat.setDecorFitsSystemWindows(getWindow(), false);
        ViewCompat.setOnApplyWindowInsetsListener(web, (view,insets) -> {
            Insets margin=insets.getInsets(WindowInsetsCompat.Type.systemBars() |
                    WindowInsetsCompat.Type.displayCutout() | WindowInsetsCompat.Type.ime());
            ViewGroup.MarginLayoutParams layout=(ViewGroup.MarginLayoutParams)view.getLayoutParams();
            if (layout.leftMargin!=margin.left || layout.topMargin!=margin.top ||
                    layout.rightMargin!=margin.right || layout.bottomMargin!=margin.bottom) {
                layout.setMargins(margin.left,margin.top,margin.right,margin.bottom);
                view.setLayoutParams(layout);
            }
            return WindowInsetsCompat.CONSUMED;
        });
        ViewCompat.requestApplyInsets(web);
        WindowInsetsControllerCompat bars=WindowCompat.getInsetsController(getWindow(), web);
        bars.setAppearanceLightStatusBars(true);
        bars.setAppearanceLightNavigationBars(true);
        web.getSettings().setAllowFileAccess(false);
        web.getSettings().setAllowContentAccess(false);
        web.getSettings().setMediaPlaybackRequiresUserGesture(true);
        bridge.setWebViewClient(new Client(bridge));
        getOnBackPressedDispatcher().addCallback(this,new OnBackPressedCallback(true) {
            @Override public void handleOnBackPressed() {
                web.evaluateJavascript("(function(){if(document.activeElement?.matches('input,textarea')){document.activeElement.blur();return true;}"+
                     "if(history.state){history.back();return true;}return false;})()",result->{
                    if (!"true".equals(result)) moveTaskToBack(true);
                });
            }
        });
    }
    @Override protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        if ("com.benchthread.mobile.NOTICES".equals(intent.getAction()) && bridge!=null)
            bridge.triggerWindowJSEvent("btNotices");
    }
    private final class Client extends BridgeWebViewClient {
        Client(Bridge bridge) { super(bridge); }
        private boolean local(Uri uri) {
            return "https".equals(uri.getScheme()) && "localhost".equals(uri.getEncodedAuthority());
        }
        private boolean allowed(Uri uri) {
            String path=uri.getPath();
            return local(uri) && path!=null && !path.contains("..") &&
                (path.equals("/") || path.equals("/index.html") || path.equals("/molstar.html")
                 || path.equals("/mcp-viewer.html") || path.startsWith("/assets/") || path.startsWith("/vendor/"));
        }
        @Override public boolean shouldOverrideUrlLoading(WebView v, WebResourceRequest request) {
            Uri uri=request.getUrl();
            return !allowed(uri) || (request.isForMainFrame() && !"/".equals(uri.getPath()));
        }
        @Override public boolean shouldOverrideUrlLoading(WebView view,String url) { return !allowed(Uri.parse(url)); }
        @Override public WebResourceResponse shouldInterceptRequest(WebView view,WebResourceRequest r) {
            Uri uri=r.getUrl();
            if (allowed(uri) && "GET".equals(r.getMethod())) {
                if (!"/mcp-viewer.html".equals(uri.getPath())) return super.shouldInterceptRequest(view,r);
                if (!r.isForMainFrame()) {
                    try {
                        String csp="sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline'; "+
                            "style-src 'unsafe-inline'; img-src data: blob:; font-src data:; media-src data: blob:; "+
                            "base-uri 'none'; form-action 'none'; connect-src 'none'; frame-ancestors 'self'";
                        return new WebResourceResponse("text/html","utf-8",200,"OK",
                            Collections.singletonMap("Content-Security-Policy",csp),getAssets().open("public/mcp-viewer.html"));
                    } catch(IOException ignored) {}
                }
            }
            return new WebResourceResponse("text/plain","utf-8",403,"Forbidden",
                Collections.emptyMap(),new ByteArrayInputStream(new byte[0]));
        }
    }
}
