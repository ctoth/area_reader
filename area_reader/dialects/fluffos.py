"""FluffOS areas: LPC objects read as rooms, monsters and items, and written back as LPC.

FluffOS defines no area format.  An area is a directory of programs, and what a
room's name or exits are is said by calling functions that the mudlib defines.
``SETTERS`` lists those calls for the common mudlib families; every other call an
object makes while setting itself up is kept in ``calls``.
"""

import os
import re
from collections import Counter, OrderedDict
from difflib import SequenceMatcher
from pathlib import Path

from attr import Factory, attr, attributes

import area_reader.serialization
from area_reader.lpc import lexer
from area_reader.lpc.evaluate import ARRIVAL, Evaluator, LpcExpression, LpcMapping
from area_reader.lpc.lexer import LpcSyntaxError, quote
from area_reader.lpc.mudlib import SOURCE_SUFFIXES, Mudlib, decode, object_name
from area_reader.native import NativeWriteError

ROOM, MOB, OBJECT, PROGRAM = "room", "mob", "object", "program"
SETUP_FUNCTIONS = ("create", "setup")
INHERIT = re.compile(r"^[ \t]*(?:(?:private|protected|public|static|nosave)[ \t]+)*inherit\b[^;]*;", re.MULTILINE)
KIND_WORDS = (
    (ROOM, frozenset({"room", "rooms", "outside", "inside"})),
    (MOB, frozenset({"npc", "monster", "mobile", "mob", "mon", "living", "sentient", "barkeep", "vendor", "char"})),
    (
        OBJECT,
        frozenset(
            {"object", "obj", "ob", "item", "weapon", "armour", "armor", "storage", "container", "food", "drink",
             "meal", "book", "ammo", "equip", "clothing", "cloth", "furniture", "fluid", "light", "key"}
        ),
    ),
)  # fmt: skip
WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+")


# Models


@attributes
class LpcCall:
    """A call an object makes while setting itself up, other than those the typed fields come from."""

    name = attr()
    arguments = attr(default=Factory(list))
    receiver = attr(default=None)
    """The LPC code of the object that is called, or ``None`` for the object itself."""
    condition = attr(default=None)
    """The LPC test under which the call happens, or ``None`` when it always does."""


@attributes
class LpcFunction:
    name = attr()
    source = attr()


@attributes
class FluffosExit:
    direction = attr()
    destination = attr()
    """The object name of the room it leads to, or an ``LpcExpression``."""
    arguments = attr(default=Factory(list))
    """What else the mudlib is told about the exit: its type, or functions run on the way through."""
    enter = attr(default=False)
    """Whether one enters something to take it (``SetEnters``) rather than going that way."""


@attributes
class FluffosDetail:
    """Something that can be looked at without being an object of its own."""

    keywords = attr(default=Factory(list))
    description = attr(default="")


@attributes
class FluffosSpawn:
    """An object that this one brings into itself."""

    path = attr()
    count = attr(default=1)
    arguments = attr(default=None)
    """What the mudlib is given instead of a count, such as ``"wear helmet"``."""
    condition = attr(default=None)
    function = attr(default=None)
    """The function whose code makes the object, or ``None`` when a setter names it."""


@attributes
class FluffosObject:
    """What every object of an area has."""

    file = attr()
    """The file's path from the mudlib root, extension included."""
    inherits = attr(default=Factory(list))
    name = attr(default="")
    description = attr(default="")
    details = attr(default=Factory(list))
    spawns = attr(default=Factory(list))
    calls = attr(default=Factory(list))
    functions = attr(default=Factory(list))

    @property
    def path(self):
        """The name the driver knows the object by."""
        return object_name(self.file)


@attributes
class FluffosRoom(FluffosObject):
    exits = attr(default=Factory(list))


@attributes
class FluffosThing(FluffosObject):
    short = attr(default="")
    ids = attr(default=Factory(list))
    adjectives = attr(default=Factory(list))


@attributes
class FluffosMob(FluffosThing):
    pass


@attributes
class FluffosItem(FluffosThing):
    pass


@attributes
class FluffosProgram:
    """A file that is neither a room, a monster nor an item: a door, a daemon, a command, a shared base."""

    file = attr()
    inherits = attr(default=Factory(list))
    calls = attr(default=Factory(list))
    functions = attr(default=Factory(list))

    @property
    def path(self):
        return object_name(self.file)


@attributes
class FluffosFailure:
    """A file of the area that is not valid LPC."""

    file = attr()
    line = attr()
    reason = attr()


@attributes
class FluffosArea:
    name = attr(default="")
    path = attr(default="")
    """The directory of the area from the mudlib root."""
    family = attr(default="nightmare")
    """Which mudlib family's setters new objects are written with: a key of ``FAMILIES``."""
    rooms = attr(default=Factory(OrderedDict))
    mobs = attr(default=Factory(OrderedDict))
    objects = attr(default=Factory(OrderedDict))
    programs = attr(default=Factory(OrderedDict))
    failures = attr(default=Factory(list))


MODELS = {ROOM: FluffosRoom, MOB: FluffosMob, OBJECT: FluffosItem, PROGRAM: FluffosProgram}


# Setters

VALUE = "value"  # set_short("a hall")
LIST = "list"  # set_id(({ "sword", "blade" }))
WORDS = "words"  # set_id("sword", "blade")
APPEND = "append"  # add_id("blade")
MAPPING = "mapping"  # set_exits(([ "north": "/d/hall" ]))
ENTRY = "entry"  # add_exit("north", "/d/hall")
REPLACING = frozenset({VALUE, LIST, WORDS, MAPPING})


@attributes(frozen=True)
class Setter:
    slot = attr()
    mode = attr()
    name = attr(default="")
    """How the mudlib spells the function."""
    key = attr(default=None)
    """The first argument, for mudlibs that keep everything under names: ``set("short", ...)``."""


SETTERS = {
    "set_short": ("short", VALUE),
    "set_brief": ("short", VALUE),
    "set_long": ("description", VALUE),
    "set_name": ("name", VALUE),
    "set_key_name": ("name", VALUE),
    "set_id": ("ids", LIST),
    "set_ids": ("ids", LIST),
    "add_id": ("ids", APPEND),
    "add_alias": ("ids", APPEND),
    "set_adjectives": ("adjectives", LIST),
    "set_adjective": ("adjectives", LIST),
    "set_adj": ("adjectives", LIST),
    "add_adjective": ("adjectives", APPEND),
    "add_adj": ("adjectives", APPEND),
    "set_exits": ("exits", MAPPING),
    "add_exit": ("exits", ENTRY),
    "set_exit": ("exits", ENTRY),
    "set_enters": ("enters", MAPPING),
    "add_enter": ("enters", ENTRY),
    "set_items": ("details", MAPPING),
    "set_looks": ("details", MAPPING),
    "set_look": ("details", ENTRY),
    "add_item": ("details", ENTRY),
    "set_inventory": ("spawns", MAPPING),
    "set_objects": ("spawns", MAPPING),
    "set_reset": ("spawns", MAPPING),
    "carry_object": ("spawns", ENTRY),
}
"""Setter calls, with ``SetShort`` spelled ``set_short``."""

KEYED = {
    "short": ("short", VALUE),
    "long": ("description", VALUE),
    "exits": ("exits", MAPPING),
    "item_desc": ("details", MAPPING),
    "objects": ("spawns", MAPPING),
}
"""What the ES2 family's ``set("...", value)`` sets."""


def setter(slot, mode, name, key=None):
    return Setter(slot, mode, name, key)


@attributes(frozen=True)
class Family:
    setters = attr()
    function = attr(default="create")
    before = attr(default="::create();")
    after = attr(default="")
    elsewhere = attr(default=Factory(dict))
    """The setters that are different, or missing (``None``), for what is not a room."""


FAMILIES = {
    "dead_souls": Family(
        {
            "short": setter("short", VALUE, "SetShort"),
            "description": setter("description", VALUE, "SetLong"),
            "name": setter("name", VALUE, "SetKeyName"),
            "ids": setter("ids", LIST, "SetId"),
            "adjectives": setter("adjectives", LIST, "SetAdjectives"),
            "exits": setter("exits", MAPPING, "SetExits"),
            "enters": setter("enters", MAPPING, "SetEnters"),
            "details": setter("details", MAPPING, "SetItems"),
            "spawns": setter("spawns", MAPPING, "SetInventory"),
        }
    ),
    "nightmare": Family(
        {
            "short": setter("short", VALUE, "set_short"),
            "description": setter("description", VALUE, "set_long"),
            "name": setter("name", VALUE, "set_name"),
            "ids": setter("ids", LIST, "set_id"),
            "adjectives": setter("adjectives", LIST, "set_adjectives"),
            "exits": setter("exits", MAPPING, "set_exits"),
            "enters": setter("enters", MAPPING, "set_enters"),
            "details": setter("details", MAPPING, "set_items"),
        }
    ),
    "residuum": Family(
        {
            "short": setter("short", VALUE, "set_short"),
            "description": setter("description", VALUE, "set_long"),
            "name": setter("name", VALUE, "set_name"),
            "ids": setter("ids", LIST, "set_id"),
            "adjectives": setter("adjectives", LIST, "set_adjective"),
            "exits": setter("exits", MAPPING, "set_exits"),
            "details": setter("details", MAPPING, "set_looks"),
            "spawns": setter("spawns", MAPPING, "set_reset"),
        }
    ),
    "lima": Family(
        {
            "short": setter("short", VALUE, "set_brief"),
            "description": setter("description", VALUE, "set_long"),
            "name": setter("name", VALUE, "set_name"),
            "ids": setter("ids", WORDS, "set_id"),
            "adjectives": setter("adjectives", WORDS, "set_adj"),
            "exits": setter("exits", MAPPING, "set_exits"),
            "details": setter("details", ENTRY, "add_item"),
            "spawns": setter("spawns", MAPPING, "set_objects"),
        },
        "setup",
        "",
    ),
    "discworld": Family(
        {
            "short": setter("short", VALUE, "set_short"),
            "description": setter("description", VALUE, "set_long"),
            "name": setter("name", VALUE, "set_name"),
            "ids": setter("ids", APPEND, "add_alias"),
            "adjectives": setter("adjectives", APPEND, "add_adjective"),
            "exits": setter("exits", ENTRY, "add_exit"),
            "details": setter("details", ENTRY, "add_item"),
        },
        "setup",
        "",
    ),
    "es2": Family(
        {
            "short": setter("short", VALUE, "set", "short"),
            "description": setter("description", VALUE, "set", "long"),
            "name": setter("name", VALUE, "set_name"),
            "exits": setter("exits", MAPPING, "set", "exits"),
            "details": setter("details", MAPPING, "set", "item_desc"),
            "spawns": setter("spawns", MAPPING, "set", "objects"),
        },
        "create",
        "",
        "setup();",
        {"details": None, "spawns": setter("spawns", ENTRY, "carry_object")},
    ),
}
"""How each mudlib family writes what a file does not say yet."""

FAMILY_SIGNS = {
    "set_brief": "lima",
    "set_adj": "lima",
    "set_objects": "lima",
    "set_looks": "residuum",
    "set_reset": "residuum",
    "add_property": "discworld",
    "add_alias": "discworld",
    "add_adjective": "discworld",
}


def snake_case(name):
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).lower()


def setter_of(call):
    """Return the ``Setter`` a recorded call is, and the index of its first value argument."""
    if call.receiver is not None:
        return None
    if call.name == "set" and len(call.arguments) == 2 and isinstance(call.arguments[0], str):  # noqa: PLR2004
        key, _slash, entry = call.arguments[0].partition("/")
        if key not in KEYED:
            return None
        slot, mode = KEYED[key]
        if entry:
            return Setter(slot, ENTRY, "set", f"{key}/") if mode == MAPPING else None
        return Setter(slot, mode, "set", key)
    found = SETTERS.get(snake_case(call.name))
    return found and Setter(*found, call.name)


def family_of(calls):
    """Name the mudlib family whose functions these calls are, or ``None``."""
    votes = Counter()
    for call in calls:
        if call.receiver is not None:
            continue
        name = snake_case(call.name)
        if call.name == "set" and setter_of(call):
            votes["es2"] += 2
        elif name != call.name and name in SETTERS:
            votes["dead_souls"] += 2
        elif name in FAMILY_SIGNS:
            votes[FAMILY_SIGNS[name]] += 2
        elif name in SETTERS:
            votes["nightmare"] += 1
    return votes.most_common(1)[0][0] if votes else None


def commonest_family(families):
    """Choose an area's family from those of its files.

    Every family but Dead Souls and ES2 also has the plain names that count as
    ``nightmare``, so a fair share of files with telling names decides.
    """
    telling = Counter({family: count for family, count in families.items() if family != "nightmare"})
    if telling and telling.most_common(1)[0][1] * 4 >= families["nightmare"]:
        return telling.most_common(1)[0][0]
    return "nightmare"


# Reading


@attributes(slots=True, eq=False)
class Site:
    """A setter call in the source, and the values it contributes to its slot."""

    call = attr()
    setter = attr()
    values = attr()
    argument = attr(default=None)
    """The argument that is the value, or ``None`` when all of them are."""
    own = attr(default=True)
    """Whether the call stands in the object's own file rather than an inherited one."""


@attributes(slots=True, eq=False)
class Reading:
    """One file, read: the model, and where in the text each part of it came from."""

    model = attr()
    kind = attr()
    text = attr()
    program = attr()
    evaluator = attr()
    sites = attr()
    calls = attr()
    """The ``SetupCall`` behind each entry of ``model.calls``."""
    family = attr()


def flat_strings(values):
    """Return the strings of a mixed list of strings and arrays of strings, or ``None``."""
    result = []
    for value in values:
        if isinstance(value, list):
            result.extend(value)
        else:
            result.append(value)
    return result if all(isinstance(value, str) for value in result) else None


class Reader:
    """Read the files below one directory of a mudlib."""

    def __init__(self, mudlib, directory):
        self.mudlib = mudlib
        self.directory = directory.rstrip("/") + "/"
        self.texts = {}
        self._programs = {}
        self.problems = {}

    def parse(self, file, text):
        program, problems = self.mudlib.parse(file, text)
        self.problems[file] = problems
        return program

    def area_program(self, name):
        """Return the ``Program`` of an inherited object that belongs to the area, or ``None``."""
        if not name.startswith(self.directory):
            return None
        if name not in self._programs:
            self._programs[name] = None
            file = self.mudlib.source_file(name)
            if file is not None:
                text = self.texts.get(file)
                try:
                    self._programs[name] = self.parse(file, self.mudlib.text(file) if text is None else text)
                except LpcSyntaxError:
                    pass  # the file is listed under the area's failures
        return self._programs[name]

    def inherited(self, program):
        evaluator = Evaluator.__new__(Evaluator)
        evaluator.frame = evaluator.globals = {}
        names = []
        for node in program.inherits:
            try:
                value = evaluator.constant(node[1], program)
            except Exception:  # noqa: BLE001
                value = None
            names.append(object_name(value) if isinstance(value, str) else LpcExpression(program.code(node[1])))
        return names

    def parents(self, program):
        found = []
        for name in self.inherited(program):
            parent = self.area_program(name) if isinstance(name, str) else None
            if parent is not None:
                found.append((name.rsplit("/", 1)[-1], parent))
        return found

    def kind(self, inherits):
        """Tell what an object is from the names of the objects it inherits, nearest first."""
        level = list(inherits)
        seen = set()
        while level:
            words = [set(), set()]
            for name in level:
                parts = [name.code] if isinstance(name, LpcExpression) else name.rsplit("/", 2)[:0:-1]
                for group, part in zip(words, parts, strict=False):
                    group.update(word.lower() for word in WORD.findall(part))
            for group in words:
                for kind, known in KIND_WORDS:
                    if group & known:
                        return kind
            names = [name for name in level if isinstance(name, str) and name not in seen]
            seen.update(names)
            level = [parent for name in names for parent in self.mudlib.inherits(name) if parent not in seen]
        return PROGRAM

    def target(self, name, file):
        """Return the object name that a path in an area file means."""
        if not isinstance(name, str) or not name or name.startswith("#"):
            return name  # Lima: "#You would drown!" is what a blocked exit says
        if name.startswith("^"):  # Lima: a domain
            return object_name("/domains/" + name[1:])
        if name.startswith("/"):
            return object_name(name)
        beside = file.rsplit("/", 1)[0] + "/" + name
        if self.mudlib.source_file(object_name(beside)):
            return object_name(beside)
        if self.mudlib.source_file(object_name(name)) or ("/" in name and not name.startswith(".")):
            return object_name(name)
        return object_name(beside)

    # One file

    def read(self, file, text, kind=None):
        program = self.parse(file, text)
        inherits = self.inherited(program)
        evaluator = Evaluator(program, self.parents)
        for name in SETUP_FUNCTIONS:
            if name not in evaluator.entered:
                evaluator.run(name)
        setup_calls = evaluator.calls
        evaluator.calls = []
        if "reset" not in evaluator.entered:
            evaluator.run("reset")
        arrivals = [call for call in evaluator.calls if call.name == ARRIVAL]
        setup = [call for call in setup_calls if call.name != ARRIVAL]
        arrivals = [call for call in setup_calls if call.name == ARRIVAL] + arrivals

        found = kind or self.kind(inherits)
        if kind is None and found in (PROGRAM, OBJECT) and any(self._leads_somewhere(call, file) for call in setup):
            found = ROOM
        functions = [
            LpcFunction(function.name, program.code(function))
            for function in program.functions
            if function.body is not None and program.span(function) is not None
        ]
        model = MODELS[found](file, inherits=inherits, functions=functions)
        sites = {}
        rest = self._fill(model, setup, file, sites, program)
        model.calls = [LpcCall(call.name, call.arguments, call.receiver, call.condition) for call in rest]
        if found != PROGRAM:
            model.spawns.extend(self._arrivals(arrivals, file))
        return Reading(model, found, text, program, evaluator, sites, rest, family_of(setup))

    def _leads_somewhere(self, call, file):
        found = setter_of(call)
        return found is not None and found.slot == "exits" and bool(self.values(found, call.arguments, file))

    def _arrivals(self, calls, file):
        for call in calls:
            path = self.target(call.arguments[0], file)
            yield FluffosSpawn(path, condition=call.condition, function=call.function)

    def _fill(self, model, setup, file, sites, program):
        """Set the model's typed fields from the setup calls. Return the calls that are left."""
        slots = slots_of(model)
        used = {}
        for call in setup:
            found = setter_of(call)
            if found is None or found.slot not in slots or call.condition is not None:
                continue
            values = self.values(found, call.arguments, file)
            if values is None:
                continue
            own = call.program is program
            here = sites.setdefault(found.slot, [])
            if found.mode in REPLACING:
                for site in here:
                    used.pop(id(site.call), None)
                here.clear()
            argument = 1 if found.key and found.mode != ENTRY else None
            if found.mode == VALUE and not found.key:
                argument = 0
            here.append(Site(call, found, values, argument, own))
            used[id(call)] = call
            if found.slot == "name" and len(call.arguments) == 2 and "ids" in slots:  # noqa: PLR2004
                ids = call.arguments[1]  # ES2: set_name("a waiter", ({ "waiter" }))
                names = flat_strings([ids])
                if names is not None:
                    sites["ids"] = [Site(call, Setter("ids", LIST, call.name), names, 1, own)]
        for slot, here in sites.items():
            values = [value for site in here for value in site.values]
            if slot in LISTS:
                getattr(model, FIELD_OF.get(slot, slot)).extend(values)
            elif values:
                setattr(model, slots[slot], values[-1])
        return [call for call in setup if id(call) not in used and call.program is program]

    def values(self, found, arguments, file):  # noqa: C901, PLR0911, PLR0912 - one branch per slot and mode
        """Return what a setter call adds to its slot, or ``None`` when it is not shaped like one."""
        if found.key is not None:
            entry = arguments[0].partition("/")[2]
            arguments = [entry, *arguments[1:]] if found.mode == ENTRY else arguments[1:]
        if not arguments:
            return None
        if found.mode == VALUE:
            value = arguments[0]
            extra = len(arguments) > 1 and not (found.slot == "name" and flat_strings(arguments[1:2]) is not None)
            return [value] if isinstance(value, (str, LpcExpression)) and not extra else None
        if found.slot in ("ids", "adjectives"):
            return flat_strings(arguments)
        if found.mode == MAPPING:
            if len(arguments) != 1 or not isinstance(arguments[0], LpcMapping):
                return None
            entries = arguments[0].entries
        elif found.slot == "details":
            entries = [[arguments[:-1], arguments[-1]]] if len(arguments) > 1 else None
        elif found.slot == "spawns":
            entries = [[arguments[0], 1]] if len(arguments) == 1 else None
        else:
            entries = [[arguments[0], arguments[1:]]] if len(arguments) > 1 else None
        if entries is None:
            return None
        result = []
        for key, value in entries:
            if found.slot == "details":
                keywords = flat_strings(key if isinstance(key, list) else [key])
                if keywords is None or isinstance(value, (int, float)):
                    return None
                result.append(FluffosDetail(keywords, value))
            elif found.slot == "spawns":
                if not isinstance(key, (str, LpcExpression)):
                    return None
                path = self.target(key, file)
                counted = isinstance(value, int)
                result.append(FluffosSpawn(path, value if counted else 1, None if counted else value))
            else:
                parts = value if isinstance(value, list) else [value]
                directions = key if isinstance(key, list) else [key]
                if not parts or not isinstance(parts[0], (str, LpcExpression)):
                    return None
                if any(not isinstance(direction, (str, LpcExpression)) for direction in directions):
                    return None
                destination = self.target(parts[0], file)
                enter = found.slot == "enters"
                result.extend(FluffosExit(way, destination, list(parts[1:]), enter) for way in directions)
        return result


LISTS = frozenset({"ids", "adjectives", "exits", "enters", "details", "spawns"})
FIELD_OF = {"enters": "exits"}


def slots_of(model):
    """Return the slots a model has, each with the name of its field."""
    if isinstance(model, FluffosProgram):
        return {}
    common = {"description": "description", "details": "details", "spawns": "spawns"}
    if isinstance(model, FluffosRoom):
        return {"short": "name", **common, "exits": "exits", "enters": "exits"}
    return {"name": "name", "short": "short", **common, "ids": "ids", "adjectives": "adjectives"}


def slot_value(model, slot):
    value = getattr(model, slots_of(model)[slot])
    if slot in ("exits", "enters"):
        return [item for item in value if bool(item.enter) is (slot == "enters")]
    if slot == "spawns":
        return [item for item in value if item.function is None]
    return value


def code_spawns(model):
    return [item for item in getattr(model, "spawns", ()) if item.function is not None]


# Writing


def literal(value):
    """Spell a value as LPC."""
    if isinstance(value, LpcExpression):
        return value.code
    if isinstance(value, bool) or value is None:
        raise NativeWriteError(f"LPC has no value {value!r}")
    if isinstance(value, str):
        return quote(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        text = repr(value)
        if text.lstrip("-") in ("inf", "nan"):
            raise NativeWriteError(f"LPC has no literal for {value!r}")
        return text
    if isinstance(value, (list, tuple)):
        return "({{ {} }})".format(", ".join(map(literal, value))) if value else "({ })"
    if isinstance(value, LpcMapping):
        pairs = ", ".join(f"{literal(key)}: {literal(item)}" for key, item in value.entries)
        return f"([ {pairs} ])" if pairs else "([ ])"
    raise NativeWriteError(f"Cannot write {value!r} as LPC")


def entry_of(item):
    """Return the key and value that a mapping setter takes for an exit, detail or spawn."""
    if isinstance(item, FluffosExit):
        return item.direction, [item.destination, *item.arguments] if item.arguments else item.destination
    if isinstance(item, FluffosDetail):
        return item.keywords[0] if len(item.keywords) == 1 else item.keywords, item.description
    return item.path, item.count if item.arguments is None else item.arguments


def arguments_for(how, value):
    """Return the arguments that make one setter call set a whole slot."""
    if how.mode == VALUE:
        return [value]
    if how.mode == LIST:
        return [value]
    if how.mode == WORDS:
        return list(value)
    return [LpcMapping([list(entry_of(item)) for item in value])]


def statements_for(how, value):
    """Return the statements that set a slot from nothing."""
    if how.mode in REPLACING:
        return [call_text(how.name, ([how.key] if how.key else []) + arguments_for(how, value))]
    if how.mode == APPEND:
        return [call_text(how.name, [item]) for item in value]
    statements = []
    for item in value:
        key, entry = entry_of(item)
        if how.key:
            arguments = [how.key + key, entry]
        elif how.slot == "spawns":
            if item.count != 1 or item.arguments is not None:
                raise NativeWriteError(f"{how.name}() takes only a path, not {entry!r}")
            arguments = [key]
        elif isinstance(item, FluffosExit):
            arguments = [key, item.destination, *item.arguments]
        elif how.name == "add_item" and isinstance(key, list):
            arguments = [*key, entry]
        else:
            arguments = [key, entry]
        statements.append(call_text(how.name, arguments))
    return statements


def call_text(name, arguments):
    return f"{name}({', '.join(map(literal, arguments))});"


def replaced(text, start, end, new):
    return text[:start] + new + text[end:]


def indentation(text, position):
    line = text[text.rfind("\n", 0, position) + 1 : position]
    return line if not line.strip() else re.match(r"[ \t]*", line)[0]


def without(text, start, end):
    """Remove a statement, and its line when nothing else is on it."""
    line_start = text.rfind("\n", 0, start) + 1
    line_end = text.find("\n", end)
    line_end = len(text) if line_end == -1 else line_end + 1
    if not text[line_start:start].strip() and not text[end:line_end].strip():
        return text[:line_start] + text[line_end:]
    return text[:start] + text[end:]


class Writer:
    """Change the text of one file until it says what a model says."""

    def __init__(self, reader, file, kind, family):
        self.reader = reader
        self.file = file
        self.kind = kind
        self.family = family

    def read(self, text):
        return self.reader.read(self.file, text, self.kind)

    def fail(self, reason):
        raise NativeWriteError(f"{self.file}: {reason}")

    def write(self, text, model):
        """Return ``text`` changed to match ``model``. Nothing that already matches is touched."""
        reading = self.read(text)
        slots = [slot for slot in slots_of(model) if slot_value(model, slot) != slot_value(reading.model, slot)]
        if self.kind != PROGRAM and code_spawns(model) != code_spawns(reading.model):
            self.fail("spawns made by code change only by changing the source of the function that makes them")
        before = reading.model
        for part in ("inherits", "functions", "calls"):
            wanted = getattr(model, part, None)
            if wanted is None or wanted == getattr(before, part):
                continue
            text = getattr(self, f"_write_{part}")(self.read(text), wanted)
            self._check(text, lambda now, part=part, wanted=wanted: getattr(now, part) == wanted, part)
        for slot in slots:
            text = self._write_slot(self.read(text), slot, slot_value(model, slot))
            self._check(text, lambda now, slot=slot: slot_value(now, slot) == slot_value(model, slot), slot)
        for slot in slots:
            self._check(text, lambda now, slot=slot: slot_value(now, slot) == slot_value(model, slot), slot)
        return text

    def _check(self, text, holds, part):
        try:
            read_back = self.read(text).model
        except LpcSyntaxError as error:
            self.fail(f"{part} cannot be written: {error.reason}")
        if not holds(read_back):
            self.fail(f"{part} cannot be written so that it reads back the same")

    # Lists of whole statements

    def _write_list(self, text, old, new, spans, render, place, gap="\n"):  # noqa: PLR0913
        """Replace, remove and add statements. ``place`` adds them when nothing stands before."""
        matcher = SequenceMatcher(None, [repr(item) for item in old], [repr(item) for item in new], autojunk=False)
        for operation, low, high, new_low, new_high in reversed(matcher.get_opcodes()):
            if operation == "equal":
                continue
            wanted = [render(item) for item in new[new_low:new_high]]
            if any(span is None for span in spans[low:high]):
                self.fail("the code to change comes from a macro or an included file")
            for position in range(high - 1, low + len(wanted) - 1, -1):
                text = without(text, *spans[position])
            shared = min(len(wanted), high - low)
            anchor = spans[low + shared - 1] if low + shared else None
            if wanted[shared:]:
                if anchor is None:
                    text = place(text, wanted[shared:])
                else:
                    indent = gap + indentation(text, anchor[0])
                    text = replaced(text, anchor[1], anchor[1], "".join(indent + line for line in wanted[shared:]))
            for position in range(shared - 1, -1, -1):
                text = replaced(text, *spans[low + position], wanted[position])
        return text

    def _write_inherits(self, reading, wanted):
        program = reading.program
        spans = [program.span(node) for node in program.inherits]
        return self._write_list(
            reading.text,
            reading.model.inherits,
            wanted,
            spans,
            lambda item: f"inherit {literal(item)};",
            lambda text, lines: "\n".join(lines) + "\n" + text,
        )

    def _write_functions(self, reading, wanted):
        program = reading.program
        spans = [
            program.span(function)
            for function in program.functions
            if function.body is not None and program.span(function) is not None
        ]
        return self._write_list(
            reading.text,
            reading.model.functions,
            wanted,
            spans,
            lambda item: item.source,
            lambda text, sources: text.rstrip("\n") + "\n\n" + "\n\n".join(sources) + "\n",
            gap="\n\n",
        )

    def _write_calls(self, reading, wanted):
        spans = [call.statement and reading.program.span(call.statement) for call in reading.calls]

        def render(call):
            receiver = f"{call.receiver}->" if call.receiver else ""
            condition = f"if ({call.condition}) " if call.condition else ""
            return condition + receiver + call_text(call.name, call.arguments)

        def place(text, lines):
            return self._insert(self.read(text), lines)

        kept = len(reading.calls)
        if wanted[:kept] == reading.model.calls:
            return self._append(reading, [render(call) for call in wanted[kept:]])
        return self._write_list(reading.text, reading.model.calls, wanted, spans, render, place)

    # Slots

    def _write_slot(self, reading, slot, wanted):
        sites = reading.sites.get(slot, [])
        own = [site for site in sites if site.own]
        passed_on = [value for site in sites if not site.own for value in site.values]
        whole = next((site for site in own if site.setter.mode in REPLACING), None)
        program = reading.program
        if whole is not None:
            for site in reversed(own):
                if site is not whole:
                    reading.text = without(reading.text, *self._span(program, site.call.statement, slot))
            return replaced(reading.text, *self._argument_span(program, whole), self._argument_text(whole, wanted))

        how = own[0].setter if own else self._setter(reading, slot)
        if passed_on and how.mode not in REPLACING:
            if slot not in LISTS or wanted[: len(passed_on)] != passed_on:
                self.fail(f"{slot} come from an inherited file and this mudlib can only add to them")
            wanted = wanted[len(passed_on) :]
        lines = statements_for(how, wanted)
        if not own:
            return self._insert(reading, lines)
        text = reading.text
        for site in reversed(own[1:]):
            text = without(text, *self._span(program, site.call.statement, slot))
        start, end = self._span(program, own[0].call.statement, slot)
        if not lines:
            return without(text, start, end)
        return replaced(text, start, end, ("\n" + indentation(text, start)).join(lines))

    def _setter(self, reading, slot):
        name = self._family(reading)
        family = FAMILIES[name]
        how = family.setters.get(slot)
        if self.kind != ROOM:
            how = family.elsewhere.get(slot, how)
        if slot == "short" and self.kind != ROOM and how is not None and how.name == "set_brief":
            how = None  # Lima makes an object's short description out of its adjectives and ids
        if how is None:
            self.fail(f"the {name} mudlib family has no setter for {slot} of its {self.kind}s")
        defined = reading.program.function(how.name) or self.reader.mudlib.declares(reading.model.inherits, how.name)
        if defined is False:
            self.fail(f"{slot} cannot be set: nothing this {self.kind} inherits defines {how.name}()")
        return how

    def _family(self, reading):
        """Name the family to write a file in: its own, unless it has only names that many families share."""
        plain = reading.family in (None, "nightmare") and self.family != "dead_souls"
        return self.family if plain or reading.family is None else reading.family

    def _span(self, program, node, slot):
        span = node and program.span(node)
        if span is None:
            self.fail(f"{slot} is set by code that a macro or an included file supplies, or within another statement")
        return span

    def _argument_nodes(self, site):
        arguments = site.call.node.parts[-1]
        return arguments if site.argument is None else arguments[site.argument : site.argument + 1]

    def _argument_span(self, program, site):
        nodes = self._argument_nodes(site)
        return (
            self._span(program, nodes[0], site.setter.slot)[0],
            self._span(program, nodes[-1], site.setter.slot)[1],
        )

    def _argument_text(self, site, wanted):
        how = site.setter
        if how.mode == LIST and len(site.call.arguments) > 1 and site.argument is None:
            how = Setter(how.slot, WORDS, how.name)  # Lima spells set_id("a", "b") where others pass an array
        return ", ".join(map(literal, arguments_for(how, wanted)))

    def _append(self, reading, lines):
        """Add statements at the end of the setup function."""
        program = reading.program
        text = reading.text
        function = next(filter(None, map(program.function, reversed(SETUP_FUNCTIONS))), None)
        if function is None or program.span(function.body) is None:
            return self._insert(reading, lines)
        end = program.span(function.body)[1] - 1
        spans = [span for span in map(program.span, function.body[0]) if span]
        indent = "\n" + (indentation(text, spans[-1][0]) if spans else "  ")
        return text[:end].rstrip() + "".join(indent + line for line in lines) + "\n" + text[end:]

    def _insert(self, reading, lines):
        """Add statements after the last setter, or at the start of the setup function."""
        if not lines:
            return reading.text
        program = reading.program
        text = reading.text
        last = None
        for site in (site for sites in reading.sites.values() for site in sites if site.own):
            span = site.call.statement and program.span(site.call.statement)
            if span and site.call.function in SETUP_FUNCTIONS and (last is None or span > last):
                last = span
        if last is not None:
            indent = "\n" + indentation(text, last[0])
            return replaced(text, last[1], last[1], "".join(indent + line for line in lines))

        family = FAMILIES[self._family(reading)]
        function = next(filter(None, map(program.function, (family.function, *SETUP_FUNCTIONS))), None)
        if function is None:
            return text.rstrip("\n") + "\n\n" * bool(text.strip()) + setup_function(family, lines)
        body = program.span(function.body)
        if body is None:
            self.fail(f"{function.name}() comes from a macro or an included file")
        position = body[0] + 1
        for statement in function.body[0]:
            span = program.span(statement)
            if span is None or not calls_parent(statement):
                break
            position = span[1]
        return replaced(text, position, position, "".join("\n  " + line for line in lines))


def calls_parent(statement):
    """Whether a statement is ``::create();`` or ``room::create();``."""
    return statement.kind == "do" and statement[0].kind == "call" and "::" in statement[0][0]


def setup_function(family, lines):
    body = "".join(f"  {line}\n" for line in (family.before, *lines, family.after) if line)
    return f"void {family.function}() {{\n{body}}}\n"


@attributes(slots=True)
class SourceFile:
    """A file of the area as it was found."""

    data = attr()
    encoding = attr()

    @property
    def crlf(self):
        count = self.data.count("\n")
        return bool(count) and self.data.count("\r\n") == count

    @property
    def text(self):
        return self.data.replace("\r\n", "\n") if self.crlf else self.data


class FluffosAreaFile:
    """Read a directory of LPC files, or one file, as an area.

    ``mudlib`` is a mudlib directory or a FluffOS configuration file.  Without it
    the reader looks for either around the area; the mudlib's headers say what
    names like ``LIB_ROOM`` stand for.
    """

    NATIVE_NORMALIZATIONS = ("edited-argument-spelling",)

    def __init__(self, filename, mudlib=None):
        self.filename = os.fspath(filename)
        self.location = Path(filename).resolve()
        if not self.location.exists():
            raise FileNotFoundError(f"No such file or directory: {self.filename}")
        self.is_directory = self.location.is_dir()
        self.directory = self.location if self.is_directory else self.location.parent
        self.mudlib = self._mudlib(mudlib)
        self.diagnostics = []
        self.sources = OrderedDict()
        """Every source and header file of the area, by its path from the mudlib root."""
        directory = self.mudlib.object_path(self.directory)
        self.reader = Reader(self.mudlib, "/" if directory == "/." else directory)
        self.area = FluffosArea(self.location.stem, self.reader.directory.rstrip("/") or "/")
        self._readings = {}

    def _mudlib(self, given):
        if given is None:
            return Mudlib.containing(self.location)
        given = Path(given)
        found = Mudlib.containing(given) if given.is_dir() else Mudlib.from_config(given)
        if found is None:
            raise ValueError(f"{given} is not a FluffOS mudlib directory or configuration file")
        if found.root not in (self.directory, *self.directory.parents):
            raise ValueError(f"{self.filename} is not inside the mudlib at {found.root}")
        return found

    def _files(self):
        if not self.is_directory:
            return [self.location]
        return sorted(
            Path(place, name)
            for place, _directories, names in os.walk(self.location)
            for name in names
            if name.endswith((*SOURCE_SUFFIXES, ".h"))
        )

    def load_sections(self):
        for path in self._files():
            data, encoding = decode(path.read_bytes())
            self.sources[self.mudlib.object_path(path)] = SourceFile(data, encoding)
        self.reader.texts = {file: source.text for file, source in self.sources.items()}
        families = Counter()
        first_error = None
        for file, source in self.sources.items():
            if not file.endswith(SOURCE_SUFFIXES):
                continue
            try:
                reading = self.reader.read(file, source.text)
            except LpcSyntaxError as error:
                first_error = first_error or error
                self.area.failures.append(FluffosFailure(error.filename, error.line, error.reason))
                continue
            self._readings[file] = reading.kind
            self._collection(reading.kind)[object_name(file)] = reading.model
            if reading.family:
                families[reading.family] += 1
        for problems in self.reader.problems.values():
            self.diagnostics.extend(problem for problem in problems if problem not in self.diagnostics)
        if first_error is not None and not self._readings:
            raise first_error
        self.area.family = commonest_family(families)

    def _collection(self, kind):
        return {
            ROOM: self.area.rooms,
            MOB: self.area.mobs,
            OBJECT: self.area.objects,
            PROGRAM: self.area.programs,
        }[kind]

    def _models(self):
        for kind in (ROOM, MOB, OBJECT, PROGRAM):
            for name, model in self._collection(kind).items():
                if not isinstance(model, MODELS[kind]):
                    raise NativeWriteError(f"{name} is a {type(model).__name__} among the area's {kind}s")
                yield kind, model

    def dumps(self):
        """Return the area as LPC: the text of a single file, or the texts of a directory's files by relative path."""
        if self.area.family not in FAMILIES:
            raise NativeWriteError(f"Unknown mudlib family {self.area.family!r}")
        written = {model.file: self._dump(kind, model) for kind, model in self._models()}
        for file, source in self.sources.items():
            if file not in self._readings:  # headers, and files that could not be read
                written.setdefault(file, source.data)
        if not self.is_directory:
            if len(written) != 1:
                raise NativeWriteError("A single LPC file holds exactly one object")
            return next(iter(written.values()))
        prefix = self.reader.directory
        outside = next((file for file in written if not file.startswith(prefix)), None)
        if outside is not None:
            raise NativeWriteError(f"{outside} is outside the area directory {prefix}")
        return OrderedDict((file[len(prefix) :], written[file]) for file in sorted(written))

    def _dump(self, kind, model):
        source = self.sources.get(model.file)
        writer = Writer(self.reader, model.file, kind, self.area.family)
        if source is None:
            if not model.file.endswith(SOURCE_SUFFIXES):
                raise NativeWriteError(f"{model.file} needs an .lpc or .c extension")
            inherits = "".join(f"inherit {literal(name)};\n" for name in model.inherits)
            text = inherits + "\n" * bool(inherits)
            if kind != PROGRAM and not any(function.name in SETUP_FUNCTIONS for function in model.functions):
                family = FAMILIES[self.area.family]
                text += setup_function(family, ())
                empty = writer.read(text).model
                model = attr_copy(model, functions=empty.functions + model.functions, calls=empty.calls + model.calls)
            return writer.write(text, model)
        text = writer.write(source.text, model)
        if text == source.text:
            return source.data
        return text.replace("\n", "\r\n") if source.crlf else text

    def write(self, path):
        """Write the area: a file for a file, a directory for a directory."""
        documents = self.dumps()
        if not self.is_directory:
            file = next(iter(self.sources))
            Path(path).write_bytes(self._encoded(file, documents))
            return
        encoded = {name: self._encoded(self.reader.directory + name, text) for name, text in documents.items()}
        for name, data in encoded.items():
            target = Path(path, name)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)

    def _encoded(self, file, text):
        source = self.sources.get(file)
        encoding = source.encoding if source else "utf-8"
        try:
            return text.encode(encoding)
        except UnicodeEncodeError as error:
            raise NativeWriteError(f"{file} is not UTF-8 and cannot hold {error.object[error.start]!r}") from error

    def as_dict(self):
        return area_reader.serialization.EnumNameConverter().unstructure(self.area)

    def as_json(self, indent=None):
        import json

        return json.dumps(self.as_dict(), indent=indent)


def attr_copy(model, **changes):
    from attr import evolve

    return evolve(model, **changes)
