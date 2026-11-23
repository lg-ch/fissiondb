"""FissionDB: native vector search and an HTTP client for the anchor service."""
from .client import Client, ServiceError

__version__ = '0.3.0.dev0'
__all__ = ['Client', 'ServiceError', 'AnchorIndex', 'AnchorBatchError', 'IdempotencyConflict', 'integer_backend',
           'TextIndex', 'TextBatchError', 'TextFilterTooBroad', 'reciprocal_rank_fusion',
           'LiveHybridIndex', 'LiveReceipt', 'LiveBackpressure', 'LiveConflict']

def __getattr__(name):
    if name in ('LiveHybridIndex', 'LiveReceipt', 'LiveBackpressure', 'LiveConflict'):
        from . import live_hybrid
        value = getattr(live_hybrid, name)
        globals()[name] = value
        return value
    if name in ('TextIndex', 'TextBatchError', 'TextFilterTooBroad', 'reciprocal_rank_fusion'):
        from . import text
        value = getattr(text, name)
        globals()[name] = value
        return value
    if name in ('AnchorIndex', 'AnchorBatchError', 'IdempotencyConflict', 'integer_backend'):
        from . import anchors
        value = getattr(anchors, name)
        globals()[name] = value
        return value
    raise AttributeError(name)
