"""Two-step purge: (1) review what is queued, (2) explicit confirmation.

Files go to the Windows Recycle Bin via send2trash; nothing is hard-deleted.
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QHBoxLayout, QLabel, QLineEdit, QPushButton, QStackedWidget, QTreeWidget,
    QTreeWidgetItem, QVBoxLayout, QWidget,
)

from Actions import formatBytes, formatExactBytes
from DB import FileRow

PREVIEW_LIMIT = 5000


class PurgeDialog(QDialog):
    def __init__(self, rows: list[FileRow], scopeLabel: str, parent=None):
        super().__init__(parent)
        self.rows = rows
        self.totalBytes = sum(r.size for r in rows)
        self.setWindowTitle("Purge queued files")
        self.resize(820, 560)
        layout = QVBoxLayout(self)
        self.stack = QStackedWidget()
        layout.addWidget(self.stack, 1)
        self.stack.addWidget(self.buildReviewPage(scopeLabel))
        self.stack.addWidget(self.buildConfirmPage())

        buttons = QHBoxLayout()
        self.stepLabel = QLabel("Step 1 of 2 — review")
        self.stepLabel.setObjectName("Muted")
        buttons.addWidget(self.stepLabel)
        buttons.addStretch(1)
        self.cancelButton = QPushButton("Cancel")
        self.cancelButton.clicked.connect(self.reject)
        self.backButton = QPushButton("Back")
        self.backButton.clicked.connect(lambda: self.goTo(0))
        self.nextButton = QPushButton("Continue")
        self.nextButton.setObjectName("Primary")
        self.nextButton.clicked.connect(lambda: self.goTo(1))
        self.purgeButton = QPushButton(f"Move {len(rows):,} files to Recycle Bin")
        self.purgeButton.setObjectName("Danger")
        self.purgeButton.clicked.connect(self.accept)
        for button in (self.cancelButton, self.backButton, self.nextButton, self.purgeButton):
            buttons.addWidget(button)
        layout.addLayout(buttons)
        self.goTo(0)

    def buildReviewPage(self, scopeLabel: str) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        headline = QLabel(f"{len(self.rows):,} files queued for deletion · {formatBytes(self.totalBytes)} "
                          f"({formatExactBytes(self.totalBytes)})")
        headline.setObjectName("Headline")
        layout.addWidget(headline)
        scope = QLabel(f"Scope: {scopeLabel}")
        scope.setObjectName("Muted")
        layout.addWidget(scope)
        tree = QTreeWidget()
        tree.setRootIsDecorated(False)
        tree.setUniformRowHeights(True)
        tree.setHeaderLabels(["Name", "Size (bytes)", "Folder"])
        tree.setColumnWidth(0, 300)
        tree.setColumnWidth(1, 130)
        items = []
        for row in self.rows[:PREVIEW_LIMIT]:
            item = QTreeWidgetItem([row.name, formatExactBytes(row.size), row.dirPath])
            item.setTextAlignment(1, Qt.AlignRight | Qt.AlignVCenter)
            item.setToolTip(0, row.path)
            items.append(item)
        tree.addTopLevelItems(items)
        layout.addWidget(tree, 1)
        if len(self.rows) > PREVIEW_LIMIT:
            more = QLabel(f"… and {len(self.rows) - PREVIEW_LIMIT:,} more (all are listed in the audit log).")
            more.setObjectName("Muted")
            layout.addWidget(more)
        return page

    def buildConfirmPage(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setAlignment(Qt.AlignTop)
        headline = QLabel("Confirm purge")
        headline.setObjectName("Headline")
        layout.addWidget(headline)
        info = QLabel(
            f"{len(self.rows):,} files ({formatExactBytes(self.totalBytes)}) will be sent to the Recycle Bin.\n"
            "Files on drives without a Recycle Bin (some network / removable drives) will fail safely and stay put.\n"
            "A CSV and JSON audit log will be written to %APPDATA%\\PhotoPulse\\audit.")
        info.setWordWrap(True)
        layout.addWidget(info)
        self.ackBox = QCheckBox("I reviewed the list and want to purge these files")
        layout.addWidget(self.ackBox)
        typeLabel = QLabel(f"Type the number of files ({len(self.rows)}) to enable the button:")
        typeLabel.setObjectName("Muted")
        layout.addWidget(typeLabel)
        self.countEdit = QLineEdit()
        self.countEdit.setPlaceholderText(str(len(self.rows)))
        self.countEdit.setMaximumWidth(200)
        layout.addWidget(self.countEdit)
        self.ackBox.toggled.connect(self.updateConfirmState)
        self.countEdit.textChanged.connect(self.updateConfirmState)
        return page

    def confirmed(self) -> bool:
        return self.ackBox.isChecked() and self.countEdit.text().strip().replace(",", "") == str(len(self.rows))

    def updateConfirmState(self) -> None:
        self.purgeButton.setEnabled(self.stack.currentIndex() == 1 and self.confirmed())

    def goTo(self, page: int) -> None:
        self.stack.setCurrentIndex(page)
        self.stepLabel.setText("Step 1 of 2 — review" if page == 0 else "Step 2 of 2 — confirm")
        self.backButton.setVisible(page == 1)
        self.nextButton.setVisible(page == 0)
        self.nextButton.setEnabled(bool(self.rows))
        self.purgeButton.setVisible(page == 1)
        self.updateConfirmState()
