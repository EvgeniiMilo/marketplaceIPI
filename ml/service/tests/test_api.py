"""Тесты ML-сервиса: контракт, валидация, препроцессинг, реальный чекпоинт и ONNX.

Запуск: cd ml/service && pytest -q
"""

from __future__ import annotations

import io
import sys
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from model import apply_readout, coral_probs, preprocess  # noqa: E402


# ------------------------------------------------------------------ helpers ---
def png_bytes(color=(120, 60, 30), size=(640, 480)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


class FakePredictor:
    """Заглушка: проверяем контракт, а не качество модели."""

    backend = "torch"

    class cfg:
        model_version = "fake-v1"

    def predict(self, images):
        assert 1 <= len(images) <= 3
        return {"condition": 4, "stains": "minor", "holes": "none",
                "confidence": 0.71, "model_version": "fake-v1", "_ms": 1.0}


# ------------------------------------------------------------ препроцессинг ---
def test_preprocess_shape_and_norm():
    x = preprocess(Image.new("RGB", (800, 600), (128, 128, 128)), 224)
    assert x.shape == (3, 224, 224) and x.dtype == np.float32
    expected = (128 / 255.0 - 0.485) / 0.229
    assert abs(float(x[0].mean()) - expected) < 1e-3


def test_preprocess_handles_rgba_and_portrait():
    im = Image.new("RGBA", (300, 900), (10, 200, 10, 0))   # полностью прозрачный
    x = preprocess(im, 224)
    assert x.shape == (3, 224, 224)
    # прозрачное -> белый фон, значит яркость высокая
    assert float(x[0].mean()) > 0.5


def test_coral_probs_sums_to_one_and_is_ordered():
    logits = np.array([[2.0, 0.0, -2.0, -4.0]], dtype=np.float32)
    p = coral_probs(logits)
    assert p.shape == (1, 5)
    assert abs(float(p.sum()) - 1.0) < 1e-9
    assert p[0, 0] > p[0, 4]                       # чем больше логит, тем хуже класс
    surv = 1.0 - np.cumsum(p[0])[:-1]              # P(y > k) — должна убывать по k
    assert (np.diff(surv) < 0).all()
    assert np.allclose(surv, 1.0 / (1.0 + np.exp(-logits[0])), atol=1e-6)


def test_apply_readout_modes():
    p = np.array([[0.1, 0.2, 0.4, 0.2, 0.1]], dtype=np.float64)
    assert int(apply_readout(p, "argmax")[0][0]) == 2
    k, _ = apply_readout(p, "expect", offset=-0.4)
    assert 0 <= int(k[0]) <= 4
    k2, q = apply_readout(p, "argmax", prior=[0.1, 0.2, 0.35, 0.2, 0.15], alpha=1.0)
    assert abs(float(q.sum()) - 1.0) < 1e-9 and 0 <= int(k2[0]) <= 4


# --------------------------------------------------------------------- API ---
@pytest.fixture()
def client():
    from fastapi.testclient import TestClient
    from app import create_app

    with TestClient(create_app(predictor_factory=lambda: FakePredictor())) as c:
        yield c


def test_healthz(client):
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "model_version": "fake-v1", "backend": "torch"}


def test_predict_one_two_three_images(client):
    for n in (1, 2, 3):
        files = [("images", (f"{i}.png", png_bytes(), "image/png")) for i in range(n)]
        r = client.post("/predict", files=files)
        assert r.status_code == 200, r.text
        body = r.json()
        assert set(body) == {"condition", "stains", "holes", "confidence", "model_version"}
        assert 1 <= body["condition"] <= 5
        assert body["stains"] in {"none", "minor", "major"}
        assert body["holes"] in {"none", "minor", "major"}
        assert 0.0 <= body["confidence"] <= 1.0


def test_predict_rejects_four_images(client):
    files = [("images", (f"{i}.png", png_bytes(), "image/png")) for i in range(4)]
    r = client.post("/predict", files=files)
    assert r.status_code == 400
    assert "1 до 3" in r.json()["detail"]


def test_predict_rejects_non_image(client):
    r = client.post("/predict", files=[("images", ("a.txt", b"hello", "text/plain"))])
    assert r.status_code == 415


def test_predict_rejects_broken_image(client):
    r = client.post("/predict", files=[("images", ("a.png", b"not an image", "image/png"))])
    assert r.status_code == 400
    assert "изображение" in r.json()["detail"]


def test_predict_requires_files(client):
    assert client.post("/predict").status_code == 422


# ------------------------------------------------- реальный чекпоинт и ONNX ---
torch = pytest.importorskip("torch")
timm = pytest.importorskip("timm")


@pytest.fixture(scope="module")
def ckpt(tmp_path_factory):
    from net import GarmentNet

    torch.manual_seed(0)
    model = GarmentNet(num_classes=5, loss="coral")
    ck = {"model": model.state_dict(), "ema": model.state_dict(),
          "config": {"num_classes": 5, "loss": "coral", "img_size": 224,
                     "run_name": "unit_test"},
          "best": {"qwk": 0.0}, "stage": "full", "epoch": 0}
    path = tmp_path_factory.mktemp("w") / "ckpt_unit_test.pt"
    torch.save(ck, path)
    return path, model


def test_predictor_from_checkpoint(ckpt):
    from predictor import Predictor

    path, _ = ckpt
    pred = Predictor.from_checkpoint(path)
    assert pred.backend == "torch"
    assert pred.cfg.model_version == "unit_test"
    out = pred.predict([Image.new("RGB", (500, 700), (200, 190, 180))])
    assert 1 <= out["condition"] <= 5
    assert out["stains"] in {"none", "minor", "major"}
    assert out["confidence"] <= 1.0
    assert out["model_version"] == "unit_test"
    assert out["_ms"] >= 0


def test_predictor_aggregates_photos(ckpt):
    from predictor import Predictor

    path, _ = ckpt
    pred = Predictor.from_checkpoint(path)
    imgs = [Image.new("RGB", (400, 400), c) for c in ((10, 10, 10), (240, 240, 240))]
    r = pred.predict_proba(imgs)
    assert r["probs"].shape == (2, 5)
    assert abs(float(r["cond"].sum()) - 1.0) < 1e-9
    assert r["stains"].shape == (3,) and r["holes"].shape == (3,)


def test_temperature_only_affects_confidence(ckpt):
    from predictor import Predictor

    path, _ = ckpt
    imgs = [Image.new("RGB", (400, 400), (10, 10, 10))]
    cold = Predictor.from_checkpoint(path, temperature=1.0).predict_proba(imgs)
    warm = Predictor.from_checkpoint(path, temperature=3.0).predict_proba(imgs)
    assert int(cold["cond_index"][0]) == int(warm["cond_index"][0])   # решение не меняется
    assert np.allclose(cold["cond"], warm["cond"])
    assert not np.allclose(cold["cond_conf"], warm["cond_conf"])      # уверенность — да


def test_onnx_matches_torch(ckpt, tmp_path):
    from predictor import Predictor

    path, model = ckpt
    onnx_path = tmp_path / "model_unit_test.onnx"
    dummy = torch.randn(2, 3, 224, 224)
    torch.onnx.export(model, dummy, str(onnx_path), input_names=["input"],
                      output_names=["cond", "stains", "holes"],
                      dynamic_axes={"input": {0: "batch"}, "cond": {0: "batch"},
                                    "stains": {0: "batch"}, "holes": {0: "batch"}},
                      opset_version=17, dynamo=False)

    pred_onnx = Predictor.from_onnx(onnx_path, model_version="unit_test")
    assert pred_onnx.backend == "onnx"
    imgs = [Image.new("RGB", (224, 224), (30, 30, 30)),
            Image.new("RGB", (224, 224), (220, 220, 220))]
    r_onnx = pred_onnx.predict_proba(imgs)
    r_torch = Predictor.from_checkpoint(path).predict_proba(imgs)
    assert np.allclose(r_onnx["cond"], r_torch["cond"], atol=1e-4)
    out = pred_onnx.predict(imgs)
    assert 1 <= out["condition"] <= 5
