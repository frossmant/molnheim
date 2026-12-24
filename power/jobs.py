"""The power app's periodic task (operations.jobs)."""
from operations.jobs import register_periodic

from .order import run

register_periodic(run)
