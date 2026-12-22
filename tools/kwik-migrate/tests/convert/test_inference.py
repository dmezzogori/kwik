"""Property test of the inference: random programs against a reference evaluator, asked in random orders."""

import random
from pathlib import Path

import libcst
import pytest
from kwik_migrate.convert.inference import Inference
from kwik_migrate.convert.manifest import Manifest
from kwik_migrate.convert.scopes import collect
from kwik_migrate.index import ProjectIndex

from tests.conftest import write

PROGRAMS = 300
ORDERS = 4
CLASSES = ("A", "B", "C")
ATTRIBUTES = ("p", "q")
METHODS = ("make", "same")
FUNCTIONS = ("f0", "f1", "f2")
NAMES = ("x", "y", "z")
MODULES = ("one", "two")
STATEMENTS = 5
PROPERTIES = 0.5
ANY = "?"

# An expression is a class name (its instance), a variable, or a tuple: ("attribute", receiver, name),
# ("or", left, right), ("none",), ("other", module, name) for a variable of the other module, ("call", function) or
# ("method", receiver, name); a method named ``same`` returns ``Self``, and an attribute may be a property.
Expression = str | tuple


def random_expression(rng: random.Random, module: str, depth: int = 0) -> Expression:  # noqa: PLR0911
    """Return a random expression."""
    kinds = ["class", "name", "name", "other", "none", "call"]
    kinds += ["attribute", "attribute", "or", "method"] * (depth < len(NAMES))
    match rng.choice(kinds):
        case "class":
            return rng.choice(CLASSES)
        case "name":
            return rng.choice(NAMES)
        case "none":
            return ("none",)
        case "other":
            return ("other", next(name for name in MODULES if name != module), rng.choice(NAMES))
        case "call":
            return ("call", rng.choice(FUNCTIONS))
        case "method":
            return ("method", random_expression(rng, module, depth + 1), rng.choice(METHODS))
        case "or":
            return ("or", random_expression(rng, module, depth + 1), random_expression(rng, module, depth + 1))
        case _:
            return ("attribute", random_expression(rng, module, depth + 1), rng.choice(ATTRIBUTES))


def render(expression: Expression) -> str:  # noqa: PLR0911
    """Return the source of an expression."""
    match expression:
        case str():
            return f"{expression}()" if expression in CLASSES else expression
        case ("none",):
            return "None"
        case ("other", module, name):
            return f"{module}.{name}"
        case ("or", left, right):
            return f"({render(left)} or {render(right)})"
        case ("call", function):
            return f"{function}()"
        case ("method", receiver, name):
            return f"{render(receiver)}.{name}()"
        case (_, receiver, name):
            return f"{render(receiver)}.{name}"


def reference(  # noqa: C901
    program: dict[str, list[tuple[str, Expression]]],
    attributes: dict[tuple[str, str], str],
    results: dict[str, str],
) -> dict[tuple[str, str], set[str]]:
    """Return every class each variable can hold, by adding classes until nothing changes; ``ANY`` is any class."""
    bound = {(module, name) for module, statements in program.items() for name, _ in statements}
    held: dict[tuple[str, str], set[str]] = {
        (module, name): set() if (module, name) in bound else {ANY} for module in MODULES for name in NAMES
    }

    def collapse(classes: set[str]) -> set[str]:
        return {ANY} if len(classes) > 1 else classes

    def value(expression: Expression, module: str) -> set[str]:  # noqa: PLR0911
        match expression:
            case str():
                return {expression} if expression in CLASSES else held[module, expression]
            case ("none",):
                return set()
            case ("other", other, name):
                return held[other, name]
            case ("or", left, right):
                return collapse(value(left, module) | value(right, module))
            case ("call", function):
                return {results[function]}
            case ("method", receiver, "same"):
                return value(receiver, module)
            case (_, receiver, name):
                return {ANY if cls == ANY else attributes[cls, name] for cls in value(receiver, module)}

    statements = [(module, *statement) for module, found in program.items() for statement in found]
    # Each pass before the last changes a name, and a name changes at most twice.
    for _ in range(2 * len(held) + 1):
        for module, name, expression in statements:
            held[module, name] = collapse(held[module, name] | value(expression, module))
    return held


@pytest.fixture(scope="module")
def manifest() -> Manifest:
    """Return the packaged manifest."""
    return Manifest.load()


@pytest.mark.parametrize("in_function", [False, True])
def test_random_programs_agree_with_the_reference_in_any_order(
    tmp_path: Path, manifest: Manifest, *, in_function: bool
) -> None:
    """The type of a name is the one class all its bindings give, whatever is asked first."""
    for seed in range(PROGRAMS):
        rng = random.Random(seed)
        attributes = {(cls, name): rng.choice([*CLASSES, ANY]) for cls in CLASSES for name in (*ATTRIBUTES, "make")}
        results = {function: rng.choice([*CLASSES, ANY]) for function in FUNCTIONS}
        classes = "from typing import Self\nfrom vendor import Any\n"
        for cls in CLASSES:
            classes += f"class {cls}:\n    def same(self) -> Self: ...\n"
            for name in (*ATTRIBUTES, "make"):
                annotation = "'Any | int'" if attributes[cls, name] == ANY else f"'{attributes[cls, name]}'"
                if name == "make":
                    classes += f"    def make(self) -> {annotation}: ...\n"
                elif rng.random() < PROPERTIES:
                    classes += f"    @property\n    def {name}(self) -> {annotation}: ...\n"
                else:
                    classes += f"    {name}: {annotation}\n"
        for function, result in results.items():
            classes += f"def {function}(){'' if result == ANY else f' -> {result}'}: ...\n"
        modules = MODULES[:1] if in_function else MODULES
        program = {
            module: [
                (rng.choice(NAMES), random_expression(rng, module))
                for _ in range(rng.randint(len(NAMES), len(NAMES) + STATEMENTS))
            ]
            for module in modules
        }
        write(tmp_path / "src/app/__init__.py", "")
        write(tmp_path / "src/app/classes.py", classes)
        for module in MODULES:
            other = next(name for name in MODULES if name != module)
            lines = [f"{name} = {render(value)}" for name, value in program.get(module, [])]
            body = "def f():\n" + "".join(f"    {line}\n" for line in lines) if in_function else "\n".join(lines)
            head = f"from app.classes import A, B, C, f0, f1, f2\nfrom app import {other}\n"
            write(tmp_path / f"src/app/{module}.py", f"{head}{body}\n")

        expected = {
            key: next(iter(held)) if len(held) == 1 else ANY
            for key, held in reference(program, attributes, results).items()
        }
        index = ProjectIndex.build([tmp_path / "src"], root=tmp_path)
        collected = {info.name: collect(info) for info in index.iter_modules()}
        questions = [(module, name) for module in modules for name in NAMES]
        definitions: dict[tuple[str, str], str | None] = {}
        for _ in range(ORDERS):
            rng.shuffle(questions)
            inference = Inference(collected, manifest)
            for module, name in questions:
                scopes = collected[f"app.{module}"]
                scope = scopes.functions[0].scope if in_function else scopes.scope
                definition = inference.lookup(name, scope)
                assert definitions.setdefault((module, name), definition) == definition, (seed, module, name, program)
                found = inference.type_of(libcst.Name(name), scope)
                wanted = expected[module, name]
                assert found == (None if wanted == ANY else f"app.classes.{wanted}"), (seed, module, name, program)
