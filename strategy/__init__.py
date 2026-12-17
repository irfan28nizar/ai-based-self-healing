"""Strategy selection for the digital twin (Phase 8, slices 8.4 to 8.6).

Pure and offline: no network code, no clocks, no randomness. Given a diagnosed fault class, it
simulates every candidate recovery strategy on a virtual clock using calibrated action models and
ranks them with a fixed, documented score (D23). It cannot approve or execute anything.
"""
from strategy.catalogue import CANDIDATES, FAULT_CLASSES, STRATEGIES, STRATEGY_DOCS  # noqa: F401
from strategy.classify import classify  # noqa: F401
from strategy.rank import RANKING_VERSION, WEIGHTS, rank  # noqa: F401
from strategy.simulate import Outcome, simulate  # noqa: F401
