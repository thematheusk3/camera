"""Detecção de pessoas numa área desenhada na imagem da câmera 1 (garagem).

Usa os quadros que o app já recebe (não abre outra conexão com a câmera),
recorta só a região da área e roda o YOLOX-tiny na CPU.
"""
import io
import json
import math
import os
import re
import shutil
import tempfile
import threading
import time
from pathlib import Path

import numpy as np
import requests
from flask import Blueprint, Response, abort, jsonify, request, send_from_directory
from PIL import Image, ImageDraw

MODEL_PATH = os.getenv("DETECT_MODEL", "/app/models/yolox_tiny.onnx")
# android-nexus: leva o aviso ao celular pela rede de casa ou pela Tailscale
NEXUS_URL = os.getenv("DETECT_NEXUS_URL", "http://127.0.0.1:47421/local/alerta")
RING_SECONDS = 20
WEB_PORT = int(os.getenv("WEB_PORT", "3000"))

INPUT_SIZE = 416
INTERVAL_SECONDS = 0.5
GAP_SECONDS = 5        # falha curta da IA não zera a contagem (com 1,6 s, um aviso real atrasou 25 s)
RECHECK_SECONDS = 5    # sem mudança na imagem, reanalisa só a cada tanto
MOTION_LEVEL = 12      # diferença (0-255) que conta como mudança na miniatura
HOME_PHOTOS = 9        # as mais novas ficam na página inicial; a aba Detecções mostra todas
PAGE_SIZE = 24
# opções da página: (padrão, mínimo, máximo)
LIMITS = {
    "min_score": (45, 20, 95),    # certeza da IA, em %
    "dwell": (2, 0, 30),          # segundos na área antes de avisar (ignora quem só passa rápido)
    "absent": (60, 5, 3600),      # área vazia por esse tempo = próxima pessoa gera novo aviso
    "photo_gap": (10, 2, 3600),   # área vazia por esse tempo = próxima pessoa gera nova foto
    "ring_after": (30, 0, 300),   # segundos sem OK nem abrir a câmera até tocar o alarme
    "keep_days": (30, 1, 365),    # expurgo: fotos mais velhas que isso são apagadas
}
STORAGE_ROOT = Path("/mnt/ssd")  # único disco montado no contêiner para as fotos
# shortcut: a câmera não informa quando chegou (posição e estado vêm sempre zerados);
# trava por tempo fixo, medido com folga. Aumentar se a volta demorar mais.
RETURN_SECONDS = 10
PHOTO_NAME = re.compile(r"\d{8}-\d{6}\.jpg")

routes = Blueprint("detect", __name__)
lock = threading.Lock()
photo_lock = threading.Lock()  # trocar de pasta não pode cruzar com foto nova nem expurgo
config = {"enabled": False, "area": [], "moved": False, "preset": False,
          "folder": str(STORAGE_ROOT / "camera-deteccao"),
          "options": {key: limits[0] for key, limits in LIMITS.items()}
          # notify_from == notify_to: avisa o dia todo
          | {"notify_phone": True, "alarm": True, "notify_from": "00:00", "notify_to": "00:00",
             # quiet_from == quiet_to: o alarme toca em qualquer horário
             "quiet_from": "00:00", "quiet_to": "00:00"}}
state = {"state": "off", "error": None, "inference_ms": None}
data_dir = Path("/app/data")
returning_until = 0  # volta à posição em curso; inf = comando ainda não aceito
# vêm do app.py em start()
write_json = save_position = goto_position = None


# ---------------- lógica pura (testada em test_detect.py) ----------------

def validate_config(data):
    if not isinstance(data, dict) or type(data.get("enabled")) is not bool:
        raise ValueError("Configuração inválida.")
    area = data.get("area")
    if not isinstance(area, list) or len(area) > 20 or 0 < len(area) < 3:
        raise ValueError("A área precisa de 3 a 20 pontos.")
    for point in area:
        if not (isinstance(point, list) and len(point) == 2
                and all(type(v) in (int, float) and 0 <= v <= 1 for v in point)):
            raise ValueError("Ponto da área inválido.")
    if data["enabled"] and not area:
        raise ValueError("Desenhe a área antes de ligar.")
    return {"enabled": data["enabled"], "area": area}


def validate_options(data):
    if not isinstance(data, dict):
        raise ValueError("Opções inválidas.")
    clean = {}
    for key, (_, low, high) in LIMITS.items():
        if type(data.get(key)) is not int or not low <= data[key] <= high:
            raise ValueError(f"Valor fora do limite ({low} a {high}).")
        clean[key] = data[key]
    for key in ("notify_phone", "alarm"):
        if type(data.get(key)) is not bool:
            raise ValueError("Opções inválidas.")
        clean[key] = data[key]
    for key in ("notify_from", "notify_to", "quiet_from", "quiet_to"):
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(data.get(key))):
            raise ValueError("Horário inválido.")
        clean[key] = data[key]
    return clean


def in_schedule(start, end, now):
    """Horários "HH:MM"; o período pode passar da meia-noite."""
    if start <= end:
        return start == end or start <= now < end
    return now >= start or now < end


def rings(options, now):
    """Toca o alarme? No horário de silêncio vai só a notificação."""
    start, end = options["quiet_from"], options["quiet_to"]
    return options["alarm"] and (start == end or not in_schedule(start, end, now))


def inside(x, y, area):
    """Ponto dentro do polígono (ray casting)."""
    result = False
    for (x1, y1), (x2, y2) in zip(area, area[1:] + area[:1]):
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            result = not result
    return result


def crop_box(area, width, height):
    """Região analisada, em pixels: a área mais folga, sobretudo em cima (os pés
    ficam na área, o corpo passa dela). A câmera empilha duas lentes; se a área
    está numa só, o recorte não invade a outra."""
    xs, ys = zip(*area)
    top, bottom = 0.0, 1.0
    if height > width:
        if min(ys) >= 0.5:
            top = 0.5
        elif max(ys) <= 0.5:
            bottom = 0.5
    lens = bottom - top
    return (
        int(max(0, min(xs) - 0.06) * width),
        int(max(top, min(ys) - 0.35 * lens) * height),
        math.ceil(min(1, max(xs) + 0.06) * width),
        math.ceil(min(bottom, max(ys) + 0.05 * lens) * height),
    )


def decode_people(output, scale):
    """Saída crua do YOLOX -> [(nota, x1, y1, x2, y2)] em pixels do recorte.
    Sem NMS: caixas repetidas da mesma pessoa não mudam o "tem alguém"."""
    grids, strides = [], []
    for stride in (8, 16, 32):
        n = INPUT_SIZE // stride
        gy, gx = np.mgrid[:n, :n]
        grids.append(np.stack((gx, gy), -1).reshape(-1, 2))
        strides.append(np.full((n * n, 1), stride))
    grid, stride = np.concatenate(grids), np.concatenate(strides)
    scores = output[:, 4] * output[:, 5]  # classe 0 do COCO = pessoa
    keep = scores >= config["options"]["min_score"] / 100
    center = (output[keep, :2] + grid[keep]) * stride[keep] / scale
    half = np.exp(output[keep, 2:4]) * stride[keep] / scale / 2
    boxes = np.hstack((scores[keep, None], center - half, center + half))
    return [tuple(map(float, box)) for box in boxes]


class Presence:
    """Um aviso por visita: a pessoa fica "dwell" segundos na área e avisa uma vez;
    só volta a avisar depois que a área ficar vazia por "absent" segundos."""

    def __init__(self):
        self.first = self.last = None
        self.alerted = False

    def update(self, seen, now):
        if self.last is not None:
            limit = config["options"]["absent"] if self.alerted else GAP_SECONDS
            if now - self.last > limit:
                self.__init__()
        if not seen:
            return False
        self.last = now
        if self.first is None:
            self.first = now
        if self.alerted or now - self.first < config["options"]["dwell"]:
            return False
        self.alerted = True
        return True


# ---------------- IA ----------------

def load_model():
    import onnxruntime  # só ocupa memória se a detecção for ligada
    options = onnxruntime.SessionOptions()
    options.intra_op_num_threads = 1  # não disputa CPU com os outros serviços
    return onnxruntime.InferenceSession(MODEL_PATH, options, providers=["CPUExecutionProvider"])


def find_people(session, image):
    scale = min(INPUT_SIZE / image.width, INPUT_SIZE / image.height)
    resized = image.resize((max(1, int(image.width * scale)), max(1, int(image.height * scale))))
    canvas = Image.new("RGB", (INPUT_SIZE, INPUT_SIZE), (114, 114, 114))
    canvas.paste(resized)
    tensor = np.asarray(canvas, dtype=np.float32)[:, :, ::-1].transpose(2, 0, 1)[None]
    name = session.get_inputs()[0].name
    return decode_people(session.run(None, {name: np.ascontiguousarray(tensor)})[0][0], scale)


# ---------------- worker ----------------

def active():
    return config["enabled"]


def returning():
    """Segundos que faltam para a volta terminar (0 = livre)."""
    return max(0, min(RETURN_SECONDS, returning_until - time.time()))


def turning():
    """O comando já foi aceito: nem o "parar" pode interromper. Antes disso pode,
    senão a câmera ficaria girando se a volta falhasse."""
    return returning() > 0 and returning_until != math.inf


def camera_moved():
    """A câmera girou: a área pode não apontar mais para o lugar certo.
    Só a lente de baixo gira; área toda na de cima não sai do lugar."""
    with lock:
        if any(y > 0.5 for _, y in config["area"]) and not config["moved"]:
            config["moved"] = True
            try:
                save_config()
            except OSError as error:  # não pode virar erro de PTZ
                print(f"Detecção: falha salvando: {error}", flush=True)


def save_config():
    write_json(data_dir / "detect.json", config)


def photo_dir():
    return Path(config["folder"])


def save_photo(image, box, now):
    # não cria a pasta: se o SSD não montou, é melhor falhar do que encher o disco do sistema
    ImageDraw.Draw(image).rectangle(box, outline=(255, 190, 40), width=max(2, image.width // 320))
    name = time.strftime("%Y%m%d-%H%M%S.jpg", time.localtime(now))
    with photo_lock:
        image.save(photo_dir() / name, quality=85)
    return name


def photos():
    """Mais novas primeiro."""
    return sorted((p.name for p in photo_dir().glob("*.jpg") if PHOTO_NAME.fullmatch(p.name)), reverse=True)


def purge(now):
    limit = time.strftime("%Y%m%d-%H%M%S", time.localtime(now - config["options"]["keep_days"] * 86400))
    with photo_lock:
        for name in photos():
            if name < limit:
                (photo_dir() / name).unlink(missing_ok=True)


def change_folder(text):
    """Passa a gravar em outra pasta do SSD e leva as fotos junto."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Informe a pasta.")
    target = Path(text.strip()).resolve()
    if STORAGE_ROOT not in target.parents:
        raise ValueError(f"A pasta precisa ficar dentro de {STORAGE_ROOT}.")
    with photo_lock:
        source = photo_dir()
        target.mkdir(parents=True, exist_ok=True)
        if target == source.resolve():
            return
        tempfile.TemporaryFile(dir=target).close()  # confirma que dá para gravar
        names = photos()
        for name in names:
            shutil.copy2(source / name, target / name)
        with lock:
            config["folder"] = str(target)
            try:
                save_config()
            except OSError:
                config["folder"] = str(source)
                raise
        # só apaga as originais depois que tudo foi copiado e salvo
        try:
            for name in names:
                (source / name).unlink(missing_ok=True)
        except OSError as error:
            print(f"Detecção: sobraram fotos em {source}: {error}", flush=True)


def notify(name):
    # a central de alertas lê este log: "AVISO" e "ERRO" no começo viram alerta lá
    print(f"AVISO: Pessoa parada na frente de casa · {name or 'sem foto'}", flush=True)
    options, now = config["options"], time.strftime("%H:%M")
    if options["notify_phone"] and in_schedule(options["notify_from"], options["notify_to"], now):
        # em outra thread: a espera pela confirmação não pode parar a vigilância
        threading.Thread(target=send_phone, args=(name, rings(options, now)), daemon=True).start()


def send_phone(name, ring, title="Tem gente na frente de casa"):
    """True só se o celular confirmou que recebeu."""
    alert = {"titulo": title, "texto": f"Câmera da garagem, {time.strftime('%H:%M')}", "tag": "camera-pessoa",
             "porta": WEB_PORT, "caminho": "/", "foto": f"/detections/{name}?lente=1" if name else None,
             "tocar": RING_SECONDS if ring else 0, "esperar": config["options"]["ring_after"]}
    try:
        reply = requests.post(NEXUS_URL, json=alert, timeout=35)
        reply.raise_for_status()
        delivered = reply.json().get("entregue") is True
    except (requests.RequestException, ValueError) as error:
        print(f"ERRO: Detecção: o Nexus não aceitou o aviso ({type(error).__name__})", flush=True)
        return False
    print("INFO: Detecção: celular confirmou o aviso" if delivered
          else "ERRO: Detecção: o celular não confirmou o aviso; fica na fila do Nexus", flush=True)
    return delivered


def worker(get_frame):
    session = None
    presence = Presence()
    last_time = checked_at = last_seen = purged_at = 0
    photo = None
    reference = area = None
    seen = False

    while True:
        time.sleep(INTERVAL_SECONDS)
        if time.time() - purged_at > 3600:  # mesmo com a detecção desligada
            purged_at = time.time()
            try:
                purge(purged_at)
            except OSError as error:
                print(f"ERRO: Detecção: expurgo falhou: {error}", flush=True)
        with lock:
            enabled, new_area = config["enabled"], config["area"]
        if not enabled:
            state.update(state="off", error=None)
            session = None
            continue
        try:
            if session is None:
                session = load_model()
            if new_area != area:
                area, reference, seen, presence = new_area, None, False, Presence()

            if returning():  # a área ainda não está no lugar
                state.update(state="returning", error=None)
                reference, seen = None, False
                continue

            frame, frame_time = get_frame()
            now = time.time()
            if frame is None or now - frame_time > 5:
                state.update(state="no_video")
                continue
            if frame_time == last_time:
                continue
            last_time = frame_time

            image = Image.open(io.BytesIO(frame)).convert("RGB")
            left, top, right, bottom = crop_box(area, *image.size)
            crop = image.crop((left, top, right, bottom))

            # rua parada: não gasta CPU com a IA
            small = np.asarray(crop.convert("L").resize((64, 64), Image.Resampling.BOX), dtype=np.int16)
            still = reference is not None and np.abs(small - reference).max() < MOTION_LEVEL
            if still and not seen and now - checked_at < RECHECK_SECONDS:
                presence.update(False, now)
                state.update(state="watching", error=None)
                continue
            reference, checked_at = small, now

            started = time.perf_counter()
            people = [
                (score, x1 + left, y1 + top, x2 + left, y2 + top)
                for score, x1, y1, x2, y2 in find_people(session, crop)
            ]
            people = [p for p in people
                      if inside((p[1] + p[3]) / 2 / image.width, min(p[4] / image.height, 1), area)]
            seen = bool(people)
            state.update(state="person" if seen else "watching", error=None,
                         inference_ms=round(1000 * (time.perf_counter() - started)))

            # foto de quem só passa; aviso no celular só para quem fica
            if seen:
                if now - last_seen > config["options"]["photo_gap"]:
                    best = max(people)
                    try:
                        photo = save_photo(image, best[1:], now)
                    except OSError as error:  # sem disco, o aviso no celular ainda precisa sair
                        photo = None
                        print(f"ERRO: Detecção: foto não salva: {error}", flush=True)
                    print(f"Detecção: pessoa na área (nota {best[0]:.2f}) · {photo}", flush=True)
                last_seen = now
            if presence.update(seen, now):
                notify(photo)
        except Exception as error:  # um quadro ruim não pode matar a vigilância
            if state["error"] != str(error):
                print(f"Detecção: erro: {error}", flush=True)
            state.update(state="error", error=str(error))
            time.sleep(5)


def start(get_frame, directory, json_writer, position_saver, position_goer):
    global data_dir, write_json, save_position, goto_position
    data_dir, write_json = directory, json_writer
    save_position, goto_position = position_saver, position_goer
    try:
        saved = json.loads((data_dir / "detect.json").read_text())
        config.update(validate_config(saved), moved=bool(saved.get("moved")),
                      preset=bool(saved.get("preset")),
                      folder=saved.get("folder") or config["folder"])
        config["options"] = validate_options(config["options"] | saved.get("options", {}))
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as error:
        print(f"Detecção não carregada: {error}", flush=True)
    threading.Thread(target=worker, args=(get_frame,), daemon=True, name="detect").start()


# ---------------- rotas ----------------

@routes.route("/api/detect", methods=["GET"])
def api_get_detect():
    with lock:
        payload = {"ok": True, **config, **state, "returning": round(returning(), 1)}
    response = jsonify(payload | {"photos": photos()[:HOME_PHOTOS]})
    response.headers["Cache-Control"] = "no-store"
    return response


@routes.route("/api/detect", methods=["POST"])
def api_set_detect():
    try:
        data = validate_config(request.get_json(silent=True))
    except ValueError as error:
        return jsonify(ok=False, error=str(error)), 400
    changes = {}
    if data["area"] != config["area"]:
        if returning():
            return jsonify(ok=False, error="Espere a câmera terminar de voltar."), 409
        # área e posição da câmera andam juntas; sem posição, a área ainda vale
        changes = {"moved": False, "preset": False}
        try:
            save_position()
            changes["preset"] = True
        except Exception as error:
            print(f"Detecção: posição não salva: {error}", flush=True)
    with lock:
        previous = config.copy()
        config.update(data, **changes)
        try:
            save_config()
        except OSError as error:
            config.update(previous)
            print(f"Detecção: falha salvando: {error}", flush=True)
            return jsonify(ok=False, error="Não foi possível salvar a detecção."), 500
    return api_get_detect()


@routes.route("/api/detect/return", methods=["POST"])
def api_return_position():
    global returning_until
    if not config["preset"]:
        return jsonify(ok=False, error="Nenhuma posição salva. Redesenhe a área."), 409
    with lock:
        if returning():
            return jsonify(ok=False, error="A câmera já está voltando."), 409
        returning_until = math.inf
    try:
        goto_position()
        returning_until = time.time() + RETURN_SECONDS
    except Exception as error:
        returning_until = 0
        print(f"Detecção: erro voltando à posição: {error}", flush=True)
        return jsonify(ok=False, error="A câmera não respondeu. Tente de novo."), 502
    with lock:
        config["moved"] = False
        try:
            save_config()
        except OSError as error:
            print(f"Detecção: falha salvando: {error}", flush=True)
    return api_get_detect()


@routes.route("/api/detections")
def api_detections():
    names = photos()
    pages = max(1, math.ceil(len(names) / PAGE_SIZE))
    page = min(max(1, request.args.get("page", 1, type=int)), pages)
    response = jsonify(ok=True, photos=names[(page - 1) * PAGE_SIZE:page * PAGE_SIZE], page=page, pages=pages,
                       total=len(names), folder=config["folder"], available=photo_dir().is_dir(),
                       root=str(STORAGE_ROOT), keep_days=config["options"]["keep_days"])
    response.headers["Cache-Control"] = "no-store"
    return response


@routes.route("/api/detect/options", methods=["POST"])
def api_set_options():
    try:
        options = validate_options(request.get_json(silent=True))
    except ValueError as error:
        return jsonify(ok=False, error=str(error)), 400
    with lock:
        previous = config["options"]
        config["options"] = options
        try:
            save_config()
        except OSError as error:
            config["options"] = previous
            print(f"ERRO: Detecção: opções não salvas: {error}", flush=True)
            return jsonify(ok=False, error="Não foi possível salvar as opções."), 500
    return api_get_detect()


@routes.route("/api/detect/test", methods=["POST"])
def api_test_phone():
    if not send_phone(next(iter(photos()), None), config["options"]["alarm"], "Teste: aviso da câmera"):
        return jsonify(ok=False, error="O celular não confirmou o aviso. Veja se o app Nexus está ligado e com rede."), 502
    return jsonify(ok=True)


@routes.route("/api/detections/folder", methods=["POST"])
def api_set_folder():
    data = request.get_json(silent=True)
    try:
        change_folder(data.get("folder") if isinstance(data, dict) else None)
    except ValueError as error:
        return jsonify(ok=False, error=str(error)), 400
    except OSError as error:
        print(f"ERRO: Detecção: pasta não trocada: {error}", flush=True)
        return jsonify(ok=False, error="Não foi possível usar essa pasta. Continua na anterior."), 500
    return jsonify(ok=True, folder=config["folder"])


@routes.route("/detections/<name>")
def detection_photo(name):
    if not PHOTO_NAME.fullmatch(name):  # a pasta é escolhida na página: só serve fotos da detecção
        abort(404)
    if "lente" in request.args:  # só a lente da área: a foto em pé não cabe numa notificação
        try:
            image = Image.open(photo_dir() / name)
        except OSError:
            abort(404)
        if image.height > image.width:
            top = 0 if config["area"] and all(y <= 0.5 for _, y in config["area"]) else image.height // 2
            image = image.crop((0, top, image.width, top + image.height // 2))
        output = io.BytesIO()
        image.save(output, "JPEG", quality=85)
        return Response(output.getvalue(), mimetype="image/jpeg")
    return send_from_directory(photo_dir(), name)
