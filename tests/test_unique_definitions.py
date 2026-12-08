"""Catch shadowed definitions introduced by merges, including inside classes."""

import ast
from pathlib import Path

import pytest


DEFINITIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def dotted(node):
    if isinstance(node, ast.Call):
        return dotted(node.func)
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{dotted(node.value)}.{node.attr}"
    return ""


def duplicate_definitions(source, filename="<fixture>"):
    errors = []

    def scope(body, prefix):
        seen = {}
        properties = set()
        dispatchers = set()
        for node in body:
            if not isinstance(node, DEFINITIONS):
                continue
            decorators = {dotted(d) for d in node.decorator_list}
            previous = seen.get(node.name)
            overload = bool(decorators & {"overload", "typing.overload"})
            accessor = bool(decorators & {
                f"{node.name}.setter", f"{node.name}.deleter", f"{node.name}.getter"})
            registrations = {d.removesuffix(".register") for d in decorators
                             if d.endswith(".register")}
            registered = bool(registrations & dispatchers)
            if previous is not None:
                old, old_overload, old_registered = previous
                intentional = (
                    isinstance(old, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and (old_overload or (accessor and node.name in properties)
                         or (registered and old_registered)))
                if not intentional:
                    errors.append(f"{filename}:{node.lineno}: {prefix}{node.name} "
                                  f"shadows line {old.lineno}")
            seen[node.name] = (node, overload, registered)
            if "property" in decorators:
                properties.add(node.name)
            elif not accessor:
                properties.discard(node.name)
            if decorators & {"singledispatch", "functools.singledispatch",
                             "singledispatchmethod", "functools.singledispatchmethod"}:
                dispatchers.add(node.name)
            if isinstance(node, ast.ClassDef):
                scope(node.body, f"{prefix}{node.name}.")

    scope(ast.parse(source).body, "")
    return errors


def test_source_definitions_are_unique():
    root = Path(__file__).resolve().parents[1] / "src" / "ilk2"
    errors = [error for path in sorted(root.rglob("*.py"))
              for error in duplicate_definitions(path.read_text(), str(path.relative_to(root)))]
    assert not errors, "\n".join(errors)


@pytest.mark.parametrize("source", [
    "def f(): pass\ndef f(): pass",
    "async def f(): pass\nasync def f(): pass",
    "class C: pass\nclass C: pass",
    "class C:\n def f(self): pass\n def f(self): pass",
    "class C:\n class D: pass\n class D: pass",
    "def f(): pass\n@f.setter\ndef f(): pass",
    "def f(): pass\n@overload\ndef f(): pass",
])
def test_accidental_shadowing_is_rejected(source):
    assert duplicate_definitions(source)


@pytest.mark.parametrize("source", [
    "@overload\ndef f(x: int): ...\n@overload\ndef f(x: str): ...\ndef f(x): pass",
    "@typing.overload\ndef f(x: int): ...\ndef f(x): pass",
    "class C:\n @property\n def x(self): pass\n @x.setter\n def x(self,v): pass\n @x.deleter\n def x(self): pass",
    "@singledispatch\ndef f(x): pass\n@f.register(int)\ndef _(x): pass\n@f.register(str)\ndef _(x): pass",
    "class C:\n @functools.singledispatchmethod\n def f(self,x): pass\n @f.register(int)\n def _(self,x): pass\n @f.register(str)\n def _(self,x): pass",
    "class A:\n def f(self): pass\nclass B:\n def f(self): pass",
])
def test_intentional_python_definition_chains_are_allowed(source):
    assert duplicate_definitions(source) == []
