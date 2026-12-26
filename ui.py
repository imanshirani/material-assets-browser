from logic import *
import shutil
import ctypes
from ctypes import wintypes
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
import style
from PySide6.QtCore import Qt, QSize, QDir
from PySide6.QtGui import QColor, QCursor
from PySide6.QtWidgets import QGroupBox, QSplitter, QTreeView, QLabel, QListWidgetItem
import constants
from TagManagerDialog import TagManagerDialog


def _check_filename(name):
    if not name or name.rstrip(' .') != name or any(c in '<>:"/\\|?*' or ord(c) < 32 for c in name):
        raise ValueError("Enter a valid Windows filename.")
    if Path(name).is_reserved():
        raise ValueError("This filename is reserved by Windows.")


def _move_files_without_replace(pairs):
    for source, target in pairs:
        if target.exists():
            raise FileExistsError(f"Destination already exists: {target}")
    completed = []
    try:
        for source, target in pairs:
            source.rename(target)
            completed.append((source, target))
    except OSError:
        for source, target in reversed(completed):
            target.rename(source)
        raise

try:
    from PySide6.QtGui import QFileSystemModel
except ImportError:
    from PySide6.QtWidgets import QFileSystemModel



# ==========================
# Drag & Drop — Win32 helpers (physical pixels, DPI-safe)
# ==========================
def _phys_cursor_pos():
    """Win32 physical cursor position — not affected by DPI scaling."""
    pt = wintypes.POINT()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
    return pt.x, pt.y

def _hwnd_at(phys_x, phys_y):
    return ctypes.windll.user32.WindowFromPoint(wintypes.POINT(phys_x, phys_y))

def _viewport_under_window(hwnd, viewport_handles):
    while hwnd:
        if hwnd in viewport_handles:
            return hwnd
        hwnd = ctypes.windll.user32.GetParent(hwnd)
    return None

def _screen_to_local(hwnd, phys_x, phys_y):
    """Physical screen coords → client-area coords of hwnd (DPI-safe via ScreenToClient)."""
    pt = wintypes.POINT(phys_x, phys_y)
    ctypes.windll.user32.ScreenToClient(hwnd, ctypes.byref(pt))
    return pt.x, pt.y

def _logical_cursor_pos():
    """Qt logical cursor position — used only for overlay positioning."""
    p = QCursor.pos()
    return p.x(), p.y()


# ==========================
# Drag Overlay
# ==========================
class DragOverlay(QLabel):
    """Floating label that follows cursor during a material drag."""
    def __init__(self, text, parent=None):
        super().__init__(parent)
        self.setWindowFlags(Qt.ToolTip | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setText(f"  {text}  ")
        self.setStyleSheet(
            "QLabel {"
            "  background-color: rgba(0, 178, 255, 210);"
            "  color: white;"
            "  font-weight: bold;"
            "  font-size: 11px;"
            "  padding: 6px 12px;"
            "  border-radius: 6px;"
            "}"
        )
        self.adjustSize()


# ==========================
# Draggable Material List
# ==========================
class DraggableMaterialList(QListWidget):
    """
    QListWidget with drag-to-viewport support.

    Uses QTimer polling + Win32 GetAsyncKeyState instead of grabMouse(),
    so it never blocks 3ds Max's own event loop.

    Coordinate strategy
    -------------------
    - Win32 APIs (WindowFromPoint, GetWindowRect, GetCursorPos)
      all work in PHYSICAL pixels — DPI-transparent.
    - Qt overlay uses QCursor.pos() (logical) so Qt handles scaling itself.
    - mapScreenToWorldRay receives physical viewport-local pixels,
      which is what 3ds Max expects.
    """

    DRAG_THRESHOLD = 8   # logical px before drag starts
    POLL_MS        = 16  # timer interval during drag (~60 fps)
    VK_LBUTTON     = 0x01

    def __init__(self, browser, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.browser        = browser
        self._drag_item     = None
        self._drag_start    = None   # QPoint, logical
        self._dragging      = False
        self._cursor_set    = False
        self._overlay       = None
        self._viewport_handles = {}
        self._poll          = QTimer(self)
        self._poll.timeout.connect(self._tick)

    # --- Qt mouse events — only used to START the drag ---

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            item = self.itemAt(event.pos())
            if item and "::" in str(item.data(Qt.UserRole) or ""):
                self._drag_item  = item
                self._drag_start = QCursor.pos()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_start or self._dragging:
            if self._drag_start and self._drag_item and not self._dragging:
                if (QCursor.pos() - self._drag_start).manhattanLength() > self.DRAG_THRESHOLD:
                    self._begin()
            return  # never pass to super while drag is pending or active
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if not self._dragging:
            self._drag_item  = None
            self._drag_start = None
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        if self._dragging and event.key() == Qt.Key_Escape:
            self.browser.show_status_message("Drag cancelled.", "gray")
            self._end()
        super().keyPressEvent(event)

    # --- Drag lifecycle ---

    def _begin(self):
        from pymxs import runtime as rt

        viewport = rt.viewport
        original = viewport.activeViewport
        self._viewport_handles.clear()
        try:
            for index in range(1, viewport.numViews + 1):
                viewport.activeViewport = index
                if viewport.activeViewport != index:
                    continue
                handle = int(viewport.getHWnd())
                if handle and ctypes.windll.user32.IsWindowVisible(handle):
                    self._viewport_handles[handle] = index
        finally:
            viewport.activeViewport = original
        self._dragging   = True
        self._cursor_set = True
        mat_name = self._drag_item.data(Qt.UserRole).split("::")[-1]
        self._overlay = DragOverlay(mat_name)
        lx, ly = _logical_cursor_pos()
        self._overlay.move(lx + 14, ly + 14)
        self._overlay.show()
        QApplication.setOverrideCursor(Qt.DragCopyCursor)
        self._poll.start(self.POLL_MS)

    def _tick(self):
        """
        Runs every POLL_MS ms.
        Reads Win32 async key state — works even when cursor is outside Qt.
        """
        button_held = ctypes.windll.user32.GetAsyncKeyState(self.VK_LBUTTON) & 0x8000
        if not button_held:
            px, py = _phys_cursor_pos()
            self._drop(px, py)
            self._end()
            return

        # Move overlay (Qt logical coords — let Qt handle DPI)
        lx, ly = _logical_cursor_pos()
        if self._overlay:
            self._overlay.move(lx + 14, ly + 14)

        # Update cursor shape (physical coords for accurate Win32 hit-test)
        px, py = _phys_cursor_pos()
        over_max = _viewport_under_window(_hwnd_at(px, py), self._viewport_handles)
        QApplication.changeOverrideCursor(
            Qt.DragCopyCursor if over_max else Qt.ForbiddenCursor
        )

    def _drop(self, phys_x, phys_y):
        hwnd = _viewport_under_window(_hwnd_at(phys_x, phys_y), self._viewport_handles)
        if not hwnd:
            self.browser.show_status_message(
                "Drop cancelled — cursor not over a 3ds Max viewport.", "orange"
            )
            return

        data     = self._drag_item.data(Qt.UserRole)
        mat_path, mat_name = data.split("::")
        mat_path = mat_path.replace("\\", "/")

        # Physical viewport-local coords → what mapScreenToWorldRay expects
        vp_x, vp_y = _screen_to_local(hwnd, phys_x, phys_y)
        from pymxs import runtime as rt

        viewport = rt.viewport
        original = viewport.activeViewport
        try:
            viewport.activeViewport = self._viewport_handles[hwnd]
            if int(viewport.getHWnd()) != hwnd:
                raise RuntimeError("The target viewport is no longer available.")
            self._assign(mat_path, mat_name, int(vp_x), int(vp_y))
        except Exception as error:
            self.browser.show_status_message(f"Drop failed: {error}", "red")
        finally:
            viewport.activeViewport = original

    def _assign(self, mat_path, mat_name, vp_x, vp_y):
        try:
            from pymxs import runtime as rt
            ms = f'''(
                -- Load material
                local lib = loadTempMaterialLibrary @"{mat_path}"
                local theMat = undefined
                for i = 1 to lib.count do (
                    if lib[i].name == "{mat_name}" then ( theMat = lib[i]; exit )
                )
                if theMat == undefined then (
                    "MAT_NOT_FOUND"
                ) else (
                    local ray = mapScreenToWorldRay [{vp_x}, {vp_y}]
                    if ray == undefined then (
                        "NO_RAY"
                    ) else (
                        -- Per-object ray test: avoids intersectRayScene format issues
                        local closest = undefined
                        local closestDist = 1e30
                        for obj in geometry do (
                            try (
                                local h = intersectRay obj ray
                                if h != undefined then (
                                    local d = distance ray.pos h.pos
                                    if d < closestDist then (
                                        closestDist = d
                                        closest = obj
                                    )
                                )
                            ) catch ()
                        )
                        if closest != undefined then (
                            closest.material = theMat
                            closest.name
                        ) else (
                            "NO_HIT"
                        )
                    )
                )
            )'''
            result = rt.execute(ms)
            msgs = {
                "MAT_NOT_FOUND": (f"Material '{mat_name}' not found in file.", "red"),
                "NO_RAY":        ("Could not build a ray — make sure a viewport is active.", "red"),
                "NO_HIT":        ("No mesh under cursor — drop directly onto a visible object.", "orange"),
            }
            if result in msgs:
                self.browser.show_status_message(*msgs[result])
            else:
                self.browser.show_status_message(f"Assigned '{mat_name}' to '{result}'", "green")
        except Exception as e:
            self.browser.show_status_message(f"Drop failed: {e}", "red")
            print(f"[ERROR] drag-drop assign: {e}")

    def _end(self):
        self._poll.stop()
        if self._overlay:
            self._overlay.close()
            self._overlay = None
        if self._cursor_set:
            QApplication.restoreOverrideCursor()
            self._cursor_set = False
        self._dragging   = False
        self._drag_item  = None
        self._drag_start = None


# ==========================
# Main Asset Browser
# ==========================
class AssetBrowserWidget(QWidget):
    def __init__(self):              
        super().__init__()
        self.setStyleSheet(style.MAIN_STYLE)
        self.setMinimumSize(800, 600)

        import os, inspect
        from collections import deque

        # Thumbnail queue
        self.thumbnail_queue = deque()
        self.thumbnail_running = False
        self.thumbnail_processing = False
        self.thumbnail_failed = False
        self.active_thumbnail_jobs = set()
        self.render_queue = deque()
        self.is_rendering = False
        self.material_class_cache = {}
        
        self.config = load_config()
        self.active_render_engine = self.detect_active_render_engine()        
        self.root_path = self.config.get("material_root", constants.DEFAULT_MATERIAL_ROOT)
        self.current_path = self.root_path

        # ---Main Layout---
        self.main_layout = QVBoxLayout(self)
        self.main_layout.setContentsMargins(8, 8, 8, 8)
        self.main_layout.setSpacing(10)

        # ---(System Info)---
        self.group_info = QGroupBox("System Info")
        self.group_info.setFixedHeight(70) 
        
        self.header_layout = QHBoxLayout(self.group_info)
        self.header_layout.setContentsMargins(15, 0, 15, 10)

        # Left Side
        self.info_v_layout = QVBoxLayout()
        self.info_v_layout.setSpacing(2)
        
        self.app_title = QLabel(constants.PRODUCT_NAME)
        self.app_title.setObjectName("SystemInfoLabel")        
        self.app_version = QLabel(f"Version: {constants.VERSION}")
        self.app_version.setObjectName("VersionLabel")        
        self.info_v_layout.addWidget(self.app_title)
        self.info_v_layout.addWidget(self.app_version)
        self.header_layout.addLayout(self.info_v_layout)
        
        self.header_layout.addStretch()

        
        self.btn_settings_header = QPushButton("  Settings / About")
        self.btn_settings_header.setObjectName("HeaderSettingsBtn") 
        current_dir = os.path.dirname(inspect.getfile(inspect.currentframe()))
        self.icon_path = os.path.join(current_dir, "etc", "icon").replace("\\", "/")
        
        settings_icon = QIcon(os.path.join(self.icon_path, "settins.ico"))
        self.btn_settings_header.setIcon(settings_icon)
        self.btn_settings_header.setFixedSize(140, 40)
        self.btn_settings_header.setCursor(Qt.PointingHandCursor)
        self.btn_settings_header.clicked.connect(self.open_settings)
        
        self.header_layout.addWidget(self.btn_settings_header)
        self.main_layout.addWidget(self.group_info)
        
        #PBR PATH
        #self.pbr_output_path = os.path.join(self.root_path, "PBR Material", "pbr_library.mat")
        #os.makedirs(os.path.dirname(self.pbr_output_path), exist_ok=True)
        
        # Path to local icon folder (robust for inside Max)
        current_dir = os.path.dirname(inspect.getfile(inspect.currentframe()))
        self.icon_path = os.path.join(current_dir, "etc", "icon")
        self.icon_path = self.icon_path.replace("\\", "/")
        print("[DEBUG] Icon path:", self.icon_path)
        print("[DEBUG] Folder exists:", os.path.exists(self.icon_path))

        # --- Toolbar buttons ---
        #Back To home Icon 
        self.btn_up = QPushButton()
        up_icon = QIcon(os.path.join(self.icon_path, "up.ico"))
        if up_icon.isNull():
            print("[DEBUG] up.png icon is NULL fallback to text")
            self.btn_up.setText("Back To Folder")
        else:
            self.btn_up.setIcon(up_icon)
        self.btn_up.setToolTip("Go Up")
        self.btn_up.setIconSize(QSize(18, 18))
        self.btn_up.setFixedSize(32, 32)
        self.btn_up.clicked.connect(self.navigate_up)

        #New Folder Icon
        self.btn_new_folder = QPushButton()
        folder_icon = QIcon(os.path.join(self.icon_path, "folder.ico"))
        if folder_icon.isNull():
            print("[DEBUG] folder.png icon is NULL fallback to text")
            self.btn_new_folder.setText("New Folder")
        else:
            self.btn_new_folder.setIcon(folder_icon)
        self.btn_new_folder.setToolTip("New Folder")
        self.btn_new_folder.setIconSize(QSize(18, 18))
        self.btn_new_folder.setFixedSize(32, 32)
        self.btn_new_folder.clicked.connect(self.create_folder)
        
        # Generate Matcap Icon
        self.btn_generate_matcap = QPushButton()
        matcap_icon = QIcon(os.path.join(self.icon_path, "matcap.ico")) # matcap.ico
        if matcap_icon.isNull():
            print("[DEBUG] matcap.ico icon is NULL fallback to text")
            self.btn_generate_matcap.setText("Generate Matcap")
        else:
            self.btn_generate_matcap.setIcon(matcap_icon)
        self.btn_generate_matcap.setToolTip("Generate Matcap from selected image(s)") # tooltip updated
        self.btn_generate_matcap.setIconSize(QSize(18, 18))
        self.btn_generate_matcap.setFixedSize(32, 32)
        self.btn_generate_matcap.clicked.connect(self.generate_matcaps_from_images) # <-- NEW METHOD

        #Refresh Icon
        self.btn_refresh = QPushButton()
        refresh_icon = QIcon(os.path.join(self.icon_path, "refresh.ico"))
        if refresh_icon.isNull():
            print("[DEBUG] refresh.png icon is NULL fallback to text")
            self.btn_refresh.setText("Refresh")
        else:
            self.btn_refresh.setIcon(refresh_icon)
        self.btn_refresh.setToolTip("Refresh")
        self.btn_refresh.setIconSize(QSize(18, 18))
        self.btn_refresh.setFixedSize(32, 32)
        self.btn_refresh.clicked.connect(lambda: (self.build_cache(force_rescan=True), self.load_folder(self.current_path)))

        #Settin Icon
        self.btn_settings = QPushButton()
        settings_icon = QIcon(os.path.join(self.icon_path, "settins.ico"))
        if settings_icon.isNull():
            print("[DEBUG] settings.png icon is NULL fallback to text")
            self.btn_settings.setText("Setting")
        else:
            self.btn_settings.setIcon(settings_icon)
        self.btn_settings.setToolTip("Settings")
        self.btn_settings.setIconSize(QSize(18, 18))
        self.btn_settings.setFixedSize(32, 32)
        self.btn_settings.clicked.connect(self.open_settings)
        
        # Assign to objects Icon
        self.btn_assign = QPushButton()
        assign_icon = QIcon(os.path.join(self.icon_path, "assign.ico"))
        if assign_icon.isNull():
            print("[DEBUG] assign.ico icon is NULL fallback to text")
            self.btn_assign.setText("Assign To Object")  # If no icon, use text
        else:
            self.btn_assign.setIcon(assign_icon)
        self.btn_assign.setToolTip("Assign selected material to selected objects")
        self.btn_assign.setIconSize(QSize(18, 18))
        self.btn_assign.setFixedSize(32, 32)
        self.btn_assign.clicked.connect(self.assign_selected_material)
        
        # ==========================
        # Toggle Tree Icon 
        # ==========================
        self.btn_toggle_tree = QPushButton()
        tree_icon = QIcon(os.path.join(self.icon_path, "tree.ico"))
        if tree_icon.isNull():
            self.btn_toggle_tree.setText("Tree View")  # If no icon, use text
        else:
            self.btn_toggle_tree.setIcon(tree_icon)
        self.btn_toggle_tree.setToolTip("Toggle Folder Tree")
        self.btn_toggle_tree.setIconSize(QSize(18, 18))
        self.btn_toggle_tree.setFixedSize(32, 32)
        self.btn_toggle_tree.setCheckable(True)
        self.btn_toggle_tree.setChecked(True)
        self.btn_toggle_tree.clicked.connect(self.toggle_tree_view)

        # Navigation buttons layout
        self.group_tools = QGroupBox("Navigation & Tools")
        self.group_tools.setFixedHeight(60) 
        tools_layout = QVBoxLayout(self.group_tools)
        tools_layout.setContentsMargins(15, 0, 15, 10)
        tools_layout.setSpacing(8)

        top_tools_layout = QHBoxLayout()
        top_tools_layout.setSpacing(6)
        top_tools_layout.addWidget(self.btn_toggle_tree)
        top_tools_layout.addWidget(self.btn_up)
        top_tools_layout.addWidget(self.btn_new_folder)
        top_tools_layout.addWidget(self.btn_refresh)
        top_tools_layout.addWidget(self.btn_generate_matcap)
        top_tools_layout.addWidget(self.btn_assign)
        top_tools_layout.addStretch()

        # --- Path bar ---
        self.path_display = QLineEdit()
        self.path_display.setReadOnly(True)  
        self.path_display.setStyleSheet(style.MAIN_STYLE)      
        clean_path = self.current_path.replace("\\", "/")
        self.path_display.setText(clean_path)
        print("[DEBUG] current_path before display:", self.current_path)
        

        # --- Search bar ---
        self.search_bar = QLineEdit()
        self.search_bar.setPlaceholderText("Search materials...")
        self.search_bar.textChanged.connect(self.filter_items)
        tools_layout.addLayout(top_tools_layout)
        self.main_layout.addWidget(self.group_tools)

        # --- Main asset list ---
        self.asset_list = DraggableMaterialList(self)
        self.asset_list.setViewMode(QListWidget.IconMode)
        self.asset_list.setGridSize(QSize(180, 260))
        self.asset_list.setIconSize(QSize(150, 140))
        self.asset_list.setSpacing(8)
        self.asset_list.setWordWrap(True)
        self.asset_list.setResizeMode(QListWidget.Adjust) 
        self.asset_list.setMovement(QListWidget.Static)

        
        self.asset_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.asset_list.customContextMenuRequested.connect(self.show_context_menu)
        self.asset_list.itemDoubleClicked.connect(self.handle_double_click)
        self.asset_list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.asset_list.setSelectionBehavior(QAbstractItemView.SelectItems)
        self.asset_list.setDragEnabled(False)
        
        self.asset_list.setDragEnabled(False)
        self.asset_list.setAcceptDrops(False)
        self.asset_list.setStyleSheet(""" ... """)

        def format_item_label(text):
            return f'<div style="color:#ddd; font-size:11px; font-family:Segoe UI, sans-serif; text-align:center; padding-top:4px;">{text}</div>'
        self.format_item_label = format_item_label

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(self.asset_list)

        # ==========================
        # Tree View Setup 
        # ==========================
        self.file_model = QFileSystemModel()
        self.file_model.setRootPath(self.root_path)
        self.file_model.setFilter(QDir.NoDotAndDotDot | QDir.AllDirs) 

        self.tree_view = QTreeView()
        self.tree_view.setModel(self.file_model)
        self.tree_view.setRootIndex(self.file_model.index(self.root_path))
        
        # hide columns
        self.tree_view.setColumnHidden(1, True) 
        self.tree_view.setColumnHidden(2, True) 
        self.tree_view.setColumnHidden(3, True) 
        self.tree_view.setHeaderHidden(True)
        
        
        self.tree_view.setStyleSheet(f"background-color: {style.C_BG_PANEL}; color: {style.C_TEXT_MAIN}; border: 1px solid {style.C_BORDER};")
        self.tree_view.clicked.connect(self.on_tree_clicked)

        
        self.splitter = QSplitter(Qt.Horizontal)
        self.splitter.addWidget(self.tree_view)
        self.splitter.addWidget(scroll)
        self.splitter.setSizes([200, 600]) 
        # ==========================


        self.status_label = QLabel("Ready")
        self.status_label.setFixedHeight(25)
        self.show_status_message(f"Active Render Engine: {self.active_render_engine.upper()}", "green")
        self.status_label.setStyleSheet("color: gray; font-style: italic; padding: 4px;")
        
        # --- Render Engines Lib Class ---
        self.allowed_classes = {
            "octane": [
                "Clipping_material","Composite_material","Diffuse_layer","Diffuse_material","Glossy_material",
                "Hair_material","Layer_group","Layered_material","Material_Selector","Material_layer_switch",
                "Material_switch","Metallic_layer","Metallic_material","Mix_material","Portal_material",
                "Shadow_catcher_material","Sheen_layer","Specular_layer","Specular_material","Std_Surface_Mtl",
                "Toon_material","Universal_material",
                "0x3c35fce_0x20870143","0x3c35fce_0x20870142","0xd8968d8_0x3bd40f96",
                "0x3c35fce_0x2087014b","0x3c35fce_0x2087014d","0x3c35fce_0x20870149",
                "0x7ec72364_0x42803548","0x3c35fce_0x20870141","0x1b4a51da_0x797b5e17",
                "0x3c35fce_0x2087013f","0x3c35fce_0x20870144","0x3c35fce_0x2087014e",
                "physicalmaterial", "standard", "MaterialX_Material", "OpenPBR_Material", "materialx material", "materialxmat" #<-- Add these
            ],            
            "redshift": [
                "RS_Car_Paint", "RS_Contour", "RS_Hair", "RS_Incandescent", "RS_Material",
                "RS_Material_Blender", "RS_Material_Output", "RS_Material_Switch", "RS_OpenPBR_Material",
                "RS_OSL_Material", "RS_Principled_Hair", "RS_Random_Material_Switch", "RS_Ray_Switch_Material",
                "RS_Skin", "RS_Sprite", "RS_SSS", "RS_Standard_Material", "RS_Standard_Volume", "RS_Store_Color_To_AOV",
                "physicalmaterial", "standard" # <-- Add these 
            ],
            "arnold": [
                "ai_standard_surface", "ai_car_paint", "ai_standard_hair",
                "ai_standard_volume", "ai_skin", "ai_shadow_mat",
                "ai_wireframe", "ai_flat", "ai_layer_shader", "ai_mix_shader",
                "standard_surface", "aistandard", "aistandardsurface",
                "physicalmaterial", "standard" # <-- Add these
            ],
            "cycles": ["Cycles_Principled", "physicalmaterial", "standard"],
            "fstorm": [
                "FStormLightMat", "FStorm", "FStormMixMat","FStormOverrideMat", "FStormPortal",
                "FStormProjectMat", "FStormSwitchMat", "FStormVolumeMat",
                "physicalmaterial", "standard" # <-- Add these 
            ],
            "vray": [
                "VRay2SidedMtl", "VRayALSurfaceMtl", "VRayBlendMtl", 
                "VRayBumpMtl", "VRayCarPaintMtl", "VRayCarPaintMtl2", "VRayFastSSS2", 
                "VRayFlakesMtl", "VRayFlakesMtl2", "VRayHairNextMtl", "VRayLightMtl", 
                "VRayMDLMtl", "VRayMtl", "VRayMtlWrapper", "VRayOSLMtl", "VRayPluginNodeMtl", 
                "VRayPointParticleMtl", "VRayScannedMtl", "VRayScatterVolume", "VRayStochasticFlakesMtl",
                "physicalmaterial", "standard" # <-- Add these 
            ],
            "corona": [
                "CoronaPhysicalMtl", "CoronaHairMtl", "CoronaLayeredMtl",
                "CoronaLegacyMtl", "CoronaLightMtl", "CoronaRaySwitchMtl", "CoronaScannedMtl",
                "CoronaSelectMtl", "CoronaShadowCatcherMtl","CoronaSkinMtl",
                "physicalmaterial", "standard" # <-- Add these 
            ],
            "other": [
                "physicalmaterial", "standard", "raytrace", "architectural", 
                "MaterialX_Material", "OpenPBR_Material", "materialx material", "materialxmat"
            ]}
            

        
        
       
        # --- Main layout ---
        self.main_layout.addWidget(self.path_display)
        self.main_layout.addWidget(self.search_bar)
        #self.main_layout.addWidget(scroll)
        self.main_layout.addWidget(self.splitter, 1)
        self.main_layout.addWidget(self.status_label)
        # --- loaderunit ---
        from loader_utils import BatchLoader
        self.loader = BatchLoader(self, items_per_page=10)
        self.asset_list.verticalScrollBar().valueChanged.connect(self.handle_lazy_scroll)
        
        # --- cache search ---
        self.material_cache = []
        self.build_cache() 

        self.setLayout(self.main_layout)
        self.load_folder(self.current_path)
# ==========================
# Tree View Controls
# ========================== 
    def toggle_tree_view(self):
        if self.tree_view.isVisible():
            self.tree_view.hide()
        else:
            self.tree_view.show()

    def on_tree_clicked(self, index):
        path = self.file_model.filePath(index)
        if os.path.isdir(path):
            self.load_folder(path)

# ==========================
# Detect Render Engine
# ========================== 
    def detect_active_render_engine(self):
        try:
            from pymxs import runtime as rt
            engine = str(rt.renderers.current).lower()
            print(f"[DEBUG] Active Render Engine: {engine}")

            # detect engine
            if "octane" in engine:
                return "octane"
            elif "redshift" in engine:
                return "redshift"
            elif "fstorm" in engine:
                return "fstorm"
            elif "arnold" in engine:
                return "arnold"
            elif "cycles" in engine:
                return "cycles"
            elif "v_ray" in engine:
                return "vray"
            elif "corona" in engine:
                return "corona"
            else:
                return "other"
                

        except Exception as e:
            print(f"[ERROR] Failed to detect render engine: {e}")
            return "other"
        
        
# ==========================
# Build Material Cache
# ========================== 
    def build_cache(self, force_rescan=False):
        from logic import load_material_db, save_material_db
        import os
        
        self.show_status_message("Checking material database...", "orange")
        
        # check Json if exist
        loaded_db = load_material_db(self.root_path)
        if not force_rescan:
            if loaded_db and len(loaded_db) > 0:
                self.material_cache = loaded_db
                self.show_status_message(f"Loaded {len(self.material_cache)} materials from cache.", "green")
                return
            
        self.show_status_message("Scanning folders and building database... Please wait.", "orange")
        self.material_cache = []
        old_tags = {(Path(item['mat_path']), item['name']): item.get('tags', [])
                    for item in loaded_db}
        
        try:
            for root, dirs, files in os.walk(self.root_path):
                for file in files:
                    if file.lower().endswith(".mat"):
                        mat_name = os.path.splitext(file)[0]
                        mat_path = os.path.join(root, file).replace("\\", "/")
                        thumbnail_path = os.path.join(root, f"{mat_name}.jpg").replace("\\", "/")
                        
                        
                        existing_tags = old_tags.get((Path(mat_path), mat_name), [])

                        self.material_cache.append({
                            "name": mat_name,
                            "lower_name": mat_name.lower(),
                            "mat_path": mat_path,
                            "thumbnail_path": thumbnail_path,
                            "tags": existing_tags
                        })
            
            save_material_db(self.root_path, self.material_cache)
            self.show_status_message(f"Database built and saved: {len(self.material_cache)} materials.", "green")
            
        except Exception as e:
            print(f"[ERROR] Failed to build cache: {e}")

    def update_cached_paths(self, source, target=None, *, material_name=None, old_name=None):
        source = Path(source).resolve()
        target = Path(target).resolve() if target is not None else None
        updated = []
        for item in self.material_cache:
            path = Path(item['mat_path']).resolve()
            if not path.is_relative_to(source) or (old_name is not None and item['name'] != old_name):
                updated.append(item)
                continue
            if target is None:
                continue
            new_path = target / path.relative_to(source)
            name = material_name or item['name']
            updated.append({**item, 'name': name, 'lower_name': name.lower(),
                            'mat_path': new_path.as_posix(),
                            'thumbnail_path': new_path.with_name(f'{name}.jpg').as_posix()})
        self.material_cache = updated
        self.material_class_cache.clear()
        if not save_material_db(self.root_path, updated):
            self.log_status("Could not save the updated material database.", "error")

# ==========================
# Material class allowed
# ========================== 
    def is_material_class_allowed(self, mat, engine=None):
        try:
            from pymxs import runtime as rt
            engine = engine or self.active_render_engine.lower()
            mat_class_obj = rt.classOf(mat)
            mat_class = str(mat_class_obj.name).lower() if hasattr(mat_class_obj, "name") else str(mat_class_obj).lower()
            allowed = [cls.lower() for cls in self.allowed_classes.get(engine, [])]

            if engine == "arnold":
                return any(cls in mat_class for cls in allowed)
            else:
                return mat_class in allowed

        except Exception as e:
            print(f"[FILTER ERROR] Failed to check material class: {e}")
            return False

# ==========================
# show status message
# ========================== 
    def show_status_message(self, message: str, color: str = "black"):
        self.status_label.setText(message)
        self.status_label.setStyleSheet(f"color: {color}; font-style: italic; padding: 4px;")
     
# ==========================
# update status message
# ========================== 
    def update_status_message(self, message, color="gray", duration=3000):
        self.status_label.setText(message)
        self.status_label.setStyleSheet(f"color: {color}; font-style: italic;")

        # Back to Ready After s
        QTimer.singleShot(duration, lambda: self.status_label.setText("Ready"))
            
        
# ==========================
# Assign with Butten 
# ==========================
    def assign_selected_material(self):
        selected_item = self.asset_list.currentItem()
        if not selected_item:
            self.show_status_message("No item selected.", "red")
            return

        path = selected_item.data(Qt.UserRole)
        if not path or "::" not in path:
            self.show_status_message("Selected item is not a material.", "red")
            return

        try:
            mat_path, mat_name = path.split("::")
            mat_path = mat_path.replace("\\", "/")
            self.assign_material_to_selection(mat_path, mat_name)
            self.show_status_message(f"Assigned '{mat_name}' to selected object(s).", "green")
        except Exception as e:
            QMessageBox.critical(self, "Error", f"Failed to assign material:\n{e}")  
# ==========================
# Assign with select  Object
# ==========================
    def assign_material_to_selection(self, mat_path, mat_name):
        from pymxs import runtime as rt

        library = rt.loadTempMaterialLibrary(mat_path)
        material = next((entry for entry in library if entry.name == mat_name), None) if library else None
        if material is None:
            raise RuntimeError(f"Material '{mat_name}' was not found in {mat_path}.")
        nodes = list(rt.selection)
        if not nodes:
            raise RuntimeError("Select at least one scene object.")
        for node in nodes:
            node.material = material


# ==========================
# Update Card Selection
# ==========================
    def update_card_selection(self):
        
        for i in range(self.asset_list.count()):
            item = self.asset_list.item(i)
            card = self.asset_list.itemWidget(item)
            if card:
                
                is_selected = item.isSelected()
                card.setProperty("selected", "true" if is_selected else "false")
                card.style().unpolish(card)
                card.style().polish(card)        
# ==========================
# Move selected materials to folder (multi-material safe)
# ==========================
    def move_selected_materials_to_folder(self):
        items = self.asset_list.selectedItems()
        if not items:
            return
        destination = self.select_material_destination()
        if destination is None:
            return

        errors = []
        for item in items:
            data = item.data(Qt.UserRole)
            if not data or "::" not in data:
                continue
            source_path, name = data.split("::", 1)
            try:
                self.move_material_files(source_path, name, destination)
            except (OSError, ValueError) as error:
                errors.append(str(error))
        self.load_folder(self.current_path)
        if errors:
            QMessageBox.warning(self, "Some materials could not be moved", "\n".join(errors))

    def select_material_destination(self):
        selected = QFileDialog.getExistingDirectory(self, "Select Destination Folder", self.root_path)
        if not selected:
            return None
        destination = Path(selected).resolve()
        if not destination.is_relative_to(Path(self.root_path).resolve()):
            QMessageBox.warning(self, "Invalid Destination", "You can only move items inside the material root folder.")
            return None
        return destination

    def move_material_files(self, source_path, name, destination):
        _check_filename(name)
        source = Path(source_path)
        root = Path(self.root_path).resolve()
        if not source.resolve().is_relative_to(root) or not destination.resolve().is_relative_to(root):
            raise ValueError("Materials can only be moved within the material root folder.")
        self.ensure_no_active_thumbnail(source)
        target = destination / f"{name}.mat"
        if source.resolve() == target.resolve():
            return
        preview = source.with_name(f"{name}.jpg")
        new_preview = target.with_suffix(".jpg")
        if new_preview.exists():
            raise FileExistsError(f"Destination already exists: {new_preview}")
        pairs = [(source, target)]
        if preview.is_file():
            pairs.append((preview, new_preview))
        _move_files_without_replace(pairs)
        self.update_cached_paths(source, target, material_name=name)

    def move_material_to_folder(self, path):
        source, name = path.split("::", 1)
        destination = self.select_material_destination()
        if destination is None:
            return
        try:
            self.move_material_files(source, name, destination)
            self.load_folder(self.current_path)
        except (OSError, ValueError) as error:
            QMessageBox.critical(self, "Move Material", str(error))

    def ensure_no_active_thumbnail(self, path):
        source = Path(path).resolve()
        if any(Path(material_path).resolve().is_relative_to(source)
               for material_path, _ in self.active_thumbnail_jobs):
            raise OSError("Wait for the current thumbnail render to finish before changing this file or folder.")

    @staticmethod
    def is_arnold_material(mat):
        try:
            from pymxs import runtime as rt
            cat = rt.getPluginCategory(rt.classOf(mat))
            return "arnold" in cat.lower()
        except:
            return False
    
# ==========================
# generate thumbnail
# ==========================
    def thumbnail_scene_for(self, class_name):
        if class_name.startswith("cycles_"):
            return "Cycles.max"
        for engine, filename in (
            ("octane", "Octane.max"), ("redshift", "RedShift.max"), ("fstorm", "FStorm.max"),
            ("corona", "Corona.max"), ("vray", "Vray.max"), ("arnold", "Arnold.max"),
        ):
            native_classes = (token.lower() for token in self.allowed_classes.get(engine, [])
                              if token.lower() not in ("physicalmaterial", "standard"))
            if any(token in class_name for token in native_classes):
                return filename
        return "Scanline.max"

    def thumbnail_scene_for_job(self, rt, mat_path, mat_name):
        library = rt.loadTempMaterialLibrary(mat_path)
        material = next((entry for entry in library if entry.name == mat_name), None) if library else None
        if material is None:
            raise RuntimeError(f"Material '{mat_name}' was not found in {mat_path}.")
        return self.thumbnail_scene_for(str(rt.classOf(material)).lower())

    def generate_thumbnail(self, mat_path, mat_name, callback=None):
        try:
            from pymxs import runtime as rt
            from octane_thumbnails import start_batch

            filename = self.thumbnail_scene_for_job(rt, mat_path, mat_name)
            scene = Path(__file__).resolve().parent / "etc" / "3dfile" / filename
            if not scene.is_file():
                raise FileNotFoundError(f"Thumbnail scene was not found: {scene}")
            jobs = [(mat_path, mat_name)]
            for path, name in self.thumbnail_queue:
                try:
                    if self.thumbnail_scene_for_job(rt, path, name) != filename:
                        break
                except Exception:
                    break
                jobs.append((path, name))

            executable = Path(rt.getDir(rt.Name("maxroot"))) / "3dsmaxbatch.exe"
            start_batch(executable, scene, jobs, self.finish_thumbnail_batch)
            self.active_thumbnail_jobs.update(jobs)
            for _ in jobs[1:]:
                self.thumbnail_queue.popleft()
            self.status_label.setText(f"Rendering {len(jobs)} thumbnail(s) with {scene.stem}...")
        except Exception as error:
            self.thumbnail_failed = True
            self.log_status(f"Thumbnail generation failed: {error}", "error")
            self.process_next_thumbnail()

    def finish_thumbnail_batch(self, report):
        self.active_thumbnail_jobs.clear()
        for path in report["completed"]:
            self.log_status(f"Thumbnail rendered at: {path}")
        for name, reason in report["failed"]:
            self.log_status(f"Thumbnail for '{name}' failed: {reason}", "error")
        if report.get("error"):
            self.log_status(f"Thumbnail batch failed: {report['error']}", "error")
        self.thumbnail_failed |= bool(report["failed"] or report.get("error"))
        self.process_next_thumbnail()

# ==========================
# Generate Matcaps From Images
# ==========================
    def generate_matcaps_from_images(self):
        from PySide6.QtWidgets import QFileDialog, QMessageBox
        import os
        import shutil # Import the shutil module for file operations
        from pymxs import runtime as rt # Ensure pymxs.runtime is imported

        if not running_inside_3dsmax():
            QMessageBox.critical(self, "Error", "This function must be run inside 3ds Max.")
            return

        # --- UPDATED CHECK: Ensure Scanline is the active renderer ---
        try:
            # Get the class name of the current renderer
            current_renderer_class_name = str(rt.classof(rt.renderers.current))
            
            # Check if "Default_Scanline_Renderer" is part of the renderer's class name
            # This makes sure the Matcap generation only works with Scanline.
            if "Default_Scanline_Renderer" not in current_renderer_class_name:
                QMessageBox.warning(self, "Warning", "Please set Scanline as the active production renderer to generate Matcaps.")
                return # Stop the function execution if Scanline is not active
        except Exception as e:
            QMessageBox.critical(self, "Error", f"Could not check active renderer: {e}\n"
                                 "Please ensure 3ds Max is running and PyMXS is correctly configured.")
            return
        # --- END UPDATED CHECK ---

        image_paths, _ = QFileDialog.getOpenFileNames(
            self, "Select Matcap Image(s)", self.current_path, "Images (*.jpg *.jpeg *.png *.bmp *.tif *.exr)"
        )
        if not image_paths:
            return

        try:
            # --- START MODIFICATION ---
            # Get the base material root path from the config (JSON)
            # Use DEFAULT_MATERIAL_ROOT as a fallback if "material_root" is not found in config
            base_material_root = self.config.get("material_root", DEFAULT_MATERIAL_ROOT)
            
            # Define the final output directory for Matcaps as a subfolder within material_root
            matcap_output_dir = os.path.join(base_material_root, "MatCap")
            # --- END MODIFICATION ---

        except Exception as e:
            self.log_status(f"[ERROR] Could not determine material root or construct Matcap path: {e}", "error")
            QMessageBox.critical(self, "Error", f"Could not determine material root or construct Matcap path.\n{e}")
            return
        
        # --- DEBUGGING PRINT STATEMENT ---
        print(f"[DEBUG] Calculated MatCap Output Directory: {matcap_output_dir}")
        # --- END DEBUGGING PRINT STATEMENT ---

        # Create the final MatCap output directory if it does not exist
        try:
            # Ensure the full path exists, including intermediate directories
            os.makedirs(matcap_output_dir, exist_ok=True)
            self.log_status(f"Ensured MatCap output directory exists: {matcap_output_dir}")
        except Exception as e:
            self.log_status(f"[ERROR] Could not create MatCap output directory: {e}", "error")
            QMessageBox.critical(self, "Error", f"Could not create MatCap output directory: {matcap_output_dir}\n{e}")
            return
            
        matcap_output_dir = matcap_output_dir.replace("\\", "/")

        try:
            max_install_root = str(rt.getDir(rt.name("maxroot")))
            osl_dir = os.path.join(max_install_root, "OSL").replace("\\", "/")
        except Exception as e:
            self.log_status(f"[ERROR] Could not determine 3ds Max OSL directory: {e}", "error")
            QMessageBox.critical(self, "Error", f"Could not determine 3ds Max OSL directory using rt.getDir #maxroot.\n{e}")
            return
            
        matcap_osl = os.path.join(osl_dir, "MatCapUV.osl").replace("\\", "/")
        bitmap_osl = os.path.join(osl_dir, "OSLBitmap2.osl").replace("\\", "/")

        if not os.path.exists(matcap_osl):
            QMessageBox.critical(self, "Error", f"MatCapUV.osl not found at: {matcap_osl}. Please ensure 3ds Max OSL files are installed correctly.")
            return
        if not os.path.exists(bitmap_osl):
            QMessageBox.critical(self, "Error", f"OSLBitmap2.osl not found at: {bitmap_osl}. Please ensure 3ds Max OSL files are installed correctly.")
            return

        for image_path in image_paths:
            image_name = os.path.splitext(os.path.basename(image_path))[0]
            mat_name = f"Matcap_{image_name}"
            
            copied_image_filename = os.path.basename(image_path)
            copied_image_path = os.path.join(matcap_output_dir, copied_image_filename)

            try:
                shutil.copy2(image_path, copied_image_path)
                self.log_status(f"Copied image '{copied_image_filename}' to '{matcap_output_dir}'")
            except Exception as e:
                self.log_status(f"[ERROR] Could not copy image '{image_path}': {e}", "error")
                QMessageBox.critical(self, "Image Copy Error", f"Failed to copy image '{image_name}':\n{e}")
                continue

            mat_path = os.path.join(matcap_output_dir, f"{mat_name}.mat").replace("\\", "/") 

            mat_path_escaped = mat_path.replace("\\", "\\\\")
            copied_image_path_escaped = copied_image_path.replace("\\", "\\\\")
            matcap_osl_escaped = matcap_osl.replace("\\", "\\\\")
            bitmap_osl_escaped = bitmap_osl.replace("\\", "\\\\")

            ms_code = f'''
                try(
                    local physMat = PhysicalMaterial()
                    physMat.name = "{mat_name}"
                    
                    physMat.base_color = (color 0 0 0)
                    physMat.emit_color = (color 255 255 255)

                    local uvwMatCap = OSLMap()
                    uvwMatCap.OSLPath = @"{matcap_osl_escaped}"

                    local bitmapLookup = OSLMap()
                    bitmapLookup.OSLPath = @"{bitmap_osl_escaped}"
                    bitmapLookup.Filename = @"{copied_image_path_escaped}"
                    bitmapLookup.Pos_map = uvwMatCap

                    physMat.emit_color_map = bitmapLookup

                    local lib = MaterialLibrary()
                    append lib physMat
                    saveTempMaterialLibrary lib @"{mat_path_escaped}"
                    "SUCCESS"
                ) catch (err) (
                    format "[ERROR] %\n" (getCurrentException())
                    "ERROR"
                )
            '''
            
            try:
                result = rt.execute(ms_code)
                if result == "SUCCESS":
                    self.enqueue_thumbnail(mat_path, mat_name)
                else:
                    QMessageBox.critical(self, "Material Creation Error", f"Failed to generate Matcap for {image_name}.\nMaxScript reported an error.")
            except Exception as e:
                print(f"[ERROR] MaxScript execution failed: {e}")
                QMessageBox.critical(self, "Render Error", f"Failed to generate Matcap for {image_name}.\nPython execution error: {e}")
            
        self.load_folder(matcap_output_dir)

# ==========================
# MaterialX Folder 
# ==========================
    def is_materialx_folder(self, folder_path):
        """
        Correctly checks if a folder contains any file with the .mtlx extension.
        """
        if not os.path.isdir(folder_path):
            return False
        try:
            # Check every file in the directory
            for filename in os.listdir(folder_path):
                # If any file, converted to lowercase, ends with ".mtlx"
                if filename.lower().endswith(".mtlx"):
                    # Immediately return True and stop searching.
                    return True
        except OSError as e:
            # Handle potential errors like permission denied
            print(f"Could not read directory {folder_path}: {e}")
            return False
            
        # If the loop finishes without finding any .mtlx file
        return False
# ==========================
# Create MaterialX From .mtlx
# ==========================
    def create_materialx_from_file(self, mtlx_path):
        """
        Creates a .mat library file from a single .mtlx file.
        The .mat file is saved in the same directory.
        """
        import os
        from pymxs import runtime as rt
        from PySide6.QtWidgets import QMessageBox

        try:
            # --- 1. Prepare Paths and Names ---
            file_dir = os.path.dirname(mtlx_path)
            base_name = os.path.splitext(os.path.basename(mtlx_path))[0]
            mat_name = base_name
            new_mat_library_path = os.path.join(file_dir, f"{base_name}.mat").replace("\\", "/")
            mtlx_full_path_escaped = mtlx_path.replace("\\", "\\\\")

            # --- 2. Check for Overwriting ---
            if os.path.exists(new_mat_library_path):
                confirm = QMessageBox.question(
                    self, 
                    "File Exists",
                    f"The file '{os.path.basename(new_mat_library_path)}' already exists.\nDo you want to overwrite it?",
                    QMessageBox.Yes | QMessageBox.No
                )
                if confirm == QMessageBox.No:
                    self.show_status_message("Operation cancelled.", "orange")
                    return

            # --- 3. Create and Execute MaxScript ---
            self.show_status_message(f"Creating MaterialX library for '{mat_name}'...", "blue")
            
            ms_code = f'''
            (
                local result = "ERROR"
                local original_renderer = renderers.current

                try (
                    renderers.current = Default_Scanline_Renderer()

                    -- ?? 
                    local mtlxNode = MaterialXMat() 
                    
                    mtlxNode.name = "{mat_name}"
                    mtlxNode.MaterialXFile = @"{mtlx_full_path_escaped}"
                    
                    local new_lib = MaterialLibrary()
                    append new_lib mtlxNode
                    
                    saveTempMaterialLibrary new_lib @"{new_mat_library_path}"
                    
                    result = "SUCCESS"
                ) catch (ex) (
                    format "MAXSCRIPT ERROR: %\\n" (ex as string)
                )
                
                renderers.current = original_renderer
                
                result
            )
            '''
            
            result = rt.execute(ms_code)

            # --- 4. Handle Result ---
            if result == "SUCCESS":
                self.show_status_message(f"Successfully created '{mat_name}.mat'.", "green")
                self.load_folder(self.current_path)
            else:
                raise Exception("MaxScript failed to create the MaterialX library.")

        except Exception as e:
            QMessageBox.critical(self, "Error", f"Failed to create MaterialX Material:\n{e}")
            self.show_status_message("Failed to create MaterialX library.", "red")
            
# ==========================  
# split material library 
# ========================== 
    def split_material_library(self, mat_path):
        import os
        from pymxs import runtime as rt

        if not os.path.exists(mat_path):
            self.log_status(f"[WARNING] File not found: {mat_path}")
            return

        try:
            lib = rt.loadTempMaterialLibrary(mat_path)
            mat_dir = os.path.dirname(mat_path)

            if lib.count == 0:
                self.log_status(f"[INFO] Empty library removed: {mat_path}")
                os.remove(mat_path)
                return

            if lib.count == 1:
                self.log_status(f"[INFO] Library has 1 material, skipping split: {mat_path}")
                return

            self.log_status(f"[SPLIT] Splitting {lib.count} materials from: {mat_path}")

            split_count = 0
            for i in range(lib.count):
                mat = lib[i]
                mat_name = mat.name
                mat_file = f"{mat_name}.mat"
                mat_path_out = os.path.join(mat_dir, mat_file).replace("\\", "/")

                if not os.path.exists(mat_path_out):
                    single_lib = rt.MaterialLibrary()
                    rt.append(single_lib, mat)
                    rt.saveTempMaterialLibrary(single_lib, mat_path_out)
                    self.log_status(f"[SPLIT] ? Saved: {mat_path_out}")
                    split_count += 1
                else:
                    self.log_status(f"[SKIP] Already exists: {mat_path_out}")

            os.remove(mat_path)
            self.log_status(f"[CLEANUP] Original multi-material file removed: {mat_path}")
            self.log_status(f"[DONE] Total split: {split_count} materials")

        except Exception as e:
            self.log_status(f"[ERROR] Failed to split {mat_path} - {e}")

        
# ==========================  
# LoG STATUS 
# ==========================  
    def log_status(self, message, level="INFO"):
        tag = {
            "INFO": "[INFO]",
            "DEBUG": "[DEBUG]",
            "ERROR": "[ERROR]",
            "QUEUE": "[QUEUE]",
            "THUMB": "[THUMB]"
        }.get(level.upper(), "[LOG]")
        print(f"{tag} {message}")    

# ==========================  
# enqueue_thumbnail 
# ==========================   
    def enqueue_thumbnail(self, mat_path, mat_name):
        if (mat_path, mat_name) in self.active_thumbnail_jobs:
            return
        print(f"[QUEUE] Enqueuing thumbnail: {mat_name}")
        self.thumbnail_queue.append((mat_path, mat_name))

        #  thumbnail_dialog 
        if not getattr(self, 'thumbnail_dialog', None):
            self.thumbnail_dialog = ThumbnailProgressDialog(self)
            self.thumbnail_dialog.show()
            print("[QUEUE] Thumbnail dialog shown")

        # if was free
        if not self.thumbnail_running:
            self.thumbnail_running = True
            self.thumbnail_failed = False
            self.process_next_thumbnail()
            
# ==========================  
#process next thumbnail 
# =========================            
    def process_next_thumbnail(self):
        if not self.thumbnail_queue:
            self.thumbnail_running = False
            self.thumbnail_processing = False

            if getattr(self, 'thumbnail_dialog', None):
                try:
                    self.thumbnail_dialog.close()
                except Exception as e:
                    self.log_status(f"[WARNING] Could not close thumbnail dialog: {e}")
                self.thumbnail_dialog = None

            self.log_status("[QUEUE] Done. No more items.")
            if self.thumbnail_failed:
                self.show_status_message("Some thumbnails could not be generated. See the MAXScript Listener.", "orange")
                return
            self.show_status_message("Thumbnails generated successfully.", "green")
            
            # ?? Refresh UI to show new thumbnails
            self.load_folder(self.current_path)
            return

        self.thumbnail_processing = True

        mat_path, mat_name = self.thumbnail_queue.popleft()
        self.log_status(f"[QUEUE] Processing: {mat_name}")
        self.status_label.setText(f"Rendering thumbnail for: {mat_name}...")

        # Defer thumbnail rendering slightly to let UI update
        QTimer.singleShot(100, lambda: self.generate_thumbnail(mat_path, mat_name))
        
    
     


# ==========================
# Show Material From .mat
# ==========================
    def show_material_list_from_mat(self, mat_path):
        try:
            from pymxs import runtime as rt
            lib = rt.loadTempMaterialLibrary(mat_path)
            if lib is None:
                QMessageBox.critical(self, "Error", "Cannot load material library.")
                return

            dialog = QDialog(self)
            dialog.setWindowTitle("Materials in: " + os.path.basename(mat_path))
            layout = QVBoxLayout()
            list_widget = QListWidget()

            for i in range(lib.count):
                mat = lib[i]
                list_widget.addItem(mat.name)

            layout.addWidget(list_widget)
            dialog.setLayout(layout)
            dialog.setMinimumSize(400, 300)
            dialog.exec()

        except Exception as e:
            QMessageBox.critical(self, "Error", f"Failed to read .mat file:{e}")  
    
    
   
# ==========================
# Load Folder Contents
# ========================== 
    def handle_card_selection(self, card_obj):
        
        data = card_obj.data
        if "::" in data:
            mat_path, mat_name = data.split("::")
            self.assign_material_to_selection(mat_path, mat_name)
            self.show_status_message(f"Material '{mat_name}' assigned.", "green") 

    def load_folder(self, path):
        import os
        from PySide6.QtCore import Qt, QSize
        from PySide6.QtWidgets import QListWidgetItem, QLabel

        
        self.asset_list.clear()
        self.all_items_to_load = [] 
        self.current_loaded_index = 0
        self.current_path = path
        self.path_display.setText(path.replace("\\", "/"))

        if not os.path.isdir(path): return

        
        all_items = sorted(os.listdir(path))
        for item in all_items:
            item_path = os.path.join(path, item).replace("\\", "/")

            if os.path.isdir(item_path):
                self.add_folder_item(item_path, item) 

            elif item.lower().endswith(".mtlx"):
                mtlx_name = os.path.splitext(item)[0]
                icon = QIcon(os.path.join(self.icon_path, "MatX.png"))                
                entry = QListWidgetItem(icon, mtlx_name + " (.mtlx)")
                entry.setData(Qt.UserRole, item_path)
                entry.setTextAlignment(Qt.AlignCenter)
                self.asset_list.addItem(entry)

            elif item.lower().endswith(".mat"):
                self.all_items_to_load.append(item_path)

        
        self.loader.setup(self.all_items_to_load)

        
        tree_index = self.file_model.index(self.current_path)
        if tree_index.isValid():
            self.tree_view.setCurrentIndex(tree_index)
            self.tree_view.scrollTo(tree_index)
    
    def add_folder_item(self, item_path, item_name):
        
        custom_folder_icon = os.path.join(self.icon_path, "folder.ico").replace("\\", "/")
        icon_file = os.path.join(item_path, "icon.png")
        thumb_file = os.path.join(item_path, f"{item_name}.jpg")

        if os.path.exists(icon_file): icon = QIcon(QPixmap(icon_file))
        elif os.path.exists(thumb_file): icon = QIcon(QPixmap(thumb_file))
        elif os.path.exists(custom_folder_icon): icon = QIcon(QPixmap(custom_folder_icon))
        else:
            dark_pix = QPixmap(128, 128)
            dark_pix.fill(QColor("#252525"))
            icon = QIcon(dark_pix)

        display_name = item_name
        if self.is_pbr_folder(item_path): display_name += " [PBR]"

        entry = QListWidgetItem(self.asset_list)
        entry.setSizeHint(QSize(160, 240))
        entry.setData(Qt.UserRole, item_path)
        entry.setIcon(icon)

        folder_html = style.HTML_FOLDER_STYLE.format(name=display_name.upper())
        label = QLabel(folder_html)
        label.setAlignment(Qt.AlignCenter)
        label.setStyleSheet("background: transparent; border: none; padding-bottom: 5px;")
        
        self.asset_list.addItem(entry)
        self.asset_list.setItemWidget(entry, label)

    def add_material_item(self, mat_path):
        try:
            from pymxs import runtime as rt
            import os

            lib = rt.loadTempMaterialLibrary(mat_path)
            if not lib or lib.count == 0: return

            mat = lib[0] 
            mat_name = mat.name
            thumb_path = os.path.join(os.path.dirname(mat_path), f"{mat_name}.jpg").replace("\\", "/")

            entry = QListWidgetItem(self.asset_list)
            entry.setSizeHint(QSize(160, 240))
            entry.setData(Qt.UserRole, f"{mat_path}::{mat_name}")
            
            # Check if thumbnail exists
            if os.path.exists(thumb_path):
                icon_file = thumb_path
            else:
                icon_file = os.path.join(self.icon_path, "matcap.ico")
                
                # --- AUTO-GENERATE TRIGGER ---
                # Ensure it's not already in the queue to avoid duplicate renders
                is_in_queue = any(q_path == mat_path for q_path, q_name in self.thumbnail_queue)
                if not is_in_queue:
                    self.enqueue_thumbnail(mat_path, mat_name)
                # -----------------------------

            entry.setIcon(QIcon(icon_file))

            card_html = style.HTML_CARD_STYLE.format(name=mat_name.upper())
            label = QLabel(card_html)
            label.setAlignment(Qt.AlignCenter)
            self.asset_list.setItemWidget(entry, label)
            
        except Exception as e:
            print(f"[ERROR] Failed to add item: {e}")

# ==========================
# Rename And Delete Material
# ==========================
    def delete_material(self, mat_path, mat_name):
        from pymxs import runtime as rt

        confirm = QMessageBox.question(self, "Delete Material", f"Delete material '{mat_name}'?",
                                       QMessageBox.Yes | QMessageBox.No)
        if confirm != QMessageBox.Yes:
            return
        path = Path(mat_path)
        try:
            self.ensure_no_active_thumbnail(path)
            library = rt.loadTempMaterialLibrary(path.as_posix())
            index = next((i for i, entry in enumerate(library, 1) if entry.name == mat_name), None)
            if index is None:
                raise RuntimeError(f"Material '{mat_name}' was not found.")
            rt.deleteItem(library, index)
            with TemporaryDirectory(dir=path.parent, prefix=".mab-delete-") as folder:
                replacement = Path(folder) / "updated.mat"
                if not rt.saveTempMaterialLibrary(library, replacement.as_posix()) or not replacement.is_file():
                    raise RuntimeError("3ds Max could not save the material library.")
                replacement.replace(path)
            self.update_cached_paths(path, old_name=mat_name)
            path.with_name(f"{mat_name}.jpg").unlink(missing_ok=True)
            self.load_folder(self.current_path)
            self.show_status_message(f"Deleted material '{mat_name}'", "orange")
        except Exception as error:
            QMessageBox.critical(self, "Delete Material", str(error))

    def rename_material(self, mat_path, old_name):
        from pymxs import runtime as rt

        new_name, accepted = QInputDialog.getText(self, "Rename Material", f"New name for '{old_name}':", text=old_name)
        new_name = new_name.strip()
        if not accepted or not new_name or new_name == old_name:
            return

        source = Path(mat_path)
        try:
            self.ensure_no_active_thumbnail(source)
            _check_filename(new_name)
            target = source.with_name(f"{new_name}.mat")
            preview = source.with_name(f"{old_name}.jpg")
            new_preview = target.with_suffix(".jpg")
            for current, proposed in ((source, target), (preview, new_preview)):
                if current != proposed and proposed.exists():
                    raise FileExistsError(f"Destination already exists: {proposed}")

            library = rt.loadTempMaterialLibrary(source.as_posix())
            material = next((entry for entry in library if entry.name == old_name), None)
            if material is None:
                raise RuntimeError(f"Material '{old_name}' was not found.")
            material.name = new_name
            stage = Path(mkdtemp(dir=source.parent, prefix=".mab-rename-"))
            backup = stage / "original.backup"
            parked = stage / "thumbnail.backup"
            committed = False
            try:
                replacement = stage / "updated.mat"
                if not rt.saveTempMaterialLibrary(library, replacement.as_posix()) or not replacement.is_file():
                    raise RuntimeError("3ds Max could not save the renamed material.")
                source.rename(backup)
                pairs = [(replacement, target)]
                if preview.is_file():
                    if preview == new_preview:
                        preview.rename(parked)
                        pairs.append((parked, new_preview))
                    else:
                        pairs.append((preview, new_preview))
                _move_files_without_replace(pairs)
                committed = True
            except OSError:
                try:
                    if backup.exists():
                        backup.rename(source)
                    if parked.exists():
                        parked.rename(preview)
                except OSError as restore_error:
                    raise RuntimeError(f"Rename failed. Recovery files are in {stage}.") from restore_error
                raise
            finally:
                if committed or not (backup.exists() or parked.exists()):
                    shutil.rmtree(stage, ignore_errors=True)

            self.update_cached_paths(source, target, material_name=new_name, old_name=old_name)
            self.load_folder(self.current_path)
            self.show_status_message(f"Renamed '{old_name}' to '{new_name}'", "green")
        except Exception as error:
            QMessageBox.critical(self, "Rename Material", str(error))

# ==========================
# double_click
# ==========================
    def handle_double_click(self, item):
        path_data = item.data(Qt.UserRole) 
        if not path_data: return

        
        if os.path.isdir(path_data):
            self.load_folder(path_data)
        
        
        elif "::" in path_data:
            mat_path, mat_name = path_data.split("::")
            print(f"Executing INSERT for: {mat_name}")
            try:
                self.assign_material_to_selection(mat_path, mat_name)
            except Exception as error:
                self.show_status_message(f"Assign failed: {error}", "red")

# ==========================
# UP 
# ==========================
    def navigate_up(self):
        parent_path = os.path.dirname(self.current_path)
        if os.path.abspath(parent_path).startswith(os.path.abspath(self.root_path)):
            self.load_folder(parent_path)
# ==========================
# create folder
# ==========================
    def create_folder(self):
        new_name, ok = QInputDialog.getText(self, "New Folder", "Folder name:")
        if ok and new_name:
            new_path = os.path.join(self.current_path, new_name)
            if os.path.exists(new_path):
                QMessageBox.warning(self, "Folder Exists", f"A folder named '{new_name}' already exists.")
                return
            try:
                os.makedirs(new_path, exist_ok=True)

                import shutil
                import inspect
                current_dir = os.path.dirname(inspect.getfile(inspect.currentframe()))
                icon_template = os.path.join(current_dir, "icon.png")
                if os.path.exists(icon_template):
                    shutil.copy(icon_template, os.path.join(new_path, "icon.png"))

                self.load_folder(self.current_path)
            except Exception as e:
                QMessageBox.critical(self, "Error", f"Failed to create folder: {e}")

# ==========================
# debug_log_all_mat_files
# ==========================
    def debug_log_all_mat_files(self, folder_path):
        from pymxs import runtime as rt
        import os

        print(f"\n=== [DEBUG] Scanning .mat files in: {folder_path} ===")
        for file in os.listdir(folder_path):
            if file.lower().endswith(".mat"):
                full_path = os.path.join(folder_path, file).replace("\\", "/")
                
                try:
                    lib = rt.loadTempMaterialLibrary(full_path)
                    if lib and lib.count > 0:
                        print(f"[?] {file} - Loaded ({lib.count} materials):")
                        for i in range(lib.count):
                            print(f"    +- {lib[i].name} ({rt.classOf(lib[i])})")
                    else:
                        print(f"[?] {file} - EMPTY or failed to load.")
                except Exception as e:
                    print(f"[ERROR] {file} - Exception: {e}")
        print("=== [END] ===\n")

# ==========================
# PBR Material
# ==========================  
    def is_pbr_folder(self, folder_path):
        if not os.path.isdir(folder_path):
            return False

        files = [f.lower() for f in os.listdir(folder_path)]
        required_keywords = ["albedo", "basecolor", "diffuse", "roughness", "normal", "metal", "ao"]

        for name in files:
            for keyword in required_keywords:
                if keyword in name:
                    return True
        return False    
        
# ==========================
# Right Click Menu
# ==========================    
    def show_context_menu(self, position):
        self.log_status("Right-click triggered", level="DEBUG")
        
        import os
        import uuid
        import tempfile
        import subprocess
        import inspect
        import re
        from PySide6.QtWidgets import QMessageBox
        
        item = self.asset_list.itemAt(position)
        print("[DEBUG] itemAt:", item)
        if item:
            # multi-select Move If Selected
            if item not in self.asset_list.selectedItems():
                self.asset_list.clearSelection()
                item.setSelected(True)
        else:
            return
            
        selected = self.asset_list.selectedItems()
        self.log_status(f"Selected items: {[i.text() for i in selected]}", level="DEBUG")
        
        self.log_status(f"Item: {item.text() if item else 'None'}", level="DEBUG")
        if item is None:
            return
            
        data = item.data(Qt.UserRole)
        if not data:
            return

        
        # Start Right Click Menu
        # ========================== 
        
        
        path = item.data(Qt.UserRole)
        self.log_status(f"Path: {path}", level="DEBUG")

        menu = QMenu()
        is_folder = os.path.isdir(path)
        is_mat = "::" in path and path.split("::")[0].lower().endswith(".mat")
        is_orbx = "::" in path and path.lower().endswith(".orbx::orbx")
        is_mtlx_file = isinstance(path, str) and path.lower().endswith(".mtlx")
        
        

        # ORBX File
        if is_orbx:
            import_orbx_action = menu.addAction("Import ORBX to Material Library")
        
        
        
        #Folder File
        if is_folder:
            rename_action = menu.addAction("Rename")
            delete_action = menu.addAction("Delete")
            set_icon_action = menu.addAction("Set Icon")
            # Check for PBR folder
            if self.is_pbr_folder(path):
                make_pbr_action = menu.addAction("Make PBR Material")
            
                
                
        #MaterialX File
        elif is_mtlx_file:
            rename_action = menu.addAction("Rename")
            delete_action = menu.addAction("Delete")
            make_mtlx_action = menu.addAction("Make MaterialX Material from this file")
        
            
        #Mat File 
        elif is_mat:
            move_action = menu.addAction("Move to Another Folder...")
            mat_path, mat_name = path.split("::")
            print(f"[DEBUG] MAT path: {mat_path}, name: {mat_name}")

            generate_thumb_action = None  

            try:
                from pymxs import runtime as rt
                lib = rt.loadTempMaterialLibrary(mat_path)
                print(f"[DEBUG] Library loaded. Count: {lib.count}")

                mat = None
                for i in range(lib.count):
                    m = lib[i]
                    print(f"[DEBUG] Checking material: {m.name}")
                    if m.name == mat_name:
                        mat = m
                        break

                if not mat:
                    print(f"[ERROR] Material not found in library: {mat_name}")
                    return

                classof = rt.classOf(mat)
                mat_class = str(classof.name).lower() if hasattr(classof, "name") else str(classof).lower()
                print(f"[DEBUG] Material class: {mat_class}")

                engine_key = self.active_render_engine
                allowed = self.allowed_classes.get(engine_key, [])
                print(f"[DEBUG] Active engine: {engine_key}, Allowed classes: {allowed}")

                try:
                    classof = rt.classOf(mat)
                    mat_class = str(classof.name) if hasattr(classof, "name") else str(classof)
                    mat_class_clean = mat_class.strip()

                    if engine_key == "octane" and mat_class_clean in self.allowed_classes["octane"]:
                        generate_thumb_action = menu.addAction("Generate Thumbnail")
                except Exception as e:
                    print(f"[ERROR] Failed to detect class: {e}")

                assign_action = menu.addAction("Assign to Selected Object(s)")
                manage_tags_action = menu.addAction("Manage Tags...")
                rename_mat_action = menu.addAction("Rename Material")
                delete_mat_action = menu.addAction("Delete Material")            
                
                
            except Exception as e:
                print(f"[ERROR] show_context_menu failed: {e}")
          
               
        # Run Action
        action = menu.exec(self.asset_list.mapToGlobal(position))
      
        


        # Check PBR FOLDER
        if is_folder and self.is_pbr_folder(path) and action == make_pbr_action:
            try:
                from pymxs import runtime as rt
                import os

                folder_name = os.path.basename(path)
                lib_path = os.path.join(path, f"{folder_name}.mat").replace("\\", "/")
                files = {f.lower(): f for f in os.listdir(path)}

                import re

                def find_map(keywords):
                    candidates = []
                    for filename in files:
                        stem, extension = os.path.splitext(files[filename])
                        extension = extension.lower()
                        if extension not in ('.jpg', '.png', '.jpeg', '.tif', '.tiff', '.exr'):
                            continue
                        stem = re.sub(r"(?<=[a-z])(?=[A-Z])", "_", stem).lower()
                        stem = re.sub(r"[_. -]+", "_", stem)
                        stem = re.sub(r"(?:_(?:[1248]k|1[0-9]{3}|map))+$", "", stem)
                        stem = re.sub(r"(normal|nor|nrm)_(?:dx|gl|directx|opengl)$", r"\1", stem)
                        stem = stem.replace("base_color", "basecolor")
                        for priority, keyword in enumerate(keywords):
                            if stem == keyword or stem.endswith("_" + keyword):
                                candidates.append((priority, filename))
                    if candidates:
                        return os.path.join(path, files[min(candidates)[1]])
                    return None

                # Find all supported maps
                map_albedo   = find_map(["albedo", "basecolor", "diffuse", "color"])
                map_rough    = find_map(["roughness", "rough"])
                map_norm     = find_map(["normal", "nor", "nrm"])
                map_metal    = find_map(["metalness", "metallic", "metal"]) # metalness اضافه شد
                map_opacity  = find_map(["opacity", "transparency", "alpha"])
                map_displace = find_map(["displace", "displacement", "height", "disp"])
                map_emission = find_map(["emission", "emit", "glow"])

                if not map_albedo:
                    from PySide6.QtWidgets import QMessageBox
                    QMessageBox.warning(self, "Missing Map", "No Albedo/BaseColor found in folder.")
                    return

                def norm_path(p): return p.replace("\\", "/") if p else ""

                # Normalize all paths
                map_albedo   = norm_path(map_albedo)
                map_rough    = norm_path(map_rough)
                map_norm     = norm_path(map_norm)
                map_metal    = norm_path(map_metal)
                map_opacity  = norm_path(map_opacity)
                map_displace = norm_path(map_displace)
                map_emission = norm_path(map_emission)

                lib_path = os.path.join(path, f"{folder_name}.mat").replace("\\", "/")

                def tex_block(tex_path, slot_name, is_normal=False, extra_props=None):
                    if not tex_path:
                        return ""                

                    # Using standard Bitmaptexture for Universal Engine Compatibility
                    lines = [f'if doesFileExist "{tex_path}" do (']
                    
                    if is_normal:
                        lines.append(f'    local bmpTex = Bitmaptexture filename:"{tex_path}"')
                        lines.append(f'    local normNode = Normal_Bump()')
                        lines.append(f'    normNode.normal_map = bmpTex')
                        lines.append(f'    mtl.{slot_name} = normNode')
                    else:
                        lines.append(f'    mtl.{slot_name} = Bitmaptexture filename:"{tex_path}"')

                    # Enable the map slot
                    lines.append(f'    mtl.{slot_name}_on = true')

                    # Inject any extra properties (like base_weight, emission_weight)
                    if extra_props:
                        for prop, val in extra_props.items():
                            lines.append(f'    mtl.{prop} = {val}')

                    lines.append(')')
                    return "\n                    ".join(lines)

                # Assign OpenPBR slots based on the material dump
                tex_blocks = [
                    tex_block(map_albedo,   "base_color_map", extra_props={"base_weight": "1.0"}),
                    tex_block(map_rough,    "specular_roughness_map"),
                    tex_block(map_metal,    "base_metalness_map"),
                    tex_block(map_norm,     "geometry_normal_map", is_normal=True),
                    tex_block(map_opacity,  "geometry_opacity_map", extra_props={"geometry_thin_walled": "true"}),
                    tex_block(map_displace, "displacement_map"),
                    tex_block(map_emission, "emission_color_map", extra_props={"emission_weight": "1.0"})
                ]

                tex_code = "\n".join(tex_blocks)
                
                ms_code = f'''
                try (
                    local mtl = OpenPBR_Material name:"{folder_name}"

                    -- Inject map assignments
                    {tex_code}

                    -- Next Slot Material Editor
                    local slot_index = 1
                    for i = 1 to meditMaterials.count do (
                        if meditMaterials[i] == undefined do (
                            slot_index = i
                            exit
                        )
                    )
                    if slot_index <= meditMaterials.count do meditMaterials[slot_index] = mtl

                    -- Save to new dedicated .mat file
                    local lib = MaterialLibrary()
                    append lib mtl
                    saveTempMaterialLibrary lib "{lib_path}"
                    "OK"
                ) catch (
                    format "Failed to create OpenPBR_Material: %\\n" (getCurrentException())
                    "ERROR"
                )
                '''

                print("[DEBUG] MaxScript for OpenPBR_Material:\n", ms_code)
                result = rt.execute(ms_code)

                if result != "OK":
                    raise Exception("MaxScript failed to create OpenPBR_Material.")

                self.show_status_message(f"Created OpenPBR Material: '{folder_name}'", "green")

            except Exception as e:
                from PySide6.QtWidgets import QMessageBox
                QMessageBox.critical(self, "Error", f"Failed to create OpenPBR Material:\n{e}")
        
        
        # IF FOLDER
        if is_folder:
            if action == rename_action:
                self.rename_folder_path(path)
            elif action == delete_action:
                self.delete_folder_path(path)

            elif action == set_icon_action:
                file_path, _ = QFileDialog.getOpenFileName(self, "Choose Icon", "", "Images (*.png *.jpg *.jpeg *.bmp)")
                if file_path:
                    try:
                        import shutil
                        dest_path = os.path.join(path, "icon.png")
                        shutil.copyfile(file_path, dest_path)
                        self.load_folder(self.current_path)
                    except Exception as e:
                        QMessageBox.critical(self, "Error", f"Failed to set icon: {e}")

        #Assgin Materil to objects On Rigth Click
        elif is_mat and action == assign_action:
            try:
                mat_path, mat_name = path.split("::")
                mat_path = mat_path.replace("\\", "/")
                self.assign_material_to_selection(mat_path, mat_name)
                self.show_status_message(f"Assigned '{mat_name}' to selected object(s).", "green")
            except Exception as e:
                QMessageBox.critical(self, "Error", f"Failed to assign material:\n{e}")
        
        # ====================================================
        # Manage Tags 
        # ====================================================
        elif is_mat and action == manage_tags_action:
            try:
                mat_path, mat_name = path.split("::")
                mat_path = mat_path.replace("\\", "/")
                self.manage_tags_for_material(mat_path, mat_name)
            except Exception as e:
                QMessageBox.critical(self, "Error", f"Failed to open tags:\n{e}")
        # ====================================================

        #Generation Thumbnil On Rigth Click
        elif is_mat and action and action.text() == "Generate Thumbnail":
            try:
                mat_path, mat_name = path.split("::")
                mat_path = mat_path.replace("\\", "/")

                confirm = QMessageBox.question(
                    self,
                    "Confirm Thumbnail Generation",
                    f"Do you want to generate thumbnail for: {mat_name}?",
                    QMessageBox.Yes | QMessageBox.No
                )
                if confirm != QMessageBox.Yes:
                    return

                self.status_label.setText(f"? Generating thumbnail for: {mat_name}... Please wait.")
                self.enqueue_thumbnail(mat_path, mat_name)

            except Exception as e:
                QMessageBox.critical(self, "Error", f"Failed to enqueue thumbnail:\n{e}")
                
        
        # Rename Material
        elif is_mat and action == rename_mat_action:
            self.rename_material(*path.split("::", 1))

        # Delete Material
        elif is_mat and action == delete_mat_action:
            self.delete_material(*path.split("::", 1))

        # Move To Folders        
        elif is_mat and action == move_action:
            QTimer.singleShot(100, self.move_selected_materials_to_folder)
            
        elif is_mtlx_file:
            if action == make_mtlx_action:
                self.create_materialx_from_file(path)
            elif action == rename_action:
                source = Path(path)
                name, accepted = QInputDialog.getText(self, "Rename MaterialX", "New name:", text=source.stem)
                if accepted and name and name != source.stem:
                    try:
                        name = name.strip()
                        _check_filename(name)
                        if name.lower().endswith(".mtlx"):
                            name = name[:-5]
                            _check_filename(name)
                        target = source.with_name(f"{name}{source.suffix}")
                        if target != source and target.exists():
                            raise FileExistsError(f"Destination already exists: {target}")
                        source.rename(target)
                        self.load_folder(self.current_path)
                    except (OSError, ValueError) as error:
                        QMessageBox.critical(self, "Rename MaterialX", str(error))
            elif action == delete_action:
                confirmation = QMessageBox.question(self, "Delete MaterialX", f"Delete '{Path(path).name}'?",
                                                    QMessageBox.Yes | QMessageBox.No)
                if confirmation == QMessageBox.Yes:
                    try:
                        Path(path).unlink()
                        self.load_folder(self.current_path)
                    except OSError as error:
                        QMessageBox.critical(self, "Delete MaterialX", str(error))

# ==========================
# Rename And Delete Folders
# ==========================
    def rename_folder_path(self, folder_path):
        
        import os
        from PySide6.QtWidgets import QInputDialog, QMessageBox
        
        old_name = os.path.basename(folder_path)
        new_name, ok = QInputDialog.getText(self, "Rename Folder", "New Name:", text=old_name)
        
        if ok and new_name and new_name != old_name:
            try:
                _check_filename(new_name)
                source = Path(folder_path)
                self.ensure_no_active_thumbnail(source)
                target = source.with_name(new_name)
                if source != target and target.exists():
                    raise FileExistsError(f"Destination already exists: {target}")
                source.rename(target)
                self.update_cached_paths(source, target)
                current = Path(self.current_path)
                if current.is_relative_to(source):
                    self.current_path = (target / current.relative_to(source)).as_posix()
                self.load_folder(self.current_path) 
                self.show_status_message(f"Folder renamed to '{new_name}'", "green")
            except Exception as e:
                QMessageBox.critical(self, "Error", f"Rename failed: {e}")

    def delete_folder_path(self, folder_path):
        import shutil
        from PySide6.QtWidgets import QMessageBox
        
        confirm = QMessageBox.question(
            self, "Confirm Delete", 
            f"Are you sure you want to delete this folder and ALL its contents?\n\n{folder_path}",
            QMessageBox.Yes | QMessageBox.No
        )
        
        if confirm == QMessageBox.Yes:
            try:
                self.ensure_no_active_thumbnail(folder_path)
                shutil.rmtree(folder_path)
                self.update_cached_paths(folder_path)
                if Path(self.current_path).is_relative_to(Path(folder_path)):
                    self.current_path = Path(folder_path).parent.as_posix()
                self.load_folder(self.current_path)
                self.show_status_message("Folder deleted.", "orange")
            except Exception as e:
                QMessageBox.critical(self, "Error", f"Delete failed: {e}")

    

# ==========================
# Filter Items (Cached Version + Tags)
# ==========================
    def filter_items(self, query):
        query = query.strip().lower()
        self.asset_list.clear()

        if not query:
            self.load_folder(self.current_path)
            return

        engine = self.active_render_engine
        allowed_classes = [c.lower() for c in self.allowed_classes.get(engine, [])]
        root = Path(self.root_path).resolve()

        for item in self.material_cache:
            
            tags_string = " ".join(item.get("tags", []))
            searchable_text = f'{item["lower_name"]} {tags_string}'
            
            # search
            if query in searchable_text:
                
                mat_name = item["name"]
                mat_path = item["mat_path"]
                thumbnail_path = item["thumbnail_path"]
                resolved = Path(mat_path).resolve()
                if not resolved.is_relative_to(root) or not resolved.is_file():
                    continue

                mat_class = self.material_class_cache.get(mat_path.lower(), "unknown")
                if mat_class.lower() != "unknown" and mat_class.lower() not in allowed_classes:
                    continue

                from PySide6.QtGui import QIcon
                from PySide6.QtWidgets import QListWidgetItem
                from PySide6.QtCore import Qt
                import os

                icon = QIcon(thumbnail_path) if os.path.exists(thumbnail_path) else QIcon()
                
                
                display_name = mat_name
                if item.get("tags"):
                    display_name += f"\n[{', '.join(item['tags'])}]"

                list_item = QListWidgetItem(icon, display_name)
                list_item.setData(Qt.UserRole, f"{mat_path}::{mat_name}")
                self.asset_list.addItem(list_item)



# ==========================
# Manage Tags Logic
# ==========================
    def manage_tags_for_material(self, mat_path, mat_name):
        mat_item = next((item for item in self.material_cache if item["mat_path"] == mat_path and item["name"] == mat_name), None)
        
        if not mat_item:
            self.show_status_message("Material not found in database. Try refreshing.", "red")
            return

        current_tags = mat_item.get("tags", [])
        
        
        dialog = TagManagerDialog(self, current_tags)
        if dialog.exec():
            new_tags = dialog.get_tags()
            mat_item["tags"] = new_tags 
            
            from logic import save_material_db
            if save_material_db(self.root_path, self.material_cache):
                self.show_status_message(f"Tags updated for '{mat_name}'", "green")
                
                current_query = self.search_bar.text()
                if current_query:
                    self.filter_items(current_query)

# ==========================
# Filter Items get_mat_class
# ==========================
    def get_mat_class(self, mat_path):
        try:
            from pymxs import runtime as rt

            if not os.path.exists(mat_path):
                print(f"[SKIP] File not found: {mat_path}")
                return None

            matlib = rt.loadTempMaterialLibrary(mat_path)

            if not matlib or matlib.count == 0:
                print(f"[WARN] No materials in: {mat_path}")
                return None

            mat = matlib[1]  # ?? max ?? 1 ???? ?????
            mat_class = rt.classOf(mat).name
            print(f"[DEBUG] Mat class from {mat_path}: {mat_class}")
            return mat_class

        except Exception as e:
            print(f"[ERROR] get_mat_class() failed for {mat_path}: {e}")
            return None
        
# ==========================
# handle_lazy_scroll
# ==========================       
    def handle_lazy_scroll(self, value):
        scrollbar = self.asset_list.verticalScrollBar()
        if value > scrollbar.maximum() * 0.8:
            self.loader.load_next()         
# ==========================
# open_settings
# ==========================
    def open_settings(self):
       
        from settings_dialog import SettingsDialog
        
       
        dlg = SettingsDialog(self, current_path=self.root_path)
        
        if dlg.exec():
            new_path = dlg.get_path()
            if new_path and new_path != self.root_path:
                self.config["material_root"] = new_path
                from logic import save_config
                save_config(self.config)
                
                self.root_path = new_path                
                self.build_cache() 
                self.file_model.setRootPath(self.root_path)
                self.tree_view.setRootIndex(self.file_model.index(self.root_path))
                # ---------------------------------------------

                self.load_folder(self.root_path)
