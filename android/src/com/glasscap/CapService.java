package com.glasscap;

import android.app.Notification;
import android.app.Service;
import android.content.Intent;
import android.graphics.PixelFormat;
import android.hardware.Camera;
import android.media.MediaRecorder;
import android.os.Environment;
import android.os.IBinder;
import android.os.PowerManager;
import android.util.Log;
import android.view.Gravity;
import android.view.SurfaceHolder;
import android.view.SurfaceView;
import android.view.WindowManager;

import java.io.File;
import java.io.FileWriter;
import java.io.IOException;

/**
 * Headless recorder for Glass (Android 4.4). Writes two separate files into the given dir:
 *   camera.mp4  - camera video, no audio track
 *   mic.m4a     - microphone audio (AAC)
 * Progress/errors are appended to <dir>/status as "<epoch_ms> <event>" lines for the laptop to read.
 *
 * Start: am startservice -n com.glasscap/.CapService --es cmd start --es dir /sdcard/GlassCap/<session>
 * Stop:  am startservice -n com.glasscap/.CapService --es cmd stop
 */
public class CapService extends Service implements SurfaceHolder.Callback {
    static final String TAG = "GlassCap";

    Camera cam;
    MediaRecorder vrec, arec;
    SurfaceView sv;
    WindowManager wm;
    PowerManager.WakeLock wl;
    File dir;
    boolean running;

    @Override
    public IBinder onBind(Intent i) { return null; }

    @Override
    public int onStartCommand(Intent it, int flags, int id) {
        String cmd = it == null ? null : it.getStringExtra("cmd");
        if ("start".equals(cmd)) {
            if (running) status("already_running");
            else start(it.getStringExtra("dir"));
        } else if ("stop".equals(cmd)) {
            stopAll();
            stopSelf();
        }
        return START_NOT_STICKY;
    }

    @Override
    public void onDestroy() {
        stopAll();
        super.onDestroy();
    }

    void status(String s) {
        Log.i(TAG, s);
        if (dir == null) return;
        try {
            FileWriter w = new FileWriter(new File(dir, "status"), true);
            w.write(System.currentTimeMillis() + " " + s + "\n");
            w.close();
        } catch (IOException e) {
            Log.e(TAG, "status write failed", e);
        }
    }

    void start(String path) {
        if (path == null) path = Environment.getExternalStorageDirectory() + "/GlassCap/" + System.currentTimeMillis();
        dir = new File(path);
        dir.mkdirs();
        running = true;
        status("service_started");

        PowerManager pm = (PowerManager) getSystemService(POWER_SERVICE);
        wl = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "GlassCap");
        wl.acquire();

        Notification n = new Notification.Builder(this)
                .setContentTitle("Glass Capture")
                .setContentText("Recording camera + mic")
                .setSmallIcon(android.R.drawable.presence_video_online)
                .setOngoing(true)
                .build();
        startForeground(1, n);

        startMic();

        // Camera recording needs a preview surface; use an invisible 1x1 overlay so the
        // current foreground app (e.g. the HUD) keeps the display.
        try {
            wm = (WindowManager) getSystemService(WINDOW_SERVICE);
            sv = new SurfaceView(this);
            sv.getHolder().addCallback(this);
            WindowManager.LayoutParams lp = new WindowManager.LayoutParams(
                    1, 1,
                    WindowManager.LayoutParams.TYPE_SYSTEM_OVERLAY,
                    WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE
                            | WindowManager.LayoutParams.FLAG_NOT_TOUCHABLE
                            | WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN,
                    PixelFormat.TRANSLUCENT);
            lp.gravity = Gravity.TOP | Gravity.LEFT;
            wm.addView(sv, lp);
        } catch (Exception e) {
            status("camera_error overlay " + e);
            sv = null;
        }
    }

    void startMic() {
        try {
            arec = new MediaRecorder();
            // CAMCORDER is the input tuning the Glass's own video recording uses (louder than MIC).
            arec.setAudioSource(MediaRecorder.AudioSource.CAMCORDER);
            arec.setOutputFormat(MediaRecorder.OutputFormat.MPEG_4);
            arec.setAudioEncoder(MediaRecorder.AudioEncoder.AAC);
            arec.setAudioSamplingRate(44100);
            arec.setAudioChannels(1);
            arec.setAudioEncodingBitRate(128000);
            arec.setOutputFile(new File(dir, "mic.m4a").getPath());
            arec.setOnErrorListener(new MediaRecorder.OnErrorListener() {
                public void onError(MediaRecorder mr, int what, int extra) {
                    status("mic_error " + what + " " + extra);
                }
            });
            arec.prepare();
            arec.start();
            status("mic_started");
        } catch (Exception e) {
            status("mic_error " + e);
            if (arec != null) { arec.release(); arec = null; }
        }
    }

    void startCamera(SurfaceHolder h) {
        try {
            cam = Camera.open();
            try {
                // Glass XE camera HAL: preview size must equal the video size, fps range must be
                // fixed at 30, and recording hint set — otherwise startRecording fails and
                // mediaserver aborts (taking the mic and screenrecord down with it).
                Camera.Parameters p = cam.getParameters();
                p.setPreviewSize(1280, 720);
                p.setPreviewFpsRange(30000, 30000);
                p.setRecordingHint(true);
                cam.setParameters(p);
            } catch (Exception e) {
                status("camera_warn fps " + e);
            }
            cam.setPreviewDisplay(h);
            cam.startPreview();
            cam.unlock();

            vrec = new MediaRecorder();
            vrec.setCamera(cam);
            vrec.setVideoSource(MediaRecorder.VideoSource.CAMERA);
            vrec.setOutputFormat(MediaRecorder.OutputFormat.MPEG_4);
            vrec.setVideoEncoder(MediaRecorder.VideoEncoder.H264);
            vrec.setVideoSize(1280, 720);
            vrec.setVideoFrameRate(30);
            vrec.setVideoEncodingBitRate(5000000);
            vrec.setOutputFile(new File(dir, "camera.mp4").getPath());
            vrec.setPreviewDisplay(h.getSurface());
            vrec.setOnErrorListener(new MediaRecorder.OnErrorListener() {
                public void onError(MediaRecorder mr, int what, int extra) {
                    status("camera_error " + what + " " + extra);
                }
            });
            vrec.setOnInfoListener(new MediaRecorder.OnInfoListener() {
                public void onInfo(MediaRecorder mr, int what, int extra) {
                    status("camera_info " + what + " " + extra);
                }
            });
            vrec.prepare();
            vrec.start();
            status("camera_started");
        } catch (Exception e) {
            status("camera_error " + e);
            if (vrec != null) { vrec.release(); vrec = null; }
            if (cam != null) { cam.release(); cam = null; }
        }
    }

    void stopAll() {
        if (!running) return;
        running = false;
        if (vrec != null) {
            try { vrec.stop(); } catch (Exception e) { status("camera_stop_error " + e); }
            vrec.release();
            vrec = null;
        }
        if (cam != null) {
            try { cam.reconnect(); cam.stopPreview(); } catch (Exception e) { /* ignore */ }
            cam.release();
            cam = null;
        }
        if (arec != null) {
            try { arec.stop(); } catch (Exception e) { status("mic_stop_error " + e); }
            arec.release();
            arec = null;
        }
        if (sv != null) {
            try { wm.removeView(sv); } catch (Exception e) { /* ignore */ }
            sv = null;
        }
        stopForeground(true);
        if (wl != null && wl.isHeld()) wl.release();
        status("stopped");
    }

    @Override
    public void surfaceCreated(SurfaceHolder h) {
        if (running && cam == null) startCamera(h);
    }

    @Override
    public void surfaceChanged(SurfaceHolder h, int f, int w, int ht) { }

    @Override
    public void surfaceDestroyed(SurfaceHolder h) { }
}
