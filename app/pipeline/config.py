"""Pipeline mode: the classic chain or the number-first chain.

The mode is stored in ``public.app_settings`` (``pipeline_mode``) and frozen in
each run manifest, so a run resumed tomorrow keeps the mode it was started
with. Values:

* ``legacy`` (A) — DINO for every photo, then OCR, HYBRID, arbitration.
* ``number_first`` (B, default) — use the plate numbers already in the
  database first: a photo whose number maps to one address with fingerprints
  skips DINO and gets a ``numbering`` override; only ambiguous photos go
  through DINO.
* ``dino_first_disputed`` (C, experimental) — DINO + HYBRID for every photo,
  fresh OCR only for disputed verdicts, then arbitration.
"""

from __future__ import annotations

from app import settings_store

PIPELINE_MODE_KEY = "pipeline_mode"
MODE_LEGACY = "legacy"
MODE_NUMBER_FIRST = "number_first"
MODE_DINO_FIRST_DISPUTED = "dino_first_disputed"
VALID_MODES = (MODE_LEGACY, MODE_NUMBER_FIRST, MODE_DINO_FIRST_DISPUTED)
DEFAULT_MODE = MODE_NUMBER_FIRST


def resolve_mode() -> str:
    """Current pipeline mode from settings (env-free, number_first by default)."""

    try:
        value = str(settings_store.get(PIPELINE_MODE_KEY, DEFAULT_MODE) or "")
    except Exception:  # noqa: BLE001 - the pipeline must start without a DB read
        value = DEFAULT_MODE

    return value if value in VALID_MODES else DEFAULT_MODE


def set_mode(value: object) -> str:
    """Persist the pipeline mode and return the normalised value."""

    mode = str(value or "").strip()

    if mode not in VALID_MODES:
        raise ValueError(f"unknown pipeline mode: {mode!r}")

    settings_store.set_value(PIPELINE_MODE_KEY, mode)
    return mode


def public_settings() -> dict:
    """Shape returned by the API to the Инспектор tab."""

    return {
        "mode": resolve_mode(),
        "modes": list(VALID_MODES),
        "default": DEFAULT_MODE,
    }
