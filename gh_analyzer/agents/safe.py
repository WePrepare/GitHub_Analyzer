"""Compatibility import for the shared redaction helpers."""
import sys

from gh_analyzer import redaction

sys.modules[__name__] = redaction
