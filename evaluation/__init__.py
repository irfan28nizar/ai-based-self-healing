"""Offline evaluation of diagnosis quality (Phase 7, slice 7.4).

Reads incident records (from the digital twin or an export of reviewed live
incidents) and scores them against ground truth. No network code lives here:
reviewed incidents arrive as a file exported from the incident recorder.
"""
EVALUATION_VERSION = "eval.v1"
BANNER = "SIMULATED OUTPUT - synthetic evaluation set built from the Phase 6 digital twin, not live incidents"
