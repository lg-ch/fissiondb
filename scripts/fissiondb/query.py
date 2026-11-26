"""A small parameterized search language that compiles to the public query object.

Grammar (keywords are case-insensitive)::

    FROM "articles-*" SEARCH HYBRID(text=:q, vector=:v)
    WHERE language = "fr" AND published_at >= :since
    LIMIT 10

VECTOR requires vector; TEXT requires text; HYBRID requires both. WHERE supports
AND, =, ==, <, <=, >, >=, IN (...) and EXISTS(field). There is no SQL execution,
implicit embedding, OR, NOT, joins, scripting, file access or mutation language.
Every target index must validate the result against its own IndexMapping before
execution. A pattern is resolved by the catalog, not by this parser.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import copy
import json
import math
import re

from .mapping import IndexMapping, validate_index_pattern

_MAX_SOURCE = 16 * 1024
_MAX_TOKENS = 2048
_MAX_PREDICATES = 64
_IDENTIFIER = re.compile(r'[A-Za-z_][A-Za-z0-9_-]{0,127}')
_NUMBER = re.compile(r'-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?')
_OPERATORS = {'=': 'eq', '==': 'eq', '>': 'gt', '>=': 'gte', '<': 'lt', '<=': 'lte'}


class QuerySyntaxError(ValueError):
    def __init__(self, message, position):
        self.position = position
        super().__init__(f'{message} at character {position + 1}')


@dataclass(frozen=True)
class SearchQuery:
    index_pattern: str
    mode: str
    text: str | None
    vector: tuple | None
    where: dict
    top_k: int = 10

    def to_dict(self):
        result = {'index_pattern': self.index_pattern, 'mode': self.mode,
                  'where': copy.deepcopy(self.where), 'top_k': self.top_k}
        if self.text is not None:
            result['text'] = self.text
        if self.vector is not None:
            result['vector'] = list(self.vector)
        return result

    def validated(self, mapping):
        """Revalidate against one resolved index before using its native handles."""
        if not isinstance(mapping, IndexMapping):
            raise TypeError('Expected IndexMapping')
        query = SearchQuery.from_dict(self.to_dict())
        if query.mode != 'vector' and not mapping.text_fields:
            raise ValueError('TEXT/HYBRID search requires a mapped text field')
        vector = None if query.vector is None else mapping.validate_vector(query.vector)
        return SearchQuery(query.index_pattern, query.mode, query.text, vector,
                           mapping.validate_where(query.where), query.top_k)

    @classmethod
    def from_dict(cls, value, *, mapping=None):
        """Validate the JSON form with the same limits as the search language."""
        if not isinstance(value, Mapping) or set(value) - {'index_pattern', 'mode', 'text', 'vector', 'where', 'top_k'}:
            raise ValueError('Invalid search query object')
        pattern = validate_index_pattern(value.get('index_pattern'))
        mode = value.get('mode')
        if mode not in ('vector', 'text', 'hybrid'):
            raise ValueError('mode must be vector, text or hybrid')
        expected = {'text'} if mode == 'text' else {'vector'} if mode == 'vector' else {'text', 'vector'}
        present = {'text', 'vector'} & set(value)
        if present != expected:
            raise ValueError('Search arguments do not match mode ' + mode)
        text = value.get('text')
        if 'text' in expected:
            if not isinstance(text, str) or not text.strip() or len(text) > 4096 or '\x00' in text:
                raise ValueError('text must contain 1..4096 characters without NUL')
        vector = None
        if 'vector' in expected:
            raw = value['vector']
            if mapping is not None:
                vector = mapping.validate_vector(raw)
            else:
                try:
                    size = len(raw)
                except TypeError:
                    raise ValueError('vector must be a numeric sequence') from None
                # Validation only; this model name is never used for execution.
                vector = IndexMapping(size, '<unbound-query>').validate_vector(raw)
        top_k = value.get('top_k', 10)
        if type(top_k) is not int or not 1 <= top_k <= 10000:
            raise ValueError('top_k must be an integer in 1..10000')
        where = _unbound_where(value.get('where', {}))
        result = cls(pattern, mode, text, vector, where, top_k)
        return result.validated(mapping) if mapping is not None else result


def _unbound_scalar(value):
    if value is None or type(value) not in (str, bool, int, float):
        raise ValueError('A filter value must be a non-null JSON scalar')
    if isinstance(value, str) and (len(value) > 4096 or '\x00' in value or '\x01' in value):
        raise ValueError('Filter strings are limited to 4096 characters without NUL/control-1')
    if type(value) is int and not -(1 << 63) <= value < (1 << 63):
        raise ValueError('Filter integer is outside signed int64')
    if type(value) is float and not math.isfinite(value):
        raise ValueError('Filter number must be finite')
    return value


def _unbound_where(where):
    if not isinstance(where, Mapping) or len(where) > 32:
        raise ValueError('where must have at most 32 fields')
    result = {}
    predicates = 0
    for field, condition in where.items():
        if not isinstance(field, str) or not _IDENTIFIER.fullmatch(field):
            raise ValueError('Invalid filter field name')
        if not isinstance(condition, Mapping):
            condition = {'in': condition} if isinstance(condition, (tuple, list)) else {'eq': condition}
        predicates += len(condition)
        if len(condition) > 8 or predicates > _MAX_PREDICATES:
            raise ValueError('Too many filter predicates')
        clean = {}
        for op, value in condition.items():
            op = _OPERATORS.get(op, op)
            if op in clean:
                raise ValueError('Repeated filter operator')
            if op in ('eq', 'gt', 'gte', 'lt', 'lte'):
                clean[op] = _unbound_scalar(value)
            elif op in ('in', 'range'):
                if not isinstance(value, (list, tuple)) or len(value) > 256 or (op == 'range' and len(value) != 2):
                    raise ValueError('IN accepts at most 256 values; range requires two bounds')
                clean[op] = [_unbound_scalar(item) for item in value]
            elif op == 'exists' and value is True and len(condition) == 1:
                clean[op] = True
            else:
                raise ValueError('Unsupported filter operator: ' + str(op))
        result[field] = clean
    return result


@dataclass(frozen=True)
class _Token:
    kind: str
    value: object
    start: int


def _tokens(source):
    if not isinstance(source, str) or len(source.encode('utf-8')) > _MAX_SOURCE:
        raise ValueError('Query text must be a string of at most 16 KiB')
    out = []
    at = 0
    while at < len(source):
        if source[at].isspace():
            at += 1
            continue
        start = at
        char = source[at]
        if char == '"':
            try:
                value, count = json.JSONDecoder().raw_decode(source[at:])
            except json.JSONDecodeError:
                raise QuerySyntaxError('Invalid quoted string', at) from None
            if not isinstance(value, str):
                raise QuerySyntaxError('Expected a quoted string', at)
            at += count
            token = _Token('string', value, start)
        elif char == "'":
            at += 1
            parts = []
            while at < len(source):
                if source[at] == "'":
                    if at + 1 < len(source) and source[at + 1] == "'":
                        parts.append("'")
                        at += 2
                        continue
                    at += 1
                    break
                if ord(source[at]) < 32:
                    raise QuerySyntaxError('Control characters need a JSON quoted string', at)
                parts.append(source[at])
                at += 1
            else:
                raise QuerySyntaxError('Unterminated quoted string', start)
            token = _Token('string', ''.join(parts), start)
        elif char == ':':
            match = _IDENTIFIER.match(source, at + 1)
            if not match:
                raise QuerySyntaxError('Expected a parameter name', at)
            at = match.end()
            token = _Token('parameter', match[0], start)
        elif char in '(),':
            at += 1
            token = _Token(char, char, start)
        elif char in '<>=':
            at += 1
            if at < len(source) and source[at] == '=':
                at += 1
            token = _Token('operator', source[start:at], start)
        elif char == '-' or char.isdigit():
            match = _NUMBER.match(source, at)
            if not match:
                raise QuerySyntaxError('Invalid number', at)
            at = match.end()
            spelling = match[0]
            try:
                number = float(spelling) if any(c in spelling for c in '.eE') else int(spelling)
            except ValueError:
                raise QuerySyntaxError('Invalid number', start) from None
            token = _Token('number', _unbound_scalar(number), start)
        else:
            match = _IDENTIFIER.match(source, at)
            if not match:
                raise QuerySyntaxError('Unexpected character', at)
            at = match.end()
            token = _Token('word', match[0], start)
        out.append(token)
        if len(out) > _MAX_TOKENS:
            raise ValueError('Query contains too many tokens')
    out.append(_Token('end', None, len(source)))
    return out


class _Parser:
    def __init__(self, source, parameters):
        self.tokens = _tokens(source)
        self.at = 0
        if not isinstance(parameters, Mapping) or len(parameters) > 64:
            raise ValueError('parameters must be an object with at most 64 entries')
        if any(not isinstance(k, str) or not _IDENTIFIER.fullmatch(k) for k in parameters):
            raise ValueError('Invalid parameter name')
        self.parameters = parameters
        self.used = set()

    @property
    def current(self):
        return self.tokens[self.at]

    def accept(self, kind, value=None):
        token = self.current
        if token.kind != kind or (value is not None and str(token.value).upper() != value):
            return None
        self.at += 1
        return token

    def require(self, kind, value=None):
        token = self.accept(kind, value)
        if token is None:
            raise QuerySyntaxError('Expected ' + (value or kind), self.current.start)
        return token

    def value(self, *, scalar=True):
        token = self.current
        if self.accept('parameter'):
            if token.value not in self.parameters:
                raise QuerySyntaxError('Missing parameter :' + token.value, token.start)
            self.used.add(token.value)
            value = self.parameters[token.value]
        elif self.accept('string') or self.accept('number'):
            value = token.value
        elif token.kind == 'word' and str(token.value).upper() in ('TRUE', 'FALSE'):
            self.at += 1
            value = str(token.value).upper() == 'TRUE'
        else:
            raise QuerySyntaxError('Expected a literal or :parameter', token.start)
        return _unbound_scalar(value) if scalar else value

    def predicates(self):
        where = {}
        count = 0
        while True:
            count += 1
            if count > _MAX_PREDICATES:
                raise ValueError('At most 64 predicates are supported')
            if (self.current.kind == 'word' and str(self.current.value).upper() == 'EXISTS'
                    and self.tokens[self.at + 1].kind == '('):
                self.at += 1
                self.require('(')
                field = self.require('word').value
                self.require(')')
                op, value = 'exists', True
            else:
                field = self.require('word').value
                if self.accept('word', 'IN'):
                    if self.current.kind == 'parameter':
                        value = self.value(scalar=False)
                    else:
                        self.require('(')
                        value = []
                        if self.current.kind != ')':
                            while True:
                                value.append(self.value())
                                if len(value) > 256:
                                    raise ValueError('IN accepts at most 256 values')
                                if not self.accept(','):
                                    break
                        self.require(')')
                    op = 'in'
                else:
                    token = self.require('operator')
                    if token.value not in _OPERATORS:
                        raise QuerySyntaxError('Unsupported comparison', token.start)
                    op, value = _OPERATORS[token.value], self.value()
            conditions = where.setdefault(field, {})
            if op in conditions:
                raise QuerySyntaxError('Repeated comparison for field ' + field, self.current.start)
            conditions[op] = value
            if not self.accept('word', 'AND'):
                break
        return _unbound_where(where)

    def parse(self):
        self.require('word', 'FROM')
        pattern = self.value()
        self.require('word', 'SEARCH')
        mode_token = self.require('word')
        mode = str(mode_token.value).lower()
        if mode not in ('vector', 'text', 'hybrid'):
            raise QuerySyntaxError('Expected VECTOR, TEXT or HYBRID', mode_token.start)
        self.require('(')
        arguments = {}
        if self.current.kind != ')':
            while True:
                name = str(self.require('word').value).lower()
                if name not in ('text', 'vector') or name in arguments:
                    raise QuerySyntaxError('Unknown or repeated search argument', self.current.start)
                self.require('operator', '=')
                arguments[name] = self.value(scalar=False)
                if not self.accept(','):
                    break
        self.require(')')
        where = self.predicates() if self.accept('word', 'WHERE') else {}
        top_k = 10
        if self.accept('word', 'LIMIT'):
            top_k = self.value()
        self.require('end')
        if set(self.parameters) - self.used:
            raise ValueError('Unused query parameter: ' + next(iter(set(self.parameters) - self.used)))
        return SearchQuery.from_dict(dict(index_pattern=pattern, mode=mode,
                                          where=where, top_k=top_k, **arguments))


def compile_query(source, parameters=None, *, mapping=None):
    """Parse a read-only query, bind parameters and optionally apply one mapping.

    Binding is structural: parameter strings can never introduce operators or
    index patterns outside their declared argument. Missing/unused parameters,
    unsupported clauses and incompatible field types fail before any search.
    """
    query = _Parser(source, {} if parameters is None else parameters).parse()
    return query.validated(mapping) if mapping is not None else query


def compile_filter(source, parameters=None, *, mapping=None):
    """Compile a bounded AND predicate fragment, with an optional WHERE prefix.

    This reuses the search tokenizer, parameter binding and predicate parser.
    No FROM/SEARCH/LIMIT clause or executable SQL is accepted. An empty fragment
    is an unfiltered request; supplied but unused parameters remain errors.
    """
    parser = _Parser(source, {} if parameters is None else parameters)
    prefixed = parser.accept('word', 'WHERE')
    where = {} if parser.current.kind == 'end' and not prefixed else parser.predicates()
    parser.require('end')
    if set(parser.parameters) - parser.used:
        raise ValueError('Unused query parameter: ' + next(iter(set(parser.parameters) - parser.used)))
    if mapping is not None:
        if not isinstance(mapping, IndexMapping):
            raise TypeError('Expected IndexMapping')
        return mapping.validate_where(where)
    return where
