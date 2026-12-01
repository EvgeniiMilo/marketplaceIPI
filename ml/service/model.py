"""Препроцессинг и постобработка — ровно как при обучении (ml/colab/polyclothes_train.py).

Здесь нет зависимостей от torch/timm: файл нужен и ONNX-бэкенду, и тестам.
"""

from __future__ import annotations

import io
from typing import Iterable, Sequence

import numpy as np
from PIL import Image, ImageOps

IMAGENET_MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32)
IMAGENET_STD = np.array([0.229, 0.224, 0.225], dtype=np.float32)

DEFECT = {0: "none", 1: "minor", 2: "major"}
BUCKET = {0: 0, 1: 0, 2: 1, 3: 2, 4: 3}   # README: 1-2 poor, 3 fair, 4 good, 5 excellent
BUCKET_NAMES = ["poor", "fair", "good", "excellent"]

_BILINEAR = getattr(Image, "Resampling", Image).BILINEAR


def to_rgb(img: Image.Image) -> Image.Image:
    """RGBA -> композит на белом. Датасет приходит с удалённым фоном (alpha)."""
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        img = img.convert("RGBA")
        bg = Image.new("RGB", img.size, (255, 255, 255))
        bg.paste(img, mask=img.split()[-1])
        return bg
    return img.convert("RGB")


def resize_shorter_then_center_crop(img: Image.Image, size: int, scale: float = 1.14) -> Image.Image:
    """Эквивалент T.Resize(int(size*1.14)) + T.CenterCrop(size) из обучения."""
    target = int(size * scale)
    w, h = img.size
    short, long_ = (w, h) if w <= h else (h, w)
    if short == 0:
        raise ValueError("пустое изображение")
    if short != target:
        factor = target / short
        new_w = target if w <= h else int(target * long_ / short)
        new_h = int(target * long_ / short) if w <= h else target
        img = img.resize((max(new_w, 1), max(new_h, 1)), _BILINEAR)
    w, h = img.size
    left, top = (w - size) // 2, (h - size) // 2
    return img.crop((left, top, left + size, top + size))


def preprocess(img: Image.Image, size: int = 224) -> np.ndarray:
    """PIL -> float32 CHW [3,size,size], ImageNet-нормализация."""
    img = ImageOps.exif_transpose(img)          # телефонные фото: поворот из EXIF
    img = to_rgb(img)
    img = resize_shorter_then_center_crop(img, size)
    x = np.asarray(img, dtype=np.float32) / 255.0
    x = (x - IMAGENET_MEAN) / IMAGENET_STD
    return np.transpose(x, (2, 0, 1))


def batch(images: Iterable[Image.Image], size: int = 224) -> np.ndarray:
    return np.stack([preprocess(im, size) for im in images]).astype(np.float32)


def coral_probs(logits: np.ndarray, temperature: float = 1.0) -> np.ndarray:
    """(N, K-1) логиты CORAL -> (N, K) вероятности. Копия coral_probs из обучения."""
    z = np.asarray(logits, dtype=np.float64) / max(temperature, 1e-6)
    p = 1.0 / (1.0 + np.exp(-z))
    ones = np.ones((p.shape[0], 1))
    zeros = np.zeros((p.shape[0], 1))
    cum = np.concatenate([ones, p, zeros], axis=1)
    probs = np.clip(cum[:, :-1] - cum[:, 1:], 0.0, None)
    return probs / np.clip(probs.sum(axis=1, keepdims=True), 1e-12, None)


def softmax(logits: np.ndarray, temperature: float = 1.0) -> np.ndarray:
    z = np.asarray(logits, dtype=np.float64) / max(temperature, 1e-6)
    z = z - z.max(axis=1, keepdims=True)
    e = np.exp(z)
    return e / np.clip(e.sum(axis=1, keepdims=True), 1e-12, None)


def to_probs(logits: np.ndarray, loss: str = "coral", temperature: float = 1.0) -> np.ndarray:
    return coral_probs(logits, temperature) if loss == "coral" else softmax(logits, temperature)


def apply_readout(
    probs: np.ndarray,
    mode: str = "argmax",
    prior: Sequence[float] | None = None,
    alpha: float = 0.0,
    offset: float = 0.0,
) -> tuple[np.ndarray, np.ndarray]:
    """(N,K) вероятности -> целые метки 0..K-1 и скорректированные вероятности."""
    q = np.asarray(probs, dtype=np.float64)
    if alpha and prior is not None:
        q = q / np.power(np.asarray(prior, dtype=np.float64), alpha)[None, :]
        q = q / np.clip(q.sum(axis=1, keepdims=True), 1e-12, None)
    if mode == "expect":
        e = (q * np.arange(q.shape[1])[None, :]).sum(axis=1) + offset
        return np.clip(np.rint(e), 0, q.shape[1] - 1).astype(int), q
    return q.argmax(axis=1), q


def decode_image(data: bytes) -> Image.Image:
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except Exception as exc:                    # noqa: BLE001 - наружу отдаём понятный текст
        raise ValueError(f"не удалось прочитать изображение: {exc}") from exc
    if img.width < 16 or img.height < 16:
        raise ValueError("слишком маленькое изображение")
    return img
