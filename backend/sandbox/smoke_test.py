"""Exercise document tools and npm inside the read-only sandbox image."""

import io
import json
import subprocess
import tempfile
from pathlib import Path

import pdfplumber
import pypdfium2
from docx import Document
from openpyxl import Workbook, load_workbook
from PIL import Image
from pptx import Presentation
from pptx.util import Inches


def check_npm_archives(root: Path) -> None:
    source = root / "source"
    consumer = root / "consumer"
    (source / "bin").mkdir(parents=True)
    consumer.mkdir()
    (source / "package.json").write_text(
        json.dumps(
            {"name": "sandbox-smoke", "version": "1.0.0", "bin": {"sample-bin": "bin/hello.js"}}
        )
    )
    (source / "bin" / "hello.js").write_text("#!/usr/bin/env node\n")
    (source / "index.js").write_text('module.exports = "archive round trip";')

    npm = [
        "npm",
        "--offline",
        "--cache",
        str(root / "npm-cache"),
        "--ignore-scripts",
        "--no-audit",
        "--no-fund",
    ]

    def run_npm(*args: str) -> str:
        return subprocess.check_output([*npm, *args], cwd=consumer, text=True, timeout=45)

    archive = json.loads(run_npm("pack", "--json", str(source)))[0]
    files = {entry["path"]: entry for entry in archive["files"]}
    assert files["bin/hello.js"]["mode"] & 0o111 == 0o111
    run_npm("install", "./" + archive["filename"])
    run_npm("ci")
    subprocess.run(
        [
            "node",
            "-e",
            "require('node:assert/strict').equal(require('sandbox-smoke'), 'archive round trip')",
        ],
        cwd=consumer,
        check=True,
    )
    (source / "index.js").write_text('module.exports = "modified";')
    difference = run_npm("diff", "--diff", "./node_modules/sandbox-smoke", "--diff", str(source))
    assert '+module.exports = "modified";' in difference


def main() -> None:
    with tempfile.TemporaryDirectory(dir="/workspace") as temporary:
        root = Path(temporary)
        check_npm_archives(root)
        image = Image.new("RGB", (64, 48), "white")
        for kind in ("PNG", "JPEG", "TIFF"):
            stream = io.BytesIO()
            image.save(stream, format=kind)
            stream.seek(0)
            with Image.open(stream) as loaded:
                loaded.load()
                assert loaded.size == image.size

        pdf = root / "sample.pdf"
        image.save(pdf, format="PDF")
        with pdfplumber.open(pdf) as document:
            assert len(document.pages) == 1
        with pypdfium2.PdfDocument(pdf) as document:
            page = document[0]
            bitmap = page.render(scale=1)
            assert bitmap.to_pil().size == image.size
            bitmap.close()
            page.close()

        word = root / "sample.docx"
        document = Document()
        document.add_paragraph("sandbox smoke")
        document.save(word)
        assert Document(word).paragraphs[0].text == "sandbox smoke"

        excel = root / "sample.xlsx"
        workbook = Workbook()
        workbook.active["A1"] = "sandbox smoke"
        workbook.save(excel)
        loaded_workbook = load_workbook(excel, read_only=True)
        assert loaded_workbook.active["A1"].value == "sandbox smoke"
        loaded_workbook.close()

        slides = root / "sample.pptx"
        presentation = Presentation()
        slide = presentation.slides.add_slide(presentation.slide_layouts[6])
        slide.shapes.add_textbox(Inches(1), Inches(1), Inches(4), Inches(1)).text = "sandbox smoke"
        presentation.save(slides)
        assert Presentation(slides).slides[0].shapes[0].text == "sandbox smoke"

    for command in (["node", "--version"], ["npm", "--version"], ["npx", "--version"]):
        subprocess.run(command, check=True)
    print(
        "Sandbox smoke passed: images, PDF parsing/rendering, DOCX, XLSX, PPTX, Node/npm/npx, npm pack/install"
    )


if __name__ == "__main__":
    main()
