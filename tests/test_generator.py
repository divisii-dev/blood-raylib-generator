import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tools.generate import Generator, SECTIONS, snake, Unsupported

ROOT = Path(__file__).resolve().parents[1]


class TestNaming(unittest.TestCase):

    def test_snake_case(self):
        self.assertEqual(snake("InitWindow"), "init_window")
        self.assertEqual(snake("GetFPS"), "get_fps")
        self.assertEqual(snake("SetTargetFPS"), "set_target_fps")


class TestTypes(unittest.TestCase):

    def setUp(self):
        api = {section: [] for section in SECTIONS}
        self.generator = Generator({"raylib": api})

    def test_primitive_types(self):
        mappings = {
            "int": "i32",
            "unsigned int": "u32",
            "float": "f32",
            "double": "f64",
            "bool": "bool",
        }

        for c_type, blood_type in mappings.items():
            with self.subTest(c_type=c_type):
                result = self.generator.map_type(c_type)
                self.assertEqual(result.blood, blood_type)

    def test_const_parameter(self):
        result = self.generator.map_type(
            "const int",
            parameter=True
        )

        self.assertEqual(result.blood, "i32")

    def test_pointer(self):
        result = self.generator.map_type("void *")

        self.assertEqual(result.blood, "u64")
        self.assertEqual(result.kind, "address")

    def test_c_string(self):
        result = self.generator.map_type(
            "const char *",
            cstr=True,
            parameter=True
        )

        self.assertEqual(result.blood, "std.ffi.CStr")

    def test_unknown_type(self):
        with self.assertRaises(Unsupported):
            self.generator.map_type("UnknownType")


class TestGeneration(unittest.TestCase):

    def test_full_generation(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)

            subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "tools" / "generate.py"),
                    "--modules",
                    "raylib",
                    "raymath",
                    "rlgl",
                    "--out",
                    str(output),
                ],
                cwd=ROOT,
                check=True
            )

            expected_files = [
                "lib.blood",
                "types.blood",
                "constants.blood",
                "package.blood",
                "coverage.json",
                "native/bridge.c",
            ]

            for filename in expected_files:
                with self.subTest(filename=filename):
                    self.assertTrue(
                        (output / filename).is_file()
                    )

            report = json.loads(
                (output / "coverage.json").read_text()
            )

            functions = report["functions"]

            generated = (
                functions["direct"] + functions["bridge"]
            )

            self.assertEqual(functions["total"], 928)
            self.assertEqual(generated, 916)
            self.assertEqual(functions["skipped"], 12)

            self.assertEqual(
                report["modules"]["raymath"]["skipped"], 0
            )

            self.assertEqual(
                report["modules"]["rlgl"]["skipped"], 0
            )


if __name__ == "__main__":
    unittest.main()