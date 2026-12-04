"""Native Qt QR preview/save; no browser, remote image service or fake fallback."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QGuiApplication, QImage, QPixmap
from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QFileDialog, QLabel,
                               QPushButton, QScrollArea, QVBoxLayout)

from ..core.resource_qr import make_qr_matrix
from .studio.widgets import polish_studio_dialog, studio_alert, style_dialog_buttons

QUIET_ZONE = 4
MODULE_PIXELS = 6


def matrix_image(matrix, scale=MODULE_PIXELS):
    """Exact integer pixels, opaque white quiet zone, no interpolation."""
    if type(scale) is not int or not 1 <= scale <= 32:
        raise ValueError("无效二维码像素比例")
    size = len(matrix)
    if not 21 <= size <= 177 or any(len(row) != size for row in matrix):
        raise ValueError("无效二维码矩阵")
    edge = (size + 2 * QUIET_ZONE) * scale
    image = QImage(edge, edge, QImage.Format.Format_RGB32)
    image.fill(QColor("white"))
    black = QColor("black").rgb()
    for y, row in enumerate(matrix):
        for x, dark in enumerate(row):
            if dark:
                left, top = (x + QUIET_ZONE) * scale, (y + QUIET_ZONE) * scale
                for dy in range(scale):
                    for dx in range(scale):
                        image.setPixel(left + dx, top + dy, black)
    return image


class ResourceQrDialog(QDialog):
    def __init__(self, text, parent=None):
        super().__init__(parent)
        self.text = text
        self.matrix = make_qr_matrix(text)  # raises honestly; caller shows unavailable/too-long
        self.image = matrix_image(self.matrix)
        self.setObjectName("ogStudioModal")
        self.setWindowTitle("资源二维码")
        self.resize(480, 560)
        layout = QVBoxLayout(self)
        polish_studio_dialog(
            self,
            layout,
            "资源二维码",
            "原始链接仅在本机生成二维码，不上传。",
        )
        note = QLabel("链接较长时可导出 PNG 后放大扫码。", self)
        note.setProperty("role", "muted")
        note.setWordWrap(True)
        layout.addWidget(note)
        self.preview = QLabel(self)
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setPixmap(QPixmap.fromImage(self.image))
        self.preview.setAccessibleName("资源链接标准二维码")
        area = QScrollArea(self)
        area.setWidgetResizable(True)
        area.setWidget(self.preview)
        layout.addWidget(area, 1)
        caption = QLabel(f"{len(self.matrix)} × {len(self.matrix)} 模块，白边 4 模块。", self)
        caption.setProperty("role", "subtle")
        caption.setWordWrap(True)
        layout.addWidget(caption)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        self.copy_button = QPushButton("复制原链接", self)
        self.copy_button.clicked.connect(self._copy_text)
        self.save_button = QPushButton("保存 PNG…", self)
        self.save_button.clicked.connect(self._choose_save)
        buttons.addButton(self.copy_button, QDialogButtonBox.ButtonRole.ActionRole)
        buttons.addButton(self.save_button, QDialogButtonBox.ButtonRole.ActionRole)
        close_btn = buttons.button(QDialogButtonBox.StandardButton.Close)
        if close_btn is not None:
            close_btn.setText("关闭")
        style_dialog_buttons(primary=(self.save_button,), pill=(self.copy_button,), ghost=(close_btn,))
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _copy_text(self):
        cb = QGuiApplication.clipboard()
        if cb is not None:
            cb.setText(self.text)
            self.copy_button.setText("已复制")

    def save_image(self, path):
        """Save exact displayed pixels; explicit PNG regardless of file suffix."""
        if not self.image.save(str(path), "PNG"):
            raise OSError("二维码 PNG 保存失败")
        return str(path)

    def _choose_save(self):
        path, _ = QFileDialog.getSaveFileName(self, "保存资源二维码", "资源二维码.png", "PNG 图片 (*.png)")
        if not path:
            return
        if not path.lower().endswith(".png"):
            path += ".png"
        try:
            self.save_image(path)
        except OSError as error:
            studio_alert(self, "保存失败", str(error), level="error")
