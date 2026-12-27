import json
import os
import shutil
from pathlib import Path

import pytest

import area_reader.cli
from area_reader import FluffosAreaFile
from area_reader.dialects.fluffos import (
    FluffosDetail,
    FluffosExit,
    FluffosItem,
    FluffosMob,
    FluffosRoom,
    FluffosSpawn,
    LpcCall,
    LpcFunction,
)
from area_reader.lpc.evaluate import LpcExpression, LpcMapping
from area_reader.lpc.lexer import LpcSyntaxError
from area_reader.native import NativeWriteError

HARBOR = Path("test/fluffos/plain/lib/domains/harbor")
QUAY = "/domains/harbor/quay"
SAILOR = "/domains/harbor/npc/sailor"

BASE = """
void create() {}
void setup() {}
varargs void set(string key, mixed value) {}
"""
FAMILY_SETTERS = {
    "dead_souls": "SetShort SetLong SetKeyName SetId SetAdjectives SetExits SetEnters SetItems SetInventory",
    "nightmare": "set_short set_long set_name set_id set_adjectives set_exits set_enters set_items",
    "residuum": "set_short set_long set_name set_id set_adjective set_exits set_looks set_reset",
    "lima": "set_brief set_long set_name set_id set_adj set_exits add_item set_objects",
    "discworld": "set_short set_long set_name add_alias add_adjective add_exit add_item",
    "es2": "set_name carry_object",
}


@pytest.fixture
def harbor(tmp_path):
    shutil.copytree("test/fluffos/plain", tmp_path / "plain")
    return tmp_path / "plain" / "lib" / "domains" / "harbor"


def load(path, **options):
    area_file = FluffosAreaFile(path, **options)
    area_file.load_sections()
    return area_file


def mudlib(tmp_path, files, setters=""):
    """Make a mudlib whose ``/std`` objects define the given setters. Return the directory ``/d/town``."""
    lib = tmp_path / "lib"
    standard = BASE + "".join(f"void {name}(mixed value) {{}}\n" for name in setters.split())
    files = {
        "include/std.h": '#define ROOM "/std/room"\n',
        **{f"std/{name}.c": standard for name in ("room", "npc", "item")},
        **{f"d/town/{name}": text for name, text in files.items()},
    }
    for name, text in files.items():
        path = lib / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="")
    (tmp_path / "config.mud").write_text(
        "name : Test\nmudlib directory : ./lib\ninclude directories : /include\nmaster file : /std/room\n",
        encoding="utf-8",
    )
    return lib / "d" / "town"


def test_reads_a_directory():
    area = load(HARBOR).area

    assert (area.path, area.family) == ("/domains/harbor", "nightmare")
    assert list(area.rooms) == ["/domains/harbor/market", QUAY]
    assert list(area.mobs) == [SAILOR]
    assert list(area.objects) == ["/domains/harbor/obj/knife"]
    assert list(area.programs) == ["/domains/harbor/tides"]
    assert [(failure.file, failure.line) for failure in area.failures] == [("/domains/harbor/broken.lpc", 5)]


def test_reads_a_room():
    quay = load(HARBOR).area.rooms[QUAY]

    assert quay.inherits == ["/std/room"]
    assert quay.name == "the quay"
    assert quay.description == 'Ropes lie coiled along the quay. The water is "black".\n'
    assert quay.exits == [FluffosExit("north", "/domains/harbor/market"), FluffosExit("boat", "/domains/island/beach")]
    assert quay.details == [
        FluffosDetail(["rope", "ropes"], "They are wet."),
        FluffosDetail(["water"], LpcExpression("(: this_object()->look_water :)")),
    ]
    assert quay.spawns == [FluffosSpawn(SAILOR, condition='!present("sailor")', function="reset")]
    assert LpcCall("set_property", ["light", 2]) in quay.calls
    assert LpcCall("set_property", ["light", 0], condition="query_night()") in quay.calls
    assert [function.name for function in quay.functions] == ["create", "look_water", "reset"]


def test_reads_a_monster_and_an_item():
    area = load(HARBOR).area
    sailor = area.mobs[SAILOR]
    knife = area.objects["/domains/harbor/obj/knife"]

    assert (sailor.name, sailor.short, sailor.ids) == ("sailor", "a sailor", ["sailor", "man"])
    assert sailor.calls == [LpcCall("set_level", [4])]
    assert (knife.name, knife.description) == ("knife", "It smells of fish.")


def test_reads_a_single_file():
    area_file = load(HARBOR / "quay.lpc")

    assert list(area_file.area.rooms) == [QUAY]
    assert area_file.dumps() == (HARBOR / "quay.lpc").read_bytes().decode()


def test_a_single_broken_file_is_an_error():
    with pytest.raises(LpcSyntaxError) as caught:
        load(HARBOR / "broken.lpc")

    assert caught.value.line == 5


def test_json_is_complete():
    rooms = json.loads(load(HARBOR).as_json())["rooms"]

    assert rooms[QUAY]["exits"][0]["destination"] == "/domains/harbor/market"


def test_command_line_detects_files_and_directories(harbor, capsys):
    for path in (harbor, harbor / "quay.lpc"):
        assert area_reader.cli.detect_area_type(path) is FluffosAreaFile
        assert area_reader.cli.main([str(path)]) == 0
        assert QUAY in json.loads(capsys.readouterr().out)["rooms"]
    assert area_reader.cli.main(["--type", "fluffos", str(harbor)]) == 0


def test_c_source_is_not_an_area(tmp_path):
    (tmp_path / "main.c").write_text("#include <stdio.h>\nint main(void) { return 0; }\n", encoding="utf-8")

    for path in (tmp_path, tmp_path / "main.c"):
        with pytest.raises(ValueError, match="Could not detect area type"):
            area_reader.cli.detect_area_type(path)


def test_unchanged_areas_are_written_byte_for_byte(harbor, tmp_path):
    quay = harbor / "quay.lpc"
    quay.write_bytes(quay.read_bytes().replace(b"\n", b"\r\n"))
    market = harbor / "market.lpc"
    market.write_bytes(market.read_bytes().replace(b"Stalls", b"Caf\xe9s"))

    load(harbor).write(tmp_path / "out")

    before = {path.relative_to(harbor): path.read_bytes() for path in harbor.rglob("*") if path.is_file()}
    after = {path.relative_to(tmp_path / "out"): path.read_bytes() for path in (tmp_path / "out").rglob("*.*")}
    assert after == before


def test_an_edit_leaves_the_rest_of_the_file_alone(harbor):
    area_file = load(harbor)
    area_file.area.rooms[QUAY].name = 'the "old" quay'

    written = area_file.dumps()["quay.lpc"]

    source = (harbor / "quay.lpc").read_text(encoding="utf-8")
    assert written == source.replace('"the quay"', r'"the \"old\" quay"')


def change_room(room):
    room.name = "a new name"
    room.description = 'Two lines\nand a "quote" \\ é.'
    room.exits[0].destination = "/domains/harbor/pier"
    room.exits.append(FluffosExit("hatch", "/domains/harbor/hold", enter=True))
    room.details.append(FluffosDetail(["gull", "bird"], "It watches."))
    room.calls.append(LpcCall("set_property", ["sounds", LpcMapping([["gulls", [1, -2.5]]])]))
    room.functions.append(LpcFunction("query_tide", "int query_tide() {\n  return 1;\n}"))


def test_edits_of_every_part_read_back(harbor):
    (harbor.parents[1] / "std" / "room.lpc").open("a", encoding="utf-8").write("\nvoid set_enters(mapping m) {}\n")
    area_file = load(harbor)
    room = area_file.area.rooms[QUAY]
    change_room(room)

    area_file.write(harbor)

    again = load(harbor).area.rooms[QUAY]
    for field in ("name", "description", "exits", "details", "spawns", "calls", "inherits"):
        assert getattr(again, field) == getattr(room, field), field
    assert again.functions[-1] == room.functions[-1]


def test_a_setter_the_object_does_not_have_is_refused(harbor):
    area_file = load(harbor)
    area_file.area.mobs[SAILOR].details.append(FluffosDetail(["hat"], "It is blue."))

    with pytest.raises(NativeWriteError, match=r"nothing this mob inherits defines set_items\(\)"):
        area_file.dumps()


def test_spawns_made_by_code_cannot_be_edited_as_data(harbor):
    area_file = load(harbor)
    area_file.area.rooms[QUAY].spawns.clear()

    with pytest.raises(NativeWriteError, match="spawns made by code"):
        area_file.dumps()


def test_text_from_a_macro_cannot_be_edited(tmp_path):
    town = mudlib(
        tmp_path,
        {"a.c": '#define SETUP set_short("a");\n#include <std.h>\ninherit ROOM;\nvoid create() { SETUP }\n'},
        "set_short",
    )
    area_file = load(town)
    room = area_file.area.rooms["/d/town/a"]
    assert room.name == "a"
    room.name = "b"

    with pytest.raises(NativeWriteError, match="macro"):
        area_file.dumps()


@pytest.mark.parametrize("family", FAMILY_SETTERS)
def test_new_objects_are_written_with_the_setters_of_the_family(tmp_path, family):
    town = mudlib(tmp_path, {}, FAMILY_SETTERS[family])
    town.mkdir(parents=True)
    area_file = load(town)
    area_file.area.family = family
    spawns = [] if family in ("nightmare", "discworld") else [FluffosSpawn("/d/town/rat", 2)]
    adjectives = [] if family == "es2" else ["old", "brown"]
    short = "" if family == "lima" else "an old rat"
    room = FluffosRoom(
        "/d/town/gate.c",
        inherits=["/std/room"],
        name="The gate",
        description="A gate.\n",
        exits=[FluffosExit("north", "/d/town/road"), FluffosExit("south", "/d/town/field")],
        details=[FluffosDetail(["gate"], "It is shut."), FluffosDetail(["wall", "stone"], "It is old.")],
        spawns=spawns,
    )
    mob = FluffosMob(
        "/d/town/rat.c",
        ["/std/npc"],
        "rat",
        "It is brown.\n",
        short=short,
        ids=["rat", "vermin"],
        adjectives=adjectives,
    )
    item = FluffosItem("/d/town/hat.c", ["/std/item"], "hat", "It is a hat.\n")
    if family == "es2":
        mob.ids = []
    area_file.area.rooms[room.path] = room
    area_file.area.mobs[mob.path] = mob
    area_file.area.objects[item.path] = item

    area_file.write(town)

    again = load(town).area
    assert set(again.rooms) == {room.path}
    for new, old in (
        (again.rooms[room.path], room),
        (again.mobs[mob.path], mob),
        (again.objects[item.path], item),
    ):
        for field in ("inherits", "name", "description", "details", "spawns", "short", "ids", "adjectives", "exits"):
            assert getattr(new, field, None) == getattr(old, field, None), field


def test_es2_objects(tmp_path):
    town = mudlib(
        tmp_path,
        {
            "inn.c": """inherit ROOM;
void create() {
  set("short", "The inn");
  set("long", "Warm.\\n");
  set("exits", ([ "east" : __DIR__"street", ]));
  set("objects", ([ __DIR__"npc/waiter" : 2, ]));
  set("no_fight", 1);
  setup();
}
""",
            "street.c": 'inherit ROOM;\nvoid create() { set("short", "Street"); setup(); }\n',
            "npc/waiter.c": """inherit "/std/npc";
void create() {
  set_name("Waiter", ({ "waiter", "man" }));
  if (clonep()) set_default_object(__FILE__);
  else set("long", "He waits.\\n");
  carry_object("/clone/cloth")->wear();
}
""",
        },
        FAMILY_SETTERS["es2"],
    )
    for name in ("inn.c", "street.c"):
        path = town / name
        path.write_text("#include <std.h>\n" + path.read_text(encoding="utf-8"), encoding="utf-8")

    area_file = load(town)
    area = area_file.area

    assert area.family == "es2"
    inn = area.rooms["/d/town/inn"]
    assert inn.exits == [FluffosExit("east", "/d/town/street")]
    assert inn.spawns == [FluffosSpawn("/d/town/npc/waiter", 2)]
    assert LpcCall("set", ["no_fight", 1]) in inn.calls
    waiter = area.mobs["/d/town/npc/waiter"]
    assert (waiter.name, waiter.ids, waiter.description) == ("Waiter", ["waiter", "man"], "He waits.\n")
    assert [spawn.path for spawn in waiter.spawns] == ["/clone/cloth"]

    waiter.ids.append("servant")
    inn.spawns[0].count = 3
    written = area_file.dumps()
    assert 'set_name("Waiter", ({ "waiter", "man", "servant" }));' in written["npc/waiter.c"]
    assert written["inn.c"].index("waiter") < written["inn.c"].index("setup();")


def test_mudlib_can_be_given(harbor, tmp_path):
    root = harbor.parents[1]

    for given in (root, root.parent / "config.test"):
        assert list(load(harbor / "quay.lpc", mudlib=given).area.rooms) == [QUAY]
    (tmp_path / "elsewhere").mkdir()
    with pytest.raises(ValueError, match="not a FluffOS mudlib|not inside the mudlib"):
        FluffosAreaFile(harbor, mudlib=tmp_path / "elsewhere")


def test_an_area_without_a_mudlib_still_reads(tmp_path):
    path = tmp_path / "cave.lpc"
    path.write_bytes(b'inherit ROOM;\nvoid create() { set_short("a cave"); }\n')

    area_file = load(path)

    (room,) = area_file.area.rooms.values()
    assert (room.name, room.inherits) == ("a cave", [LpcExpression("ROOM")])
    assert area_file.dumps() == path.read_text(encoding="utf-8")


SOURCES = Path(os.environ.get("AREA_READER_SOURCES", Path.home() / "src"))


@pytest.mark.parametrize(
    ("area", "rooms", "mobs"),
    [
        ("fluffos-nightmare3/lib/domains/Praxis/cemetary", 8, 1),
        ("nightmare-residuum/lib/domain/Start/human", 20, 10),
        ("fluffos-xkx100/d/baihuagu", 28, 5),
        ("fluffos-lima/lib/domains/std/rooms", 14, 0),
    ],
)
def test_real_areas_when_available(area, rooms, mobs):
    path = SOURCES / area
    if not path.is_dir():
        pytest.skip(f"{path} is not available")

    area_file = load(path)

    assert len(area_file.area.rooms) >= rooms
    assert len(area_file.area.mobs) >= mobs
    for name, text in area_file.dumps().items():
        assert text == area_file.sources[area_file.reader.directory + name].data
