"""Vercel entrypoint: the FastAPI dashboard (cloud mode). Locally use `uv run applykaro serve` instead."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from applykaro.web import app  # noqa: E402

__all__ = ["app"]
