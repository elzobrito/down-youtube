"""Conversa com a IA local, aberta pelo Leitor: sobre a transcrição ou a biblioteca inteira."""

from threading import Event

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import (
    QBrush, QColor, QFont, QImage, QTextBlockFormat, QTextCharFormat, QTextCursor, QTextDocument, QTextDocumentFragment,
    QTextFrameFormat,
)
from PySide6.QtWidgets import QHBoxLayout, QPlainTextEdit, QTextEdit, QVBoxLayout, QWidget

from app import chat
from gui_qt.pages.history import local_moment
from gui_qt.pages.reader import SOURCES
from gui_qt.widgets.controls import Choice, plain_label, push_button
from gui_qt.widgets.page import CardPage

WELCOME = ("Pergunte algo sobre esta transcrição.\n\nPor exemplo: “Quais são os pontos principais?”\n\n"
           "A IA roda no seu computador, pelo Ollama, e pode errar. Confira o que for importante no texto.")


class Talk(QTextEdit):
    """As mensagens. O texto vem do modelo e do banco: nenhuma imagem ou arquivo é carregado."""

    def __init__(self):
        super().__init__(readOnly=True)
        self.setObjectName("talk")
        self.setAccessibleName("Conversa")
        self.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse
                                     | Qt.TextInteractionFlag.TextSelectableByKeyboard)
        self.document().setDocumentMargin(14)
        self.setMinimumHeight(120)
        self.colors = "#006a55", "#dcf4eb", "#465e64"

    def loadResource(self, kind, name):
        # Sem resposta, o Qt abriria ele mesmo o arquivo local.
        image = QImage(1, 1, QImage.Format.Format_ARGB32)
        image.fill(Qt.GlobalColor.transparent)
        return image

    def _line(self, text, color, bold=False):
        """Um parágrafo no fim do documento."""
        cursor = self._end()
        shape = QTextCharFormat()
        shape.setForeground(QColor(color))
        shape.setFontWeight(QFont.Weight.Bold if bold else QFont.Weight.Normal)
        cursor.insertText(text, shape)
        return cursor

    def _end(self):
        cursor = QTextCursor(self.document())
        cursor.movePosition(QTextCursor.MoveOperation.End)
        space = QTextBlockFormat()
        space.setTopMargin(8)
        if cursor.block().text():
            cursor.insertBlock(space, QTextCharFormat())
        else:  # o que o Qt deixa depois de um quadro
            cursor.setBlockFormat(space)
        return cursor

    def _asked(self, text):
        shape = QTextFrameFormat()
        shape.setBackground(QBrush(QColor(self.colors[1])))
        shape.setPadding(10)
        shape.setTopMargin(8)
        shape.setLeftMargin(60)
        cursor = self._end()
        thin = QTextBlockFormat()  # o Qt exige um parágrafo antes do quadro
        thin.setLineHeight(1, QTextBlockFormat.LineHeightTypes.FixedHeight.value)
        cursor.setBlockFormat(thin)
        cursor.insertFrame(shape)
        heading = QTextCharFormat()
        heading.setFontWeight(QFont.Weight.Bold)
        cursor.insertText("Você\n", heading)
        cursor.insertText(text, QTextCharFormat())

    def _answered(self, text):
        self._line("IA", self.colors[0], True)
        source = QTextDocument()
        source.setDefaultFont(self.font())
        # Sem HTML e sem o dialeto do GitHub, que risca o que está entre dois “~”.
        source.setMarkdown(text, QTextDocument.MarkdownFeature.MarkdownNoHTML)
        cursor = self._end()
        first = cursor.position()
        cursor.insertFragment(QTextDocumentFragment(source))
        cursor.setPosition(first)
        if not cursor.block().text() and cursor.block().next().isValid():
            cursor.deleteChar()  # uma lista começa em outro parágrafo e deixa este vazio

    def show_messages(self, messages, running=None, bottom=True):
        bar = self.verticalScrollBar()
        place = bar.value()
        self.clear()
        for role, text in messages:
            (self._asked if role == "user" else self._answered)(text)
        if running:
            self._asked(running["question"])
            self._line("IA", self.colors[0], True)
            self._end()
            self.grow(running["text"])
        bar.setValue(bar.maximum() if bottom else place)

    def grow(self, piece):
        """Acrescenta à resposta em andamento. Só acompanha o fim quem já estava nele."""
        bar = self.verticalScrollBar()
        follow = bar.value() >= bar.maximum() - 4
        cursor = QTextCursor(self.document())
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.insertText(piece, QTextCharFormat())
        if follow:
            bar.setValue(bar.maximum())


class Question(QPlainTextEdit):
    sent = Signal()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not (
                event.modifiers() & Qt.KeyboardModifier.ShiftModifier):
            self.sent.emit()
            return
        super().keyPressEvent(event)


class Chat(QWidget):
    ask = CardPage.ask
    say = CardPage.say

    def __init__(self, page):
        super().__init__(page)
        self.page = page
        self.window_ = page.window_
        self.bridge = page.bridge
        self.tid = self.data = self.sid = None  # sid: None é uma conversa ainda não salva
        self.messages = []
        self.running = None  # a resposta em andamento, que continua com a tela em outro lugar
        self._reading = None  # a leitura das mensagens da conversa aberta
        self.lost = []  # perguntas que falharam e ainda não voltaram para o campo
        self._build()

    # Montagem

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        head = QHBoxLayout()
        head.setSpacing(7)
        self.back = push_button("Voltar", lambda: self.page.show_reader(False), "Voltar ao texto")
        self.title = plain_label(name="chatTitle")
        self.new = push_button("Nova conversa", self.start_new)
        self.remove = push_button("Excluir conversa", self.ask_delete)
        self.remove.setObjectName("remove")
        head.addWidget(self.back)
        head.addWidget(self.title, 1)
        head.addWidget(self.new)
        head.addWidget(self.remove)
        layout.addLayout(head)

        line = QHBoxLayout()
        line.setSpacing(7)
        self.history = Choice()
        self.history.setMinimumHeight(36)
        self.history.setMinimumContentsLength(20)
        self.history.setSizeAdjustPolicy(Choice.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.history.setAccessibleName("Conversas desta transcrição")
        self.history.setToolTip("Todas as conversas, da mais recente para a mais antiga")
        self.history.activated.connect(lambda _: self._open_session(self.history.currentData()))
        self.scope = Choice()
        self.scope.addItem("Este vídeo", False)
        self.scope.addItem("Biblioteca inteira", True)
        self.scope.setMinimumHeight(36)
        self.scope.setAccessibleName("Onde a IA procura a resposta")
        self.scope.setToolTip("Este vídeo, ou os trechos de toda a biblioteca encontrados pela memória")
        line.addWidget(self.history, 1)
        line.addWidget(self.scope)
        layout.addLayout(line)

        self.notice = plain_label(name="chatNotice", wrap=True)
        self.notice.hide()
        self.recover = push_button("Recuperar pergunta", self._swap,
                                   "Trazer de volta a pergunta que falhou. O que está no campo fica guardado")
        self.recover.hide()
        warned = QHBoxLayout()
        warned.setSpacing(7)
        warned.addWidget(self.notice, 1)
        warned.addWidget(self.recover, 0, Qt.AlignmentFlag.AlignRight)
        layout.addLayout(warned)
        self.empty = plain_label(WELCOME, "empty", True)
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.empty, 1)
        self.talk = Talk()
        layout.addWidget(self.talk, 1)
        self.talk.hide()

        foot = QHBoxLayout()
        foot.setSpacing(7)
        self.question = Question()
        self.question.setAccessibleName("Sua pergunta")
        self.question.setPlaceholderText("Escreva uma pergunta")
        self.question.setToolTip("Enter envia. Shift+Enter quebra a linha.")
        self.question.setTabChangesFocus(True)
        self.question.setFixedHeight(78)
        self.question.sent.connect(self.send)
        self.question.textChanged.connect(self._enable)
        self.go = push_button("Enviar", self.send, "Enviar a pergunta (Enter)")
        self.go.setObjectName("primary")
        self.stop = push_button("Parar", self.interrupt, "Parar a resposta. O que já foi escrito é mantido")
        foot.addWidget(self.question, 1)
        foot.addWidget(self.go)
        foot.addWidget(self.stop)
        layout.addLayout(foot)

        state = QHBoxLayout()
        state.setSpacing(7)
        self.state = plain_label(name="chatState", wrap=True)
        self.again = push_button("Verificar de novo", self.check, "Verificar o Ollama e a memória de novo")
        state.addWidget(self.state, 1)
        state.addWidget(self.again)
        layout.addLayout(state)
        self.again.hide()
        self.stop.hide()

    def restyle(self, dark):
        accent, ink, line, muted, danger, text, panel, tint = (
            ("#64e7c5", "#0c2722", "#40585b", "#b5cbcf", "#ffacaa", "#f4fbfc", "#16272b", "#1b413e") if dark else
            ("#006a55", "#ffffff", "#cfdfdc", "#465e64", "#a32729", "#142931", "#ffffff", "#dcf4eb"))
        self.setStyleSheet(f"""
            #chatTitle {{ font-size: 17px; font-weight: bold; }}
            #chatState {{ font-size: 13px; color: {muted}; }}
            #chatState[level="error"], #chatNotice[level="error"] {{ color: {danger}; font-weight: bold; }}
            #chatNotice {{ font-size: 14px; font-weight: bold; }}
            #talk {{ background: {panel}; color: {text}; border: 1px solid {line}; border-radius: 10px;
                font-size: 15px; }}
            #talk:focus {{ border: 2px solid {accent}; }}
            QPushButton#primary {{ background: {accent}; color: {ink}; border: 2px solid {accent}; font-weight: bold; }}
            QPushButton#primary:hover {{ background: {text}; border-color: {text}; color: {panel}; }}
            QPushButton#primary:focus {{ border-color: {text}; }}
            QPushButton#primary:disabled {{ background: {line}; border-color: {line}; color: {muted}; }}
        """)
        self.talk.colors = accent, tint, muted
        self._show(bottom=False)

    # Leitura

    def _call(self, service, done, failed=None, key=None):
        request = self.bridge.submit(self, service, key=key)
        request.result.connect(done)
        request.error.connect(failed or (lambda exc: self.say(str(exc), "error")))
        return request

    def open(self, tid):
        """Volta à resposta em andamento, se for desta transcrição; senão, à última conversa."""
        if tid != self.tid:
            self.question.clear()
        self._stop_reading()
        self.tid, self.data, self.sid, self.messages = tid, None, None, []
        self.say("")
        self.title.setText("Carregando…")
        self.history.clear()
        self._show()
        self.check()
        self._load(first=True)

    def _load(self, first=False, wanted=None):
        tid = self.tid

        def loaded(data):
            if data is None:
                self.page.changed()
                return
            self.data = data
            self.title.setText(data["title"] or "Sem título")
            self.title.setToolTip(self.title.text())
            if first:
                self.scope.setCurrentIndex(self.scope.findData(data["library"]))
            known = [item["id"] for item in data["sessions"]]
            if self._mine():
                target = self.running["sid"]
            elif first:
                failed = next((item for item in reversed(self.lost) if item["tid"] in data["ids"]), None)
                target = known[0] if known else None
                if failed:  # volta à conversa da pergunta que falhou
                    target = failed["sid"] if failed["sid"] in known else None
            else:
                target = wanted if wanted in known else None
            self._list(target)
            self._open_session(target)

        self._call(lambda *_: chat.overview(tid), loaded, key="load")

    def _mine(self):
        """A resposta em andamento é desta transcrição?"""
        return bool(self.running) and self.data is not None and self.running["tid"] in self.data["ids"]

    def _live(self):
        """A resposta em andamento é da conversa aberta?"""
        return self._mine() and self.running["sid"] == self.sid

    def _list(self, chosen):
        self.history.clear()
        sessions = self.data["sessions"]
        if self._mine() and self.running["sid"] is None:
            self.history.addItem(f"Em andamento · {' '.join(self.running['question'].split())[:60]}", None)
        elif chosen is None:
            self.history.addItem("Nova conversa", None)
        for item in sessions:
            name = f"{item['title']} · {local_moment(item['created_at'])}"
            if len(self.data["ids"]) > 1:
                name += f" · {SOURCES.get(item['source_kind'], item['source_kind'])} nº {item['transcription_id']}"
            self.history.addItem(name, item["id"])
        self.history.setCurrentIndex(0 if chosen is None else next(
            i for i in range(self.history.count()) if self.history.itemData(i) == chosen))
        self.history.setEnabled(bool(sessions))

    def _stop_reading(self):
        if self._reading:
            self._reading.cancel()
            self._reading = None

    def _open_session(self, sid):
        self._stop_reading()  # as mensagens da conversa anterior não podem cair nesta
        self.sid, self.messages = sid, []
        if sid is None:
            self._show()
            return

        def read(messages):
            self._reading = None
            self.messages = messages
            self._show()

        def failed(exc):
            self._reading = None
            self._enable()
            self.say(str(exc), "error")

        self._reading = self._call(lambda *_: chat.messages(sid), read, failed, key="messages")
        self._enable()

    def _show(self, bottom=True):
        live = self.running if self._live() else None
        some = bool(self.messages or live)
        self.empty.setVisible(not some)
        self.talk.setVisible(some)
        self.talk.show_messages(self.messages, live, bottom)
        failed = self._lost_here()
        if failed and self.isVisible() and not self.running and not self.question.toPlainText().strip():
            self._give_back(failed)
        self._enable()

    # Pergunta que falhou

    def _lost_here(self):
        """A última pergunta que falhou nesta conversa; a de uma conversa excluída vale para a nova."""
        if self.data is None:
            return None
        known = [item["id"] for item in self.data["sessions"]]
        return next((item for item in reversed(self.lost) if item["tid"] in self.data["ids"] and (
            item["sid"] == self.sid or self.sid is None and item["sid"] not in known)), None)

    def _give_back(self, failed):
        self.lost.remove(failed)
        self.question.setPlainText(failed["question"])
        self.question.moveCursor(QTextCursor.MoveOperation.End)
        self.say(failed["why"], failed["level"])

    def _swap(self):
        failed, typed = self._lost_here(), self.question.toPlainText().strip()
        if not failed:
            return
        self._give_back(failed)
        if typed:
            self.lost.append({**failed, "question": typed, "why": "", "level": "info"})
        self._enable()
        self.question.setFocus()

    def _enable(self):
        if not hasattr(self, "again"):
            return
        live = self._live()
        self.go.setVisible(not self.running)
        self.stop.setVisible(bool(self.running))
        self.go.setEnabled(self.data is not None and not self._reading and bool(self.question.toPlainText().strip()))
        self.new.setEnabled(self.data is not None and self.sid is not None)
        self.remove.setEnabled(self.data is not None and self.sid is not None and not live)
        self.recover.setVisible(not self.running and not self._reading and self._lost_here() is not None)

    def check(self):
        tid = self.tid
        self._state("Verificando o Ollama…")
        self.again.hide()

        def checked(found):
            if self.running:
                return
            self.again.setVisible(bool(found["problem"]))
            if found["problem"] == self.notice.text():
                self.say("")
            self._state(found["problem"] or f"Ollama pronto · {found['model']} · {found['memory']}",
                        "error" if found["problem"] else "info")

        self._call(lambda *_: chat.status(tid), checked, lambda exc: self._state(str(exc), "error"), key="status")

    def _state(self, text, level="info"):
        self.say(text, level, self.state)

    # Conversas

    def start_new(self):
        self.say("")
        self._list(None)
        self._open_session(None)
        self.question.setFocus()

    def ask_delete(self):
        sid = self.sid

        def gone(_):
            if self.sid == sid:
                self._load()
                self.question.setFocus()

        self.ask("Excluir a conversa?", f"“{self.history.currentText()}” será apagada. A transcrição não muda.",
                 [("Excluir", lambda: self._call(lambda *_: chat.delete(sid), gone))])

    # Perguntar

    def send(self):
        text = self.question.toPlainText().strip()
        if not text or self.running or not self.go.isEnabled():
            return
        library, tid, sid, cancelled = self.scope.currentData(), self.tid, self.sid, Event()
        run = self.running = {"tid": tid, "sid": sid, "question": text, "text": "", "stop": cancelled,
                              "title": self.title.text()}
        name = f"“{' '.join(text.split())[:50]}”"
        self.say("")
        self.again.hide()
        self.question.clear()
        self._state("Enviando…")
        self._show()

        def advanced(event):
            kind, value = event
            if kind == "state":
                self._state(value)
                return
            if not run["text"]:
                self._state("Escrevendo…")
            run["text"] += value
            if self._live():
                self.talk.grow(value)

        def finish():
            here = self._live()
            focused = self.stop.hasFocus()
            self.running = None
            self._enable()
            if focused and self.isVisible():
                self.question.setFocus()
            return here

        def done(result):
            here = finish()
            if here:
                self._state(result["note"])
                self.sid = result["session_id"]
                if self._reading:  # a leitura em curso pode ser de antes desta resposta
                    self._open_session(self.sid)
                else:
                    self.messages += [("user", text), ("assistant", result["text"])]
                    self.talk.show_messages(self.messages, bottom=self._at_end())
                self._enable()
                if result["problem"] and not cancelled.is_set():
                    self.say(result["problem"], "error")
            if self.data is not None and tid in self.data["ids"]:
                self._refresh()
            if not here:
                self.check()  # a linha de baixo ainda falava da outra conversa
            if here and self.isVisible():
                return
            if cancelled.is_set():
                self.page.flash(f"Resposta parada: {name}")
            elif result["problem"]:
                self._elsewhere(f"A resposta de {name} foi interrompida. {result['problem']} "
                                "O que já estava escrito foi guardado.")
            else:
                self.page.flash(f"Resposta pronta: {run['title'][:80]}")

        def failed(exc):
            here = finish()
            stopped = isinstance(exc, chat.ChatStopped)
            level = "info" if stopped else "error"
            # Nada foi salvo: a pergunta volta para o campo, agora ou ao abrir a conversa dela.
            self.lost.append({"tid": tid, "sid": sid, "question": text, "why": str(exc), "level": level})
            if here:
                self._show()
                self.say(str(exc), level)
            if not (here and self.isVisible()):
                self._elsewhere(f"A pergunta {name} não foi respondida. {exc} "
                                "Ela volta ao campo quando você abrir a conversa dela.", level)
            if self.data is not None and tid in self.data["ids"]:
                self._refresh()
            self.check()

        request = self._call(lambda stop, publish: chat.answer(
            tid, text, session_id=sid, library=library, progress=publish,
            stopped=lambda: stop.is_set() or cancelled.is_set()), done, failed)
        request.progress.connect(advanced)

    def _elsewhere(self, text, level="error"):
        """Falha de uma conversa que não está na tela."""
        if self.isVisible():
            self.say(text, level)
        else:
            self.page.flash(text)

    def _at_end(self):
        bar = self.talk.verticalScrollBar()
        return bar.value() >= bar.maximum() - 4

    def _refresh(self):
        """Relê só a lista de conversas; a aberta continua como está."""
        tid = self.tid

        def loaded(data):
            if data is None:
                self.page.changed()
                return
            self.data = data
            known = [item["id"] for item in data["sessions"]]
            if self.sid is not None and self.sid not in known:  # excluída em outra janela
                self._open_session(None)
            self._list(self.sid)
            self._enable()

        self._call(lambda *_: chat.overview(tid), loaded, key="load")

    def interrupt(self):
        if self.running:
            self.running["stop"].set()
            self._state("Parando…")
