package com.benchthread.mobile;

import android.content.ContentResolver;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.net.Uri;
import com.google.zxing.BinaryBitmap;
import com.google.zxing.RGBLuminanceSource;
import com.google.zxing.common.HybridBinarizer;
import com.google.zxing.qrcode.QRCodeReader;
import java.io.IOException;
import java.io.InputStream;

final class QrReader {
    private QrReader() {}
    static String read(ContentResolver resolver, Uri uri) throws Exception {
        if (uri==null || !"content".equals(uri.getScheme())) throw new IOException();
        byte[] data;
        try(InputStream in=resolver.openInputStream(uri)) {
            data=PhoneTransport.read(in,16*1024*1024);
        }
        BitmapFactory.Options opt=new BitmapFactory.Options();
        opt.inJustDecodeBounds=true;
        BitmapFactory.decodeByteArray(data,0,data.length,opt);
        if (opt.outHeight<=0 || opt.outWidth<=0) throw new IOException();
        opt.inJustDecodeBounds=false;
        opt.inSampleSize=1;
        while(Math.max(opt.outHeight,opt.outWidth)/opt.inSampleSize>2200) opt.inSampleSize*=2;
        Bitmap bitmap=BitmapFactory.decodeByteArray(data,0,data.length,opt);
        if (bitmap==null) throw new IOException();
        int w=bitmap.getWidth(), h=bitmap.getHeight();
        int[] px=new int[w*h];
        bitmap.getPixels(px,0,w,0,0,w,h);
        bitmap.recycle();
        BinaryBitmap picture=new BinaryBitmap(new HybridBinarizer(new RGBLuminanceSource(w,h,px)));
        return new QRCodeReader().decode(picture).getText();
    }
}
