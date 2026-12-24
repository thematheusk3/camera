"""python3 test_watchdog.py"""
import os
import tempfile
import time

os.environ.update(CAMERA_IP="127.0.0.1", CAMERA_USER="u", CAMERA_PASSWORD="p", CAMERA_RTSP="rtsp://127.0.0.1/x",
                  CAMERA2_IP="", WEBCAM_URL="", VIDEO_SETTINGS_FILE=tempfile.mkdtemp() + "/v.json")
import app


class FakeProcess:
    pid = 1

    def poll(self):
        return None


def watchdog_kills(changed_ago, frame_ago=0, started_ago=60):
    """Roda uma volta do watchdog e diz se ele encerrou o ffmpeg."""
    now = time.time()
    app.ffmpeg_process = FakeProcess()
    app.stream_state = "live"
    app.latest_frame = b"x"
    app.latest_frame_time = now - frame_ago
    app.latest_change_time = now - changed_ago
    app.ffmpeg_last_start_time = now - started_ago
    kills = []
    app.stop_ffmpeg_process = lambda: kills.append(1)
    rounds = iter([False, True])
    app.ffmpeg_stop_event.wait = lambda seconds: next(rounds)
    app.video_watchdog()
    return bool(kills)


assert not watchdog_kills(changed_ago=2)               # normal
assert watchdog_kills(changed_ago=11)                  # repetindo o mesmo quadro
assert app.get_stream_health()["state"] == "stalled" and not app.get_stream_health()["healthy"]
assert not watchdog_kills(changed_ago=99, started_ago=5)  # acabou de iniciar
assert watchdog_kills(changed_ago=30, frame_ago=20)    # sem quadros
print("ok")
