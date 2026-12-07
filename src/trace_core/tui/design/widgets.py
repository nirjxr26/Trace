from collections.abc import Callable, Sequence
from typing import Any, NamedTuple

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widget import Widget
from textual.widgets import Button, Input, Rule, Static

from trace_core.core.ui.theme import THEME_HEX
from trace_core.tui.design.text import unknown_command_text
from trace_core.tui.widgets import DossierScroll


class FlatButton(Button):
    def on_mount(self) -> None:
        self.styles.line_pad = 0
        self.styles.height = 3
        self.styles.text_align = "center"
        self.styles.content_align = ("center", "middle")


class ModalFrame(Vertical):
    def __init__(self, *, widget_id: str, elevated: bool = False) -> None:
        classes = "modal-box modal-box-elevated" if elevated else "modal-box"
        super().__init__(id=widget_id, classes=classes)


class ListDetailConfig(NamedTuple):
    top_id: str
    left_id: str
    right_id: str
    detail_id: str
    detail_text: str
    search_id: str
    search_placeholder: str
    header_id: str
    table_factory: Callable[[], Widget]
    left_extra: Sequence[Widget] = ()


class ListDetailPane(Horizontal):
    def __init__(self, config: ListDetailConfig) -> None:
        super().__init__(id=config.top_id, classes="pane-host")
        self._config = config

    def compose(self) -> ComposeResult:
        config = self._config
        with Vertical(id=config.left_id, classes="pane pane-left"):
            yield Input(placeholder=config.search_placeholder, id=config.search_id, classes="pane-search")
            yield from config.left_extra
            yield Static("", id=config.header_id, classes="table-head")
            yield Rule(classes="pane-rule")
            yield config.table_factory()
        with DossierScroll(id=config.right_id, classes="pane pane-right"):
            yield Static(config.detail_text, id=config.detail_id)


class SegmentedProgress(Static):
    def __init__(self, *args: Any, width: int = 40, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._width = width

    def set_progress(self, ratio: float, color: str = THEME_HEX["green"]) -> None:
        filled = round(max(0.0, min(1.0, ratio)) * self._width)
        text = Text()
        text.append("[", style=THEME_HEX["muted"])
        text.append("█" * filled, style=f"bold {color}")
        text.append("░" * (self._width - filled), style=THEME_HEX["disabled"])
        text.append("]", style=THEME_HEX["muted"])
        self.update(text)


def unknown_command(view: Widget, command: str) -> None:
    view.app.notify(unknown_command_text(command), severity="warning")
