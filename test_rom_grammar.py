from pathlib import Path

import pytest

import area_reader.constants
import area_reader.dialects.rom
import area_reader.parser
from area_reader.native import render_record


def make_reader(tmp_path: Path, text: str) -> area_reader.parser.AreaFile:
    path = tmp_path / "grammar.are"
    path.write_text(text, encoding="latin-1")
    return area_reader.parser.AreaFile(path)


def test_fread_word_accepts_both_engine_quote_styles(tmp_path):
    reader = make_reader(tmp_path, "'single quoted' \"double quoted\" bare")

    assert reader.read_word() == "single quoted"
    assert reader.read_word() == "double quoted"
    assert reader.read_word() == "bare"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("+12", 12),
        ("-12", -12),
        ("1|2|4", 7),
    ],
)
def test_fread_number_matches_rom_signed_and_composed_numbers(
    tmp_path,
    source,
    expected,
):
    reader = make_reader(tmp_path, source)

    assert reader.read_number() == expected


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("A", 1),
        ("a", 1 << 26),
        ("A|C", 5),
        ("-B", -2),
    ],
)
def test_fread_flag_matches_rom_letter_and_composition_rules(
    tmp_path,
    source,
    expected,
):
    reader = make_reader(tmp_path, source)

    assert reader.read_flag() == expected


def rom_object_with_affect(affect: str) -> str:
    return f"""object keywords~
an object~
An object lies here.~
iron~
trash 0 0
0 0 0 0 0
10 2 30 P
{affect}
"""


@pytest.mark.parametrize(
    ("destination", "expected_where"),
    [
        ("A", "TO_AFFECTS"),
        ("I", "TO_IMMUNE"),
        ("R", "TO_RESIST"),
        ("V", "TO_VULN"),
    ],
)
def test_rom_object_flag_affects_preserve_destination(
    tmp_path,
    destination,
    expected_where,
):
    reader = make_reader(tmp_path, rom_object_with_affect(f"F {destination} 7 -2 C"))

    item = reader.read_object(area_reader.dialects.rom.RomItem, vnum=100)

    assert len(item.affected) == 1
    affect = item.affected[0]
    assert affect.where == expected_where
    assert affect.location == 7
    assert affect.modifier == -2
    assert affect.bitvector == 4


def test_rom_object_plain_affect_uses_object_destination(tmp_path):
    reader = make_reader(tmp_path, rom_object_with_affect("A 7 -2"))

    item = reader.read_object(area_reader.dialects.rom.RomItem, vnum=100)

    assert len(item.affected) == 1
    affect = item.affected[0]
    assert affect.where == "TO_OBJECT"
    assert affect.location == 7
    assert affect.modifier == -2
    assert affect.bitvector == 0


def rom_mobile(race: str, removals: str = "", group: str = "0") -> str:
    return f"""mob keywords~
a mobile~
A mobile stands here.~
A plain mobile.~
{race}~
0 0 0 {group}
1 2 1d2+3 1d2+3 1d2+3 hit
1 2 3 4
0 0 0 0
standing standing neutral 10
0 0 medium flesh
{removals}"""


def test_rom_mobile_loads_its_race_flags_like_the_engine(tmp_path):
    """src/db2.c load_mobiles ORs race_table into act through parts; a school monster gets ROM's claws and tail."""
    mob = make_reader(tmp_path, rom_mobile("school monster")).read_object(area_reader.dialects.rom.RomMob, vnum=200)

    monster = area_reader.constants.RACES["school monster"]
    assert int(mob.parts) == area_reader.constants.bits(monster.parts)
    assert int(mob.form) == area_reader.constants.bits(monster.form)
    assert int(mob.res_flags) == area_reader.constants.bits(monster.resist)
    assert mob.parts & area_reader.constants.PARTS.CLAWS and mob.parts & area_reader.constants.PARTS.TAIL
    assert not mob.parts & area_reader.constants.PARTS.HANDS


def test_rom_race_lookup_is_a_prefix_match_like_race_lookup(tmp_path):
    """src/handler.c race_lookup: a race name's prefix names it; an unknown name is race 0, unique, with no flags."""
    dwarf = make_reader(tmp_path, rom_mobile("Dwar")).read_object(area_reader.dialects.rom.RomMob, vnum=200)
    other = make_reader(tmp_path, rom_mobile("gnoll")).read_object(area_reader.dialects.rom.RomMob, vnum=201)

    assert int(dwarf.parts) == area_reader.constants.bits(area_reader.constants.RACES["dwarf"].parts)
    assert int(other.parts) == 0 and int(other.form) == 0


def test_rom_flag_removal_takes_race_flags_off_and_writes_back(tmp_path):
    """Stock draconia.are takes the dragon race's fire resistance off a hatchling with "F res H"."""
    text = rom_mobile("dragon", "F res H\nF vul I\n")
    mob = make_reader(tmp_path, text).read_object(area_reader.dialects.rom.RomMob, vnum=200)

    dragon = area_reader.constants.RACES["dragon"]
    fire, cold = area_reader.constants.bits("H"), area_reader.constants.bits("I")
    assert int(mob.res_flags) == area_reader.constants.bits(dragon.resist) & ~fire
    assert int(mob.vuln_flags) == area_reader.constants.bits(dragon.vulnerable) & ~cold

    rendered = render_record(mob)
    assert f"F res {fire}\n" in rendered and f"F vul {cold}\n" in rendered
    again = make_reader(tmp_path, rendered.split("\n", 1)[1]).read_object(area_reader.dialects.rom.RomMob, vnum=200)
    assert again == mob


def test_rom23_mobiles_keep_their_written_flags(tmp_path):
    """The table is ROM 2.4b6's: a ROM 2.3 mobile (an "S" group) keeps the flags its file writes."""
    mob = make_reader(tmp_path, rom_mobile("dragon", group="S")).read_object(area_reader.dialects.rom.RomMob, vnum=200)

    assert mob.group is None
    assert int(mob.parts) == 0 and int(mob.res_flags) == 0


def test_rom_object_rejects_unknown_flag_affect_destination(tmp_path):
    reader = make_reader(tmp_path, rom_object_with_affect("F X 7 -2 C"))
    reader.current_section_name = "objects"

    with pytest.raises(area_reader.parser.ParseError, match="Bad where on flag set"):
        reader.read_object(area_reader.dialects.rom.RomItem, vnum=100)


def rom_mobile_with_flag_removal(flag_family: str) -> str:
    return f"""mob keywords~
a mobile~
A mobile stands here.~
A plain mobile.~
human~
AB AB 0 0
1 2 1d2+3 1d2+3 1d2+3 hit
1 2 3 4
AB AB AB AB
standing standing neutral 10
AB AB medium flesh
F {flag_family} A
"""


@pytest.mark.parametrize(
    ("flag_family", "field_name"),
    [
        ("act", "act"),
        ("aff", "affected_by"),
        ("off", "off_flags"),
        ("imm", "imm_flags"),
        ("res", "res_flags"),
        ("vul", "vuln_flags"),
        ("for", "form"),
        ("par", "parts"),
    ],
)
def test_rom_mobile_flag_removal_matches_engine_f_records(
    tmp_path,
    flag_family,
    field_name,
):
    reader = make_reader(tmp_path, rom_mobile_with_flag_removal(flag_family))

    mob = reader.read_object(area_reader.dialects.rom.RomMob, vnum=200)

    # src/db2.c load_mobiles: the file's AB ORed with the human race_table entry, then "F" removes A.
    human = area_reader.dialects.rom.RomMob.race_defaults_for("human", None, 0)[field_name]
    assert int(getattr(mob, field_name)) == (0b11 | human) & ~0b1
