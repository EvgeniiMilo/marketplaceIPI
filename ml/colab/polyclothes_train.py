# %% [markdown]
# # PolyClothes — обучение классификатора состояния одежды
#
# Что делает ноутбук:
# 1. Берёт `wargoninnovation/clothingdatasetsecondhand` (RISE, CC-BY 4.0).
# 2. **Игнорирует `pilling` и `smell`** — по фото они не определяются.
# 3. Чистит метку `condition`: объекты, где оценка объясняется невидимыми факторами, **маскируются из лосса**.
# 4. Учит три головы: `condition` (ordinal/CORAL), `stains`, `holes`.
# 5. Считает QWK, adjacent accuracy, MAE, macro-F1, confusion matrix, калибровку.
# 6. Отдаёт `predict()` под JSON-схему сервиса и ONNX.
#
# Запуск: Runtime → Change runtime type → T4 GPU → Run all.
# Первый запуск скачает датасет (~2.6 ГБ) в Drive.

# %% [markdown]
# ## 1. Setup

# %%
import os, sys, re, json, math, time, random, subprocess, importlib
from dataclasses import dataclass, asdict, replace, fields
from pathlib import Path


def _ensure(pkgs):
    missing = []
    for mod, pkg in pkgs:
        try:
            importlib.import_module(mod)
        except Exception:
            missing.append(pkg)
    if missing:
        print("Installing:", missing)
        subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", *missing])


_ensure([
    ("numpy", "numpy"), ("pandas", "pandas"), ("torch", "torch"),
    ("torchvision", "torchvision"), ("timm", "timm"), ("datasets", "datasets"),
    ("sklearn", "scikit-learn"), ("matplotlib", "matplotlib"),
    ("PIL", "pillow"), ("onnx", "onnx"), ("onnxruntime", "onnxruntime"),
])

import numpy as np
import pandas as pd
import torch
import torch.nn as nn
import torch.nn.functional as F
from torch.utils.data import Dataset, DataLoader
from torchvision import transforms as T
from PIL import Image
import timm
from datasets import load_dataset
from sklearn.model_selection import train_test_split
from sklearn.metrics import accuracy_score, f1_score, cohen_kappa_score, confusion_matrix, recall_score
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

print("torch:", torch.__version__, "| cuda:", torch.cuda.is_available())
if torch.cuda.is_available():
    print("GPU:", torch.cuda.get_device_name(0))


# %%
@dataclass
class Config:
    run_name: str = "E5b_masked_coral_aux"
    seed: int = 42

    # данные
    hf_name: str = "wargoninnovation/clothingdatasetsecondhand"
    img_size: int = 224
    batch_size: int = 64
    num_workers: int = 2
    cache_images: bool = True        # memmap в /content: эпохи в 2-3 раза быстрее
    hf_cache_dir: str = ""           # "" -> /content/hf_cache (локальный диск, быстро)

    # постановка
    num_classes: int = 5             # 5 или 3
    loss: str = "coral"              # "coral" | "ce"
    target_mode: str = "raw_masked"  # "raw" | "raw_masked" | "rubric"
    w_cond: float = 1.0
    w_stains: float = 0.4
    w_holes: float = 0.4
    label_smoothing: float = 0.05

    # обучение
    epochs_head: int = 2
    epochs_full: int = 10
    lr_head: float = 1e-3
    lr_backbone: float = 1e-4
    weight_decay: float = 0.05
    patience: int = 3
    min_delta: float = 0.002
    max_minutes: float = 45.0
    fast_fraction: float = 1.0
    use_ema: bool = True
    ema_decay: float = 0.999
    amp: bool = True
    resume: bool = True
    init_from: str = ""              # путь к ckpt_*.pt для дообучения (anneal); "" -> с нуля

    out_dir: str = ""


CFG = Config()


# %%
def setup_paths(cfg):
    out = None
    try:
        from google.colab import drive
        drive.mount("/content/drive", force_remount=False)
        out = Path("/content/drive/MyDrive/polyclothes")
    except Exception:
        out = Path("./polyclothes_out")
    out.mkdir(parents=True, exist_ok=True)
    cfg.out_dir = str(out)
    print("out_dir:", out)
    return out


def set_seed(s):
    random.seed(s)
    np.random.seed(s)
    torch.manual_seed(s)
    torch.cuda.manual_seed_all(s)
    torch.backends.cudnn.benchmark = True


def get_device():
    if torch.cuda.is_available():
        return torch.device("cuda")
    print("!!! CUDA не найдена — обучение на CPU будет очень медленным !!!")
    return torch.device("cpu")


# %% [markdown]
# ## 2. Метки: нормализация по ИМЕНАМ, а не по индексам
#
# В датасете `stains`: 0=Minor, 1=пусто, 2=Major, 3=major, 4=minor, 5=none, 6=Yes, 7=No, 8=no.
# `holes`: 0=пусто, 1=Major, 2=Minor, 3=none. Наивный `stains == 0` — это **Minor**, а не «нет пятен».
# %%
SEV = {"none": 0, "minor": 1, "major": 2, "yes_unknown": 1}
S2I = {"none": 0, "minor": 1, "major": 2}
IDX2NAME = {0: "none", 1: "minor", 2: "major"}


def _norm_stain(name):
    """Пустое значение = «пятен нет»: у condition=5 пусто в 98.8 %, у condition=1 — в 37.8 %."""
    s = (name or "").strip().lower()
    if s == "minor":
        return "minor"
    if s == "major":
        return "major"
    if s in ("", "none", "no"):
        return "none"
    if s == "yes":
        return "yes_unknown"      # пятно есть, сила не размечена
    return "unknown"


def _norm_holes(name, item_id):
    """Пустое = «дырок нет», но только для вещей после 17.11.2022.

    Поле `holes` появилось в разметке 17.11.2022 (описание Zenodo), у более ранних
    вещей пустое значение действительно означает «не размечали».
    """
    s = (name or "").strip().lower()
    if s == "minor":
        return "minor"
    if s == "major":
        return "major"
    if s == "none":
        return "none"
    return "none" if str(item_id) >= "2022_11_17" else "unknown"


def _norm_smell(name):
    s = (name or "").strip().lower()
    if s == "minor":
        return "minor"
    if s == "major":
        return "major"
    return "unknown"


def to_item_id(fn):
    stem = str(fn).rsplit(".", 1)[0]
    return stem.split("_", 1)[1] if "_" in stem else stem


def sev_of(s, h):
    vals = [SEV[x] for x in (s, h) if x in SEV]
    return max(vals) if vals else -1


def to_rgb(img):
    if img.mode == "RGBA":
        bg = Image.new("RGB", img.size, (255, 255, 255))
        bg.paste(img, mask=img.split()[-1])
        return bg
    return img.convert("RGB")


# %%
_DATA = {}


def load_raw(cfg):
    """Читает метаданные без декодирования картинок."""
    if "raw" in _DATA:
        return _DATA["ds"], _DATA["raw"]

    cache = Path(cfg.hf_cache_dir) if cfg.hf_cache_dir else (
        Path("/content/hf_cache") if Path("/content").exists() else Path("./hf_cache")
    )
    ds = load_dataset(cfg.hf_name, cache_dir=str(cache))

    s_names = ds["train"].features["stains"].names
    h_names = ds["train"].features["holes"].names
    m_names = ds["train"].features["smell"].names

    frames = []
    for split in ds.keys():
        d = ds[split]
        frames.append(pd.DataFrame({
            "hf_split": split,
            "row": np.arange(len(d)),
            "filename": d["filename"],
            "image_type": d["image_type"],
            "condition_raw": np.asarray(d["condition"], dtype=np.int64),
            "pilling": np.asarray(d["pilling"], dtype=np.int64),
            "stains_idx": np.asarray(d["stains"], dtype=np.int64),
            "holes_idx": np.asarray(d["holes"], dtype=np.int64),
            "smell_idx": np.asarray(d["smell"], dtype=np.int64),
        }))

    raw = pd.concat(frames, ignore_index=True)
    raw["item_id"] = raw.filename.map(to_item_id)
    raw["stains"] = raw.stains_idx.map(lambda i: _norm_stain(s_names[int(i)]))
    raw["holes"] = [_norm_holes(h_names[int(i)], it)
                    for i, it in zip(raw.holes_idx, raw.item_id)]
    raw["smell"] = raw.smell_idx.map(lambda i: _norm_smell(m_names[int(i)]))
    raw["sev"] = [sev_of(s, h) for s, h in zip(raw.stains, raw.holes)]

    # только колонка с картинкой: меньше накладных расходов на каждый __getitem__
    images = {split: ds[split].select_columns(["image"]) for split in ds.keys()}

    _DATA["ds"] = ds
    _DATA["images"] = images
    _DATA["raw"] = raw
    print(f"rows={len(raw)} | items={raw.item_id.nunique()} | images/item={len(raw)/raw.item_id.nunique():.2f}")
    return ds, raw


def data_report(raw):
    print("\n--- condition (1..5) ---")
    print(raw.condition_raw.value_counts().sort_index().to_string())
    print("\n--- stains ---")
    print(raw.stains.value_counts().to_string())
    print("\n--- holes ---")
    print(raw.holes.value_counts().to_string())
    print("\n--- pilling (игнорируем) ---")
    print(raw.pilling.value_counts().sort_index().to_string())
    print("\n--- condition x sev(visible) ---")
    print(pd.crosstab(raw.condition_raw, raw.sev).to_string())


# %% [markdown]
# ## 3. Целевые метки и чистка
#
# `pilling` и `smell` не используются.
#
# **Пустые значения — это «дефекта нет», а не «не размечали».** Проверка по данным:
# у `condition = 5` пустых `stains` 98.8 %, у `condition = 1` — 37.8 %; у `condition = 5`
# пустых `holes` 7250 против 11 «major». Если бы пустое означало «не размечали»,
# дефекты не коррелировали бы с оценкой. Исключение — `holes` у вещей до 17.11.2022:
# поле появилось позже, там пустое действительно «неизвестно».
#
# Объекты, где `condition` противоречит видимым дефектам, получают вес 0 в лоссе `condition`.

# %%
def build_targets(raw, cfg):
    df = raw.copy()
    cond0 = df.condition_raw.to_numpy() - 1  # 0..4
    sev = df.sev.to_numpy()

    mask = np.zeros(len(df), dtype=bool)

    if cfg.target_mode == "rubric":
        # цель детерминированно из видимых дефектов
        t = np.full(len(df), -100, dtype=np.int64)
        t[sev == 0] = 4   # нет дефектов -> 5
        t[sev == 1] = 3   # мелкие -> 4
        t[sev == 2] = 1   # крупные -> 2
        cond0 = t
        mask = t < 0
    elif cfg.target_mode == "raw_masked":
        mask |= (cond0 >= 3) & (sev == 2)    # «хорошее» с крупным видимым дефектом
        mask |= (cond0 <= 1) & (sev == 0)    # «плохое» без видимых дефектов -> запах/катышки/износ
        # sev == -1 больше не маскируем: пустые значения теперь трактуются как «дефекта нет»,
        # а не как «не размечали» (кроме holes до 17.11.2022, где sev всё равно известен по stains)

    if cfg.num_classes == 3:
        c3 = np.full(len(df), -100, dtype=np.int64)
        valid = cond0 >= 0
        c3[valid & (cond0 <= 1)] = 0   # bad
        c3[valid & (cond0 == 2)] = 1   # medium
        c3[valid & (cond0 >= 3)] = 2   # good
        cond0 = c3
        mask = mask | (cond0 < 0)

    df["cond"] = cond0
    df["cond_w"] = np.where(mask | (cond0 < 0), 0.0, 1.0)
    df["st"] = df.stains.map(lambda x: S2I.get(x, -100)).to_numpy()
    df["ho"] = df.holes.map(lambda x: S2I.get(x, -100)).to_numpy()
    return df


def mask_report(df):
    print("\n--- маскировка condition ---")
    tab = pd.crosstab(df.condition_raw, df.cond_w == 0.0).reindex(columns=[False, True], fill_value=0)
    tab.columns = ["kept", "masked"]
    tab["masked_%"] = (tab["masked"] / tab.sum(axis=1) * 100).round(1)
    print(tab.to_string())
    share = (df.cond_w == 0).mean()
    print(f"итого замаскировано: {share*100:.1f}%")
    print("\n--- целевые классы (после чистки) ---")
    print(df.loc[df.cond_w > 0, "cond"].value_counts().sort_index().to_string())
    return share


# %% [markdown]
# ## 4. Сплит по вещи (не по фото)

# %%
_FOLDS = {}


def get_folds(raw, cfg):
    key = (cfg.seed, round(cfg.fast_fraction, 4))
    if key in _FOLDS:
        return _FOLDS[key]

    items = raw.groupby("item_id").agg(cond=("condition_raw", "first")).reset_index()
    if cfg.fast_fraction < 1.0:
        keep = items.sample(frac=cfg.fast_fraction, random_state=cfg.seed).item_id
        items = items[items.item_id.isin(keep)]

    try:
        tr, rest = train_test_split(items, test_size=0.2, stratify=items.cond, random_state=cfg.seed)
        va, te = train_test_split(rest, test_size=0.5, stratify=rest.cond, random_state=cfg.seed)
    except ValueError:
        try:
            tr, rest = train_test_split(items, test_size=0.2, random_state=cfg.seed)
            va, te = train_test_split(rest, test_size=0.5, random_state=cfg.seed)
        except ValueError:
            # совсем крошечный прогон (smoke) — режем позиционно, лишь бы все части были непустыми
            n = len(items)
            n_tr = max(1, int(n * 0.6))
            n_va = max(1, int(n * 0.2))
            tr, va, te = items.iloc[:n_tr], items.iloc[n_tr:n_tr + n_va], items.iloc[n_tr + n_va:]

    tr_ids, va_ids, te_ids = set(tr.item_id), set(va.item_id), set(te.item_id)
    assert not (tr_ids & va_ids) and not (tr_ids & te_ids) and not (va_ids & te_ids), "утечка по item_id!"

    folds = (tr_ids, va_ids, te_ids)
    _FOLDS[key] = folds
    print(f"items: train={len(tr_ids)} val={len(va_ids)} test={len(te_ids)}")
    return folds


def assign_folds(df, folds):
    tr, va, te = folds
    df = df.copy()
    df["fold"] = "drop"          # вещи вне выборки (fast_fraction < 1) не должны попасть в test
    df.loc[df.item_id.isin(te), "fold"] = "test"
    df.loc[df.item_id.isin(tr), "fold"] = "train"
    df.loc[df.item_id.isin(va), "fold"] = "val"
    return df


# %% [markdown]
# ## 5. Dataset / DataLoader

# %%
class GarmentDataset(Dataset):
    def __init__(self, images, df, transform, cache=None):
        self.images = images
        self.split = df.hf_split.to_numpy()
        self.rows = df.row.to_numpy()
        self.cond = df.cond.to_numpy()
        self.st = df.st.to_numpy()
        self.ho = df.ho.to_numpy()
        self.w = df.cond_w.to_numpy()
        self.tf = transform
        self.cache = cache

    def __len__(self):
        return len(self.rows)

    def __getitem__(self, i):
        if self.cache is not None:
            img = Image.fromarray(self.cache[i])
        else:
            rec = self.images[self.split[i]][int(self.rows[i])]
            img = to_rgb(rec["image"])
        x = self.tf(img)
        return x, int(self.cond[i]), int(self.st[i]), int(self.ho[i]), float(self.w[i])


def make_transforms(img_size):
    mean = (0.485, 0.456, 0.406)
    std = (0.229, 0.224, 0.225)
    tr = T.Compose([
        T.RandomResizedCrop(img_size, scale=(0.7, 1.0), ratio=(0.85, 1.18)),
        T.RandomHorizontalFlip(0.5),
        T.ColorJitter(0.2, 0.2, 0.2, 0.02),
        T.ToTensor(),
        T.Normalize(mean, std),
        T.RandomErasing(p=0.1, scale=(0.02, 0.08)),
    ])
    ev = T.Compose([
        T.Resize(int(img_size * 1.14)),
        T.CenterCrop(img_size),
        T.ToTensor(),
        T.Normalize(mean, std),
    ])
    return tr, ev


def build_cache(df, images, path, size):
    """Раскодировать всё в memmap uint8 [N,size,size,3], чтобы не декодировать каждую эпоху."""
    n = len(df)
    tmp = path.with_name(path.name + ".tmp")
    arr = np.lib.format.open_memmap(tmp, mode="w+", dtype=np.uint8, shape=(n, size, size, 3))
    splits, rows = df.hf_split.to_numpy(), df.row.to_numpy()
    t0 = time.time()
    for i in range(n):
        rec = images[splits[i]][int(rows[i])]
        img = to_rgb(rec["image"]).resize((size, size), Image.BILINEAR)
        arr[i] = np.asarray(img, dtype=np.uint8)
        if (i + 1) % 2000 == 0:
            print(f"  cache {i+1}/{n} ({time.time()-t0:.0f}s)")
    arr.flush()
    del arr
    os.replace(tmp, path)          # атомарно: оборванная сборка не будет принята за готовую
    print(f"cache ready: {path} ({time.time()-t0:.0f}s)")
    return np.load(path, mmap_mode="r")


def get_cache(df, images, path, size):
    """Переиспользует готовый memmap, если он совпадает по числу строк и размеру."""
    if path.exists():
        try:
            arr = np.load(path, mmap_mode="r")
            if arr.shape == (len(df), size, size, 3):
                print("cache reuse:", path)
                return arr
        except Exception:
            pass
    return build_cache(df, images, path, size)


# %% [markdown]
# ## 6. Модель, CORAL, лоссы

# %%
class GarmentNet(nn.Module):
    def __init__(self, num_classes=5, loss="coral", backbone="convnext_tiny", drop=0.2):
        super().__init__()
        self.backbone = timm.create_model(backbone, pretrained=True, num_classes=0)
        nf = self.backbone.num_features
        self.loss = loss
        self.drop = nn.Dropout(drop)
        self.cond = nn.Linear(nf, num_classes - 1 if loss == "coral" else num_classes)
        self.stains = nn.Linear(nf, 3)
        self.holes = nn.Linear(nf, 3)

    def forward(self, x):
        f = self.drop(self.backbone(x))
        return self.cond(f), self.stains(f), self.holes(f)


def coral_loss(logits, y, sw, cw, ls=0.0):
    """logits: (B, K-1); y: (B,) 0..K-1 или -100; sw: (B,) 0/1; cw: (K,)"""
    valid = y >= 0
    if valid.sum() == 0:
        return logits.sum() * 0.0
    ks = torch.arange(logits.size(1), device=logits.device).unsqueeze(0)
    levels = (y.clamp(min=0).unsqueeze(1) > ks).float()
    if ls > 0:
        levels = levels * (1 - ls) + 0.5 * ls
    per = F.binary_cross_entropy_with_logits(logits, levels, reduction="none").mean(1)
    w = sw * cw[y.clamp(min=0)]
    return (per * w).sum() / w.sum().clamp(min=1e-6)


def coral_probs(logits, T=1.0):
    p = torch.sigmoid(logits / T)
    ones = torch.ones_like(p[:, :1])
    zeros = torch.zeros_like(p[:, :1])
    cum = torch.cat([ones, p, zeros], dim=1)
    probs = (cum[:, :-1] - cum[:, 1:]).clamp(min=0)
    return probs / probs.sum(dim=1, keepdim=True).clamp(min=1e-8)


def compute_class_weights(y, w, k):
    m = (w > 0) & (y >= 0)
    cnt = np.bincount(y[m], minlength=k).astype(np.float64) if m.any() else np.ones(k)
    cnt = np.maximum(cnt, 1.0)
    cw = 1.0 / np.sqrt(cnt)
    cw = cw / cw.mean()
    return torch.tensor(cw, dtype=torch.float32)


def label_class_weights(y, k):
    """То же, но для вспомогательных голов: известные метки (>=0), без весов."""
    y = np.asarray(y)
    cnt = np.bincount(y[y >= 0], minlength=k).astype(np.float64)
    cnt = np.maximum(cnt, 1.0)
    cw = 1.0 / np.sqrt(cnt)
    cw = cw / cw.mean()
    return torch.tensor(cw, dtype=torch.float32)


class ModelEMA:
    def __init__(self, model, decay=0.999):
        self.decay = decay
        self.shadow = {k: v.detach().clone() for k, v in model.state_dict().items() if v.is_floating_point()}

    @torch.no_grad()
    def update(self, model):
        for k, v in model.state_dict().items():
            if k in self.shadow:
                self.shadow[k].mul_(self.decay).add_(v.detach(), alpha=1 - self.decay)

    def copy_to(self, model):
        model.load_state_dict(self.shadow, strict=False)


# %% [markdown]
# ## 7. Обучение и оценка

# %%
def make_loader(ds, cfg, shuffle):
    return DataLoader(
        ds, batch_size=cfg.batch_size, shuffle=shuffle,
        num_workers=cfg.num_workers, pin_memory=True,
        persistent_workers=cfg.num_workers > 0,
        drop_last=shuffle,
    )


@torch.no_grad()
def predict_loader(model, dl, device, K, loss="coral"):
    """Возвращает (probs, y, pred_stains, pred_holes, true_stains, true_holes)."""
    model.eval()
    P, Y, ST, HO, TST, THO = [], [], [], [], [], []
    for x, y, st, ho, w in dl:
        with torch.autocast("cuda", dtype=torch.float16, enabled=(device.type == "cuda")):
            lc, ls, lh = model(x.to(device, non_blocking=True))
        if loss == "coral":
            p = coral_probs(lc.float())
        else:
            p = torch.softmax(lc.float(), dim=1)
        P.append(p.cpu())
        Y.append(y)
        ST.append(ls.float().argmax(1).cpu())
        HO.append(lh.float().argmax(1).cpu())
        TST.append(st)
        THO.append(ho)
    return (
        torch.cat(P).numpy(), torch.cat(Y).numpy(),
        torch.cat(ST).numpy(), torch.cat(HO).numpy(),
        torch.cat(TST).numpy(), torch.cat(THO).numpy(),
    )


def metrics_block(y, p, K):
    pred = p.argmax(1)
    d = dict(
        acc=float(accuracy_score(y, pred)),
        macro_f1=float(f1_score(y, pred, average="macro", zero_division=0)),
        weighted_f1=float(f1_score(y, pred, average="weighted", zero_division=0)),
        qwk=float(cohen_kappa_score(y, pred, weights="quadratic")),
        adjacent=float((np.abs(y - pred) <= 1).mean()),
        mae=float(np.abs(y - pred).mean()),
        n=int(len(y)),
    )
    return d, pred


def per_class_recall(y, pred, K):
    r = recall_score(y, pred, labels=list(range(K)), average=None, zero_division=0)
    return {int(i): float(v) for i, v in enumerate(r)}


def aux_metrics(y_true, y_pred, name):
    """Метрики вспомогательной головы; неизвестные метки (-100) исключаются."""
    m = y_true >= 0
    if m.sum() == 0:
        return {}
    yt, yp = y_true[m], y_pred[m]
    return {
        f"{name}_acc": float(accuracy_score(yt, yp)),
        f"{name}_macro_f1": float(f1_score(yt, yp, average="macro", zero_division=0)),
        f"{name}_n": int(m.sum()),
    }


# %%
def run(cfg, ds, raw):
    device = get_device()
    set_seed(cfg.seed)
    out = Path(cfg.out_dir)
    tag = cfg.run_name

    df = build_targets(raw, cfg)
    mask_share = mask_report(df)
    if cfg.target_mode == "raw_masked" and mask_share > 0.4:
        print("!!! замаскировано > 40% — проверь fallback target_mode='rubric' или num_classes=3")

    folds = get_folds(raw, cfg)
    df = assign_folds(df, folds)
    df_tr = df[df.fold == "train"].reset_index(drop=True)
    df_va = df[df.fold == "val"].reset_index(drop=True)
    df_te = df[df.fold == "test"].reset_index(drop=True)
    print(f"images: train={len(df_tr)} val={len(df_va)} test={len(df_te)}")

    tfm_tr, tfm_ev = make_transforms(cfg.img_size)
    images = _DATA["images"]

    cache_tr = cache_va = cache_te = None
    if cfg.cache_images:
        cdir = Path("/content/polyclothes_cache") if Path("/content").exists() else Path(cfg.out_dir) / "cache"
        cdir.mkdir(parents=True, exist_ok=True)
        frac = int(round(cfg.fast_fraction * 1000))
        stem = f"{cfg.seed}_{frac}_{cfg.img_size}"
        cache_tr = get_cache(df_tr, images, cdir / f"train_{stem}.npy", cfg.img_size)
        cache_va = get_cache(df_va, images, cdir / f"val_{stem}.npy", cfg.img_size)
        cache_te = get_cache(df_te, images, cdir / f"test_{stem}.npy", cfg.img_size)

    ds_tr = GarmentDataset(images, df_tr, tfm_tr, cache_tr)
    ds_va = GarmentDataset(images, df_va, tfm_ev, cache_va)
    ds_te = GarmentDataset(images, df_te, tfm_ev, cache_te)
    dl_tr = make_loader(ds_tr, cfg, True)
    dl_va = make_loader(ds_va, cfg, False)
    dl_te = make_loader(ds_te, cfg, False)

    model = GarmentNet(cfg.num_classes, cfg.loss).to(device)
    K = cfg.num_classes
    cw = compute_class_weights(df_tr.cond.to_numpy(), df_tr.cond_w.to_numpy(), K).to(device)
    cw_st = label_class_weights(df_tr.st.to_numpy(), 3).to(device)
    cw_ho = label_class_weights(df_tr.ho.to_numpy(), 3).to(device)
    print("class weights cond:", cw.cpu().numpy().round(3).tolist(),
          "| stains:", cw_st.cpu().numpy().round(3).tolist(),
          "| holes:", cw_ho.cpu().numpy().round(3).tolist())

    ckpt_path = out / f"ckpt_{tag}.pt"
    best = {"qwk": -1.0, "epoch": -1}

    def save(epoch, qwk, model, opt, sched, ema, stage):
        torch.save({
            "model": model.state_dict(),
            "ema": ema.shadow if ema else None,
            "opt": opt.state_dict() if opt else None,
            "sched": sched.state_dict() if sched else None,
            "epoch": epoch, "best_qwk": qwk, "stage": stage, "best": best,
            "config": asdict(cfg),
        }, ckpt_path)

    start_epoch = 0
    best_stage = None
    if cfg.init_from:
        src = Path(cfg.init_from)
        if not src.exists():
            src = out / cfg.init_from
        if not src.exists():
            raise FileNotFoundError(f"init_from: не найден {cfg.init_from}")
        if cfg.resume and src.resolve() == ckpt_path.resolve():
            print("init_from совпадает с чекпоинтом прогона — работает resume")
        else:
            ck = torch.load(src, map_location=device, weights_only=False)
            model.load_state_dict(ck["model"])
            prev = (ck.get("best") or {}).get("qwk")
            print(f"init_from: {src.name} | stage={ck.get('stage')} | prev best_qwk={prev}")
            print("  веса загружены, обучение начнётся с них (resume не применяется)")
            cfg.resume = False
    if cfg.resume and ckpt_path.exists():
        try:
            ck = torch.load(ckpt_path, map_location=device, weights_only=False)
            model.load_state_dict(ck["model"])
            start_epoch = ck.get("epoch", -1) + 1
            best_stage = ck.get("stage")
            best = ck.get("best", best)
            print(f"resume: следующий epoch={start_epoch}, stage={best_stage}, best_qwk={best['qwk']:.4f}")
        except Exception as e:
            print("resume failed:", e)

    use_amp = cfg.amp and device.type == "cuda"
    try:
        scaler = torch.amp.GradScaler("cuda", enabled=use_amp)
    except (AttributeError, TypeError):
        scaler = torch.cuda.amp.GradScaler(enabled=use_amp)

    def train_one(epochs, lr_backbone, lr_head, stage, skip=0):
        nonlocal best
        params = [
            {"params": model.backbone.parameters(), "lr": lr_backbone},
            {"params": list(model.cond.parameters()) + list(model.stains.parameters()) + list(model.holes.parameters()), "lr": lr_head},
        ]
        opt = torch.optim.AdamW(params, lr=lr_head, weight_decay=cfg.weight_decay)
        sched = torch.optim.lr_scheduler.OneCycleLR(
            opt, max_lr=[lr_backbone, lr_head], total_steps=max(1, epochs * len(dl_tr)), pct_start=0.15
        )
        ema = ModelEMA(model, cfg.ema_decay) if cfg.use_ema else None
        t_start = time.time()
        bad = 0

        for ep in range(epochs):
            g_ep = (0 if stage == "head" else cfg.epochs_head) + ep
            if g_ep < skip:
                print(f"[{stage}] ep {ep+1}/{epochs} — пропуск (resume)")
                continue
            model.train()
            tot, nb = 0.0, 0
            t0 = time.time()
            for x, y, st, ho, w in dl_tr:
                x = x.to(device, non_blocking=True)
                y = y.to(device); st = st.to(device); ho = ho.to(device); w = w.to(device)
                with torch.autocast("cuda", dtype=torch.float16, enabled=use_amp):
                    lc, ls, lh = model(x)
                    if cfg.loss == "coral":
                        l_cond = coral_loss(lc, y, w, cw, cfg.label_smoothing)
                    else:
                        l_cond = F.cross_entropy(lc, y, weight=cw, ignore_index=-100,
                                                 label_smoothing=cfg.label_smoothing)
                    l_st = F.cross_entropy(ls, st, weight=cw_st, ignore_index=-100, label_smoothing=0.05)
                    l_ho = F.cross_entropy(lh, ho, weight=cw_ho, ignore_index=-100, label_smoothing=0.05)
                    loss = cfg.w_cond * l_cond + cfg.w_stains * l_st + cfg.w_holes * l_ho
                opt.zero_grad(set_to_none=True)
                scaler.scale(loss).backward()
                scaler.unscale_(opt)
                torch.nn.utils.clip_grad_norm_(model.parameters(), 5.0)
                scale_before = scaler.get_scale()
                scaler.step(opt)
                scaler.update()
                if scaler.get_scale() >= scale_before:   # шаг не пропущен из-за inf/NaN
                    sched.step()
                if ema:
                    ema.update(model)
                tot += loss.item(); nb += 1

            eval_model = model
            if ema:
                backup = {k: v.detach().clone() for k, v in model.state_dict().items()}
                ema.copy_to(model)
                eval_model = model

            p, yv, _, _, _, _ = predict_loader(eval_model, dl_va, device, K, cfg.loss)
            m, _ = metrics_block(yv, p, K)
            if ema:
                model.load_state_dict(backup)

            print(f"[{stage}] ep {ep+1}/{epochs} loss={tot/max(nb,1):.4f} "
                  f"qwk={m['qwk']:.4f} adj={m['adjacent']:.4f} f1={m['macro_f1']:.4f} "
                  f"mae={m['mae']:.3f} | {time.time()-t0:.0f}s")

            if m["qwk"] > best["qwk"] + cfg.min_delta:
                best = {"qwk": m["qwk"], "epoch": g_ep, "stage": stage, **m}
                save(g_ep, m["qwk"], model, opt, sched, ema, stage)
                bad = 0
            else:
                bad += 1

            if time.time() - t_start > cfg.max_minutes * 60:
                print("time guard: останавливаюсь")
                break
            if bad >= cfg.patience:
                print(f"early stop ({cfg.patience} эпох без улучшения)")
                break

        return ema

    # stage 1: только голова
    for p in model.backbone.parameters():
        p.requires_grad = False
    head_done = best_stage in ("head", "full") and start_epoch >= cfg.epochs_head
    if cfg.epochs_head <= 0:
        print("stage 'head' пропущен (epochs_head=0)")
    elif head_done:
        print(f"resume: stage 'head' уже пройден (epoch={start_epoch})")
    else:
        train_one(cfg.epochs_head, cfg.lr_head, cfg.lr_head, "head", skip=start_epoch)

    # stage 2: всё
    for p in model.parameters():
        p.requires_grad = True
    train_one(cfg.epochs_full, cfg.lr_backbone, cfg.lr_head, "full", skip=start_epoch)

    # финальная оценка лучшего чекпоинта
    weights_used = "model"
    if ckpt_path.exists():
        ck = torch.load(ckpt_path, map_location=device, weights_only=False)
        w, weights_used = pick_weights(ck)
        model.load_state_dict(w, strict=False)
        print(f"оценка лучшего чекпоинта на весах: {weights_used}")
    model.eval()

    res = {"run": tag, "config": asdict(cfg), "best": best, "weights": weights_used}
    for name, dl in (("val", dl_va), ("test", dl_te)):
        p, y, stp, hop, stt, hot = predict_loader(model, dl, device, K, cfg.loss)
        m, pred = metrics_block(y, p, K)
        m["per_class_recall"] = per_class_recall(y, pred, K)
        m.update(aux_metrics(stt, stp, "stains"))
        m.update(aux_metrics(hot, hop, "holes"))
        res[name] = m
        shown = {k: (round(v, 4) if isinstance(v, float) else v)
                 for k, v in m.items() if k != "per_class_recall"}
        print(f"\n{name}: " + json.dumps(shown))

        cm = confusion_matrix(y, pred, labels=list(range(K)))
        plt.figure(figsize=(5, 4))
        plt.imshow(cm, cmap="Blues")
        plt.title(f"{tag} — {name}")
        plt.xlabel("pred"); plt.ylabel("true")
        for i in range(K):
            for j in range(K):
                plt.text(j, i, cm[i, j], ha="center", va="center",
                         color="white" if cm[i, j] > cm.max() / 2 else "black", fontsize=8)
        plt.colorbar()
        plt.tight_layout()
        plt.savefig(out / f"cm_{tag}_{name}.png", dpi=120)
        plt.close()

    # калибровка (temperature scaling на val)
    pv, yv, _, _, _, _ = predict_loader(model, dl_va, device, K, cfg.loss)
    T_opt = fit_temperature(torch.tensor(pv), yv)
    res["temperature"] = T_opt

    with open(out / f"metrics_{tag}.json", "w") as f:
        json.dump(res, f, indent=2, ensure_ascii=False)

    row = {"run": tag, "num_classes": cfg.num_classes, "loss": cfg.loss,
           "target_mode": cfg.target_mode, "masked_%": round(mask_share * 100, 1)}
    for split in ("val", "test"):
        for k in ("acc", "macro_f1", "qwk", "adjacent", "mae"):
            row[f"{split}_{k}"] = round(res[split][k], 4)
        for k in ("stains_macro_f1", "holes_macro_f1"):
            if k in res[split]:
                row[f"{split}_{k}"] = round(res[split][k], 4)
    exp_path = out / "experiments.csv"
    pd.DataFrame([row]).to_csv(exp_path, mode="a", header=not exp_path.exists(), index=False)
    print("\nartifacts:", out)
    return res


def fit_temperature(probs, y):
    """Грубая калибровка: подбираем T по NLL на вероятностях (для отчёта)."""
    p = probs.numpy() if hasattr(probs, "numpy") else np.asarray(probs)
    y = np.asarray(y)
    k = p.shape[1]
    m = (y >= 0) & (y < k)
    if m.sum() == 0:
        return 1.0
    p, y = p[m], y[m]
    best_t, best_nll = 1.0, 1e9
    for t in np.linspace(0.5, 3.0, 26):
        q = np.power(p, 1.0 / t)
        q = q / q.sum(axis=1, keepdims=True).clip(min=1e-8)
        nll = -np.log(q[np.arange(len(y)), y].clip(min=1e-8)).mean()
        if nll < best_nll:
            best_t, best_nll = float(t), nll
    return best_t


# %% [markdown]
# ## 8. Инференс под JSON-схему сервиса

# %%
DEFECT = {0: "none", 1: "minor", 2: "major"}


@torch.no_grad()
def predict(images, model, device, cfg, temperature=1.0, readout="argmax",
            prior=None, alpha=0.0):
    """images: list[PIL.Image]. Возвращает dict по схеме README.

    readout="argmax" — максимум вероятности; "expect" — округление мат. ожидания
    (для порядковой шкалы обычно меньше MAE). prior/alpha — коррекция перекоса
    от весов классов: p_i / prior_i**alpha.
    """
    _, tfm_ev = make_transforms(cfg.img_size)
    model.eval()
    xs = torch.stack([tfm_ev(to_rgb(im)) for im in images]).to(device)
    with torch.autocast("cuda", dtype=torch.float16, enabled=(device.type == "cuda")):
        lc, ls, lh = model(xs)
    if cfg.loss == "coral":
        p = coral_probs(lc.float() / temperature, 1.0)
    else:
        p = torch.softmax(lc.float() / temperature, dim=1)
    p = p.mean(0)  # усреднение по 2-3 фото
    q = p
    if alpha and prior is not None:
        pr = torch.as_tensor(prior, dtype=q.dtype, device=q.device).clamp(min=1e-6)
        q = p / pr.pow(alpha)
        q = q / q.sum().clamp(min=1e-8)
    if readout == "expect":
        levels = torch.arange(q.numel(), dtype=q.dtype, device=q.device)
        k = int((q * levels).sum().round().clamp(0, q.numel() - 1).item())
    else:
        k = int(q.argmax())
    conf = float(q[k])
    stains = DEFECT[int(ls.float().softmax(1).mean(0).argmax())]
    holes = DEFECT[int(lh.float().softmax(1).mean(0).argmax())]
    if cfg.num_classes == 5:
        condition = k + 1
    else:
        condition = {0: 2, 1: 3, 2: 5}[k]
    return {
        "condition": condition,
        "stains": stains,
        "holes": holes,
        "confidence": round(conf, 4),
        "model_version": cfg.run_name,
    }


def export_onnx(model, cfg, out_dir, device):
    _, tfm_ev = make_transforms(cfg.img_size)
    dummy = torch.randn(1, 3, cfg.img_size, cfg.img_size).to(device)
    model.eval()
    path = Path(out_dir) / f"model_{cfg.run_name}.onnx"
    kwargs = dict(
        input_names=["input"], output_names=["cond", "stains", "holes"],
        dynamic_axes={"input": {0: "batch"}, "cond": {0: "batch"},
                      "stains": {0: "batch"}, "holes": {0: "batch"}},
        opset_version=17,
    )
    try:
        torch.onnx.export(model, dummy, str(path), dynamo=False, **kwargs)
    except TypeError:                      # старые версии torch без аргумента dynamo
        torch.onnx.export(model, dummy, str(path), **kwargs)
    try:
        import onnxruntime as ort
        sess = ort.InferenceSession(str(path), providers=["CPUExecutionProvider"])
        ref = model(dummy)[0].detach().cpu().numpy()
        got = sess.run(None, {"input": dummy.cpu().numpy()})[0]
        diff = float(np.abs(ref - got).max())
        print(f"ONNX ok: {path} | max|Δ|={diff:.2e}")
    except Exception as e:
        print("onnxruntime check skipped:", e)
    return path


def pick_weights(ck, prefer_ema=True):
    """EMA-веса обычно лучше сырых.

    В логе E5b EMA на 7-й эпохе дала val QWK 0.222, а сырые веса того же
    чекпоинта — 0.196. Финальная оценка и ONNX должны брать EMA.
    """
    if prefer_ema and ck.get("ema"):
        return ck["ema"], "ema"
    return ck["model"], "raw"


def load_for_inference(out_dir, run_name, device="cpu"):
    """Готовит модель для FastAPI: чекпоинт + конфиг + подобранная температура."""
    out = Path(out_dir)
    ck = torch.load(out / f"ckpt_{run_name}.pt", map_location=device, weights_only=False)
    names = {f.name for f in fields(Config)}
    cfg = Config(**{k: v for k, v in ck["config"].items() if k in names})
    model = GarmentNet(cfg.num_classes, cfg.loss).to(device)
    w, used = pick_weights(ck)
    model.load_state_dict(w, strict=False)
    model.eval()
    print(f"load_for_inference: веса={used}")
    temperature = 1.0
    mp = out / f"metrics_{run_name}.json"
    if mp.exists():
        temperature = float(json.loads(mp.read_text()).get("temperature", 1.0))
    return model, cfg, temperature


# %% [markdown]
# ## 9. Запуск

# %%
RUN_MODE = "full"   # "smoke" | "full" | "experiments" | "none"
AUTO_SMOKE = True

EXPERIMENTS = [
    # E1/E2 — изолируем вклад функции потерь: вспомогательные головы выключены
    dict(run_name="E1_ce_5c", loss="ce", num_classes=5, target_mode="raw", w_stains=0.0, w_holes=0.0),
    dict(run_name="E2_coral_5c", loss="coral", num_classes=5, target_mode="raw", w_stains=0.0, w_holes=0.0),
    # дальше — вспомогательные головы включены
    dict(run_name="E3_coral_aux", loss="coral", num_classes=5, target_mode="raw", w_stains=0.4, w_holes=0.4),
    dict(run_name="E4_coral_aux_masked", loss="coral", num_classes=5, target_mode="raw_masked", w_stains=0.4, w_holes=0.4),
    dict(run_name="E5_coral_aux_3c", loss="coral", num_classes=3, target_mode="raw_masked", w_stains=0.4, w_holes=0.4),
    dict(run_name="E6_rubric_5c", loss="coral", num_classes=5, target_mode="rubric", w_stains=0.4, w_holes=0.4),
]


def main():
    cfg = CFG
    setup_paths(cfg)
    set_seed(cfg.seed)
    print(json.dumps(asdict(cfg), indent=2))

    ds, raw = load_raw(cfg)
    data_report(raw)

    if RUN_MODE == "none":
        print("RUN_MODE='none' — только подготовка данных.")
        return

    if AUTO_SMOKE and RUN_MODE in ("full", "experiments"):
        smoke = replace(cfg, fast_fraction=0.03, epochs_head=1, epochs_full=1,
                        run_name=cfg.run_name + "_smoke", max_minutes=8,
                        resume=False, use_ema=False, cache_images=False,
                        init_from="")
        print("\n===== SMOKE =====")
        m = run(smoke, ds, raw)
        print("SMOKE OK:", m["val"]["qwk"], m["val"]["macro_f1"])

    if RUN_MODE == "smoke":
        return

    if RUN_MODE == "full":
        print("\n===== FULL =====")
        res = run(cfg, ds, raw)
        # финальные артефакты
        device = get_device()
        model = GarmentNet(cfg.num_classes, cfg.loss).to(device)
        ck = torch.load(Path(cfg.out_dir) / f"ckpt_{cfg.run_name}.pt", map_location=device, weights_only=False)
        w, used = pick_weights(ck)
        model.load_state_dict(w, strict=False)
        print(f"ONNX из весов: {used}")
        export_onnx(model, cfg, cfg.out_dir, device)
        return res

    if RUN_MODE == "experiments":
        for e in EXPERIMENTS:
            c = replace(cfg, **e, resume=False, fast_fraction=cfg.fast_fraction, init_from="")
            print(f"\n===== {c.run_name} =====")
            run(c, ds, raw)


if __name__ == "__main__":
    main()
