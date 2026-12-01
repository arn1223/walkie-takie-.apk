package org.walkietalkie.pttwalkietalkie;

import android.graphics.Color;
import android.graphics.ImageFormat;
import android.graphics.SurfaceTexture;
import android.graphics.drawable.GradientDrawable;
import android.hardware.Camera;
import android.os.Bundle;
import android.view.Gravity;
import android.view.KeyEvent;
import android.view.Surface;
import android.view.TextureView;
import android.view.View;
import android.view.ViewGroup;
import android.widget.Button;
import android.widget.FrameLayout;
import android.widget.TextView;
import com.google.zxing.BarcodeFormat;
import com.google.zxing.BinaryBitmap;
import com.google.zxing.DecodeHintType;
import com.google.zxing.MultiFormatReader;
import com.google.zxing.PlanarYUVLuminanceSource;
import com.google.zxing.Result;
import com.google.zxing.common.HybridBinarizer;
import java.util.Collections;
import java.util.EnumMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ConcurrentLinkedQueue;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicBoolean;
import org.kivy.android.PythonActivity;

/**
 * Custom PythonActivity subclass:
 * 1. Intercepts physical hardware Volume-UP as PTT while keeping Volume-DOWN on Media Volume.
 * 2. Provides a lightweight live in-app Camera + ZXing Core QR code scanner overlay.
 */
public class WalkieActivity extends PythonActivity {

    private static final ConcurrentLinkedQueue<Integer> sKeyQueue = new ConcurrentLinkedQueue<Integer>();
    private static volatile boolean sInterceptEnabled = false;

    private static final ConcurrentLinkedQueue<String> sQrQueue = new ConcurrentLinkedQueue<String>();
    private static volatile WalkieActivity sInstance = null;

    private FrameLayout mQrOverlay = null;
    private Camera mCamera = null;
    private final AtomicBoolean mDecoding = new AtomicBoolean(false);
    private final ExecutorService mQrExecutor = Executors.newSingleThreadExecutor();
    private MultiFormatReader mQrReader = null;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        sInstance = this;
        Map<DecodeHintType, Object> hints = new EnumMap<DecodeHintType, Object>(DecodeHintType.class);
        hints.put(DecodeHintType.POSSIBLE_FORMATS, Collections.singletonList(BarcodeFormat.QR_CODE));
        hints.put(DecodeHintType.TRY_HARDER, Boolean.TRUE);
        mQrReader = new MultiFormatReader();
        mQrReader.setHints(hints);
    }

    @Override
    protected void onPause() {
        closeQrOverlaySync();
        super.onPause();
    }

    public static void enableVolumeIntercept(boolean enabled) {
        sInterceptEnabled = enabled;
        if (!enabled) {
            sKeyQueue.clear();
        }
    }

    public static int pollVolumeEvent() {
        Integer ev = sKeyQueue.poll();
        return ev == null ? -1 : ev.intValue();
    }

    public static boolean startQrScan() {
        final WalkieActivity act = sInstance;
        if (act == null) {
            return false;
        }
        sQrQueue.clear();
        act.runOnUiThread(new Runnable() {
            @Override
            public void run() {
                act.openQrOverlayUi();
            }
        });
        return true;
    }

    public static void cancelQrScan() {
        final WalkieActivity act = sInstance;
        if (act == null) {
            return;
        }
        act.runOnUiThread(new Runnable() {
            @Override
            public void run() {
                act.closeQrOverlaySync();
            }
        });
    }

    public static String pollQrResult() {
        String res = sQrQueue.poll();
        return res == null ? "" : res;
    }

    private void openQrOverlayUi() {
        if (mQrOverlay != null) {
            return;
        }
        final FrameLayout overlay = new FrameLayout(this);
        overlay.setBackgroundColor(Color.BLACK);

        final TextureView preview = new TextureView(this);
        overlay.addView(preview, new FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT
        ));

        View reticle = new View(this);
        GradientDrawable border = new GradientDrawable();
        border.setColor(Color.TRANSPARENT);
        border.setStroke(6, Color.rgb(30, 230, 80));
        border.setCornerRadius(16);
        reticle.setBackground(border);
        int boxPx = (int) (getResources().getDisplayMetrics().widthPixels * 0.65f);
        FrameLayout.LayoutParams retLp = new FrameLayout.LayoutParams(boxPx, boxPx, Gravity.CENTER);
        overlay.addView(reticle, retLp);

        TextView banner = new TextView(this);
        banner.setText("Point Camera at Friend's Walkie QR");
        banner.setTextColor(Color.WHITE);
        banner.setTextSize(16);
        banner.setGravity(Gravity.CENTER);
        banner.setBackgroundColor(Color.argb(170, 15, 20, 25));
        banner.setPadding(24, 48, 24, 24);
        overlay.addView(banner, new FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT, Gravity.TOP
        ));

        Button cancelBtn = new Button(this);
        cancelBtn.setText("Cancel Scan");
        cancelBtn.setTextColor(Color.WHITE);
        cancelBtn.setBackgroundColor(Color.rgb(170, 45, 45));
        cancelBtn.setPadding(40, 28, 40, 28);
        FrameLayout.LayoutParams btnLp = new FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT,
            Gravity.BOTTOM | Gravity.CENTER_HORIZONTAL
        );
        btnLp.bottomMargin = 64;
        cancelBtn.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                sQrQueue.offer("__CANCELLED__");
                closeQrOverlaySync();
            }
        });
        overlay.addView(cancelBtn, btnLp);

        preview.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                Camera cam = mCamera;
                if (cam != null) {
                    try {
                        cam.autoFocus(null);
                    } catch (Exception ignored) {
                    }
                }
            }
        });

        preview.setSurfaceTextureListener(new TextureView.SurfaceTextureListener() {
            @Override
            public void onSurfaceTextureAvailable(SurfaceTexture surface, int width, int height) {
                startCameraPreview(surface);
            }

            @Override
            public void onSurfaceTextureSizeChanged(SurfaceTexture surface, int width, int height) {
            }

            @Override
            public boolean onSurfaceTextureDestroyed(SurfaceTexture surface) {
                releaseCamera();
                return true;
            }

            @Override
            public void onSurfaceTextureUpdated(SurfaceTexture surface) {
            }
        });

        mQrOverlay = overlay;
        addContentView(overlay, new FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT
        ));
    }

    private void startCameraPreview(SurfaceTexture surface) {
        releaseCamera();
        try {
            int camId = 0;
            int count = Camera.getNumberOfCameras();
            Camera.CameraInfo info = new Camera.CameraInfo();
            for (int i = 0; i < count; i++) {
                Camera.getCameraInfo(i, info);
                if (info.facing == Camera.CameraInfo.CAMERA_FACING_BACK) {
                    camId = i;
                    break;
                }
            }
            Camera cam = Camera.open(camId);
            Camera.getCameraInfo(camId, info);
            int rotation = getWindowManager().getDefaultDisplay().getRotation();
            int degrees = 0;
            if (rotation == Surface.ROTATION_90) degrees = 90;
            else if (rotation == Surface.ROTATION_180) degrees = 180;
            else if (rotation == Surface.ROTATION_270) degrees = 270;
            int displayAngle = (info.orientation - degrees + 360) % 360;
            cam.setDisplayOrientation(displayAngle);

            Camera.Parameters params = cam.getParameters();
            params.setPreviewFormat(ImageFormat.NV21);
            List<String> focusModes = params.getSupportedFocusModes();
            if (focusModes != null) {
                if (focusModes.contains(Camera.Parameters.FOCUS_MODE_CONTINUOUS_PICTURE)) {
                    params.setFocusMode(Camera.Parameters.FOCUS_MODE_CONTINUOUS_PICTURE);
                } else if (focusModes.contains(Camera.Parameters.FOCUS_MODE_AUTO)) {
                    params.setFocusMode(Camera.Parameters.FOCUS_MODE_AUTO);
                }
            }
            List<Camera.Size> sizes = params.getSupportedPreviewSizes();
            if (sizes != null && !sizes.isEmpty()) {
                Camera.Size best = sizes.get(0);
                int bestDiff = Integer.MAX_VALUE;
                for (Camera.Size s : sizes) {
                    int diff = Math.abs(s.width - 960) + Math.abs(s.height - 720);
                    if (diff < bestDiff && s.width >= 480 && s.height >= 480) {
                        bestDiff = diff;
                        best = s;
                    }
                }
                params.setPreviewSize(best.width, best.height);
            }
            cam.setParameters(params);
            final Camera.Size pSize = cam.getParameters().getPreviewSize();
            cam.setPreviewTexture(surface);
            cam.setPreviewCallback(new Camera.PreviewCallback() {
                @Override
                public void onPreviewFrame(final byte[] data, Camera camera) {
                    if (data == null || mQrOverlay == null) {
                        return;
                    }
                    if (!mDecoding.compareAndSet(false, true)) {
                        return;
                    }
                    mQrExecutor.execute(new Runnable() {
                        @Override
                        public void run() {
                            try {
                                String text = decodeNv21Qr(data, pSize.width, pSize.height);
                                if (text != null && !text.isEmpty()) {
                                    sQrQueue.offer(text);
                                    runOnUiThread(new Runnable() {
                                        @Override
                                        public void run() {
                                            closeQrOverlaySync();
                                        }
                                    });
                                }
                            } finally {
                                mDecoding.set(false);
                            }
                        }
                    });
                }
            });
            cam.startPreview();
            mCamera = cam;
        } catch (Exception e) {
            sQrQueue.offer("__ERR__:" + e.getMessage());
            closeQrOverlaySync();
        }
    }

    private String decodeNv21Qr(byte[] data, int w, int h) {
        if (mQrReader == null || w <= 0 || h <= 0 || data.length < w * h) {
            return null;
        }
        int side = (Math.min(w, h) * 8) / 10;
        if (side < 64) side = Math.min(w, h);
        int left = Math.max(0, (w - side) / 2);
        int top = Math.max(0, (h - side) / 2);
        try {
            PlanarYUVLuminanceSource src = new PlanarYUVLuminanceSource(
                data, w, h, left, top, side, side, false
            );
            BinaryBitmap bmp = new BinaryBitmap(new HybridBinarizer(src));
            Result res = mQrReader.decodeWithState(bmp);
            return res != null ? res.getText() : null;
        } catch (Exception ignored) {
            return null;
        } finally {
            mQrReader.reset();
        }
    }

    private void releaseCamera() {
        Camera cam = mCamera;
        mCamera = null;
        if (cam != null) {
            try {
                cam.setPreviewCallback(null);
            } catch (Exception ignored) {
            }
            try {
                cam.stopPreview();
            } catch (Exception ignored) {
            }
            try {
                cam.release();
            } catch (Exception ignored) {
            }
        }
    }

    private void closeQrOverlaySync() {
        releaseCamera();
        View overlay = mQrOverlay;
        mQrOverlay = null;
        if (overlay != null && overlay.getParent() instanceof ViewGroup) {
            ((ViewGroup) overlay.getParent()).removeView(overlay);
        }
    }

    @Override
    public boolean dispatchKeyEvent(KeyEvent event) {
        if (mQrOverlay != null && event.getKeyCode() == KeyEvent.KEYCODE_BACK) {
            if (event.getAction() == KeyEvent.ACTION_UP) {
                sQrQueue.offer("__CANCELLED__");
                closeQrOverlaySync();
            }
            return true;
        }
        if (sInterceptEnabled) {
            int keyCode = event.getKeyCode();
            if (keyCode == KeyEvent.KEYCODE_VOLUME_UP) {
                int action = event.getAction();
                if (action == KeyEvent.ACTION_DOWN) {
                    if (event.getRepeatCount() == 0) {
                        sKeyQueue.offer(keyCode & 0xFF);
                    }
                    return true;
                } else if (action == KeyEvent.ACTION_UP) {
                    sKeyQueue.offer(0x100 | (keyCode & 0xFF));
                    return true;
                }
                return true;
            }
        }
        return super.dispatchKeyEvent(event);
    }
}
