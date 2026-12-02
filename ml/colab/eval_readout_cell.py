# ============================================================================
#  ЯЧЕЙКА ЗАМЕРА: EMA-веса + перебор способа чтения выхода
#  Вставить в новую ячейку в ТОЙ ЖЕ сессии Colab, после обучения.
#  Ничего перезапускать и перезаливать не нужно. Обучать не будет.
#  Время: ~2-4 минуты (только forward по val/test).
# ============================================================================
import json
from pathlib import Path

import numpy as np
import pandas as pd
import torch
from sklearn.metrics import (accuracy_score, cohen_kappa_score, confusion_matrix,
                             f1_score, recall_score)

for _need in ("GarmentNet", "coral_probs", "make_transforms", "get_cache",
              "load_raw", "build_targets", "get_folds", "assign_folds",
              "GarmentDataset", "make_loader", "Config", "get_device"):
    if _need not in globals():
        raise SystemExit(f"в сессии нет {_need} — сначала прогони ячейки ноутбука (Run all)")

RUN_NAME = "E5b_masked_coral_aux"
OUT_DIR = "/content/drive/MyDrive/polyclothes"
EXPORT_ONNX = True          # перезаписать model_<run>.onnx весами EMA
DEVICE = get_device()

# ---------------------------------------------------------------- чекпоинт ---
CKPT = Path(OUT_DIR) / f"ckpt_{RUN_NAME}.pt"
if not CKPT.exists():
    raise SystemExit(f"нет чекпоинта {CKPT}")

ck = torch.load(CKPT, map_location=DEVICE, weights_only=False)
_known = {f.name for f in fields(Config)}
rcfg = Config(**{k: v for k, v in ck["config"].items() if k in _known})
K = rcfg.num_classes
print(f"чекпоинт: {CKPT.name} | epoch={ck.get('epoch')} | stage={ck.get('stage')} "
      f"| best_qwk={ck.get('best', {}).get('qwk')} | K={K} | loss={rcfg.loss}")
print("EMA в чекпоинте:", ck.get("ema") is not None)


def weights_of(which):
    if which == "ema" and ck.get("ema"):
        return ck["ema"]
    return ck["model"]


def build_model(which):
    m = GarmentNet(rcfg.num_classes, rcfg.loss).to(DEVICE)
    m.load_state_dict(weights_of(which), strict=False)
    m.eval()
    return m


# ------------------------------------------------------------------ данные ---
ds, rraw = load_raw(rcfg)
rdf = assign_folds(build_targets(rraw, rcfg), get_folds(rraw, rcfg))
dtr = rdf[rdf.fold == "train"]
dva = rdf[rdf.fold == "val"].reset_index(drop=True)
dte = rdf[rdf.fold == "test"].reset_index(drop=True)
print(f"строки: val={len(dva)} test={len(dte)}")

kept_tr = dtr.cond_w > 0
prior = np.bincount(dtr.cond[kept_tr].to_numpy(), minlength=K).astype(np.float64)
prior = prior / prior.sum()
print("приор классов train (kept):", np.round(prior, 3).tolist())

_images = _DATA["images"]
_, tfm_ev = make_transforms(rcfg.img_size)
_cdir = Path("/content/polyclothes_cache") if Path("/content").exists() else Path(OUT_DIR) / "cache"
_cdir.mkdir(parents=True, exist_ok=True)
_stem = f"{rcfg.seed}_{int(round(rcfg.fast_fraction * 1000))}_{rcfg.img_size}"
cva = get_cache(dva, _images, _cdir / f"val_{_stem}.npy", rcfg.img_size)
cte = get_cache(dte, _images, _cdir / f"test_{_stem}.npy", rcfg.img_size)
dl_va = make_loader(GarmentDataset(_images, dva, tfm_ev, cva), rcfg, False)
dl_te = make_loader(GarmentDataset(_images, dte, tfm_ev, cte), rcfg, False)


# ------------------------------------------------------------ вероятности ---
@torch.no_grad()
def collect(model, dl):
    P, ST, HO, Y, W, TST, THO = [], [], [], [], [], [], []
    for x, y, st, ho, w in dl:
        with torch.autocast("cuda", dtype=torch.float16, enabled=DEVICE.type == "cuda"):
            lc, ls, lh = model(x.to(DEVICE, non_blocking=True))
        P.append(coral_probs(lc.float()).cpu().numpy() if rcfg.loss == "coral"
                 else torch.softmax(lc.float(), 1).cpu().numpy())
        ST.append(ls.float().softmax(1).cpu().numpy())
        HO.append(lh.float().softmax(1).cpu().numpy())
        Y.append(y.numpy()); W.append(w.numpy())
        TST.append(st.numpy()); THO.append(ho.numpy())
    cat = lambda xs: np.concatenate(xs)
    return dict(p=cat(P), st=cat(ST), ho=cat(HO), y=cat(Y), w=cat(W),
                st_true=cat(TST), ho_true=cat(THO))


def score(y, pred):
    y, pred = np.asarray(y), np.asarray(pred)
    return dict(acc=float(accuracy_score(y, pred)),
                macro_f1=float(f1_score(y, pred, average="macro", zero_division=0)),
                qwk=float(cohen_kappa_score(y, pred, weights="quadratic")),
                adjacent=float((np.abs(y - pred) <= 1).mean()),
                mae=float(np.abs(y - pred).mean()), n=int(len(y)))


def fmt(m, keys=("acc", "macro_f1", "qwk", "adjacent", "mae")):
    return "  ".join(f"{k}={m[k]:.4f}" for k in keys)


print("\nсчитаю вероятности: raw и EMA ...")
data = {}
for which in ("raw", "ema"):
    m = build_model(which)
    data[which] = dict(va=collect(m, dl_va), te=collect(m, dl_te))

report = {"run": RUN_NAME, "num_classes": K, "weights": {}}
for which in ("raw", "ema"):
    d = data[which]
    mv = score(d["va"]["y"], d["va"]["p"].argmax(1))
    mt = score(d["te"]["y"], d["te"]["p"].argmax(1))
    report["weights"][which] = {"val": mv, "test": mt}
    print(f"\n[{which:3s}] argmax, поштучно")
    print("  val :", fmt(mv))
    print("  test:", fmt(mt))

# вспомогательные головы (по EMA)
ema_va, ema_te = data["ema"]["va"], data["ema"]["te"]
aux = {}
for split, d in (("val", ema_va), ("test", ema_te)):
    for name, probs, true in (("stains", d["st"], d["st_true"]), ("holes", d["ho"], d["ho_true"])):
        msk = true >= 0
        if msk.sum():
            pr = probs[msk].argmax(1)
            aux[f"{split}_{name}_acc"] = float(accuracy_score(true[msk], pr))
            aux[f"{split}_{name}_macro_f1"] = float(f1_score(true[msk], pr, average="macro", zero_division=0))
            aux[f"{split}_{name}_n"] = int(msk.sum())
report["aux"] = aux
print("\nвспомогательные головы (EMA):")
for k in sorted(aux):
    print(f"  {k} = {aux[k]:.4f}" if isinstance(aux[k], float) else f"  {k} = {aux[k]}")


# --------------------------------------------------------------- чтение ---
def readout(p, mode="argmax", alpha=0.0, offset=0.0):
    q = np.asarray(p, dtype=np.float64)
    if alpha:
        q = q / np.power(prior, alpha)[None, :]
    q = q / q.sum(1, keepdims=True).clip(min=1e-12)
    if mode == "expect":
        e = (q * np.arange(q.shape[1])[None, :]).sum(1) + offset
        return np.clip(np.rint(e), 0, q.shape[1] - 1).astype(int)
    return q.argmax(1)


def group_items(p, items):
    d = pd.DataFrame(p); d["item"] = items
    g = d.groupby("item", sort=True).mean()
    return g.to_numpy(), g.index.to_numpy()


def by_item(y, w, items):
    s = pd.DataFrame({"y": y, "w": w, "item": items})
    g = s.groupby("item", sort=True).first()
    return g.y.to_numpy(), g.w.to_numpy()


variants = []
for level in ("image", "item"):
    for mode in ("argmax", "expect"):
        for alpha in (0.0, 0.25, 0.5, 0.75, 1.0):
            offsets = (0.0,) if mode == "argmax" else (-0.3, -0.2, -0.1, 0.0, 0.1, 0.2, 0.3)
            for off in offsets:
                pv = data["ema"]["va"]["p"]
                pt = data["ema"]["te"]["p"]
                if level == "image":
                    yv, wv = data["ema"]["va"]["y"], data["ema"]["va"]["w"]
                    yt, wt = data["ema"]["te"]["y"], data["ema"]["te"]["w"]
                else:
                    pv, iv = group_items(pv, dva.item_id.to_numpy())
                    pt, it = group_items(pt, dte.item_id.to_numpy())
                    yv, wv = by_item(data["ema"]["va"]["y"], data["ema"]["va"]["w"], dva.item_id.to_numpy())
                    yt, wt = by_item(data["ema"]["te"]["y"], data["ema"]["te"]["w"], dte.item_id.to_numpy())
                pred_v = readout(pv, mode, alpha, off)
                variants.append(dict(level=level, mode=mode, alpha=alpha, offset=off,
                                     val=score(yv, pred_v),
                                     val_kept=score(yv[wv > 0], pred_v[wv > 0]),
                                     test_y=yt, test_pred=readout(pt, mode, alpha, off), test_w=wt))


def rank(v):
    m = v["val_kept"]
    return (m["qwk"], m["adjacent"], -m["mae"])


best = max(variants, key=rank)
print("\nтоп-8 на val (строки, которые мы не маскировали):")
for v in sorted(variants, key=rank, reverse=True)[:8]:
    print(f"  {v['level']:5s} {v['mode']:6s} alpha={v['alpha']:.2f} off={v['offset']:+.1f} | "
          f"{fmt(v['val_kept'])}")
print(f"\nЛУЧШИЙ: level={best['level']} mode={best['mode']} "
      f"alpha={best['alpha']} offset={best['offset']}")

# ------------------------------------------------------- итог + бакеты ---
BUCKET = np.array([0, 0, 1, 2, 3])       # README: 1-2 poor, 3 fair, 4 good, 5 excellent
m_test = score(best["test_y"], best["test_pred"])
m_test_kept = score(best["test_y"][best["test_w"] > 0], best["test_pred"][best["test_w"] > 0])
m_buckets = score(BUCKET[best["test_y"]], BUCKET[best["test_pred"]])
const = np.full(len(best["test_y"]), K // 2)

print("\n--- лучший вариант ---")
print("val  (все)   :", fmt(best["val"]))
print("val  (kept)  :", fmt(best["val_kept"]))
print("test (все)   :", fmt(m_test))
print("test (kept)  :", fmt(m_test_kept))
print("test (бакеты):", fmt(m_buckets))
print("baseline все-3:", fmt(score(best["test_y"], const)))

cm = confusion_matrix(best["test_y"], best["test_pred"], labels=list(range(K)))
print("\nconfusion test (строки — истина, столбцы — предсказание):")
print(pd.DataFrame(cm, index=[f"t{i+1}" for i in range(K)],
                   columns=[f"p{i+1}" for i in range(K)]).to_string())
rec = recall_score(best["test_y"], best["test_pred"], labels=list(range(K)), average=None, zero_division=0)
print("per-class recall:", np.round(rec, 3).tolist())

T_opt = fit_temperature(torch.tensor(ema_va["p"]), ema_va["y"])
print("temperature (для confidence):", T_opt)

# ------------------------------------------- артефакты: ckpt EMA + ONNX ---
ema_ckpt = Path(OUT_DIR) / f"ckpt_{RUN_NAME}_ema.pt"
torch.save({"model": ck["ema"], "ema": None, "config": ck["config"],
            "best": ck.get("best"), "stage": ck.get("stage"), "epoch": ck.get("epoch")},
           ema_ckpt)
print("\nсохранён чекпоинт с EMA как основными весами:", ema_ckpt)
if EXPORT_ONNX:
    export_onnx(build_model("ema"), rcfg, OUT_DIR, DEVICE)

report.update({
    "recommended": {k: best[k] for k in ("level", "mode", "alpha", "offset")},
    "prior": prior.tolist(), "temperature": T_opt,
    "val_all": best["val"], "val_kept": best["val_kept"],
    "test_all": m_test, "test_kept": m_test_kept, "test_buckets": m_buckets,
    "baseline_test_always3": score(best["test_y"], const),
    "confusion_test": cm.tolist(), "per_class_recall_test": rec.tolist(),
    "top_val": [{k: v[k] for k in ("level", "mode", "alpha", "offset")} | {"val_kept": v["val_kept"]}
                for v in sorted(variants, key=rank, reverse=True)[:8]],
    "n_images": {"val": len(dva), "test": len(dte)},
})
out_json = Path(OUT_DIR) / f"readout_{RUN_NAME}.json"
out_json.write_text(json.dumps(report, indent=2, ensure_ascii=False))
print("сохранено:", out_json)
print(f"\nДЛЯ СЕРВИСА: READOUT={best['mode']} PRIOR_ALPHA={best['alpha']} "
      f"LEVEL={best['level']} OFFSET={best['offset']}")
