# ============================================================================
#  ЯЧЕЙКА: короткий аннил (дообучение) + полный замер readout на val и test
#  Вставить в новую ячейку в ТОЙ ЖЕ сессии Colab, ПОСЛЕ ячейки замера.
#  Самодостаточная: свой цикл обучения, ничего нового из ноутбука не требует.
#  Обучает 4 эпохи от лучших EMA-весов. Время: ~25-30 минут.
# ============================================================================
import json
import time
from pathlib import Path

import numpy as np
import pandas as pd
import torch
import torch.nn.functional as F
from sklearn.metrics import (accuracy_score, cohen_kappa_score, confusion_matrix,
                             f1_score, recall_score)

for _need in ("GarmentNet", "coral_probs", "make_transforms", "get_cache",
              "load_raw", "build_targets", "get_folds", "assign_folds",
              "GarmentDataset", "make_loader", "Config", "get_device",
              "export_onnx", "fit_temperature", "fields", "_DATA"):
    if _need not in globals():
        raise SystemExit(f"в сессии нет {_need} — сначала прогони ноутбук")

RUN_FROM = "E5b_masked_coral_aux"   # от чего дообучаемся (возьмём *_ema.pt)
NEW_RUN = "E5c_anneal"              # имя нового прогона
OUT_DIR = "/content/drive/MyDrive/polyclothes"
EPOCHS = 4
LR_BACKBONE = 4e-5
LR_HEAD = 1.2e-4
WEIGHT_DECAY = 0.05
EMA_DECAY = 0.999
MAX_MINUTES = 30.0
DEVICE = get_device()

# --------------------------------------------------------------- чекпоинт ---
src = Path(OUT_DIR) / f"ckpt_{RUN_FROM}_ema.pt"
if not src.exists():
    src = Path(OUT_DIR) / f"ckpt_{RUN_FROM}.pt"
if not src.exists():
    raise SystemExit(f"нет стартового чекпоинта в {OUT_DIR}")

ck = torch.load(src, map_location=DEVICE, weights_only=False)
_known = {f.name for f in fields(Config)}
cfg = Config(**{k: v for k, v in ck["config"].items() if k in _known})
cfg.run_name = NEW_RUN
cfg.out_dir = OUT_DIR
K = cfg.num_classes
print(f"старт: {src.name} | epoch={ck.get('epoch')} | best_qwk={ck.get('best', {}).get('qwk')} "
      f"| K={K} | loss={cfg.loss}")

# ------------------------------------------------------------------ данные ---
ds, raw = load_raw(cfg)
rdf = assign_folds(build_targets(raw, cfg), get_folds(raw, cfg))
df_tr = rdf[rdf.fold == "train"].reset_index(drop=True)
df_va = rdf[rdf.fold == "val"].reset_index(drop=True)
df_te = rdf[rdf.fold == "test"].reset_index(drop=True)
_images = _DATA["images"]
tfm_tr, tfm_ev = make_transforms(cfg.img_size)
_cdir = Path("/content/polyclothes_cache") if Path("/content").exists() else Path(OUT_DIR) / "cache"
_stem = f"{cfg.seed}_{int(round(cfg.fast_fraction * 1000))}_{cfg.img_size}"
c_tr = get_cache(df_tr, _images, _cdir / f"train_{_stem}.npy", cfg.img_size)
c_va = get_cache(df_va, _images, _cdir / f"val_{_stem}.npy", cfg.img_size)
c_te = get_cache(df_te, _images, _cdir / f"test_{_stem}.npy", cfg.img_size)
dl_tr = make_loader(GarmentDataset(_images, df_tr, tfm_tr, c_tr), cfg, True)
dl_va = make_loader(GarmentDataset(_images, df_va, tfm_ev, c_va), cfg, False)
dl_te = make_loader(GarmentDataset(_images, df_te, tfm_ev, c_te), cfg, False)
print(f"images: train={len(df_tr)} val={len(df_va)} test={len(df_te)} | steps/epoch={len(dl_tr)}")

# --------------------------------------------------------------- утилиты ---
def score(y, pred):
    y, pred = np.asarray(y), np.asarray(pred)
    return dict(acc=float(accuracy_score(y, pred)),
                macro_f1=float(f1_score(y, pred, average="macro", zero_division=0)),
                qwk=float(cohen_kappa_score(y, pred, weights="quadratic")),
                adjacent=float((np.abs(y - pred) <= 1).mean()),
                mae=float(np.abs(y - pred).mean()), n=int(len(y)))


def fmt(m, keys=("acc", "macro_f1", "qwk", "adjacent", "mae")):
    return "  ".join(f"{k}={m[k]:.4f}" for k in keys)


@torch.no_grad()
def probs_of(model, dl):
    model.eval()
    P, Y, W = [], [], []
    for x, y, st, ho, w in dl:
        with torch.autocast("cuda", dtype=torch.float16, enabled=DEVICE.type == "cuda"):
            lc, _, _ = model(x.to(DEVICE, non_blocking=True))
        lc = lc.float()
        P.append(coral_probs(lc).cpu().numpy() if cfg.loss == "coral"
                 else torch.softmax(lc, 1).cpu().numpy())
        Y.append(y.numpy()); W.append(w.numpy())
    return np.concatenate(P), np.concatenate(Y), np.concatenate(W)


def class_weights(y, w, k):
    m = (w > 0) & (y >= 0)
    cnt = np.bincount(y[m], minlength=k).astype(np.float64) if m.any() else np.ones(k)
    cw = 1.0 / np.sqrt(np.maximum(cnt, 1.0))
    return torch.tensor(cw / cw.mean(), dtype=torch.float32)


def coral_loss(logits, y, sw, cw, ls=0.05):
    valid = y >= 0
    if valid.sum() == 0:
        return logits.sum() * 0.0
    ks = torch.arange(logits.size(1), device=logits.device).unsqueeze(0)
    levels = (y.clamp(min=0).unsqueeze(1) > ks).float()
    if ls > 0:
        levels = levels * (1 - ls) + 0.5 * ls
    per = F.binary_cross_entropy_with_logits(logits, levels, reduction="none").mean(1)
    wt = sw * cw[y.clamp(min=0)]
    return (per * wt).sum() / wt.sum().clamp(min=1e-6)


class EMA:
    def __init__(self, model, decay):
        self.decay = decay
        self.shadow = {k: v.detach().clone() for k, v in model.state_dict().items()
                       if v.is_floating_point()}

    @torch.no_grad()
    def update(self, model):
        for k, v in model.state_dict().items():
            if k in self.shadow:
                self.shadow[k].mul_(self.decay).add_(v.detach(), alpha=1 - self.decay)

    def copy_to(self, model):
        model.load_state_dict(self.shadow, strict=False)


# ------------------------------------------------------------------ модель ---
model = GarmentNet(cfg.num_classes, cfg.loss).to(DEVICE)
w0 = ck["ema"] if ck.get("ema") else ck["model"]
model.load_state_dict(w0, strict=False)
model.eval()

pv0, yv0, _ = probs_of(model, dl_va)
base = score(yv0, pv0.argmax(1))
print(f"стартовые веса (val, поштучно): {fmt(base)}")

cw = class_weights(df_tr.cond.to_numpy(), df_tr.cond_w.to_numpy(), K).to(DEVICE)
cw_st = class_weights(df_tr.st.to_numpy(), np.ones(len(df_tr)), 3).to(DEVICE)
cw_ho = class_weights(df_tr.ho.to_numpy(), np.ones(len(df_tr)), 3).to(DEVICE)

params = [
    {"params": model.backbone.parameters(), "lr": LR_BACKBONE},
    {"params": list(model.cond.parameters()) + list(model.stains.parameters())
               + list(model.holes.parameters()), "lr": LR_HEAD},
]
opt = torch.optim.AdamW(params, lr=LR_HEAD, weight_decay=WEIGHT_DECAY)
sched = torch.optim.lr_scheduler.OneCycleLR(
    opt, max_lr=[LR_BACKBONE, LR_HEAD], total_steps=max(1, EPOCHS * len(dl_tr)),
    pct_start=0.15)
ema = EMA(model, EMA_DECAY)
eval_model = GarmentNet(cfg.num_classes, cfg.loss).to(DEVICE)

use_amp = DEVICE.type == "cuda"
try:
    scaler = torch.amp.GradScaler("cuda", enabled=use_amp)
except (AttributeError, TypeError):
    scaler = torch.cuda.amp.GradScaler(enabled=use_amp)

ckpt_path = Path(OUT_DIR) / f"ckpt_{NEW_RUN}.pt"
best = {"qwk": base["qwk"], "epoch": -1, **base}   # сохраняем только если стало лучше
t_start = time.time()

print(f"\n===== ANNEAL: {EPOCHS} эпох, lr_backbone={LR_BACKBONE}, lr_head={LR_HEAD} =====")
for ep in range(EPOCHS):
    model.train()
    tot, nb = 0.0, 0
    t0 = time.time()
    for x, y, st, ho, w in dl_tr:
        x = x.to(DEVICE, non_blocking=True)
        y = y.to(DEVICE); st = st.to(DEVICE); ho = ho.to(DEVICE); w = w.to(DEVICE)
        with torch.autocast("cuda", dtype=torch.float16, enabled=use_amp):
            lc, ls, lh = model(x)
            loss = (coral_loss(lc, y, w, cw) if cfg.loss == "coral"
                    else F.cross_entropy(lc, y, weight=cw, ignore_index=-100,
                                         label_smoothing=0.05))
            loss = loss + 0.4 * F.cross_entropy(ls, st, weight=cw_st, ignore_index=-100,
                                                label_smoothing=0.05)
            loss = loss + 0.4 * F.cross_entropy(lh, ho, weight=cw_ho, ignore_index=-100,
                                                label_smoothing=0.05)
        opt.zero_grad(set_to_none=True)
        scaler.scale(loss).backward()
        scaler.unscale_(opt)
        torch.nn.utils.clip_grad_norm_(model.parameters(), 5.0)
        before = scaler.get_scale()
        scaler.step(opt)
        scaler.update()
        if scaler.get_scale() >= before:
            sched.step()
        ema.update(model)
        tot += loss.item(); nb += 1

    eval_model.load_state_dict(ema.shadow, strict=False)
    pv, yv, _ = probs_of(eval_model, dl_va)
    m = score(yv, pv.argmax(1))
    print(f"ep {ep + 1}/{EPOCHS} loss={tot / max(nb, 1):.4f} | {fmt(m)} | {time.time() - t0:.0f}s")

    if m["qwk"] > best["qwk"] + 0.001:
        best = {"qwk": m["qwk"], "epoch": ep + 1, **m}
        torch.save({"model": model.state_dict(), "ema": ema.shadow, "config": ck["config"],
                    "best": best, "stage": "anneal", "epoch": ep + 1}, ckpt_path)
        print(f"  сохранено (best qwk={m['qwk']:.4f})")

    if time.time() - t_start > MAX_MINUTES * 60:
        print("time guard: останавливаюсь")
        break

if best["epoch"] < 0:
    print(f"\nаннил НЕ улучшил QWK (старт {base['qwk']:.4f}).")
    print(f"остаёмся на {src.name} — ничего не перезаписано.")
else:
    print(f"\nаннил улучшил: {base['qwk']:.4f} -> {best['qwk']:.4f} (эпоха {best['epoch']})")

    # ------------------------------------------------- вероятности финальной модели ---
    ck2 = torch.load(ckpt_path, map_location=DEVICE, weights_only=False)
    model.load_state_dict(ck2["ema"] if ck2.get("ema") else ck2["model"], strict=False)
    model.eval()

    pv, yv, wv = probs_of(model, dl_va)
    pt, yt, wt = probs_of(model, dl_te)
    prior = np.bincount(df_tr.cond.to_numpy()[df_tr.cond_w.to_numpy() > 0],
                        minlength=K).astype(np.float64)
    prior = prior / prior.sum()


    def readout(p, mode="argmax", alpha=0.0, offset=0.0):
        q = np.asarray(p, dtype=np.float64)
        if alpha:
            q = q / np.power(prior, alpha)[None, :]
        q = q / q.sum(1, keepdims=True).clip(min=1e-12)
        if mode == "expect":
            e = (q * np.arange(q.shape[1])[None, :]).sum(1) + offset
            return np.clip(np.rint(e), 0, q.shape[1] - 1).astype(int)
        return q.argmax(1)


    def group(p, items):
        d = pd.DataFrame(p); d["item"] = items
        return d.groupby("item", sort=True).mean().to_numpy()


    def group_yw(y, w, items):
        s = pd.DataFrame({"y": y, "w": w, "item": items})
        g = s.groupby("item", sort=True).first()
        return g.y.to_numpy(), g.w.to_numpy()


    variants = []
    for level in ("image", "item"):
        for mode in ("argmax", "expect"):
            for alpha in (0.0, 0.25, 0.5, 0.75, 1.0):
                offsets = (0.0,) if mode == "argmax" else (-0.3, -0.2, -0.1, 0.0, 0.1, 0.2, 0.3)
                for off in offsets:
                    if level == "image":
                        a, b = pv, pt
                        ay, aw, by, bw = yv, wv, yt, wt
                    else:
                        a, b = group(pv, df_va.item_id.to_numpy()), group(pt, df_te.item_id.to_numpy())
                        ay, aw = group_yw(yv, wv, df_va.item_id.to_numpy())
                        by, bw = group_yw(yt, wt, df_te.item_id.to_numpy())
                    pva = readout(a, mode, alpha, off)
                    variants.append(dict(level=level, mode=mode, alpha=alpha, offset=off,
                                         val_kept=score(ay[aw > 0], pva[aw > 0]),
                                         test_kept=score(by[bw > 0],
                                                         readout(b, mode, alpha, off)[bw > 0])))


    def rank(v):
        m = v["val_kept"]
        return (m["qwk"], m["adjacent"], -m["mae"])


    print("\nтоп-10 по val (kept) — с метриками на test (kept):")
    print(f"  {'level':5s} {'mode':6s} {'alpha':>5s} {'off':>5s} | {'val_kept':<60s} | test_kept")
    for v in sorted(variants, key=rank, reverse=True)[:10]:
        print(f"  {v['level']:5s} {v['mode']:6s} {v['alpha']:5.2f} {v['offset']:+5.1f} | "
              f"{fmt(v['val_kept']):<60s} | {fmt(v['test_kept'])}")

    best_v = max(variants, key=rank)
    best_adj = max(variants, key=lambda v: (v["val_kept"]["adjacent"], -v["val_kept"]["mae"]))
    print(f"\nЛУЧШИЙ по QWK: level={best_v['level']} mode={best_v['mode']} "
          f"alpha={best_v['alpha']} offset={best_v['offset']}")
    print(f"ЛУЧШИЙ по adjacent: level={best_adj['level']} mode={best_adj['mode']} "
          f"alpha={best_adj['alpha']} offset={best_adj['offset']}")
    print(f"  его test_kept: {fmt(best_adj['test_kept'])}")

    print("\n--- итог ---")
    print("старый E5b (EMA, item argmax) test_kept: "
          "acc=0.3950  macro_f1=0.3110  qwk=0.2976  adjacent=0.6864  mae=0.9748")
    print("новый  лучший                test_kept:", fmt(best_v["test_kept"]))
    print("новый  лучший                val_kept :", fmt(best_v["val_kept"]))
    print("baseline все-3               test_kept:",
          fmt(score(yt[wt > 0], np.full(int((wt > 0).sum()), K // 2))))

    pred_te = readout(pt, best_v["mode"], best_v["alpha"], best_v["offset"])
    cm = confusion_matrix(yt, pred_te, labels=list(range(K)))
    print("\nconfusion test (все строки):")
    print(pd.DataFrame(cm, index=[f"t{i+1}" for i in range(K)],
                       columns=[f"p{i+1}" for i in range(K)]).to_string())
    rec = recall_score(yt, pred_te, labels=list(range(K)), average=None, zero_division=0)
    print("per-class recall:", np.round(rec, 3).tolist())

    T_opt = fit_temperature(torch.tensor(pv), yv)
    print("temperature:", T_opt)

    # ------------------------------------------------------------- артефакты ---
    export_onnx(model, cfg, OUT_DIR, DEVICE)

    report = {"run": NEW_RUN, "init_from": src.name, "weights": "ema",
              "start_val": base, "anneal_best": best,
              "recommended": {k: best_v[k] for k in ("level", "mode", "alpha", "offset")},
              "recommended_by_adjacent": {k: best_adj[k] for k in ("level", "mode", "alpha", "offset")},
              "val_kept": best_v["val_kept"], "test_kept": best_v["test_kept"],
              "test_kept_by_adjacent": best_adj["test_kept"],
              "temperature": T_opt, "prior": prior.tolist(),
              "per_class_recall_test": rec.tolist(), "confusion_test": cm.tolist(),
              "top_val": sorted(variants, key=rank, reverse=True)[:10]}
    out_json = Path(OUT_DIR) / f"readout_{NEW_RUN}.json"
    out_json.write_text(json.dumps(report, indent=2, ensure_ascii=False))
    print("\nсохранено:", out_json)
    print(f"\nДЛЯ СЕРВИСА: MODEL_PATH=weights/ckpt_{NEW_RUN}.pt "
          f"READOUT={best_v['mode']} PRIOR_ALPHA={best_v['alpha']} LEVEL={best_v['level']} "
          f"OFFSET={best_v['offset']} MODEL_TEMPERATURE={T_opt}")
