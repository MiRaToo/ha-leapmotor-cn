"""Load the shared integration modules without importing Home Assistant's entry point.

All modules use relative imports. One source tree keeps the car client, ledger,
archive and phone contract identical in both hosts.
"""
from pathlib import Path

__path__ = [str(Path(__file__).resolve().parents[2] / "custom_components" / "leapmotor")]
