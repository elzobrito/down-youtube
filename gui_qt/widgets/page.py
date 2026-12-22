"""Base das páginas de cartões: rolagem, avisos, perguntas, pedidos à ponte e cores."""

from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QLabel, QMessageBox, QScrollArea, QVBoxLayout, QWidget

from gui_qt import theme
from gui_qt.widgets.controls import Choice
from gui_qt.widgets.hero import Check
from gui_qt.widgets.job_card import plain


class Either:
    """Parada pedida na tela ou pelo fechamento da janela."""

    def __init__(self, *events):
        self.events = events

    def is_set(self):
        return any(event.is_set() for event in self.events)


class CardPage(QWidget):
    def __init__(self, window):
        super().__init__(window)
        self.window_ = window
        self.bridge = window.bridge
        self.notice = plain("pageNotice", wrap=True)
        self._theme = None
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(12)
        self.scroll = QScrollArea()
        self.scroll.setObjectName("page")
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        # Sempre presente para a largura não oscilar; some quando não há o que rolar.
        self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        bar = self.scroll.verticalScrollBar()
        bar.rangeChanged.connect(lambda low, high: bar.setEnabled(high > low))
        outer.addWidget(self.scroll)
        body = QWidget()
        body.setObjectName("pageBody")
        self.scroll.setWidget(body)
        self.body = QVBoxLayout(body)
        self.body.setContentsMargins(0, 0, 8, 0)
        self.body.setSpacing(14)
        window.installEventFilter(self)

    def choice(self, name, items, tip=None):
        choice = Choice()
        choice.setAccessibleName(name)
        choice.setToolTip(tip or name)
        choice.setMinimumHeight(36)
        # Sem isto, a roda do mouse sobre a lista muda a opção em vez de rolar a página.
        choice.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        choice.wheelEvent = lambda event: event.ignore()
        for code, text in items:
            choice.addItem(text, code)
        return choice

    @staticmethod
    def check(text, tip=None):
        box = Check(text)
        box.setAccessibleName(text)
        box.setToolTip(tip or text)
        box.setMinimumHeight(32)
        return box

    @staticmethod
    def caption(text, buddy=None):
        label = QLabel(text)
        label.setObjectName("muted")
        if buddy is not None:
            label.setBuddy(buddy)
        return label

    def call(self, service, done=None, failed=None, key=None):
        """Pedido à ponte. Sem efeito com a janela fechando."""
        if self.window_._exiting:
            return None
        try:
            request = self.bridge.submit(self, service, key=key)
        except RuntimeError:
            return None
        if done:
            request.result.connect(done)
        request.error.connect(failed or self.failed)
        return request

    def failed(self, exc):
        self.say(f"Não foi possível concluir. {exc}", "error")

    def say(self, text, level="info", label=None):
        label = label or self.notice
        label.setText(text)
        label.setVisible(bool(text))
        label.setProperty("level", level)
        label.style().polish(label)

    def ask(self, title, text, choices, reject="Cancelar"):
        """choices: [(rótulo, ação)]. Fechar a caixa não faz nada."""
        box = QMessageBox(self)
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setWindowTitle(title)
        box.setAccessibleName(title)
        box.setText(text)
        actions = {box.addButton(name, QMessageBox.ButtonRole.ActionRole): run for name, run in choices}
        cancel = box.addButton(reject, QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        for button in box.buttons():
            button.setAccessibleName(button.text())

        def decide():
            run = actions.get(box.clickedButton())
            if run and not self.window_._exiting:
                run()

        box.finished.connect(decide)
        box.open()

    def eventFilter(self, watched, event):
        if (event.type() in (QEvent.Type.PaletteChange, QEvent.Type.StyleChange)
                and watched is self.window_ and self._theme != watched.theme):
            self.restyle(watched.theme)
        return False

    def restyle(self, value):
        self._theme = value
        dark = value == theme.DARK
        panel, line, text, muted, danger = (
            ("#16272b", "#40585b", "#f4fbfc", "#b5cbcf", "#ffacaa") if dark else
            ("#ffffff", "#cfdfdc", "#142931", "#465e64", "#a32729"))
        accent, tint, ink = ("#64e7c5", "#1b413e", "#0c2722") if dark else ("#006a55", "#dcf4eb", "#ffffff")
        for box in self.findChildren(Check):
            box.mark = panel
        self.setStyleSheet(f"""
            QScrollArea, #pageBody {{ background: transparent; border: none; }}
            #card {{ background: {panel}; border: 1px solid {line}; border-radius: 14px; }}
            #card QLabel, QCheckBox {{ background: transparent; }}
            #section {{ font-size: 17px; font-weight: 700; }}
            #muted {{ color: {muted}; font-size: 13px; }}
            #problem {{ color: {danger}; font-size: 13px; font-weight: 600; }}
            #pageNotice {{ font-size: 14px; font-weight: 600; color: {text}; }}
            #pageNotice[level="success"] {{ color: {accent}; }}
            #pageNotice[level="error"] {{ color: {danger}; }}
            QPushButton, QComboBox, QLineEdit {{ border: 1px solid {line}; border-radius: 8px; background: {panel};
                color: {text}; padding: 4px 12px; font-size: 14px; text-align: center; }}
            QPushButton:hover {{ background: {tint}; color: {accent}; }}
            QPushButton:disabled, QLineEdit:disabled, QComboBox:disabled {{ color: {muted}; }}
            QLineEdit[invalid="true"] {{ border: 2px solid {danger}; }}
            QPushButton#plainButton {{ border: 2px solid transparent; background: transparent; color: {accent};
                font-weight: 600; padding: 2px 6px; text-align: left; }}
            QPushButton#primary {{ background: {accent}; color: {ink}; border: 2px solid {accent};
                font-weight: 700; padding: 4px 22px; }}
            QPushButton#primary:hover {{ background: {text}; border-color: {text}; color: {panel}; }}
            QPushButton#primary:disabled {{ background: {line}; border-color: {line}; color: {muted}; }}
            #links {{ background: {panel}; color: {text}; border: 2px solid {line}; border-radius: 10px;
                padding: 6px 10px; font-size: 15px; }}
            #rows {{ background: transparent; border: 2px solid transparent; }}
            QPushButton:focus, QPushButton#plainButton:focus, QComboBox:focus, QLineEdit:focus, #links:focus
                {{ border: 2px solid {accent}; }}
            QPushButton#primary:focus {{ border: 2px solid {text}; }}
            QCheckBox {{ spacing: 8px; }}
            QCheckBox::indicator {{ width: 16px; height: 16px; border: 1px solid {muted}; border-radius: 4px;
                background: {panel}; }}
            QCheckBox::indicator:checked {{ background: {accent}; border-color: {accent}; }}
            QCheckBox:focus {{ color: {accent}; text-decoration: underline; }}
            QComboBox::drop-down {{ border: none; width: 24px; }}
            QComboBox QAbstractItemView {{ background: {panel}; color: {text}; padding: 5px;
                selection-background-color: {tint}; selection-color: {accent}; }}
            QScrollBar:vertical {{ border: none; background: transparent; width: 10px; }}
            QScrollBar::handle:vertical {{ background: {line}; border-radius: 5px; min-height: 30px; }}
            QScrollBar::handle:vertical:hover {{ background: {muted}; }}
            QScrollBar::handle:vertical:disabled {{ background: transparent; }}
            QScrollBar::sub-line:vertical, QScrollBar::add-line:vertical {{ height: 0; }}
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}
        """)
