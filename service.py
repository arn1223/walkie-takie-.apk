"""
Android background foreground service for Walkie-Talkie message and invite alerts.
Polls the relay HTTP /inbox endpoint when the main UI app is closed or backgrounded,
without holding a channel WebSocket (so closed apps never inflate online counts).
"""

import os
import time

from walkie_net import DEFAULT_RELAY_URL, fetch_cloud_inbox
from walkie_friends import (
    BgStateStore,
    normalize_fixed_id,
    read_profile_readonly,
    send_android_notification,
)


def format_inbox_notification(ev: dict, friend_names: dict[str, str] | None = None) -> tuple[str, str] | None:
    """Format an offline inbox event into (title, body) for an OS notification."""
    if not isinstance(ev, dict):
        return None
    names = friend_names or {}
    from_id = normalize_fixed_id(ev.get("from", "")) or str(ev.get("from", "????"))
    who = f"{names[from_id]} ({from_id})" if from_id in names else f"User-{from_id}"
    mtype = ev.get("type")

    if mtype == "friend_request":
        return (
            f"Friend Request from {who}",
            "Will you be my friend? Tap to open Walkie-Talkie & accept!",
        )
    if mtype == "invite_incoming":
        code = str(ev.get("invite_code", "")).strip()
        if not code:
            return None
        return (
            f"Invite from @{who}",
            f"Private Room Code: {code} — Tap to open Walkie-Talkie & join!",
        )
    if mtype == "tag_alert":
        room_tag = str(ev.get("invite_code") or f"CH {ev.get('channel', 1)}")
        return (
            f"@{who} tagged you ({room_tag})",
            str(ev.get("text", "")),
        )
    if mtype == "chat" and ev.get("dm"):
        return (
            f"DM from {who}",
            str(ev.get("text", "")),
        )
    return None


def poll_once(
    bg_state: BgStateStore,
    app_data_dir: str = None,
    notify_fn=None,
    fetch_fn=fetch_cloud_inbox,
    now: float | None = None,
) -> float:
    """Execute one inbox check cycle and return recommended sleep seconds before next cycle."""
    state = bg_state.read()
    fixed_id, friend_names = read_profile_readonly(app_data_dir=app_data_dir)
    if not fixed_id:
        return 5.0

    cur_time = time.time() if now is None else float(now)
    main_active = bool(state.get("main_active"))
    main_ts = float(state.get("main_active_ts", 0.0) or 0.0)
    if main_active and (cur_time - main_ts) < 18.0:
        return 4.0

    relay_url = str(state.get("relay_url") or DEFAULT_RELAY_URL or "").strip()
    if not relay_url:
        return 5.0

    last_seq = int(state.get("last_inbox_seq", 0) or 0)
    try:
        events = fetch_fn(relay_url, fixed_id, after_seq=last_seq, wait_seconds=20.0, timeout=28.0)
    except Exception as exc:
        print(f"[WalkieBG] Inbox poll error: {exc}")
        return 5.0

    for ev in events:
        if not isinstance(ev, dict):
            continue
        seq = int(ev.get("seq", 0) or 0)
        if seq <= last_seq:
            continue
        last_seq = seq
        bg_state.mark_bg_notified(seq)
        msg = format_inbox_notification(ev, friend_names)
        if msg and notify_fn:
            try:
                notify_fn(msg[0], msg[1])
            except Exception as exc:
                print(f"[WalkieBG] Notify error: {exc}")

    return 0.5


def _resolve_android_context_and_dir():
    """Return (android_service_context, app_data_dir) when running under p4a PythonService."""
    arg_dir = os.environ.get("PYTHON_SERVICE_ARGUMENT", "").strip()
    svc = None
    ctx = None
    try:
        from jnius import autoclass
        PythonService = autoclass("org.kivy.android.PythonService")
        svc = PythonService.mService
        if svc is not None:
            ctx = svc.getApplicationContext()
            try:
                svc.setAutoRestartService(True)
            except Exception:
                pass
            if not arg_dir:
                files_dir = str(ctx.getFilesDir().getAbsolutePath())
                arg_dir = os.path.join(files_dir, "app")
    except Exception as exc:
        print(f"[WalkieBG] Android context unavailable: {exc}")
    return svc, ctx, (arg_dir or None)


def _promote_foreground(svc, ctx):
    """Promote PythonService to a low-noise foreground notification so OS keeps it alive."""
    if svc is None or ctx is None:
        return
    try:
        from jnius import autoclass
        Context = autoclass("android.content.Context")
        Intent = autoclass("android.content.Intent")
        PendingIntent = autoclass("android.app.PendingIntent")
        NotificationManager = autoclass("android.app.NotificationManager")
        NotificationBuilder = autoclass("android.app.Notification$Builder")
        BuildVersion = autoclass("android.os.Build$VERSION")
        JString = autoclass("java.lang.String")

        nm = ctx.getSystemService(Context.NOTIFICATION_SERVICE)
        sdk = BuildVersion.SDK_INT
        channel_id = "walkie_bg_ch"
        if sdk >= 26 and nm is not None:
            NotificationChannel = autoclass("android.app.NotificationChannel")
            ch = NotificationChannel(
                JString(channel_id),
                JString("Walkie Background Listener"),
                NotificationManager.IMPORTANCE_LOW,
            )
            ch.setShowBadge(False)
            nm.createNotificationChannel(ch)
            builder = NotificationBuilder(ctx, JString(channel_id))
        else:
            builder = NotificationBuilder(ctx)
            builder.setPriority(-1)

        target_cls = autoclass("org.walkietalkie.pttwalkietalkie.WalkieActivity")
        launch_intent = Intent(ctx, target_cls)
        launch_intent.setFlags(
            Intent.FLAG_ACTIVITY_NEW_TASK
            | Intent.FLAG_ACTIVITY_SINGLE_TOP
            | Intent.FLAG_ACTIVITY_CLEAR_TOP
        )
        flags = PendingIntent.FLAG_UPDATE_CURRENT
        if sdk >= 23:
            flags |= PendingIntent.FLAG_IMMUTABLE
        pi = PendingIntent.getActivity(ctx, 1, launch_intent, flags)

        app_info = ctx.getApplicationInfo()
        small_icon = getattr(app_info, "icon", 0) or 17301659
        builder.setSmallIcon(int(small_icon))
        builder.setContentTitle(JString("Retro Walkie-Talkie"))
        builder.setContentText(JString("Waiting for messages and invites"))
        builder.setOngoing(True)
        builder.setContentIntent(pi)
        svc.startForeground(101, builder.build())
    except Exception as exc:
        print(f"[WalkieBG] Foreground promote skipped: {exc}")


def run_service_loop():
    """Main entry loop executed by p4a ServiceWalkiebg."""
    svc, ctx, data_dir = _resolve_android_context_and_dir()
    _promote_foreground(svc, ctx)
    bg_state = BgStateStore(app_data_dir=data_dir)

    def _notify(title: str, body: str):
        send_android_notification(title, body, context=ctx or svc)

    while True:
        delay = poll_once(bg_state, app_data_dir=data_dir, notify_fn=_notify)
        time.sleep(delay)


if __name__ == "__main__":
    run_service_loop()
