"""Замер модели на реальных фото с телефона (доменный разрыв).

Кладёшь фото в папку и рядом `labels.csv`:

    file,condition,stains,holes,item
    001.jpg,4,none,none,1
    002.jpg,4,none,none,1
    003.jpg,2,minor,major,2

`condition` обязателен (1–5). `stains`/`holes` — `none|minor|major`, можно не
заполнять. `item` — номер вещи: если несколько фото одной вещи, вероятности
усредняются (как в сервисе); без колонки каждое фото считается отдельно.

Запуск (из `ml/service`, где лежат веса):

    python ../eval_photos.py --photos ~/photos --init-labels   # создать шаблон CSV
    python ../eval_photos.py --photos ~/photos --labels ~/photos/labels.csv \
        --onnx weights/model_E5b_masked_coral_aux.onnx --temperature 1.6

Без разметки (только посмотреть предсказания):

    python ../eval_photos.py --photos ~/photos --no-labels \
        --onnx weights/model_E5b_masked_coral_aux.onnx --temperature 1.6

Считает те же метрики, что обучение: accuracy, adjacent, MAE, QWK, macro-F1,
матрицу ошибок и baseline «всегда класс 3».
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from collections import defaultdict
from pathlib import Path

import numpy as np
from PIL import Image

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "service"))

from model import DEFECT, apply_readout, coral_probs, softmax  # noqa: E402
from predictor import Predictor  # noqa: E402

DEFECTS = {"none": 0, "minor": 1, "major": 2}
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}


def read_labels(path: Path) -> list[dict]:
    with path.open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    if not rows:
        raise SystemExit(f"пустой файл разметки: {path}")
    out = []
    for i, row in enumerate(rows, 2):
        name = (row.get("file") or row.get("filename") or "").strip()
        if not name:
            raise SystemExit(f"{path}:{i}: нет колонки file")
        cond = (row.get("condition") or "").strip()
        if not cond:
            raise SystemExit(f"{path}:{i}: нет condition")
        cond = int(cond)
        if not 1 <= cond <= 5:
            raise SystemExit(f"{path}:{i}: condition={cond}, нужно 1–5")
        rec = {"file": name, "condition": cond,
               "stains": DEFECTS.get((row.get("stains") or "").strip().lower()),
               "holes": DEFECTS.get((row.get("holes") or "").strip().lower()),
               "item": (row.get("item") or "").strip() or name}
        out.append(rec)
    return out


def score(y: np.ndarray, pred: np.ndarray) -> dict:
    from sklearn.metrics import (accuracy_score, cohen_kappa_score, f1_score,
                                 recall_score)

    y, pred = np.asarray(y), np.asarray(pred)
    return {
        "n": int(len(y)),
        "acc": float(accuracy_score(y, pred)),
        "macro_f1": float(f1_score(y, pred, average="macro", zero_division=0)),
        "qwk": float(cohen_kappa_score(y, pred, weights="quadratic")),
        "adjacent": float((np.abs(y - pred) <= 1).mean()),
        "mae": float(np.abs(y - pred).mean()),
        "per_class_recall": [float(v) for v in
                             recall_score(y, pred, labels=list(range(5)),
                                          average=None, zero_division=0)],
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--photos", required=True, help="папка с фото")
    ap.add_argument("--labels", default="", help="CSV с разметкой (по умолчанию <photos>/labels.csv)")
    ap.add_argument("--no-labels", action="store_true",
                    help="прогнать фото без разметки: только таблица предсказаний, без метрик")
    ap.add_argument("--init-labels", action="store_true",
                    help="создать пустой labels.csv по файлам в папке и выйти")
    ap.add_argument("--force", action="store_true", help="перезаписать labels.csv")
    ap.add_argument("--ckpt", default="", help="ckpt_*.pt (веса EMA подхватятся сами)")
    ap.add_argument("--onnx", default="", help="model_*.onnx (приоритетнее --ckpt)")
    ap.add_argument("--bg-remove", action="store_true", help="вырезать фон через rembg")
    ap.add_argument("--readout", default="argmax", choices=("argmax", "expect"))
    ap.add_argument("--prior-alpha", type=float, default=0.0)
    ap.add_argument("--class-prior", default="", help="5 чисел через запятую")
    ap.add_argument("--offset", type=float, default=0.0)
    ap.add_argument("--temperature", type=float, default=1.0)
    ap.add_argument("--model-version", default="", help="model_version для ответа (по умолчанию — из имени файла)")
    ap.add_argument("--out", default="", help="куда сохранить CSV предсказаний")
    args = ap.parse_args()

    photos = Path(args.photos).expanduser()
    if not photos.is_dir():
        raise SystemExit(f"нет папки {photos}")
    labels_path = Path(args.labels).expanduser() if args.labels else photos / "labels.csv"

    if args.init_labels:
        files = sorted(p.name for p in photos.iterdir()
                       if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES)
        if not files:
            raise SystemExit(f"в {photos} нет картинок")
        if labels_path.exists() and not args.force:
            raise SystemExit(f"{labels_path} уже есть — добавь --force, чтобы перезаписать")
        with labels_path.open("w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["file", "condition", "stains", "holes", "item"])
            for name in files:
                w.writerow([name, "", "", "", ""])
        print(f"создан {labels_path} ({len(files)} фото)")
        print("заполни condition (1–5); stains/holes — none|minor|major, можно оставить пустыми.")
        print("если на вещь несколько фото — впиши один и тот же номер в item.")
        return 0

    if not args.ckpt and not args.onnx:
        raise SystemExit("нужен --ckpt или --onnx")

    predict_only = args.no_labels
    if not predict_only and not labels_path.exists():
        if args.labels:
            raise SystemExit(f"нет файла разметки {labels_path}")
        predict_only = True
        print(f"нет {labels_path} — работаю без разметки (только предсказания)")

    if predict_only:
        files = sorted(p.name for p in photos.iterdir()
                       if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES)
        if not files:
            raise SystemExit(f"в {photos} нет картинок")
        rows = [{"file": n, "condition": None, "stains": None, "holes": None,
                 "item": n} for n in files]
    else:
        rows = read_labels(labels_path)

    missing = [r["file"] for r in rows if not (photos / r["file"]).is_file()]
    if missing:
        raise SystemExit(f"нет файлов: {', '.join(missing[:5])}"
                         + (f" и ещё {len(missing) - 5}" if len(missing) > 5 else ""))

    overrides = dict(readout=args.readout, alpha=args.prior_alpha, offset=args.offset,
                     temperature=args.temperature, bg_remove=args.bg_remove)
    if args.class_prior:
        overrides["prior"] = [float(x) for x in args.class_prior.split(",")]
    if args.model_version:
        overrides["model_version"] = args.model_version
    if args.onnx:
        pred = Predictor.from_onnx(args.onnx, **overrides)
    else:
        pred = Predictor.from_checkpoint(args.ckpt, **overrides)
    print(f"бэкенд: {pred.backend} | версия: {pred.cfg.model_version} | "
          f"bg_remove={args.bg_remove} | readout={args.readout}")

    per_image, by_item = [], defaultdict(list)
    for i, r in enumerate(rows, 1):
        img = Image.open(photos / r["file"])
        t0 = time.perf_counter()
        out = pred.predict_proba([img])
        ms = (time.perf_counter() - t0) * 1000
        k = int(out["cond_index"][0])
        per_image.append({**r, "pred": k,
                          "conf": float(out["cond_conf"][k]), "ms": ms,
                          "stains_prob": out["stains"], "holes_prob": out["holes"]})
        by_item[r["item"]].append((r, out))
        if i % 10 == 0 or i == len(rows):
            print(f"\r  обработано {i}/{len(rows)}", end="", flush=True)
    print()

    if predict_only:
        print(f"\n{'файл':<34s} {'cond':>4s} {'conf':>6s} {'stains':<7s} {'holes':<7s} {'ms':>7s}")
        for r in per_image:
            name = r["file"] if len(r["file"]) <= 33 else r["file"][:30] + "..."
            print(f"{name:<34s} {r['pred'] + 1:>4d} {r['conf']:>6.3f} "
                  f"{DEFECT[int(np.argmax(r['stains_prob']))]:<7s} "
                  f"{DEFECT[int(np.argmax(r['holes_prob']))]:<7s} {r['ms']:>7.0f}")
        dist = np.bincount([r["pred"] for r in per_image], minlength=5)
        print("\nраспределение предсказаний:", {k + 1: int(v) for k, v in enumerate(dist) if v})
        print(f"средняя уверенность: {np.mean([r['conf'] for r in per_image]):.3f} | "
              f"среднее время: {np.mean([r['ms'] for r in per_image]):.0f} мс/фото")
        if args.out:
            out_path = Path(args.out).expanduser()
            with out_path.open("w", newline="", encoding="utf-8") as fh:
                w = csv.DictWriter(fh, fieldnames=["file", "condition", "stains", "holes",
                                                   "conf", "ms"])
                w.writeheader()
                for r in per_image:
                    w.writerow({"file": r["file"], "condition": r["pred"] + 1,
                                "stains": DEFECT[int(np.argmax(r["stains_prob"]))],
                                "holes": DEFECT[int(np.argmax(r["holes_prob"]))],
                                "conf": round(r["conf"], 4), "ms": round(r["ms"], 1)})
            print("предсказания:", out_path)
        return 0

    y_img = np.array([r["condition"] for r in per_image]) - 1
    p_img = np.array([r["pred"] for r in per_image])

    y_item, p_item = [], []
    for _, group in sorted(by_item.items()):
        cond = group[0][0]["condition"]
        probs = np.mean([o["cond"] for _, o in group], axis=0)
        probs = probs / max(probs.sum(), 1e-12)
        k = int(apply_readout(probs[None, :], pred.cfg.readout, pred.cfg.prior,
                              pred.cfg.alpha, pred.cfg.offset)[0][0])
        y_item.append(cond - 1)
        p_item.append(k)
    y_item, p_item = np.array(y_item), np.array(p_item)

    const = np.full(len(y_img), 2)
    report = {
        "weights": args.onnx or args.ckpt,
        "model_version": pred.cfg.model_version,
        "bg_remove": args.bg_remove,
        "readout": {"mode": args.readout, "alpha": args.prior_alpha,
                    "offset": args.offset, "temperature": args.temperature},
        "per_image": score(y_img, p_img),
        "per_item": score(y_item, p_item),
        "baseline_always3_per_image": score(y_img, const),
    }

    aux = {}
    for name in ("stains", "holes"):
        sub = [r for r in per_image if r[name] is not None]
        if sub:
            true = np.array([r[name] for r in sub])
            pr = np.stack([r[f"{name}_prob"] for r in sub]).argmax(1)
            from sklearn.metrics import accuracy_score, f1_score
            aux[name] = {"n": len(sub),
                         "acc": float(accuracy_score(true, pr)),
                         "macro_f1": float(f1_score(true, pr, average="macro",
                                                    zero_division=0))}
    report["aux"] = aux

    fmt = lambda m: (f"n={m['n']} acc={m['acc']:.4f} macro_f1={m['macro_f1']:.4f} "
                     f"qwk={m['qwk']:.4f} adjacent={m['adjacent']:.4f} mae={m['mae']:.4f}")

    print("\n--- condition ---")
    print("по фото :", fmt(report["per_image"]))
    print("по вещам:", fmt(report["per_item"]))
    print("baseline всегда 3:", fmt(report["baseline_always3_per_image"]))
    for name, m in aux.items():
        print(f"{name:7s}: n={m['n']} acc={m['acc']:.4f} macro_f1={m['macro_f1']:.4f}")

    from sklearn.metrics import confusion_matrix
    cm = confusion_matrix(y_img, p_img, labels=list(range(5)))
    print("\nconfusion (строки — истина, столбцы — предсказание):")
    print("      " + "".join(f"{'p' + str(k + 1):>8}" for k in range(5)))
    for k in range(5):
        print(f"  t{k + 1}  " + "".join(f"{v:>8}" for v in cm[k]))

    if args.out:
        out_path = Path(args.out).expanduser()
        with out_path.open("w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=["file", "item", "condition", "pred", "conf"])
            w.writeheader()
            for r in per_image:
                w.writerow({k: r[k] for k in ("file", "item", "condition", "pred", "conf")})
        print("предсказания:", out_path)
        out_path.with_suffix(".json").write_text(
            json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        print("метрики:", out_path.with_suffix(".json"))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
