"""PolyClothes ML service.

Контракт из README: POST /predict (multipart, 1–3 фото одной вещи) -> JSON без
`status`/`disclaimer` (их добавляет backend), GET /healthz.

Запуск:
    cd ml/service
    MODEL_PATH=weights/ckpt_E5b_masked_coral_aux.pt uvicorn app:app --port 8000
"""

from __future__ import annotations

import os
import time
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

try:
    from model import decode_image
    from predictor import Predictor
except ImportError:                      # запуск как пакет из корня репозитория
    from .model import decode_image
    from .predictor import Predictor

MAX_IMAGES = int(os.getenv("MAX_IMAGES", "3"))
MAX_BYTES = int(float(os.getenv("MAX_IMAGE_MB", "15")) * 1024 * 1024)
ALLOWED_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff")
ALLOWED_TYPES = {"image/jpeg", "image/png", "image/webp", "image/bmp", "image/tiff"}


class Prediction(BaseModel):
    """Ровно поля из JSON Schema в README, без status и disclaimer."""

    condition: int = Field(ge=1, le=5, description="1 — худшее, 5 — лучшее")
    stains: Literal["none", "minor", "major"]
    holes: Literal["none", "minor", "major"]
    confidence: float = Field(ge=0.0, le=1.0)
    model_version: str


class Health(BaseModel):
    status: Literal["ok"]
    model_version: str
    backend: Literal["onnx", "torch"]


def build_predictor() -> Predictor:
    """Собирает предиктор из переменных окружения. Падает на старте, если нечего грузить."""
    onnx_path = os.getenv("MODEL_ONNX", "").strip()
    ckpt_path = os.getenv("MODEL_PATH", "").strip()

    overrides: dict = {
        "readout": os.getenv("READOUT", "argmax"),
        "alpha": float(os.getenv("PRIOR_ALPHA", "0.0")),
        "offset": float(os.getenv("READOUT_OFFSET", "0.0")),
        "aggregate": os.getenv("AGGREGATE", "prob"),
        "bg_remove": os.getenv("BG_REMOVE", "0") == "1",
        "temperature": float(os.getenv("MODEL_TEMPERATURE", "1.0")),
        "model_version": os.getenv("MODEL_VERSION", ""),
    }
    prior = os.getenv("CLASS_PRIOR", "").strip()
    if prior:
        overrides["prior"] = [float(x) for x in prior.split(",")]

    if onnx_path:
        overrides.update(
            num_classes=int(os.getenv("MODEL_NUM_CLASSES", "5")),
            loss=os.getenv("MODEL_LOSS", "coral"),
            img_size=int(os.getenv("MODEL_IMG_SIZE", "224")),
        )
        if not overrides["model_version"]:
            overrides["model_version"] = os.path.splitext(os.path.basename(onnx_path))[0]
        return Predictor.from_onnx(onnx_path, **overrides)

    if ckpt_path:
        overrides["model_version"] = overrides["model_version"] or None
        return Predictor.from_checkpoint(ckpt_path, **overrides)

    raise RuntimeError(
        "не задан путь к модели: выставь MODEL_PATH=.../ckpt_*.pt или MODEL_ONNX=.../model_*.onnx"
    )


def _check_upload(f: UploadFile) -> None:
    name = (f.filename or "").lower()
    ctype = (f.content_type or "").lower()
    ok_type = ctype in ALLOWED_TYPES or name.endswith(ALLOWED_SUFFIXES)
    if not ok_type:
        raise HTTPException(status_code=415, detail=f"не изображение: {f.filename or '?'}")


def create_app(predictor_factory=build_predictor) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        t0 = time.perf_counter()
        app.state.predictor = predictor_factory()
        app.state.load_ms = round((time.perf_counter() - t0) * 1000, 1)
        yield
        app.state.predictor = None

    app = FastAPI(
        title="PolyClothes ML service",
        description="Классификатор состояния подержанной одежды: condition 1–5, stains, holes.",
        version="1.0.0",
        lifespan=lifespan,
    )

    @app.get("/healthz", response_model=Health)
    def healthz():
        pred = getattr(app.state, "predictor", None)
        if pred is None:
            return JSONResponse(status_code=503, content={"status": "loading"})
        return {"status": "ok", "model_version": pred.cfg.model_version, "backend": pred.backend}

    @app.post("/predict", response_model=Prediction)
    async def predict(images: list[UploadFile] = File(..., description="1–3 фото одной вещи")):
        pred: Predictor | None = getattr(app.state, "predictor", None)
        if pred is None:
            raise HTTPException(status_code=503, detail="модель ещё загружается")

        if not 1 <= len(images) <= MAX_IMAGES:
            raise HTTPException(status_code=400, detail=f"нужно от 1 до {MAX_IMAGES} фото")

        decoded = []
        for f in images:
            _check_upload(f)
            data = await f.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                raise HTTPException(status_code=413, detail=f"файл больше {MAX_BYTES // (1024*1024)} МБ")
            if not data:
                raise HTTPException(status_code=400, detail="пустой файл")
            try:
                decoded.append(decode_image(data))
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        try:
            out = await run_in_threadpool(pred.predict, decoded)
        except Exception as exc:                      # noqa: BLE001
            raise HTTPException(status_code=500, detail=f"ошибка инференса: {exc}") from exc

        out.pop("_ms", None)
        return out

    return app


app = create_app()
