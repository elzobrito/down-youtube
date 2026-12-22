"""PDF: todo o texto chega ao arquivo e cabe na página."""

import re
import shutil
import subprocess

import pytest

pytest.importorskip("reportlab")
pytestmark = pytest.mark.skipif(not shutil.which("pdftotext"), reason="pdftotext não instalado")

PAGE, MARGIN = 612, 50  # carta, em pontos


def pdf(tmp_path, text, title="Título"):
    from core.exporter import Exporter
    target = tmp_path / "a.pdf"
    Exporter.to_pdf(text, str(target), title)

    def read(*options):
        return subprocess.run(["pdftotext", *options, str(target), "-"], check=True, capture_output=True).stdout.decode()

    edges = [float(x) for x in re.findall(r'<word [^>]*xMax="([\d.]+)"', read("-bbox"))]
    assert edges and max(edges) <= PAGE - MARGIN + 1
    return read("-layout")


def test_long_paragraph_keeps_every_word_across_pages(tmp_path):
    words = [f"ação{n}" for n in range(3000)]
    text = pdf(tmp_path, " ".join(words))
    assert text.split() == ["Título", *words] and text.count("\f") > 1


def test_wide_text_long_link_and_long_title_fit_the_page(tmp_path):
    wide, link = "W" * 95, "https://example.org/" + "caminho/" * 40
    title = "Aula de história do Brasil " * 8
    text = pdf(tmp_path, f"{wide}\n{link}\nfim", title)
    assert "".join(text.split()) == "".join(f"{title}{wide}{link}fim".split())


def test_short_lines_blank_lines_and_indentation_stay_as_they_were(tmp_path):
    text = pdf(tmp_path, "um\r\n\n    recuado\n- dois  espaços\n")
    lines = [line.rstrip() for line in text.strip("\f\n").split("\n")]
    filled = [line for line in lines if line]
    assert [line.strip() for line in filled[:3]] == ["Título", "um", "recuado"]
    indent = [len(line) - len(line.lstrip()) for line in filled]
    assert indent[2] > indent[1] == indent[3] and "■" not in text


@pytest.mark.parametrize("text", ("", None))
def test_empty_text_still_makes_a_readable_file(tmp_path, text):
    assert pdf(tmp_path, text).split() == ["Título"]
