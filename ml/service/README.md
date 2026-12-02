# ML-сервис (FastAPI)

Классификатор состояния подержанной одежды. По 1–3 фото одной вещи отдаёт JSON
ровно по контракту из корневого `README.md`:

```json
{"condition": 4, "stains": "minor", "holes": "none",
 "confidence": 0.71, "model_version": "E5b_masked_coral_aux"}
```

`status` и `disclaimer` добавляет backend — сервис их не возвращает.

## Быстрый старт

Нужны веса из Colab (`ckpt_*.pt` или `model_*.onnx`) в `ml/service/weights/`.

```bash
cd ml/service
python -m venv .venv && source .venv/bin/activate

# вариант A: чекпоинт напрямую (нужен torch, ~2 ГБ)
pip install -r requirements-torch.txt
MODEL_PATH=weights/ckpt_E5b_masked_coral_aux_ema.pt \
  MODEL_TEMPERATURE=1.6 uvicorn app:app --port 8000

# вариант B: ONNX (быстрее на CPU, без torch) — рекомендую
pip install -r requirements.txt
MODEL_ONNX=weights/model_E5b_masked_coral_aux.onnx \
  MODEL_VERSION=E5b_masked_coral_aux MODEL_TEMPERATURE=1.6 \
  uvicorn app:app --port 8000
```

Настройки для этой модели замерены (`weights/readout_E5b_masked_coral_aux.json`):
`READOUT=argmax`, `PRIOR_ALPHA=0`, `AGGREGATE=prob`, `MODEL_TEMPERATURE=1.6`.
Менять их без нового замера смысла нет — `argmax` и нулевой приор выиграли на val.

Проверка:

```bash
curl localhost:8000/healthz
curl -F images=@photo1.jpg -F images=@photo2.jpg localhost:8000/predict
```

Если `BG_REMOVE=1`, перед инференсом вызывается `rembg` — обучение шло на фото
**с удалённым фоном**, поэтому для телефонных снимков это заметно помогает
(плюс ~0.5–1 с на CPU). Зависимость ставится отдельно: `pip install "rembg[cpu]"`.

## Переменные окружения

| Переменная | По умолчанию | Смысл |
|---|---|---|
| `MODEL_PATH` | — | путь к `ckpt_*.pt` (конфиг берётся из чекпоинта) |
| `MODEL_ONNX` | — | путь к `model_*.onnx`; приоритетнее `MODEL_PATH` |
| `MODEL_VERSION` | имя файла | попадает в ответ и `/healthz` |
| `BG_REMOVE` | `1` | `1` — вырезать фон через `rembg` (рекомендовано для телефонных фото) |
| `READOUT` | `argmax` | `argmax` или `expect` (мат. ожидание по CORAL) |
| `PRIOR_ALPHA` | `0.0` | коррекция перекоса классов: `p / prior**alpha` |
| `CLASS_PRIOR` | — | приор классов через запятую, 5 чисел |
| `READOUT_OFFSET` | `0.0` | сдвиг для `READOUT=expect` |
| `AGGREGATE` | `prob` | `prob` — средние вероятности, `vote` — голосование фото |
| `MODEL_TEMPERATURE` | `1.0` | температура только для `confidence` (решение не меняет); для этой модели замерено `1.6` |
| `MAX_IMAGES` | `3` | максимум фото в запросе |
| `MAX_IMAGE_MB` | `15` | лимит размера одного файла |

Значения `READOUT`/`PRIOR_ALPHA`/`READOUT_OFFSET` берутся из `readout_<run>.json`,
который печатает ячейка замера `ml/colab/eval_readout_cell.py` (строка
«ДЛЯ СЕРВИСА» в конце вывода).

## Ответы и ошибки

| Код | Когда |
|---|---|
| 200 | всё ок |
| 400 | 0 или >`MAX_IMAGES` фото, пустой/битый файл |
| 413 | файл больше `MAX_IMAGE_MB` |
| 415 | не изображение |
| 422 | не передан `images` |
| 500 | ошибка инференса |
| 503 | модель ещё загружается |

## Тесты

```bash
pip install -r requirements-dev.txt -r requirements-torch.txt
cd ml/service && pytest -q
```

Покрыто: схема ответа и все коды ошибок, 1/2/3 фото, препроцессинг (RGBA,
портрет, нормализация), CORAL-вероятности, агрегация по фото, загрузка реального
чекпоинта и совпадение ONNX с PyTorch.

## Docker

```bash
docker build -t polyclothes-ml ml/service
docker run --rm -p 8000:8000 \
  -v "$PWD/ml/service/weights:/models:ro" \
  -e MODEL_ONNX=/models/model_E5b_masked_coral_aux.onnx \
  -e MODEL_VERSION=E5b_masked_coral_aux \
  polyclothes-ml
```

Образ ставит только `onnxruntime`, поэтому ~300 МБ. Веса монтируются, а не
запекаются (в README они описаны как артефакт GitHub Release).

## Замер на тесте

`E5b_masked_coral_aux`, EMA-веса, вероятности фото усреднены по вещи, `argmax`
(test, 1 904 вещи без замаскированных меток):

| Метрика | Значение | Baseline «всегда 3» |
|---|--:|--:|
| accuracy | 0.395 | 0.334 |
| QWK | 0.298 | 0 |
| adjacent | 0.686 | 0.693 |
| MAE | 0.975 | 0.973 |
| macro-F1 | 0.311 | 0.100 |
| stains acc / macro-F1 | 0.682 / 0.448 | — |
| holes acc / macro-F1 | 0.892 / 0.377 | — |

Latency на CPU (ONNX, 1 фото, без `BG_REMOVE`): ~110 мс инференс, ~130 мс через
HTTP; с `BG_REMOVE=1` — ~520 мс.

## Ограничения

- `condition` — самая слабая голова: QWK 0.298, accuracy 0.395 против 0.334 у
  константы, а adjacent и MAE **на уровне** константы «всегда 3». Модель
  сваливается к средним классам: recall по классам `[0.13, 0.19, 0.47, 0.15, 0.53]`.
- `stains` и `holes` заметно надёжнее (`holes` угадывает класс в 89 % случаев) —
  на них и стоит опираться в продукте.
- Модель не видит запах, катышки и износ ткани — только то, что видно на фото.
  Именно поэтому в датасете 10.9 % меток `condition` противоречат видимым дефектам.
- Датасет снят на столе в сортировочном центре, фон уже удалён; телефонные фото
  отличаются (доменный разрыв). `BG_REMOVE=1` частично его закрывает.
- `confidence` откалиброван температурой по NLL, но это не вероятность
  «правильного ответа»; порог `LOW_CONFIDENCE` (0.4) применяет backend.
