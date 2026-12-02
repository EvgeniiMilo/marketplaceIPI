"""Архитектура ровно как в ml/colab/polyclothes_train.py (GarmentNet).

Отдельный файл, потому что torch/timm нужны только для .pt-бэкенда;
ONNX-бэкенд этот модуль не импортирует.
"""

from __future__ import annotations

import torch.nn as nn


class GarmentNet(nn.Module):
    def __init__(self, num_classes: int = 5, loss: str = "coral",
                 backbone: str = "convnext_tiny", drop: float = 0.2,
                 pretrained: bool = False):
        super().__init__()
        import timm  # noqa: PLC0415 - импорт внутри, чтобы не тянуть timm в ONNX-образ

        self.backbone = timm.create_model(backbone, pretrained=pretrained, num_classes=0)
        nf = self.backbone.num_features
        self.loss = loss
        self.drop = nn.Dropout(drop)
        self.cond = nn.Linear(nf, num_classes - 1 if loss == "coral" else num_classes)
        self.stains = nn.Linear(nf, 3)
        self.holes = nn.Linear(nf, 3)

    def forward(self, x):
        f = self.drop(self.backbone(x))
        return self.cond(f), self.stains(f), self.holes(f)
