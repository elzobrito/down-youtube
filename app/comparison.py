"""Compara duas versões do texto da mesma mídia, palavra por palavra. Só lê; não importa interface."""

import re
import unicodedata
from bisect import bisect_left
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any, Dict, List, Optional, Tuple

from app import library

ROW_WORDS = 45  # tamanho procurado de cada trecho, em palavras
ANCHOR = 3  # palavras seguidas que prendem um texto ao outro
GAP = 1500  # acima disto, um intervalo sem âncora não é comparado por dentro

# (texto, número da diferença ou None)
Piece = Tuple[str, Optional[int]]


@dataclass(frozen=True)
class Comparison:
    rows: List[Tuple[List[Piece], List[Piece]]]
    differences: int
    same: int  # palavras iguais
    words: Tuple[int, int]

    @property
    def similarity(self) -> float:
        """Parte das palavras dos dois textos que é igual, de 0 a 1."""
        total = sum(self.words)
        return 2 * self.same / total if total else 1.0


def _key(word: str) -> str:
    """Maiúsculas e pontuação não contam: a legenda automática costuma vir sem elas. Acento conta."""
    word = unicodedata.normalize("NFC", word).casefold()
    return "".join(char for char in word if char.isalnum())


def _words(text: str) -> Tuple[List[str], List[str]]:
    """Palavras como escritas e como comparadas. Um sinal solto acompanha a palavra anterior."""
    shown: List[str] = []
    keys: List[str] = []
    for word in re.findall(r"\S+", text or ""):
        key = _key(word)
        if key or not shown:
            shown.append(word)
            keys.append(key)
        else:
            shown[-1] += f" {word}"
    return shown, keys


def _anchors(a: List[str], b: List[str]) -> List[Tuple[int, int]]:
    """Sequências que aparecem uma única vez em cada texto, na mesma ordem nos dois."""
    def unique(words):
        seen: Dict[Tuple[str, ...], int] = {}
        for i in range(len(words) - ANCHOR + 1):
            gram = tuple(words[i:i + ANCHOR])
            seen[gram] = -1 if gram in seen else i
        return seen

    right = unique(b)
    pairs = [(i, right[gram]) for gram, i in unique(a).items() if i >= 0 and right.get(gram, -1) >= 0]
    pairs.sort()
    # Maior subsequência crescente: descarta o que casou fora de ordem.
    tails: List[int] = []
    last: List[int] = []
    before = [-1] * len(pairs)
    for n, (_, j) in enumerate(pairs):
        at = bisect_left(tails, j)
        before[n] = last[at - 1] if at else -1
        tails[at:at + 1] = [j]
        last[at:at + 1] = [n]
    chain = []
    n = last[-1] if last else -1
    while n >= 0:
        chain.append(pairs[n])
        n = before[n]
    return chain[::-1]


def _matches(a: List[str], b: List[str]) -> List[Tuple[int, int]]:
    """Pares de palavras iguais. Entre âncoras os trechos são curtos, e a comparação fina é rápida."""
    found: List[Tuple[int, int]] = []

    def between(i, end_a, j, end_b):
        if i < end_a and j < end_b and max(end_a - i, end_b - j) <= GAP:
            for block in SequenceMatcher(None, a[i:end_a], b[j:end_b], autojunk=False).get_matching_blocks():
                found.extend((i + block.a + k, j + block.b + k) for k in range(block.size))

    i = j = 0
    for x, y in _anchors(a, b):
        for k in range(ANCHOR):
            if x + k >= i and y + k >= j:
                between(i, x + k, j, y + k)
                found.append((x + k, y + k))
                i, j = x + k + 1, y + k + 1
    between(i, len(a), j, len(b))
    return found


def compare_texts(left: str, right: str) -> Comparison:
    """Divide os dois textos em trechos alinhados e numera as diferenças, na ordem da leitura."""
    (shown_a, a), (shown_b, b) = _words(left), _words(right)
    rows: List[Tuple[List[Piece], List[Piece]]] = []
    row: Tuple[List[Piece], List[Piece]] = ([], [])
    size = differences = same = 0
    run: List[Tuple[int, int]] = []

    def close():
        nonlocal row, size
        if row[0] or row[1]:
            rows.append(row)
        row, size = ([], []), 0

    def flush():
        """Escreve as palavras iguais juntadas até aqui, abrindo trecho novo onde couber."""
        nonlocal size
        start = 0
        for n, (i, _) in enumerate(run):
            size += 1
            sentence = shown_a[i][-1:] in ".?!…" or shown_b[run[n][1]][-1:] in ".?!…"
            if size >= ROW_WORDS and (sentence or size >= 2 * ROW_WORDS):
                write(run[start:n + 1])
                close()
                start = n + 1
        write(run[start:])
        run.clear()

    def write(pairs):
        if pairs:
            row[0].append((" ".join(shown_a[i] for i, _ in pairs), None))
            row[1].append((" ".join(shown_b[j] for _, j in pairs), None))

    def differ(i, end_a, j, end_b):
        nonlocal differences, size
        flush()
        # Uma diferença enorme também é dividida, para não virar um bloco só.
        while i < end_a or j < end_b:
            to_a, to_b = min(end_a, i + 2 * ROW_WORDS), min(end_b, j + 2 * ROW_WORDS)
            if i < to_a:
                row[0].append((" ".join(shown_a[i:to_a]), differences))
            if j < to_b:
                row[1].append((" ".join(shown_b[j:to_b]), differences))
            size += max(to_a - i, to_b - j)
            i, j = to_a, to_b
            if size >= 2 * ROW_WORDS:
                close()
        differences += 1

    at_a = at_b = 0
    for i, j in [*_matches(a, b), (len(a), len(b))]:
        if i > at_a or j > at_b:
            differ(at_a, i, at_b, j)
        if i < len(a) and j < len(b):
            run.append((i, j))
            same += 1
        at_a, at_b = i + 1, j + 1
    flush()
    close()
    return Comparison(rows, differences, same, (len(a), len(b)))


def open_comparison(transcription_id: int, other_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """Duas versões do grupo, a ativa primeiro, e a comparação dos textos originais.

    Sem `other_id`, a transcrição é comparada com a ativa ou, se for ela, com a seguinte do grupo.

    None quando a transcrição não existe mais ou ficou sem outra versão.
    """
    detail = library.get_transcription_detail(int(transcription_id))
    group = detail and detail.get("comparison_group")
    versions = library.list_video_versions(comparison_group=group) if group else []
    wanted = {int(transcription_id), int(other_id)} if other_id is not None else set()
    if not wanted and not detail["is_effective"]:
        wanted = {int(transcription_id), versions[0]["id"]}
    pair = [version for version in versions if version["id"] in wanted] if wanted else versions[:2]
    if len(pair) != 2:
        return None
    texts = []
    for version in pair:
        full = library.get_transcription_detail(version["id"])
        if not full:
            return None
        texts.append(library.select_transcription_view(full, "Original")[0])
    return {"title": detail.get("video_title"), "versions": pair, "comparison": compare_texts(*texts)}
