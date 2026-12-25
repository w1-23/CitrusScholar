"""Candidate collection extension point for a future corpus provider."""


async def record_candidates(payload, *, read=False):
    """Keep research call sites compatible while no provider is configured."""
    return None
