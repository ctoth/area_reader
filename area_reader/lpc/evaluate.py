"""What an LPC object's setup functions do, worked out without a driver.

An area file describes its room or monster by calling functions from
``create()``.  This module walks those calls in order.  Whatever is constant is
computed; whatever needs a running game stays as its LPC text, so that nothing
is guessed and nothing goes missing.
"""

from attr import Factory, attr, attributes

from area_reader.lpc import lexer
from area_reader.lpc.lexer import LpcSyntaxError
from area_reader.lpc.parser import Node, Parser, Program

MAX_CALL_DEPTH = 16
INTEGER_BITS = 64
ARRIVAL = "<arrival>"
"""Name of the ``SetupCall`` for an object that code makes and moves into this one."""
MOVES = frozenset({"move", "eventMove", "move_object"})


@attributes(frozen=True)
class LpcExpression:
    """LPC code whose value exists only in a running game."""

    code = attr(type=str)


@attributes
class LpcMapping:
    """An LPC mapping in source order. Its keys may be arrays, which no Python ``dict`` could hold."""

    entries = attr(default=Factory(list), type=list)
    """``[key, value]`` pairs."""


@attributes(slots=True, eq=False)
class Clone:
    """An object made by ``new("...")`` while the setup functions run."""

    path = attr()
    code = attr()


@attributes(slots=True, eq=False)
class SetupCall:
    """One call made while an object sets itself up."""

    name = attr()
    receiver = attr()
    """The LPC code of the object called, or ``None`` for a call in the object itself."""
    arguments = attr()
    node = attr()
    program = attr()
    condition = attr()
    """The LPC test that must hold for the call to happen, or ``None`` when it always does."""
    function = attr()
    statement = attr(default=None)
    """The whole statement, when the call is all there is to it."""


class NotConstant(Exception):
    """The value depends on the running game."""


def wrapped(value):
    """Keep an integer in the driver's 64 bits."""
    half = 1 << (INTEGER_BITS - 1)
    return (value + half) % (1 << INTEGER_BITS) - half


def is_constant(value):
    if isinstance(value, list):
        return all(map(is_constant, value))
    if isinstance(value, LpcMapping):
        return all(is_constant(key) and is_constant(item) for key, item in value.entries)
    return isinstance(value, (int, float, str))


def truth(value):
    """LPC truth: only the numbers zero are false; an empty string or array is true."""
    return not (isinstance(value, (int, float)) and value == 0)


def arithmetic(operator, left, right):
    if not isinstance(left, int) or not isinstance(right, int):
        return real_arithmetic(operator, left, right)
    if operator in ("/", "%"):
        if right == 0:
            raise NotConstant
        quotient = abs(left) // abs(right) * (1 if (left < 0) == (right < 0) else -1)
        return wrapped(quotient if operator == "/" else left - quotient * right)
    if operator in ("<<", ">>") and right < 0:
        raise NotConstant
    results = {
        "-": lambda: left - right,
        "+": lambda: left + right,
        "*": lambda: left * right,
        "&": lambda: left & right,
        "|": lambda: left | right,
        "^": lambda: left ^ right,
        "<<": lambda: left << (right & (INTEGER_BITS - 1)),
        ">>": lambda: left >> (right & (INTEGER_BITS - 1)),
    }
    return wrapped(results[operator]())


def real_arithmetic(operator, left, right):
    if not isinstance(left, (int, float)) or not isinstance(right, (int, float)):
        raise NotConstant
    if operator == "+":
        return left + right
    if operator == "-":
        return left - right
    if operator == "*":
        return left * right
    if operator == "/" and right:
        return left / right
    raise NotConstant


def add(left, right):
    if isinstance(left, str) and isinstance(right, str):
        return left + right
    if isinstance(left, str) and isinstance(right, int):
        return left + str(right)
    if isinstance(left, int) and isinstance(right, str):
        return str(left) + right
    if isinstance(left, list) and isinstance(right, list):
        return left + right
    if isinstance(left, LpcMapping) and isinstance(right, LpcMapping):
        if not all(is_constant(key) for key, _value in left.entries + right.entries):
            raise NotConstant
        replaced = [key for key, _value in right.entries]
        return LpcMapping([entry for entry in left.entries if entry[0] not in replaced] + right.entries)
    return arithmetic("+", left, right)


def compare(operator, left, right):
    if operator in ("==", "!="):
        if isinstance(left, (list, LpcMapping)) or isinstance(right, (list, LpcMapping)):
            raise NotConstant  # arrays and mappings compare by identity
        return int((left == right) is (operator == "=="))
    if isinstance(left, str) is not isinstance(right, str) or isinstance(left, (list, LpcMapping)):
        raise NotConstant
    return int(
        {
            "<": lambda: left < right,
            "<=": lambda: left <= right,
            ">": lambda: left > right,
            ">=": lambda: left >= right,
        }[operator]()
    )


class Evaluator:
    """Run one program's setup functions.

    ``parents(program)`` returns the ``(name, Program)`` pairs of the inherited
    files whose code should run too: those that belong to the area.
    """

    def __init__(self, program, parents=None):
        self.program = program
        self.parents = parents or (lambda inherited: [])
        self.calls = []
        self.conditions = []
        self.entered = set()
        self.function = ""
        self.depth = 0
        self.globals = {}
        self._load_globals(program, set())
        self.frame = {}

    def _load_globals(self, program, seen):
        if id(program) in seen:
            return
        seen.add(id(program))
        for _name, parent in self.parents(program):
            self._load_globals(parent, seen)
        self.frame = self.globals
        for variable in program.variables:
            _type, name, value = variable.parts
            self.globals[name] = 0 if value is None else self.value(value, program)

    # Functions

    def find(self, name, program=None, seen=None):
        """Return ``(program, function)`` for a name as inheritance finds it, or ``None``."""
        program = program or self.program
        seen = set() if seen is None else seen
        if id(program) in seen:
            return None
        seen.add(id(program))
        function = program.function(name)
        if function is not None:
            return program, function
        return self.find_inherited(name, program, seen=seen)

    def find_inherited(self, name, program, parent_name=None, seen=None):
        for inherited, parent in reversed(self.parents(program)):
            if parent_name is None or inherited == parent_name:
                found = self.find(name, parent, seen)
                if found is not None:
                    return found
        return None

    def run(self, name):
        """Run a function by name. Return whether the object has it."""
        found = self.find(name)
        if found is None:
            return False
        self.invoke(*found, ())
        return True

    def invoke(self, program, function, arguments):
        if self.depth >= MAX_CALL_DEPTH:
            return
        outer = self.frame, self.function, len(self.conditions)
        self.entered.add(function.name)
        self.depth += 1
        self.frame = self._parameters(function, arguments)
        self.function = function.name
        try:
            self.execute(function.body, program)
        finally:
            self.depth -= 1
            self.frame, self.function = outer[:2]
            del self.conditions[outer[2] :]

    def _parameters(self, function, arguments):
        frame = {}
        for position, (_type, name, _default) in enumerate(function.parameters):
            if name is not None:
                frame[name] = arguments[position] if position < len(arguments) else 0
        return frame

    # Statements

    def execute(self, node, program):
        """Run a statement. Return ``True`` when nothing after it can run."""
        kind = node.kind
        if kind == "block":
            return any(self.execute(statement, program) for statement in node[0])
        if kind == "do":
            self.effect(node[0], program, node)
        elif kind == "declare":
            for _type, name, value in node[0]:
                if value is not None:
                    self.effect(value, program, None)
                self.frame[name] = 0 if value is None else self.value(value, program)
        elif kind == "return":
            if node[0] is not None:
                self.effect(node[0], program, None)
            return True
        elif kind == "if":
            return self.choose(node, program)
        elif kind == "loop":
            word, body, *control = node.parts
            names = control[0] if word == "foreach" else ()
            if word == "for" and control[0] is not None:
                start = control[0]
                if start.kind == "declare":
                    self.execute(start, program)
                    names = [name for _type, name, _value in start[0]]
                else:
                    self.effect(start, program, None)
            head = {
                "while": lambda: f"while ({program.code(control[0])})",
                "do": lambda: f"do while ({program.code(control[0])})",
                "foreach": lambda: f"foreach ({', '.join(names)} in {program.code(control[1])})",
                "for": lambda: "for ({})".format("; ".join(program.code(part) if part else "" for part in control)),
            }[word]()
            self.uncertain(body, program, head, (*names, *assigned_names(node)))
        elif kind == "switch":
            self.effect(node[0], program, None)
            self.uncertain(node[1], program, f"switch ({program.code(node[0])})", assigned_names(node))
        return False

    def uncertain(self, body, program, condition, names):
        """Run code that may run any number of times, or not at all."""
        for name in names:
            self.forget(name)
        self.conditions.append(condition)
        depth = len(self.conditions)
        self.execute(body, program)
        del self.conditions[depth - 1 :]
        for name in names:
            self.forget(name)

    def forget(self, name):
        scope = self.frame if name in self.frame or name not in self.globals else self.globals
        scope[name] = LpcExpression(name)

    def choose(self, node, program):
        test, then, otherwise = node.parts
        self.effect(test, program, None)
        value = self.value(test, program)
        if is_constant(value):
            chosen = then if truth(value) else otherwise
            if chosen is None:
                return False
            if asks_clonep(test) and only_returns(chosen):
                # "if (!clonep()) return;" only spares the blueprint the work; its clones still do it.
                return False
            return self.execute(chosen, program)

        text = program.code(test)
        before = dict(self.frame), dict(self.globals)
        depth = len(self.conditions)
        self.conditions.append(text)
        then_ends = self.execute(then, program)
        del self.conditions[depth:]
        after = dict(self.frame), dict(self.globals)
        self._restore(before)
        otherwise_ends = False
        if otherwise is not None:
            self.conditions.append(f"!({text})")
            otherwise_ends = self.execute(otherwise, program)
            del self.conditions[depth:]
        if then_ends and otherwise_ends:
            return True
        if then_ends:
            self.conditions.append(f"!({text})")
        elif otherwise_ends:
            self.conditions.append(text)
            self._restore(after)
        else:
            for scope, other in zip((self.frame, self.globals), after, strict=True):
                for name in {*scope, *other}:
                    if name not in scope or name not in other or scope[name] is not other[name]:
                        scope[name] = LpcExpression(name)
        return False

    def _restore(self, scopes):
        for scope, saved in zip((self.frame, self.globals), scopes, strict=True):
            scope.clear()
            scope.update(saved)

    # Effects of expressions

    def effect(self, node, program, statement):
        """Record the calls an expression makes and the variables it sets."""
        kind = node.kind
        if kind == "group":
            self.effect(node[0], program, statement)
        elif kind == "comma":
            self.effect(node[0], program, None)
            self.effect(node[1], program, None)
        elif kind == "assign":
            self.effect(node[2], program, None)
            self.assign(node, program)
        elif kind == "postfix" or (kind == "unary" and node[0] in ("++", "--", "ref")):
            if node[1].kind == "name":
                self.step(node, node[1][0])
        elif kind in ("cast", "unary"):
            self.effect(node[1], program, None)
        elif kind == "binary":
            self.effect(node[1], program, None)
            if node[0] in ("&&", "||", "??"):
                test = program.code(node[1])
                self.conditions.append(test if node[0] == "&&" else f"!({test})")
                depth = len(self.conditions)
                self.effect(node[2], program, None)
                del self.conditions[depth - 1 :]
            else:
                self.effect(node[2], program, None)
        elif kind == "ternary":
            self.effect(node[0], program, None)
            test = program.code(node[0])
            for part, condition in ((node[1], test), (node[2], f"!({test})")):
                self.conditions.append(condition)
                depth = len(self.conditions)
                self.effect(part, program, None)
                del self.conditions[depth - 1 :]
        elif kind == "method":
            self.method(node, program, statement)
        elif kind == "call":
            self.call(node, program, statement)

    def assign(self, node, program):
        operator, target, source = node.parts
        while target.kind in ("index", "range", "member", "group"):
            target = target[0]
            operator = None
        if target.kind != "name":
            return
        name = target[0]
        value = self.value(source, program)
        if operator != "=":
            try:
                if operator is None or name not in {**self.globals, **self.frame}:
                    raise NotConstant
                value = self.operate(operator[:-1], self.lookup(name), value)
            except NotConstant:
                value = LpcExpression(name)
        scope = self.frame if name in self.frame or name not in self.globals else self.globals
        scope[name] = value

    def step(self, node, name):
        """Run ``name++`` or ``name--``.

        A variable that no file read here declares belongs to a library object.
        Library rooms count nested ``create()`` calls in one, so that only the
        outermost calls ``setup()``; like every variable of an object it starts at 0.
        """
        operator = next(part for part in node.parts if isinstance(part, str))
        scope = self.frame if name in self.frame else self.globals
        value = scope.get(name, 0)
        if operator in ("++", "--") and isinstance(value, (int, float)):
            scope[name] = value + (1 if operator == "++" else -1)
        else:
            self.forget(name)

    def lookup(self, name):
        value = self.frame.get(name, self.globals.get(name))
        if value is None or isinstance(value, (LpcExpression, Clone)):
            raise NotConstant
        return value

    def record(self, name, receiver, nodes, node, program, statement):
        self.calls.append(
            SetupCall(
                name,
                receiver,
                [exported(self.value(argument, program)) for argument in nodes],
                node,
                program,
                " && ".join(self.conditions) or None,
                self.function,
                statement,
            )
        )

    def call(self, node, program, statement):
        name, arguments = node.parts
        if name == "move_object" and len(arguments) == 2 and is_this_object(arguments[1]):
            clone = self.clone(arguments[0], program)
            if clone is not None:
                self.arrive(clone, node, program, statement)
                return
        parent_name, scoped, plain = name.rpartition("::")
        if scoped and parent_name != "efun":
            found = self.find_inherited(plain, program, parent_name or None)
        elif scoped:
            found = None
        else:
            found = self.find(name)
        if found is not None:
            self.invoke(*found, [self.value(argument, program) for argument in arguments])
        elif not scoped or parent_name == "efun":
            self.record(plain, None, arguments, node, program, statement)

    def method(self, node, program, statement):
        target, name, arguments = node.parts
        if is_this_object(target):
            self.call(Node("call", (name, arguments), node.first, node.last), program, statement)
            return
        if name in MOVES and arguments and is_this_object(arguments[0]):
            clone = self.clone(target, program)
            if clone is not None:
                self.arrive(clone, node, program, statement)
                return
        if target.kind in ("call", "method", "group"):
            self.effect(target, program, None)
        self.record(name, program.code(target), arguments, node, program, statement)

    def clone(self, node, program):
        value = None
        if node.kind == "group":
            return self.clone(node[0], program)
        if node.kind == "assign":
            return self.clone(node[2], program)
        if node.kind == "name":
            value = self.frame.get(node[0], self.globals.get(node[0]))
        elif node.kind == "call":
            value = self.value(node, program)
        return value if isinstance(value, Clone) else None

    def arrive(self, clone, node, program, statement):
        """Record an object that the code makes and moves into this one."""
        self.record(ARRIVAL, None, (), node, program, statement)
        self.calls[-1].arguments = [exported(clone.path)]

    # Values

    def value(self, node, program):
        try:
            return self.constant(node, program)
        except NotConstant:
            return LpcExpression(program.code(node))

    def constant(self, node, program):
        kind = node.kind
        if kind in (lexer.STRING, "constant"):
            return node[0]
        if kind == "name":
            if node[0] not in self.frame and node[0] not in self.globals:
                raise NotConstant
            value = self.frame.get(node[0], self.globals.get(node[0]))
            if isinstance(value, LpcExpression):
                raise NotConstant
            return value
        if kind == "joined":
            left, right = (self.constant(part, program) for part in node.parts)
            if not isinstance(left, str) or not isinstance(right, str):
                raise NotConstant
            return left + right
        if kind == "group":
            return self.constant(node[0], program)
        if kind == "array":
            if any(value.kind == "spread" for value in node[0]):
                raise NotConstant
            return [self.value(value, program) for value in node[0]]
        if kind == "mapping":
            return LpcMapping([[self.value(key, program), self.value(value, program)] for key, value in node[0]])
        if kind == "cast":
            return self.cast(node[0], self.constant(node[1], program))
        if kind == "unary":
            return self.negate(node[0], self.constant(node[1], program))
        if kind == "binary":
            return self.short_circuit(node, program)
        if kind == "ternary":
            test = self.constant(node[0], program)
            if not is_constant(test):
                raise NotConstant
            return self.constant(node[1] if truth(test) else node[2], program)
        if kind == "assign" and node[0] == "=":
            return self.constant(node[2], program)
        if kind == "call":
            return self.result(node, program)
        raise NotConstant

    def result(self, node, program):
        name, arguments = node.parts
        if name in ("new", "clone_object") and arguments:
            return Clone(self.value(arguments[0], program), program.code(node))
        if name == "clonep":
            return 0
        found = self.find(name) if "::" not in name else None
        if found is None or self.depth >= MAX_CALL_DEPTH:
            raise NotConstant
        owner, function = found
        body = [statement for statement in function.body[0] if statement.kind != "empty"]
        if len(body) != 1 or body[0].kind != "return" or body[0][0] is None:
            raise NotConstant
        outer = self.frame
        passed = [self.value(argument, program) for argument in arguments]
        self.frame = self._parameters(function, passed)
        self.depth += 1
        try:
            value = self.constant(body[0][0], owner)
        finally:
            self.depth -= 1
            self.frame = outer
        if not is_constant(value):
            raise NotConstant  # its text would name the other function's variables
        return value

    def short_circuit(self, node, program):
        operator, left, right = node.parts
        first = self.constant(left, program)
        if operator in ("&&", "||"):
            if not is_constant(first):
                raise NotConstant
            if truth(first) is (operator == "||"):
                return first
            return self.constant(right, program)
        return self.operate(operator, first, self.constant(right, program))

    def operate(self, operator, left, right):
        if any(isinstance(value, (LpcExpression, Clone)) for value in (left, right)):
            raise NotConstant
        if operator == "+":
            return add(left, right)
        if operator in ("==", "!=", "<", "<=", ">", ">="):
            return compare(operator, left, right)
        if operator in ("??", "&&", "||"):
            raise NotConstant
        return arithmetic(operator, left, right)

    def cast(self, type_name, value):
        kinds = {"string": str, "int": int, "float": float, "mapping": LpcMapping, "mixed": object, "object": Clone}
        expected = list if type_name.endswith(("*", "array")) else kinds.get(type_name)
        if expected is None or not isinstance(value, expected):
            raise NotConstant
        return value

    def negate(self, operator, value):
        if operator == "!" and is_constant(value):
            return int(not truth(value))
        if operator == "-" and isinstance(value, (int, float)):
            return -value
        if operator == "~" and isinstance(value, int):
            return ~value
        raise NotConstant


def exported(value):
    """Replace objects that exist only during the walk by the code that makes them."""
    if isinstance(value, Clone):
        return LpcExpression(value.code)
    if isinstance(value, list):
        return [exported(item) for item in value]
    if isinstance(value, LpcMapping):
        return LpcMapping([[exported(key), exported(item)] for key, item in value.entries])
    return value


def is_this_object(node):
    return node.kind == "call" and node[0] == "this_object"


def only_returns(node):
    if node.kind == "block":
        return len(node[0]) == 1 and only_returns(node[0][0])
    return node.kind == "return"


def nodes_in(value):
    """Yield every node below a node or a tuple of nodes, itself included."""
    if isinstance(value, Node):
        yield value
        value = value.parts
    if isinstance(value, tuple):
        for part in value:
            yield from nodes_in(part)


def asks_clonep(node):
    return any(part.kind == "call" and part[0] == "clonep" for part in nodes_in(node))


def assigned_names(node):
    """Return the variables that running a statement may change."""
    names = set()
    for part in nodes_in(node):
        target = None
        if part.kind in ("assign", "postfix") or part.kind == "unary" and part[0] in ("++", "--", "ref"):
            target = part[1]
        elif part.kind == "declare":
            names.update(name for _type, name, _value in part[0])
        while target is not None and target.kind in ("index", "range", "member", "group"):
            target = target[0]
        if target is not None and target.kind == "name":
            names.add(target[0])
    return tuple(sorted(names))


def condition_value(tokens, filename):
    """Evaluate the expanded tokens of an ``#if`` line, where an unknown name is 0."""
    parser = Parser(tokens, filename)
    node = parser.expression()
    if parser.token.kind != lexer.END:
        parser.fail("unexpected text in #if expression")
    evaluator = Evaluator(Program(tokens))
    evaluator.globals = {part[0]: 0 for part in nodes_in(node) if part.kind == "name"}
    try:
        return evaluator.constant(node, evaluator.program)
    except NotConstant:
        raise LpcSyntaxError("#if expression is not constant", filename, tokens[-1].line) from None
