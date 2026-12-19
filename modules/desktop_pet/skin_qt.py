"""PySide6 + QtWebEngine 桌宠窗口：直接播放 dsh-pet 原始 webm（含透明通道）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import QPoint, Qt, QTimer, QUrl
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication, QLabel, QLineEdit, QVBoxLayout, QWidget
from PySide6.QtWebEngineWidgets import QWebEngineView

TRANSPARENT = "rgba(0,0,0,0)"

HTML = """<!doctype html><html><head><meta charset="utf-8"><style>
html,body{margin:0;padding:0;background:transparent;overflow:hidden;}
video{position:absolute;left:50%;top:50%;transform:translate(-50%,-50%);
max-width:100%;max-height:100%;background:transparent;}
</style></head><body>
<video id="pet" autoplay loop muted playsinline></video>
<script>
function playPet(src) {
  const v = document.getElementById('pet');
  if (v.dataset.src === src) return;
  v.dataset.src = src;
  v.src = src;
  v.play().catch(() => {});
}
</script></body></html>"""


class QtPetWindow(QWidget):
    def __init__(self, asset_path: str | Path, *, size: int = 220) -> None:
        super().__init__()
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setFixedSize(size + 160, size + 90)
        self._callbacks: list[Callable[[str], Any]] = []
        self._drag: QPoint | None = None
        self._assets = Path(asset_path).parent
        self._webm_dir = self._assets / "webm"
        self._aliases = {
            "idle": "东张西望",
            "happy": "点击回应-开心跃动",
            "work": "写代码",
            "sleep": "睡觉-循环",
        }
        self._available = sorted(path.stem for path in self._webm_dir.glob("*.webm"))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.bubble = QLabel("", self)
        self.bubble.setWordWrap(True)
        self.bubble.setAlignment(Qt.AlignCenter)
        self.bubble.setStyleSheet(
            "background: rgba(20,20,20,200); color: white; border-radius: 10px; padding: 6px; font-size: 13px;"
        )
        self.bubble.hide()
        layout.addWidget(self.bubble)

        self.web = QWebEngineView(self)
        self.web.page().setBackgroundColor(Qt.transparent)
        self.web.setAttribute(Qt.WA_TranslucentBackground, True)
        self.web.setHtml(HTML, QUrl.fromLocalFile(str(self._assets) + "/"))
        self.web.installEventFilter(self)
        self._loaded = False
        self.web.loadFinished.connect(self._on_loaded)
        layout.addWidget(self.web, 1)

        self.input = QLineEdit(self)
        self.input.setPlaceholderText("和桌宠说点什么…")
        self.input.returnPressed.connect(self._submit)
        self.input.hide()
        layout.addWidget(self.input)

        self._bubble_timer = QTimer(self)
        self._bubble_timer.setSingleShot(True)
        self._bubble_timer.timeout.connect(self.bubble.hide)

    def _on_loaded(self, ok: bool) -> None:
        self._loaded = bool(ok)
        if self._loaded:
            self.set_animation("idle")

    def on_submitted(self, callback: Callable[[str], Any]) -> None:
        self._callbacks.append(callback)

    def _resolve(self, name: str) -> str:
        if name in self._available:
            return name
        alias = self._aliases.get(name)
        if alias and alias in self._available:
            return alias
        return self._aliases.get("idle", "东张西望")

    def set_animation(self, name: str) -> None:
        animation = self._resolve(name)
        if self._loaded and (self._webm_dir / f"{animation}.webm").is_file():
            self.web.page().runJavaScript(f"playPet('webm/{animation}.webm')")

    def set_whisper(self, persona_id: str, text: str, fade_seconds: float = 4.5) -> None:
        self.bubble.setText(f"{persona_id}：{text}")
        self.bubble.show()
        self._bubble_timer.start(int(fade_seconds * 1000))

    def consume_emotion(self, persona_id: str, emotions: dict[str, float]) -> None:
        happy = float(emotions.get("happy", 0.0))
        self.setWindowOpacity(max(0.65, min(1.0, 0.85 + happy * 0.15)))
        self.set_animation("happy" if happy >= 0.6 else "idle")

    def show_input(self) -> None:
        self.input.show()
        self.input.setFocus()

    def _submit(self) -> None:
        text = self.input.text().strip()
        self.input.clear()
        self.input.hide()
        if text:
            for callback in self._callbacks:
                callback(text)

    def eventFilter(self, obj, event):  # noqa: N802 - Qt 命名
        if obj is self.web:
            if event.type() == QMouseEvent.Type.MouseButtonPress:
                self._drag = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            elif event.type() == QMouseEvent.Type.MouseMove and self._drag is not None:
                self.move(event.globalPosition().toPoint() - self._drag)
            elif event.type() == QMouseEvent.Type.MouseButtonRelease:
                self._drag = None
            elif event.type() == QMouseEvent.Type.MouseButtonDblClick:
                self.show_input()
        return super().eventFilter(obj, event)

    def closeEvent(self, event):  # noqa: N802
        self.web.page().deleteLater()
        super().closeEvent(event)


__all__ = ["QtPetWindow"]
