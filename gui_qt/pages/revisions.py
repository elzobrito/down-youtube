"""Revisão por IA de uma transcrição, aberta pelo Leitor: aprimorar, comparar e escolher o que aplicar."""

from threading import Event

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import (
    QApplication, QHBoxLayout, QPlainTextEdit, QProgressBar, QSplitter, QTextEdit, QVBoxLayout, QWidget,
)

from app import revisions
from gui_qt.models.library import number
from gui_qt.models.rows import Row, RowsModel
from gui_qt.pages.history import local_moment
from gui_qt.widgets.controls import Choice, plain_label, push_button
from gui_qt.widgets.page import CardPage
from gui_qt.widgets.rows_view import RowsView

STATES = {"draft": "Rascunho", "approved": "Aprovada", "rejected": "Rejeitada"}
KINDS = {"validated_correction": "Correção", "lexical_suggestion": "Troca de palavra", "outtake": "Remover trecho"}
WELCOME = ("Esta transcrição ainda não tem revisão.\n\nA IA roda no seu computador, pelo Ollama. Ela propõe correções "
           "de pontuação, termos e trechos a remover, e você escolhe o que aplicar. O original nunca muda.")


def amount(n, one, many):
    return f"{number(n)} {one if n == 1 else many}"


def revision_name(revision):
    return f"nº {revision['revision_number']} · {STATES.get(revision['status'], revision['status'])}" + (
        " · em uso" if revision["is_active"] else "")


def describe(proposal, applied, editable):
    """Linha de uma proposta. O perigo e a falta de comprovação aparecem escritos, não só na cor."""
    kind = proposal.get("kind") or ""
    original = " ".join((proposal.get("original") or "").split())
    proposed = " ".join((proposal.get("proposed") or "").split())
    if kind == "outtake":
        title, detail = f"Remover: {original}", proposal.get("reason") or ""
    else:
        title, detail = proposed, f"Antes: {original}"
    if proposal.get("dangerous"):
        level, detail = "error", f"Comando perigoso, só exibido. {detail}"
    elif not proposal.get("validated"):
        level = "held"
        if kind != "outtake":
            detail = f"Confira. {detail}"
    else:
        level = "success" if applied else "info"
    state = ("✓ Aplicar" if editable else "✓ Aplicada") if applied else "Não aplicar" if editable else "Não aplicada"
    return Row(proposal["id"], title, detail, state, level, KINDS.get(kind, kind), data=proposal)


class Revisions(QWidget):
    ask = CardPage.ask
    say = CardPage.say

    def __init__(self, page):
        super().__init__(page)
        self.page = page
        self.window_ = page.window_
        self.bridge = page.bridge
        self.tid = self.data = self.revision = self.result = None
        self.busy = self._deciding = False
        self.running = None  # (transcrição, cancelamento) do aprimoramento em andamento
        self._chosen = {}  # seleção ainda não aprovada, por revisão
        self._wanted = None
        self._changed = self._refocus = False
        self._marks = ("#ffe58a", "#142931")
        self._build()

    # Montagem

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        head = QHBoxLayout()
        head.setSpacing(7)
        self.back = push_button("Voltar", self.leave, "Voltar ao texto")
        self.title = plain_label(name="reviewTitle")
        self.improve = push_button("Aprimorar com IA", self.ask_improve)
        self.improve.setObjectName("primary")
        head.addWidget(self.back)
        head.addWidget(self.title, 1)
        head.addWidget(self.improve)
        layout.addLayout(head)

        self.work = QWidget()
        row = QHBoxLayout(self.work)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(10)
        self.status = plain_label()
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setFixedSize(180, 8)
        self.bar.setAccessibleName("Progresso do aprimoramento")
        self.stop = push_button("Cancelar", self.cancel, "Cancelar o aprimoramento. Nada é salvo")
        row.addWidget(self.status, 1)
        row.addWidget(self.bar)
        row.addWidget(self.stop)
        self.work.hide()
        layout.addWidget(self.work)
        self.notice = plain_label(name="reviewNotice", wrap=True)
        self.notice.hide()
        layout.addWidget(self.notice)

        self.empty = plain_label(name="empty", wrap=True)
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.empty, 1)

        self.body = QWidget()
        body = QVBoxLayout(self.body)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(8)
        line = QHBoxLayout()
        line.setSpacing(10)
        self.history = Choice()
        self.history.setMinimumHeight(36)
        self.history.setSizeAdjustPolicy(Choice.SizeAdjustPolicy.AdjustToContents)
        self.history.setAccessibleName("Revisões desta transcrição")
        self.history.setToolTip("Todas as revisões, da mais nova para a mais antiga")
        self.history.activated.connect(self._choose)
        self.facts = plain_label(name="totals")
        self.view = Choice()
        self.view.addItems(("Transcrição", "Estudo"))
        self.view.setMinimumHeight(36)
        self.view.setAccessibleName("Texto da proposta")
        self.view.setToolTip("Transcrição corrigida ou texto de estudo, com títulos")
        self.view.currentIndexChanged.connect(self._show_texts)
        line.addWidget(self.history)
        line.addWidget(self.facts, 1)
        line.addWidget(plain_label("Proposta:"))
        line.itemAt(2).widget().setSizePolicy(self.view.sizePolicy())
        line.addWidget(self.view)
        body.addLayout(line)

        split = QSplitter(Qt.Orientation.Vertical)
        split.setChildrenCollapsible(False)
        split.setHandleWidth(10)
        texts = QWidget()
        pair = QHBoxLayout(texts)
        pair.setContentsMargins(0, 0, 0, 0)
        pair.setSpacing(10)
        self.original, self.proposed = self._text("Original"), self._text("Como fica")
        for name, text in (("Original", self.original), ("Como fica", self.proposed)):
            column = QVBoxLayout()
            column.setSpacing(4)
            column.addWidget(plain_label(name, "totals"))
            column.addWidget(text, 1)
            pair.addLayout(column, 1)
        split.addWidget(texts)
        self.model = RowsModel(self)
        self.list = RowsView(self, "Mudanças propostas. Espaço ou duplo clique marca e desmarca.", many=True, shown=2)
        self.list.setModel(self.model)
        self.list.changed.connect(self._selected)
        self.list.menu.connect(self._menu)
        self.list.doubleClicked.connect(lambda index: self.toggle([index.data(Qt.ItemDataRole.UserRole).id]))
        self.list.shortcut("Space", self.toggle)
        split.addWidget(self.list)
        split.setStretchFactor(0, 3)
        split.setStretchFactor(1, 2)
        body.addWidget(split, 1)
        self.plain = plain_label("Nenhuma mudança proposta para as palavras. O Estudo organiza o texto em títulos.", "totals", True)
        body.addWidget(self.plain)

        foot = QHBoxLayout()
        foot.setSpacing(7)
        self.summary = plain_label(name="totals")
        self.mark = push_button("Aplicar", self.toggle, "Marcar ou desmarcar as mudanças selecionadas (Espaço). Ctrl+A seleciona todas")
        self.restore = push_button("Voltar ao original", self.ask_original, "Deixar de usar a revisão aprovada")
        self.refuse = push_button("Rejeitar", self.ask_reject, "Guardar no histórico como rejeitada")
        self.refuse.setObjectName("remove")
        self.accept = push_button("Aprovar", self.ask_approve, "Usar este texto com as mudanças marcadas")
        self.accept.setObjectName("primary")
        foot.addWidget(self.summary, 1)
        for button in (self.mark, self.restore, self.refuse, self.accept):
            foot.addWidget(button)
        body.addLayout(foot)
        layout.addWidget(self.body, 1)
        self.body.hide()

    def _text(self, name):
        text = QPlainTextEdit(readOnly=True)
        text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse
                                     | Qt.TextInteractionFlag.TextSelectableByKeyboard)
        text.setAccessibleName(name)
        text.document().setDocumentMargin(8)
        text.setMinimumHeight(90)
        return text

    def restyle(self, dark):
        accent, ink, line, muted, danger, text, panel = (
            ("#64e7c5", "#0c2722", "#40585b", "#b5cbcf", "#ffacaa", "#f4fbfc", "#16272b") if dark else
            ("#006a55", "#ffffff", "#cfdfdc", "#465e64", "#a32729", "#142931", "#ffffff"))
        self._marks = ("#5a4a12", "#ffffff") if dark else ("#ffe58a", "#142931")
        self.list.delegate.dark = dark
        self.setStyleSheet(f"""
            #reviewTitle {{ font-size: 17px; font-weight: bold; }}
            #reviewNotice {{ font-size: 14px; font-weight: bold; }}
            #reviewNotice[level="success"] {{ color: {accent}; }}
            #reviewNotice[level="error"] {{ color: {danger}; }}
            QPushButton#primary {{ background: {accent}; color: {ink}; border: 2px solid {accent}; font-weight: bold; }}
            QPushButton#primary:hover {{ background: {text}; border-color: {text}; color: {panel}; }}
            QPushButton#primary:focus {{ border-color: {text}; }}
            QPushButton#primary:disabled {{ background: {line}; border-color: {line}; color: {muted}; }}
            QProgressBar {{ background: {line}; border: none; border-radius: 4px; }}
            QProgressBar::chunk {{ background: {accent}; border-radius: 4px; }}
            #rows {{ background: transparent; border: 2px solid transparent; }}
        """)
        self.list.viewport().update()
        self._selected()

    # Leitura

    def _call(self, service, done, failed=None, key=None):
        request = self.bridge.submit(self, service, key=key)
        request.result.connect(done)
        request.error.connect(failed or self._failed)
        return request

    def _failed(self, exc):
        self._deciding = False
        self.set_busy(False)
        self.say(str(exc), "error")

    def open(self, tid):
        self.tid, self.data, self.revision, self.result = tid, None, None, None
        self._wanted, self._changed = None, False
        self.say("")
        self.title.setText("Carregando…")
        self.empty.setText("")
        self.empty.show()
        self.body.hide()
        self.load()

    def leave(self):
        self.page.show_reader(self._changed)

    def load(self, wanted=None):
        self._wanted = wanted or self._wanted
        tid = self.tid
        self.set_busy(True)
        self._call(lambda *_: revisions.overview(tid), self._loaded, key="load")

    def _loaded(self, data):
        self.set_busy(False)
        if data is None:
            self.page.changed()
            return
        self.data = data
        items = data["revisions"]
        self.title.setText(data["title"] or "Sem título")
        self.title.setToolTip(self.title.text())
        self.improve.setToolTip(f"Criar um rascunho com o modelo {data['model']}. Troque o modelo em Configurações")
        self.empty.setText("" if items else WELCOME)
        self.empty.setVisible(not items)
        self.body.setVisible(bool(items))
        self.history.clear()
        for item in items:
            self.history.addItem(f"{revision_name(item)} · {local_moment(item['created_at'])}", item["id"])
        # A pedida; senão o rascunho a decidir, a que está em uso ou a mais nova.
        order = [*(i for i in items if i["id"] == self._wanted), *(i for i in items if i["status"] == "draft"),
                 *(i for i in items if i["is_active"]), *items]
        self._wanted = None
        if order:
            self._open_revision(order[0])
        self.set_busy(False)
        if self._refocus and self.isVisible():
            self.history.setFocus()  # os botões da decisão sumiram
        self._refocus = False

    def _choose(self, _):
        self._open_revision(next(i for i in self.data["revisions"] if i["id"] == self.history.currentData()))

    def _open_revision(self, revision):
        self.revision, self.result = revision, None
        self.history.setCurrentIndex(self.history.findData(revision["id"]))
        usage = revision["usage"] or {}
        elapsed, missed = usage.get("elapsed_seconds"), usage.get("failed_chunks")
        self.facts.setText(" · ".join(part for part in (
            revision["model"], amount(revision["chunk_count"], "trecho", "trechos"),
            f"{elapsed:.0f} s" if isinstance(elapsed, (int, float)) else "",
            f"{number(missed)} sem resposta do modelo" if missed else "") if part))
        self.facts.setToolTip("Os trechos sem resposta ficaram como o original." if missed else self.facts.text())
        if not self.editable or revision["id"] not in self._chosen:
            self._chosen[revision["id"]] = set(revisions.selected_proposals(revision))
        self.original.setPlainText(self.data["original"])
        self.proposed.clear()
        self._show_rows()
        self.list.scrollToTop()
        any_proposal = bool(self.model.rows)
        self.list.setVisible(any_proposal)
        self.plain.setVisible(not any_proposal)
        self._recompile()

    @property
    def editable(self):
        return bool(self.revision) and self.revision["status"] == "draft"

    def _show_rows(self):
        chosen = self._chosen[self.revision["id"]]
        self.list.show_rows([describe(item, item["id"] in chosen, self.editable)
                             for item in revisions.proposals(self.revision)])

    def _recompile(self):
        """Refaz o texto com a seleção atual. Aprovar espera o texto mostrado ser este."""
        revision, chosen, original = self.revision, frozenset(self._chosen[self.revision["id"]]), self.data["original"]
        self.result = None

        def compiled(result):
            if self.revision is not revision:  # já é outra transcrição ou revisão
                return
            self.result = result
            self._show_texts()
            self._enable()

        self._call(lambda *_: revisions.preview(revision, chosen, original), compiled, key="preview")
        self._enable()

    def _show_texts(self, *_):
        if self.result is None:
            return
        bar = self.proposed.verticalScrollBar()
        place = bar.value()
        study = self.view.currentIndex() == 1
        self.proposed.setPlainText(self.result["study_markdown" if study else "improved_text"])
        bar.setValue(place)
        applied, removed = len(self._chosen[self.revision["id"]]), len(self.result["outtakes"])
        parts = [f"{amount(applied, 'mudança', 'mudanças')} de {number(len(self.model.rows))}"]
        if removed:
            parts.append(amount(removed, "trecho removido", "trechos removidos"))
        if self.result["dangerous"]:
            parts.append(amount(self.result["dangerous"], "comando perigoso", "comandos perigosos"))
        self.summary.setText(" · ".join(parts))
        self._selected()

    # Seleção

    def _selected(self):
        """Mostra nos dois textos o trecho da mudança selecionada."""
        self._enable()
        row = self.list.currentIndex().data(Qt.ItemDataRole.UserRole) if self.list.currentIndex().isValid() else None
        picked = row is not None and row in self.list.selected()
        for text, key in ((self.original, "original_places"), (self.proposed, "improved_places")):
            place = self.result[key].get(row.data["segment_id"]) if picked and self.result else None
            if text is self.proposed and self.view.currentIndex() == 1:
                place = None
            if place is None:
                text.setExtraSelections([])
                continue
            start, length = place
            source = self.data["original"] if text is self.original else self.result["improved_text"]
            # O Qt conta em UTF-16: um emoji vale duas posições.
            first = len(source[:start].encode("utf-16-le")) // 2
            size = len(source[start:start + length].encode("utf-16-le")) // 2
            mark = QTextEdit.ExtraSelection()
            mark.cursor = QTextCursor(text.document())
            mark.cursor.setPosition(first)
            text.setTextCursor(mark.cursor)
            text.centerCursor()
            mark.cursor.setPosition(first + size, QTextCursor.MoveMode.KeepAnchor)
            mark.format = QTextCharFormat()
            mark.format.setBackground(QColor(self._marks[0]))
            mark.format.setForeground(QColor(self._marks[1]))
            text.setExtraSelections([mark])

    def _menu(self, menu):
        menu.addAction(self.mark.text(), self.toggle).setEnabled(self.mark.isEnabled())

    def toggle(self, ids=None):
        """Várias de uma vez: se alguma está fora, todas entram; senão, todas saem."""
        if not self.editable or self.busy:
            return
        ids = set(ids or [row.id for row in self.list.selected()])
        chosen = self._chosen[self.revision["id"]]
        if ids:
            self._chosen[self.revision["id"]] = chosen | ids if ids - chosen else chosen - ids
            self._show_rows()
            self._recompile()

    def set_busy(self, busy):
        self.busy = busy
        self._enable()

    def _enable(self):
        if not hasattr(self, "accept"):
            return
        ready = self.revision is not None and not self.busy
        picked = {row.id for row in self.list.selected()}
        applied = picked and not picked - self._chosen.get(self.revision["id"], set()) if self.revision else False
        self.mark.setVisible(self.editable and bool(self.model.rows))
        self.mark.setText("Não aplicar" if applied else "Aplicar")
        self.mark.setAccessibleName(self.mark.text())
        self.mark.setEnabled(ready and bool(picked))
        for button in (self.refuse, self.accept):
            button.setVisible(self.editable)
        self.refuse.setEnabled(ready)
        self.accept.setEnabled(ready and self.result is not None)
        self.restore.setVisible(bool(self.data) and any(item["is_active"] for item in self.data["revisions"]))
        self.restore.setEnabled(ready)
        self.history.setEnabled(ready)
        self.back.setEnabled(not self._deciding)
        self.improve.setEnabled(self.data is not None and not self.busy and self.running is None)

    # Aprimorar

    def ask_improve(self):
        draft = next((item for item in self.data["revisions"] if item["status"] == "draft"), None)
        if draft is None:
            self._improve()
        else:
            self._offer(draft, lambda: self._open_revision(draft))

    def _offer(self, draft, show):
        self.ask("Já existe um rascunho", f"O rascunho nº {draft['revision_number']} ainda espera a sua decisão.",
                 [("Abrir o rascunho", show), ("Criar outro", lambda: self._improve(another=True))])

    def _improve(self, another=False):
        if self.running or self.data is None:
            return
        tid, title, cancelled = self.data["id"], self.data["title"] or "Sem título", Event()

        def finished():
            self.running = None
            focused = self.work.isAncestorOf(QApplication.focusWidget() or self)
            self.work.hide()
            self._enable()
            if focused:
                self.improve.setFocus()
                self._refocus = True  # se for reler a lista, este botão também para

        def done(revision):
            finished()
            name = f"Rascunho nº {revision['revision_number']} pronto"
            if self.isVisible() and self.tid == tid:
                self.load(revision["id"])
                self.say(f"{name}. Confira as mudanças e aprove ou rejeite.", "success")
            else:
                self.page.flash(f"{name}: {title[:80]}")
                if self.tid == tid:
                    self.load(revision["id"])

        def failed(exc):
            finished()
            if isinstance(exc, revisions.DraftExistsError) and self.tid == tid and self.isVisible():
                # Criado em outra janela depois que esta leu a lista.
                self._offer(exc.revision, lambda: self.load(exc.revision["id"]))
                return
            stopped = isinstance(exc, revisions.TranscriptImprovementCancelled)
            text = "Aprimoramento cancelado. Nada foi salvo." if stopped else str(exc)
            if self.tid == tid:
                self.say(text, "info" if stopped else "error")
            if self.tid != tid or not self.isVisible():
                self.page.flash(text if stopped else f"O aprimoramento falhou: {title[:80]}")

        def advanced(payload):
            if not cancelled.is_set():
                self.bar.setRange(0, 100)
                self.bar.setValue(payload["percent"])
                self.status.setText(f"Aprimorando: trecho {payload['chunk']} de {payload['chunks']} · {title}")

        self.say("")
        self._refocus = False
        request = self._call(lambda stop, publish: revisions.improve(
            tid, another=another, stopped=lambda: stop.is_set() or cancelled.is_set(), progress=publish), done, failed)
        request.progress.connect(advanced)
        self.running = tid, cancelled
        self.bar.setRange(0, 0)
        self.status.setText(f"Aprimorando: preparando · {title}")
        self.work.show()
        self.stop.setFocus()
        self._enable()

    def cancel(self):
        if self.running:
            self.running[1].set()
            self.status.setText("Cancelando…")

    # Decidir

    def _decide(self, service, text):
        def done(_):
            self._deciding = False
            self._changed = True
            self.say(text, "success")
            self.load(self.revision["id"])

        def failed(exc):
            self._failed(exc)
            self.load(self.revision["id"])  # outra janela pode ter decidido antes

        self._deciding = self._refocus = True
        self.set_busy(True)
        self._call(service, done, failed)

    def ask_approve(self):
        if self.result is None or self.busy:
            return
        rid, chosen, risky = self.revision["id"], frozenset(self._chosen[self.revision["id"]]), self.result["dangerous"]

        def approve():
            self._decide(lambda *_: revisions.approve(rid, chosen, allow_dangerous=bool(risky)),
                         "Revisão aprovada. A Biblioteca, a busca e o chat passam a usar este texto.")

        if risky:
            self.ask("Comando perigoso no texto", "As mudanças marcadas têm "
                     f"{amount(risky, 'comando perigoso', 'comandos perigosos')}. O aplicativo só mostra o texto e "
                     "nunca o executa, mas quem copiar pode executar.", [("Aprovar assim mesmo", approve)])
        else:
            approve()

    def ask_reject(self):
        rid = self.revision["id"]
        self.ask("Rejeitar o rascunho?", "Ele fica no histórico como rejeitado e não pode mais ser aprovado. O texto em "
                 "uso não muda.", [("Rejeitar", lambda: self._decide(
                     lambda *_: revisions.reject(rid), "Rascunho rejeitado. O texto em uso não mudou."))])

    def ask_original(self):
        tid = self.tid
        self.ask("Voltar ao original?", "A busca, o chat e a memória voltam a usar o texto original. A revisão continua "
                 "no histórico, mas para usá-la de novo será preciso criar e aprovar outra.",
                 [("Voltar ao original", lambda: self._decide(
                     lambda *_: revisions.use_original(tid), "O texto original voltou a ser usado."))])
