"""Compatibility alias for the format-v2 campaign implementation."""

from __future__ import annotations

import sys

from heatstressbench.app.campaigns import v2

sys.modules[__name__] = v2
