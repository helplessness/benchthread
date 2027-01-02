package com.benchthread.mobile;

import android.content.Context;
import android.util.Base64;
import com.getcapacitor.JSObject;
import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.RandomAccessFile;
import java.util.LinkedHashMap;

/** Bounded chunks keep multi-megabyte files off the WebView's message channel. */
final class LocalFiles {
    private final File root;
    private final LinkedHashMap<String, File> active = new LinkedHashMap<>();

    LocalFiles(Context context) {
        root = new File(context.getCacheDir(),"phone-transfer");
        root.mkdirs();
        File[] stale = root.listFiles();
        if (stale!=null) for (File file:stale) file.delete();
    }
    private String create() throws IOException {
        while(active.size()>=4) take(active.keySet().iterator().next()).delete();
        String key=DeviceStore.nonce();
        active.put(key,File.createTempFile("item",null,root));
        return key;
    }
    synchronized File take(String key) throws IOException {
        File file = active.remove(key);
        if (file==null) throw new IOException("Transfer not found");
        return file;
    }
    synchronized void clear() {
        for (File file: active.values()) file.delete();
        active.clear();
    }
    synchronized String write(String key, int offset, String data) throws IOException {
        if (key.isEmpty() && offset==0) key=create();
        File file=active.get(key);
        byte[] part=Base64.decode(data,Base64.NO_WRAP);
        if (file==null || file.length()!=offset || part.length>262144 || offset+part.length>PhoneTransport.FILE_LIMIT)
            throw new IOException("Invalid transfer");
        try (FileOutputStream out=new FileOutputStream(file,true)) { out.write(part); }
        return key;
    }
    String receive(InputStream input) throws IOException {
        File temp=File.createTempFile("item",null,root);
        try (FileOutputStream out=new FileOutputStream(temp)) {
            byte[] block=new byte[32768];
            int total=0, len;
            while ((len=input.read(block))!=-1) {
                if ((total+=len)>PhoneTransport.FILE_LIMIT) throw new IOException("File too large");
                out.write(block,0,len);
            }
        } catch (Exception e) { temp.delete(); throw e; }
        synchronized (this) {
            while(active.size()>=4) take(active.keySet().iterator().next()).delete();
            String key=DeviceStore.nonce();
            active.put(key,temp);
            return key;
        }
    }
    synchronized JSObject read(String key, int offset) throws IOException {
        File file=active.get(key);
        if (file==null || offset<0 || offset>file.length()) throw new IOException("Transfer lost");
        byte[] part = new byte[(int)Math.min(196608,file.length()-offset)];
        try (RandomAccessFile input=new RandomAccessFile(file,"r")) {
            input.seek(offset);
            input.readFully(part);
        }
        boolean finished = offset+part.length==file.length();
        if (finished) take(key).delete();
        return new JSObject().put("data", Base64.encodeToString(part, Base64.NO_WRAP)).put("done",finished);
    }
}
