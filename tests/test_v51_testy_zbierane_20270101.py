"""V51-RUN-14: CI uruchamia `unittest discover`. Funkcji testowej poza klasą nie zbiera i nikomu o tym nie mówi, a biblioteki pytest nie instaluje."""
import ast
from pathlib import Path
import unittest


def not_collected(source):
    tree = ast.parse(source)
    loose = [node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith('test')]
    libraries = [name for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))
                 for name in ([item.name for item in node.names] if isinstance(node, ast.Import) else [node.module or '']) if name.split('.')[0] == 'pytest']
    return loose + libraries


class TestsAreCollected(unittest.TestCase):
    def test_kazda_proba_jest_w_klasie_unittest(self):
        files = sorted(Path(__file__).parent.glob('test_*.py'))
        self.assertGreater(len(files), 100)
        self.assertEqual({file.name: lost for file in files if (lost := not_collected(file.read_text(encoding='utf-8')))}, {})

    def test_funkcja_poza_klasa_i_pytest_sa_wykrywane(self):
        self.assertEqual(not_collected('import pytest\n\ndef test_a(tmp_path):\n    pass\n\ndef helper():\n    pass\n'), ['test_a', 'pytest'])
        self.assertEqual(not_collected('import unittest\n\nclass A(unittest.TestCase):\n    def test_a(self):\n        pass\n'), [])


if __name__ == '__main__':
    unittest.main()
