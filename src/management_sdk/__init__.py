"""Dependency-free TCP and UDP management of the current application through Apps."""
from .client import ManagementClient, ManagementError

__all__ = ["ManagementClient", "ManagementError"]
__version__ = "0.9.0"
