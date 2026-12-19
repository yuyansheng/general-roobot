"""桌宠窗口（tkinter 实现）：透明无边框置顶、立绘、嘀咕气泡与输入框。

PySide6 在本机虚拟环境中导入即崩溃（0xC0000005），因此 GUI 改用 Python 自带的
tkinter + Pillow 渲染 dsh-pet 立绘；协议与 Headless 内核完全一致。
"""

from __future__ import annotations

import tkinter as tk
from pathlib import Path
from typing import Any, Callable

from PIL import Image, ImageSequence, ImageTk

TRANSPARENT = "#010101"


class PetWindow:
    def __init__(self, asset_path: str | Path, *, size: int = 220) -> None:
        self._callbacks: list[Callable[[str], Any]] = []
        self.root = tk.Tk()
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.configure(bg=TRANSPARENT)
        try:
            self.root.wm_attributes("-transparentcolor", TRANSPARENT)
        except tk.TclError:
            pass
        self.root.geometry(f"{size + 160}x{size + 90}+120+120")

        self.bubble = tk.Label(
            self.root,
            text="",
            bg="#141414",
            fg="#ffffff",
            wraplength=size,
            font=("Microsoft YaHei", 10),
            padx=8,
            pady=6,
        )
        self.bubble.place(relx=0.5, y=6, anchor="n")

        self.image_label = tk.Label(self.root, bg=TRANSPARENT)
        self.image_label.place(relx=0.5, rely=0.5, anchor="center")
        self._photo = None
        self._frames: dict[str, list[Image.Image]] = {}
        self._animation = "idle"
        self._frame_index = 0
        self._size = size
        assets_dir = Path(asset_path).parent
        self._animation_dir = assets_dir / "animations"
        self._available = sorted(path.stem for path in self._animation_dir.glob("*.gif"))
        self._aliases = {
            "idle": "东张西望",
            "happy": "点击回应-开心跃动",
            "work": "写代码",
            "sleep": "睡觉-循环",
        }
        if self._available or any((assets_dir / f"{name}.gif").is_file() for name in self._aliases):
            self.set_animation("idle")
            self.root.after(80, self._tick)
        else:
            try:
                image = Image.open(asset_path).convert("RGBA")
                image.thumbnail((size, size))
                self._photo = ImageTk.PhotoImage(image)
                self.image_label.configure(image=self._photo)
            except (OSError, ValueError):
                self.image_label.configure(text="(pet)", fg="#888")

        self.input = tk.Entry(self.root, font=("Microsoft YaHei", 10))
        self.input.bind("<Return>", lambda _event: self._submit())
        self.input.bind("<Escape>", lambda _event: self._hide_input())

        for widget in (self.root, self.image_label):
            widget.bind("<ButtonPress-1>", self._start_drag)
            widget.bind("<B1-Motion>", self._drag)
            widget.bind("<Double-Button-1>", lambda _event: self.show_input())
        self.root.bind("<Button-3>", lambda _event: self.show_input())

    def on_submitted(self, callback: Callable[[str], Any]) -> None:
        self._callbacks.append(callback)

    def set_whisper(self, persona_id: str, text: str, fade_seconds: float = 4.5) -> None:
        self.bubble.configure(text=f"{persona_id}：{text}")
        self.bubble.place(relx=0.5, y=6, anchor="n")
        self.root.after(int(fade_seconds * 1000), self.bubble.place_forget)

    def consume_emotion(self, persona_id: str, emotions: dict[str, float]) -> None:
        happy = float(emotions.get("happy", 0.0))
        self.root.attributes("-alpha", max(0.65, min(1.0, 0.85 + happy * 0.15)))
        self.set_animation("happy" if happy >= 0.6 else "idle")

    def set_animation(self, name: str) -> None:
        resolved = self._resolve_animation(name)
        if not resolved or (resolved == self._animation and self._photo is not None):
            return
        if resolved not in self._frames:
            self._frames[resolved] = self._load_frames(resolved)
        if not self._frames[resolved]:
            return
        self._animation = resolved
        self._frame_index = 0
        self._show_frame()

    def _resolve_animation(self, name: str) -> str:
        direct = self._animation_dir / f"{name}.gif"
        if direct.is_file():
            return name
        legacy = Path(self._animation_dir.parent / f"{name}.gif")
        if legacy.is_file():
            return name
        alias = self._aliases.get(name)
        if alias and alias in self._available:
            return alias
        if name in self._available:
            return name
        return "idle" if "idle" in self._frames or self._available else ""

    def _load_frames(self, name: str) -> list[Image.Image]:
        candidates = [self._animation_dir / f"{name}.gif", self._animation_dir.parent / f"{name}.gif"]
        for gif_path in candidates:
            if not gif_path.is_file():
                continue
            try:
                with Image.open(gif_path) as animation:
                    frames: list[Image.Image] = []
                    for frame in ImageSequence.Iterator(animation):
                        rgba = frame.convert("RGBA")
                        rgba.thumbnail((self._size, self._size))
                        frames.append(rgba.copy())
                    return frames
            except (OSError, ValueError):
                continue
        return []
        self._show_frame()

    def _show_frame(self) -> None:
        frames = self._frames.get(self._animation)
        if not frames:
            return
        frame = frames[self._frame_index % len(frames)]
        self._frame_index += 1
        self._photo = ImageTk.PhotoImage(frame)
        self.image_label.configure(image=self._photo)

    def _tick(self) -> None:
        if not self._frames:
            return
        self._show_frame()
        try:
            self.root.after(80, self._tick)
        except tk.TclError:
            return

    def show_input(self) -> None:
        self.input.place(relx=0.5, rely=1.0, anchor="s", width=260)
        self.input.focus_set()

    def _hide_input(self) -> None:
        self.input.place_forget()

    def _submit(self) -> None:
        text = self.input.get().strip()
        self.input.delete(0, tk.END)
        self._hide_input()
        if text:
            for callback in self._callbacks:
                callback(text)

    def _start_drag(self, event: tk.Event) -> None:
        self._drag_x = event.x_root - self.root.winfo_x()
        self._drag_y = event.y_root - self.root.winfo_y()

    def _drag(self, event: tk.Event) -> None:
        self.root.geometry(f"+{event.x_root - self._drag_x}+{event.y_root - self._drag_y}")

    def update(self) -> None:
        try:
            self.root.update()
        except tk.TclError:
            raise

    def close(self) -> None:
        try:
            self.root.destroy()
        except tk.TclError:
            return


__all__ = ["PetWindow"]
