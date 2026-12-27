"""Where the files of a FluffOS mudlib are, as its driver configuration says."""

import os
import posixpath
import re
from pathlib import Path

from area_reader.lpc.lexer import ID, OPERATOR, LpcSyntaxError, Macro, Preprocessor
from area_reader.lpc.parser import parse

SOURCE_SUFFIXES = (".lpc", ".c")
CONFIG_NAME = re.compile(r"(?i)config|\.(?:cfg|conf|ini)$")
CONFIG_DIRECTORIES = ("", "etc", "secure/etc", "adm/etc")
CONFIG_LINE = re.compile(r"(?mi)^[ \t]*([a-z][a-z ]*?)[ \t]*:[ \t]*(.*?)[ \t]*(?:[ \t]#.*)?\r?$")
MAX_CONFIG_SIZE = 256 * 1024
INCLUDE_DIRECTORIES = ("/include", "/secure/include")
GLOBAL_INCLUDES = ("global.h", "globals.h")
LIBRARY_DIRECTORIES = ("std", "secure", "adm", "inherit", "lib", "obj")
AREA_DIRECTORIES = ("domains", "domain", "d")
"""Directories that mudlibs keep their areas in, directly under the root."""

PACKAGES = (
    "async", "compress", "contrib", "core", "crypto", "db", "develop", "external", "math", "matrix",
    "mudlib_stats", "ops", "parser", "pcre", "sha1", "sockets", "trim", "uids",
)  # fmt: skip
"""Packages of the driver, which announces each one it was built with as ``__PACKAGE_NAME__``."""
PREDEFINED = {
    **{f"__PACKAGE_{name.upper()}__": "" for name in PACKAGES},
    "FLUFFOS": "",
    "MUDOS": "",
    "HAS_ED": "",
    "HAS_PRINTF": "",
    "HAS_RUSAGE": "",
    "SIZEOFINT": "8",
    "MAX_INT": "9223372036854775807",
    "MIN_INT": "(-9223372036854775807 - 1)",
    "MAX_FLOAT": "1.7976931348623157e+308",
    "MIN_FLOAT": "2.2250738585072014e-308",
    "__VERSION__": '"FluffOS"',
}


def object_name(path):
    """Spell a file or object path as the driver names the object: from the root, without an extension."""
    path = posixpath.normpath("/" + path.replace("\\", "/").lstrip("/"))
    for suffix in SOURCE_SUFFIXES:
        if path.endswith(suffix):
            return path[: -len(suffix)]
    return path


def decode(data):
    """Decode source text. FluffOS wants UTF-8; older mudlibs that are not get one character per byte."""
    try:
        return data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        return data.decode("latin-1"), "latin-1"


def read_config(path):
    text, _encoding = decode(path.read_bytes())
    return {match[1].lower(): match[2] for match in CONFIG_LINE.finditer(text)}


def config_files(directory):
    """Yield the files in and near a directory that may be driver configurations."""
    for name in CONFIG_DIRECTORIES:
        place = directory / name
        if not place.is_dir():
            continue
        try:
            entries = sorted(place.iterdir())
        except OSError:  # a parent directory that this user may not list
            continue
        for entry in entries:
            if CONFIG_NAME.search(entry.name) and entry.is_file() and entry.stat().st_size <= MAX_CONFIG_SIZE:
                yield entry


class Mudlib:
    """A mudlib directory, or as much of one as an area was found with."""

    def __init__(self, root, include_directories=(), global_include=None, name=None, config=None):
        self.root = Path(root)
        self.include_directories = tuple(include_directories)
        self.global_include = global_include
        self.config = config
        self.defines = {key: Macro(key, None, body) for key, body in PREDEFINED.items()}
        self.defines["MUD_NAME"] = Macro("MUD_NAME", None, '"{}"'.format(name or ""))
        self._texts = {}
        self._inherits = {}
        self._includes = {}
        self._directive_lines = {}

    @classmethod
    def from_config(cls, config):
        """Return the mudlib that a driver configuration file describes, or ``None``."""
        config = Path(config).resolve()
        settings = read_config(config)
        directory = settings.get("mudlib directory")
        if directory is None:
            return None
        # A relative directory starts from wherever the driver is started, which is not always beside
        # the configuration. An absolute one is often that of another machine.
        candidates = [parent / directory for parent in config.parents] + [config.parent / "lib"]
        roots = [candidate.resolve() for candidate in candidates if candidate.is_dir()]
        master = object_name(settings.get("master file", ""))[1:]
        if not roots:
            return None
        root = next(
            (root for root in roots if any((root / (master + suffix)).is_file() for suffix in SOURCE_SUFFIXES)),
            roots[0],
        )
        return cls(
            root,
            [part.strip() for part in settings.get("include directories", "").split(":") if part.strip()],
            settings.get("global include file") or None,
            settings.get("name"),
            config,
        )

    @classmethod
    def containing(cls, path):
        """Find the mudlib that a file or directory belongs to, or that a directory holds."""
        path = Path(path).resolve()
        start = path if path.is_dir() else path.parent
        around = (start, *start.parents)
        for directory in around:
            for config in config_files(directory):
                found = cls.from_config(config)
                if found is not None and (found.root in around or start in found.root.parents):
                    return found
        for directory in around:
            if (directory / "include").is_dir() and any((directory / name).is_dir() for name in LIBRARY_DIRECTORIES):
                includes = [name for name in INCLUDE_DIRECTORIES if (directory / name[1:]).is_dir()]
                headers = (name for name in GLOBAL_INCLUDES if (directory / "include" / name).is_file())
                header = next(headers, None)
                return cls(directory, includes, header and f"<{header}>")
        for directory in around:
            if directory.name in AREA_DIRECTORIES:
                return cls(directory.parent)
        return cls(start)

    def object_path(self, path):
        """Return the driver's name for a file, extension included."""
        return "/" + os.path.relpath(Path(path).resolve(), self.root).replace("\\", "/")

    def file(self, path):
        """Return the file on disk for a path from the mudlib root."""
        return self.root / path.lstrip("/")

    def source_file(self, name):
        """Return the source file of an object as the driver resolves it, or ``None``."""
        if name.endswith(SOURCE_SUFFIXES):
            return name if self.file(name).is_file() else None
        return next((name + suffix for suffix in SOURCE_SUFFIXES if self.file(name + suffix).is_file()), None)

    def text(self, path):
        if path not in self._texts:
            self._texts[path] = decode(self.file(path).read_bytes())[0]
        return self._texts[path]

    def find_include(self, name, quoted, including):
        """Return the path and text of the file an ``#include`` names, or ``None``."""
        place = posixpath.dirname(including)
        if (name, quoted, place) not in self._includes:
            self._includes[name, quoted, place] = self._find_include(name, quoted, place)
        return self._includes[name, quoted, place]

    def _find_include(self, name, quoted, place):
        directories = [place] if quoted else []
        # A master object may add directories for each file (get_include_path); those are the
        # include directories of the domain or of the wizard that the file belongs to.
        around = []
        while place.strip("/"):
            around.append(place + "/include")
            place = posixpath.dirname(place)
        for directory in (*directories, *self.include_directories, *around):
            path = posixpath.normpath(posixpath.join("/", directory, name))
            if self.file(path).is_file():
                return path, self.text(path)
        if quoted and name.startswith("/") and self.file(name).is_file():
            return name, self.text(name)
        return None

    def preprocessor(self, path, text):
        return Preprocessor(
            text,
            path,
            object_path=path,
            find_include=self.find_include,
            defines=self.defines,
            global_include=self.global_include,
            lines=self._directive_lines,
        )

    def parse(self, path, text):
        """Return a file's ``Program`` and what its preprocessor had to report."""
        preprocessor = self.preprocessor(path, text)
        return parse(preprocessor), preprocessor.problems

    def inherits(self, name):
        """Return the object names a library object inherits, or none when it cannot be read."""
        if name not in self._inherits:
            self._inherits[name] = ()
            path = self.source_file(name)
            if path is not None:
                try:
                    tokens = self.preprocessor(path, self.text(path)).tokens()
                except LpcSyntaxError:
                    tokens = []
                self._inherits[name] = tuple(inherited_names(tokens))
        return self._inherits[name]

    def declares(self, names, function):
        """Tell whether objects or those they inherit define a function; ``None`` when a source is missing."""
        definition = re.compile(
            rf"^(?![ \t]*(?:return|else)\b)(?:[ \t]*(?:[a-z_]\w*[ \t*]+)+)?{re.escape(function)}[ \t]*\(", re.MULTILINE
        )
        pending = list(names)
        seen = set()
        complete = True
        while pending:
            name = pending.pop()
            if name in seen:
                continue
            seen.add(name)
            path = self.source_file(name) if isinstance(name, str) else None
            if path is None:
                complete = False
                continue
            if definition.search(self.text(path)):
                return True
            pending.extend(self.inherits(name))
        return False if complete else None


def inherited_names(tokens):
    """Yield the object names of a file's plain ``inherit`` statements."""
    for index, token in enumerate(tokens):
        if token.kind != ID or token.text != "inherit":
            continue
        path = ""
        for part in tokens[index + 1 :]:
            if isinstance(part.value, str):
                path += part.value
            elif part.kind != OPERATOR or part.text not in ("+", "(", ")"):
                if part.text == ";" and path:
                    yield object_name(path)
                break
