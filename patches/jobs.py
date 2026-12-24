"""The patches app's periodic tasks (operations.jobs)."""
from operations.jobs import register_periodic

from .reader import run

register_periodic(run)
