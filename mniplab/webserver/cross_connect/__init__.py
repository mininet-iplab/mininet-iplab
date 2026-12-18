"""Cross-connects in the web tier: the Instructor's connections of External Interfaces, and their Uplinks.

The service owns the membership table and each Cross-connect's Uplinks. Two
modules watch the Uplinks, each given what it reads and answering what it found:
the ring guard (``ring_guard``) finds a ring an Uplink closed, and the counter
sampler (``sampler``) hears each far end and the addresses seen beyond it.
"""

from .service import CrossConnectService
from .uplinks import keepalive_loop
from .values import CrossConnectConflict, Member, PartialRemoval, Uplink

__all__ = ["CrossConnectConflict", "CrossConnectService", "Member", "PartialRemoval", "Uplink", "keepalive_loop"]
