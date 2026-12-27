import pytest

from area_reader.lpc.evaluate import Evaluator, LpcExpression, LpcMapping
from area_reader.lpc.lexer import LpcSyntaxError, Macro, Preprocessor
from area_reader.lpc.parser import parse


def tokens(text, **options):
    return [token for token in Preprocessor(text, "/test.lpc", **options).tokens() if token.kind != "end"]


def values(text, **options):
    return [token.value if token.kind == "string" else token.text for token in tokens(text, **options)]


def program(text, **options):
    return parse(Preprocessor(text, "/test.lpc", **options))


def setup_calls(body, before=""):
    evaluator = Evaluator(program(f"{before}\nvoid create() {{ {body} }}"), lambda _program: [])
    evaluator.run("create")
    return [(call.name, call.arguments, call.condition) for call in evaluator.calls]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (r'"a\tb\n"', ["a\tb\n"]),
        (r'"\x41\101"', ["AA"]),
        ('"one \\\ntwo"', ["one two"]),
        ('"over\ntwo lines"', ["over\ntwo lines"]),
        ("@END\nfirst\n  second\nEND\n;", ["first\n  second\n", ";"]),
        ("a /* b */ c // d\n e", ["a", "c", "e"]),
        ("x<<=1", ["x", "<<=", "1"]),
        ("a[1..<2]", ["a", "[", "1", "..", "<", "2", "]"]),
    ],
)
def test_tokens(source, expected):
    assert values(source) == expected


def test_heredoc_array_is_one_string_for_each_line():
    calls = setup_calls("set_lines(@@END\none\ntwo\nEND\n);")

    assert calls == [("set_lines", [["one", "two"]], None)]


def test_macros_expand_with_arguments_quoting_and_pasting():
    source = '#define EXIT(d, r) d : "/hall/" + #r\n#define JOIN(a, b) a##b\nEXIT("north", ten) JOIN(se, t)'

    assert values(source) == ["north", ":", "/hall/", "+", "ten", "set"]


@pytest.mark.parametrize(
    ("condition", "taken"),
    [
        ("defined(YES) && !defined(NO)", True),
        ("YES > 1", True),
        ("(YES & 1) || NO", False),
        ("1 ? 0 : 1", False),
    ],
)
def test_conditional_directives(condition, taken):
    source = f"#define YES 2\n#if {condition}\ntaken\n#else\nother\n#endif\n"

    assert values(source) == ["taken" if taken else "other"]


def test_untaken_branches_are_not_read():
    assert values('#if 0\n"never closed\n#error no\n#endif\nafter') == ["after"]


def test_include_brings_macros_and_tokens():
    files = {"rooms.h": ("/include/rooms.h", '#define HALL "/d/hall"\nint included;\n')}

    found = tokens('#include "rooms.h"\nHALL', find_include=lambda name, _quoted, _including: files.get(name))

    assert [token.value if token.kind == "string" else token.text for token in found] == [
        "int",
        "included",
        ";",
        "/d/hall",
    ]


def test_a_macro_that_names_itself_expands_once():
    assert values("#define set_short set_short\nset_short") == ["set_short"]


@pytest.mark.parametrize(
    ("source", "line"),
    [
        ("void create() {\n  set_short(;\n}", 2),
        ("void create() {\n", 2),
        ('int a;\nstring b = "open', 2),
        ("#if 1\nint a;\n", None),
        ("#error out of rooms\n", 1),
    ],
)
def test_invalid_lpc_is_refused_with_its_line(source, line):
    with pytest.raises(LpcSyntaxError) as caught:
        program(source)

    if line is not None:
        assert caught.value.line == line


@pytest.mark.parametrize(
    "source",
    [
        'inherit "/std/room";\nprivate inherit ROOM;',
        "class point { int x; int y; }\nclass point p;",
        "mixed f() { return (: $1 + $2 :); }",
        "mixed f() { return function(int a) { return a * 2; }; }",
        "void f() { foreach (string k, mixed v in ([ ])) write(k); }",
        'void f(int a) { switch (a) { case 1..3: break; case "x": default: return; } }',
        "mixed f(mixed *a) { return a[<1] + a[1..] + a[0..<2]; }",
        "void f() { mixed e = catch { g(); }; }",
        "mixed f() { return x ? y : z ?? 1; }",
        "varargs int f(string a, mixed *b...) { return sizeof(b); }",
        "void f() { ob->g(1)->h(); ::create(); room::create(); efun::write(1); }",
        "void f() { int a, *b = ({ 1, 2, }); do { a++; } while (a < 3); for (;;) break; }",
    ],
)
def test_grammar(source):
    program(source, defines={"ROOM": Macro("ROOM", None, '"/std/room"')})


def test_setup_calls_have_values_and_conditions():
    calls = setup_calls(
        """
        int light = 2;
        string where = "/d/" + "hall";
        set_light(light * 2 + 1);
        set_exits(([ "north" : where, ]));
        if (random(2)) set_smell("tar"); else set_smell("salt");
        """
    )

    assert calls[0] == ("set_light", [5], None)
    assert calls[1] == ("set_exits", [LpcMapping([["north", "/d/hall"]])], None)
    assert [call for call in calls if call[0] == "set_smell"] == [
        ("set_smell", ["tar"], "random(2)"),
        ("set_smell", ["salt"], "!(random(2))"),
    ]


def test_a_library_counter_starts_at_zero():
    before = 'void setup() { set_short("in"); }'

    calls = setup_calls("do_setup++; ::create(); do_setup--; if (!do_setup) this_object()->setup();", before)

    assert calls == [("set_short", ["in"], None)]


def test_a_variable_changed_in_a_loop_is_not_known():
    calls = setup_calls("int i; while (busy()) i++; set_light(i);")

    assert calls[-1] == ("set_light", [LpcExpression("i")], None)


def test_a_value_only_the_running_game_knows_stays_code():
    calls = setup_calls("set_owner(this_player()->query_name());")

    assert ("set_owner", [LpcExpression("this_player()->query_name()")], None) in calls
