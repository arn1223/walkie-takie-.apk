package org.walkietalkie.pttwalkietalkie;

import android.view.KeyEvent;
import org.kivy.android.PythonActivity;

/**
 * Custom PythonActivity subclass that intercepts physical hardware Volume Down / Up
 * side buttons at the Activity dispatchKeyEvent level across Android 5 through 17+,
 * before system volume controls or child SDL views swallow them.
 */
public class WalkieActivity extends PythonActivity {

    public interface VolumeKeyCallback {
        void onVolumeKey(int keyCode, int action);
    }

    private static volatile VolumeKeyCallback sVolumeCallback = null;

    public static void setVolumeKeyCallback(VolumeKeyCallback cb) {
        sVolumeCallback = cb;
    }

    @Override
    public boolean dispatchKeyEvent(KeyEvent event) {
        int keyCode = event.getKeyCode();
        if (keyCode == KeyEvent.KEYCODE_VOLUME_DOWN || keyCode == KeyEvent.KEYCODE_VOLUME_UP) {
            VolumeKeyCallback cb = sVolumeCallback;
            if (cb != null) {
                int action = event.getAction();
                if (action == KeyEvent.ACTION_DOWN) {
                    if (event.getRepeatCount() == 0) {
                        cb.onVolumeKey(keyCode, 0);
                    }
                    return true;
                } else if (action == KeyEvent.ACTION_UP) {
                    cb.onVolumeKey(keyCode, 1);
                    return true;
                }
                return true;
            }
        }
        return super.dispatchKeyEvent(event);
    }

    @Override
    public void onWindowFocusChanged(boolean hasFocus) {
        super.onWindowFocusChanged(hasFocus);
        if (!hasFocus) {
            VolumeKeyCallback cb = sVolumeCallback;
            if (cb != null) {
                cb.onVolumeKey(-1, 1);
            }
        }
    }
}
