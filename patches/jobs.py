"""The patches app's periodic tasks (operations.jobs)."""
from operations.jobs import register_periodic

from . import install  # noqa: F401  registers its job
from .reader import run

register_periodic(run)
