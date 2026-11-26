# Collection mappings and search language

The mapping is a versioned contract for a collection's embeddings and fields.
It validates input before ingestion or search; it does not change an existing
index's encoding or automatically create its native columns. The service must
persist it when creating the collection and use it for every subsequent write.

```python
from fissiondb.mapping import IndexMapping

mapping = IndexMapping.from_dict({
    "version": 1,
    "vector": {"dimensions": 768, "model": "my-embedding-model-v1", "metric": "cosine"},
    "fields": {
        "body": {"type": "text", "required": True},
        "language": "keyword",
        "tags": {"type": "keyword", "multi": True},
        "revision": "int64",
        "price": "float64",
        "published_at": "timestamp",
        "enabled": "boolean",
    },
})
mapping.save("/data/articles/mapping.json")
```

`save` atomically creates the file and synchronizes it and its directory. Saving
an identical mapping again is idempotent; replacing a different mapping is
refused. `IndexMapping.load(path)` validates its version and rejects duplicate
JSON keys. Changing a stored type or embedding contract requires an explicit
rebuild; there is no implicit schema migration.

Dimensions are 1–1024 and the metric is currently cosine. The model identifier
must distinguish models or revisions that do not share an embedding space.
Equal dimensions alone do not make vector scores comparable.

Fields have these exact semantics:

| Type | Values and filtering |
| --- | --- |
| `text` | A string; included in the full-text body, not a metadata predicate |
| `keyword` | A string; equality, IN and EXISTS |
| `boolean` | JSON true/false only; equality, IN and EXISTS |
| `int64` | Exact signed 64-bit integers; equality, bounds and EXISTS |
| `float64` | Finite numbers; equality, bounds and EXISTS; integers that lose precision on conversion are rejected |
| `timestamp` | Zoned ISO-8601/datetime or signed integer UTC microseconds; equality, bounds and EXISTS |

Optional null or omitted fields are absent from search. A required field must be
present and non-null. Only keyword fields may declare `multi: true`; their
values must be lists, duplicate values are removed and an empty list is absent.
There are at most 32 fields, 256 values per keyword list and 1 MiB of canonical
JSON per document. Unknown fields and incompatible types fail explicitly.
Naive dates and fractional seconds beyond microsecond precision are rejected.

```python
text, metadata = mapping.prepare_document({
    "body": "A document", "language": "fr", "revision": 9007199254740993,
    "published_at": "2026-01-01T00:00:00Z", "enabled": True,
})
vector = mapping.validate_vector(embedding)
```

`prepare_document` joins text fields in sorted field-name order and returns the
remaining canonical metadata separately. `ordered_fields` supplies the exact
`TextIndex` declarations. Vector validation checks finite, nonzero float32
components without normalizing or generating an embedding. Binding a mapping
never implies that an unsupported backend can handle its field types: callers
must wire the exact ordered metadata implementation, not convert these values
to the legacy decimal-bucket filters.

## Search language

The first grammar has one source pattern and one search, optional AND filters,
and an optional result limit:

```sql
FROM "articles-*"
SEARCH HYBRID(text=:question, vector=:embedding)
WHERE language IN ("fr", "en")
  AND published_at >= :since
  AND enabled = true
LIMIT 10
```

```python
from fissiondb.query import compile_query, SearchQuery

query = compile_query(source, {
    "question": "battery recycling",
    "embedding": embedding,
    "since": "2026-01-01T00:00:00Z",
}, mapping=mapping)
request = query.to_dict()
# The same validation is available to JSON API callers:
query = SearchQuery.from_dict(request, mapping=mapping)
```

Modes are `VECTOR(vector=:v)`, `TEXT(text=:q)` and
`HYBRID(text=:q, vector=:v)`. Text is literal input for the existing BM25 API;
it is not an FTS or SQL program. Vectors are supplied as parameters, not encoded
as giant inline literals. Keywords are case-insensitive; field names and
parameter names are case-sensitive. Double-quoted strings follow JSON escaping.
Single-quoted strings use doubled apostrophes, as in `'l''index'`.

Predicates support `=`, `==`, `<`, `<=`, `>`, `>=`, `IN (...)`,
`IN :values` and `EXISTS(field)`. Conditions on the same numeric/date field are
combined, for example `price >= :low AND price < :high`. Repeating the same
comparison operator on one field is rejected rather than silently replacing an
earlier bound. Contradictory intervals match nothing. IN is currently restricted
to keyword/boolean fields. There is no OR, NOT, SQL, scripting, joins, regex,
mutation or implicit text embedding. Unsupported operators are errors.

Limits are 16 KiB of query source, 64 supplied parameters, 32 filter fields,
64 predicates, 256 IN values and 1–10000 returned hits (default 10). Missing or
unused parameters fail. Parameter binding is structural; a parameter's text
cannot introduce another query clause.

## Resolving index patterns

`index_pattern` is a name glob with `*` and `?`, never a filesystem path. The
catalog resolves it to a bounded fixed set of index names before execution.
`SearchQuery` does not resolve patterns, access files or execute a search.

For each resolved index, call `query.validated(index_mapping)` and verify the
mappings with `first_mapping.assert_compatible(other, mode=query.mode,
fields=query.where)`. Vector searches require the same dimensions, model and
metric. Filtered fields must have compatible types; text searches must use the
same mapped text fields. These checks alone do not make independently computed
BM25 scores comparable: multi-index BM25 still needs the engine's common corpus
statistics before pruning and ranking.

The returned query exposes `index_pattern`, `mode`, `text`, `vector`, `where`
and `top_k`. `to_dict()` returns a detached JSON-compatible object, using exact
integer timestamps/int64 values. Consumers that use JavaScript must preserve
large integers when transporting raw JSON rather than passing them through a
lossy IEEE-754 Number roundtrip.
