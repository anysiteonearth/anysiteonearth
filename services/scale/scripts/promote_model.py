"""Atomically promote a training output under the shared Scale model registry."""

from __future__ import annotations

import argparse
from pathlib import Path

from scale.model_promotion import promote


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("registry", type=Path)
    parser.add_argument("version")
    arguments = parser.parse_args()
    promote(arguments.registry, arguments.version)
