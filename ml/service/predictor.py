"""Инференс: ONNX Runtime (быстро, без torch) или PyTorch-чекпоинт (без конвертации).

Сервис по умолчанию берёт `.pt` из обучения — там же лежит конфиг, ничего настраивать
не нужно. ONNX-путь в 2–3 раза быстрее на CPU, но требует выставить MODEL_* в env.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

import numpy as np
from PIL import Image

try:                                     # uvicorn app:app из каталога ml/service
    from model import BUCKET, DEFECT, apply_readout, batch, coral_probs, softmax, to_rgb
except ImportError:                      # uvicorn ml.service.app:app из корня репозитория
    from .model import BUCKET, DEFECT, apply_readout, batch, coral_probs, softmax, to_rgb


@dataclass
class PredictorConfig:
    num_classes: int = 5
    loss: str = "coral"
    img_size: int = 224
    backbone: str = "convnext_tiny"
    temperature: float = 1.0
    readout: str = "argmax"          # argmax | expect
    prior: Sequence[float] | None = None
    alpha: float = 0.0               # коррекция приора: p / prior**alpha
    offset: float = 0.0              # сдвиг для readout=expect
    aggregate: str = "prob"          # prob: средние вероятности; vote: голосование фото
    bg_remove: bool = False          # rembg: обучение шло на фото без фона
    model_version: str = "unknown"


class Predictor:
    def __init__(self, cfg: PredictorConfig, *, session=None, torch_model=None, device="cpu"):
        self.cfg = cfg
        self.session = session
        self.torch_model = torch_model
        self.device = device
        self._rembg = None
        self.backend = "onnx" if session is not None else "torch"
        if cfg.bg_remove:
            from rembg import new_session  # noqa: PLC0415 - тяжёлая опциональная зависимость
            self._rembg = new_session("u2netp")

    # ------------------------------------------------------------------ load ---
    @classmethod
    def from_onnx(cls, path: str | Path, **kwargs) -> "Predictor":
        import onnxruntime as ort  # noqa: PLC0415

        cfg = PredictorConfig(**kwargs)
        opts = ort.SessionOptions()
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        opts.intra_op_num_threads = 0
        sess = ort.InferenceSession(str(path), sess_options=opts, providers=["CPUExecutionProvider"])
        return cls(cfg, session=sess)

    @classmethod
    def from_checkpoint(cls, path: str | Path, device: str = "cpu", **overrides) -> "Predictor":
        import torch  # noqa: PLC0415

        try:
            from net import GarmentNet  # noqa: PLC0415
        except ImportError:
            from .net import GarmentNet  # noqa: PLC0415

        ck = torch.load(str(path), map_location=device, weights_only=False)
        saved = ck.get("config") or {}
        cfg = PredictorConfig(
            num_classes=int(saved.get("num_classes", 5)),
            loss=str(saved.get("loss", "coral")),
            img_size=int(saved.get("img_size", 224)),
            model_version=str(saved.get("run_name", Path(path).stem)),
        )
        for key, value in overrides.items():
            if value is not None:
                setattr(cfg, key, value)
        if cfg.model_version in ("", "unknown"):
            cfg.model_version = Path(path).stem

        weights = ck["ema"] if ck.get("ema") else ck["model"]
        model = GarmentNet(cfg.num_classes, cfg.loss, cfg.backbone).to(device)
        model.load_state_dict(weights, strict=False)
        model.eval()
        return cls(cfg, torch_model=model, device=device)

    # --------------------------------------------------------------- predict ---
    def _prepare(self, images: list[Image.Image]) -> list[Image.Image]:
        out = []
        for im in images:
            if self._rembg is not None:
                from rembg import remove  # noqa: PLC0415

                im = to_rgb(remove(im, session=self._rembg))
            out.append(im)
        return out

    def _logits(self, x: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        if self.session is not None:
            names = [o.name for o in self.session.get_outputs()]
            outs = self.session.run(names, {self.session.get_inputs()[0].name: x})
            return outs[0], outs[1], outs[2]
        import torch  # noqa: PLC0415

        with torch.no_grad():
            lc, ls, lh = self.torch_model(torch.from_numpy(x).to(self.device))
        return lc.numpy(), ls.numpy(), lh.numpy()

    def predict_proba(self, images: list[Image.Image]) -> dict[str, np.ndarray]:
        """Возвращает вероятности по фото и агрегаты — удобно для отладки и тестов.

        Решение принимается по вероятностям при T=1 (как в замере readout),
        температура влияет только на `confidence` — иначе калибровка молча
        сдвигала бы предсказанный класс.
        """
        if not images:
            raise ValueError("нужно хотя бы одно изображение")
        prepared = self._prepare(images)
        x = batch(prepared, self.cfg.img_size)
        lc, ls, lh = self._logits(x)
        to_p = coral_probs if self.cfg.loss == "coral" else softmax
        p = to_p(lc)                                  # решение: без температуры
        p_conf = to_p(lc, self.cfg.temperature)       # уверенность: с калибровкой
        st = softmax(ls)
        ho = softmax(lh)
        if self.cfg.aggregate == "vote" and len(images) > 1:
            votes = p.argmax(axis=1)
            k = int(np.bincount(votes, minlength=self.cfg.num_classes).argmax())
            pm = p.mean(axis=0)
            pm = pm / max(pm.sum(), 1e-12)
        else:
            pm = p.mean(axis=0)
            pm = pm / max(pm.sum(), 1e-12)
            k = int(apply_readout(pm[None, :], self.cfg.readout, self.cfg.prior,
                                  self.cfg.alpha, self.cfg.offset)[0][0])
        conf = p_conf.mean(axis=0)
        conf = conf / max(conf.sum(), 1e-12)
        return {"probs": p, "cond": pm, "cond_index": np.array([k]), "cond_conf": conf,
                "stains": st.mean(axis=0), "holes": ho.mean(axis=0)}

    def predict(self, images: list[Image.Image]) -> dict[str, Any]:
        t0 = time.perf_counter()
        r = self.predict_proba(images)
        k = int(r["cond_index"][0])
        if self.cfg.num_classes == 3:
            condition = {0: 2, 1: 3, 2: 5}[k]
        else:
            condition = k + 1
        return {
            "condition": condition,
            "stains": DEFECT[int(r["stains"].argmax())],
            "holes": DEFECT[int(r["holes"].argmax())],
            "confidence": round(float(r["cond_conf"][k]), 4),
            "model_version": self.cfg.model_version,
            "_ms": round((time.perf_counter() - t0) * 1000, 1),
        }


def majority_bucket(condition: int) -> str:
    return ["poor", "fair", "good", "excellent"][BUCKET[condition - 1]]


if __name__ == "__main__":  # быстрая проверка: python predictor.py weights/ckpt.pt
    import argparse
    import json

    ap = argparse.ArgumentParser(description="Проверка инференса на синтетической картинке")
    ap.add_argument("path", help="ckpt_*.pt или model_*.onnx")
    ap.add_argument("--image", default="", help="реальное фото (иначе серая заглушка)")
    ap.add_argument("--bg-remove", action="store_true")
    args = ap.parse_args()

    if args.path.endswith(".onnx"):
        pred = Predictor.from_onnx(args.path, bg_remove=args.bg_remove)
    else:
        pred = Predictor.from_checkpoint(args.path, bg_remove=args.bg_remove)
    img = Image.open(args.image) if args.image else Image.new("RGB", (512, 512), (128, 128, 128))
    print("backend:", pred.backend, "| version:", pred.cfg.model_version)
    print(json.dumps(pred.predict([img]), ensure_ascii=False, indent=2))
