# /// script
# requires-python = ">=3.14"
# dependencies = [
#     "cairosvg==2.9.1", "fonttools[woff]==4.69.1", "numpy==2.5.5",
#     "pillow==13.0.0", "uharfbuzz==0.57.0",
# ]
# ///
"""Render the pymetadata mark with the family artwork tools.

Run `uv run scripts/brand.py /path/to/brand` from the repository. The argument
is the trusted source workspace shared with sbmlsim. Its exporter rebuilds its
entire export tree, so only run it against an isolated copy.
"""

import argparse
import importlib
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Protocol

DOCS = Path(__file__).resolve().parents[1] / "docs"


class Field(Protocol):
    """The field of the family artwork tools, which collects rectangles."""

    def r(self, x: float, y: float, w: float, h: float, role: str) -> None:
        """Place a rectangle of one role on the field."""


def records(field: Field) -> None:
    """Draw four annotated entries as a key cell with its values."""
    # Every row is one entry: the object as a 3 x 3 cell and its annotations
    # as voxels beside it.
    for row, values in enumerate((4, 5, 2, 3)):
        field.r(0, 4 * row, 3, 3, "v0")
        for value in range(values):
            field.r(5 + 2 * value, 4 * row + 1, 1, 1, "v2" if row == 1 else "v1")


def render(source: Path, work: Path) -> None:
    """Register one mark in a temporary copy of the family exporter."""
    (work / "src").mkdir()
    for name in ("family.py", "export.py"):
        shutil.copyfile(source / "src" / name, work / "src" / name)
    # The exporter expects the variable TrueType font at a fixed path.
    (work / "fonts").mkdir()
    # FontTools is supplied by the script environment, outside the project lock.
    ttlib = importlib.import_module("fontTools.ttLib")
    with ttlib.TTFont(
        DOCS / "stylesheets/fonts/jetbrains-mono-latin-wght-normal.woff2"
    ) as font:
        font.flavor = None
        font.save(work / "fonts/JetBrainsMono.ttf")
    sys.path.insert(0, str(work / "src"))
    export: Any = importlib.import_module("export")
    family = importlib.import_module("family")

    def mark(origin: float) -> list[tuple[str, str]]:
        field = family.F(origin)
        records(field)
        return field.parts

    name = "pymetadata"
    family.MARKS[name] = mark
    export.EXPORT = work / "export"
    export.PRODUCTS = {name: (name, name, None, name, name, "browser")}
    export.export()
    assets = work / "export" / name
    (assets / "LICENSE-NOTE.md").rename(assets / "LICENSE-NOTE.txt")
    (assets / "site.webmanifest").unlink()
    shutil.copytree(assets, DOCS / "images/brand", dirs_exist_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "source", type=Path, help="Workspace containing src/family.py and src/export.py"
    )
    with tempfile.TemporaryDirectory() as temp:
        render(parser.parse_args().source, Path(temp))
