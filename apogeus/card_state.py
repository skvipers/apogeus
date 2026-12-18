"""Bounded card-local values, predicates and edits. Nothing here executes model code."""
import operator
import re

from .card_blocks import InvalidCard, check, label

NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,31}")
SLOT = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]{0,31})\}")
LIMIT = 1_000_000
MATH = {"sum": operator.add, "sub": operator.sub, "mul": operator.mul}
COMPARE = {"gt": operator.gt, "gte": operator.ge, "lt": operator.lt, "lte": operator.le}

HINT = """For counters or inventory declare top-level "vars":{"coins":3,"bag":[],"open":false}.
Optional "computed":{"left":{"sub":[10,"coins"]},"size":{"count":"bag"}}. Use sum/sub/mul with two
integers or base variable names. Use {coins}, {bag}, {left} in text, button labels and scriptable_message.
On a button, "when":{"coins":{"gte":2},"bag":{"lacks":"key"}} requires ALL conditions.
Use literal equality, gt/gte/lt/lte, has/lacks. "change":{"coins":{"inc":-2},"bag":{"add":"key"}}
updates on tap. Use inc for integers, add/remove for inventory, set for a scalar of the same type.
A change without to or continue stays on this screen. Never write computed values."""


def scalar(value):
    if type(value) is int:
        check(abs(value) <= LIMIT, "Integer must be in -1000000..1000000")
    elif type(value) is not bool:
        label(value, 80)


def operation(spec):
    check(isinstance(spec, dict) and len(spec) == 1, "Expected exactly one operation per variable")
    return next(iter(spec.items()))


def values(program):
    base = program.get("vars", {})
    formulas = program.get("computed", {})
    check(isinstance(base, dict) and isinstance(formulas, dict), "vars and computed must be objects")
    check(len(base) <= 24 and len(formulas) <= 16 and not base.keys() & formulas.keys(),
          "Declare up to 24 vars and 16 computed values with distinct names")
    for key in (*base, *formulas):
        check(NAME.fullmatch(key) and key != "input", "Use variable names [A-Za-z_][A-Za-z0-9_]{0,31} except input")
    for value in base.values():
        if isinstance(value, list):
            check(len(value) <= 20, "Inventory has at most 20 entries")
            for entry in value:
                label(entry, 40)
            check(len(set(value)) == len(value), "Inventory entries must be unique")
        else:
            scalar(value)

    def number(arg):
        if isinstance(arg, str):
            arg = base.get(arg)
        check(type(arg) is int and abs(arg) <= LIMIT, "Formula requires integers or integer vars, not other formulas")
        return arg

    result = dict(base)
    for name, spec in formulas.items():
        op, args = operation(spec)
        if op == "count":
            check(isinstance(args, str) and isinstance(base.get(args), list), "count requires an inventory variable name")
            result[name] = len(base[args])
        else:
            check(op in MATH and isinstance(args, list) and len(args) == 2, "Use sum, sub or mul with two arguments")
            result[name] = MATH[op](number(args[0]), number(args[1]))
    return result


def allowed(when, current, depth=0):
    check(isinstance(when, dict), "when must be an object")
    check(depth <= 8, "Nest conditions at most 8 levels deep")
    answer = True
    for key, spec in when.items():
        # A v1 variable may itself be named and/or/not.
        if key not in current and key in ("and", "or", "not"):
            if key == "not":
                answer &= not allowed(spec, current, depth + 1)
            else:
                check(isinstance(spec, list) and 1 <= len(spec) <= 64,
                      "and/or require 1..64 conditions")
                # Always validate all branches, including unreachable ones.
                results = [allowed(term, current, depth + 1) for term in spec]
                answer &= all(results) if key == "and" else any(results)
            continue
        check(key in current, f"when refers to undeclared variable {key[:32]!r}")
        value = current[key]
        if not isinstance(spec, dict):
            check(type(spec) is type(value) and not isinstance(value, list), "Condition must match the scalar type")
            answer &= value == spec
        else:
            op, arg = operation(spec)
            if op in ("eq", "ne"):
                check(isinstance(arg, str) and arg in current and type(current[arg]) is type(value)
                      and not isinstance(value, list), "eq/ne require another scalar variable of the same type")
                answer &= (value == current[arg]) == (op == "eq")
            elif op in ("has", "lacks"):
                check(isinstance(value, list), "has and lacks require an inventory")
                label(arg, 40)
                answer &= (arg in value) == (op == "has")
            else:
                check(op in COMPARE and type(value) is int and type(arg) is int, "Use gt/gte/lt/lte for integers")
                answer &= COMPARE[op](value, arg)
    return answer


def change(program, edits, *, validate_only=False):
    """Validate even unreachable edits. Runtime capacity depends on the current turn."""
    check(isinstance(edits, dict) and edits, "change must be a nonempty object")
    updated = dict(program.get("vars", {}))
    for key, spec in edits.items():
        check(key in updated, f"change requires a writable variable declared in vars: {key[:32]!r}")
        old = updated[key]
        op, arg = operation(spec)
        if op == "set":
            scalar(arg)
            check(type(old) is type(arg), "set must preserve the scalar type")
            updated[key] = arg
        elif op == "inc":
            check(type(old) is int and type(arg) is int and 0 < abs(arg) <= LIMIT,
                  "inc requires an integer counter and a nonzero integer step up to 1000000")
            if not validate_only:
                scalar(old + arg)
                updated[key] = old + arg
        else:
            check(op in ("add", "remove") and isinstance(old, list), "Use add/remove for inventory, inc/set for scalars")
            label(arg, 40)
            if validate_only:
                continue
            if op == "add":
                check(len(old) < 20 and arg not in old)
                updated[key] = [*old, arg]
            else:
                check(arg in old)
                updated[key] = [entry for entry in old if entry != arg]
    return dict(program, vars=updated)


def enabled(program, control, current):
    if not allowed(control.get("when", {}), current):
        return False
    if "change" in control:
        try:
            change(program, control["change"])
        except InvalidCard:
            return False
    return True


def render(text, current, answer=""):
    def replace(match):
        key = match[1]
        if key == "input":
            return answer
        value = current.get(key, match[0])
        if isinstance(value, list):
            return ", ".join(value) or "—"
        return str(value).lower() if isinstance(value, bool) else str(value)
    return SLOT.sub(replace, text)
