import os
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest


ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

# Prevent expensive index/model bootstrap during test startup.
os.environ.setdefault("SKIP_INDEX_BOOTSTRAP", "1")
os.environ.setdefault("DOCS_PATH", "./files")
os.environ.setdefault("PDF_PATH", "./files")
os.environ.setdefault("HOST_DOCS_PATH", "./files")
os.environ.setdefault("INDEX_PATH", "./temp/test-vectorstore")


@pytest.fixture
def write_pdf():
    """Write one physical PDF page per ASCII string, including empty pages."""
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    def write(path, *pages):
        writer = PdfWriter()
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                 NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})
        for text in pages:
            page = writer.add_blank_page(width=612, height=792)
            if not text:
                continue
            page[NameObject("/Resources")] = DictionaryObject({
                NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
            commands = " T* ".join(f"<{line.encode('ascii').hex()}> Tj" for line in text.splitlines())
            stream = DecodedStreamObject()
            stream.set_data(f"BT /F1 12 Tf 32 740 Td 20 TL {commands} ET".encode("ascii"))
            page.replace_contents(stream)
        writer.write(path)

    return write


@pytest.fixture
def policy_pdf(tmp_path, write_pdf):
    root = tmp_path / "pdf-corpus"
    (root / "contracts").mkdir(parents=True)
    name = "contracts/Archive policy.pdf"
    question = 'Where does the operator store backups according to "Archive policy"?'
    answer = "The fixture operator stores backups in the Maple vault."
    cover = "Archive policy\nVisitor information and office hours."
    policy = f"Recovery instructions\n{answer}\nVerify each copy on Friday."
    write_pdf(root / name, cover, "", policy)
    (root / "other.txt").write_text("The fixture operator stores backups in the Cedar vault.", encoding="utf-8")

    def check(reply, revision, count):
        assert reply["index_revision"] == revision and reply["answer"] == answer
        rows = reply["sources"]
        assert len(rows) == count and all(row["file"] == name for row in rows)
        # Text coordinates restart on each page. The blank page still counts.
        for row, expected in zip(rows, [(3, 1, 3, policy), (1, 1, 2, cover)]):
            assert row["synthetic"] is False
            assert (row["page"], row["line_start"], row["line_end"], row["excerpt"]) == expected
        if count == 3:
            header = rows[2]
            assert header["synthetic"] is True and "Archive policy.pdf" in header["excerpt"]
            assert all(header[field] is None for field in ("page", "line_start", "line_end"))

    return SimpleNamespace(root=root, name=name, question=question, answer=answer, check=check)
