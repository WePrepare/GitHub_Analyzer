"""Compatibility import for the shared model client."""
import sys

from gh_analyzer import model_client

sys.modules[__name__] = model_client
