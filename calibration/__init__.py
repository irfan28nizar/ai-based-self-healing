"""Calibration of the twin's action models from live runs (Phase 8, slice 8.6).

``live_runs`` talks to the running stack and writes ``measurements.json``; ``fit`` is pure and turns
those measurements into ``strategy/calibration.json`` and a consistency report. The ``strategy``
package never imports this one.
"""
