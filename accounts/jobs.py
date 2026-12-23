"""The accounts app's periodic tasks (operations.jobs)."""
from operations.jobs import register_periodic

from .gate import end_expired

register_periodic(end_expired)
