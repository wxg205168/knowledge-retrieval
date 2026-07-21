# -*- coding: utf-8 -*-
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class CollectionNameResolver:
    domain: str

    def for_level(self, level: str) -> str:
        level = (level or "").strip().lower()
        return f"{self.domain}_{level}_store"

    def for_type(self, type_name: str) -> str:
        return self.for_level(type_name)