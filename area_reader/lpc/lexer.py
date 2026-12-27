"""Tokens of LPC source, preprocessed in the same scan as FluffOS does it.

The driver has no separate preprocessing pass (``src/compiler/internal/lexer.l``):
directives act on the token stream at the point where they stand.  Every token
made here also knows which characters of the main file it came from, so that a
writer can replace one argument and leave the rest of the file alone.
"""

import re
from collections import deque
from itertools import count

from attr import attr, attributes

from area_reader.parser import ParseError, source_position

MAX_INCLUDE_DEPTH = 32

ID = "id"
NUMBER = "number"
REAL = "real"
STRING = "string"
TEMPLATE = "template"
PARAMETER = "parameter"
OPERATOR = "operator"
END = "end"

DIRECTIVE = "directive"

SIMPLE_ESCAPES = {
    "n": "\n",
    "t": "\t",
    "r": "\r",
    "b": "\b",
    "a": "\a",
    "e": "\x1b",
    '"': '"',
    "'": "'",
    "`": "`",
    "$": "$",
    "\\": "\\",
}
ESCAPE = re.compile(
    r"\\(?:(?P<newline>\r?\n)|(?P<octal>[0-7]+)|x(?P<hex>[0-9a-fA-F]+)"
    r"|u(?P<unicode>[0-9a-fA-F]{4})|U(?P<long>[0-9a-fA-F]{8})|(?P<simple>.))",
    re.DOTALL,
)
STRING_BODY = r'"(?:[^"\\]|\\.)*"'
CHARACTER = r"'(?:\\(?:[0-7]+|x[0-9a-fA-F]+|\r?\n|.)|[^\\])'"
TOKEN = re.compile(
    rf"""
    (?P<space>[ \t\r\v\f]+|\\\r?\n)
  | (?P<newline>\n)
  | (?P<comment>//[^\n]*|/\*.*?\*/)
  | (?P<name>[A-Za-z_][A-Za-z0-9_]*)
  | (?P<real>[0-9](?:_?[0-9])*(?:\.(?:_?[0-9])+(?:[eE][+-]?[0-9](?:_?[0-9])*)?
              |[eE][+-]?[0-9](?:_?[0-9])*|\.(?=[^.])))
  | (?P<number>0[xX][0-9a-fA-F](?:_?[0-9a-fA-F])*|0[bB][01](?:_?[01])*|[0-9](?:_?[0-9])*)
  | (?P<string>{STRING_BODY})
  | (?P<character>{CHARACTER})
  | (?P<heredoc>@@?(?P<terminator>[A-Za-z0-9_]+)[ \t\v\f\r]*\n?)
  | (?P<template>`)
  | (?P<parameter>\$[0-9]+)
  | (?P<function>\((?=\s*::)|\(\s*:)
  | (?P<operator>\.\.\.|<<=|>>=|&&=|\|\|=|\?\?=
      |\+\+|\+=|->|--|-=|&&|&=|\|\||\|=|\^=|<<|<=|>>|>=|\*=|%=|/=|==|\?\?|\?\.(?=[A-Za-z_\[])|!=|::|\.\.|\.\?
      |[-+*/%&|^~!<>=?:;,.(){{}}\[\]$])
  | (?P<hash>\#\#?)
    """,
    re.VERBOSE | re.DOTALL,
)
DIRECTIVE_PIECE = re.compile(
    rf"(?P<splice>\\\r?\n)|(?P<block>/\*.*?\*/)|(?P<line>//(?:\\\r?\n|[^\n])*)"
    rf'|(?P<literal>"(?:\\\r?\n|\\[^\n]|[^"\\\n])*"|`(?:\\\r?\n|\\[^\n]|[^`\\\n])*`|{CHARACTER})|(?P<end>\n)|(?P<text>[^\\/"\'`\n]+|.)',
    re.DOTALL,
)
DEAD_DIRECTIVE = re.compile(r"^[ \t]*#", re.MULTILINE)
DIRECTIVE_WORD = re.compile(r"\s*#\s*([A-Za-z_][A-Za-z0-9_]*|[0-9]+)?(.*)", re.DOTALL)
DEFINE = re.compile(r"\s*([A-Za-z_][A-Za-z0-9_]*)(\([^)]*\))?(.*)", re.DOTALL)


class LpcSyntaxError(ParseError):
    """LPC source that the driver's lexer or grammar would refuse."""

    def __init__(self, reason, filename, line=None, column=None):
        where = filename if line is None else f"{filename}:{line}"
        super().__init__(f"{where}: {reason}", reason=reason, filename=filename, line=line, column=column)


@attributes(slots=True, eq=False)
class Token:
    kind = attr()
    text = attr()
    value = attr(default=None)
    start = attr(default=-1)
    """Offset in the main file, or -1 for a token that an ``#include`` brought in."""
    end = attr(default=-1)
    line = attr(default=0)
    filename = attr(default="")
    expanded = attr(default=False)
    """The span is that of a macro call (or heredoc), which this token only partly stands for."""
    hidden = attr(default=frozenset())
    spaced = attr(default=False)


@attributes(slots=True, frozen=True)
class Macro:
    name = attr()
    parameters = attr(default=None)
    body = attr(default="")


def unescape(text, *, template=False):
    """Decode the escapes of a string body as ``lexer_rules.cc`` does."""

    def decode(match):
        if match["newline"]:
            return ""
        if match["octal"]:
            code = int(match["octal"], 8)
            return chr(code) if code <= 0xFF else "x"
        if match["hex"]:
            code = int(match["hex"], 16)
            return chr(code) if code <= 0xFF else "x"
        if match["unicode"] or match["long"]:
            if template:
                return match[0][1:]
            code = int(match["unicode"] or match["long"], 16)
            return chr(code) if code <= 0x10FFFF else "\ufffd"
        return SIMPLE_ESCAPES.get(match["simple"], match["simple"])

    if "\\" in text:
        text = ESCAPE.sub(decode, text)
        if any("\ud800" <= character <= "\udfff" for character in text):
            text = text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    return text


def number_value(text):
    text = text.replace("_", "")
    if text[:2] in ("0x", "0X"):
        value = int(text, 16)
    elif text[:2] in ("0b", "0B"):
        value = int(text, 2)
    else:
        value = int(text)
    return value


class Preprocessor:
    """Turn one LPC file into the tokens the driver's grammar sees.

    ``find_include(name, quoted, including_file)`` returns ``(filename, text)``
    or ``None``.  An include that cannot be found is reported in ``problems``
    and skipped, because an area is often read without the mudlib around it.
    """

    def __init__(
        self, text, filename, *, object_path=None, find_include=None, defines=None, global_include=None, lines=None
    ):
        self.text = text
        self.filename = filename
        self.object_path = object_path or "/" + filename.replace("\\", "/").rsplit("/", 1)[-1]
        self.find_include = find_include or (lambda name, quoted, including: None)
        self.global_include = global_include
        self.macros = dict(defines or {})
        self.problems = []
        self.includes = []
        self._lines = {} if lines is None else lines
        """Directive lines already read from included files, which every file of a mudlib shares."""
        self._depth = 0
        self._fragments = {}
        self._builtin = {
            "__FILE__": lambda token: (STRING, self.object_path),
            "__DIR__": lambda token: (STRING, self.object_path.rsplit("/", 1)[0] + "/"),
            "__LINE__": lambda token: (NUMBER, token.line),
        }

    def tokens(self):
        """Return every token of the preprocessed file, ending with an ``END`` token."""
        result = list(self._expand(self._scan_all()))
        end = len(self.text)
        line = self.text.count("\n") + 1
        result.append(Token(END, "end of file", None, end, end, line, self.filename))
        return result

    def _scan_all(self):
        if self.global_include:
            yield from self._include(self.global_include, self.filename, 1)
        yield from self._scan(self.text, self.filename, main=True)

    def _problem(self, message, filename, line):
        self.problems.append(f"{filename}:{line}: {message}")

    def _scan(self, text, filename, *, main=False, first_line=1):  # noqa: C901 - one branch per lexical form
        index = 0
        line = first_line
        size = len(text)
        conditions = []
        spaced = False

        def token(kind, spelling, value, end, *, expanded=False):
            start = index if main else -1
            return Token(
                kind, spelling, value, start, end if main else -1, line, filename, expanded, frozenset(), spaced
            )

        def fail(reason):
            row, column = source_position(text, index)
            raise LpcSyntaxError(reason, filename, row + first_line - 1, column)

        while index < size:
            if conditions and not conditions[-1][0]:
                match = DEAD_DIRECTIVE.search(text, index)
                if match is None:
                    index = size
                    break
                line += text.count("\n", index, match.start())
                index = match.end() - 1
                logical, end, rows = self._directive_line(text, index, None if main else filename)
                self._conditional(logical, conditions, filename, line)
                line += rows
                index = end
                spaced = True
                continue

            match = TOKEN.match(text, index)
            if match is None:
                character = text[index]
                if character == '"':
                    fail("End of file in string")
                if text.startswith("/*", index):
                    fail("End of file in a comment")
                fail(f"Illegal character {character!r}")
            kind = match.lastgroup
            end = match.end()
            spelling = match[0]
            if kind == "terminator":
                kind = "heredoc"

            if kind == "space":
                line += spelling.count("\n")
                index = end
                spaced = True
                continue
            if kind == "newline":
                line += 1
                index = end
                spaced = True
                continue
            if kind == "comment":
                line += spelling.count("\n")
                index = end
                spaced = True
                continue
            if kind == "hash":
                if text[text.rfind("\n", 0, index) + 1 : index].strip(" \t"):
                    fail("Illegal character '#'")
                logical, end, rows = self._directive_line(text, index, None if main else filename)
                yield from self._directive(logical, conditions, filename, line)
                line += rows
                index = end
                spaced = True
                continue

            if kind == "name":
                yield token(ID, spelling, spelling, end)
            elif kind == "operator":
                yield token(OPERATOR, spelling, None, end)
            elif kind == "function":
                yield token(OPERATOR, "(:" if spelling.endswith(":") else "(", None, end)
            elif kind == "string":
                body = spelling[1:-1].replace("\r\n", "\n") if "\r" in spelling else spelling[1:-1]
                yield token(STRING, spelling, unescape(body), end)
            elif kind == "number":
                yield token(NUMBER, spelling, number_value(spelling), end)
            elif kind == "real":
                yield token(REAL, spelling, float(spelling.replace("_", "")), end)
            elif kind == "character":
                yield token(NUMBER, spelling, self._character(spelling), end)
            elif kind == "parameter":
                yield token(PARAMETER, spelling, int(spelling[1:]), end)
            elif kind == "template":
                parts, end = self._template(text, index, filename, line, fail)
                yield token(TEMPLATE, text[index:end], parts, end)
            elif kind == "heredoc":
                closing = re.compile(rf"^{match['terminator']}(?![A-Za-z0-9_])", re.MULTILINE).search(text, end)
                if closing is None:
                    fail("End of file in text block")
                body = text[end : closing.start()].replace("\r\n", "\n")
                end = closing.end()
                spelling = text[index:end]
                if spelling.startswith("@@"):
                    yield token(OPERATOR, "(", None, end, expanded=True)
                    yield token(OPERATOR, "{", None, end, expanded=True)
                    for row in body.split("\n")[:-1]:
                        yield token(STRING, quote(row), row, end, expanded=True)
                        yield token(OPERATOR, ",", None, end, expanded=True)
                    yield token(OPERATOR, "}", None, end, expanded=True)
                    yield token(OPERATOR, ")", None, end, expanded=True)
                else:
                    yield token(STRING, spelling, body, end)
            line += text.count("\n", index, end)
            index = end
            spaced = False

        if conditions:
            fail("unterminated conditional directive")

    def _character(self, spelling):
        body = spelling[1:-1]
        value = "\n" if body in ("\\\n", "\\\r\n") else unescape(body)
        return ord(value[0])

    def _template(self, text, index, filename, line, fail):
        """Return the literal and token-list parts of a template, and where it ends."""
        parts = []
        cursor = index + 1
        begin = cursor
        while True:
            if cursor >= len(text):
                fail("End of file in template literal")
            character = text[cursor]
            if character == "\\":
                cursor += 2
            elif character == "`" or text.startswith("${", cursor):
                literal = text[begin:cursor].replace("\r\n", "\n")
                parts.append(unescape(re.sub(r"(?<!\\)\n", "", literal), template=True))
                if character == "`":
                    return parts, cursor + 1
                stop = self._interpolation_end(text, cursor + 2, fail)
                row = line + text.count("\n", index, cursor)
                parts.append(list(self._scan(text[cursor + 2 : stop], filename, first_line=row)))
                cursor = begin = stop + 1
            else:
                cursor += 1

    def _interpolation_end(self, text, cursor, fail):
        depth = 0
        while cursor < len(text):
            match = TOKEN.match(text, cursor)
            if match is None:
                break
            if match[0] == "`":
                _parts, cursor = self._template(text, cursor, "", 1, fail)
                continue
            if match[0] == "{":
                depth += 1
            elif match[0] == "}":
                if not depth:
                    return cursor
                depth -= 1
            cursor = match.end()
        return fail("End of file in template literal")

    # Directives

    def _directive_line(self, text, index, filename):
        """Return a directive's text, where it ends, and how many lines it takes up."""
        known = self._lines.get((filename, index)) if filename else None
        if known is None:
            logical, end = self._directive_text(text, index)
            known = logical, end, text.count("\n", index, end)
            if filename:
                self._lines[filename, index] = known
        return known

    def _directive_text(self, text, index):
        """Return one logical directive line: splices removed, comments turned into spaces."""
        pieces = []
        while index < len(text):
            match = DIRECTIVE_PIECE.match(text, index)
            index = match.end()
            kind = match.lastgroup
            if kind == "end":
                break
            if kind in ("block", "line"):
                pieces.append(" ")
            elif kind == "literal":
                pieces.append(re.sub(r"\\\r?\n", "", match[0]))
            elif kind == "text":
                pieces.append(match[0])
        return "".join(pieces).rstrip(), index

    def _directive(self, logical, conditions, filename, line):
        match = DIRECTIVE_WORD.match(logical)
        word, rest = match[1], match[2]
        if word in ("if", "ifdef", "ifndef", "elif", "else", "endif"):
            self._conditional(logical, conditions, filename, line)
        elif word == "define":
            self._define(rest, filename, line)
        elif word == "undef":
            self.macros.pop(rest.strip(), None)
        elif word == "include":
            yield from self._include(rest.strip(), filename, line)
        elif word == "error":
            raise LpcSyntaxError(f"#error {rest.strip()}", filename, line)
        elif word not in ("pragma", "warn", "echo", "line") and not (word or "").isdigit():
            raise LpcSyntaxError(f"Unrecognised # directive {word!r}", filename, line)

    def _define(self, rest, filename, line):
        match = DEFINE.match(rest)
        if match is None:
            raise LpcSyntaxError("Bad #define directive", filename, line)
        parameters = None
        if match[2] is not None:
            names = match[2][1:-1].strip()
            parameters = tuple(name.strip() for name in names.split(",")) if names else ()
        self.macros[match[1]] = Macro(match[1], parameters, match[3].strip())

    def _conditional(self, logical, conditions, filename, line):
        """Apply a directive to the stack of ``[emitting, a branch was taken, parent emits, else seen]``."""
        match = DIRECTIVE_WORD.match(logical)
        word, rest = match[1], match[2].strip()
        if word in ("if", "ifdef", "ifndef"):
            parent = not conditions or conditions[-1][0]
            if not parent:
                chosen = False
            elif word == "if":
                chosen = bool(self._condition(rest, filename, line))
            else:
                defined = self._defined(re.split(r"\W", rest, maxsplit=1)[0])
                chosen = defined is (word == "ifdef")
            conditions.append([chosen, chosen, parent, False])
            return
        if word not in ("elif", "else", "endif"):
            return
        if not conditions:
            raise LpcSyntaxError(f"Unexpected #{word}", filename, line)
        state = conditions[-1]
        if word == "endif":
            conditions.pop()
            return
        if state[3]:
            raise LpcSyntaxError(f"#{word} after #else", filename, line)
        state[3] = word == "else"
        if state[1] or not state[2]:
            state[0] = False
        else:
            state[0] = state[1] = word == "else" or bool(self._condition(rest, filename, line))

    def _defined(self, name):
        return name in self.macros or name in self._builtin

    def _condition(self, text, filename, line):
        from area_reader.lpc.evaluate import condition_value

        tokens = list(self._expand(self._fragment(text, filename, line), testing=True))
        tokens.append(Token(END, "end of #if", line=line, filename=filename))
        return condition_value(tokens, filename)

    def _include(self, name, filename, line):
        if name[:1] not in ("<", '"'):
            name = "".join(
                quote(token.value) if token.kind == STRING else token.text
                for token in self._expand(iter(self._fragment(name, filename, line)))
            )
        closing = {"<": ">", '"': '"'}.get(name[:1])
        stop = name.find(closing, 1) if closing else -1
        if stop == -1:
            self._problem(f"cannot tell which file #include {name} names", filename, line)
            return
        target = name[1:stop]
        found = self.find_include(target, name[0] == '"', filename)
        if found is None:
            self._problem(f"#include file {target} was not found", filename, line)
            return
        if self._depth >= MAX_INCLUDE_DEPTH:
            raise LpcSyntaxError("#include nested too deeply", filename, line)
        path, text = found
        self.includes.append(path)
        self._depth += 1
        yield from self._scan(text, path)
        self._depth -= 1

    # Macro expansion

    def _fragment(self, text, filename, line):
        """Tokenize a macro body or #if expression, keeping ``#`` and ``##``."""
        known = self._fragments.get(text)
        if known is None:
            known = self._fragments[text] = self._scan_fragment(text, filename, line)
        return [copy_token(token) for token in known]

    def _scan_fragment(self, text, filename, line):
        index = 0
        result = []
        spaced = False
        while index < len(text):
            match = TOKEN.match(text, index)
            if match is None:
                raise LpcSyntaxError(f"Illegal character {text[index]!r} in macro text", filename, line)
            if match.lastgroup == "hash":
                result.append(Token(OPERATOR, match[0], None, -1, -1, line, filename, spaced=spaced))
                index = match.end()
                spaced = False
                continue
            if match.lastgroup in ("space", "newline", "comment"):
                index = match.end()
                spaced = True
                continue
            end = match.end()
            if match[0] == "`":
                _parts, end = self._template(text, index, filename, line, self._fragment_failure(filename, line))
            for token in self._scan(text[index:end], filename, first_line=line):
                token.spaced = spaced
                result.append(token)
            index = end
            spaced = False
        return result

    def _fragment_failure(self, filename, line):
        def fail(reason):
            raise LpcSyntaxError(reason, filename, line)

        return fail

    def _expand(self, source, *, testing=False):
        """Expand macros. ``testing`` is for ``#if``, which also has ``defined`` and ``efun_defined``."""
        source = iter(source)
        pending = deque()

        def following():
            return pending.popleft() if pending else next(source, None)

        while True:
            token = following()
            if token is None:
                return
            if token.kind == TEMPLATE:
                token.value = [part if isinstance(part, str) else list(self._expand(part)) for part in token.value]
                yield token
                continue
            if token.kind != ID or token.text in token.hidden:
                yield token
                continue
            if testing and token.text in ("defined", "efun_defined"):
                operand = following()
                if operand is not None and operand.text == "(":
                    operand = following()
                    following()
                if operand is None:
                    raise LpcSyntaxError("Bad #if expression", token.filename, token.line)
                # Which efuns a driver has depends on its build; code asks before using one it wants.
                found = int(token.text == "efun_defined" or self._defined(operand.text))
                yield Token(NUMBER, str(found), found, line=token.line, filename=token.filename)
                continue
            builtin = self._builtin.get(token.text)
            if builtin is not None:
                token.kind, token.value = builtin(token)
                token.expanded = True
                yield token
                continue
            macro = self.macros.get(token.text)
            if macro is None:
                yield token
                continue
            end = token.end
            arguments = None
            if macro.parameters is not None:
                opening = following()
                if opening is None or opening.text != "(":
                    # "(:" after a function-like macro is an argument list whose first token is ":".
                    if opening is None or opening.text != "(:":
                        if opening is not None:
                            pending.appendleft(opening)
                        yield token
                        continue
                    colon = Token(OPERATOR, ":", None, opening.start, opening.end, opening.line, opening.filename)
                    pending.appendleft(colon)
                arguments, closing = self._arguments(following, token, macro)
                end = max(end, closing.end)
            body = self._substitute(macro, arguments, token)
            hidden = token.hidden | {macro.name}
            for part in body:
                part.start, part.end = token.start, end
                part.line, part.filename = token.line, token.filename
                part.expanded = True
                part.hidden = part.hidden | hidden
            pending.extendleft(reversed(body))

    def _arguments(self, following, name, macro):
        arguments = [[]]
        depth = 0
        while True:
            token = following()
            if token is None:
                raise LpcSyntaxError(f"End of file in the arguments of macro {macro.name}", name.filename, name.line)
            if token.text == ")" and token.kind == OPERATOR:
                if not depth:
                    break
                depth -= 1
            elif token.text in ("(", "(:") and token.kind == OPERATOR:
                depth += 1
            elif token.text == "," and token.kind == OPERATOR and not depth:
                arguments.append([])
                continue
            arguments[-1].append(token)
        if not macro.parameters and arguments == [[]]:
            arguments = []
        return arguments, token

    def _substitute(self, macro, arguments, name):
        body = self._fragment(macro.body, name.filename, name.line)
        if not arguments:
            return self._paste(body, name) if any(token.text == "##" for token in body) else body
        # The driver neither counts arguments nor complains: extra ones go unused, missing ones stay as names.
        raw = dict(zip(macro.parameters, arguments, strict=False))
        result = []
        for position in (positions := count()):
            if position >= len(body):
                break
            token = body[position]
            following = body[position + 1] if position + 1 < len(body) else None
            if token.text == "#" and following is not None and following.text in raw:
                text = source_text(raw[following.text])
                result.append(Token(STRING, quote(text), text))
                next(positions)
            elif token.kind == TEMPLATE:
                token.value = [
                    part
                    if isinstance(part, str)
                    else [copy for inner in part for copy in self._argument(inner, raw, pasted=False)]
                    for part in token.value
                ]
                result.append(token)
            else:
                previous = body[position - 1] if position else None
                pasted = any(near is not None and near.text == "##" for near in (previous, following))
                result.extend(self._argument(token, raw, pasted=pasted))
        return self._paste(result, name)

    def _argument(self, token, raw, *, pasted):
        if token.kind != ID or token.text not in raw:
            return [token]
        source = [copy_token(part) for part in raw[token.text]]
        return source if pasted else list(self._expand(source))

    def _paste(self, body, name):
        result = []
        parts = iter(body)
        for token in parts:
            if token.text != "##" or token.kind != OPERATOR:
                result.append(token)
                continue
            right = next(parts, None)
            if right is None or not result:
                continue
            left = result.pop()
            result.extend(self._fragment(left.text + right.text, name.filename, name.line))
        return result


def copy_token(token):
    value = list(token.value) if isinstance(token.value, list) else token.value
    return Token(
        token.kind, token.text, value, token.start, token.end, token.line, token.filename, token.expanded,
        token.hidden, token.spaced,
    )  # fmt: skip


def source_text(tokens):
    """Spell tokens as LPC, one space wherever the source had space between them."""
    pieces = []
    for token in tokens:
        if pieces and token.spaced:
            pieces.append(" ")
        pieces.append(token.text)
    return "".join(pieces)


ESCAPED = {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\t": "\\t", "\r": "\\r", "\b": "\\b", "\a": "\\a", "\x1b": "\\e"}


def quote(text):
    """Spell a string as one LPC literal, or adjacent literals where an escape would swallow what follows."""
    pieces = []
    greedy = False
    for character in text:
        if character in ESCAPED:
            pieces.append(ESCAPED[character])
            greedy = False
        elif character < " " or character == "\x7f":
            pieces.append(f"\\x{ord(character):02x}")
            greedy = True
        else:
            if greedy and character in "0123456789abcdefABCDEF":
                pieces.append('" "')
            pieces.append(character)
            greedy = False
    return '"' + "".join(pieces) + '"'
