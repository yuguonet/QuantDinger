# -*- coding: utf-8 -*-
"""prediction：只读资产卡，汇总 prediction_contract v2 口径。"""
from __future__ import annotations

from typing import Any, Dict


def snapshot() -> Dict[str, Any]:
    try:
        from ...chain.prediction_contract import (CALIBRATED, CONTRACT_VERSION,
                                                  DIRECTION_TARGETS, PROBABILITY_SOURCES,
                                                  SNAPSHOT_VERSION)
        return {"ok": True, "contract_version": CONTRACT_VERSION,
                "snapshot_version": SNAPSHOT_VERSION,
                "probability_sources": sorted(PROBABILITY_SOURCES),
                "direction_targets": sorted(DIRECTION_TARGETS),
                "calibrated_source": CALIBRATED}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}