package org.walkietalkie.pttwalkietalkie;

import android.view.KeyEvent;
import java.util.concurrent.ConcurrentLinkedQueue;
import org.kivy.android.PythonActivity;

/**
 * Custom PythonActivity subclass that intercepts physical hardware Volume Down / Up
 * side buttons at Activity.dispatchKeyEvent and queues events safely for Python to poll
 * on the Kivy main thread (avoiding cross-thread JNI proxy crashes).
 */
public class WalkieActivity extends PythonActivity {

    // Packed event format: (action << 8) | (keyCode & 0xFF)
    // action 0 = KEY_DOWN, action 1 = KEY_UP; pollVolumeEvent() returns -1 when empty.
    private static final ConcurrentLinkedQueue<Integer> sKeyQueue = new ConcurrentLinkedQueue<Integer>();
    private static volatile boolean sInterceptEnabled = false;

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

    @Override
    public boolean dispatchKeyEvent(KeyEvent event) {
        if (sInterceptEnabled) {
            int keyCode = event.getKeyCode();
            if (keyCode == KeyEvent.KEYCODE_VOLUME_DOWN || keyCode == KeyEvent.KEYCODE_VOLUME_UP) {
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
