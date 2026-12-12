"""DreamCompiler core: profile-guided specialisation for a toy Python subset.

The user source is never passed to ``eval``/``exec``.  It is parsed with
:mod:`ast`, validated against the restricted subset in ``CONTRACT.md`` and
executed by the tree-walking interpreter in this module.  After enough calls
(or on ``specialise(force=True)``) a specialised copy of the AST is built
with constant folding, branch pruning, type specialisation and inline
caches, each protected by guards.  A guard failure deopts that call to the
generic interpreter; repeated deopts roll the function back to generic
until ``reset()``.

Honesty note: this is a research example of profile-guided specialisation,
not a production JIT.  Execution stays interpreter-bound.
"""

from __future__ import annotations

import ast
import copy
import math
import operator
from collections import Counter

__all__ = ["DreamFunction", "compile_function"]

_WHITELISTED_BUILTINS = {
    "abs": abs,
    "min": min,
    "max": max,
    "len": len,
    "range": range,
    "int": int,
    "float": float,
    "str": str,
    "bool": bool,
}

_BIN_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}

_INPLACE_OPS = {
    ast.Add: operator.iadd,
    ast.Sub: operator.isub,
    ast.Mult: operator.imul,
    ast.Div: operator.itruediv,
    ast.FloorDiv: operator.ifloordiv,
    ast.Mod: operator.imod,
    ast.Pow: operator.ipow,
}

_SCALAR_TYPES = (int, float, str, bool, type(None))
_PLAIN_TYPES = (
    int, float, str, bool, type(None), list, dict, tuple, set, frozenset,
    range, bytes, bytearray,
)
_PLAIN_CONTAINER_TYPES = (list, dict, tuple, str)

# Safety caps so a single operation cannot allocate unbounded memory before
# the step limit gets a chance to fire.  These are far above anything the
# toy subset is meant for; exceeding them raises RuntimeError.
_MAX_POW_BITS = 1_000_000
_MAX_REPEAT_LEN = 10_000_000
_MAX_FOLDED_STR = 1_000
_MAX_FOLDED_INT_BITS = 10_000

_UNBOUND = object()


class _Deopt(Exception):
    """Internal: a site guard failed; rerun this call generically."""


class _Return(Exception):
    __slots__ = ("value",)

    def __init__(self, value):
        self.value = value


class _Break(Exception):
    pass


class _Continue(Exception):
    pass


def _is_dunder(name):
    return name.startswith("__")


def _check_binop_size(op_type, left, right):
    """Reject operations that would allocate absurd amounts of memory."""
    if op_type is ast.Pow:
        if type(left) in (int, bool) and type(right) in (int, bool):
            if right > 0 and left not in (-1, 0, 1):
                if right * max(1, abs(int(left)).bit_length()) > _MAX_POW_BITS:
                    raise RuntimeError("exponentiation result too large")
    elif op_type is ast.Mult:
        for seq, count in ((left, right), (right, left)):
            if type(seq) in (str, list, tuple, bytes, bytearray) and type(count) in (int, bool):
                if count > 0 and len(seq) * count > _MAX_REPEAT_LEN:
                    raise RuntimeError("sequence repetition result too large")


# ---------------------------------------------------------------------------
# Validation of the restricted subset
# ---------------------------------------------------------------------------

class _Validator:
    """Validate one function definition against the restricted subset.

    Raises ValueError for anything outside the subset, including in dead
    code.  Also collects locals, referenced names, mutation presence and
    annotates branch/subscript nodes for the profiler.
    """

    def __init__(self, site_counter, branch_counter):
        self.assigned = []          # ordered assigned names (excl. params)
        self.assigned_set = set()
        self.referenced = set()     # names loaded
        self.has_mutation = False   # subscript assign / augmented assign
        self.has_subscript_mutation = False
        self.augassign_names = set()
        self.alias_pairs = []       # (target, source) simple name aliases
        self.shadowed_builtin_call = False
        self._site_counter = site_counter  # list[int] shared across defs
        self._branch_counter = branch_counter

    # -- helpers ---------------------------------------------------------
    def _fail(self, node, what):
        line = getattr(node, "lineno", "?")
        raise ValueError(f"unsupported {what} at line {line}: {type(node).__name__}")

    def _note_assigned(self, name):
        if name not in self.assigned_set:
            self.assigned_set.add(name)
            self.assigned.append(name)

    # -- entry -----------------------------------------------------------
    def validate_function(self, node):
        args = node.args
        if node.decorator_list:
            self._fail(node, "decorator")
        if args.vararg is not None or args.kwarg is not None or args.kwonlyargs:
            self._fail(node, "*args/**kwargs/keyword-only parameter")
        if args.defaults or any(d is not None for d in args.kw_defaults):
            self._fail(node, "parameter default")
        params = [a.arg for a in list(args.posonlyargs) + list(args.args)]
        for name in params:
            if _is_dunder(name):
                raise ValueError(f"dunder parameter name not allowed: {name!r}")
        if len(set(params)) != len(params):
            raise ValueError("duplicate parameter name")
        # Annotations are ignored, but must themselves be in the subset.
        for a in list(args.posonlyargs) + list(args.args):
            if a.annotation is not None:
                self.validate_expr(a.annotation)
        if node.returns is not None:
            self.validate_expr(node.returns)
        self._params = params
        for stmt in node.body:
            self.validate_stmt(stmt, loop_depth=0)
        # A call to a whitelisted name that is actually a local/parameter
        # is a call to a caller-supplied value, not the pure builtin.
        locals_set = set(params) | self.assigned_set
        self.shadowed_builtin_call = bool(
            getattr(self, "_called_builtins", set()) & locals_set
        )
        return params

    # -- statements ------------------------------------------------------
    def validate_block(self, stmts, loop_depth):
        for stmt in stmts:
            self.validate_stmt(stmt, loop_depth)

    def validate_stmt(self, node, loop_depth):
        if isinstance(node, ast.Assign):
            if isinstance(node.value, ast.Name) and len(node.targets) == 1 \
                    and isinstance(node.targets[0], ast.Name):
                self.alias_pairs.append((node.targets[0].id, node.value.id))
            self.validate_expr(node.value)
            for target in node.targets:
                self.validate_target(target)
        elif isinstance(node, ast.AugAssign):
            if type(node.op) not in _BIN_OPS:
                self._fail(node, "augmented assignment operator")
            self.has_mutation = True
            if isinstance(node.target, ast.Name):
                self._check_name(node.target)
                self._note_assigned(node.target.id)
                self.referenced.add(node.target.id)
                self.augassign_names.add(node.target.id)
            elif isinstance(node.target, ast.Subscript):
                self.has_subscript_mutation = True
                self.validate_subscript(node.target)
            else:
                self._fail(node.target, "augmented assignment target")
            self.validate_expr(node.value)
        elif isinstance(node, ast.If):
            node._orig_id = self._branch_counter[0]
            self._branch_counter[0] += 1
            self.validate_expr(node.test)
            self.validate_block(node.body, loop_depth)
            self.validate_block(node.orelse, loop_depth)
        elif isinstance(node, ast.While):
            self.validate_expr(node.test)
            self.validate_block(node.body, loop_depth + 1)
            self.validate_block(node.orelse, loop_depth)
        elif isinstance(node, ast.For):
            self._validate_iterable(node.iter)
            self.validate_target(node.target)
            self.validate_block(node.body, loop_depth + 1)
            self.validate_block(node.orelse, loop_depth)
        elif isinstance(node, ast.Return):
            if node.value is not None:
                self.validate_expr(node.value)
        elif isinstance(node, ast.Expr):
            self.validate_expr(node.value)
        elif isinstance(node, (ast.Break, ast.Continue)):
            if loop_depth == 0:
                self._fail(node, f"{type(node).__name__.lower()} outside loop")
        elif isinstance(node, ast.Pass):
            pass
        else:
            self._fail(node, "statement")

    def _validate_iterable(self, node):
        # for over range(...), a name, or a literal sequence only.
        if isinstance(node, ast.Call):
            if not (isinstance(node.func, ast.Name) and node.func.id == "range"):
                self._fail(node, "for iterable (only range(...), a name, or a literal sequence)")
            self.validate_expr(node)
        elif isinstance(node, ast.Name):
            self.validate_expr(node)
        elif isinstance(node, (ast.List, ast.Tuple, ast.Dict)):
            self.validate_expr(node)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            pass
        else:
            self._fail(node, "for iterable (only range(...), a name, or a literal sequence)")

    def _check_name(self, node):
        if _is_dunder(node.id):
            raise ValueError(f"dunder name not allowed: {node.id!r}")

    def validate_target(self, node):
        if isinstance(node, ast.Name):
            self._check_name(node)
            self._note_assigned(node.id)
        elif isinstance(node, (ast.Tuple, ast.List)):
            for elt in node.elts:
                self.validate_target(elt)
        elif isinstance(node, ast.Subscript):
            self.has_mutation = True
            self.has_subscript_mutation = True
            self.validate_subscript(node)
        else:
            self._fail(node, "assignment target")

    def validate_subscript(self, node):
        node._site_id = self._site_counter[0]
        self._site_counter[0] += 1
        self.validate_expr(node.value)
        self.validate_expr(node.slice)

    # -- expressions -----------------------------------------------------
    def validate_expr(self, node):
        if isinstance(node, ast.Constant):
            if type(node.value) not in _SCALAR_TYPES:
                self._fail(node, f"constant of type {type(node.value).__name__}")
        elif isinstance(node, ast.Name):
            self._check_name(node)
            if isinstance(node.ctx, ast.Load):
                self.referenced.add(node.id)
        elif isinstance(node, ast.BinOp):
            if type(node.op) not in _BIN_OPS:
                self._fail(node, "binary operator")
            self.validate_expr(node.left)
            self.validate_expr(node.right)
        elif isinstance(node, ast.UnaryOp):
            if not isinstance(node.op, (ast.USub, ast.UAdd, ast.Not)):
                self._fail(node, "unary operator")
            self.validate_expr(node.operand)
        elif isinstance(node, ast.BoolOp):
            if not isinstance(node.op, (ast.And, ast.Or)):
                self._fail(node, "boolean operator")
            for value in node.values:
                self.validate_expr(value)
        elif isinstance(node, ast.Compare):
            for op in node.ops:
                if not isinstance(op, (ast.Eq, ast.NotEq, ast.Lt, ast.LtE,
                                       ast.Gt, ast.GtE, ast.In, ast.NotIn,
                                       ast.Is, ast.IsNot)):
                    self._fail(node, "comparison operator")
            self.validate_expr(node.left)
            for comparator in node.comparators:
                self.validate_expr(comparator)
        elif isinstance(node, ast.IfExp):
            node._orig_id = self._branch_counter[0]
            self._branch_counter[0] += 1
            self.validate_expr(node.test)
            self.validate_expr(node.body)
            self.validate_expr(node.orelse)
        elif isinstance(node, ast.Call):
            if node.keywords:
                self._fail(node, "keyword argument")
            if not isinstance(node.func, ast.Name):
                self._fail(node.func, "call target (only whitelisted builtins)")
            self._check_name(node.func)
            if node.func.id not in _WHITELISTED_BUILTINS:
                self._fail(node, f"call to {node.func.id!r} (only whitelisted builtins)")
            if not hasattr(self, "_called_builtins"):
                self._called_builtins = set()
            self._called_builtins.add(node.func.id)
            self.referenced.add(node.func.id)
            for arg in node.args:
                self.validate_expr(arg)
        elif isinstance(node, ast.Subscript):
            self.validate_subscript(node)
        elif isinstance(node, (ast.List, ast.Tuple)):
            for elt in node.elts:
                self.validate_expr(elt)
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if key is None:
                    self._fail(node, "dict unpacking")
                self.validate_expr(key)
                self.validate_expr(value)
        elif isinstance(node, ast.Slice):
            for part in (node.lower, node.upper, node.step):
                if part is not None:
                    self.validate_expr(part)
        else:
            self._fail(node, "expression")


def _parse_and_validate(source, name):
    """Parse source, validate every top-level def, return the chosen one."""
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        raise ValueError(f"syntax error: {exc.msg} (line {exc.lineno})") from exc
    except (RecursionError, MemoryError) as exc:
        raise ValueError("source too deeply nested") from exc
    defs = []
    for stmt in tree.body:
        if not isinstance(stmt, ast.FunctionDef):
            raise ValueError(
                f"unsupported top-level statement at line {getattr(stmt, 'lineno', '?')}: "
                f"{type(stmt).__name__} (only function definitions allowed)"
            )
        if _is_dunder(stmt.name):
            raise ValueError(f"dunder function name not allowed: {stmt.name!r}")
        defs.append(stmt)
    if not defs:
        raise ValueError("source contains no function definition")
    site_counter = [0]
    branch_counter = [0]
    validators = {}
    for fn_def in defs:
        validator = _Validator(site_counter, branch_counter)
        try:
            params = validator.validate_function(fn_def)
        except RecursionError as exc:
            raise ValueError("source too deeply nested") from exc
        validators[id(fn_def)] = (validator, params)
    if name is None:
        chosen = defs[0]
    else:
        matches = [d for d in defs if d.name == name]
        if not matches:
            raise ValueError(f"no function named {name!r} in source")
        chosen = matches[0]
    validator, params = validators[id(chosen)]
    return chosen, params, validator


# ---------------------------------------------------------------------------
# Interpreter
# ---------------------------------------------------------------------------

class _Ctx:
    """One call's execution context.

    Generic execution uses a dict environment and profiles branches and
    subscript sites.  Specialised execution uses slot-indexed list locals,
    skips branch/subscript profiling, and may hit inline caches / site
    guards.  Argument profiling happens for every call in ``__call__``.
    """

    __slots__ = ("fn", "env", "specialised", "profile", "steps", "step_limit",
                 "inline_caches")

    def __init__(self, fn, env, specialised, profile):
        self.fn = fn
        self.env = env
        self.specialised = specialised
        self.profile = profile
        self.steps = 0
        self.step_limit = fn._step_limit
        self.inline_caches = {}



def _load_name(node, ctx):
    if ctx.specialised:
        slot = getattr(node, "_slot", None)
        if slot is not None:
            value = ctx.env[slot]
            if value is _UNBOUND:
                raise UnboundLocalError(
                    f"local variable {node.id!r} referenced before assignment"
                )
            return value
    else:
        value = ctx.env.get(node.id, _UNBOUND)
        if value is not _UNBOUND:
            return value
        if node.id in ctx.env:
            raise UnboundLocalError(
                f"local variable {node.id!r} referenced before assignment"
            )
    builtin = _WHITELISTED_BUILTINS.get(node.id)
    if builtin is not None:
        return builtin
    raise NameError(f"name {node.id!r} is not defined")


def _store_name(node, value, ctx):
    if ctx.specialised:
        ctx.env[node._slot] = value
    else:
        ctx.env[node.id] = value


def _interpret_expr(node, ctx):
    ctx.steps += 1
    if ctx.steps > ctx.step_limit:
        raise RuntimeError(
            f"step limit exceeded ({ctx.step_limit} interpreter steps)"
        )
    node_type = type(node)
    if node_type is ast.Name:
        if ctx.specialised:
            slot = node._slot
            if slot is not None:
                value = ctx.env[slot]
                if value is _UNBOUND:
                    raise UnboundLocalError(
                        f"local variable {node.id!r} referenced before assignment"
                    )
                return value
        else:
            value = ctx.env.get(node.id, _UNBOUND)
            if value is not _UNBOUND:
                return value
            if node.id in ctx.env:
                raise UnboundLocalError(
                    f"local variable {node.id!r} referenced before assignment"
                )
        builtin = _WHITELISTED_BUILTINS.get(node.id)
        if builtin is not None:
            return builtin
        raise NameError(f"name {node.id!r} is not defined")
    if node_type is ast.Constant:
        return node.value
    if node_type is ast.BinOp:
        left = _interpret_expr(node.left, ctx)
        right = _interpret_expr(node.right, ctx)
        op_type = type(node.op)
        if op_type is ast.Pow or op_type is ast.Mult:
            _check_binop_size(op_type, left, right)
        if ctx.specialised and type(left) is int and type(right) is int:
            # Type-specialised fast path: direct int arithmetic.
            if op_type is ast.Add:
                return left + right
            if op_type is ast.Sub:
                return left - right
            if op_type is ast.Mult:
                return left * right
            if op_type is ast.FloorDiv:
                return left // right
            if op_type is ast.Mod:
                return left % right
            if op_type is ast.Pow:
                return left ** right
            return left / right
        return _BIN_OPS[op_type](left, right)
    if node_type is ast.UnaryOp:
        operand = _interpret_expr(node.operand, ctx)
        op_type = type(node.op)
        if op_type is ast.Not:
            return not operand
        if op_type is ast.USub:
            return -operand
        return +operand
    if node_type is ast.BoolOp:
        result = None
        if type(node.op) is ast.And:
            for value_node in node.values:
                result = _interpret_expr(value_node, ctx)
                if not result:
                    return result
            return result
        for value_node in node.values:
            result = _interpret_expr(value_node, ctx)
            if result:
                return result
        return result
    if node_type is ast.Compare:
        left = _interpret_expr(node.left, ctx)
        for op, comparator in zip(node.ops, node.comparators):
            right = _interpret_expr(comparator, ctx)
            op_type = type(op)
            if op_type is ast.Eq:
                ok = left == right
            elif op_type is ast.NotEq:
                ok = left != right
            elif op_type is ast.Lt:
                ok = left < right
            elif op_type is ast.LtE:
                ok = left <= right
            elif op_type is ast.Gt:
                ok = left > right
            elif op_type is ast.GtE:
                ok = left >= right
            elif op_type is ast.In:
                ok = left in right
            elif op_type is ast.NotIn:
                ok = left not in right
            elif op_type is ast.Is:
                ok = left is right
            else:  # IsNot
                ok = left is not right
            if not ok:
                return False
            left = right
        return True
    if node_type is ast.IfExp:
        test = _interpret_expr(node.test, ctx)
        if ctx.profile:
            counts = ctx.fn._branch_counts.get(node._orig_id)
            if counts is not None:
                counts[0 if test else 1] += 1
        return _interpret_expr(node.body if test else node.orelse, ctx)
    if node_type is ast.Call:
        func = _load_name(node.func, ctx)
        args = [_interpret_expr(arg, ctx) for arg in node.args]
        return func(*args)
    if node_type is ast.Subscript:
        container = _interpret_expr(node.value, ctx)
        key = _interpret_expr(node.slice, ctx)
        if ctx.profile:
            entry = ctx.fn._subscript_counts.get(node._site_id)
            if entry is not None:
                entry["total"] += 1
                entry["containers"][type(container)] += 1
                if type(key) in _SCALAR_TYPES:
                    entry["keys"][(type(key).__name__, key)] += 1
        cache = getattr(node, "_inline_cache", None) if ctx.specialised else None
        if cache is not None and type(container) in _PLAIN_CONTAINER_TYPES \
                and type(key) in _SCALAR_TYPES:
            entry = ctx.inline_caches.get(cache["site_id"])
            if entry is not None and entry[0] == id(container) \
                    and type(entry[2]) is type(key) and entry[2] == key:
                return entry[3]
            result = container[key]
            # Per-call cache: populated on first lookup in this call,
            # guarded by container identity + key equality, discarded
            # when the call returns, so caller mutation between calls
            # can never make it stale.
            ctx.inline_caches[cache["site_id"]] = (id(container), container, key, result)
            return result
        return container[key]
    if node_type is ast.List:
        return [_interpret_expr(elt, ctx) for elt in node.elts]
    if node_type is ast.Tuple:
        return tuple(_interpret_expr(elt, ctx) for elt in node.elts)
    if node_type is ast.Dict:
        result = {}
        for key_node, value_node in zip(node.keys, node.values):
            key = _interpret_expr(key_node, ctx)
            result[key] = _interpret_expr(value_node, ctx)
        return result
    if node_type is ast.Slice:
        lower = _interpret_expr(node.lower, ctx) if node.lower is not None else None
        upper = _interpret_expr(node.upper, ctx) if node.upper is not None else None
        step = _interpret_expr(node.step, ctx) if node.step is not None else None
        return slice(lower, upper, step)
    raise AssertionError(f"unvalidated expression node: {node_type.__name__}")


def _assign_target(target, value, ctx):
    target_type = type(target)
    if target_type is ast.Name:
        _store_name(target, value, ctx)
        return
    if target_type in (ast.Tuple, ast.List):
        # Collect all values first (CPython unpacks before assigning).
        iterator = iter(value)
        values = []
        for _ in target.elts:
            try:
                values.append(next(iterator))
            except StopIteration:
                raise ValueError(
                    f"not enough values to unpack (expected {len(target.elts)}, "
                    f"got {len(values)})"
                ) from None
        try:
            next(iterator)
        except StopIteration:
            pass
        else:
            raise ValueError(
                f"too many values to unpack (expected {len(target.elts)})"
            )
        for elt, item in zip(target.elts, values):
            _assign_target(elt, item, ctx)
        return
    if target_type is ast.Subscript:
        container = _interpret_expr(target.value, ctx)
        key = _interpret_expr(target.slice, ctx)
        container[key] = value
        return
    raise AssertionError(f"unvalidated target node: {target_type.__name__}")


def _exec_block(stmts, ctx):
    for stmt in stmts:
        _exec_stmt(stmt, ctx)


def _exec_stmt(node, ctx):
    ctx.steps += 1
    if ctx.steps > ctx.step_limit:
        raise RuntimeError(
            f"step limit exceeded ({ctx.step_limit} interpreter steps)"
        )
    node_type = type(node)
    if node_type is ast.Assign:
        value = _interpret_expr(node.value, ctx)
        for target in node.targets:
            _assign_target(target, value, ctx)
    elif node_type is ast.AugAssign:
        op_type = type(node.op)
        if type(node.target) is ast.Name:
            current = _load_name(node.target, ctx)
            rhs = _interpret_expr(node.value, ctx)
            if op_type is ast.Pow or op_type is ast.Mult:
                _check_binop_size(op_type, current, rhs)
            _store_name(node.target, _INPLACE_OPS[op_type](current, rhs), ctx)
        else:  # Subscript target: container/key evaluated once.
            container = _interpret_expr(node.target.value, ctx)
            key = _interpret_expr(node.target.slice, ctx)
            current = container[key]
            rhs = _interpret_expr(node.value, ctx)
            if op_type is ast.Pow or op_type is ast.Mult:
                _check_binop_size(op_type, current, rhs)
            container[key] = _INPLACE_OPS[op_type](current, rhs)
    elif node_type is ast.If:
        pruned_hot = getattr(node, "_pruned_hot", None) if ctx.specialised else None
        test = _interpret_expr(node.test, ctx)
        if pruned_hot is not None:
            if bool(test) != pruned_hot:
                raise _Deopt()
            _exec_block(node.body, ctx)
            return
        if ctx.profile:
            counts = ctx.fn._branch_counts.get(node._orig_id)
            if counts is not None:
                counts[0 if test else 1] += 1
        _exec_block(node.body if test else node.orelse, ctx)
    elif node_type is ast.While:
        while True:
            ctx.steps += 1
            if ctx.steps > ctx.step_limit:
                raise RuntimeError(
                    f"step limit exceeded ({ctx.step_limit} interpreter steps)"
                )
            if not _interpret_expr(node.test, ctx):
                _exec_block(node.orelse, ctx)
                break
            try:
                _exec_block(node.body, ctx)
            except _Break:
                break
            except _Continue:
                continue
    elif node_type is ast.For:
        iterable = _interpret_expr(node.iter, ctx)
        iterator = iter(iterable)
        exhausted = True
        for item in iterator:
            ctx.steps += 1
            if ctx.steps > ctx.step_limit:
                raise RuntimeError(
                    f"step limit exceeded ({ctx.step_limit} interpreter steps)"
                )
            if type(node.target) is ast.Name:
                if ctx.specialised:
                    ctx.env[node.target._slot] = item
                else:
                    ctx.env[node.target.id] = item
            else:
                _assign_target(node.target, item, ctx)
            try:
                _exec_block(node.body, ctx)
            except _Break:
                exhausted = False
                break
            except _Continue:
                continue
        if exhausted:
            _exec_block(node.orelse, ctx)
    elif node_type is ast.Return:
        raise _Return(_interpret_expr(node.value, ctx) if node.value is not None else None)
    elif node_type is ast.Expr:
        _interpret_expr(node.value, ctx)
    elif node_type is ast.Pass:
        pass
    elif node_type is ast.Break:
        raise _Break()
    elif node_type is ast.Continue:
        raise _Continue()
    else:
        raise AssertionError(f"unvalidated statement node: {node_type.__name__}")


def _snapshot_args(args):
    """Shallow-copy every mutable container reachable from args."""
    snapshot = []
    seen = set()

    def visit(obj):
        obj_id = id(obj)
        if obj_id in seen:
            return
        obj_type = type(obj)
        if obj_type is list:
            seen.add(obj_id)
            snapshot.append((obj, list(obj)))
            for item in obj:
                visit(item)
        elif obj_type is dict:
            seen.add(obj_id)
            snapshot.append((obj, dict(obj)))
            for key, value in obj.items():
                visit(key)
                visit(value)
        elif obj_type is set:
            seen.add(obj_id)
            snapshot.append((obj, set(obj)))
            for item in obj:
                visit(item)
        elif obj_type is bytearray:
            seen.add(obj_id)
            snapshot.append((obj, bytearray(obj)))
        elif obj_type in (tuple, frozenset):
            seen.add(obj_id)
            for item in obj:
                visit(item)

    for arg in args:
        visit(arg)
    return snapshot


def _restore_snapshot(snapshot):
    for obj, saved in reversed(snapshot):
        obj_type = type(obj)
        if obj_type is list:
            obj[:] = saved
        elif obj_type is dict:
            obj.clear()
            obj.update(saved)
        elif obj_type is set:
            obj.clear()
            obj.update(saved)
        elif obj_type is bytearray:
            obj[:] = saved


# ---------------------------------------------------------------------------
# Constant folding
# ---------------------------------------------------------------------------

def _foldable_scalar(value):
    if type(value) not in _SCALAR_TYPES:
        return False
    if type(value) is str and len(value) > _MAX_FOLDED_STR:
        return False
    if type(value) is int and value.bit_length() > _MAX_FOLDED_INT_BITS:
        return False
    if type(value) is float and not math.isfinite(value):
        return False
    return True


def _const(value):
    return ast.Constant(value=value)


def _fold_expr(node, counter, locals_set):
    node_type = type(node)
    if node_type is ast.BinOp:
        node.left = _fold_expr(node.left, counter, locals_set)
        node.right = _fold_expr(node.right, counter, locals_set)
        if type(node.left) is ast.Constant and type(node.right) is ast.Constant:
            try:
                _check_binop_size(type(node.op), node.left.value, node.right.value)
                result = _BIN_OPS[type(node.op)](node.left.value, node.right.value)
            except Exception:
                return node  # leave it; runtime raises the same error in place
            if _foldable_scalar(result):
                counter[0] += 1
                return _const(result)
        return node
    if node_type is ast.UnaryOp:
        node.operand = _fold_expr(node.operand, counter, locals_set)
        if type(node.operand) is ast.Constant:
            try:
                if type(node.op) is ast.Not:
                    result = not node.operand.value
                elif type(node.op) is ast.USub:
                    result = -node.operand.value
                else:
                    result = +node.operand.value
            except Exception:
                return node
            if _foldable_scalar(result):
                counter[0] += 1
                return _const(result)
        return node
    if node_type is ast.BoolOp:
        node.values = [_fold_expr(v, counter, locals_set) for v in node.values]
        is_and = type(node.op) is ast.And
        # Only leading constants can decide/drop out: a constant later in
        # the chain is only reached conditionally (x and 'yes' must not
        # fold, and neither must x or 'no').
        remaining = []
        leading = True
        for index, value in enumerate(node.values):
            if leading and type(value) is ast.Constant:
                if bool(value.value) != is_and:
                    # `False and ...` / `True or ...`: short-circuit result.
                    counter[0] += 1
                    return value
                if index == len(node.values) - 1:
                    remaining.append(value)
                else:
                    counter[0] += 1  # leading constant drops out
                    continue
            else:
                leading = False
                remaining.append(value)
        if len(remaining) == 1:
            return remaining[0]
        node.values = remaining
        return node
    if node_type is ast.Compare:
        node.left = _fold_expr(node.left, counter, locals_set)
        node.comparators = [_fold_expr(c, counter, locals_set) for c in node.comparators]
        # Fold leading constant comparisons; a false one short-circuits
        # the whole chain without evaluating later comparators.
        while type(node.left) is ast.Constant and type(node.comparators[0]) is ast.Constant:
            probe = ast.Compare(left=node.left, ops=[node.ops[0]],
                                comparators=[node.comparators[0]])
            try:
                result = _interpret_expr(probe, _NullCtx())
            except Exception:
                return node
            counter[0] += 1
            if not result:
                return _const(False)
            if len(node.ops) == 1:
                return _const(True)
            node.left = node.comparators[0]
            node.ops = node.ops[1:]
            node.comparators = node.comparators[1:]
        return node
    if node_type is ast.IfExp:
        node.test = _fold_expr(node.test, counter, locals_set)
        node.body = _fold_expr(node.body, counter, locals_set)
        node.orelse = _fold_expr(node.orelse, counter, locals_set)
        if type(node.test) is ast.Constant:
            counter[0] += 1
            return node.body if node.test.value else node.orelse
        return node
    if node_type is ast.Call:
        node.args = [_fold_expr(a, counter, locals_set) for a in node.args]
        if node.func.id not in locals_set and all(
            type(a) is ast.Constant for a in node.args
        ):
            try:
                result = _WHITELISTED_BUILTINS[node.func.id](
                    *[a.value for a in node.args]
                )
            except Exception:
                return node
            if _foldable_scalar(result):
                counter[0] += 1
                return _const(result)
        return node
    if node_type is ast.Subscript:
        node.value = _fold_expr(node.value, counter, locals_set)
        node.slice = _fold_expr(node.slice, counter, locals_set)
        literal = _literal_value(node.value)
        if literal is not _UNBOUND:
            if type(node.slice) is ast.Constant:
                try:
                    result = literal[node.slice.value]
                except Exception:
                    return node
                if _foldable_scalar(result):
                    counter[0] += 1
                    return _const(result)
            elif type(node.slice) is ast.Slice and all(
                part is None or type(part) is ast.Constant
                for part in (node.slice.lower, node.slice.upper, node.slice.step)
            ):
                try:
                    result = literal[slice(
                        node.slice.lower.value if node.slice.lower else None,
                        node.slice.upper.value if node.slice.upper else None,
                        node.slice.step.value if node.slice.step else None,
                    )]
                except Exception:
                    return node
                if _foldable_scalar(result):
                    counter[0] += 1
                    return _const(result)
        return node
    if node_type in (ast.List, ast.Tuple):
        node.elts = [_fold_expr(e, counter, locals_set) for e in node.elts]
        return node
    if node_type is ast.Dict:
        node.keys = [_fold_expr(k, counter, locals_set) for k in node.keys]
        node.values = [_fold_expr(v, counter, locals_set) for v in node.values]
        return node
    if node_type is ast.Slice:
        for field in ("lower", "upper", "step"):
            part = getattr(node, field)
            if part is not None:
                setattr(node, field, _fold_expr(part, counter, locals_set))
        return node
    return node


class _NullCtx:
    """Minimal context for evaluating constant comparisons while folding."""

    specialised = False
    profile = False
    env = {}
    inline_caches = {}
    steps = 0
    step_limit = 1_000_000


def _literal_value(node):
    """Python value of a literal made only of scalar constants, or _UNBOUND."""
    if type(node) is ast.Constant:
        return node.value
    if type(node) in (ast.List, ast.Tuple):
        items = []
        for elt in node.elts:
            if type(elt) is not ast.Constant:
                return _UNBOUND
            items.append(elt.value)
        return items if type(node) is ast.List else tuple(items)
    if type(node) is ast.Dict:
        result = {}
        for key, value in zip(node.keys, node.values):
            if type(key) is not ast.Constant or type(value) is not ast.Constant:
                return _UNBOUND
            try:
                result[key.value] = value.value
            except Exception:
                return _UNBOUND
        return result
    return _UNBOUND


def _fold_target(target, counter, locals_set):
    if type(target) is ast.Subscript:
        target.value = _fold_expr(target.value, counter, locals_set)
        target.slice = _fold_expr(target.slice, counter, locals_set)
    elif type(target) in (ast.Tuple, ast.List):
        for elt in target.elts:
            _fold_target(elt, counter, locals_set)


def _fold_block(stmts, counter, locals_set):
    result = []
    for stmt in stmts:
        result.extend(_fold_stmt(stmt, counter, locals_set))
    return result


def _fold_stmt(stmt, counter, locals_set):
    stmt_type = type(stmt)
    if stmt_type is ast.Assign:
        stmt.value = _fold_expr(stmt.value, counter, locals_set)
        for target in stmt.targets:
            _fold_target(target, counter, locals_set)
        return [stmt]
    if stmt_type is ast.AugAssign:
        stmt.value = _fold_expr(stmt.value, counter, locals_set)
        _fold_target(stmt.target, counter, locals_set)
        return [stmt]
    if stmt_type is ast.If:
        stmt.test = _fold_expr(stmt.test, counter, locals_set)
        stmt.body = _fold_block(stmt.body, counter, locals_set)
        stmt.orelse = _fold_block(stmt.orelse, counter, locals_set)
        if type(stmt.test) is ast.Constant:
            counter[0] += 1
            chosen = stmt.body if stmt.test.value else stmt.orelse
            return chosen if chosen else [ast.Pass()]
        return [stmt]
    if stmt_type is ast.While:
        stmt.test = _fold_expr(stmt.test, counter, locals_set)
        stmt.body = _fold_block(stmt.body, counter, locals_set)
        stmt.orelse = _fold_block(stmt.orelse, counter, locals_set)
        if type(stmt.test) is ast.Constant and not stmt.test.value:
            counter[0] += 1
            return stmt.orelse if stmt.orelse else [ast.Pass()]
        return [stmt]
    if stmt_type is ast.For:
        stmt.iter = _fold_expr(stmt.iter, counter, locals_set)
        _fold_target(stmt.target, counter, locals_set)
        stmt.body = _fold_block(stmt.body, counter, locals_set)
        stmt.orelse = _fold_block(stmt.orelse, counter, locals_set)
        return [stmt]
    if stmt_type is ast.Return:
        if stmt.value is not None:
            stmt.value = _fold_expr(stmt.value, counter, locals_set)
        return [stmt]
    if stmt_type is ast.Expr:
        stmt.value = _fold_expr(stmt.value, counter, locals_set)
        return [stmt]
    return [stmt]


def _entry_guardable_refs(node, params_set, assigned_set):
    """Parameter names referenced by a cheap entry-guardable condition.

    Returns a set of parameter names if the condition is built only from
    parameters (never reassigned in the body), constants, comparisons,
    boolean ops and ``not``; otherwise None.  Such a condition can be
    re-checked at function entry, before any specialised code runs.
    """
    node_type = type(node)
    if node_type is ast.Constant:
        return set()
    if node_type is ast.Name:
        if node.id in params_set and node.id not in assigned_set:
            return {node.id}
        return None
    if node_type is ast.UnaryOp and type(node.op) is ast.Not:
        return _entry_guardable_refs(node.operand, params_set, assigned_set)
    if node_type is ast.BoolOp:
        refs = set()
        for value in node.values:
            sub = _entry_guardable_refs(value, params_set, assigned_set)
            if sub is None:
                return None
            refs |= sub
        return refs
    if node_type is ast.Compare:
        refs = set()
        for operand in [node.left] + list(node.comparators):
            if type(operand) is ast.Constant:
                continue
            if type(operand) is ast.Name and operand.id in params_set \
                    and operand.id not in assigned_set:
                refs.add(operand.id)
                continue
            return None
        return refs
    return None


# ---------------------------------------------------------------------------
# DreamFunction
# ---------------------------------------------------------------------------

_TRANSFORM_ORDER = (
    "constant-folding",
    "branch-pruning",
    "type-specialisation",
    "inline-cache",
)


class DreamFunction:
    """A profile-guided specialising function compiled from restricted source.

    ``source`` holds one (or more, selected by ``name``) top-level function
    definition in the restricted subset.  Calls run generically while the
    profiler records argument types/values, branch outcomes and subscript
    keys.  At ``hot_threshold`` calls (checked after a call) or on
    ``specialise(force=True)`` a guarded specialised version is built.
    Guard failure deopts that call to generic; after ``deopt_limit``
    deopts the function rolls back to generic until ``reset()``.
    """

    def __init__(self, source, name=None, hot_threshold=50, deopt_limit=8,
                 step_limit=1_000_000):
        if not isinstance(source, str):
            raise TypeError("source must be a string")
        if name is not None and not isinstance(name, str):
            raise TypeError("name must be a string or None")
        if isinstance(hot_threshold, bool) or not isinstance(hot_threshold, (int, float)):
            raise TypeError("hot_threshold must be a number")
        if isinstance(deopt_limit, bool) or not isinstance(deopt_limit, int) or deopt_limit < 0:
            raise ValueError("deopt_limit must be a non-negative int")
        if isinstance(step_limit, bool) or not isinstance(step_limit, int) or step_limit <= 0:
            raise ValueError("step_limit must be a positive int")
        self._source = source
        self._hot_threshold = hot_threshold
        self._deopt_limit = deopt_limit
        self._step_limit = step_limit

        fn_def, params, validator = _parse_and_validate(source, name)
        self._def = fn_def
        self.name = fn_def.name
        self.params = tuple(params)
        self._validator = validator
        locals_ordered = list(params) + [
            n for n in validator.assigned if n not in params
        ]
        self._locals = locals_ordered
        self._slot_map = {n: i for i, n in enumerate(locals_ordered)}
        for stmt in fn_def.body:
            for node in ast.walk(stmt):
                if isinstance(node, ast.Name):
                    node._slot = self._slot_map.get(node.id)
        self._branch_lineno = {}
        self._subscript_lineno = {}
        for stmt in fn_def.body:
            for node in ast.walk(stmt):
                if isinstance(node, (ast.If, ast.IfExp)):
                    self._branch_lineno[node._orig_id] = getattr(node, "lineno", None)
                elif isinstance(node, ast.Subscript):
                    self._subscript_lineno[node._site_id] = getattr(node, "lineno", None)
        self._clear_profile()
        self._calls = 0
        self._generic_calls = 0
        self._specialised_calls = 0
        self._deopts = 0
        self._rollbacks = 0
        self._state = "generic"
        self._spec_def = None
        self._spec_compiled = None
        self._specialised_source = None
        self._guards = []
        self._entry_guards = []
        self._transforms = []
        self._has_site_guards = False

    # -- properties ------------------------------------------------------
    @property
    def source(self):
        return self._source

    @property
    def specialised_source(self):
        return self._specialised_source

    def __repr__(self):
        return (f"<DreamFunction {self.name}({', '.join(self.params)}) "
                f"state={self._state} calls={self._calls}>")

    # -- profiling -------------------------------------------------------
    def _clear_profile(self):
        self._arg_type_counts = [Counter() for _ in self.params]
        self._arg_value_counts = [Counter() for _ in self.params]
        self._branch_counts = {oid: [0, 0] for oid in self._branch_lineno}
        self._subscript_counts = {
            site: {"keys": Counter(), "containers": Counter(), "total": 0}
            for site in self._subscript_lineno
        }

    def _profile_args(self, args):
        for index, value in enumerate(args):
            self._arg_type_counts[index][type(value)] += 1
            if type(value) in _SCALAR_TYPES:
                self._arg_value_counts[index][(type(value).__name__, value)] += 1


    # -- execution -------------------------------------------------------
    def _run_generic(self, args):
        env = {name: _UNBOUND for name in self._locals}
        env.update(zip(self.params, args))
        ctx = _Ctx(self, env, specialised=False, profile=True)
        try:
            _exec_block(self._def.body, ctx)
        except _Return as ret:
            return ret.value
        return None

    def _run_specialised(self, args):
        env = [_UNBOUND] * len(self._locals)
        for index, value in enumerate(args):
            env[index] = value
        ctx = _Ctx(self, env, specialised=True, profile=False)
        try:
            self._spec_compiled(env, ctx)
        except _Return as ret:
            return ret.value
        return None

    def __call__(self, *args):
        if len(args) != len(self.params):
            raise TypeError(
                f"{self.name}() takes {len(self.params)} positional "
                f"argument(s) but {len(args)} were given"
            )
        self._calls += 1
        self._profile_args(args)
        if self._state == "specialised":
            return self._call_specialised(args)
        self._generic_calls += 1
        try:
            return self._run_generic(args)
        finally:
            if self._state == "generic" and self._calls >= self._hot_threshold:
                try:
                    self.specialise()
                except Exception:
                    pass  # auto-specialisation must not mask the call result

    def _call_specialised(self, args):
        guards_pass = True
        for checker in self._entry_guards:
            try:
                if not checker(args):
                    guards_pass = False
                    break
            except Exception:
                guards_pass = False
                break
        if guards_pass:
            snapshot = None
            if self._has_site_guards and self._validator.has_mutation:
                snapshot = _snapshot_args(args)
            try:
                result = self._run_specialised(args)
            except _Deopt:
                if snapshot is not None:
                    _restore_snapshot(snapshot)
            except BaseException:
                self._specialised_calls += 1
                raise
            else:
                self._specialised_calls += 1
                return result
        # Deopt: this call runs generic.
        self._deopts += 1
        self._generic_calls += 1
        try:
            return self._run_generic(args)
        finally:
            if self._state == "specialised" and self._deopts >= self._deopt_limit:
                self._rollback()

    def _rollback(self):
        self._state = "rolled_back"
        self._spec_def = None
        self._spec_compiled = None
        self._specialised_source = None
        self._guards = []
        self._entry_guards = []
        self._transforms = []
        self._has_site_guards = False
        self._rollbacks += 1

    def reset(self):
        """Back to generic, profile and counters cleared."""
        self._clear_profile()
        self._calls = 0
        self._generic_calls = 0
        self._specialised_calls = 0
        self._deopts = 0
        self._rollbacks = 0
        self._state = "generic"
        self._spec_def = None
        self._spec_compiled = None
        self._specialised_source = None
        self._guards = []
        self._entry_guards = []
        self._transforms = []
        self._has_site_guards = False

    # -- reporting -------------------------------------------------------
    def stats(self):
        profile = {
            "parameters": {
                name: {
                    "types": {t.__name__: c for t, c in
                              self._arg_type_counts[i].items()},
                    "values": {f"{tn}:{value!r}": c for (tn, value), c in
                               self._arg_value_counts[i].items()},
                }
                for i, name in enumerate(self.params)
            },
            "branches": {
                str(oid): {
                    "line": self._branch_lineno.get(oid),
                    "taken": counts[0],
                    "not_taken": counts[1],
                }
                for oid, counts in self._branch_counts.items()
            },
            "subscripts": {
                str(site): {
                    "line": self._subscript_lineno.get(site),
                    "total": entry["total"],
                    "keys": {f"{tn}:{value!r}": c for (tn, value), c in
                             entry["keys"].items()},
                    "container_types": {t.__name__: c for t, c in
                                        entry["containers"].items()},
                }
                for site, entry in self._subscript_counts.items()
            },
        }
        return {
            "name": self.name,
            "params": list(self.params),
            "calls": self._calls,
            "generic_calls": self._generic_calls,
            "specialised_calls": self._specialised_calls,
            "deopts": self._deopts,
            "rollbacks": self._rollbacks,
            "state": self._state,
            "guards": list(self._guards),
            "transforms": list(self._transforms),
            "hot_threshold": ("inf" if isinstance(self._hot_threshold, float)
                              and math.isinf(self._hot_threshold)
                              else self._hot_threshold),
            "deopt_limit": self._deopt_limit,
            "profile": profile,
        }

    # -- specialisation --------------------------------------------------
    def specialise(self, force=False):
        """Build the specialised version if hot (or forced); return a report."""
        if self._state == "rolled_back":
            return {
                "applied": [],
                "guards": [],
                "state": self._state,
                "reason": "rolled back after repeated deopts; "
                          "call reset() before specialising again",
                "calls": self._calls,
            }
        if self._state == "specialised" and not force:
            return {
                "applied": list(self._transforms),
                "guards": list(self._guards),
                "state": self._state,
                "reason": "already specialised",
                "calls": self._calls,
            }
        if not force and self._calls < self._hot_threshold:
            return {
                "applied": [],
                "guards": [],
                "state": self._state,
                "reason": f"not hot yet: {self._calls} call(s) < "
                          f"hot_threshold {self._hot_threshold}",
                "calls": self._calls,
            }
        return self._build_specialised(force=force)

    def _observed_types(self, param_index):
        return set(self._arg_type_counts[param_index].keys())

    def _augassign_may_alias_container(self, subscript_node):
        """True if an augmented assignment may mutate this container."""
        root = subscript_node.value
        while type(root) is ast.Subscript:
            root = root.value
        if type(root) is not ast.Name:
            return bool(self._validator.augassign_names)
        # Alias component of the container root name.
        component = {root.id}
        changed = True
        while changed:
            changed = False
            for target, source in self._validator.alias_pairs:
                if (target in component) != (source in component):
                    component.add(target)
                    component.add(source)
                    changed = True
        return bool(component & self._validator.augassign_names)

    def _build_specialised(self, force):
        # force=True waives the minimum-observation counts (the caller is
        # explicitly asking to specialise on whatever profile exists),
        # and a hot_threshold below 20 caps them (the caller explicitly
        # asked to specialise earlier than the default profile size);
        # the >=95% dominance rules and all guards still apply.
        if force:
            min_obs = 1
        elif isinstance(self._hot_threshold, float) and math.isinf(self._hot_threshold):
            min_obs = 20
        else:
            min_obs = max(1, min(20, int(self._hot_threshold)))
        spec_def = copy.deepcopy(self._def)
        locals_set = set(self._locals)
        params_set = set(self.params)
        assigned_set = self._validator.assigned_set
        applied = set()
        guard_strings = []
        entry_guards = []
        has_site_guards = [False]

        def add_guard(description, checker=None):
            if description in guard_strings:
                return
            guard_strings.append(description)
            if checker is not None:
                entry_guards.append(checker)

        # 1. Constant folding (semantics-preserving, no guard needed).
        counter = [0]
        spec_def.body = _fold_block(spec_def.body, counter, locals_set)
        if counter[0]:
            applied.add("constant-folding")

        # 2. Type specialisation: dominant single type per parameter.
        for index, param in enumerate(self.params):
            counts = self._arg_type_counts[index]
            total = sum(counts.values())
            if total < min_obs or not counts:
                continue
            dominant_type, dominant_count = counts.most_common(1)[0]
            if dominant_count / total < 0.95:
                continue
            applied.add("type-specialisation")

            def type_checker(args, index=index, dominant_type=dominant_type):
                return type(args[index]) is dominant_type

            add_guard(
                f"type guard: type({param}) is {dominant_type.__name__}",
                type_checker,
            )

        # Helpers for branch pruning.
        def branch_hot(orig_id):
            counts = self._branch_counts.get(orig_id)
            if not counts:
                return None
            taken, not_taken = counts
            total = taken + not_taken
            if total < min_obs:
                return None
            if max(taken, not_taken) / total < 0.95:
                return None
            return taken >= not_taken

        def entry_guard_for(test, hot):
            """Entry checker for a pruned branch, or None if not safe."""
            refs = _entry_guardable_refs(test, params_set, assigned_set)
            if refs is None:
                return None
            ref_indexes = []
            for ref in refs:
                index = self.params.index(ref)
                observed = self._observed_types(index)
                if not observed or not observed.issubset(set(_PLAIN_TYPES)):
                    return None
                ref_indexes.append((index, frozenset(observed)))
            test_copy = copy.deepcopy(test)
            param_names = self.params

            def checker(args, test_copy=test_copy, hot=hot,
                        ref_indexes=tuple(ref_indexes), param_names=param_names):
                for index, observed in ref_indexes:
                    if type(args[index]) not in observed:
                        return False
                env = dict(zip(param_names, args))
                ctx = _Ctx(self, env, specialised=False, profile=False)
                try:
                    return bool(_interpret_expr(test_copy, ctx)) == hot
                except Exception:
                    return False

            return checker

        # Site-guarded pruning (condition re-checked at the branch, deopt
        # restarts the call generically) is only used when every
        # referenced parameter has only been observed as a plain scalar
        # and no whitelisted name is shadowed by a caller-supplied
        # callable, so re-running generically cannot duplicate observable
        # side effects.  Mutable containers reachable from arguments are
        # additionally snapshot/restored around a site deopt.
        referenced_params = [p for p in self.params
                             if p in self._validator.referenced]
        site_safe = not self._validator.shadowed_builtin_call and all(
            self._observed_types(self.params.index(p))
            and self._observed_types(self.params.index(p)).issubset(set(_SCALAR_TYPES))
            for p in referenced_params
        )

        # 3a. Prune conditional expressions (entry guard only: an
        # expression has no site to deopt from without restarting).
        def transform_expr(node):
            for field, value in list(ast.iter_fields(node)):
                if isinstance(value, ast.expr):
                    setattr(node, field, transform_expr(value))
                elif isinstance(value, list):
                    setattr(node, field, [
                        transform_expr(item) if isinstance(item, ast.expr) else item
                        for item in value
                    ])
            if type(node) is ast.IfExp:
                hot = branch_hot(node._orig_id)
                if hot is not None:
                    checker = entry_guard_for(node.test, hot)
                    if checker is not None:
                        applied.add("branch-pruning")
                        add_guard(
                            f"branch guard: ({ast.unparse(node.test)}) is {hot}",
                            checker,
                        )
                        return node.body if hot else node.orelse
            return node

        def prune_ifexps_block(stmts):
            for stmt in stmts:
                for field, value in list(ast.iter_fields(stmt)):
                    if isinstance(value, ast.expr):
                        setattr(stmt, field, transform_expr(value))
                    elif isinstance(value, list):
                        if value and all(isinstance(v, ast.stmt) for v in value):
                            prune_ifexps_block(value)
                        else:
                            setattr(stmt, field, [
                                transform_expr(v) if isinstance(v, ast.expr) else v
                                for v in value
                            ])

        prune_ifexps_block(spec_def.body)

        # 3b. Prune if statements.
        def prune_block(stmts):
            result = []
            for stmt in stmts:
                if type(stmt) is ast.If:
                    hot = branch_hot(stmt._orig_id)
                    if hot is not None:
                        checker = entry_guard_for(stmt.test, hot)
                        if checker is not None:
                            applied.add("branch-pruning")
                            add_guard(
                                f"branch guard: ({ast.unparse(stmt.test)}) is {hot}",
                                checker,
                            )
                            hot_block = stmt.body if hot else stmt.orelse
                            result.extend(prune_block(hot_block))
                            continue
                        if site_safe:
                            applied.add("branch-pruning")
                            has_site_guards[0] = True
                            add_guard(
                                f"branch guard (site): ({ast.unparse(stmt.test)}) "
                                f"is {hot}; mismatch deopts"
                            )
                            stmt._pruned_hot = hot
                            stmt.body = prune_block(stmt.body if hot else stmt.orelse)
                            stmt.orelse = []
                            result.append(stmt)
                            continue
                for field in ("body", "orelse"):
                    block = getattr(stmt, field, None)
                    if isinstance(block, list) and block and \
                            all(isinstance(v, ast.stmt) for v in block):
                        setattr(stmt, field, prune_block(block))
                result.append(stmt)
            return result if result else [ast.Pass()]

        spec_def.body = prune_block(spec_def.body)

        # 4. Inline caches for subscript sites with one dominant scalar key.
        for stmt in spec_def.body:
            for node in ast.walk(stmt):
                if type(node) is not ast.Subscript:
                    continue
                if not isinstance(node.ctx, ast.Load):
                    continue
                if type(node.value) in (ast.List, ast.Tuple, ast.Dict, ast.Constant):
                    continue  # literal container: fresh object each time
                entry = self._subscript_counts.get(node._site_id)
                if entry is None or entry["total"] < min_obs or not entry["keys"]:
                    continue
                (key_type_name, key_value), key_count = entry["keys"].most_common(1)[0]
                if key_count / entry["total"] < 0.95:
                    continue
                if type(key_value) is float and math.isnan(key_value):
                    continue
                container_types = set(entry["containers"].keys())
                if not container_types or not container_types.issubset(
                        set(_PLAIN_CONTAINER_TYPES)):
                    continue
                if container_types & {list, dict} and (
                        self._validator.has_subscript_mutation
                        or self._validator.shadowed_builtin_call
                        or self._augassign_may_alias_container(node)):
                    # A per-call cache could go stale if the function (or a
                    # shadowed builtin) mutates the container mid-call.
                    # Report not-applied rather than faking it.
                    continue
                node._inline_cache = {"site_id": node._site_id, "key": key_value}
                applied.add("inline-cache")
                add_guard(
                    f"inline cache: subscript at line "
                    f"{getattr(node, 'lineno', '?')} hot key {key_value!r}; "
                    f"per-call cache guarded by container identity + key "
                    f"equality (miss = normal lookup)"
                )

        if not spec_def.body:
            spec_def.body = [ast.Pass()]
        ast.fix_missing_locations(spec_def)
        compiled = _compile_specialised(spec_def, len(self.params))
        self._spec_def = spec_def
        self._spec_compiled = compiled
        self._specialised_source = ast.unparse(
            ast.Module(body=[spec_def], type_ignores=[])
        )
        self._guards = guard_strings
        self._entry_guards = entry_guards
        self._transforms = [t for t in _TRANSFORM_ORDER if t in applied]
        self._has_site_guards = has_site_guards[0]
        self._state = "specialised"
        if self._transforms:
            reason = (f"specialised after {self._calls} call(s)"
                      f"{' (forced)' if force else ''}; applied "
                      f"{', '.join(self._transforms)}")
        else:
            reason = (f"specialised after {self._calls} call(s)"
                      f"{' (forced)' if force else ''}; no transforms applied "
                      f"(profile did not justify any)")
        return {
            "applied": list(self._transforms),
            "guards": list(self._guards),
            "state": self._state,
            "reason": reason,
            "calls": self._calls,
        }


def compile_function(source, **kwargs):
    """Convenience alias for ``DreamFunction(source, **kwargs)``."""
    return DreamFunction(source, **kwargs)



# ---------------------------------------------------------------------------
# Specialised-code compiler: AST -> closure tree with slot-resolved locals
#
# This is our own instruction form, built programmatically from the
# validated AST (never eval/exec of user source).  It avoids per-node
# type dispatch and attribute lookups, which is where the specialised
# steady-state speedup comes from, on top of the AST transforms.
# ---------------------------------------------------------------------------

def _node_count(node):
    return sum(1 for _ in ast.walk(node))


def _step(ctx, count):
    ctx.steps += count
    if ctx.steps > ctx.step_limit:
        raise RuntimeError(
            f"step limit exceeded ({ctx.step_limit} interpreter steps)"
        )


def _compile_expr(node, n_params):
    node_type = type(node)
    if node_type is ast.Constant:
        value = node.value
        return lambda env, ctx: value
    if node_type is ast.Name:
        slot = node._slot
        if slot is None:
            builtin = _WHITELISTED_BUILTINS.get(node.id)
            if builtin is not None:
                return lambda env, ctx: builtin
            name = node.id

            def load_missing(env, ctx, name=name):
                raise NameError(f"name {name!r} is not defined")

            return load_missing
        if slot < n_params:
            return lambda env, ctx, slot=slot: env[slot]

        def load_local(env, ctx, slot=slot, name=node.id):
            value = env[slot]
            if value is _UNBOUND:
                raise UnboundLocalError(
                    f"local variable {name!r} referenced before assignment"
                )
            return value

        return load_local
    if node_type is ast.BinOp:
        left = _compile_expr(node.left, n_params)
        right = _compile_expr(node.right, n_params)
        op_type = type(node.op)
        if op_type is ast.Add:
            return lambda env, ctx: left(env, ctx) + right(env, ctx)
        if op_type is ast.Sub:
            return lambda env, ctx: left(env, ctx) - right(env, ctx)
        if op_type is ast.Div:
            return lambda env, ctx: left(env, ctx) / right(env, ctx)
        if op_type is ast.FloorDiv:
            return lambda env, ctx: left(env, ctx) // right(env, ctx)
        if op_type is ast.Mod:
            return lambda env, ctx: left(env, ctx) % right(env, ctx)

        def binop_checked(env, ctx, left=left, right=right, op_type=op_type):
            left_value = left(env, ctx)
            right_value = right(env, ctx)
            _check_binop_size(op_type, left_value, right_value)
            if op_type is ast.Mult:
                return left_value * right_value
            return left_value ** right_value

        return binop_checked
    if node_type is ast.UnaryOp:
        operand = _compile_expr(node.operand, n_params)
        op_type = type(node.op)
        if op_type is ast.Not:
            return lambda env, ctx: not operand(env, ctx)
        if op_type is ast.USub:
            return lambda env, ctx: -operand(env, ctx)
        return lambda env, ctx: +operand(env, ctx)
    if node_type is ast.BoolOp:
        values = [_compile_expr(v, n_params) for v in node.values]
        if type(node.op) is ast.And:
            def bool_and(env, ctx, values=values):
                result = None
                for value in values:
                    result = value(env, ctx)
                    if not result:
                        return result
                return result

            return bool_and

        def bool_or(env, ctx, values=values):
            result = None
            for value in values:
                result = value(env, ctx)
                if result:
                    return result
            return result

        return bool_or
    if node_type is ast.Compare:
        left = _compile_expr(node.left, n_params)
        comparators = [_compile_expr(c, n_params) for c in node.comparators]
        ops = [type(op) for op in node.ops]

        def compare(env, ctx, left=left, comparators=comparators, ops=ops):
            left_value = left(env, ctx)
            for op_type, comparator in zip(ops, comparators):
                right_value = comparator(env, ctx)
                if op_type is ast.Eq:
                    ok = left_value == right_value
                elif op_type is ast.NotEq:
                    ok = left_value != right_value
                elif op_type is ast.Lt:
                    ok = left_value < right_value
                elif op_type is ast.LtE:
                    ok = left_value <= right_value
                elif op_type is ast.Gt:
                    ok = left_value > right_value
                elif op_type is ast.GtE:
                    ok = left_value >= right_value
                elif op_type is ast.In:
                    ok = left_value in right_value
                elif op_type is ast.NotIn:
                    ok = left_value not in right_value
                elif op_type is ast.Is:
                    ok = left_value is right_value
                else:
                    ok = left_value is not right_value
                if not ok:
                    return False
                left_value = right_value
            return True

        return compare
    if node_type is ast.IfExp:
        test = _compile_expr(node.test, n_params)
        body = _compile_expr(node.body, n_params)
        orelse = _compile_expr(node.orelse, n_params)
        return lambda env, ctx: body(env, ctx) if test(env, ctx) else orelse(env, ctx)
    if node_type is ast.Call:
        func = _compile_expr(node.func, n_params)
        args = [_compile_expr(a, n_params) for a in node.args]

        def call(env, ctx, func=func, args=args):
            callable_value = func(env, ctx)
            return callable_value(*[arg(env, ctx) for arg in args])

        return call
    if node_type is ast.Subscript:
        container = _compile_expr(node.value, n_params)
        key = _compile_expr(node.slice, n_params)
        cache = getattr(node, "_inline_cache", None)
        if cache is None:
            return lambda env, ctx: container(env, ctx)[key(env, ctx)]
        site_id = cache["site_id"]

        def subscript_cached(env, ctx, container=container, key=key,
                             site_id=site_id):
            container_value = container(env, ctx)
            key_value = key(env, ctx)
            if type(container_value) in _PLAIN_CONTAINER_TYPES \
                    and type(key_value) in _SCALAR_TYPES:
                entry = ctx.inline_caches.get(site_id)
                if entry is not None and entry[0] == id(container_value) \
                        and type(entry[2]) is type(key_value) \
                        and entry[2] == key_value:
                    return entry[3]
                result = container_value[key_value]
                ctx.inline_caches[site_id] = (
                    id(container_value), container_value, key_value, result,
                )
                return result
            return container_value[key_value]

        return subscript_cached
    if node_type is ast.List:
        elts = [_compile_expr(e, n_params) for e in node.elts]
        return lambda env, ctx: [elt(env, ctx) for elt in elts]
    if node_type is ast.Tuple:
        elts = [_compile_expr(e, n_params) for e in node.elts]
        return lambda env, ctx: tuple(elt(env, ctx) for elt in elts)
    if node_type is ast.Dict:
        pairs = [(_compile_expr(k, n_params), _compile_expr(v, n_params))
                 for k, v in zip(node.keys, node.values)]

        def build_dict(env, ctx, pairs=pairs):
            result = {}
            for key_fn, value_fn in pairs:
                result[key_fn(env, ctx)] = value_fn(env, ctx)
            return result

        return build_dict
    if node_type is ast.Slice:
        lower = _compile_expr(node.lower, n_params) if node.lower is not None else None
        upper = _compile_expr(node.upper, n_params) if node.upper is not None else None
        step = _compile_expr(node.step, n_params) if node.step is not None else None
        return lambda env, ctx: slice(
            lower(env, ctx) if lower is not None else None,
            upper(env, ctx) if upper is not None else None,
            step(env, ctx) if step is not None else None,
        )
    raise AssertionError(f"unvalidated expression node: {node_type.__name__}")


def _compile_assigner(target, n_params):
    """Return f(value, env, ctx) assigning value to target."""
    target_type = type(target)
    if target_type is ast.Name:
        slot = target._slot

        def assign_name(value, env, ctx, slot=slot):
            env[slot] = value

        return assign_name
    if target_type in (ast.Tuple, ast.List):
        assigners = [_compile_assigner(elt, n_params) for elt in target.elts]
        expected = len(target.elts)

        def assign_unpack(value, env, ctx, assigners=assigners,
                          expected=expected):
            iterator = iter(value)
            values = []
            for _ in range(expected):
                try:
                    values.append(next(iterator))
                except StopIteration:
                    raise ValueError(
                        f"not enough values to unpack (expected {expected}, "
                        f"got {len(values)})"
                    ) from None
            try:
                next(iterator)
            except StopIteration:
                pass
            else:
                raise ValueError(
                    f"too many values to unpack (expected {expected})"
                )
            for assigner, item in zip(assigners, values):
                assigner(item, env, ctx)

        return assign_unpack
    if target_type is ast.Subscript:
        container = _compile_expr(target.value, n_params)
        key = _compile_expr(target.slice, n_params)

        def assign_subscript(value, env, ctx, container=container, key=key):
            container(env, ctx)[key(env, ctx)] = value

        return assign_subscript
    raise AssertionError(f"unvalidated target node: {target_type.__name__}")


def _compile_block(stmts, n_params):
    compiled = [_compile_stmt(stmt, n_params) for stmt in stmts]
    if not compiled:
        return lambda env, ctx: None
    if len(compiled) == 1:
        return compiled[0]

    def run_block(env, ctx, compiled=compiled):
        for stmt_fn in compiled:
            stmt_fn(env, ctx)

    return run_block


def _compile_stmt(node, n_params):
    node_type = type(node)
    if node_type is ast.Assign:
        value = _compile_expr(node.value, n_params)
        assigners = [_compile_assigner(t, n_params) for t in node.targets]
        count = _node_count(node)

        def assign(env, ctx, value=value, assigners=assigners, count=count):
            _step(ctx, count)
            result = value(env, ctx)
            for assigner in assigners:
                assigner(result, env, ctx)

        return assign
    if node_type is ast.AugAssign:
        value = _compile_expr(node.value, n_params)
        op_type = type(node.op)
        inplace = _INPLACE_OPS[op_type]
        count = _node_count(node)
        if type(node.target) is ast.Name:
            slot = node.target._slot
            name = node.target.id

            def aug_name(env, ctx, value=value, slot=slot, name=name,
                         inplace=inplace, op_type=op_type, count=count):
                _step(ctx, count)
                current = env[slot]
                if current is _UNBOUND:
                    raise UnboundLocalError(
                        f"local variable {name!r} referenced before assignment"
                    )
                rhs = value(env, ctx)
                if op_type is ast.Pow or op_type is ast.Mult:
                    _check_binop_size(op_type, current, rhs)
                env[slot] = inplace(current, rhs)

            return aug_name
        container = _compile_expr(node.target.value, n_params)
        key = _compile_expr(node.target.slice, n_params)

        def aug_subscript(env, ctx, value=value, container=container, key=key,
                          inplace=inplace, op_type=op_type, count=count):
            _step(ctx, count)
            container_value = container(env, ctx)
            key_value = key(env, ctx)
            current = container_value[key_value]
            rhs = value(env, ctx)
            if op_type is ast.Pow or op_type is ast.Mult:
                _check_binop_size(op_type, current, rhs)
            container_value[key_value] = inplace(current, rhs)

        return aug_subscript
    if node_type is ast.If:
        test = _compile_expr(node.test, n_params)
        body = _compile_block(node.body, n_params)
        orelse = _compile_block(node.orelse, n_params)
        count = 1 + _node_count(node.test)
        pruned_hot = getattr(node, "_pruned_hot", None)
        if pruned_hot is not None:
            def if_pruned(env, ctx, test=test, body=body, count=count,
                          pruned_hot=pruned_hot):
                _step(ctx, count)
                if bool(test(env, ctx)) != pruned_hot:
                    raise _Deopt()
                body(env, ctx)

            return if_pruned

        def if_stmt(env, ctx, test=test, body=body, orelse=orelse,
                    count=count):
            _step(ctx, count)
            if test(env, ctx):
                body(env, ctx)
            else:
                orelse(env, ctx)

        return if_stmt
    if node_type is ast.While:
        test = _compile_expr(node.test, n_params)
        body = _compile_block(node.body, n_params)
        orelse = _compile_block(node.orelse, n_params)
        count = 1 + _node_count(node.test)

        def while_stmt(env, ctx, test=test, body=body, orelse=orelse,
                       count=count):
            while True:
                _step(ctx, count)
                if not test(env, ctx):
                    orelse(env, ctx)
                    break
                try:
                    body(env, ctx)
                except _Break:
                    break
                except _Continue:
                    continue

        return while_stmt
    if node_type is ast.For:
        iterable = _compile_expr(node.iter, n_params)
        assigner = _compile_assigner(node.target, n_params)
        body = _compile_block(node.body, n_params)
        orelse = _compile_block(node.orelse, n_params)
        count = 1 + _node_count(node.iter) + _node_count(node.target)

        def for_stmt(env, ctx, iterable=iterable, assigner=assigner,
                     body=body, orelse=orelse, count=count):
            _step(ctx, count)
            iterator = iter(iterable(env, ctx))
            exhausted = True
            for item in iterator:
                _step(ctx, 1)
                assigner(item, env, ctx)
                try:
                    body(env, ctx)
                except _Break:
                    exhausted = False
                    break
                except _Continue:
                    continue
            if exhausted:
                orelse(env, ctx)

        return for_stmt
    if node_type is ast.Return:
        value = _compile_expr(node.value, n_params) if node.value is not None else None
        count = _node_count(node)

        def return_stmt(env, ctx, value=value, count=count):
            _step(ctx, count)
            raise _Return(value(env, ctx) if value is not None else None)

        return return_stmt
    if node_type is ast.Expr:
        value = _compile_expr(node.value, n_params)
        count = _node_count(node)

        def expr_stmt(env, ctx, value=value, count=count):
            _step(ctx, count)
            value(env, ctx)

        return expr_stmt
    if node_type is ast.Pass:
        def pass_stmt(env, ctx):
            _step(ctx, 1)

        return pass_stmt
    if node_type is ast.Break:
        def break_stmt(env, ctx):
            _step(ctx, 1)
            raise _Break()

        return break_stmt
    if node_type is ast.Continue:
        def continue_stmt(env, ctx):
            _step(ctx, 1)
            raise _Continue()

        return continue_stmt
    raise AssertionError(f"unvalidated statement node: {node_type.__name__}")


def _compile_specialised(spec_def, n_params):
    return _compile_block(spec_def.body, n_params)
