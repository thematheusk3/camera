import os
import re
import importlib.util
import json
import logging
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path

import requests
from flask import (
    Blueprint,
    Flask,
    render_template,
    Response,
    jsonify,
    request,
)

from onvif import ONVIFCamera
from werkzeug.middleware.dispatcher import DispatcherMiddleware
from zeep.transports import Transport

import detect


# ============================================================
# CONFIGURAÇÃO
# ============================================================


def env_float(name, default):
    return float(os.getenv(name, str(default)))


def env_bool(name, default):
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() not in ("0", "false", "no", "off", "nao", "não")


ONVIF_PORT = int(os.getenv("CAMERA_ONVIF_PORT", "8899"))
# Credenciais e URLs com senha vêm só do .env (nunca com valor padrão no código).
_missing = [k for k in ("CAMERA_IP", "CAMERA_USER", "CAMERA_PASSWORD", "CAMERA_RTSP") if not os.getenv(k)]
if _missing:
    sys.exit(f"Faltam variáveis no .env: {', '.join(_missing)}")
CAMERA_IP = os.environ["CAMERA_IP"]
USERNAME = os.environ["CAMERA_USER"]
PASSWORD = os.environ["CAMERA_PASSWORD"]
RTSP_URL = os.environ["CAMERA_RTSP"]
# Substream (bem mais leve). Se definido, é usado em todos os modos exceto
# "Alta qualidade": o Wi-Fi da câmera não sustenta o stream principal.
RTSP_SUB_URL = os.getenv("CAMERA_RTSP_SUB", "").strip()
WEB_PORT = int(os.getenv("WEB_PORT", "3000"))

# Rede / RTSP
# O próprio ffmpeg desiste de uma leitura parada após este tempo e encerra
# a sessão corretamente (TEARDOWN), em vez de levar SIGKILL do watchdog.
RTSP_TIMEOUT_SECONDS = env_float("RTSP_TIMEOUT_SECONDS", 8)

# Watchdog (rede de segurança caso o ffmpeg fique vivo mas sem quadros)
STREAM_STALE_SECONDS = env_float("STREAM_STALE_SECONDS", 18)
# Quadros chegando, mas todos idênticos: o ffmpeg travou repetindo um só (ex.: tela verde)
STREAM_FROZEN_SECONDS = env_float("STREAM_FROZEN_SECONDS", 10)
STREAM_START_GRACE_SECONDS = env_float("STREAM_START_GRACE_SECONDS", 12)
WATCHDOG_INTERVAL_SECONDS = env_float("WATCHDOG_INTERVAL_SECONDS", 2)

# Reconexão com espera crescente: 2s, 4s, 8s, 16s, 30s...
RETRY_BASE_SECONDS = env_float("RETRY_BASE_SECONDS", 2)
RETRY_MAX_SECONDS = env_float("RETRY_MAX_SECONDS", 30)
# Uma execução que durou isso com quadros zera a contagem de falhas.
# Curto de propósito: com Wi-Fi fraco o stream cai a cada 30–50s e, com 60s,
# cada queda contava como "falha seguida" e a espera subia até 30s.
HEALTHY_RUN_SECONDS = env_float("HEALTHY_RUN_SECONDS", 10)

# Pausa automática sem espectadores
IDLE_PAUSE = env_bool("IDLE_PAUSE", True)
IDLE_GRACE_SECONDS = env_float("IDLE_GRACE_SECONDS", 60)

# Reenvia o último quadro para manter a conexão do navegador viva
KEEPALIVE_SECONDS = env_float("KEEPALIVE_SECONDS", 2)

# ONVIF / PTZ
ONVIF_TIMEOUT_SECONDS = env_float("ONVIF_TIMEOUT_SECONDS", 5)
ONVIF_RECONNECT_MIN_INTERVAL = env_float("ONVIF_RECONNECT_MIN_INTERVAL", 3)

APP_STARTED_AT = time.time()


def mask_secrets(text):
    """Esconde usuário/senha de URLs antes de logar ou expor na API."""
    if not text:
        return text
    text = re.sub(r"(rtsp://)[^@/\s]+@", r"\1***@", str(text))
    return re.sub(r"(password=)[^_&\s]+", r"\1***", text)


# ============================================================
# MODOS DE VÍDEO
# ============================================================

VIDEO_MODES = {
    "economy": {
        "name": "Econômico",
        "description": "Menor consumo de CPU",
        "width": 480,
        "fps": 6,
        "quality": 10,
        "low_latency": False,
    },
    "balanced": {
        "name": "Balanceado",
        "description": "Equilíbrio entre consumo e fluidez",
        "width": 640,
        "fps": 10,
        "quality": 8,
        "low_latency": False,
    },
    "low_latency": {
        "name": "Baixa latência",
        "description": "Prioriza resposta rápida",
        "width": 720,
        "fps": 12,
        "quality": 7,
        "low_latency": True,
    },
}

NEW_MODES = {
    "performance": {
        "name": "Performance",
        "description": "Economiza recursos",
        "width": 480,
        "quality": 10,
        "fast_scale": True,
        "source": "sub",
    },
    "quality": {
        "name": "Qualidade",
        "description": "Mais definição; usa o stream principal (exige Wi-Fi forte)",
        "width": 1280,
        "quality": 4,
        "fast_scale": False,
        "source": "main",
    },
}

VIDEO_MODE = os.getenv("VIDEO_MODE", "balanced")

if VIDEO_MODE not in VIDEO_MODES:
    VIDEO_MODE = "balanced"


# ============================================================
# FLASK
# ============================================================

app = Flask(__name__)


class QuietPollingFilter(logging.Filter):
    """Não polui o log com o polling de status feito a cada 2s pela página."""

    def filter(self, record):
        message = record.getMessage()
        return "/api/video_status" not in message and "GET /api/detect " not in message


logging.getLogger("werkzeug").addFilter(QuietPollingFilter())


# ============================================================
# ONVIF
# ============================================================

cam = None
media = None
ptz = None
profile = None

ptz_lock = threading.Lock()

onvif_connected = False
onvif_last_ok_time = 0
onvif_last_error = None
onvif_last_attempt = 0


# ============================================================
# CONTROLE DO MODO DE VÍDEO
# ============================================================

video_mode_lock = threading.Lock()
video_update_lock = threading.Lock()
SETTINGS_PATH = Path(os.getenv("VIDEO_SETTINGS_FILE", "/app/data/video-settings.json"))
DEFAULT_VIDEO_SETTINGS = {
    "engine": "legacy",
    "legacy_mode": VIDEO_MODE,
    "new_mode": "performance",
    "fps": 6,
}


def validate_video_settings(data):
    if not isinstance(data, dict):
        raise ValueError("Configuração inválida.")
    if data.get("engine") not in ("legacy", "new"):
        raise ValueError("Selecione Legado ou Nova.")
    if not isinstance(data.get("legacy_mode"), str) or data["legacy_mode"] not in VIDEO_MODES:
        raise ValueError("Perfil legado inválido.")
    if data.get("new_mode") not in NEW_MODES:
        raise ValueError("Perfil novo inválido.")
    fps = data.get("fps")
    if type(fps) is not int or not 1 <= fps <= 30:
        raise ValueError("FPS deve ser um inteiro entre 1 e 30.")
    return {key: data[key] for key in DEFAULT_VIDEO_SETTINGS}


def write_json(path, data):
    # grava num temporário e troca: queda de energia não deixa o arquivo pela metade
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    with temporary.open("w") as saved:
        json.dump(data, saved, ensure_ascii=False, indent=2)
        saved.flush()
        os.fsync(saved.fileno())
    os.replace(temporary, path)


def load_video_settings():
    try:
        return validate_video_settings(json.loads(SETTINGS_PATH.read_text()))
    except FileNotFoundError:
        return DEFAULT_VIDEO_SETTINGS.copy()
    except (OSError, ValueError) as error:
        print(f"Configuração de vídeo não carregada: {error}", flush=True)
        return DEFAULT_VIDEO_SETTINGS.copy()


video_settings = load_video_settings()


def get_video_settings():
    with video_mode_lock:
        return video_settings.copy()


def get_video_mode(settings=None):
    settings = settings or get_video_settings()
    return (settings["legacy_mode"] if settings["engine"] == "legacy"
            else "new_" + settings["new_mode"])


def get_video_config(settings=None):
    settings = settings or get_video_settings()
    if settings["engine"] == "legacy":
        config = dict(VIDEO_MODES[settings["legacy_mode"]])
        config["source"] = "sub" if RTSP_SUB_URL else "main"
        config["no_upscale"] = config["source"] == "sub"
        return config
    mode = NEW_MODES[settings["new_mode"]]
    return {
        "name": mode["name"],
        "description": mode["description"],
        "width": mode["width"],
        "fps": settings["fps"],
        "quality": mode["quality"],
        "low_latency": False,
        # Nunca aumenta a imagem além da resolução original da câmera.
        "no_upscale": True,
        "fast_scale": mode["fast_scale"],
        "source": mode["source"] if RTSP_SUB_URL else "main",
    }


# Só a detecção usando o vídeo: leve o bastante para ficar ligado 24 h.
DETECT_VIDEO = {
    "name": "Detecção", "width": 640, "fps": 2, "quality": 5,
    "low_latency": False, "no_upscale": True, "source": "sub",
}


def detect_active():
    """A câmera 1 troca por detect.active no START; na cópia da câmera 2 fica desligada."""
    return False


def ptz_locked(stopping=False):
    """A câmera 1 troca no START: trava os controles enquanto ela volta à posição."""
    return False


PTZ_LOCKED = {"ok": False, "error": "A câmera está voltando à posição. Espere terminar."}


def on_ptz_move():
    """A câmera 1 troca por detect.camera_moved no START."""


def wanted_video():
    """Configuração que o ffmpeg deve usar agora; None = pausar."""
    if viewers_present() or not IDLE_PAUSE:
        return get_video_config()
    return DETECT_VIDEO if detect_active() else None


def video_settings_payload():
    settings = get_video_settings()
    config = get_video_config(settings)
    return {
        "ok": True, "settings": settings,
        "mode": get_video_mode(settings),
        "name": config["name"], "config": config,
        "available_modes": VIDEO_MODES,
        "new_modes": NEW_MODES,
    }


# ============================================================
# STREAM COMPARTILHADO
# ============================================================

latest_frame = None
latest_frame_time = 0
latest_change_time = 0  # última vez que o quadro veio diferente do anterior
stream_generation = 0
frame_times = deque(maxlen=400)

frame_lock = threading.Lock()
frame_condition = threading.Condition(frame_lock)

ffmpeg_process = None
ffmpeg_thread = None
watchdog_thread = None

ffmpeg_lock = threading.Lock()

ffmpeg_stop_event = threading.Event()
ffmpeg_restart_event = threading.Event()

# Estado exibido na interface
status_lock = threading.Lock()
stream_state = "paused" if IDLE_PAUSE else "starting"
stream_next_retry_at = 0
stream_last_error = None
stream_last_error_time = 0
consecutive_failures = 0


def set_stream_state(state, next_retry_at=0):
    global stream_state, stream_next_retry_at
    with status_lock:
        stream_state = state
        stream_next_retry_at = next_retry_at


# ============================================================
# ESPECTADORES
# ============================================================
# Garantias para NUNCA pausar com alguém assistindo:
#  1. Qualquer conexão /video_feed aberta mantém o stream ligado.
#  2. A página visível envia sinal de vida a cada 2s (mesmo se a conexão
#     de vídeo cair e estiver reconectando).
#  3. Só pausa depois de IDLE_GRACE_SECONDS sem nenhum dos dois.

viewers_lock = threading.Lock()
viewer_clients = {}
active_streams = 0
last_viewer_activity = 0.0
viewer_wakeup = threading.Event()


def clean_viewer_id(value):
    return re.sub(r"[^A-Za-z0-9_-]", "", value or "")[:64]


def _viewer_entry(vid, now):
    entry = viewer_clients.get(vid)
    if entry is None:
        entry = {"streams": 0, "last_sent": 0.0, "last_seen": now}
        viewer_clients[vid] = entry
    return entry


def register_stream(vid):
    global active_streams, last_viewer_activity
    now = time.time()
    with viewers_lock:
        active_streams += 1
        last_viewer_activity = now
        if vid:
            entry = _viewer_entry(vid, now)
            entry["streams"] += 1
            entry["last_seen"] = now
        total = active_streams
    viewer_wakeup.set()
    return total


def unregister_stream(vid):
    global active_streams, last_viewer_activity
    now = time.time()
    with viewers_lock:
        active_streams = max(0, active_streams - 1)
        last_viewer_activity = now
        if vid and vid in viewer_clients:
            entry = viewer_clients[vid]
            entry["streams"] = max(0, entry["streams"] - 1)
            entry["last_seen"] = now
        return active_streams


def mark_frame_sent(vid):
    if not vid:
        return
    with viewers_lock:
        entry = viewer_clients.get(vid)
        if entry is not None:
            entry["last_sent"] = time.time()


def viewer_heartbeat(vid=None):
    global last_viewer_activity
    now = time.time()
    with viewers_lock:
        last_viewer_activity = now
        if vid:
            _viewer_entry(vid, now)["last_seen"] = now
        # limpa páginas que sumiram há mais de 10 minutos
        for key in [k for k, v in viewer_clients.items()
                    if v["streams"] == 0 and now - v["last_seen"] > 600]:
            del viewer_clients[key]
    viewer_wakeup.set()


def viewer_info(vid):
    now = time.time()
    with viewers_lock:
        entry = viewer_clients.get(vid) if vid else None
        if entry is None:
            return {"streams": 0, "last_sent_age": None}
        return {
            "streams": entry["streams"],
            "last_sent_age": (round(now - entry["last_sent"], 2)
                              if entry["last_sent"] else None),
        }


def viewers_present():
    with viewers_lock:
        if active_streams > 0:
            return True
        return time.time() - last_viewer_activity < IDLE_GRACE_SECONDS


def get_active_streams():
    with viewers_lock:
        return active_streams


# ============================================================
# ESTATÍSTICAS / MÉTRICAS
# ============================================================

total_frames = 0
frames_lock = threading.Lock()

metrics_lock = threading.Lock()
ffmpeg_start_count = 0
ffmpeg_restarts = 0
ffmpeg_last_start_time = 0
watchdog_restarts = 0
ffmpeg_forced_kills = 0


# ============================================================
# ONVIF
# ============================================================


def conectar_onvif():

    global cam, media, ptz, profile
    global onvif_connected, onvif_last_ok_time, onvif_last_error, onvif_last_attempt

    onvif_last_attempt = time.time()

    print(f"Conectando ONVIF em {CAMERA_IP}:{ONVIF_PORT}...", flush=True)

    cam = ONVIFCamera(
        CAMERA_IP,
        ONVIF_PORT,
        USERNAME,
        PASSWORD,
        transport=Transport(
            timeout=10,
            operation_timeout=ONVIF_TIMEOUT_SECONDS,
        ),
    )

    # Algumas câmeras anunciam nos XAddrs um IP antigo/fixo (ex.: 192.168.0.100)
    # em vez do IP real. Força todos os serviços a usarem CAMERA_IP:ONVIF_PORT.
    for ns, url in list(cam.xaddrs.items()):
        fixed = re.sub(r"^(https?://)[^/]+", rf"\g<1>{CAMERA_IP}:{ONVIF_PORT}", url)
        if fixed != url:
            print(f"XAddr corrigido: {url} -> {fixed}", flush=True)
            cam.xaddrs[ns] = fixed

    media = cam.create_media_service()
    ptz = cam.create_ptz_service()

    profiles = media.GetProfiles()

    if not profiles:
        raise RuntimeError("Nenhum perfil ONVIF encontrado.")

    profile = profiles[0]

    print(f"Perfil selecionado: {profile.Name}", flush=True)
    print(f"Profile token: {profile.token}", flush=True)

    if getattr(profile, "PTZConfiguration", None):
        print(
            f"PTZ Configuration Token: {profile.PTZConfiguration.token}",
            flush=True,
        )

    onvif_connected = True
    onvif_last_ok_time = time.time()
    onvif_last_error = None


def ptz_call(action):
    """Executa um comando PTZ, reconectando o ONVIF uma vez se falhar."""

    global ptz, profile, onvif_connected, onvif_last_ok_time, onvif_last_error

    with ptz_lock:
        for attempt in (1, 2):
            try:
                if ptz is None or profile is None:
                    if time.time() - onvif_last_attempt < ONVIF_RECONNECT_MIN_INTERVAL:
                        raise RuntimeError(
                            onvif_last_error or "PTZ não inicializado."
                        )
                    conectar_onvif()

                action()

                onvif_connected = True
                onvif_last_ok_time = time.time()
                onvif_last_error = None
                return

            except Exception as error:
                onvif_connected = False
                onvif_last_error = str(error)

                if attempt == 2:
                    raise

                print(f"PTZ falhou ({error}). Reconectando ONVIF...", flush=True)
                ptz = None
                profile = None


# ============================================================
# MONTAR COMANDO FFMPEG
# ============================================================


def get_ffmpeg_command(config=None):
    config = config or get_video_config()

    width = config["width"]
    fps = config["fps"]
    quality = config["quality"]

    command = [
        "ffmpeg",
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "warning",
    ]

    # ========================================================
    # AJUSTES DE BAIXA LATÊNCIA
    # ========================================================

    if config["low_latency"]:
        command += [
            "-fflags",
            "nobuffer",
            "-flags",
            "low_delay",
            "-analyzeduration",
            "0",
            "-probesize",
            "32",
        ]

    # ========================================================
    # INPUT / OUTPUT
    # ========================================================

    scale = (
        f"scale='min({width},iw)':-2" if config.get("no_upscale")
        else f"scale={width}:-2"
    )

    if config.get("fast_scale"):
        scale += ":flags=fast_bilinear"

    command += [
        "-rtsp_transport",
        "tcp",
        # timeout de leitura do socket (microssegundos)
        "-timeout",
        str(int(RTSP_TIMEOUT_SECONDS * 1_000_000)),
        "-i",
        RTSP_SUB_URL if config.get("source") == "sub" and RTSP_SUB_URL else RTSP_URL,
        # só vídeo
        "-map",
        "0:v:0",
        "-an",
        # reduzir resolução e FPS
        "-vf",
        f"fps={fps},{scale}",
        # MJPEG para stdout
        "-f",
        "image2pipe",
        "-vcodec",
        "mjpeg",
        "-q:v",
        str(quality),
        "-",
    ]

    return command


# ============================================================
# ENCERRAR FFMPEG
# ============================================================


def drain_stdout(process):
    """Descarta o que o ffmpeg ainda escrever até ele fechar o stdout."""

    try:
        while process.stdout.read(65536):
            pass
    except Exception:
        pass


def stop_ffmpeg_process(process=None, drain=False):
    """Encerra o ffmpeg com SIGTERM; só usa SIGKILL se ele não sair a tempo.

    drain=True quando quem chama é o próprio worker (que parou de ler o
    stdout): sem isso o pipe enche, o ffmpeg trava no write() e nunca
    atende o SIGTERM, levando SIGKILL e deixando sessão RTSP órfã na câmera.

    Fora do lock para não travar /health enquanto espera o processo sair.
    """

    global ffmpeg_process, ffmpeg_forced_kills

    with ffmpeg_lock:
        if process is None:
            process = ffmpeg_process

        if process is not None and ffmpeg_process is process:
            ffmpeg_process = None

    if process is None or process.poll() is not None:
        return

    print("Encerrando FFmpeg...", flush=True)

    drainer = None

    if drain:
        drainer = threading.Thread(
            target=drain_stdout,
            args=(process,),
            daemon=True,
            name="camera-ffmpeg-drain",
        )
        drainer.start()

    started = time.time()

    try:
        process.terminate()
        # O timeout de rede do ffmpeg garante que ele saia sozinho.
        process.wait(timeout=RTSP_TIMEOUT_SECONDS + 3)
        print(f"FFmpeg encerrado em {time.time() - started:.1f}s.", flush=True)

    except subprocess.TimeoutExpired:
        print("FFmpeg não encerrou a tempo. Enviando kill...", flush=True)

        with metrics_lock:
            ffmpeg_forced_kills += 1

        try:
            process.kill()
            process.wait(timeout=3)
        except Exception:
            pass

    except Exception as e:
        print(f"Erro encerrando FFmpeg: {e}", flush=True)

    finally:
        if drainer is not None:
            drainer.join(timeout=2)


def pump_ffmpeg_stderr(process):
    """Repassa as mensagens do ffmpeg para o log e guarda a última."""

    global stream_last_error, stream_last_error_time

    try:
        for raw in iter(process.stderr.readline, b""):
            line = mask_secrets(raw.decode("utf-8", "replace").strip())

            if not line:
                continue

            print(line, flush=True)

            with status_lock:
                stream_last_error = line[:300]
                stream_last_error_time = time.time()

    except Exception:
        pass

    finally:
        try:
            process.stderr.close()
        except Exception:
            pass


def wait_interruptible(seconds):
    """Espera, mas acorda na hora se pedirem parada ou reinício."""

    deadline = time.time() + seconds

    while not ffmpeg_stop_event.is_set() and not ffmpeg_restart_event.is_set():
        remaining = deadline - time.time()

        if remaining <= 0:
            return

        ffmpeg_stop_event.wait(min(0.25, remaining))


# ============================================================
# WORKER ÚNICO DO FFMPEG
# ============================================================


def ffmpeg_worker():
    global latest_frame, latest_frame_time, latest_change_time, stream_generation
    global ffmpeg_process, total_frames
    global ffmpeg_start_count, ffmpeg_restarts, ffmpeg_last_start_time
    global consecutive_failures

    print("Worker de vídeo iniciado.", flush=True)

    while not ffmpeg_stop_event.is_set():
        ffmpeg_restart_event.clear()

        # ====================================================
        # PAUSA SEM ESPECTADORES
        # ====================================================

        config = wanted_video()

        if config is None:
            if stream_state != "paused":
                print("Sem espectadores. Stream pausado.", flush=True)
                set_stream_state("paused")

            viewer_wakeup.wait(1.0)
            viewer_wakeup.clear()
            continue

        command = get_ffmpeg_command(config)

        print(
            f"Iniciando stream: {config['name']} · "
            f"{config['width']}px · {config['fps']} FPS · "
            f"{'substream' if config.get('source') == 'sub' else 'stream principal'} "
            f"(1 conexão RTSP compartilhada)",
            flush=True,
        )

        set_stream_state("starting")

        try:
            process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
            )

        except Exception as e:
            print(f"Erro iniciando FFmpeg: {e}", flush=True)
            consecutive_failures += 1
            delay = min(RETRY_MAX_SECONDS, RETRY_BASE_SECONDS * 2 ** (consecutive_failures - 1))
            set_stream_state("retrying", time.time() + delay)
            wait_interruptible(delay)
            continue

        threading.Thread(
            target=pump_ffmpeg_stderr,
            args=(process,),
            daemon=True,
            name="camera-ffmpeg-stderr",
        ).start()

        with ffmpeg_lock:
            ffmpeg_process = process

        run_started = time.time()

        with metrics_lock:
            if ffmpeg_start_count > 0:
                ffmpeg_restarts += 1

            ffmpeg_start_count += 1
            ffmpeg_last_start_time = run_started

        run_frames = 0
        reason = None  # None = falha / queda; senão parada intencional
        buffer = b""

        # ====================================================
        # LEITURA DO FFMPEG
        # ====================================================

        try:
            while True:
                if ffmpeg_stop_event.is_set():
                    reason = "stop"
                    break

                if ffmpeg_restart_event.is_set():
                    reason = "restart"
                    print("Reinício de vídeo solicitado.", flush=True)
                    break

                if wanted_video() != config:
                    reason = "settings"
                    print("Modo de vídeo mudou.", flush=True)
                    break

                chunk = process.stdout.read(65536)

                if not chunk:
                    print(f"FFmpeg parou. Código: {process.poll()}", flush=True)
                    break

                buffer += chunk

                # ============================================
                # EXTRAIR JPEG
                # ============================================

                while True:
                    start = buffer.find(b"\xff\xd8")

                    if start == -1:
                        # evita crescimento infinito
                        if len(buffer) > 4_000_000:
                            buffer = buffer[-200_000:]
                        break

                    end = buffer.find(b"\xff\xd9", start + 2)

                    if end == -1:
                        break

                    frame = buffer[start:end + 2]
                    buffer = buffer[end + 2:]
                    now = time.time()

                    # ========================================
                    # PUBLICAR FRAME PARA TODOS OS CLIENTES
                    # ========================================

                    with frame_condition:
                        if frame != latest_frame:
                            latest_change_time = now
                        latest_frame = frame
                        latest_frame_time = now
                        stream_generation += 1
                        frame_times.append(now)
                        frame_condition.notify_all()

                    with frames_lock:
                        total_frames += 1

                    if run_frames == 0:
                        set_stream_state("live")

                    run_frames += 1

        except Exception as e:
            print(f"Erro lendo FFmpeg: {e}", flush=True)

        finally:
            # O worker não lê mais o stdout daqui em diante: drenar.
            stop_ffmpeg_process(process, drain=True)

            try:
                process.stdout.close()
            except Exception:
                pass

        if reason is None and ffmpeg_restart_event.is_set():
            reason = "restart"

        if reason == "stop":
            break

        if reason is not None:
            # parada intencional (troca de modo, pausa): sem espera
            continue

        # ====================================================
        # QUEDA: RECONECTAR COM ESPERA CRESCENTE
        # ====================================================

        duration = time.time() - run_started

        if run_frames > 0 and duration >= HEALTHY_RUN_SECONDS:
            consecutive_failures = 0

        consecutive_failures += 1

        delay = min(
            RETRY_MAX_SECONDS,
            RETRY_BASE_SECONDS * 2 ** (consecutive_failures - 1),
        )

        print(
            f"Stream caiu após {duration:.0f}s ({run_frames} quadros). "
            f"Falhas seguidas: {consecutive_failures}. "
            f"Reconectando em {delay:.0f}s...",
            flush=True,
        )

        set_stream_state("retrying", time.time() + delay)
        wait_interruptible(delay)

    set_stream_state("stopped")
    stop_ffmpeg_process()

    print("Worker de vídeo encerrado.", flush=True)


# ============================================================
# INICIAR WORKER
# ============================================================


def start_video_worker():
    global ffmpeg_thread

    if ffmpeg_thread is not None and ffmpeg_thread.is_alive():
        return

    ffmpeg_stop_event.clear()
    ffmpeg_restart_event.clear()

    ffmpeg_thread = threading.Thread(
        target=ffmpeg_worker,
        daemon=True,
        name="camera-ffmpeg-worker",
    )

    ffmpeg_thread.start()


# ============================================================
# REINICIAR WORKER / FFMPEG (troca de modo)
# ============================================================


def restart_video_worker():
    global consecutive_failures

    print("Solicitando reinício do vídeo...", flush=True)

    consecutive_failures = 0
    ffmpeg_restart_event.set()

    # Encerrar em segundo plano: a resposta HTTP não espera o ffmpeg sair
    # (pode levar segundos com a câmera lenta). Se o worker estiver
    # bloqueado lendo um ffmpeg ainda sem quadros, isto o destrava.
    with ffmpeg_lock:
        process = ffmpeg_process

    if process is None:
        return

    threading.Thread(
        target=stop_ffmpeg_process,
        args=(process,),
        daemon=True,
        name="camera-ffmpeg-restart",
    ).start()


# ============================================================
# SAÚDE DO STREAM
# ============================================================


def get_stream_health():
    now = time.time()

    with frame_lock:
        has_frame = latest_frame is not None
        frame_time = latest_frame_time
        change_time = latest_change_time
        recent = sum(1 for t in frame_times if now - t <= 5)

    frame_age = (now - frame_time) if frame_time else None

    with ffmpeg_lock:
        process = ffmpeg_process
        process_alive = process is not None and process.poll() is None
        ffmpeg_pid = process.pid if process_alive else None

    with metrics_lock:
        started_at = ffmpeg_last_start_time

    with status_lock:
        state = stream_state
        next_retry_at = stream_next_retry_at
        last_error = stream_last_error
        last_error_time = stream_last_error_time

    # quadro pertence à execução atual do ffmpeg?
    frame_from_run = bool(process_alive and frame_time and frame_time >= started_at)

    frozen_for = now - max(change_time, started_at) if frame_from_run else 0
    frozen = frozen_for >= STREAM_FROZEN_SECONDS

    stream_healthy = (
        frame_from_run
        and not frozen
        and frame_age is not None
        and frame_age <= STREAM_STALE_SECONDS
    )

    paused = state == "paused" and not process_alive

    # estado para a interface
    if paused:
        ui_state = "paused"
    elif state == "retrying" and not process_alive:
        ui_state = "retrying"
    elif not process_alive:
        ui_state = "starting"
    elif not frame_from_run:
        ui_state = "starting"
    elif frozen or (frame_age is not None and frame_age > 4):
        ui_state = "stalled"
    else:
        ui_state = "live"

    return {
        "healthy": stream_healthy or paused,
        "paused": paused,
        "rtsp": stream_healthy,
        "state": ui_state,
        "process_alive": process_alive,
        "has_frame": has_frame,
        "frame_age": frame_age,
        "fps": round(recent / 5, 1),
        "ffmpeg_pid": ffmpeg_pid,
        "process_age": (now - started_at) if started_at else 0,
        "frame_from_run": frame_from_run,
        "frozen": frozen,
        "frozen_for": frozen_for,
        "next_retry_in": (max(0, round(next_retry_at - now, 1))
                          if ui_state == "retrying" else None),
        "last_error": last_error,
        "last_error_age": (round(now - last_error_time, 1)
                           if last_error_time else None),
    }


# ============================================================
# WATCHDOG
# ============================================================


def video_watchdog():
    global watchdog_restarts

    print("Watchdog de vídeo iniciado.", flush=True)

    while not ffmpeg_stop_event.wait(WATCHDOG_INTERVAL_SECONDS):
        health = get_stream_health()

        if (
            not health["process_alive"]
            or health["rtsp"]
            or ffmpeg_restart_event.is_set()
            or health["process_age"] < STREAM_START_GRACE_SECONDS
        ):
            continue

        stalled_for = (
            health["frame_age"]
            if health["frame_from_run"]
            else health["process_age"]
        )

        if health["frozen"] or stalled_for >= STREAM_STALE_SECONDS:
            problem = (f"imagem congelada há {health['frozen_for']:.1f}s" if health["frozen"]
                       else f"sem frames há {stalled_for:.1f}s")
            print(f"WATCHDOG: {problem}. Encerrando FFmpeg...", flush=True)

            with metrics_lock:
                watchdog_restarts += 1

            # O worker verá o fim do processo e reconectará com espera.
            stop_ffmpeg_process()


def start_video_watchdog():
    global watchdog_thread

    if watchdog_thread is not None and watchdog_thread.is_alive():
        return

    watchdog_thread = threading.Thread(
        target=video_watchdog,
        daemon=True,
        name="camera-video-watchdog",
    )

    watchdog_thread.start()


# ============================================================
# GERADOR PARA CADA CLIENTE
# ============================================================


def gerar_video(vid):
    total = register_stream(vid)

    print(f"Cliente de vídeo conectado. Total: {total}", flush=True)

    last_generation = -1

    try:
        while True:
            # Espera um quadro novo; se não vier, reenvia o último
            # (mantém a conexão viva e detecta quem desconectou).
            with frame_condition:
                frame_condition.wait_for(
                    lambda: latest_frame is not None
                    and stream_generation != last_generation,
                    timeout=KEEPALIVE_SECONDS,
                )

                frame = latest_frame
                last_generation = stream_generation

            if frame is None:
                continue

            yield (
                b"--frame\r\n"
                b"Content-Type: image/jpeg\r\n"
                b"Content-Length: "
                + str(len(frame)).encode()
                + b"\r\n\r\n"
                + frame
                + b"\r\n"
            )

            mark_frame_sent(vid)

    except GeneratorExit:
        pass

    except Exception as e:
        print(f"Erro cliente MJPEG: {e}", flush=True)

    finally:
        total = unregister_stream(vid)
        print(f"Cliente de vídeo desconectado. Total: {total}", flush=True)


# ============================================================
# HOME
# ============================================================


# base = prefixo das rotas da câmera; invert_pan = setas ◀/▶ trocadas (montagem).
CAMERAS = [{"name": "Câmera 1", "base": "", "invert_pan": True}]


@app.route("/")
def index():
    return render_template("index.html", cameras=CAMERAS)


# ============================================================
# HEALTH
# ============================================================


@app.route("/health")
def health():
    settings = get_video_settings()
    config = get_video_config(settings)
    stream = get_stream_health()

    with frames_lock:
        frames = total_frames

    with metrics_lock:
        starts = ffmpeg_start_count
        restarts = ffmpeg_restarts
        wd_restarts = watchdog_restarts
        kills = ffmpeg_forced_kills

    onvif_age = (
        round(time.time() - onvif_last_ok_time, 2)
        if onvif_last_ok_time else None
    )

    frame_age = (
        round(stream["frame_age"], 2)
        if stream["frame_age"] is not None
        else None
    )

    status = (
        "paused" if stream["paused"]
        else "ok" if stream["healthy"]
        else "degraded"
    )

    return jsonify({
        "status": status,
        "healthy": stream["healthy"],
        "camera_ip": CAMERA_IP,

        # RTSP / vídeo
        "rtsp": stream["rtsp"],
        "paused": stream["paused"],
        "state": stream["state"],
        "video_running": stream["process_alive"],
        "has_frame": stream["has_frame"],
        "last_frame_age_seconds": frame_age,
        "fps_measured": stream["fps"],

        # FFmpeg
        "ffmpeg_pid": stream["ffmpeg_pid"],
        "ffmpeg_starts": starts,
        "ffmpeg_restarts": restarts,
        "ffmpeg_forced_kills": kills,
        "watchdog_restarts": wd_restarts,
        "consecutive_failures": consecutive_failures,
        "last_error": stream["last_error"],

        # ONVIF
        "onvif": bool(onvif_connected and ptz is not None and profile is not None),
        "onvif_last_ok_age_seconds": onvif_age,
        "onvif_last_error": onvif_last_error,

        # Stream
        "video_mode": get_video_mode(settings),
        "video_mode_name": config["name"],
        "video_fps": config["fps"],
        "video_width": config["width"],
        "connected_clients": get_active_streams(),
        "idle_pause": IDLE_PAUSE,
        "idle_grace_seconds": IDLE_GRACE_SECONDS,
        "total_frames": frames,

        # Servidor
        "uptime_seconds": round(time.time() - APP_STARTED_AT, 1),
    })


# ============================================================
# STREAM
# ============================================================


@app.route("/video_feed")
def video_feed():
    vid = clean_viewer_id(request.args.get("vid"))

    response = Response(
        gerar_video(vid),
        mimetype="multipart/x-mixed-replace; boundary=frame",
    )

    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    response.headers["X-Accel-Buffering"] = "no"

    return response


# ============================================================
# FOTO
# ============================================================


@app.route("/snapshot.jpg")
def snapshot():
    # Conta como espectador: acorda o stream se estiver pausado.
    viewer_heartbeat()
    requested_at = time.time()

    with frame_condition:
        frame_condition.wait_for(
            lambda: latest_frame is not None
            and latest_frame_time >= requested_at - 2,
            timeout=12,
        )
        frame = latest_frame
        frame_time = latest_frame_time

    if frame is None:
        return jsonify(ok=False, error="Nenhuma imagem disponível ainda."), 503

    response = Response(frame, mimetype="image/jpeg")
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Frame-Age"] = f"{time.time() - frame_time:.2f}"

    if request.args.get("download"):
        name = time.strftime("camera-%Y-%m-%d_%H-%M-%S.jpg", time.localtime(frame_time))
        response.headers["Content-Disposition"] = f'attachment; filename="{name}"'

    return response


# ============================================================
# GET / POST VIDEO MODE
# ============================================================


@app.route("/api/video_mode", methods=["GET"])
def api_get_video_mode():
    response = jsonify(video_settings_payload())
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/api/video_mode", methods=["POST"])
def api_set_video_mode():
    global video_settings
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(ok=False, error="Configuração inválida."), 400
    with video_update_lock:
        previous = get_video_settings()
        candidate = previous.copy()
        # Compatibility with clients still using the previous interface.
        if "mode" in data:
            candidate.update(engine="legacy", legacy_mode=data["mode"])
        else:
            candidate.update(data)
        try:
            candidate = validate_video_settings(candidate)
        except ValueError as error:
            return jsonify(ok=False, error=str(error)), 400
        changed = candidate != previous
        try:
            write_json(SETTINGS_PATH, candidate)
        except OSError:
            app.logger.exception("Falha salvando configuração de vídeo")
            return jsonify(ok=False, error="Não foi possível salvar a configuração."), 500
        with video_mode_lock:
            video_settings = candidate
        if changed:
            restart_video_worker()
        return jsonify(**video_settings_payload(), restarted=changed)


# ============================================================
# PTZ
# ============================================================


def mover(x=0.0, y=0.0, zoom=0.0):

    def action():
        req = ptz.create_type("ContinuousMove")
        req.ProfileToken = profile.token

        velocity = {}

        if x != 0 or y != 0:
            velocity["PanTilt"] = {"x": float(x), "y": float(y)}

        if zoom != 0:
            velocity["Zoom"] = {"x": float(zoom)}

        req.Velocity = velocity

        ptz.ContinuousMove(req)

    ptz_call(action)


def parar():

    def action():
        req = ptz.create_type("Stop")
        req.ProfileToken = profile.token
        req.PanTilt = True
        req.Zoom = True

        ptz.Stop(req)

    ptz_call(action)


# Posição da área de detecção, guardada na própria câmera (1 e 100 já existiam lá).
DETECT_PRESET = "30"


def salvar_posicao():
    ptz_call(lambda: ptz.SetPreset({
        "ProfileToken": profile.token, "PresetName": "garagem", "PresetToken": DETECT_PRESET}))


def voltar_posicao():
    # a câmera às vezes para de responder por alguns segundos após muitos toques nas setas
    for attempt in (1, 2, 3):
        try:
            return ptz_call(lambda: ptz.GotoPreset({
                "ProfileToken": profile.token, "PresetToken": DETECT_PRESET}))
        except Exception:
            if attempt == 3:
                raise
            time.sleep(ONVIF_RECONNECT_MIN_INTERVAL)


# ============================================================
# IMAGEM DA CÂMERA (brilho, modo noturno...), guardada na própria câmera
# ============================================================

IMAGING_LEVELS = ("Brightness", "Contrast", "ColorSaturation", "Sharpness")
IMAGING_MODES = {
    "IrCutFilter": ("AUTO", "ON", "OFF"),
    "WideDynamicRange": ("OFF", "ON"),
    "BacklightCompensation": ("OFF", "ON"),
}


def imaging(change=None):
    """Lê os ajustes de imagem; com change = (nome, valor), aplica antes."""
    result = {}

    def action():
        service = cam.create_imaging_service()
        source = {"VideoSourceToken": profile.VideoSourceConfiguration.SourceToken}
        if change:
            key, value = change
            if key in ("WideDynamicRange", "BacklightCompensation"):
                level = service.GetImagingSettings(source)[key].Level
                value = {"Mode": value, "Level": level}
            service.SetImagingSettings({**source, "ImagingSettings": {key: value}, "ForcePersistence": True})
        now, limits = service.GetImagingSettings(source), service.GetOptions(source)
        result["levels"] = {k: {"value": now[k], "min": limits[k].Min, "max": limits[k].Max}
                            for k in IMAGING_LEVELS if now[k] is not None and limits[k] is not None}
        result["modes"] = {k: now[k] if isinstance(now[k], str) else now[k].Mode
                           for k in IMAGING_MODES if now[k] is not None}

    ptz_call(action)
    return result


@app.route("/api/imaging", methods=["GET", "POST"])
def api_imaging():
    change = None
    if request.method == "POST":
        data = request.get_json(silent=True)
        key, value = (data.get("key"), data.get("value")) if isinstance(data, dict) else (None, None)
        level = key in IMAGING_LEVELS and type(value) in (int, float) and 0 <= value <= 100
        if not level and not (isinstance(key, str) and value in IMAGING_MODES.get(key, ())):
            return jsonify(ok=False, error="Ajuste inválido."), 400
        change = (key, value)
    try:
        response = jsonify(ok=True, **imaging(change))
    except Exception as error:
        print(f"Imagem: a câmera não respondeu: {error}", flush=True)
        return jsonify(ok=False, error="A câmera não respondeu. Tente de novo."), 502
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/api/move/<direction>", methods=["POST"])
def api_move(direction):
    data = request.get_json(silent=True) or {}

    try:
        speed = float(data.get("speed", 0.25))
    except Exception:
        speed = 0.25

    speed = max(0.05, min(speed, 1.0))

    moves = {
        "up": {"y": speed},
        "down": {"y": -speed},
        "left": {"x": -speed},
        "right": {"x": speed},
        "zoom_in": {"zoom": speed},
        "zoom_out": {"zoom": -speed},
    }

    if direction not in moves:
        return jsonify({"ok": False, "error": "Direção inválida."}), 400

    if ptz_locked():
        return jsonify(PTZ_LOCKED), 409

    try:
        mover(**moves[direction])
        on_ptz_move()

        return jsonify({"ok": True, "direction": direction, "speed": speed})

    except Exception as e:
        print(f"Erro PTZ: {e}", flush=True)

        return jsonify({"ok": False, "error": f"PTZ indisponível: {e}"}), 500


@app.route("/api/stop", methods=["POST"])
def api_stop():
    if ptz_locked(stopping=True):
        return jsonify(PTZ_LOCKED), 409

    try:
        parar()

        return jsonify({"ok": True})

    except Exception as e:
        print(f"Erro STOP: {e}", flush=True)

        return jsonify({"ok": False, "error": f"PTZ indisponível: {e}"}), 500


# ============================================================
# STATUS DO STREAM (consultado pela página a cada 2s)
# ============================================================


@app.route("/api/video_status", methods=["GET"])
def api_video_status():
    vid = clean_viewer_id(request.args.get("vid"))

    # Só a página visível conta como espectador.
    if request.args.get("visible") == "1":
        viewer_heartbeat(vid)

    settings = get_video_settings()
    config = get_video_config(settings)
    stream = get_stream_health()

    with metrics_lock:
        restarts = ffmpeg_restarts

    frame_age = (
        round(stream["frame_age"], 2)
        if stream["frame_age"] is not None
        else None
    )

    response = jsonify({
        "ok": True,
        "state": stream["state"],
        "running": stream["process_alive"],
        "healthy": stream["healthy"],
        "rtsp": stream["rtsp"],
        "paused": stream["paused"],
        "mode": get_video_mode(settings),
        "name": config["name"],
        "settings": settings,
        "config": config,
        "clients": get_active_streams(),
        "has_frame": stream["has_frame"],
        "frame_age": frame_age,
        "fps": stream["fps"],
        "ffmpeg_pid": stream["ffmpeg_pid"],
        "next_retry_in": stream["next_retry_in"],
        "consecutive_failures": consecutive_failures,
        "last_error": stream["last_error"],
        "last_error_age": stream["last_error_age"],
        "restarts": restarts,
        "onvif": bool(onvif_connected and ptz is not None and profile is not None),
        "onvif_error": onvif_last_error,
        "idle_pause": IDLE_PAUSE,
        "idle_grace_seconds": IDLE_GRACE_SECONDS,
        "uptime_seconds": round(time.time() - APP_STARTED_AT, 1),
        "client": viewer_info(vid),
    })

    response.headers["Cache-Control"] = "no-store"
    return response


# ============================================================
# CÂMERA 2 (opcional)
# ============================================================
# A câmera 2 é uma segunda cópia deste módulo, carregada com as variáveis
# CAMERA2_* no lugar das CAMERA_*. Cada cópia tem os próprios globais
# (ffmpeg, watchdog, espectadores, pausa, perfil, ONVIF), então reaproveita
# toda a lógica de vídeo sem refatorar. Rotas dela ficam em /cam2/...
# shortcut: só cabe 1 câmera extra; para 3+ transformar o estado em classe.

CAMERA2_KEYS = ("IP", "ONVIF_PORT", "USER", "PASSWORD", "RTSP", "RTSP_SUB")


def load_camera2():
    values = {key: os.getenv("CAMERA2_" + key, "").strip() for key in CAMERA2_KEYS}
    missing = [k for k in ("IP", "USER", "PASSWORD", "RTSP") if not values[k]]
    if missing:
        if values["IP"]:
            print(f"Câmera 2 ignorada: falta CAMERA2_{', CAMERA2_'.join(missing)}", flush=True)
        return None

    values["ONVIF_PORT"] = values["ONVIF_PORT"] or "8899"
    overrides = {"CAMERA_" + k: v for k, v in values.items()}
    overrides["VIDEO_SETTINGS_FILE"] = str(SETTINGS_PATH.with_name("video-settings-cam2.json"))

    saved = {k: os.environ.get(k) for k in overrides}
    os.environ.update(overrides)
    try:
        spec = importlib.util.spec_from_file_location("camera2", __file__)
        module = importlib.util.module_from_spec(spec)
        sys.modules["camera2"] = module  # o Flask acha a pasta templates por aqui
        # logs da cópia saem com prefixo para distinguir das da câmera 1
        module.print = lambda *args, **kwargs: print("[cam2]", *args, **kwargs)
        spec.loader.exec_module(module)
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    return module


# ============================================================
# WEBCAM (opcional, só visualização)
# ============================================================
# A webcam roda em outro servidor (app "webcam", protegido por senha). O
# navegador não manda o cookie de lá para cá, então este servidor faz o
# login e repassa o MJPEG. Rotas em /webcam/...

WEBCAM_URL = os.getenv("WEBCAM_URL", "").strip().rstrip("/")
WEBCAM_PASSWORD = os.getenv("WEBCAM_PASSWORD", "")
# perfil do app webcam: economia, baixa, media, alta ou original
WEBCAM_PROFILE = os.getenv("WEBCAM_PROFILE", "media").strip()
# URL que liga a luz do quarto (botão junto da webcam); tem token, fica só no .env
WEBCAM_LIGHT_URL = os.getenv("WEBCAM_LIGHT_URL", "").strip()

webcam = Blueprint("webcam", __name__, url_prefix="/webcam")
webcam_http = requests.Session()
webcam_login_lock = threading.Lock()
WEBCAM_ERRORS = (requests.RequestException, RuntimeError)
WEBCAM_STATES = {"ok": "live", "inativa": "starting", "sem_sinal": "retrying"}
webcam_last_status = None  # só loga quando o status muda, para não repetir a cada consulta da página


def webcam_log(message):
    print(time.strftime("[webcam %d/%m %H:%M:%S] ") + message, flush=True)


def webcam_get(path, **kwargs):
    url = WEBCAM_URL + path
    response = webcam_http.get(url, allow_redirects=False, timeout=(5, 15), **kwargs)
    if response.status_code in (302, 401):  # sem sessão ou sessão expirada
        response.close()
        with webcam_login_lock:
            login = webcam_http.post(WEBCAM_URL + "/login", data={"password": WEBCAM_PASSWORD},
                                     allow_redirects=False, timeout=5)
        if login.status_code != 302:
            raise RuntimeError(f"login na webcam falhou (HTTP {login.status_code})")
        response = webcam_http.get(url, allow_redirects=False, timeout=(5, 15), **kwargs)
    if response.status_code != 200:
        response.close()
        raise RuntimeError(f"webcam respondeu HTTP {response.status_code}")
    return response


@webcam.route("/video_feed")
def webcam_feed():
    try:
        upstream = webcam_get(f"/stream/{WEBCAM_PROFILE}", stream=True)
    except WEBCAM_ERRORS as error:
        webcam_log(f"não abriu o stream: {error}")
        return jsonify(ok=False, error=str(error)), 502

    def relay():
        try:
            yield from upstream.iter_content(chunk_size=None)
        except requests.RequestException as error:
            webcam_log(f"stream caiu no meio: {error}")
            raise  # mantém a conexão quebrada para a página reconectar
        finally:
            upstream.close()  # navegador saiu: libera a webcam também

    return Response(relay(), content_type=upstream.headers["Content-Type"],
                    headers={"Cache-Control": "no-store"})


@webcam.route("/snapshot.jpg")
def webcam_snapshot():
    try:
        upstream = webcam_get("/snapshot.jpg")
    except WEBCAM_ERRORS as error:
        webcam_log(f"snapshot falhou: {error}")
        return jsonify(ok=False, error=str(error)), 502

    response = Response(upstream.content, mimetype="image/jpeg")
    response.headers["Cache-Control"] = "no-store"
    if request.args.get("download"):
        name = time.strftime("webcam-%Y-%m-%d_%H-%M-%S.jpg")
        response.headers["Content-Disposition"] = f'attachment; filename="{name}"'
    return response


@webcam.route("/api/video_status")
def webcam_status():
    # Só o que a página usa para o aviso sobre o vídeo; falha vira "retrying" com o motivo.
    global webcam_last_status
    try:
        camera = webcam_get("/api/status").json()["camera"]
        data = {"state": WEBCAM_STATES.get(camera, "retrying"), "last_error": "webcam sem sinal"}
        status = f"câmera {camera}"
    except (*WEBCAM_ERRORS, ValueError, KeyError) as error:
        data = {"state": "retrying", "last_error": str(error)}
        status = f"erro: {error}"
    if status != webcam_last_status:
        webcam_log(f"status: {webcam_last_status} -> {status}")
        webcam_last_status = status
    response = jsonify(data)
    response.headers["Cache-Control"] = "no-store"
    return response


@webcam.route("/api/light", methods=["POST"])
def webcam_light():
    # Chamado pelo servidor: o navegador não leria o status de outro domínio (CORS).
    try:
        code = requests.post(WEBCAM_LIGHT_URL, timeout=(5, 10)).status_code
    except requests.RequestException as error:
        webcam_log(f"luz falhou: {error}")
        return jsonify({"ok": False, "error": str(error)}), 502
    webcam_log(f"luz acionada: HTTP {code}")  # para cruzar com quedas da webcam
    return jsonify({"ok": code == 200, "status": code})


# ============================================================
# ATALHOS (6 botões que fazem um GET/POST, ex.: ligar luzes)
# ============================================================
# O servidor faz a chamada: o navegador não leria a resposta de outro domínio
# (CORS). Configurados pela página e salvos em data/buttons.json.
# shortcut: qualquer um na rede pode apontar os botões para qualquer URL
# (mesmo risco aceito de não ter login); exigir login se sair da LAN.

BUTTONS_PATH = SETTINGS_PATH.with_name("buttons.json")
BUTTONS_COUNT = 6
EMPTY_BUTTON = {"name": "", "icon": "💡", "method": "POST", "url": ""}
# nome e sentido das setas por câmera (chave = base da rota), por cima do padrão
CAMERAS_PATH = SETTINGS_PATH.with_name("cameras.json")
camera_names = Blueprint("camera_names", __name__)
camera_names_lock = threading.Lock()


def load_camera_names():
    try:
        saved = json.loads(CAMERAS_PATH.read_text())
        for camera in CAMERAS:
            camera.update(saved.get(camera["base"], {}))
    except FileNotFoundError:
        pass
    except (OSError, ValueError, AttributeError, TypeError) as error:
        print(f"Nomes das câmeras não carregados: {error}", flush=True)


@camera_names.route("/api/cameras", methods=["POST"])
def api_set_camera():
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    camera = next((c for c in CAMERAS if c["base"] == data.get("base") and not c.get("view_only")), None)
    name = data.get("name")
    if camera is None or type(data.get("invert_pan")) is not bool or not isinstance(name, str) \
            or not 1 <= len(name.strip()) <= 20:
        return jsonify(ok=False, error="Use um nome de 1 a 20 letras."), 400
    change = {"name": name.strip(), "invert_pan": data["invert_pan"]}
    with camera_names_lock:
        try:
            # parte do arquivo: não perde a câmera 2 se ela estiver fora do .env no momento
            saved = json.loads(CAMERAS_PATH.read_text()) if CAMERAS_PATH.exists() else {}
            write_json(CAMERAS_PATH, saved | {camera["base"]: change})
        except (OSError, ValueError) as error:
            print(f"ERRO: câmera não salva: {error}", flush=True)
            return jsonify(ok=False, error="Não foi possível salvar."), 500
        camera.update(change)
    return jsonify(ok=True)


buttons = Blueprint("buttons", __name__)
buttons_lock = threading.Lock()


def validate_buttons(data):
    if not isinstance(data, list) or len(data) != BUTTONS_COUNT:
        raise ValueError(f"Envie os {BUTTONS_COUNT} botões.")
    clean = []
    for n, item in enumerate(data, 1):
        if not isinstance(item, dict):
            raise ValueError(f"Botão {n} inválido.")
        button = {k: str(item.get(k, "")).strip() for k in EMPTY_BUTTON}
        if len(button["name"]) > 30 or len(button["icon"]) > 8:
            raise ValueError(f"Botão {n}: nome ou ícone grande demais.")
        if button["method"] not in ("GET", "POST"):
            raise ValueError(f"Botão {n}: método deve ser GET ou POST.")
        if button["url"] and not re.match(r"https?://[^\s/]+", button["url"]):
            raise ValueError(f"Botão {n}: a URL deve começar com http:// ou https://")
        if button["url"] and not button["name"]:
            raise ValueError(f"Botão {n}: dê um nome.")
        clean.append(button)
    return clean


def load_buttons():
    try:
        return validate_buttons(json.loads(BUTTONS_PATH.read_text()))
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as error:
        print(f"Atalhos não carregados: {error}", flush=True)
    return [EMPTY_BUTTON.copy() for _ in range(BUTTONS_COUNT)]


@buttons.route("/api/buttons", methods=["GET"])
def api_get_buttons():
    with buttons_lock:
        response = jsonify(load_buttons())
    response.headers["Cache-Control"] = "no-store"
    return response


@buttons.route("/api/buttons", methods=["POST"])
def api_set_buttons():
    try:
        data = validate_buttons(request.get_json(silent=True))
    except ValueError as error:
        return jsonify(ok=False, error=str(error)), 400
    with buttons_lock:
        try:
            write_json(BUTTONS_PATH, data)
        except OSError:
            app.logger.exception("Falha salvando atalhos")
            return jsonify(ok=False, error="Não foi possível salvar os atalhos."), 500
    return jsonify(ok=True, buttons=data)


@buttons.route("/api/buttons/<int:index>", methods=["POST"])
def api_press_button(index):
    with buttons_lock:
        items = load_buttons()
    if not 0 <= index < BUTTONS_COUNT or not items[index]["url"]:
        return jsonify(ok=False, error="Botão não configurado."), 404
    button = items[index]
    try:
        code = requests.request(button["method"], button["url"], timeout=(5, 10)).status_code
    except requests.RequestException as error:
        # só o tipo: a mensagem traz a URL com o token
        print(f"Atalho {button['name']}: falhou ({type(error).__name__})", flush=True)
        return jsonify(ok=False, error=f"sem resposta ({type(error).__name__})"), 502
    print(f"Atalho {button['name']}: HTTP {code}", flush=True)
    return jsonify(ok=200 <= code < 300, status=code)


def try_onvif(module):
    try:
        module.conectar_onvif()
    except Exception as error:
        module.onvif_last_error = str(error)
        module.print(f"Erro ONVIF: {error}. O PTZ tentará reconectar ao ser usado.", flush=True)


# ============================================================
# START
# ============================================================


if __name__ == "__main__":
    print("", flush=True)
    print("====================================", flush=True)
    print(" CAMERA WEB", flush=True)
    print("====================================", flush=True)
    print(f"Câmera: {CAMERA_IP}", flush=True)
    print(f"ONVIF: {CAMERA_IP}:{ONVIF_PORT}", flush=True)
    print(f"RTSP: {mask_secrets(RTSP_URL)}", flush=True)
    print(f"RTSP sub: {mask_secrets(RTSP_SUB_URL) or '(não configurado)'}", flush=True)
    print(f"Porta web: {WEB_PORT}", flush=True)
    print(f"Modo inicial: {get_video_config()['name']}", flush=True)
    print(
        "Pausa sem espectadores: "
        + (f"ligada ({IDLE_GRACE_SECONDS:.0f}s de tolerância)" if IDLE_PAUSE else "desligada"),
        flush=True,
    )

    # ========================================================
    # ONVIF
    # ========================================================

    try:
        conectar_onvif()

    except Exception as e:
        onvif_last_error = str(e)
        print(f"\nErro ONVIF: {e}", flush=True)
        print(
            "O vídeo continuará funcionando; o PTZ tentará reconectar ao ser usado.",
            flush=True,
        )

    # ========================================================
    # INICIAR UM ÚNICO FFMPEG + WATCHDOG
    # ========================================================

    detect.start(lambda: (latest_frame, latest_frame_time), SETTINGS_PATH.parent, write_json,
                 salvar_posicao, voltar_posicao)
    app.register_blueprint(detect.routes)
    detect_active = detect.active
    on_ptz_move = detect.camera_moved
    ptz_locked = lambda stopping=False: detect.turning() if stopping else detect.returning() > 0

    start_video_worker()
    start_video_watchdog()

    # Câmera 2: worker pausado até alguém abrir o vídeo dela (pausa automática).
    camera2 = load_camera2()
    video_modules = [sys.modules[__name__]]

    if camera2 is not None:
        print(f"Câmera 2: {camera2.CAMERA_IP} · RTSP sub: "
              f"{mask_secrets(camera2.RTSP_SUB_URL) or '(não configurado)'}", flush=True)
        app.wsgi_app = DispatcherMiddleware(app.wsgi_app, {"/cam2": camera2.app})
        CAMERAS.append({
            "name": "Câmera 2",
            "base": "/cam2",
            "invert_pan": env_bool("CAMERA2_INVERT_PAN", True),
        })
        video_modules.append(camera2)
        threading.Thread(target=try_onvif, args=(camera2,), daemon=True).start()
        camera2.start_video_worker()
        camera2.start_video_watchdog()

    app.register_blueprint(buttons)

    if WEBCAM_URL and WEBCAM_PASSWORD:
        print(f"Webcam: {WEBCAM_URL} · perfil {WEBCAM_PROFILE}", flush=True)
        app.register_blueprint(webcam)
        CAMERAS.append({"name": "Webcam", "base": "/webcam", "invert_pan": False, "view_only": True,
                        "light": bool(WEBCAM_LIGHT_URL)})
    elif WEBCAM_URL:
        print("Webcam ignorada: falta WEBCAM_PASSWORD", flush=True)

    load_camera_names()
    app.register_blueprint(camera_names)

    # ========================================================
    # ENCERRAMENTO LIMPO (docker stop / deploy)
    # ========================================================
    # Sem isto o docker espera 10s e manda SIGKILL: o ffmpeg morre sem
    # TEARDOWN e a câmera fica com sessão RTSP órfã (conexões seguintes
    # demoram ou dão timeout).

    def handle_shutdown(signum, frame):
        print(f"\nSinal {signal.Signals(signum).name} recebido. Encerrando...", flush=True)
        for module in video_modules:
            module.ffmpeg_stop_event.set()
            module.viewer_wakeup.set()
        # em paralelo: cada encerramento pode esperar a câmera (TEARDOWN)
        stoppers = [threading.Thread(target=m.stop_ffmpeg_process) for m in video_modules]
        for thread in stoppers:
            thread.start()
        for thread in stoppers:
            thread.join()
        sys.exit(0)

    signal.signal(signal.SIGTERM, handle_shutdown)
    signal.signal(signal.SIGINT, handle_shutdown)

    print(f"\nServidor iniciado: http://0.0.0.0:{WEB_PORT}\n", flush=True)

    app.run(
        host="0.0.0.0",
        port=WEB_PORT,
        debug=False,
        threaded=True,
        use_reloader=False,
    )
