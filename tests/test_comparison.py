"""Comparação de textos (QT-13), sem interface."""

import random
import time

from app.comparison import compare_texts


def side(result, column):
    return " ".join(words for row in result.rows for words, _ in row[column])


def differences(result):
    """{número: (texto da esquerda, texto da direita)}"""
    found = {}
    for row in result.rows:
        for column in (0, 1):
            for words, number in row[column]:
                if number is not None:
                    found.setdefault(number, ["", ""])[column] += f" {words}"
    return {number: tuple(text.strip() for text in pair) for number, pair in found.items()}


def test_case_and_punctuation_are_not_differences_but_accents_are():
    result = compare_texts("Olá, mundo! Está — tudo bem?", "olá mundo está tudo bem")
    assert result.differences == 0 and result.similarity == 1
    assert side(result, 0) == "Olá, mundo! Está — tudo bem?" and side(result, 1) == "olá mundo está tudo bem"
    assert differences(compare_texts("ele e ela", "ele é ela")) == {0: ("e", "é")}


def test_changed_missing_and_added_words_are_numbered_in_reading_order():
    result = compare_texts("a casa azul fica longe daqui sim", "a casa verde fica muito longe daqui")
    assert differences(result) == {0: ("azul", "verde"), 1: ("", "muito"), 2: ("sim", "")}
    assert result.same == 5 and result.words == (7, 7)


def test_rows_stay_aligned_after_a_long_cut():
    words = [f"palavra{n}" for n in range(3000)]
    result = compare_texts(" ".join(words), " ".join(words[:500] + words[1500:]))
    assert result.differences == 1 and result.same == 2000
    for left, right in result.rows:
        same = [[words for words, number in column if number is None] for column in (left, right)]
        assert same[0] == same[1]
        assert max(sum(len(words.split()) for words, _ in column) for column in (left, right)) <= 180


def test_empty_identical_and_unrelated_texts():
    assert compare_texts("", "").rows == [] and compare_texts("", "").similarity == 1
    alone = compare_texts("um dois", "")
    assert alone.differences == 1 and alone.similarity == 0 and side(alone, 0) == "um dois"
    assert compare_texts("um dois três", "four five six").same == 0


def test_a_long_podcast_is_compared_quickly_and_no_word_is_lost():
    pick = random.Random(1)
    words = [f"p{int(pick.paretovariate(0.7)) % 2500}" for _ in range(35000)]  # poucas palavras muito repetidas
    left = " ".join(words)
    right = " ".join("trocada" if n % 11 == 0 else word for n, word in enumerate(words) if n % 17)
    started = time.monotonic()
    result = compare_texts(left, right)
    assert time.monotonic() - started < 10
    assert side(result, 0) == left and side(result, 1) == right
    assert result.similarity > 0.8
