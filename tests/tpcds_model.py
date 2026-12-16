"""The TPC-DS example of apache/ossie, as the tests read it.

``tests/fixtures/tpcds.yaml`` is an exact copy of Ossie's example (a canary checks it), and its
sources have three parts, ``tpcds.public.store_sales``: database, schema, table. ClickHouse has
no schema level, so a source of three parts is refused (docs/model-authoring.md, "Sources").
The tests that read the model or run it take ``TWO_PART``: the same document with the schema
dropped from each source, written once per run to a directory of its own.
"""

from __future__ import annotations

import atexit
import re
import shutil
import tempfile
from pathlib import Path

EXACT = Path(__file__).parent / "fixtures" / "tpcds.yaml"


def two_part(text: str) -> str:
    """``text`` with ``database.schema.table`` sources read as ``database.table``."""
    out, n = re.subn(
        r"^(\s*source: [A-Za-z_]+)\.[A-Za-z_]+(\.[A-Za-z_]+)$", r"\1\2", text, flags=re.M
    )
    assert n, "no three-part source found: the example changed"
    return out


def _write() -> Path:
    folder = Path(tempfile.mkdtemp(prefix="ossie-tpcds-"))
    atexit.register(shutil.rmtree, folder, ignore_errors=True)
    path = folder / "tpcds.yaml"
    path.write_text(two_part(EXACT.read_text()))
    return path


TWO_PART = _write()
