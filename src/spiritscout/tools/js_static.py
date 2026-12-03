"""本地 JavaScript 语法树取证；只求值可证明的常量，不运行脚本。"""
from __future__ import annotations

import ast
import re
from typing import Any

import tree_sitter_javascript
from tree_sitter import Language, Node, Parser

_LANGUAGE = Language(tree_sitter_javascript.language())
_SCOPES = {'program', 'statement_block', 'function_declaration', 'function_expression',
           'arrow_function', 'method_definition', 'catch_clause'}
_METHODS = {'get', 'post', 'put', 'patch', 'delete', 'head', 'options'}
_UNKNOWN = object()
_LIMIT = 1000
_AST_BYTES = 256 * 1024


def _large_source(source: str) -> dict[str, Any]:
    """大 bundle 保留低成本候选，明确不具备 AST 的作用域/方法证据。"""
    hints = []
    pattern = r'''\b(fetch|axios\.(?:get|post|put|patch|delete|head|options))\s*\(\s*(["'])([^"'\n]+)\2'''
    for match in re.finditer(pattern, source):
        hints.append({'route': match.group(3), 'method': 'UNKNOWN',
                      'source': 'fetch' if match.group(1) == 'fetch' else 'axios',
                      'resolved': False, 'param_locations': {}})
        if len(hints) >= _LIMIT:
            break
    routes = sorted(set(re.findall(r'''["'](/api/[^"'\s]+)["']''', source)))[:_LIMIT]
    return {'endpoint_hints': hints, 'routes': routes, 'static_analysis': {
        'parser': 'literal_fallback', 'version': 1, 'partial': True,
        'reason': 'source_size_limit', 'syntax_errors': None,
        'call_limit_reached': len(hints) == _LIMIT, 'unresolved_calls': len(hints)}}


def requests(source: str) -> dict[str, Any]:
    """输出调用位置、参数名与未解析表达式；树和源码不进入常驻缓存。"""
    encoded = source.encode('utf-8')
    if len(encoded) > _AST_BYTES:
        return _large_source(source)
    tree = Parser(_LANGUAGE).parse(encoded)
    bindings: dict[int, dict[str, Any]] = {}
    scopes: dict[int, int | None] = {}
    scope_types: dict[int, str] = {}
    mutations: list[tuple[int, str]] = []
    calls: list[tuple[Node, int]] = []
    literals: list[Node] = []

    def text(node: Node | None) -> str:
        return encoded[node.start_byte:node.end_byte].decode('utf-8') if node else ''

    def bind(scope: int, name: str, value: Any) -> None:
        values = bindings[scope]
        values[name] = _UNKNOWN if name in values else value

    stack = [(tree.root_node, None)]
    while stack:
        node, scope = stack.pop()
        if node.type in _SCOPES:
            parent = scope
            scope = node.id
            scopes[scope], bindings[scope] = parent, {}
            scope_types[scope] = node.type
            if node.type in {'function_declaration', 'function_expression'}:
                name = node.child_by_field_name('name')
                if name and parent is not None:
                    bind(parent if node.type == 'function_declaration' else scope, text(name), _UNKNOWN)
            params = node.child_by_field_name('parameters') or node.child_by_field_name('parameter')
            if params:
                pending = [params]
                while pending:
                    param = pending.pop()
                    if param.type in {'identifier', 'shorthand_property_identifier_pattern'}:
                        bind(scope, text(param), _UNKNOWN)
                    pending.extend(param.named_children)
        if scope is None:
            continue
        if node.type == 'variable_declarator':
            owner = scope
            if node.parent and node.parent.children[0].type == 'var':
                while scope_types[owner] == 'statement_block' and scopes[owner] is not None:
                    owner = scopes[owner]
            name = node.child_by_field_name('name')
            if name and name.type == 'identifier':
                const = node.parent and node.parent.children[0].type == 'const'
                bind(owner, text(name), (node.child_by_field_name('value'), scope) if const else _UNKNOWN)
            elif name:
                pending = [name]
                while pending:
                    part = pending.pop()
                    if part.type in {'identifier', 'shorthand_property_identifier_pattern'}:
                        bind(owner, text(part), _UNKNOWN)
                    pending.extend(part.named_children)
        elif node.type == 'import_statement':
            module = node.child_by_field_name('source')
            clause = next((c for c in node.named_children if c.type == 'import_clause'), None)
            if clause:
                for child in clause.named_children:
                    if child.type == 'identifier':
                        bind(scope, text(child), 'axios' if text(module) in {'"axios"', "'axios'"} else _UNKNOWN)
                    else:
                        pending = [child]
                        while pending:
                            part = pending.pop()
                            if part.type == 'identifier':
                                bind(scope, text(part), _UNKNOWN)
                            pending.extend(part.named_children)
        elif node.type in {'assignment_expression', 'augmented_assignment_expression', 'update_expression'}:
            target = node.child_by_field_name('left') or node.child_by_field_name('argument')
            while target and target.type in {'member_expression', 'subscript_expression'}:
                target = target.child_by_field_name('object')
            if target and target.type == 'identifier':
                mutations.append((scope, text(target)))
        elif node.type == 'call_expression':
            calls.append((node, scope))
        elif node.type == 'string' and node.parent and node.parent.type not in {'binary_expression', 'pair'}:
            literals.append(node)
        stack.extend((child, scope) for child in reversed(node.named_children))

    def lookup(scope: int, name: str) -> tuple[Any, int | None]:
        current: int | None = scope
        while current is not None:
            if name in bindings[current]:
                return bindings[current][name], current
            current = scopes[current]
        return _UNKNOWN, None

    for scope, name in mutations:
        binding, owner = lookup(scope, name)
        seen = set()
        while owner is not None and (owner, name) not in seen:
            seen.add((owner, name))
            bindings[owner][name] = _UNKNOWN
            if not isinstance(binding, tuple) or binding[0] is None or binding[0].type != 'identifier':
                break
            name = text(binding[0])
            binding, owner = lookup(binding[1], name)

    def value(node: Node | None, scope: int, seen: frozenset = frozenset(), depth: int = 0) -> Any:
        if node is None or node.has_error or depth > 24 or len(seen) > 16:
            return _UNKNOWN
        if node.type in {'identifier', 'shorthand_property_identifier'}:
            name = text(node)
            binding, owner = lookup(scope, name)
            key = (owner, name)
            if key in seen or not isinstance(binding, tuple):
                return _UNKNOWN
            target, target_scope = binding
            if target is not None and target.start_byte >= node.start_byte:
                return _UNKNOWN
            return value(target, target_scope, seen | {key}, depth + 1)
        if node.type == 'string':
            try:
                result = ast.literal_eval(text(node))
                if isinstance(result, str):
                    result.encode('utf-8')
                    return result
                return _UNKNOWN
            except (SyntaxError, ValueError, UnicodeEncodeError):
                return _UNKNOWN
        if node.type == 'template_string':
            parts = []
            for child in node.named_children:
                part = value(child.named_children[0], scope, seen, depth + 1) if child.type == 'template_substitution' else text(child)
                if not isinstance(part, str):
                    return _UNKNOWN
                parts.append(part)
            return ''.join(parts) if '\\' not in text(node) else _UNKNOWN
        if node.type == 'binary_expression' and text(node.child_by_field_name('operator')) == '+':
            left = value(node.child_by_field_name('left'), scope, seen, depth + 1)
            right = value(node.child_by_field_name('right'), scope, seen, depth + 1)
            return left + right if isinstance(left, str) and isinstance(right, str) else _UNKNOWN
        if node.type == 'parenthesized_expression' and node.named_children:
            return value(node.named_children[0], scope, seen, depth + 1)
        if node.type == 'object':
            result: dict[str, Any] = {}
            for child in node.named_children:
                if child.type == 'pair':
                    key = child.child_by_field_name('key')
                    if key and key.type == 'computed_property_name':
                        return _UNKNOWN
                    name = value(key, scope, seen, depth + 1) if key and key.type == 'string' else text(key)
                    if not isinstance(name, str):
                        return _UNKNOWN
                    result[name] = value(child.child_by_field_name('value'), scope, seen, depth + 1)
                elif child.type == 'shorthand_property_identifier':
                    result[text(child)] = value(child, scope, seen, depth + 1)
                elif child.type != 'comment':
                    # 展开属性可能覆盖 method/url；不能把前面的字面量当最终值。
                    return _UNKNOWN
            return result
        if node.type == 'call_expression' and text(node.child_by_field_name('function')) == 'JSON.stringify':
            args = node.child_by_field_name('arguments')
            return value(args.named_children[0], scope, seen, depth + 1) if args and args.named_children else _UNKNOWN
        return _UNKNOWN

    def axios(node: Node | None, scope: int, seen: frozenset = frozenset(), depth: int = 0) -> Any:
        if node is None or depth > 24 or len(seen) > 16:
            return _UNKNOWN
        if node.type == 'identifier':
            name = text(node)
            binding, owner = lookup(scope, name)
            if binding == 'axios' or owner is None and name == 'axios':
                return {}
            key = (owner, name)
            if isinstance(binding, tuple) and key not in seen:
                target, target_scope = binding
                if target is not None and target.start_byte < node.start_byte:
                    return axios(target, target_scope, seen | {key}, depth + 1)
        if node.type == 'call_expression':
            fn = node.child_by_field_name('function')
            if fn and fn.type == 'member_expression' and text(fn.child_by_field_name('property')) == 'create':
                defaults = axios(fn.child_by_field_name('object'), scope, seen, depth + 1)
                if isinstance(defaults, dict):
                    args = node.child_by_field_name('arguments')
                    options = value(args.named_children[0], scope) if args and args.named_children else {}
                    return {**defaults, **options} if isinstance(options, dict) else _UNKNOWN
        return _UNKNOWN

    hints = []
    for call, scope in calls:
        fn = call.child_by_field_name('function')
        arg_node = call.child_by_field_name('arguments')
        args = [child for child in arg_node.named_children if child.type != 'comment'] if arg_node else []
        kind, method, route, config, payload = '', 'UNKNOWN', _UNKNOWN, {}, _UNKNOWN
        is_fetch = fn and fn.type == 'identifier' and text(fn) == 'fetch' and lookup(scope, 'fetch')[1] is None
        if fn and fn.type == 'member_expression' and text(fn.child_by_field_name('property')) == 'fetch':
            receiver = text(fn.child_by_field_name('object'))
            is_fetch = receiver in {'window', 'globalThis', 'self'} and lookup(scope, receiver)[1] is None
        if is_fetch:
            kind = 'fetch'
            route = value(args[0], scope) if args else _UNKNOWN
            config = value(args[1], scope) if len(args) > 1 else {}
            method = str(config.get('method', 'GET')).upper() if isinstance(config, dict) else 'UNKNOWN'
            payload = config.get('body', _UNKNOWN) if isinstance(config, dict) else _UNKNOWN
        else:
            obj = fn.child_by_field_name('object') if fn and fn.type == 'member_expression' else fn
            defaults = axios(obj, scope)
            prop = text(fn.child_by_field_name('property')) if fn and fn.type == 'member_expression' else ''
            if not isinstance(defaults, dict) or prop and prop not in _METHODS | {'request'}:
                continue
            kind = 'axios'
            if prop in _METHODS:
                method = prop.upper()
                route = value(args[0], scope) if args else _UNKNOWN
                body = prop in {'post', 'put', 'patch'}
                payload = value(args[1], scope) if body and len(args) > 1 else _UNKNOWN
                index = 2 if body else 1
                config = value(args[index], scope) if len(args) > index else {}
            else:
                first = value(args[0], scope) if args else _UNKNOWN
                config = (value(args[1], scope) if len(args) > 1 else {}) if isinstance(first, str) else first
                if isinstance(config, dict):
                    route = first if isinstance(first, str) else config.get('url', _UNKNOWN)
                    method = str(config.get('method', defaults.get('method', 'GET'))).upper()
                    payload = config.get('data', _UNKNOWN)
            base = config.get('baseURL', defaults.get('baseURL', '')) if isinstance(config, dict) else _UNKNOWN
            if isinstance(route, str) and not route.startswith(('http://', 'https://', '//')):
                route = base.rstrip('/') + '/' + route.lstrip('/') if isinstance(base, str) and base else route if base == '' else _UNKNOWN
        locations = {}
        if isinstance(config, dict):
            for field, location in (('params', 'query'), ('headers', 'header')):
                if isinstance(config.get(field), dict):
                    locations.update({k: location for k in config[field]})
        if isinstance(payload, dict):
            locations.update({k: 'json' for k in payload})
        if method not in {m.upper() for m in _METHODS}:
            method = 'UNKNOWN'
        hints.append({'route': route if isinstance(route, str) else '', 'method': method,
                      'source': kind, 'expression': text(call)[:500],
                      'line': call.start_point.row + 1, 'column': call.start_point.column + 1,
                      'location_source': 'redacted_source',
                      'param_locations': locations, 'resolved': isinstance(route, str)})
        if len(hints) >= _LIMIT:
            break
    routes = {h['route'] for h in hints if h['route'].startswith('/api/')}
    for node in literals:
        route = value(node, tree.root_node.id)
        if isinstance(route, str) and route.startswith('/api/'):
            routes.add(route)
    result = {'endpoint_hints': hints, 'routes': sorted(routes), 'static_analysis': {
        'parser': 'tree-sitter-javascript', 'version': 1,
        'scope': 'fetch/axios 静态调用；动态封装仍需按源码核对',
        'partial': tree.root_node.has_error or len(hints) == _LIMIT,
        'syntax_errors': tree.root_node.has_error, 'call_limit_reached': len(hints) == _LIMIT,
        'unresolved_calls': sum(not h['resolved'] or h['method'] == 'UNKNOWN' for h in hints)}}
    # 局部递归闭包形成引用环；主动断开其节点容器，避免树等到下一次 GC 才释放。
    bindings.clear()
    calls.clear()
    literals.clear()
    return result
