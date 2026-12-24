"""python3 test_detect.py"""
import json
import tempfile
import time
from pathlib import Path

import flask
import numpy as np
import detect as d

AREA = [[0.4, 0.6], [0.9, 0.6], [0.9, 0.9], [0.4, 0.9]]

assert d.inside(0.5, 0.7, AREA) and not d.inside(0.3, 0.7, AREA) and not d.inside(0.5, 0.95, AREA)

# recorte fica na lente de baixo (imagem empilhada) e dentro da imagem
left, top, right, bottom = d.crop_box(AREA, 640, 720)
assert top >= 360 and left < 256 and right > 576 and 648 < bottom <= 720
assert d.crop_box([[0, 0], [1, 0], [1, 1]], 640, 720) == (0, 0, 640, 720)

for bad in (None, {}, {"enabled": 1, "area": []}, {"enabled": True, "area": []},
            {"enabled": False, "area": [[0, 0], [1, 1]]},
            {"enabled": False, "area": [[0, 0], [1, 1], [0, float("nan")]]},
            {"enabled": False, "area": [[0, 0], [1, 1], [0, 2]]}):
    try:
        d.validate_config(bad)
    except ValueError:
        continue
    raise AssertionError(bad)
assert d.validate_config({"enabled": True, "area": AREA})["area"] == AREA

# passou rápido: não avisa. Ficou: avisa uma vez só, e de novo só após sair
p = d.Presence()
assert not any(p.update(s, t) for s, t in [(True, 0), (True, 1), (False, 1.5), (False, 6), (True, 7)])
# a IA perde a pessoa por alguns segundos no meio: ainda é a mesma visita
p = d.Presence()
assert [t for s, t in [(True, 0), (False, 1), (False, 3), (True, 4)] if p.update(s, t)] == [4]
p = d.Presence()
assert [t for t in range(60) if p.update(True, t)] == [d.config["options"]["dwell"]]
assert not any(p.update(False, t) for t in range(60, 100))
assert [t for t in range(100, 110) if p.update(True, t)] == []       # voltou logo: mesma visita
assert [t for t in range(200, 210) if p.update(True, t)] == [202]    # visita nova

# célula (x=10, y=5) do stride 8, caixa 80x160 px, recorte ampliado 2x
out = np.zeros((3549, 85), np.float32)
i = 5 * 52 + 10
out[i, :6] = [0, 0, np.log(10), np.log(20), 1, 0.9]
(score, *box), = d.decode_people(out, 2)
assert round(score, 2) == 0.9 and np.allclose(box, [20, -20, 60, 60])

# opções
base = d.config["options"]
assert d.validate_options(base) == base
for bad in (None, {}, base | {"dwell": 31}, base | {"dwell": True}, base | {"alarm": 1}, base | {"notify_to": "24:00"}):
    try:
        d.validate_options(bad)
    except ValueError:
        continue
    raise AssertionError(bad)
assert d.in_schedule("00:00", "00:00", "13:00")
assert d.in_schedule("08:00", "18:00", "08:00") and not d.in_schedule("08:00", "18:00", "18:00")
assert d.in_schedule("22:00", "06:00", "23:30") and d.in_schedule("22:00", "06:00", "05:59")
assert not d.in_schedule("22:00", "06:00", "12:00")

assert d.rings(base, "03:00") and not d.rings(base | {"alarm": False}, "12:00")
night = base | {"quiet_from": "22:00", "quiet_to": "07:00"}
assert [d.rings(night, t) for t in ("21:59", "22:00", "03:00", "06:59", "07:00")] == [True, False, False, False, True]

# fotos: home, paginação, troca de pasta e expurgo
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp).resolve()
    d.STORAGE_ROOT, d.data_dir = root, root
    d.write_json = lambda path, data: path.write_text(json.dumps(data))
    old, new = root / "a", root / "b" / "c"
    old.mkdir()
    d.config["folder"] = str(old)
    now = time.time()
    stamp = lambda age: time.strftime("%Y%m%d-%H%M%S.jpg", time.localtime(now - age))
    names = [stamp(i * 60) for i in range(40)]
    for name in [*names, stamp(31 * 86400), "ferias.jpg"]:
        (old / name).write_text(name)

    app = flask.Flask(__name__)
    app.register_blueprint(d.routes)
    http = app.test_client()
    assert http.get("/api/detect").json["photos"] == names[:9]
    d.purge(now)
    assert d.photos() == names and (old / "ferias.jpg").exists()  # só apaga foto da detecção
    first, last = (http.get(f"/api/detections?page={n}").json for n in (1, 99))
    assert first["photos"] == names[:24] and last["photos"] == names[24:] and last["page"] == last["pages"] == 2

    sent = []
    d.send_phone = lambda name, ring: sent.append(name) or True
    changed = base | {"min_score": 95, "notify_phone": False}
    assert http.post("/api/detect/options", json=base | {"keep_days": 0}).status_code == 400
    assert http.post("/api/detect/options", json=changed).json["options"] == changed
    assert json.loads((root / "detect.json").read_text())["options"] == changed
    assert d.decode_people(out, 2) == []  # a certeza escolhida vale na hora
    d.notify("x.jpg")
    assert sent == []
    d.config["options"] = base
    d.notify("x.jpg")
    for _ in range(100):  # sai em outra thread
        if sent:
            break
        time.sleep(0.01)
    assert sent == ["x.jpg"]

    move = lambda folder: http.post("/api/detections/folder", json={"folder": folder}).status_code
    for bad in ("", None, "/etc", str(root), f"{root}/../x", "relativa"):
        assert move(bad) == 400, bad
    assert move(str(old)) == 200 and d.photos() == names  # mesma pasta não perde nada
    (root / "arquivo").write_text("")
    assert move(str(root / "arquivo")) == 500 and d.photos() == names
    assert move(str(new)) == 200 and d.photos() == names
    assert [p.name for p in old.iterdir()] == ["ferias.jpg"]
    assert json.loads((root / "detect.json").read_text())["folder"] == str(new)
    (new / "ferias.jpg").write_text("")
    assert http.get(f"/detections/{names[0]}").status_code == 200
    d.Image.new("RGB", (640, 720)).save(new / names[0])
    lens = http.get(f"/detections/{names[0]}?lente=1")
    assert d.Image.open(d.io.BytesIO(lens.data)).size == (640, 360)
    assert http.get(f"/detections/{stamp(99 * 86400)}?lente=1").status_code == 404
    assert http.get("/detections/ferias.jpg").status_code == 404
print("ok")
