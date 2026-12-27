"""The LPC grammar of FluffOS (``src/compiler/internal/grammar.y``) as a syntax tree.

One thing is accepted that the driver refuses: a name standing next to a string,
as in ``ROOM_DIR "church"``.  That is what is left of a macro whose header is not
at hand, and areas are usually passed around without their mudlib.
"""

from attr import attr, attributes

from area_reader.lpc import lexer
from area_reader.lpc.lexer import LpcSyntaxError

MODIFIERS = frozenset(
    {"async", "nomask", "nosave", "private", "protected", "public", "static", "varargs"},
)
BASIC_TYPES = frozenset({"buffer", "float", "function", "int", "mapping", "mixed", "object", "string", "void"})
CLASS_WORDS = frozenset({"class", "struct"})
TYPE_WORDS = BASIC_TYPES | CLASS_WORDS | {"array", "promise"}
STATEMENT_WORDS = frozenset(
    {"break", "case", "continue", "default", "do", "else", "for", "foreach", "if", "return", "switch", "while"}
)
RESERVED = (
    MODIFIERS
    | TYPE_WORDS
    | STATEMENT_WORDS
    | {
        "acatch",
        "asm",
        "await",
        "catch",
        "efun",
        "in",
        "inherit",
        "new",
        "parse_command",
        "ref",
        "sscanf",
        "time_expression",
    }
)
OPTIONAL_WORDS = frozenset({"array", "async", "class", "promise", "ref", "struct"})
"""Words that are keywords only in some driver builds or versions; mudlibs also use them as names."""
ASSIGNMENTS = frozenset({"=", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "<<=", ">>=", "&&=", "||=", "??="})
BINARY = {
    operator: level
    for level, operators in enumerate(
        (("??",), ("||",), ("&&",), ("|",), ("^",), ("&",), ("==", "!="), ("<", "<=", ">", ">="), ("<<", ">>"),
         ("+", "-"), ("*", "/", "%")),
        start=1,
    )
    for operator in operators
}  # fmt: skip


@attributes(slots=True, eq=False, repr=False)
class Node:
    """One piece of syntax: its kind, its parts, and the tokens ``first`` up to but not including ``last``."""

    kind = attr()
    parts = attr()
    first = attr()
    last = attr()

    def __getitem__(self, index):
        return self.parts[index]

    def __repr__(self):
        return f"{self.kind}({', '.join(map(repr, self.parts))})"


@attributes(slots=True, eq=False)
class Function:
    name = attr()
    modifiers = attr()
    type = attr()
    parameters = attr()
    body = attr()
    """The body block, or ``None`` for a prototype."""
    first = attr()
    last = attr()


@attributes(slots=True, eq=False)
class Program:
    tokens = attr()
    source = attr(default="")
    inherits = attr(factory=list)
    """``Node("inherit", (modifiers, path expression))``"""
    functions = attr(factory=list)
    variables = attr(factory=list)
    """``Node("variable", (type, name, initial value or None))``"""
    classes = attr(factory=list)
    """``Node("class", (name, ((type, member), ...)))``"""

    def function(self, name):
        """Return the definition of a function, or ``None`` when it has only a prototype or nothing."""
        return next((item for item in self.functions if item.name == name and item.body is not None), None)

    def span(self, node):
        """Return where a node stands in the source, or ``None`` when no stretch of it is the node alone.

        A node that came from an included file, or is only part of what a macro
        call expands to, has no text of its own there.
        """
        tokens = self.tokens
        inside = tokens[node.first : node.last]
        if not inside or any(token.start < 0 for token in inside):
            return None
        start = inside[0].start
        end = max(token.end for token in inside)
        before = tokens[node.first - 1] if node.first else None
        after = tokens[node.last] if node.last < len(tokens) else None
        if before is not None and before.end > start:
            return None
        if after is not None and after.kind != lexer.END and 0 <= after.start < end:
            return None
        return start, end

    def code(self, node):
        """Return the LPC text of a node, as the author wrote it wherever that is possible."""
        span = self.span(node)
        if span is None:
            return lexer.source_text(self.tokens[node.first : node.last])
        return self.source[span[0] : span[1]]


class Parser:
    def __init__(self, tokens, filename):
        self.tokens = tokens
        self.filename = filename
        self.index = 0

    # Token access

    @property
    def token(self):
        return self.tokens[self.index]

    def at(self, *spellings):
        token = self.tokens[self.index]
        return token.kind in (lexer.OPERATOR, lexer.ID) and token.text in spellings

    def ahead(self, distance, *spellings):
        position = self.index + distance
        if position >= len(self.tokens):
            return False
        token = self.tokens[position]
        return token.kind in (lexer.OPERATOR, lexer.ID) and token.text in spellings

    def accept(self, *spellings):
        if self.at(*spellings):
            self.index += 1
            return True
        return False

    def expect(self, spelling):
        if not self.accept(spelling):
            self.fail(f"expected {spelling!r}")

    def fail(self, reason):
        token = self.token
        raise LpcSyntaxError(f"syntax error at {token.text!r}: {reason}", token.filename or self.filename, token.line)

    def name(self):
        if not self.at_name():
            self.fail("expected a name")
        self.index += 1
        return self.tokens[self.index - 1].text

    def at_name(self, distance=0):
        token = self.tokens[self.index + distance]
        if token.kind != lexer.ID:
            return False
        if token.text in OPTIONAL_WORDS:
            following = self.tokens[self.index + distance + 1]
            return following.kind != lexer.ID or following.text == "in"
        return token.text not in RESERVED

    def at_type(self, distance=0):
        """Whether a type starts here. ``array * x`` and ``array x`` declare; ``array = x`` does not."""
        token = self.tokens[self.index + distance]
        if token.kind != lexer.ID or token.text not in TYPE_WORDS:
            return False
        if token.text not in OPTIONAL_WORDS or not self.at_name(distance):
            return True
        if token.text == "promise" and self.ahead(distance + 1, "<"):
            return self.at_type(distance + 2)
        return token.text in ("array", "promise") and self.ahead(distance + 1, "*") and self.at_name(distance + 2)

    def node(self, kind, first, *parts):
        return Node(kind, parts, first, self.index)

    # Definitions

    def program(self, source=""):
        program = Program(self.tokens, source)
        while self.token.kind != lexer.END:
            self.definition(program)
        return program

    def definition(self, program):
        first = self.index
        if self.accept(";"):
            return
        modifiers = self.modifiers()
        if self.accept(":"):
            return
        if self.accept("inherit"):
            path = self.expression()
            self.expect(";")
            program.inherits.append(self.node("inherit", first, modifiers, path))
            return
        if self.at(*CLASS_WORDS) and self.ahead(2, "{"):
            self.class_definition(program, first)
            return
        type_name = self.type()
        while True:
            star = "*" if self.accept("*") else ""
            name_at = self.index
            name = self.name()
            declared = f"{type_name} {star}".strip() if star else type_name
            if self.at("("):
                program.functions.append(self.function(first, name, modifiers, declared))
                return
            value = self.expression() if self.accept("=") else None
            program.variables.append(self.node("variable", name_at, declared, name, value))
            if not self.accept(","):
                break
        self.expect(";")

    def class_definition(self, program, first):
        self.index += 1
        name = self.name()
        self.expect("{")
        members = []
        while not self.accept("}"):
            type_name = self.type()
            if not type_name:
                self.fail("expected a type")
            while True:
                star = " *" if self.accept("*") else ""
                members.append((type_name + star, self.name()))
                if not self.accept(","):
                    break
            self.expect(";")
        program.classes.append(self.node("class", first, name, tuple(members)))

    def function(self, first, name, modifiers, type_name):
        parameters = self.parameters()
        body = None if self.accept(";") else self.block()
        return Function(name, modifiers, type_name, parameters, body, first, self.index)

    def modifiers(self):
        words = []
        while self.at(*MODIFIERS):
            words.append(self.token.text)
            self.index += 1
        return tuple(words)

    def type(self, *, cast=False):
        """Read an optional basic type, without its ``*``."""
        if self.at(*BASIC_TYPES):
            words = [self.token.text]
            self.index += 1
        elif self.at(*CLASS_WORDS) and not self.at_name():
            self.index += 1
            words = ["class", self.name()]
        elif self.at("promise") and self.at_type():
            self.index += 1
            words = ["promise"]
            if self.accept("<"):
                inner = self.type()
                star = " *" if self.accept("*") else ""
                self.expect(">")
                words = [f"promise<{inner}{star}>"]
        else:
            words = []
        if self.at("array") and (self.at_type() or (words and self.ahead(1, ")") and cast)):
            self.index += 1
            words.append("array")
        return " ".join(words)

    def parameters(self):
        """Read ``(type name, ...)`` as ``(type, name or None, default or None)`` triples."""
        self.expect("(")
        result = []
        while not self.accept(")"):
            type_name = self.type()
            if self.at("&") or (self.at("ref") and (not self.at_name() or self.ahead(1, "*"))):
                self.index += 1
                type_name += " ref"
            if self.accept("*"):
                type_name += " *"
            name = self.name() if self.at_name() else None
            if not type_name and name is None:
                self.fail("expected a parameter")
            default = None
            if self.accept(":"):
                self.expect("(:")
                default = self.comma_expression()
                self.expect(":")
                self.expect(")")
            if self.accept("..."):
                type_name += " ..."
            result.append((type_name, name, default))
            if not self.accept(","):
                self.expect(")")
                break
        return tuple(result)

    # Statements

    def block(self):
        first = self.index
        self.expect("{")
        statements = []
        while not self.accept("}"):
            statements.append(self.statement())
        return self.node("block", first, tuple(statements))

    def at_declaration(self):
        if not self.at_type():
            return False
        # "int::to_string(x)" and "int (int x) { ... }" are expressions.
        return not (self.at(*BASIC_TYPES) and self.ahead(1, "(", "::"))

    def declaration(self):
        first = self.index
        type_name = self.type()
        variables = []
        while True:
            reference = self.accept("&") or (not self.at_name() and self.accept("ref"))
            star = " *" if self.accept("*") else ""
            name = self.name()
            value = self.expression() if self.accept("=") else None
            variables.append((type_name + star + (" ref" if reference else ""), name, value))
            if not self.accept(","):
                break
        return self.node("declare", first, tuple(variables))

    def statement(self):  # noqa: C901, PLR0911 - one branch per statement form
        first = self.index
        if self.at("{"):
            return self.block()
        if self.accept(";"):
            return self.node("empty", first)
        if self.at_declaration():
            node = self.declaration()
            self.expect(";")
            return node
        if self.accept("if"):
            condition = self.parenthesized()
            then = self.statement()
            otherwise = self.statement() if self.accept("else") else None
            return self.node("if", first, condition, then, otherwise)
        if self.accept("while"):
            condition = self.parenthesized()
            return self.node("loop", first, "while", self.statement(), condition)
        if self.accept("do"):
            body = self.statement()
            self.expect("while")
            condition = self.parenthesized()
            self.expect(";")
            return self.node("loop", first, "do", body, condition)
        if self.accept("for"):
            self.expect("(")
            start = None
            if self.at_declaration():
                start = self.declaration()
            elif not self.at(";"):
                start = self.comma_expression()
            self.expect(";")
            condition = None if self.at(";") else self.comma_expression()
            self.expect(";")
            step = None if self.at(")") else self.comma_expression()
            self.expect(")")
            return self.node("loop", first, "for", self.statement(), start, condition, step)
        if self.accept("foreach"):
            self.expect("(")
            names = [self.loop_variable()]
            if self.accept(","):
                names.append(self.loop_variable())
            self.expect("in")
            values = self.expression()
            self.expect(")")
            return self.node("loop", first, "foreach", self.statement(), tuple(names), values)
        if self.accept("switch"):
            value = self.parenthesized()
            return self.node("switch", first, value, self.block())
        if self.at("case"):
            self.index += 1
            low = None if self.at("..") else self.binary(1)
            high = None
            if self.accept("..") and not self.at(":"):
                high = self.binary(1)
            self.expect(":")
            return self.node("case", first, low, high)
        if self.at("default") and self.ahead(1, ":"):
            self.index += 2
            return self.node("case", first, None, None)
        if self.accept("return"):
            value = None if self.at(";") else self.comma_expression()
            self.expect(";")
            return self.node("return", first, value)
        if self.at("break", "continue"):
            word = self.token.text
            self.index += 1
            self.expect(";")
            return self.node(word, first)
        expression = self.comma_expression()
        self.expect(";")
        return self.node("do", first, expression)

    def loop_variable(self):
        self.type()
        if self.at("&") or not self.at_name():
            self.accept("ref", "&")
        self.accept("*")
        return self.name()

    def parenthesized(self):
        self.expect("(")
        node = self.comma_expression()
        self.expect(")")
        return node

    # Expressions

    def comma_expression(self):
        first = self.index
        node = self.expression()
        while self.accept(","):
            node = self.node("comma", first, node, self.expression())
        return node

    def expression(self):
        first = self.index
        node = self.binary(1)
        if self.accept("?"):
            then = self.expression()
            self.expect(":")
            node = self.node("ternary", first, node, then, self.expression())
        return node

    def binary(self, level):
        first = self.index
        left = self.unary()
        while True:
            token = self.token
            operator = token.text if token.kind == lexer.OPERATOR else None
            found = BINARY.get(operator, 0)
            if found < level:
                return left
            self.index += 1
            left = self.node("binary", first, operator, left, self.binary(found + 1))

    def at_cast(self):
        """Tell ``(int)x`` and ``(string *)x`` from a parenthesized expression."""
        if not self.at("(") or not self.ahead(1, *TYPE_WORDS) or (self.at_name(1) and not self.ahead(1, "array")):
            return False
        start = self.index
        self.index += 1
        try:
            found = self.type(cast=True)
            self.accept("*")
            return bool(found) and self.at(")")
        except LpcSyntaxError:
            return False
        finally:
            self.index = start

    def unary(self):
        first = self.index
        if self.at("!", "~", "-", "++", "--"):
            operator = self.token.text
            self.index += 1
            return self.node("unary", first, operator, self.unary())
        if self.at("&") or (self.at("ref") and not self.at_name()):
            self.index += 1
            return self.node("unary", first, "ref", self.unary())
        if self.at("await"):
            self.index += 1
            return self.node("unary", first, "await", self.unary())
        if self.at_cast():
            self.index += 1
            type_name = self.type(cast=True)
            if self.accept("*"):
                type_name += " *"
            self.expect(")")
            return self.node("cast", first, type_name, self.unary())
        node = self.postfix()
        token = self.token
        if token.kind == lexer.OPERATOR:
            if token.text in ASSIGNMENTS:
                self.index += 1
                return self.node("assign", first, token.text, node, self.expression())
            if token.text in ("++", "--"):
                self.index += 1
                return self.node("postfix", first, token.text, node)
        return node

    def postfix(self):
        first = self.index
        node = self.primary()
        while True:
            if self.accept("->"):
                name = self.name_or_keyword()
                if self.at("(", "(:"):
                    node = self.node("method", first, node, name, self.arguments())
                else:
                    node = self.node("member", first, node, name)
            elif self.at(".", "?.") and not self.ahead(1, "["):
                self.index += 1
                node = self.node("member", first, node, self.name_or_keyword())
            elif self.at("["):
                node = self.subscript(first, node)
            elif self.at("?.", ".?") and self.ahead(1, "["):
                self.index += 1
                node = self.subscript(first, node)
            elif self.at("(") and node.kind in ("index", "dereference"):
                node = self.node("invoke", first, node, self.arguments())
            else:
                return node

    def name_or_keyword(self):
        token = self.token
        if token.kind != lexer.ID:
            self.fail("expected a name")
        self.index += 1
        return token.text

    def subscript(self, first, node):
        self.expect("[")

        def bound():
            reverse = self.accept("<")
            return reverse, self.comma_expression()

        low = (False, None) if self.at("..") else bound()
        if self.accept(".."):
            high = (False, None) if self.at("]") else bound()
            self.expect("]")
            return self.node("range", first, node, low, high)
        self.expect("]")
        return self.node("index", first, node, *low)

    def arguments(self):
        """Read a call's ``( ... )`` as a tuple of expressions."""
        self.expect("(")
        return self.expression_list(")")

    def expression_list(self, closing):
        values = []
        while not self.accept(closing):
            first = self.index
            value = self.expression()
            if self.accept("..."):
                value = self.node("spread", first, value)
            values.append(value)
            if not self.accept(","):
                self.expect(closing)
                break
        return tuple(values)

    def primary(self):  # noqa: C901, PLR0911, PLR0912 - one branch per primary form
        first = self.index
        token = self.token
        if token.kind in (lexer.STRING, lexer.TEMPLATE):
            self.index += 1
            node = self.node(token.kind, first, token.value)
            return self.joined(first, node)
        if token.kind in (lexer.NUMBER, lexer.REAL):
            self.index += 1
            return self.node("constant", first, token.value)
        if token.kind == lexer.PARAMETER:
            self.index += 1
            return self.node("parameter", first, token.value)
        if self.accept("("):
            return self.opened(first)
        if self.accept("(:"):
            return self.functional(first)
        if self.accept("$"):
            return self.node("dollar", first, self.parenthesized())
        if self.at("catch", "acatch", "time_expression"):
            self.index += 1
            return self.node("catch", first, self.block() if self.at("{") else self.parenthesized())
        if self.accept("new"):
            self.expect("(")
            if self.at(*CLASS_WORDS) and not self.at_name():
                self.index += 1
                return self.class_value(first)
            return self.node("call", first, "new", self.expression_list(")"))
        if self.accept("::"):
            name = "::" + self.name_or_keyword()
            return self.node("call", first, name, self.arguments())
        if token.kind == lexer.ID and self.ahead(1, "::") and (token.text not in RESERVED or token.text in TYPE_WORDS):
            self.index += 2
            name = f"{token.text}::{self.name_or_keyword()}"
            return self.node("call", first, name, self.arguments())
        if token.text == "efun" and self.ahead(1, "::"):
            self.index += 2
            name = f"efun::{self.name_or_keyword()}"
            if not self.at("(", "(:"):  # (: efun::write :)
                return self.node("name", first, name)
            return self.node("call", first, name, self.arguments())
        if self.at(*BASIC_TYPES) and self.ahead(1, "("):
            self.index += 1
            parameters = self.parameters()
            return self.node("lambda", first, token.text, parameters, self.block())
        if self.at("sscanf", "parse_command") or self.at_name():
            self.index += 1
            if self.at("("):
                return self.node("call", first, token.text, self.arguments())
            return self.joined(first, self.node("name", first, token.text))
        return self.fail("expected an expression")

    def joined(self, first, node):
        """Join adjacent strings, and names that can only be macros nobody defined."""
        while True:
            token = self.token
            here = self.index
            if token.kind in (lexer.STRING, lexer.TEMPLATE):
                self.index += 1
                right = self.node(token.kind, here, token.value)
            elif self.at_name() and node.kind != "name":
                self.index += 1
                right = self.node("name", here, token.text)
                if self.at("("):
                    right = self.node("call", here, token.text, self.arguments())
            else:
                return node
            node = self.node("joined", first, node, right)

    def opened(self, first):
        if self.accept("{"):
            values = self.expression_list("}")
            self.expect(")")
            return self.node("array", first, values)
        if self.accept("["):
            pairs = []
            while not self.accept("]"):
                key = self.expression()
                self.expect(":")
                pairs.append((key, self.expression()))
                if not self.accept(","):
                    self.expect("]")
                    break
            self.expect(")")
            return self.node("mapping", first, tuple(pairs))
        if self.accept("*"):
            node = self.comma_expression()
            self.expect(")")
            return self.node("dereference", first, node)
        node = self.comma_expression()
        self.expect(")")
        return self.node("group", first, node)

    def functional(self, first):
        """Read the rest of ``(: expression, bound arguments :)``."""
        values = [self.expression()]
        while self.accept(","):
            if self.at(":"):
                break
            here = self.index
            value = self.expression()
            values.append(self.node("spread", here, value) if self.accept("...") else value)
        self.expect(":")
        self.expect(")")
        return self.node("functional", first, tuple(values))

    def class_value(self, first):
        name = self.name()
        members = []
        while self.accept(","):
            member = self.name()
            self.expect(":")
            members.append((member, self.expression()))
        self.expect(")")
        return self.node("class value", first, name, tuple(members))


def parse(preprocessor):
    """Parse the file held by a ``Preprocessor``."""
    try:
        return Parser(preprocessor.tokens(), preprocessor.filename).program(preprocessor.text)
    except RecursionError:
        raise LpcSyntaxError("nested too deeply", preprocessor.filename) from None
