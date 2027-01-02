package com.benchthread.mobile;

import android.content.pm.PackageManager;
import android.graphics.Color;
import android.graphics.drawable.GradientDrawable;
import android.view.Gravity;
import android.view.View;
import android.widget.Button;
import android.widget.FrameLayout;
import android.widget.TextView;
import androidx.core.graphics.Insets;
import androidx.core.view.ViewCompat;
import androidx.core.view.WindowInsetsCompat;
import com.journeyapps.barcodescanner.CaptureActivity;
import com.journeyapps.barcodescanner.DecoratedBarcodeView;
import com.journeyapps.barcodescanner.Size;

/** Keep the phone upright. Camera lifecycle, permissions and decoding belong to ZXing. */
public final class PairScanActivity extends CaptureActivity {
    private int dp(int units) {
        return Math.round(getResources().getDisplayMetrics().density * units);
    }
    private Button action(String text) {
        Button button = new Button(this);
        button.setAllCaps(false);
        button.setText(text);
        button.setTextSize(15);
        button.setTextColor(Color.WHITE);
        button.setMinWidth(dp(56));
        button.setMinimumWidth(dp(56));
        button.setPadding(dp(14),0,dp(14),0);
        GradientDrawable bg = new GradientDrawable();
        bg.setColor(0x990c201c);
        bg.setCornerRadius(dp(24));
        bg.setStroke(dp(1),0x55ffffff);
        button.setBackground(bg);
        return button;
    }
    @Override protected DecoratedBarcodeView initializeContent() {
        DecoratedBarcodeView camera = super.initializeContent();
        camera.getStatusView().setVisibility(View.GONE);
        camera.getViewFinder().setMaskColor(0xcc071d18);
        camera.getViewFinder().setLaserVisibility(false);
        int edge = Math.min(dp(300), Math.round(getResources().getDisplayMetrics().widthPixels * .75f));
        camera.getBarcodeView().setFramingRectSize(new Size(edge,edge));

        View frame = new View(this);
        GradientDrawable guide = new GradientDrawable();
        guide.setColor(Color.TRANSPARENT);
        guide.setStroke(dp(2),0xff91f5ca);
        guide.setCornerRadius(dp(6));
        frame.setBackground(guide);
        camera.addView(frame,new FrameLayout.LayoutParams(edge,edge,Gravity.CENTER));

        FrameLayout controls = new FrameLayout(this);
        camera.addView(controls, new FrameLayout.LayoutParams(-1,-1));
        ViewCompat.setOnApplyWindowInsetsListener(controls,(view,insets)->{
            Insets safe=insets.getInsets(WindowInsetsCompat.Type.systemBars() | WindowInsetsCompat.Type.displayCutout());
            view.setPadding(safe.left+dp(20),safe.top+dp(20),safe.right+dp(20),safe.bottom+dp(30));
            return insets;
        });
        Button cancel = action("返回");
        cancel.setOnClickListener(view->finish());
        controls.addView(cancel,new FrameLayout.LayoutParams(-2,dp(48),Gravity.START|Gravity.TOP));
        if (getPackageManager().hasSystemFeature(PackageManager.FEATURE_CAMERA_FLASH)) {
            Button light = action("补光");
            light.setOnClickListener(view->{
                if (view.isSelected()) camera.setTorchOff(); else camera.setTorchOn();
                view.setSelected(!view.isSelected());
                light.setText(view.isSelected()?"关闭补光":"补光");
            });
            controls.addView(light,new FrameLayout.LayoutParams(-2,dp(48),Gravity.END|Gravity.TOP));
        }
        TextView hint = new TextView(this);
        hint.setGravity(Gravity.CENTER);
        hint.setTextColor(Color.WHITE);
        hint.setTextSize(16);
        hint.setLineSpacing(dp(7),1);
        hint.setShadowLayer(dp(4),0,dp(1),0xcc05120e);
        hint.setText("对准电脑上的配对码\n设置 → 移动访问 → 远程访问");
        controls.addView(hint,new FrameLayout.LayoutParams(-1,-2,Gravity.CENTER_HORIZONTAL | Gravity.BOTTOM));
        return camera;
    }
}
