"""FissionDB: native vector search and an HTTP client for the anchor service."""
from .client import Client, ServiceError

__version__ = '0.3.0.dev0'
__all__ = ['Client', 'ServiceError', 'AnchorIndex', 'AnchorBatchError', 'IdempotencyConflict', 'integer_backend',
           'TextIndex', 'TextBatchError', 'TextFilterTooBroad', 'reciprocal_rank_fusion',
           'LiveHybridIndex', 'LiveReceipt', 'LiveBackpressure', 'LiveConflict',
           'Collection', 'CascadeIndex', 'IndexMapping', 'SearchQuery', 'compile_query', 'search_collections',
           'AnchorSearchGroup', 'ShardSearchError']

def __getattr__(name):
    if name in ('AnchorSearchGroup', 'ShardSearchError'):
        from . import anchor_group
        return getattr(anchor_group, name)
    if name == 'search_collections':
        from .multi_search import search_collections
        return search_collections
    if name == 'Collection':
        from .collection import Collection
        return Collection
    if name == 'CascadeIndex':
        from .cascade import CascadeIndex
        return CascadeIndex
    if name == 'IndexMapping':
        from .mapping import IndexMapping
        return IndexMapping
    if name in ('SearchQuery', 'compile_query'):
        from . import query
        return getattr(query, name)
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
