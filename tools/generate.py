#!/usr/bin/env python3
"""Generate a Blood 0.0.28 package from raylib 6.2 rlparser JSON.

Run from tools/generate.py. Python 3.10+, standard library only.
The output is a low-level desktop FFI, not a memory-safe engine API.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RAYLIB_VERSION = "6.2"
BLOOD_VERSION = "0.0.28"
PACKAGE_VERSION = "0.1.0"
MODULES = {"raylib": "Raylib", "raymath": "Raymath", "rlgl": "Rlgl"}
SECTIONS = ("defines", "structs", "aliases", "enums", "callbacks", "functions")
HEADER = f"// Generated raylib {RAYLIB_VERSION} / Blood {BLOOD_VERSION}. Do not edit.\nnamespace raylib\n\n"

# (Blood type, C bridge type). These C types have a stable desktop ABI.
SCALARS = {
    "bool": ("bool", "bool"),
    "signed char": ("i8", "int8_t"), "unsigned char": ("u8", "uint8_t"),
    "short": ("i16", "int16_t"), "unsigned short": ("u16", "uint16_t"),
    "int": ("i32", "int32_t"), "unsigned int": ("u32", "uint32_t"),
    "long long": ("i64", "int64_t"), "unsigned long long": ("u64", "uint64_t"),
    "float": ("f32", "float"), "double": ("f64", "double"),
    "int8_t": ("i8", "int8_t"), "uint8_t": ("u8", "uint8_t"),
    "int16_t": ("i16", "int16_t"), "uint16_t": ("u16", "uint16_t"),
    "int32_t": ("i32", "int32_t"), "uint32_t": ("u32", "uint32_t"),
    "int64_t": ("i64", "int64_t"), "uint64_t": ("u64", "uint64_t"),
}
# Always use a C wrapper for target-dependent types. The supported targets are 64-bit.
BRIDGE_SCALARS = {
    "char": ("u8", "uint8_t"), "long": ("i64", "int64_t"),
    "unsigned long": ("u64", "uint64_t"), "size_t": ("u64", "uint64_t"),
    "ptrdiff_t": ("i64", "int64_t"), "intptr_t": ("i64", "int64_t"),
    "uintptr_t": ("u64", "uint64_t"),
}
SPELLINGS = {"signed": "int", "signed int": "int", "unsigned": "unsigned int",
             "short int": "short", "signed short": "short", "signed short int": "short",
             "unsigned short int": "unsigned short", "long int": "long",
             "signed long": "long", "signed long int": "long", "unsigned long int": "unsigned long",
             "long long int": "long long", "signed long long": "long long",
             "signed long long int": "long long", "unsigned long long int": "unsigned long long",
             "_Bool": "bool"}
# A reviewed set of synchronous, non-null, read-only NUL-terminated string inputs.
# All other pointer inputs default to raw addresses, including optional strings.
CSTR_INPUTS = {
    "InitWindow": {"title"}, "SetWindowTitle": {"title"}, "DrawText": {"text"},
    "DrawTextEx": {"text"}, "DrawTextPro": {"text"}, "MeasureText": {"text"},
    "MeasureTextEx": {"text"}, "LoadTexture": {"fileName"}, "LoadImage": {"fileName"},
    "LoadFont": {"fileName"}, "LoadFontEx": {"fileName"}, "LoadSound": {"fileName"},
    "LoadMusicStream": {"fileName"}, "LoadWave": {"fileName"}, "LoadModel": {"fileName"},
    "LoadFileData": {"fileName"}, "LoadFileText": {"fileName"}, "FileExists": {"fileName"},
    "DirectoryExists": {"dirPath"}, "ExportImage": {"fileName"}, "TakeScreenshot": {"fileName"},
    "SetClipboardText": {"text"}, "DrawTextCodepoints": set(),
}
# Avoid directly linking header-only helpers or platform-specific library symbols.
KEYWORDS = set("as break const continue defer derive else enum extern fail fails false fn for from if impl in is let linear loop match move mut namespace needs priv provide pub ref requires return self service shareable struct test trait true type union unsafe view where while with".split())


class Unsupported(ValueError):
    """A declaration needs a manual binding; never guess its ABI."""


def ident(name: str) -> str:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        raise Unsupported(f"invalid C identifier: {name!r}")
    return name


def snake(name: str) -> str:
    name = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", name)
    name = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name).lower()
    return ident(name)


def field_name(name: str) -> str:
    name = snake(name)
    return "c_" + name if name in KEYWORDS else name


def normalized(value: str) -> str:
    value = " ".join(value.split())
    return re.sub(r"\s*\*\s*", " *", value)


def comment(text: str) -> str:
    return " ".join(str(text or "").split())


def load_api(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("functions"), list):
        raise ValueError(f"{path}: invalid rlparser JSON")
    for key in SECTIONS:
        data.setdefault(key, [])
        if not isinstance(data[key], list):
            raise ValueError(f"{path}: {key} must be a list")
    return data


def integer(value) -> int:
    if type(value) is int:
        return value
    if isinstance(value, str):
        token = re.sub(r"[uUlL]+$", "", value.strip())
        if re.fullmatch(r"[-+]?[0-9]+", token):
            return int(token, 10)
        if re.fullmatch(r"[-+]?0[xX][0-9a-fA-F]+", token):
            return int(token, 16)
    raise Unsupported(f"not a literal integer: {value!r}")


@dataclass(frozen=True)
class Type:
    kind: str
    blood: str
    c: str
    native: str
    direct: bool = False
    record: str = ""

    def to_native(self, expression: str) -> str:
        if self.kind == "address":
            return f"({self.native})(uintptr_t)({expression})"
        return f"({self.native})({expression})"

    def from_native(self, expression: str) -> str:
        if self.kind == "address":
            return f"(uint64_t)(uintptr_t)({expression})"
        return f"({self.c})({expression})"


@dataclass(frozen=True)
class Leaf:
    name: str           # Blood/C bridge field name
    path: str           # Native C field path, e.g. position.x or params[0]
    type: Type


@dataclass
class Record:
    native: str
    blood: str
    leaves: list[Leaf]
    direct: bool

    @property
    def bridge(self) -> str:
        return "br_record_" + self.native


class Generator:
    def __init__(self, apis: dict[str, dict], raw_callbacks: bool = False):
        self.apis = apis
        self.raw_callbacks = raw_callbacks
        self.structs = {}
        self.aliases = {}
        self.enums = set()
        self.callbacks = set()
        self.bounds = {}
        self.records: dict[str, Record] = {}
        self.record_names = set()
        self.visiting = set()
        self.symbols = set()
        self.method_names = {module: set() for module in MODULES}
        self.methods = {module: [] for module in MODULES}
        self.helpers = []
        self.c_functions = []
        self.constants = {}
        self.skipped = []
        self.report = {module: {"total": len(api["functions"]), "direct": 0, "bridge": 0, "skipped": 0}
                       for module, api in apis.items()}
        self.alias_report = {}
        self.collect_types()

    def skip(self, module, category, name, reason):
        self.skipped.append({"module": module, "category": category, "name": name, "reason": str(reason)})

    def collect_types(self):
        for module, api in self.apis.items():
            for item in api["structs"]:
                name = ident(item["name"])
                signature = [(f["name"], normalized(f["type"])) for f in item["fields"]]
                if name in self.structs:
                    existing = [(f["name"], normalized(f["type"])) for f in self.structs[name][1]["fields"]]
                    if signature != existing:
                        raise ValueError(f"Conflicting definitions of struct {name}")
                else:
                    self.structs[name] = (module, item)
            for item in api["aliases"]:
                name, target = ident(item["name"]), normalized(item["type"])
                if name in self.aliases and self.aliases[name] != target:
                    raise ValueError(f"Conflicting typedef {name}")
                self.aliases[name] = target
            self.enums.update(ident(item["name"]) for item in api["enums"])
            self.callbacks.update(ident(item["name"]) for item in api["callbacks"])
            for item in api["defines"]:
                try:
                    number = integer(item["value"])
                    name = ident(item["name"])
                    if name in self.bounds and self.bounds[name] != number:
                        raise ValueError(f"Conflicting define {name}")
                    self.bounds[name] = number
                except Unsupported:
                    pass

    def resolve(self, name):
        name = normalized(name)
        seen = set()
        while name in self.aliases:
            if name in seen:
                raise Unsupported(f"cyclic typedef {name}")
            seen.add(name)
            name = self.aliases[name]
        return name

    def map_type(self, raw, *, cstr=False, parameter=False):
        original = normalized(raw)

        # Remove top-level const from by-value parameters.
        # Preserve const on pointers and array parameters.
        if parameter and "*" not in original and "[" not in original:
            original = original.removeprefix("const ")

        name = self.resolve(original)
        # In C, a one-dimensional array parameter decays to a pointer.
        if parameter and re.fullmatch(r"[^\[\]]+\[[^\[\]]*\]", name):
            name = name.split("[")[0].strip() + " *"
            original = name
        if "[" in name or "]" in name or "(" in name or ")" in name or name == "...":
            raise Unsupported(f"unsupported declarator: {raw}")
        if cstr and name == "const char *":
            return Type("cstr", "std.ffi.CStr", "const char *", "const char *", True)
        if "*" in name:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9 ]*(?:\s*\*\s*(?:const\s*)?)+", name):
                raise Unsupported(f"unsupported pointer declarator: {raw}")
            # Outer const is irrelevant on a by-value parameter/return.
            return Type("address", "u64", "uint64_t", original, False)
        if name in self.callbacks:
            if not self.raw_callbacks:
                raise Unsupported(f"callback {name} needs lifetime/thread review (or --raw-callbacks)")
            return Type("address", "u64", "uint64_t", original, False)
        name = SPELLINGS.get(name, name)
        if name == "void":
            return Type("void", "", "void", "void", True)
        if name in SCALARS:
            b, c = SCALARS[name]
            return Type("scalar", b, c, original, True)
        if name in BRIDGE_SCALARS:
            b, c = BRIDGE_SCALARS[name]
            return Type("scalar", b, c, original, False)
        if name in self.enums:
            # C enum representation is implementation-defined. C performs conversion.
            return Type("scalar", "i32", "int32_t", original, False)
        if name in self.structs:
            record = self.record(name)
            return Type("record", record.blood, record.bridge, original, record.direct, name)
        raise Unsupported(f"unknown C type: {raw}")

    def field_parts(self, field):
        raw, name = normalized(field["type"]), field["name"]
        # rlparser versions put array extents in either type or name.
        suffix = "".join(re.findall(r"\[[^\]]*\]", raw + name))
        raw = raw.split("[")[0].strip()
        name = ident(name.split("[")[0].strip())
        dims = []
        for token in re.findall(r"\[([^\]]*)\]", suffix):
            token = token.strip()
            value = self.bounds[token] if token in self.bounds else integer(token)
            if value <= 0:
                raise Unsupported(f"nonpositive/flexible array: {field['name']}")
            dims.append(value)
        if math.prod(dims) > 256:
            raise Unsupported(f"array too large to flatten: {field['name']}")
        return raw, name, dims

    def record(self, name):
        if name in self.records:
            return self.records[name]
        if name in self.visiting:
            raise Unsupported(f"recursive by-value record: {name}")
        self.visiting.add(name)
        try:
            item = self.structs[name][1]
            blood_name = name if name[0].isupper() else name[0].upper() + name[1:]
            ident(blood_name)
            if blood_name in self.record_names:
                raise Unsupported(f"Blood type collision: {blood_name}")
            leaves, direct = [], True
            for field in item["fields"]:
                raw, native_name, dims = self.field_parts(field)
                t = self.map_type(raw)
                if t.kind == "void":
                    raise Unsupported("void struct field")
                if dims or t.kind == "record" or not t.direct:
                    direct = False
                def flatten(path, output, remaining):
                    if remaining:
                        for index in range(remaining[0]):
                            flatten(f"{path}[{index}]", f"{output}_{index}", remaining[1:])
                    elif t.kind == "record":
                        for leaf in self.records[t.record].leaves:
                            leaves.append(Leaf(output + "_" + leaf.name, path + "." + leaf.path, leaf.type))
                    else:
                        leaves.append(Leaf(output, path, t))
                flatten(native_name, field_name(native_name), dims)
            if not leaves or len(leaves) > 1024:
                raise Unsupported("empty or oversized record")
            if len({leaf.name for leaf in leaves}) != len(leaves):
                raise Unsupported("flattened record field collision")
            record = Record(name, blood_name, leaves, direct)
            self.records[name] = record
            self.record_names.add(blood_name)
            return record
        finally:
            self.visiting.remove(name)

    def emit_records(self):
        for name, (module, _) in self.structs.items():
            try:
                self.record(name)
            except Unsupported as error:
                self.skip(module, "structs", name, error)
        for name in sorted(self.aliases):
            try:
                self.alias_report[name] = self.map_type(name).blood
            except Unsupported as error:
                self.skip("shared", "aliases", name, error)

    def blood_records(self):
        lines = []
        for record in self.records.values():
            lines += [f"/// C {'record' if record.direct else 'bridge value (not native memory layout)'}: {record.native}.",
                      "@repr(C) @derive(Copy)", f"pub struct {record.blood} {{"]
            lines += [f"    {leaf.name}: {leaf.type.blood}," for leaf in record.leaves]
            lines += ["}", ""]
        return HEADER + "\n".join(lines)

    def c_records(self):
        lines = []
        for record in self.records.values():
            lines += ["typedef struct {"]
            lines += [f"    {leaf.type.c} {leaf.name};" for leaf in record.leaves]
            lines += [f"}} {record.bridge};"]
            if record.direct:
                lines += [f'_Static_assert(sizeof({record.bridge}) == sizeof({record.native}), "{record.native} size");',
                          f'_Static_assert(_Alignof({record.bridge}) == _Alignof({record.native}), "{record.native} alignment");']
                for leaf in record.leaves:
                    lines.append(f'_Static_assert(offsetof({record.bridge}, {leaf.name}) == offsetof({record.native}, {leaf.path}), "{record.native}.{leaf.path} offset");')
            lines += [f"static {record.native} br_to_{record.native}(const {record.bridge} *v) {{",
                      f"    {record.native} result = {{0}};"]
            for leaf in record.leaves:
                lines.append(f"    result.{leaf.path} = {leaf.type.to_native('v->' + leaf.name)};")
            lines += ["    return result;", "}", f"static {record.bridge} br_from_{record.native}({record.native} v) {{",
                      f"    {record.bridge} result = {{0}};"]
            for leaf in record.leaves:
                lines.append(f"    result.{leaf.name} = {leaf.type.from_native('v.' + leaf.path)};")
            lines += ["    return result;", "}", ""]
        return lines

    def add_function(self, module, function):
        symbol = ident(function["name"])
        name = field_name(symbol)
        params = []
        seen = set()
        for index, item in enumerate(function.get("params") or []):
            raw = item["type"]
            if "..." in raw or "..." in item.get("name", ""):
                raise Unsupported("variadic function requires a fixed-signature wrapper")
            if normalized(raw) == "void" and len(function["params"]) == 1:
                continue
            original = item.get("name") or f"arg{index}"
            pname = "p_" + snake(original.split("[")[0])
            if pname in seen:
                raise Unsupported(f"parameter name collision: {pname}")
            seen.add(pname)
            t = self.map_type(raw, cstr=original in CSTR_INPUTS.get(symbol, set()), parameter=True)
            if t.kind == "void":
                raise Unsupported("unexpected void parameter")
            params.append((pname, t))
        result = self.map_type(function["returnType"])
        if name in self.method_names[module]:
            raise Unsupported("Blood method name collision")
        # Direct only for well-defined core C ABI types. All inline math is bridged.
        direct = module == "raylib" and result.direct and all(t.direct for _, t in params)
        blood_params = []
        if direct:
            for pname, t in params:
                blood_params.append(f"{'move ' if t.kind == 'record' else ''}{pname}: {t.blood}")
            blood_result = f" -> {result.blood}" if result.kind != "void" else ""
            external = symbol
            c_code = None
        else:
            external = f"br_{module}_{symbol}"
            c_params, args = [], []
            for pname, t in params:
                blood_params.append(f"{pname}: {t.blood}")
                if t.kind == "record":
                    c_params.append(f"const {t.c} *{pname}")
                    args.append(f"br_to_{t.record}({pname})")
                else:
                    c_params.append(f"{t.c} {pname}")
                    args.append(t.to_native(pname))
            call = f"{symbol}({', '.join(args)})"
            if result.kind == "record":
                blood_params.append(f"mut br_out: {result.blood}")
                c_params.append(f"{result.c} *br_out")
                c_return, blood_result = "void", ""
                body = f"*br_out = br_from_{result.record}({call});"
            elif result.kind == "void":
                c_return, blood_result, body = "void", "", call + ";"
            else:
                c_return, blood_result = result.c, f" -> {result.blood}"
                body = f"return {result.from_native(call)};"
            c_code = f"{c_return} {external}({', '.join(c_params) or 'void'}) {{\n    {body}\n}}"
        if external in self.symbols:
            raise Unsupported(f"duplicate external symbol: {external}")
        description = comment(function.get("description", ""))
        lines = [f"    /// {description}"] if description else []
        if not direct:
            lines.append(f"    /// Native C bridge for {symbol}.")
        lines.append(f'    fn {name}({", ".join(blood_params)}){blood_result} = "{external}"')
        self.methods[module].extend(lines)
        self.symbols.add(external)
        self.method_names[module].add(name)
        if c_code:
            self.c_functions.append(c_code)
        self.report[module]["direct" if direct else "bridge"] += 1

    def emit_functions(self):
        for module, api in self.apis.items():
            for function in api["functions"]:
                try:
                    self.add_function(module, function)
                except Unsupported as error:
                    self.report[module]["skipped"] += 1
                    self.skip(module, "functions", function["name"], error)
            for callback in api["callbacks"]:
                self.skip(module, "callbacks", callback["name"],
                          "callback implementation, retention and thread entry are not generated")

    def add_helper(self, name, signature, c_source):
        symbol = "br_mem_" + name
        if symbol in self.symbols:
            raise ValueError(f"helper symbol collision: {symbol}")
        self.symbols.add(symbol)
        self.helpers.append(f'    fn {signature} = "{symbol}"')
        self.c_functions.append(c_source)

    def emit_memory_helpers(self):
        # Raw native allocations are separate from Raylib-owned resource allocations.
        self.add_helper("alloc", "alloc(p_bytes: u64) -> u64",
                        "uint64_t br_mem_alloc(uint64_t n) { return (uint64_t)(uintptr_t)calloc(1, (size_t)n); }")
        self.add_helper("free", "free(p_address: u64)",
                        "void br_mem_free(uint64_t p) { free((void *)(uintptr_t)p); }")
        for b, c in [("u8", "uint8_t"), ("i32", "int32_t"), ("u32", "uint32_t"), ("u64", "uint64_t"), ("f32", "float")]:
            self.add_helper("read_" + b, f"read_{b}(p_address: u64) -> {b}",
                            f"{c} br_mem_read_{b}(uint64_t p) {{ {c} v; memcpy(&v, (const void *)(uintptr_t)p, sizeof(v)); return v; }}")
            self.add_helper("write_" + b, f"write_{b}(p_address: u64, p_value: {b})",
                            f"void br_mem_write_{b}(uint64_t p, {c} v) {{ memcpy((void *)(uintptr_t)p, &v, sizeof(v)); }}")
        for record in self.records.values():
            name, c, b = snake(record.native), record.native, record.blood
            self.add_helper(name + "_size", f"{name}_size() -> u64",
                            f"uint64_t br_mem_{name}_size(void) {{ return sizeof({c}); }}")
            self.add_helper(name + "_read", f"{name}_read(p_address: u64, mut br_out: {b})",
                            f"void br_mem_{name}_read(uint64_t p, {record.bridge} *out) {{ {c} v; memcpy(&v, (const void *)(uintptr_t)p, sizeof(v)); *out = br_from_{c}(v); }}")
            self.add_helper(name + "_write", f"{name}_write(p_address: u64, p_value: {b})",
                            f"void br_mem_{name}_write(uint64_t p, const {record.bridge} *v) {{ {c} n = br_to_{c}(v); memcpy((void *)(uintptr_t)p, &n, sizeof(n)); }}")

    def add_constant(self, name, btype, value):
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", name):
            raise Unsupported("not a public constant identifier")
        pair = (btype, value)
        if name in self.constants and self.constants[name] != pair:
            raise Unsupported("conflicting constant name")
        self.constants[name] = pair

    def emit_constants(self):
        for module, api in self.apis.items():
            for enum in api["enums"]:
                for value in enum["values"]:
                    try:
                        number = integer(value["value"])
                        unsigned = enum["name"] in {"ConfigFlags", "Gesture"} or number > 2**31 - 1
                        if not (0 <= number < 2**32 if unsigned else -2**31 <= number < 2**31):
                            raise Unsupported("enum value outside 32-bit range")
                        self.add_constant(value["name"], "u32" if unsigned else "i32", str(number))
                    except Unsupported as error:
                        self.skip(module, "enums", value["name"], error)
        pending = []
        for module, api in self.apis.items():
            for d in api["defines"]:
                name, kind, value = d["name"], d["type"], d["value"]
                try:
                    if kind in {"INT", "LONG", "HEX", "UINT", "ULONG", "LONGLONG", "ULONGLONG"}:
                        n = integer(value)
                        unsigned = kind in {"HEX", "UINT", "ULONG", "ULONGLONG"} or n >= 2**31
                        if unsigned and 0 <= n < 2**64:
                            typ = "u32" if n < 2**32 and kind not in {"ULONG", "ULONGLONG"} else "u64"
                        elif not unsigned and -2**63 <= n < 2**63:
                            typ = "i32" if -2**31 <= n < 2**31 and kind not in {"LONG", "LONGLONG"} else "i64"
                        else:
                            raise Unsupported("integer outside supported range")
                        self.add_constant(name, typ, str(n))
                    elif kind in {"FLOAT", "DOUBLE"}:
                        n = float(str(value).rstrip("fF"))
                        if not math.isfinite(n):
                            raise Unsupported("nonfinite float")
                        self.add_constant(name, "f32" if kind == "FLOAT" else "f64", repr(n))
                    elif kind == "STRING" and isinstance(value, str):
                        # Blood's strings interpolate '$'; escape it.
                        self.add_constant(name, "str", json.dumps(value.replace("$", "$$"), ensure_ascii=False))
                    elif kind == "COLOR" and "Color" in self.records:
                        match = re.fullmatch(r"CLITERAL\(Color\)\s*\{\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\}", str(value))
                        if not match or any(int(n) > 255 for n in match.groups()):
                            raise Unsupported("unrecognized Color literal")
                        r, g, b, a = match.groups()
                        self.add_constant(name, "Color", f"Color {{ r: {r}, g: {g}, b: {b}, a: {a} }}")
                    elif name in {"DEG2RAD", "RAD2DEG"} and kind == "FLOAT_MATH":
                        self.add_constant(name, "f32", repr(math.pi / 180 if name == "DEG2RAD" else 180 / math.pi))
                    elif isinstance(value, str) and re.fullmatch(r"[A-Z][A-Z0-9_]*", value):
                        pending.append((module, name, value))
                    else:
                        raise Unsupported(f"macro {kind} is not a supported literal")
                except (Unsupported, ValueError) as error:
                    self.skip(module, "defines", name, error)
        while pending:
            remaining = []
            for module, name, target in pending:
                if target not in self.constants:
                    remaining.append((module, name, target))
                else:
                    try:
                        self.add_constant(name, *self.constants[target])
                    except Unsupported as error:
                        self.skip(module, "defines", name, error)
            if len(remaining) == len(pending):
                for module, name, target in remaining:
                    self.skip(module, "defines", name, f"unresolved constant alias: {target}")
                break
            pending = remaining

    def manifest(self, version):
        lines = [
            "// Generated by tools/generate.py",
            "Package {",
            '    name: "raylib"',
            f'    version: "{version}"',
            "    ffi: Ffi {",
            "        symbols: ["
        ]
        lines += [f'            "{symbol}",' for symbol in sorted(self.symbols)]
        lines += ["        ]", '        common: Link {', '            c_sources: ["native/bridge.c"]',
                  '            libs: ["raylib"]', '        }', '        linux: Link { libs: ["m"] }', "    }", "}", ""]
        return "\n".join(lines)

    def bridge_source(self):
        lines = ["/* Generated by tools/generate.py. */", "#include <stdint.h>", "#include <stdbool.h>",
                 "#include <stddef.h>", "#include <stdlib.h>", "#include <string.h>", "#include <limits.h>",
                 '#include "raylib.h"', '#if RAYLIB_VERSION_MAJOR != 6 || RAYLIB_VERSION_MINOR != 2 || RAYLIB_VERSION_PATCH != 0',
                 '#error "This binding requires raylib 6.2.0 headers"', '#endif']
        if "raymath" in self.apis:
            lines += ["#define RAYMATH_STATIC_INLINE", '#include "raymath.h"']
        if "rlgl" in self.apis:
            lines += ['#include "rlgl.h"']
        lines += ['_Static_assert(CHAR_BIT == 8 && sizeof(int) == 4 && sizeof(short) == 2, "unsupported C integer ABI");',
                  '_Static_assert(sizeof(void *) == 8 && sizeof(uintptr_t) == 8, "64-bit desktop targets only");',
                  '_Static_assert(sizeof(float) == 4 && sizeof(double) == 8 && sizeof(bool) == 1, "unsupported C scalar ABI");', ""]
        lines += self.c_records()
        lines += self.c_functions
        return "\n\n".join(lines) + "\n"

    def generate(self, version, hashes):
        self.emit_records()
        self.emit_functions()
        self.emit_constants()
        self.emit_memory_helpers()
        if not any(self.methods.values()):
            raise ValueError("No functions generated; check API input")
        services = []
        for module, methods in self.methods.items():
            if methods:
                services += [f"pub extern service {MODULES[module]} {{", *methods, "}", ""]
        services += ["/// Raw memory operations. Caller must ensure valid address, size, lifetime and ownership.",
                     "pub extern service RawMemory {", *self.helpers, "}", ""]
        counts = {key: sum(r[key] for r in self.report.values()) for key in ("total", "direct", "bridge", "skipped")}
        report = {"raylib_version": RAYLIB_VERSION, "blood_version": BLOOD_VERSION, "package_version": version,
                  "input_sha256": hashes, "modules": self.report, "functions": counts,
                  "records": {name: {"blood_type": r.blood, "native_layout": r.direct,
                                      "fields": {f.name: f.path for f in r.leaves}} for name, r in self.records.items()},
                  "aliases_canonicalized": self.alias_report, "constants": len(self.constants),
                  "unsupported": self.skipped, "verified_blood_abi": False}
        constants = [f"pub const {name}: {t} = {value}" for name, (t, value) in sorted(self.constants.items())]
        files = {"lib.blood": HEADER + "\n".join(services), "types.blood": self.blood_records(),
                 "constants.blood": HEADER + "\n".join(constants) + "\n", "package.blood": self.manifest(version),
                 "native/bridge.c": self.bridge_source(), "coverage.json": json.dumps(report, indent=2) + "\n"}
        return files, report


def parse_headers(source: Path, api_dir: Path, modules: list[str], cc: str):
    """Build raylib's own parser; produce JSON from a local 6.2 source checkout."""
    parser = source / "tools/rlparser/rlparser.c"
    header = source / "src/raylib.h"
    text = header.read_text(encoding="utf-8")
    for macro, n in [("MAJOR", 6), ("MINOR", 2), ("PATCH", 0)]:
        if not re.search(rf"^\s*#define\s+RAYLIB_VERSION_{macro}\s+{n}\b", text, re.M):
            raise ValueError("Expected a raylib 6.2.0 source checkout")
    api_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as temp:
        binary = Path(temp) / "rlparser.exe"
        subprocess.run([cc, str(parser), "-std=c99", "-O2", "-o", str(binary)], check=True)
        for module in modules:
            output = api_dir / f"{module}_api.json"
            args = [str(binary), "-i", str(source / "src" / f"{module}.h"), "-o", str(output),
                    "-f", "JSON", "-d", "RMAPI" if module == "raymath" else "RLAPI"]
            if module == "rlgl":
                args += ["-t", "RLGL IMPLEMENTATION"]
            subprocess.run(args, check=True)
            load_api(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api-dir", type=Path, default=ROOT / "api")
    parser.add_argument("--out", type=Path, default=ROOT / "dist")
    parser.add_argument("--modules", nargs="+", choices=list(MODULES), default=["raylib"])
    parser.add_argument("--raylib-source", type=Path, help="local raylib 6.2 checkout; regenerate selected API JSON")
    parser.add_argument("--cc", default="cc", help="C compiler for the upstream parser and bridge check")
    parser.add_argument("--check-c", action="store_true", help="syntax-check generated bridge against installed/local raylib headers")
    parser.add_argument("--include-dir", type=Path, action="append", default=[], help="additional C include directory (repeatable)")
    parser.add_argument("--version", default=PACKAGE_VERSION)
    parser.add_argument("--raw-callbacks", action="store_true", help="allow native callback addresses; does NOT generate Blood callback adapters")
    parser.add_argument("--strict", action="store_true", help="exit nonzero if any requested function or struct was skipped")
    args = parser.parse_args()
    if not re.fullmatch(r"\d+\.\d+\.\d+", args.version):
        parser.error("--version must be MAJOR.MINOR.PATCH")
    modules = [module for module in MODULES if module in args.modules or module == "raylib"]
    if args.raylib_source:
        parse_headers(args.raylib_source.resolve(), args.api_dir.resolve(), modules, args.cc)
    apis, hashes = {}, {}
    for module in modules:
        path = args.api_dir / f"{module}_api.json"
        apis[module] = load_api(path)
        hashes[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    # Check core version when supplied by the upstream parser.
    defs = {d["name"]: d["value"] for d in apis["raylib"]["defines"]}
    for key, expected in [("MAJOR", 6), ("MINOR", 2), ("PATCH", 0)]:
        macro = "RAYLIB_VERSION_" + key
        if macro in defs and integer(defs[macro]) != expected:
            parser.error(f"{macro} must be {expected}; use raylib 6.2 JSON")
    files, report = Generator(apis, args.raw_callbacks).generate(args.version, hashes)
    for name, contents in files.items():
        path = args.out / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents, encoding="utf-8", newline="\n")
    if args.check_c:
        includes = list(args.include_dir)
        if args.raylib_source:
            includes.append(args.raylib_source / "src")
        flags = [flag for directory in includes for flag in ("-I", str(directory.resolve()))]
        subprocess.run([args.cc, "-std=c11", "-fsyntax-only", "-Werror=implicit-function-declaration",
                        *flags, str(args.out / "native/bridge.c")], check=True)
        print("Generated C bridge passed the C compiler syntax check (not a link or Blood ABI test).")
    counts = report["functions"]
    generated = counts["direct"] + counts["bridge"]
    print(f"Generated: {generated}/{counts['total']} functions ({counts['direct']} direct, {counts['bridge']} bridged)")
    print(f"Skipped: {counts['skipped']} functions; see {args.out / 'coverage.json'}")
    print("Generation is not Blood compilation or ABI verification.")
    if args.strict and any(x["category"] in {"functions", "structs"} for x in report["unsupported"]):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
