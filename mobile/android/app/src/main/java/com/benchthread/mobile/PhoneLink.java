package com.benchthread.mobile;

import android.app.Activity;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.content.Context;
import android.content.Intent;
import android.Manifest;
import android.net.ConnectivityManager;
import android.net.Network;
import android.net.Uri;
import android.os.Build;
import androidx.activity.result.ActivityResult;
import androidx.core.app.NotificationCompat;
import com.getcapacitor.JSObject;
import com.getcapacitor.PermissionState;
import com.getcapacitor.Plugin;
import com.getcapacitor.PluginCall;
import com.getcapacitor.PluginMethod;
import com.getcapacitor.annotation.ActivityCallback;
import com.getcapacitor.annotation.CapacitorPlugin;
import com.getcapacitor.annotation.Permission;
import com.getcapacitor.annotation.PermissionCallback;
import com.journeyapps.barcodescanner.ScanOptions;
import com.google.zxing.client.android.Intents;
import java.io.File;
import java.io.FileInputStream;
import java.io.OutputStream;
import java.util.concurrent.Executors;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.atomic.AtomicBoolean;
import okhttp3.Response;
import okhttp3.WebSocket;
import okhttp3.WebSocketListener;
import org.json.JSONObject;

@CapacitorPlugin(name="PhoneLink", permissions={
    @Permission(alias="alerts", strings={Manifest.permission.POST_NOTIFICATIONS})
})
public class PhoneLink extends Plugin {
    private final ExecutorService net=Executors.newFixedThreadPool(5);
    private final ExecutorService queue=Executors.newSingleThreadExecutor();
    private DeviceStore store;
    private PhoneTransport transport;
    private LocalFiles files;
    private ConnectivityManager network;
    private NotificationManager notifications;
    private final AtomicBoolean connecting=new AtomicBoolean();
    private String streamId="";
    private final ConnectivityManager.NetworkCallback changes=new ConnectivityManager.NetworkCallback() {
        @Override public void onAvailable(Network n) {
            transport.routeChanged();
            notifyListeners("online",new JSObject());
        }
    };

    @Override public void load() {
        Context context=getContext();
        store=new DeviceStore(context);
        files=new LocalFiles(context);
        transport=new PhoneTransport(context,store,files);
        network=context.getSystemService(ConnectivityManager.class);
        network.registerDefaultNetworkCallback(changes);
        notifications=context.getSystemService(NotificationManager.class);
        notifications.createNotificationChannel(new NotificationChannel("updates","电脑上的任务",
                NotificationManager.IMPORTANCE_DEFAULT));
    }
    @Override protected void handleOnDestroy() {
        try { network.unregisterNetworkCallback(changes); } catch(RuntimeException ignored) {}
        transport.reset();
        queue.shutdown();
        net.shutdownNow();
    }
    private interface Operation { JSObject run() throws Exception; }
    private void execute(ExecutorService thread,PluginCall call, Operation op,String error) {
        thread.execute(()-> {
            try { call.resolve(op.run()); }
            catch(Exception ex) { call.reject(error); }
        });
    }
    @PluginMethod public void state(PluginCall call) {
        execute(queue,call,()->transport.info(),"本机配对记录不可用，请移除后重新扫码");
    }
    @PluginMethod public void suggest(PluginCall call) {
        execute(queue,call,()->{
            transport.suggest(call.getString("tag",""));
            return new JSObject();
        },"请核对电脑端显示的地址");
    }
    @PluginMethod public void forget(PluginCall call) {
        execute(queue,call,()->{
            transport.forget();
            notifications.cancelAll();
            return new JSObject();
        },"未能清除配对，请先在电脑上移除手机");
    }
    @PluginMethod public void connect(PluginCall call) {
        if (!connecting.compareAndSet(false,true)) {
            call.resolve(new JSObject().put("state","offline"));
            return;
        }
        execute(net,call,()->{
            try { return new JSObject().put("state",transport.reconnect()); }
            finally { connecting.set(false); }
        },"暂时连不上电脑");
    }
    @PluginMethod public void post(PluginCall call) {
        execute(net,call,()->transport.post(call.getString("action",""),
            call.getObject("body",new JSObject()),call.getString("file","")),"未能确认电脑的响应");
    }
    @PluginMethod public void writePart(PluginCall call) {
        execute(queue,call,()->new JSObject().put("file",files.write(call.getString("file",""),
            call.getInt("offset",-1),call.getString("data",""))),"文件传输中断");
    }
    @PluginMethod public void readPart(PluginCall call) {
        execute(queue,call,()->files.read(call.getString("file",""),call.getInt("offset",-1)),"文件传输中断");
    }
    @PluginMethod public void subscribe(PluginCall call) {
        String id=call.getString("id","");
        String ticket=call.getString("ticket","");
        try {
            streamId=id;
            transport.stream(ticket,new WebSocketListener(){
                @Override public void onMessage(WebSocket socket,String data) {
                    if (transport.current(socket)) notifyListeners("update",new JSObject().put("id",id).put("data",data));
                }
                private void close(WebSocket socket,int code,String reason) {
                    if (!transport.current(socket)) return;
                    transport.lost(socket);
                    notifyListeners("update",new JSObject().put("id",id).put("code",code).put("reason",reason));
                }
                @Override public void onClosing(WebSocket socket,int code,String reason) {
                    close(socket,code,reason);
                    socket.close(1000,"");
                }
                @Override public void onFailure(WebSocket socket,Throwable e,Response response) {
                    close(socket,1006,"");
                }
            });
            call.resolve();
        } catch(Exception ex) { call.reject("无法接收实时更新"); }
    }
    @PluginMethod public void closeStream(PluginCall call) {
        if (streamId.equals(call.getString("id",""))) transport.disconnect();
        call.resolve();
    }

    @PluginMethod public void scan(PluginCall call) {
        if (call.getBoolean("album",false)) {
            Intent intent=new Intent(Intent.ACTION_OPEN_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE).setType("image/*");
            startActivityForResult(call,intent,"scanned");
        } else {
            ScanOptions options=new ScanOptions().setDesiredBarcodeFormats(ScanOptions.QR_CODE)
                .setCaptureActivity(PairScanActivity.class).setBeepEnabled(false)
                .setBarcodeImageEnabled(false).setOrientationLocked(false);
            startActivityForResult(call,options.createScanIntent(getActivity()),"scanned");
        }
    }
    @ActivityCallback private void scanned(PluginCall call,ActivityResult result) {
        if (call==null) return;
        Intent data=result.getData();
        if (result.getResultCode()!=Activity.RESULT_OK || data==null) {
            call.resolve(new JSObject().put("cancelled",true));
            return;
        }
        execute(queue,call,()->{
            String url=call.getBoolean("album",false)
                ? QrReader.read(getContext().getContentResolver(),data.getData())
                : data.getStringExtra(Intents.Scan.RESULT);
            transport.scan(url);
            return transport.info();
        },"未识别到远程配对码，请在电脑上打开「移动访问 → 远程访问」");
    }
    @PluginMethod public void saveFile(PluginCall call) {
        String filename=call.getString("name","download").replaceAll("[/\\\\\\p{Cntrl}]","_");
        Intent choose=new Intent(Intent.ACTION_CREATE_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE)
            .setType("application/octet-stream").putExtra(Intent.EXTRA_TITLE,filename);
        startActivityForResult(call,choose,"chosen");
    }
    @ActivityCallback private void chosen(PluginCall call,ActivityResult result) {
        if (call==null) return;
        execute(queue,call,()->{
            File file=files.take(call.getString("file",""));
            boolean saved=false;
            try {
                Uri target=result.getData()==null ? null : result.getData().getData();
                if (result.getResultCode()==Activity.RESULT_OK && target!=null && "content".equals(target.getScheme())) {
                    try (FileInputStream in=new FileInputStream(file);
                         OutputStream out=getContext().getContentResolver().openOutputStream(target,"w")) {
                        byte[] data=new byte[32768];
                        int n;
                        while ((n=in.read(data))!=-1) out.write(data,0,n);
                        saved=true;
                    }
                }
            } finally { file.delete(); }
            return new JSObject().put("saved",saved);
        },"保存失败，请检查存储空间");
    }

    @PluginMethod public void cache(PluginCall call) {
        execute(queue,call,()->{
            String key=call.getString("name","");
            JSONObject profile=store.profile();
            if (profile==null || !key.equals("cache."+profile.getString("device"))) return new JSObject();
            if (call.hasOption("value")) {
                String value=call.getString("value","");
                if (value.length()>512*1024) throw new IllegalArgumentException();
                store.save(key,value);
                return new JSObject();
            }
            return new JSObject().put("value",store.read(key));
        },"无法保存草稿");
    }
    @PluginMethod public void allowAlerts(PluginCall call) {
        if (Build.VERSION.SDK_INT>=33 && getPermissionState("alerts")!=PermissionState.GRANTED)
            requestPermissionForAlias("alerts",call,"granted");
        else granted(call);
    }
    @PermissionCallback private void granted(PluginCall call) {
        if (call!=null) call.resolve(new JSObject().put("granted",notifications.areNotificationsEnabled()));
    }
    @PluginMethod public void alert(PluginCall call) {
        int count=Math.max(0,Math.min(999,call.getInt("count",0)));
        if (count==0) notifications.cancel(1);
        else if (notifications.areNotificationsEnabled()) {
            Intent view=new Intent(getContext(),MainActivity.class).setAction("com.benchthread.mobile.NOTICES");
            PendingIntent open=PendingIntent.getActivity(getContext(),1,view,
                PendingIntent.FLAG_UPDATE_CURRENT|PendingIntent.FLAG_IMMUTABLE);
            notifications.notify(1,new NotificationCompat.Builder(getContext(),"updates")
                .setSmallIcon(R.drawable.mark).setAutoCancel(true).setOnlyAlertOnce(true)
                .setVisibility(NotificationCompat.VISIBILITY_PRIVATE)
                .setContentTitle("BenchThread · 电脑任务").setContentText("有 "+count+" 条新进展，轻触查看")
                .setContentIntent(open).build());
        }
        call.resolve();
    }
}
