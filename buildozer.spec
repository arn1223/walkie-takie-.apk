[app]
# (str) Title of your application
title = PTT Walkie Talkie

# (str) Package name
package.name = pttwalkietalkie

# (str) Package domain (needed for android/ios packaging)
package.domain = org.walkietalkie

# (str) Source code where the main.py lives
source.dir = .

# (list) Source files to include (let empty to include all the files)
source.include_exts = py,png,jpg,kv,atlas

# (str) Application versioning
version = 0.1

# (list) Application requirements
# comma separated e.g. requirements = sqlite3,kivy
requirements = python3==3.11.1,hostpython3==3.11.1,kivy==2.2.1,pyjnius,certifi

# (bool) Enable AndroidX support. Required when targeting Android API 33+
android.enable_androidx = True

# (list) Gradle dependencies (pure-Java ZXing Core for live Android QR scanning)
android.gradle_dependencies = com.google.zxing:core:3.5.3

# (str) Supported orientation (one of landscape, sensorLandscape, portrait or all)
orientation = portrait

# (list) Permissions
android.permissions = RECORD_AUDIO,INTERNET,ACCESS_NETWORK_STATE,CHANGE_WIFI_MULTICAST_STATE,ACCESS_WIFI_STATE,POST_NOTIFICATIONS,CAMERA,FOREGROUND_SERVICE,FOREGROUND_SERVICE_MICROPHONE,WAKE_LOCK,REQUEST_IGNORE_BATTERY_OPTIMIZATIONS

# (bool) Automatically accept SDK license
android.accept_sdk_license = True

# (bool) Skip Android SDK/NDK updates
android.skip_update = False

# (int) Target Android API: Stable with NDK 25b & Kivy 2.2.1; runs cleanly on Android 5 through 17+
android.api = 33

# (int) Minimum API your APK will support (Android 5.0 through Android 17+)
android.minapi = 21

# (str) Android NDK version to use
android.ndk = 25b

# (list) Custom Java source directory for hardware Volume-Button PTT Activity
android.add_src = java_src

# (str) Custom Activity entry point extending PythonActivity for dispatchKeyEvent
android.entrypoint = org.walkietalkie.pttwalkietalkie.WalkieActivity

# (list) Background foreground service for message and invite alerts when UI is closed
services = Walkiebg:service.py:foreground:sticky

# (list) Architecture to build
android.archs = armeabi-v7a

# (bool) Copy library instead of making a libpymodules.so
android.copy_libs = 1

# (str) The format used to package the app for release mode (aab or apk)
android.release_artifact = apk

# (str) The format used to package the app for debug mode (apk)
android.debug_artifact = apk

[buildozer]
# (int) Log level (0 = error only, 1 = info, 2 = debug (with command output))
log_level = 2

# (int) Display warning if buildozer is run as root (0 = False, 1 = True)
warn_on_root = 1
