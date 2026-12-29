"""What scripts/vendor_ossie.py copies of apache/ossie, on a checkout made up here."""

import importlib.util
from pathlib import Path

import pytest

PATH = Path(__file__).resolve().parent.parent / "scripts" / "vendor_ossie.py"
spec = importlib.util.spec_from_file_location("vendor_ossie", PATH)
vendor_ossie = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vendor_ossie)


@pytest.fixture
def checkout(tmp_path):
    package = tmp_path / vendor_ossie.PACKAGE
    (package / "ontology").mkdir(parents=True)
    (package / "ontology" / "__init__.py").write_text("import ply\n")
    (package / "__init__.py").write_text("from ossie.models import A\n")
    (package / "models.py").write_text('"""Read apart\nfrom ontology files."""\nA = 1\n')
    for name in ("LICENSE", "NOTICE"):
        (tmp_path / name).write_text(name)
    return tmp_path


def test_the_ontology_stays_upstream(checkout):
    files = vendor_ossie.copy(checkout)
    assert sorted(files) == ["LICENSE", "NOTICE", "__init__.py", "models.py"]
    assert files["__init__.py"] == "from .models import A\n"


def test_another_folder_stops_the_copy(checkout):
    (checkout / vendor_ossie.PACKAGE / "metrics").mkdir()
    with pytest.raises(SystemExit, match=r"has \['metrics'\], not modules"):
        vendor_ossie.copy(checkout)


@pytest.mark.parametrize(
    "line",
    [
        "from ossie.ontology import B",
        "from ossie.ontology.model import B",
        "from ossie import ontology",
        "from .ontology import B",
        "from . import ontology",
        "if True:\n    from ossie.ontology import B",
        "from ossie import (\n    models,\n    ontology,\n)",
        "import ossie.ontology",
    ],
)
def test_a_module_that_imports_the_ontology_stops_the_copy(checkout, line):
    (checkout / vendor_ossie.PACKAGE / "models.py").write_text(f"{line}\n")
    with pytest.raises(SystemExit, match=r"models.py imports \['ontology'\]"):
        vendor_ossie.copy(checkout)
