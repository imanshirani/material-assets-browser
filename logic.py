# ==========================
# From import
# ==========================
import os
import getpass
import json

from PySide6.QtWidgets import (
    QApplication, QWidget, QLabel, QVBoxLayout, QListWidget, QProgressBar, QAbstractItemView,
    QPushButton, QFileDialog, QHBoxLayout, QMessageBox, QInputDialog,
    QListWidgetItem, QMenu, QDialog, QFormLayout, QScrollArea, QTabWidget,
    QSizePolicy, QSplitter, QLineEdit, QDockWidget, QStatusBar
)
from PySide6.QtGui import QIcon, QPixmap, QDesktopServices
from PySide6.QtCore import QSize, Qt, QTimer, QUrl

# ==========================
# Runing Inside 3Dsmax
# ==========================
def running_inside_3dsmax():
    try:
        from pymxs import runtime as rt
        return True
    except ImportError:
        return False


# ==========================
# Config Path Load & save 
# ==========================
DEFAULT_MATERIAL_ROOT = "C:/Materials/"
current_user = getpass.getuser()
CONFIG_PATH = os.path.join("C:/Users", current_user, "Material_asset_config.json").replace("\\", "/")

def load_config():
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, 'r') as f:
                return json.load(f)
        except Exception as e:
            print(f"[ERROR] Failed to load config: {e}")

    fallback_path = os.path.dirname(os.path.abspath(__file__)).replace("\\", "/")
    return {"material_root": fallback_path}

def save_config(config):
    try:
        
        config_dir = os.path.dirname(CONFIG_PATH)
        if not os.path.exists(config_dir):
            os.makedirs(config_dir, exist_ok=True)
            
        with open(CONFIG_PATH, 'w') as f:
            json.dump(config, f, indent=4)
        print(f"[SUCCESS] Config saved automatically to: {CONFIG_PATH}")
        return True
    except Exception as e:
        print(f"[ERROR] Could not save config: {e}")
        return False

# ==========================
# Material Database Load & Save 
# ==========================
def load_material_db(root_path):
    from pathlib import Path

    root = Path(root_path).resolve()
    db_path = os.path.join(root_path, "material_db.json").replace("\\", "/")
    if os.path.exists(db_path):
        try:
            with open(db_path, 'r', encoding='utf-8') as f:
                records = json.load(f)
            for record in records:
                for field in ('mat_path', 'thumbnail_path'):
                    if not record.get(field):
                        continue
                    path = Path(record[field])
                    if path.is_absolute() and not path.resolve().is_relative_to(root):
                        matches = [i for i, part in enumerate(path.parts[:-1])
                                   if part.casefold() == root.name.casefold()]
                        if matches:
                            candidate = root.joinpath(*path.parts[matches[-1] + 1:])
                            if candidate.exists() or not path.exists():
                                path = candidate
                    record[field] = (root / path).resolve().as_posix()
            return records
        except Exception as e:
            print(f"[ERROR] Could not load material DB: {e}")
    return [] 

def save_material_db(root_path, db_data):
    from pathlib import Path
    from tempfile import NamedTemporaryFile

    root = Path(root_path).resolve()
    db_path = os.path.join(root_path, "material_db.json").replace("\\", "/")
    pending = None
    try:
        records = []
        for source in db_data:
            record = dict(source)
            for field in ('mat_path', 'thumbnail_path'):
                if record.get(field):
                    path = (root / record[field]).resolve()
                    if path.is_relative_to(root):
                        record[field] = path.relative_to(root).as_posix()
            records.append(record)
        with NamedTemporaryFile(mode='w', encoding='utf-8', dir=root, delete=False) as f:
            pending = Path(f.name)
            json.dump(records, f, indent=4, ensure_ascii=False)
        pending.replace(db_path)
        print(f"[SUCCESS] Material DB saved to: {db_path}")
        return True
    except Exception as e:
        print(f"[ERROR] Could not save material DB: {e}")
        return False
    finally:
        if pending:
            pending.unlink(missing_ok=True)
    
# ==========================
# ThumbnailProgressDialog 
# ==========================
class ThumbnailProgressDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowFlags(Qt.Window | Qt.CustomizeWindowHint | Qt.WindowTitleHint | Qt.WindowStaysOnTopHint)
        self.setWindowTitle("Rendering Thumbnails")
        self.setModal(True)
        self.setFixedSize(300, 120)

        layout = QVBoxLayout()

        label = QLabel("Rendering thumbnails...\nPlease wait.")
        label.setAlignment(Qt.AlignCenter)

        self.progress = QProgressBar()
        self.progress.setRange(0, 0)  # Indeterminate (infinite loop style)
        self.progress.setTextVisible(False)
        self.progress.setStyleSheet("QProgressBar { height: 10px; } QProgressBar::chunk { background-color: #4CAF50; }")

        layout.addWidget(label)
        layout.addWidget(self.progress)
        self.setLayout(layout)

