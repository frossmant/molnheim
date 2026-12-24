"""The patches app's periodic tasks (operations.jobs)."""
from operations.jobs import register_periodic

from . import install  # noqa: F401  registers its job
from . import plans
from .reader import run

register_periodic(run)
register_periodic(plans.run)
