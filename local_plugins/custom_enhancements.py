# -*- coding: utf-8 -*-
"""
本地自定义增强插件（零侵入外挂补丁，不修改任何 Git 追踪文件，完全不影响官方更新）

包含两个核心功能：
1. 【输出到原图目录/Chinese 开关】
   - 在翻译主页“翻译任务”卡片右上角增加开关，开启后翻译结果图片及编辑器导出图片默认保存在 `<原图目录>/Chinese/` 下。
   - 同步接管后端保存路径 (`MangaTranslator._calculate_output_path`)、前端防重预检查路径 (`TranslationWorker._calculate_output_path`)、
     空输出目录启动放行 (`MainAppLogic.start_backend_task`)、打开输出目录按钮 (`MainAppLogic.open_output_folder`)、
     编辑器图片导出 (`ExportService.build_output_path`) 以及文件夹递归扫描防套娃 (`FileService` / `FileListDataService`)。
2. 【编辑器“常用字体”快捷菜单（上限 10 个）】
   - 保持主字体下拉框 (`FontComboBox`) 原有排序不变。
   - 自动记录用户在字体下拉框或常用菜单中主动选用的字体次数，按使用频率与最近使用先后提取前 10 个，
     在编辑器属性面板及浮动富文本编辑器“字体”下拉框旁边增加「常用字体 ▾」按钮，一键选字并支持悬停实时预览。
3. 【[toolbox] 方括号字体净化磁盘缓存】
   - 缓存 `text_render._fonts` 对带方括号字体的净化结果，显著加快软件启动速度。

配置与统计数据持久化保存在：`config/local_user_enhancements.json`（Git 未追踪文件）。
"""

from __future__ import annotations

import builtins
import hashlib
import json
import logging
import os
import sys
import threading
from typing import Any, Dict, List

logger = logging.getLogger("manga_translator.custom_enhancements")

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
STATE_FILE_PATH = os.path.join(PROJECT_ROOT, "config", "local_user_enhancements.json")
FONT_CACHE_DIR = os.path.join(os.path.dirname(__file__), ".font_cache")
FONT_CACHE_INDEX_PATH = os.path.join(FONT_CACHE_DIR, "index.json")
MAX_FREQUENT_FONTS = 10

_STATE_LOCK = threading.RLock()
_FONT_CACHE_LOCK = threading.RLock()
_FONT_CACHE_INDEX: Dict[str, Any] | None = None
_CACHED_STATE: Dict[str, Any] = {
    "save_to_chinese_dir": False,
    "font_usage_counts": {},
    "font_recent_seq": {},
    "font_seq_counter": 0,
    "selected_glossary_path": "",
    "save_extracted_glossary": False,
    "save_glossary_name": "",
}
_CACHED_MTIME_NS: int = -1


# ============================================================================
# 1. 状态持久化读写（带 mtime 缓存，兼顾零 I/O 开销与跨线程/跨进程实时同步）
# ============================================================================

def _load_state() -> Dict[str, Any]:
    global _CACHED_STATE, _CACHED_MTIME_NS
    with _STATE_LOCK:
        try:
            if os.path.isfile(STATE_FILE_PATH):
                stat = os.stat(STATE_FILE_PATH)
                if stat.st_mtime_ns != _CACHED_MTIME_NS:
                    with open(STATE_FILE_PATH, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    if isinstance(data, dict):
                        counts = (
                            {
                                str(k): int(v)
                                for k, v in data.get("font_usage_counts", {}).items()
                                if str(k) and isinstance(v, (int, float)) and int(v) > 0
                            }
                            if isinstance(data.get("font_usage_counts"), dict)
                            else {}
                        )
                        recent_seq = (
                            {
                                str(k): int(v)
                                for k, v in data.get("font_recent_seq", {}).items()
                                if str(k) and isinstance(v, (int, float)) and int(v) > 0
                            }
                            if isinstance(data.get("font_recent_seq"), dict)
                            else {}
                        )
                        seq_counter = int(data.get("font_seq_counter") or 0)
                        if recent_seq:
                            seq_counter = max(seq_counter, max(recent_seq.values()))
                        _CACHED_STATE = {
                            "save_to_chinese_dir": bool(data.get("save_to_chinese_dir", False)),
                            "font_usage_counts": counts,
                            "font_recent_seq": recent_seq,
                            "font_seq_counter": seq_counter,
                            "selected_glossary_path": str(data.get("selected_glossary_path") or "").strip(),
                            "save_extracted_glossary": bool(data.get("save_extracted_glossary", False)),
                            "save_glossary_name": str(data.get("save_glossary_name") or "").strip(),
                        }
                    _CACHED_MTIME_NS = stat.st_mtime_ns
        except Exception as exc:
            logger.debug("Failed to load local enhancements state: %s", exc)
        return _CACHED_STATE


def _save_state() -> None:
    global _CACHED_MTIME_NS
    with _STATE_LOCK:
        try:
            os.makedirs(os.path.dirname(STATE_FILE_PATH), exist_ok=True)
            temp_path = STATE_FILE_PATH + ".tmp"
            with open(temp_path, "w", encoding="utf-8") as f:
                json.dump(_CACHED_STATE, f, ensure_ascii=False, indent=2)
            os.replace(temp_path, STATE_FILE_PATH)
            _CACHED_MTIME_NS = os.stat(STATE_FILE_PATH).st_mtime_ns
        except Exception as exc:
            logger.warning("Failed to save local enhancements state: %s", exc)


def is_save_to_chinese_dir_enabled() -> bool:
    return bool(_load_state().get("save_to_chinese_dir", False))


def set_save_to_chinese_dir_enabled(enabled: bool) -> None:
    with _STATE_LOCK:
        state = _load_state()
        state["save_to_chinese_dir"] = bool(enabled)
        _save_state()


def get_font_usage_counts() -> Dict[str, int]:
    return dict(_load_state().get("font_usage_counts", {}))


def get_top_frequent_fonts(limit: int = MAX_FREQUENT_FONTS) -> List[str]:
    """返回按最近使用先后排列的常用字体列表（最近用过的排最前，严格限制上限）。"""
    state = _load_state()
    recent_seq = state.get("font_recent_seq", {})
    counts = state.get("font_usage_counts", {})
    keys = set(recent_seq.keys()) | set(counts.keys())
    if not keys:
        return []
    ranked = sorted(
        keys,
        key=lambda font_val: (-int(recent_seq.get(font_val, 0)), -int(counts.get(font_val, 0)), font_val.casefold()),
    )
    return ranked[: max(0, int(limit))]


def record_font_used(font_value: str) -> int:
    key = str(font_value or "").strip()
    if not key:
        return 0
    with _STATE_LOCK:
        state = _load_state()
        counts = state.setdefault("font_usage_counts", {})
        recent_seq = state.setdefault("font_recent_seq", {})
        new_count = int(counts.get(key, 0)) + 1
        counts[key] = new_count
        next_seq = int(state.get("font_seq_counter") or 0) + 1
        state["font_seq_counter"] = next_seq
        recent_seq[key] = next_seq
        _save_state()
        return new_count


def clear_font_usage() -> None:
    with _STATE_LOCK:
        state = _load_state()
        state["font_usage_counts"] = {}
        state["font_recent_seq"] = {}
        state["font_seq_counter"] = 0
        _save_state()


# ============================================================================
# 2. 原图目录/Chinese 路径计算核心辅助
# ============================================================================

def resolve_chinese_output_dir(image_path: str) -> str:
    """根据原图路径计算 `<原图目录>/Chinese` 输出目录（含压缩包解压目录与防套娃处理）。"""
    file_path = os.path.abspath(str(image_path or ""))
    parent_dir = os.path.normpath(os.path.dirname(file_path))

    # 兼容压缩包解压出的临时/输出图片：<...>/original_images/xxx.png
    if os.path.basename(parent_dir) == "original_images":
        meta_path = os.path.join(parent_dir, ".extract_meta.json")
        if os.path.isfile(meta_path):
            try:
                with open(meta_path, "r", encoding="utf-8") as f:
                    meta = json.load(f)
                archive_path = meta.get("archive_path") if isinstance(meta, dict) else None
                if archive_path and os.path.exists(archive_path):
                    archive_parent = os.path.normpath(os.path.dirname(archive_path))
                    archive_name = os.path.splitext(os.path.basename(archive_path))[0]
                    return os.path.join(archive_parent, "Chinese", archive_name)
            except Exception:
                pass

    # 防止已经在 Chinese 目录下时重复创建 Chinese/Chinese
    if os.path.basename(parent_dir).lower() == "chinese":
        return parent_dir

    return os.path.join(parent_dir, "Chinese")


def _format_output_filename(file_path: str, output_format: Any) -> str:
    base_filename, _ = os.path.splitext(os.path.basename(file_path))
    fmt = str(output_format or "").strip()
    if fmt and fmt.lower() not in ("none", "不指定"):
        return f"{base_filename}.{fmt.lstrip('.')}"
    return os.path.basename(file_path)


def _should_skip_chinese_subdir(subdir_path: str, root_scan_dir: str) -> bool:
    """在递归扫描文件夹时，避免把生成的 Chinese 译图子目录当成原图再次扫描。"""
    try:
        if os.path.basename(subdir_path).lower() != "chinese":
            return False
        # 如果用户直接把 Chinese 目录本身作为根文件夹拖进来，则允许正常扫描
        if os.path.normcase(os.path.abspath(subdir_path)) == os.path.normcase(os.path.abspath(root_scan_dir)):
            return False
        if is_save_to_chinese_dir_enabled():
            return True
        if os.path.isfile(os.path.join(subdir_path, "translation_map.json")):
            return True
    except Exception:
        pass
    return False


# ============================================================================
# 3. 各模块运行期补丁（Monkey-Patch）
# ============================================================================

_PATCHED_MODULES: set[str] = set()


def _patch_manga_translator_module(mod: Any) -> bool:
    cls = getattr(mod, "MangaTranslator", None)
    if cls is None:
        return False
    if getattr(cls, "_custom_chinese_patched", False):
        return True

    orig_calc = getattr(cls, "_calculate_output_path", None)
    if not callable(orig_calc):
        return False

    def _hooked_calculate_output_path(self, image_path: str, save_info: dict) -> str:
        try:
            if is_save_to_chinese_dir_enabled() or (
                isinstance(save_info, dict) and save_info.get("save_to_chinese_dir")
            ):
                final_output_dir = resolve_chinese_output_dir(image_path)
                os.makedirs(final_output_dir, exist_ok=True)
                output_format = save_info.get("format") if isinstance(save_info, dict) else None
                output_filename = _format_output_filename(image_path, output_format)
                return os.path.join(final_output_dir, output_filename)
        except Exception as exc:
            logger.warning("Fallback in MangaTranslator._calculate_output_path: %s", exc)
        return orig_calc(self, image_path, save_info)

    cls._calculate_output_path = _hooked_calculate_output_path
    cls._custom_chinese_patched = True
    logger.debug("Patched MangaTranslator._calculate_output_path")
    return True


def _patch_app_logic_module(mod: Any) -> bool:
    worker_cls = getattr(mod, "TranslationWorker", None)
    app_logic_cls = getattr(mod, "MainAppLogic", None)
    if worker_cls is None or app_logic_cls is None:
        return False

    if not getattr(worker_cls, "_custom_chinese_patched", False):
        orig_worker_calc = getattr(worker_cls, "_calculate_output_path", None)
        if callable(orig_worker_calc):
            def _hooked_worker_calculate_output_path(self, image_path: str, save_info: dict) -> str:
                try:
                    if is_save_to_chinese_dir_enabled() or (
                        isinstance(save_info, dict) and save_info.get("save_to_chinese_dir")
                    ):
                        final_output_dir = resolve_chinese_output_dir(image_path)
                        output_format = save_info.get("format") if isinstance(save_info, dict) else None
                        output_filename = _format_output_filename(image_path, output_format)
                        return os.path.join(final_output_dir, output_filename)
                except Exception as exc:
                    logger.warning("Fallback in TranslationWorker._calculate_output_path: %s", exc)
                return orig_worker_calc(self, image_path, save_info)

            worker_cls._calculate_output_path = _hooked_worker_calculate_output_path
        orig_worker_run = getattr(worker_cls, "run", None)
        if callable(orig_worker_run) and not getattr(worker_cls, "_custom_glossary_run_patched", False):
            def _hooked_worker_run(self, *args, **kwargs):
                source_hint = ""
                try:
                    files = getattr(self, "files", None) or getattr(self, "source_files", None) or []
                    if files:
                        first_f = str(files[0])
                        source_hint = os.path.basename(
                            first_f if os.path.isdir(first_f) else os.path.dirname(first_f)
                        )
                except Exception:
                    source_hint = ""
                begin_glossary_session(source_hint=source_hint)
                try:
                    return orig_worker_run(self, *args, **kwargs)
                finally:
                    end_glossary_session(source_hint=source_hint)

            worker_cls.run = _hooked_worker_run
            worker_cls._custom_glossary_run_patched = True
        worker_cls._custom_chinese_patched = True

    if not getattr(app_logic_cls, "_custom_chinese_patched", False):
        orig_start_task = getattr(app_logic_cls, "start_backend_task", None)
        if callable(orig_start_task):
            def _hooked_start_backend_task(self):
                try:
                    if is_save_to_chinese_dir_enabled():
                        config = self.config_service.get_config()
                        output_path = getattr(config.app, "last_output_path", "")
                        if not output_path or not os.path.isdir(output_path):
                            # 自动提供一个合法的兜底目录以通过前置校验，实际输出由 _calculate_output_path 指向 <原图目录>/Chinese
                            fallback_dir = os.path.join(PROJECT_ROOT, "result")
                            if getattr(self, "source_files", None):
                                first_src = self.source_files[0]
                                src_dir = first_src if os.path.isdir(first_src) else os.path.dirname(first_src)
                                if src_dir and os.path.isdir(src_dir):
                                    fallback_dir = src_dir
                            os.makedirs(fallback_dir, exist_ok=True)
                            config.app.last_output_path = fallback_dir
                            self.config_service.set_config(config)
                except Exception as exc:
                    logger.debug("Fallback in MainAppLogic.start_backend_task pre-check: %s", exc)
                return orig_start_task(self)

            app_logic_cls.start_backend_task = _hooked_start_backend_task

        orig_open_output = getattr(app_logic_cls, "open_output_folder", None)
        if callable(orig_open_output):
            def _hooked_open_output_folder(self):
                try:
                    if is_save_to_chinese_dir_enabled() and getattr(self, "source_files", None):
                        first_src = self.source_files[0]
                        if os.path.isdir(first_src):
                            candidate_chinese = os.path.join(first_src, "Chinese")
                            target_dir = candidate_chinese if os.path.isdir(candidate_chinese) else first_src
                        else:
                            candidate_chinese = resolve_chinese_output_dir(first_src)
                            parent_dir = os.path.dirname(first_src)
                            target_dir = candidate_chinese if os.path.isdir(candidate_chinese) else parent_dir
                        if target_dir and os.path.isdir(target_dir):
                            if sys.platform == "win32":
                                os.startfile(os.path.realpath(target_dir))
                                return
                except Exception as exc:
                    logger.debug("Fallback in MainAppLogic.open_output_folder: %s", exc)
                return orig_open_output(self)

            app_logic_cls.open_output_folder = _hooked_open_output_folder

        app_logic_cls._custom_chinese_patched = True
        logger.debug("Patched MainAppLogic & TranslationWorker")
    return True


def _patch_export_service_module(mod: Any) -> bool:
    cls = getattr(mod, "ExportService", None)
    if cls is None:
        return False
    if getattr(cls, "_custom_chinese_patched", False):
        return True

    orig_build = getattr(cls, "build_output_path", None)
    if not callable(orig_build):
        return False

    def _hooked_build_output_path(self, config: Dict[str, Any], source_path: str) -> str:
        try:
            if is_save_to_chinese_dir_enabled() and source_path:
                cli = config.get("cli", {}) if isinstance(config, dict) else {}
                output_dir = resolve_chinese_output_dir(source_path)
                os.makedirs(output_dir, exist_ok=True)
                base_name = os.path.splitext(os.path.basename(source_path))[0]
                output_format = str(cli.get("format") or "").strip().lower()
                if not output_format or output_format in ("none", "不指定"):
                    output_format = os.path.splitext(source_path)[1].lower().lstrip(".") or "png"
                return os.path.join(output_dir, f"{base_name}.{output_format}")
        except Exception as exc:
            logger.warning("Fallback in ExportService.build_output_path: %s", exc)
        return orig_build(self, config, source_path)

    cls.build_output_path = _hooked_build_output_path
    cls._custom_chinese_patched = True
    logger.debug("Patched ExportService.build_output_path")
    return True


def _patch_file_service_module(mod: Any) -> bool:
    cls = getattr(mod, "FileService", None)
    if cls is None:
        return False
    if getattr(cls, "_custom_chinese_patched", False):
        return True

    orig_get_files = getattr(cls, "get_supported_files_from_folder", None)
    if not callable(orig_get_files):
        return False

    def _hooked_get_supported_files_from_folder(
        self, folder_path: str, recursive: bool = True
    ):
        images, archives = orig_get_files(self, folder_path, recursive=recursive)
        if recursive and folder_path:
            images = [
                p for p in images
                if not _should_skip_chinese_subdir(os.path.dirname(p), folder_path)
            ]
            archives = [
                p for p in archives
                if not _should_skip_chinese_subdir(os.path.dirname(p), folder_path)
            ]
        return images, archives

    cls.get_supported_files_from_folder = _hooked_get_supported_files_from_folder
    cls._custom_chinese_patched = True
    return True


def _patch_file_list_data_service_module(mod: Any) -> bool:
    # FileListDataService 中的扫描器类可能是 _CatalogScanner 或类似名称，查找含 _scan_folder 的类
    found = False
    for attr_name in dir(mod):
        obj = getattr(mod, attr_name, None)
        if isinstance(obj, type) and hasattr(obj, "_scan_folder"):
            found = True
            if not getattr(obj, "_custom_chinese_patched", False):
                orig_scan_folder = getattr(obj, "_scan_folder", None)
                if callable(orig_scan_folder):
                    def _make_hooked_scan_folder(orig_fn):
                        def _hooked_scan_folder(self, folder_path: str, source_root: str):
                            if _should_skip_chinese_subdir(folder_path, source_root):
                                return None
                            return orig_fn(self, folder_path, source_root)
                        return _hooked_scan_folder

                    obj._scan_folder = _make_hooked_scan_folder(orig_scan_folder)
                obj._custom_chinese_patched = True
    return found


def _patch_translation_page_module(mod: Any) -> bool:
    if getattr(mod, "_custom_chinese_patched", False):
        return True

    orig_create_page = getattr(mod, "create_translation_page", None)
    if not callable(orig_create_page):
        return False

    def _hooked_create_translation_page(self):
        page = orig_create_page(self)
        try:
            from PyQt6.QtCore import Qt
            from PyQt6.QtWidgets import QHBoxLayout, QWidget
            from qfluentwidgets import CaptionLabel
            from ui.widgets.toggle_switch import ToggleSwitch

            task_card = getattr(self, "translation_task_card", None)
            task_layout = task_card.layout() if task_card is not None else None
            if task_layout is not None:
                switch_container = QWidget(task_card)
                switch_layout = QHBoxLayout(switch_container)
                switch_layout.setContentsMargins(0, 0, 0, 0)
                switch_layout.setSpacing(6)

                switch_label = CaptionLabel("输出到原图目录/Chinese:", switch_container)
                switch_label.setToolTip("开启后，翻译后的图片与编辑器导出图片将默认保存在原图所在目录新建的 Chinese 文件夹内")
                chinese_switch = ToggleSwitch(
                    parent=switch_container,
                    checked=is_save_to_chinese_dir_enabled(),
                )
                chinese_switch.setToolTip(switch_label.toolTip())

                switch_layout.addWidget(switch_label)
                switch_layout.addWidget(chinese_switch)

                # 放置在“翻译任务”卡片第 0 行右侧（第 3~5 列）
                task_layout.addWidget(
                    switch_container,
                    0,
                    3,
                    1,
                    3,
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                )

                self.chinese_dir_switch_label = switch_label
                self.chinese_dir_switch = chinese_switch

                orig_placeholder = (
                    self.output_folder_input.placeholderText()
                    if hasattr(self, "output_folder_input")
                    else ""
                )

                def _apply_chinese_switch_ui(checked: bool) -> None:
                    if hasattr(self, "output_folder_input"):
                        self.output_folder_input.setEnabled(not checked)
                        if checked:
                            self.output_folder_input.setPlaceholderText("已开启：自动输出到 <原图目录>/Chinese")
                        else:
                            self.output_folder_input.setPlaceholderText(orig_placeholder)
                    if hasattr(self, "browse_button"):
                        self.browse_button.setEnabled(not checked)

                def _on_chinese_switch_toggled(checked: bool) -> None:
                    set_save_to_chinese_dir_enabled(bool(checked))
                    _apply_chinese_switch_ui(bool(checked))

                chinese_switch.checkedChanged.connect(_on_chinese_switch_toggled)
                _apply_chinese_switch_ui(is_save_to_chinese_dir_enabled())

                # 独立术语表控制条（与提示词完全解耦：默认不选为空，默认翻译后销毁）
                try:
                    from PyQt6.QtWidgets import QComboBox, QLineEdit, QPushButton

                    glossary_bar = QWidget(task_card)
                    glossary_layout = QHBoxLayout(glossary_bar)
                    glossary_layout.setContentsMargins(0, 4, 0, 0)
                    glossary_layout.setSpacing(8)

                    g_label = CaptionLabel("术语表:", glossary_bar)
                    g_label.setToolTip("独立于提示词文件的术语表（dict/glossaries/），默认为空")
                    g_combo = QComboBox(glossary_bar)
                    g_combo.setMinimumWidth(160)
                    g_combo.setToolTip("开始翻译时加载的初始术语表；选“不使用（默认空）”则从空白开始")

                    g_refresh = QPushButton("刷新", glossary_bar)
                    g_refresh.setFixedWidth(48)

                    save_label = CaptionLabel("保存提取的术语表:", glossary_bar)
                    save_label.setToolTip("关闭时自动提取的术语仅在本次翻译生效，结束后自动销毁；开启后保存到 dict/glossaries/")
                    save_switch = ToggleSwitch(
                        parent=glossary_bar,
                        checked=is_save_extracted_glossary_enabled(),
                    )
                    save_switch.setToolTip(save_label.toolTip())

                    name_input = QLineEdit(glossary_bar)
                    name_input.setPlaceholderText("保存名称（留空按目录名）")
                    name_input.setText(get_save_glossary_name())
                    name_input.setMaximumWidth(170)
                    name_input.setEnabled(is_save_extracted_glossary_enabled())

                    def _populate_glossary_combo() -> None:
                        selected = get_selected_glossary_path()
                        g_combo.blockSignals(True)
                        try:
                            g_combo.clear()
                            g_combo.addItem("不使用（默认空）", "")
                            for item in list_available_glossaries():
                                g_combo.addItem(item["name"], item["rel_path"])
                            idx = g_combo.findData(selected)
                            g_combo.setCurrentIndex(idx if idx >= 0 else 0)
                            if idx < 0 and selected:
                                set_selected_glossary_path("")
                        finally:
                            g_combo.blockSignals(False)

                    def _on_glossary_changed(_idx: int) -> None:
                        set_selected_glossary_path(str(g_combo.currentData() or ""))

                    def _on_save_switch_toggled(checked: bool) -> None:
                        set_save_extracted_glossary_enabled(bool(checked))
                        name_input.setEnabled(bool(checked))

                    def _on_save_name_changed(text: str) -> None:
                        set_save_glossary_name(text)

                    _populate_glossary_combo()
                    g_combo.currentIndexChanged.connect(_on_glossary_changed)
                    g_refresh.clicked.connect(_populate_glossary_combo)
                    save_switch.checkedChanged.connect(_on_save_switch_toggled)
                    name_input.textChanged.connect(_on_save_name_changed)

                    glossary_layout.addWidget(g_label)
                    glossary_layout.addWidget(g_combo)
                    glossary_layout.addWidget(g_refresh)
                    glossary_layout.addSpacing(8)
                    glossary_layout.addWidget(save_label)
                    glossary_layout.addWidget(save_switch)
                    glossary_layout.addWidget(name_input)
                    glossary_layout.addStretch(1)

                    next_row = task_layout.rowCount()
                    task_layout.addWidget(glossary_bar, next_row, 0, 1, 6)
                    self.custom_glossary_combo = g_combo
                    self.custom_save_glossary_switch = save_switch
                    self.custom_save_glossary_name = name_input
                except Exception as g_exc:
                    logger.warning("Failed to inject standalone glossary bar: %s", g_exc)
        except Exception as exc:
            logger.warning("Failed to inject Chinese directory switch into translation page: %s", exc)
        return page

    mod.create_translation_page = _hooked_create_translation_page
    mod._custom_chinese_patched = True

    # 如果 ui.main_page.view 已经导入并绑定了类属性 _create_translation_page，同步更新它
    for view_mod_name in ("ui.main_page.view", "desktop_qt_ui.ui.main_page.view"):
        view_mod = sys.modules.get(view_mod_name)
        if view_mod is not None and hasattr(view_mod, "MainView"):
            view_mod.MainView._create_translation_page = _hooked_create_translation_page
    return True


def _patch_main_view_module(mod: Any) -> bool:
    main_view_cls = getattr(mod, "MainView", None)
    if main_view_cls is None:
        return False
    # 确保 translation_page 已经打上补丁并同步到 MainView._create_translation_page
    patched_any = False
    for tp_name in ("ui.main_page.pages.translation_page", "desktop_qt_ui.ui.main_page.pages.translation_page"):
        tp_mod = sys.modules.get(tp_name)
        if tp_mod is not None and _patch_translation_page_module(tp_mod):
            main_view_cls._create_translation_page = tp_mod.create_translation_page
            patched_any = True
    return patched_any


def _patch_font_list_module(mod: Any) -> bool:
    if getattr(mod, "_custom_font_usage_patched", False):
        return True

    font_combo_cls = getattr(mod, "FontComboBox", None)
    if font_combo_cls is None:
        return False

    orig_on_selected = getattr(font_combo_cls, "_on_menu_font_selected", None)
    if callable(orig_on_selected):
        def _hooked_on_menu_font_selected(self, row: int):
            selected_value = ""
            try:
                if 0 <= row < self.count():
                    selected_value = str(self.itemData(row) or self.itemText(row) or "")
            except Exception:
                pass
            result = orig_on_selected(self, row)
            if selected_value:
                try:
                    record_font_used(selected_value)
                except Exception as exc:
                    logger.debug("Failed to record font usage: %s", exc)
            return result

        font_combo_cls._on_menu_font_selected = _hooked_on_menu_font_selected

    mod._custom_font_usage_patched = True
    logger.debug("Patched font_list to track frequent font usage (keeping native order)")
    return True


def _resolve_font_display_label(font_combo: Any, font_value: str) -> str:
    """将持久化的 font_value 转成当前语言友好的显示名称。"""
    val = str(font_value or "").strip()
    if not val:
        return ""
    try:
        idx = font_combo.findData(val)
        if idx >= 0:
            return str(font_combo.itemText(idx) or val)
    except Exception:
        pass
    try:
        font_list = sys.modules.get("utils.font_list") or sys.modules.get("desktop_qt_ui.utils.font_list")
        if font_list is None:
            from utils import font_list

        locale_code = font_combo._locale_code() if hasattr(font_combo, "_locale_code") else "zh_CN"
        include_system = getattr(font_combo, "_include_system_fonts", True)
        resolved = font_list._resolve_catalog_value(val, locale_code, include_system)
        idx = font_combo.findData(resolved)
        if idx >= 0:
            return str(font_combo.itemText(idx) or resolved)
        family, style = font_list.split_font_value(resolved)
        display, _aliases = font_list.localized_font_family(family, locale_code, style)
        return f"{display} - {style}" if style else display
    except Exception:
        return val


def _create_frequent_fonts_button(font_combo: Any, parent: Any) -> Any:
    """在字体下拉框右侧创建「常用字体 ▾」快捷菜单按钮（上限 10 个）。"""
    from PyQt6.QtGui import QAction
    from PyQt6.QtWidgets import QSizePolicy
    from qfluentwidgets import DropDownPushButton, RoundMenu

    btn = DropDownPushButton("常用字体", parent)
    btn.setToolTip("按最近使用顺序快捷选用字体（最多保留 10 个）")
    btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
    try:
        target_h = max(28, int(font_combo.sizeHint().height()))
        btn.setFixedHeight(target_h)
    except Exception:
        pass

    def _build_menu() -> Any:
        m = RoundMenu(parent=btn)
        m._hovered_font_map = {}

        top_fonts = get_top_frequent_fonts(limit=MAX_FREQUENT_FONTS)
        current_family = ""
        try:
            current_family = str(font_combo.currentFamily() or "")
        except Exception:
            pass
        current_key = current_family.casefold()

        if not top_fonts:
            empty_act = QAction("暂无常用字体（选用后自动收录）", m)
            empty_act.setEnabled(False)
            m.addAction(empty_act)
        else:
            seen_display_keys: set[str] = set()
            added_count = 0

            for font_val in top_fonts:
                if added_count >= MAX_FREQUENT_FONTS:
                    break
                label = _resolve_font_display_label(font_combo, font_val)
                dedup_key = font_val.casefold()
                if dedup_key in seen_display_keys:
                    continue
                seen_display_keys.add(dedup_key)

                action = QAction(label, m)
                action.setToolTip(label)
                if current_key and dedup_key == current_key:
                    action.setCheckable(True)
                    action.setChecked(True)

                def _apply_font(_checked=False, fv=font_val):
                    try:
                        record_font_used(fv)
                    except Exception as exc:
                        logger.debug("Failed to record frequent font click: %s", exc)
                    try:
                        font_combo.setCurrentFamily(fv)
                    except Exception as exc:
                        logger.warning("Failed to apply frequent font %s: %s", fv, exc)

                action.triggered.connect(_apply_font)
                m.addAction(action)
                m._hovered_font_map[action] = font_val
                added_count += 1

            if added_count > 0:
                m.addSeparator()
                clear_act = QAction("清空常用字体", m)
                clear_act.triggered.connect(clear_font_usage)
                m.addAction(clear_act)

        def _on_menu_hovered(action: Any) -> None:
            fv = m._hovered_font_map.get(action)
            if fv and hasattr(font_combo, "fontPreviewChanged"):
                try:
                    font_combo.fontPreviewChanged.emit(fv)
                except Exception:
                    pass

        def _on_menu_about_to_hide() -> None:
            if hasattr(font_combo, "fontPreviewChanged"):
                try:
                    font_combo.fontPreviewChanged.emit("")
                except Exception:
                    pass

        m.hovered.connect(_on_menu_hovered)
        m.aboutToHide.connect(_on_menu_about_to_hide)
        m.adjustSize()
        return m

    btn.setMenu(_build_menu())

    orig_show_menu = getattr(btn, "_showMenu", None)
    if callable(orig_show_menu):
        def _hooked_show_menu():
            new_menu = _build_menu()
            old_menu = btn.menu()
            btn.setMenu(new_menu)
            if old_menu is not None and old_menu is not new_menu:
                try:
                    old_menu.deleteLater()
                except Exception:
                    pass
            return orig_show_menu()

        btn._showMenu = _hooked_show_menu

    return btn


def _patch_property_panel_module(mod: Any) -> bool:
    cls = getattr(mod, "PropertyPanel", None)
    if cls is None:
        return False
    if getattr(cls, "_custom_frequent_font_patched", False):
        return True

    orig_create_style_section = getattr(cls, "_create_style_section", None)
    if not callable(orig_create_style_section):
        return False

    def _hooked_create_style_section(self, layout):
        orig_create_style_section(self, layout)
        try:
            from PyQt6.QtWidgets import QFormLayout, QHBoxLayout, QSizePolicy, QWidget

            font_combo = getattr(self, "font_family_combo", None)
            if font_combo is None:
                return

            # font_combo 已通过 style_layout.addRow(...) 挂载到 style_card 下，
            # 此时 content_widget 尚未加入 scroll_area，因此直接从 font_combo 的父容器取 QFormLayout。
            parent_card = font_combo.parentWidget()
            target_form = parent_card.layout() if parent_card is not None else None
            if not isinstance(target_form, QFormLayout):
                return

            target_row, target_role = target_form.getWidgetPosition(font_combo)
            if target_row < 0:
                return

            # 字体下拉框保持原样独占一行；在其下方单独插入一行「常用字体:」
            from qfluentwidgets import BodyLabel

            freq_btn = _create_frequent_fonts_button(font_combo, parent_card)
            freq_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            freq_label = BodyLabel("常用字体:", parent_card)
            target_form.insertRow(target_row + 1, freq_label, freq_btn)

            self.frequent_fonts_label = freq_label
            self.frequent_fonts_button = freq_btn
        except Exception as exc:
            logger.warning("Failed to inject frequent fonts button into PropertyPanel: %s", exc)

    cls._create_style_section = _hooked_create_style_section
    cls._custom_frequent_font_patched = True
    logger.debug("Patched PropertyPanel with frequent fonts menu button")
    return True


def _patch_rich_text_editor_components_module(mod: Any) -> bool:
    panel_cls = getattr(mod, "StyleRunCard", None)
    if panel_cls is None:
        return False
    if getattr(panel_cls, "_custom_frequent_font_patched", False):
        return True

    orig_create_row = getattr(panel_cls, "_create_property_row", None)
    if not callable(orig_create_row):
        return False

    def _hooked_create_property_row(self, key: str, ruby_draft_text):
        row = orig_create_row(self, key, ruby_draft_text)
        if key == "F":
            try:
                from PyQt6.QtWidgets import QHBoxLayout, QSizePolicy, QVBoxLayout, QWidget
                from qfluentwidgets import CaptionLabel

                font_combo = self.controls.get("F") if hasattr(self, "controls") else None
                if font_combo is not None:
                    # 外包一层竖向容器：第一行保持原字体行不变，第二行放「常用字体」按钮
                    wrapper = QWidget(self)
                    wrapper_layout = QVBoxLayout(wrapper)
                    wrapper_layout.setContentsMargins(0, 0, 0, 0)
                    wrapper_layout.setSpacing(5)
                    row.setParent(wrapper)
                    wrapper_layout.addWidget(row)

                    freq_row = QWidget(wrapper)
                    freq_layout = QHBoxLayout(freq_row)
                    freq_layout.setContentsMargins(0, 0, 0, 0)
                    freq_layout.setSpacing(5)
                    # 与上方“键名+名称”两列对齐
                    spacer_key = CaptionLabel("", freq_row)
                    spacer_key.setFixedWidth(30)
                    freq_label = CaptionLabel("常用字体", freq_row)
                    freq_label.setMinimumWidth(84)
                    freq_label.setMaximumWidth(116)
                    freq_btn = _create_frequent_fonts_button(font_combo, freq_row)
                    freq_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
                    freq_layout.addWidget(spacer_key)
                    freq_layout.addWidget(freq_label)
                    freq_layout.addWidget(freq_btn, 1)
                    # 右侧留出与 × 按钮等宽的空位
                    tail = QWidget(freq_row)
                    tail.setFixedWidth(24)
                    freq_layout.addWidget(tail)
                    wrapper_layout.addWidget(freq_row)

                    self.frequent_fonts_button = freq_btn
                    return wrapper
            except Exception as exc:
                logger.debug("Failed to inject frequent fonts button into StyleRunCard: %s", exc)
        return row

    panel_cls._create_property_row = _hooked_create_property_row
    panel_cls._custom_frequent_font_patched = True
    logger.debug("Patched StyleRunCard with frequent fonts menu button")
    return True


_FONT_CACHE_INDEX_MTIME_NS: int | None = None


def _load_font_cache_index() -> Dict[str, Any]:
    global _FONT_CACHE_INDEX, _FONT_CACHE_INDEX_MTIME_NS
    with _FONT_CACHE_LOCK:
        current_mtime_ns: int | None = None
        try:
            if os.path.isfile(FONT_CACHE_INDEX_PATH):
                current_mtime_ns = os.stat(FONT_CACHE_INDEX_PATH).st_mtime_ns
        except Exception:
            current_mtime_ns = None
        if _FONT_CACHE_INDEX is not None and current_mtime_ns == _FONT_CACHE_INDEX_MTIME_NS:
            return _FONT_CACHE_INDEX
        data: Dict[str, Any] = {}
        try:
            if os.path.isfile(FONT_CACHE_INDEX_PATH):
                with open(FONT_CACHE_INDEX_PATH, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    data = loaded
        except Exception as exc:
            logger.debug("Failed to load font cache index: %s", exc)
        _FONT_CACHE_INDEX = data
        _FONT_CACHE_INDEX_MTIME_NS = current_mtime_ns
        return _FONT_CACHE_INDEX


def _save_font_cache_index(index: Dict[str, Any]) -> None:
    global _FONT_CACHE_INDEX_MTIME_NS
    with _FONT_CACHE_LOCK:
        try:
            os.makedirs(FONT_CACHE_DIR, exist_ok=True)
            tmp_path = f"{FONT_CACHE_INDEX_PATH}.{os.getpid()}.{threading.get_ident()}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(index, f, ensure_ascii=False)
            os.replace(tmp_path, FONT_CACHE_INDEX_PATH)
            try:
                _FONT_CACHE_INDEX_MTIME_NS = os.stat(FONT_CACHE_INDEX_PATH).st_mtime_ns
            except Exception:
                _FONT_CACHE_INDEX_MTIME_NS = None
        except Exception as exc:
            logger.debug("Failed to save font cache index: %s", exc)


def _patch_fonts_runtime_module(mod: Any) -> bool:
    """为需要去掉 Qt 方括号的字体（如 [toolbox] 系列）添加本地磁盘缓存，跳过每次启动重打包字库的耗时。"""
    if getattr(mod, "_custom_font_cache_patched", False):
        return True

    orig_sanitize = getattr(mod, "_sanitized_font_bytes", None)
    orig_register = getattr(mod, "register_font_file", None)
    if not callable(orig_sanitize) or not callable(orig_register):
        return False

    def _get_cached_sanitized_entry(norm_key: str, signature: list[int]):
        index = _load_font_cache_index()
        with _FONT_CACHE_LOCK:
            entry = index.get(norm_key)
            if not isinstance(entry, dict) or entry.get("sig") != signature:
                return None
            cache_file = entry.get("cache_file")
            if not cache_file:
                return None
            cache_path = os.path.join(FONT_CACHE_DIR, cache_file)
            if not os.path.isfile(cache_path):
                return None
            return cache_path, list(entry.get("original_names") or [])

    def _store_sanitized_cache(path: str, norm_key: str, signature: list[int], data: bytes, original_names: list[str]) -> str | None:
        try:
            os.makedirs(FONT_CACHE_DIR, exist_ok=True)
            ext = os.path.splitext(path)[1].lower() or ".ttf"
            digest = hashlib.sha1(norm_key.encode("utf-8")).hexdigest()[:16]
            cache_filename = f"{digest}{ext}"
            cache_path = os.path.join(FONT_CACHE_DIR, cache_filename)
            tmp_font = f"{cache_path}.{os.getpid()}.{threading.get_ident()}.tmp"
            with open(tmp_font, "wb") as f:
                f.write(data)
            os.replace(tmp_font, cache_path)
            index = _load_font_cache_index()
            with _FONT_CACHE_LOCK:
                index[norm_key] = {
                    "sig": signature,
                    "cache_file": cache_filename,
                    "original_names": list(original_names),
                }
            _save_font_cache_index(index)
            return cache_path
        except Exception as exc:
            logger.debug("Failed to write font cache for %s: %s", path, exc)
            return None

    def _cached_sanitized_font_bytes(path: str):
        if not path.lower().endswith((".ttf", ".otf")):
            return None, []
        try:
            stat = os.stat(path)
            signature = [stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]
            norm_key = mod._font_registration_key(path)
            hit = _get_cached_sanitized_entry(norm_key, signature)
            if hit is not None:
                cache_path, original_names = hit
                with open(cache_path, "rb") as f:
                    return f.read(), original_names
        except Exception:
            signature = None
            norm_key = None

        data, original_names = orig_sanitize(path)
        if data is not None and signature is not None and norm_key is not None:
            _store_sanitized_cache(path, norm_key, signature, data, original_names)
        return data, original_names

    def _cached_register_font_file(path: str) -> list:
        from PyQt6.QtGui import QFontDatabase, QGuiApplication

        if QGuiApplication.instance() is None:
            return []
        key = mod._font_registration_key(path)
        try:
            stat = os.stat(path)
            signature = (stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        except OSError:
            return orig_register(path)

        cached = mod._font_families_cache.get(key)
        if cached is not None and mod._font_file_signatures.get(key) == signature:
            return cached

        # 如果已知是方括号字体且磁盘缓存命中，直接向 Qt 注册缓存后的净化字体文件，省去原字体探测与重打包
        if key not in mod._font_registration_ids:
            hit = _get_cached_sanitized_entry(key, list(signature))
            if hit is not None:
                cache_path, original_names = hit
                try:
                    font_id = QFontDatabase.addApplicationFont(cache_path)
                    if font_id >= 0:
                        families = [
                            name
                            for name in QFontDatabase.applicationFontFamilies(font_id)
                            if name and not mod.qt_family_is_ambiguous(name)
                        ]
                        if families:
                            mod._font_registration_ids[key] = font_id
                            mod._font_file_signatures[key] = signature
                            mod._font_families_cache[key] = families
                            mod._font_original_names[key] = tuple(original_names)
                            mod._font_registry_changed()
                            return families
                        QFontDatabase.removeApplicationFont(font_id)
                except Exception as exc:
                    logger.debug("Fast cached font registration fallback for %s: %s", path, exc)

        return orig_register(path)

    mod._sanitized_font_bytes = _cached_sanitized_font_bytes
    mod.register_font_file = _cached_register_font_file
    mod._custom_font_cache_patched = True
    logger.debug("Patched text_render._fonts with persistent sanitized font cache")
    return True


def _rgb_to_hex(color_val: Any) -> str | None:
    if isinstance(color_val, str):
        text = color_val.strip()
        if text:
            return text
        return None
    if isinstance(color_val, (list, tuple)) and len(color_val) >= 3:
        try:
            r = max(0, min(255, int(color_val[0])))
            g = max(0, min(255, int(color_val[1])))
            b = max(0, min(255, int(color_val[2])))
            return f"#{r:02x}{g:02x}{b:02x}"
        except (TypeError, ValueError):
            return None
    return None


def _build_copied_style_patch(controller: Any, clipboard_data: dict) -> dict:
    """从复制的源文本框提取 6 个核心样式属性：字体、字体颜色、描边颜色、描边宽度、行间距、字间距。"""
    render_defaults = None
    try:
        render_defaults = controller.config_service.get_config().render
    except Exception:
        pass

    patch: dict[str, Any] = {}

    # 1. 字体
    font_family = clipboard_data.get("font_family")
    if font_family is None and render_defaults is not None:
        font_family = getattr(render_defaults, "font_family", "") or ""
    patch["font_family"] = "" if font_family is None else str(font_family)

    # 2. 字体颜色（优先 font_color，其次 fg_colors）
    font_color = _rgb_to_hex(clipboard_data.get("font_color"))
    if not font_color:
        font_color = _rgb_to_hex(clipboard_data.get("fg_colors"))
    if not font_color and render_defaults is not None:
        font_color = _rgb_to_hex(getattr(render_defaults, "font_color", None))
    patch["font_color"] = font_color or "#000000"

    # 3. 描边颜色（优先 stroke_color，其次 bg_colors / bg_color）
    stroke_color = (
        _rgb_to_hex(clipboard_data.get("stroke_color"))
        or _rgb_to_hex(clipboard_data.get("bg_colors"))
        or _rgb_to_hex(clipboard_data.get("bg_color"))
        or "#ffffff"
    )
    patch["stroke_color"] = stroke_color

    def _safe_float(val: Any, default: float) -> float:
        if val is None:
            return default
        try:
            return float(val)
        except (TypeError, ValueError):
            return default

    # 4. 描边宽度
    stroke_width = clipboard_data.get("stroke_width")
    patch["stroke_width"] = _safe_float(stroke_width, 0.07)

    # 5. 行间距
    line_spacing = clipboard_data.get("line_spacing")
    if line_spacing is None:
        line_spacing = getattr(render_defaults, "line_spacing", None) if render_defaults is not None else None
    patch["line_spacing"] = _safe_float(line_spacing, 1.0)

    # 6. 字间距
    letter_spacing = clipboard_data.get("letter_spacing")
    if letter_spacing is None:
        letter_spacing = getattr(render_defaults, "letter_spacing", None) if render_defaults is not None else None
    patch["letter_spacing"] = _safe_float(letter_spacing, 1.0)

    return patch


def _patch_editor_controller_module(mod: Any) -> bool:
    cls = getattr(mod, "EditorController", None)
    if cls is None:
        return False
    if getattr(cls, "_custom_style_paste_patched", False):
        return True

    def paste_regions_style(self, region_indices: list) -> bool:
        """将剪贴板源框的字体/字体颜色/描边颜色/描边宽度/行间距/字间距批量粘贴到选中文本框。"""
        if not region_indices:
            return False
        clipboard_data = self.history_service.paste_from_clipboard()
        if isinstance(clipboard_data, list):
            clipboard_data = clipboard_data[0] if clipboard_data else None
        if not isinstance(clipboard_data, dict):
            self.logger.warning("No copied region data available")
            return False

        patch = _build_copied_style_patch(self, clipboard_data)
        self.update_region_style_patch(list(region_indices), patch)
        return True

    def _hooked_paste_region_style(self, region_index: int):
        return paste_regions_style(self, [region_index])

    cls.paste_regions_style = paste_regions_style
    cls.paste_region_style = _hooked_paste_region_style
    cls._custom_style_paste_patched = True
    logger.debug("Patched EditorController for batch 6-field style paste")
    return True


def _patch_shortcut_manager_module(mod: Any) -> bool:
    cls = getattr(mod, "EditorShortcutManager", None)
    if cls is None:
        return False
    if getattr(cls, "_custom_style_paste_patched", False):
        return True

    orig_handle_paste = getattr(cls, "_handle_paste", None)
    if not callable(orig_handle_paste):
        return False

    def _hooked_handle_paste(self, focused_widget):
        if self.is_text_widget(focused_widget):
            focused_widget.paste()
            return

        selected_regions = self.editor_view.model.get_selection()
        if selected_regions:
            has_region = bool(
                getattr(self.controller, "history_service", None)
                and self.controller.history_service.has_clipboard_data()
            )
            if has_region and hasattr(self.controller, "paste_regions_style"):
                self.controller.paste_regions_style(list(selected_regions))
                return
        return orig_handle_paste(self, focused_widget)

    cls._handle_paste = _hooked_handle_paste
    cls._custom_style_paste_patched = True
    logger.debug("Patched ShortcutManager._handle_paste for batch style paste")
    return True


def _patch_editor_view_module(mod: Any) -> bool:
    cls = getattr(mod, "EditorView", None)
    if cls is None:
        return False
    if getattr(cls, "_custom_style_paste_patched", False):
        return True

    orig_paste_panel = getattr(cls, "_handle_paste_from_panel", None)
    if not callable(orig_paste_panel):
        return False

    def _hooked_handle_paste_from_panel(self):
        selected_regions = self.model.get_selection()
        if selected_regions and hasattr(self.controller, "paste_regions_style"):
            has_region = bool(
                getattr(self.controller, "history_service", None)
                and self.controller.history_service.has_clipboard_data()
            )
            if has_region:
                self.controller.paste_regions_style(list(selected_regions))
                return
        return orig_paste_panel(self)

    cls._handle_paste_from_panel = _hooked_handle_paste_from_panel
    cls._custom_style_paste_patched = True
    logger.debug("Patched EditorView._handle_paste_from_panel for batch style paste")
    return True


def _patch_graphics_view_input_module(mod: Any) -> bool:
    cls = getattr(mod, "GraphicsViewInputMixin", None)
    if cls is None:
        return False
    if getattr(cls, "_custom_style_paste_patched", False):
        return True

    orig_paste_style = getattr(cls, "_paste_region_style", None)
    if callable(orig_paste_style):
        def _hooked_paste_region_style(self):
            selected_regions = self.model.get_selection()
            if selected_regions and self.controller and hasattr(self.controller, "paste_regions_style"):
                self.controller.paste_regions_style(list(selected_regions))
                return
            return orig_paste_style(self)

        cls._paste_region_style = _hooked_paste_region_style

    cls._custom_style_paste_patched = True
    logger.debug("Patched GraphicsViewInputMixin._paste_region_style")
    return True


_HAYAI_V27_COMMIT = "f5f0f617f5148f760074f743e25576f381992c34"
_HAYAI_V27_HF_BASE = (
    f"https://huggingface.co/JustANormalTinkerer/hayai-ocr-v2.7-supernova/resolve/{_HAYAI_V27_COMMIT}"
)
_HAYAI_V27_MIRROR_BASE = (
    f"https://hf-mirror.com/JustANormalTinkerer/hayai-ocr-v2.7-supernova/resolve/{_HAYAI_V27_COMMIT}"
)


def _hayai_v27_mapping(filename: str, sha256: str) -> dict[str, Any]:
    return {
        "url": [
            f"{_HAYAI_V27_HF_BASE}/{filename}",
            f"{_HAYAI_V27_MIRROR_BASE}/{filename}",
        ],
        "hash": sha256,
        "file": os.path.join("hayai-ocr-v2.7-supernova", filename),
    }


def _patch_config_ocr_enum_module(mod: Any) -> bool:
    ocr_enum = getattr(mod, "Ocr", None)
    if ocr_enum is None:
        return False

    for value in ("hayai_ocr_v2_7", "baberu_ocr"):
        if value in getattr(ocr_enum, "_member_map_", {}):
            continue
        member = str.__new__(ocr_enum, value)
        member._name_ = value
        member._value_ = value
        member.__objclass__ = ocr_enum
        member.__init__(value)
        ocr_enum._value2member_map_[value] = member
        ocr_enum._member_map_[value] = member
        ocr_enum._member_names_.append(value)
        type.__setattr__(ocr_enum, value, member)
        logger.debug("Injected Ocr.%s enum member", value)
    return True


def _get_hayai_v27_ocr_class():
    import torch
    from PIL import Image
    from manga_translator.ocr.model_hayai import ModelHayaiOCR
    from manga_translator.ocr.model_paddleocr_vl import ModelPaddleOCRVL
    from manga_translator.utils.image_modes import normalize_rgb_image

    class ModelHayaiOCRV27(ModelHayaiOCR):
        """Hayai OCR v2.7 Supernova local OCR backend."""

        MODEL_DIR_NAME = "hayai-ocr-v2.7-supernova"
        _MODEL_MAPPING = {
            "readme": _hayai_v27_mapping(
                "README.md",
                "8d6366c076accb034068d4ee2d4325bc62f0ba251a2c22cbf3ac373dcd4bba2a",
            ),
            "config": _hayai_v27_mapping(
                "config.json",
                "e5cf0e59b888ef29155edb40b28f42184b1e22523fca3b38ba62261e743cb91b",
            ),
            "configuration": _hayai_v27_mapping(
                "configuration_hayai.py",
                "bbff66c6a1bb7ee2f8097359992546e1c440b65285c608c22c41b204d13927fe",
            ),
            "model": _hayai_v27_mapping(
                "model.safetensors",
                "a531fc49ff0ec978f0c1eb377d853bdbe9a400559afc1d15de53d1e1bf4767b1",
            ),
            "modeling": _hayai_v27_mapping(
                "modeling_hayai.py",
                "106da8660e78aec0b6174d71e9045a2ad0022691e8a5bd0b2e9cb157b50d987a",
            ),
            "preprocessor_config": _hayai_v27_mapping(
                "preprocessor_config.json",
                "bd64b7f81adb30a4d6ab4a24cda78ddad3eced0c1dfa6c58d87ed10dd069de95",
            ),
            "processing": _hayai_v27_mapping(
                "processing_hayai.py",
                "b7ab25241456e6d3e20d74dedb33c22ef7aeb9c841d378c3f8da096029fc0142",
            ),
            "processor_config": _hayai_v27_mapping(
                "processor_config.json",
                "0da16f576f41bc6ab34f456d2cc2a9ef89b9076d68b9e86b612bfb94da5478cb",
            ),
            "tokenizer": _hayai_v27_mapping(
                "tokenizer.json",
                "f8a0a909c628a684fe463094614e236a8b1d3609e7770f77e7beafaf1056bf13",
            ),
            "tokenizer_config": _hayai_v27_mapping(
                "tokenizer_config.json",
                "6fb6c69afaedf1275872d3e62e276fd4467bd00da7a84cbbb5566a2cd28f58f6",
            ),
            "color_model": dict(ModelPaddleOCRVL._MODEL_MAPPING["color_model"]),
            "color_dict": dict(ModelPaddleOCRVL._MODEL_MAPPING["color_dict"]),
        }

        async def _download(self):
            os.makedirs(self._get_file_path(self.MODEL_DIR_NAME), exist_ok=True)
            # 绕过父类对 hayai-ocr-v2/processor 的目录创建，直接走 OfflineOCR._download
            await ModelPaddleOCRVL._download(self)

        async def _load(self, device: str):
            if device == "cuda" and torch.cuda.is_available():
                self.device = "cuda"
                self.use_gpu = True
                model_dtype = torch.float16
            elif device == "mps" and hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
                self.device = "mps"
                self.use_gpu = True
                model_dtype = torch.float16
            else:
                self.device = "cpu"
                self.use_gpu = False
                model_dtype = torch.float32

            self.model_dtype = model_dtype
            from transformers import AutoModel, AutoProcessor

            model_path = self._get_file_path(self.MODEL_DIR_NAME)
            self.processor = AutoProcessor.from_pretrained(
                model_path,
                trust_remote_code=True,
                local_files_only=True,
            )
            self.tokenizer = getattr(self.processor, "tokenizer", None)
            self.model = AutoModel.from_pretrained(
                model_path,
                trust_remote_code=True,
                local_files_only=True,
                dtype=model_dtype,
                device_map=self.device if self.device != "cpu" else None,
            )
            if self.device == "cpu":
                self.model = self.model.to(self.device)
            self.model.eval()
            await self._load_color_model(device)

        async def _unload(self):
            if getattr(self, "model", None) is not None and hasattr(self.model, "_engines"):
                try:
                    self.model._engines.clear()
                except Exception:
                    pass
            await super()._unload()

        def _recognize_single(self, img, prompt_text: str) -> str:
            if not isinstance(img, Image.Image):
                pil_img = Image.fromarray(img)
            else:
                pil_img = img
            pil_img = normalize_rgb_image(pil_img)

            text = self.model.ocr(
                pil_img,
                processor=self.processor,
                max_new_tokens=128,
                max_patches="auto",
                use_cuda_graph=False,
                dtype=getattr(self, "model_dtype", torch.float16 if self.device != "cpu" else torch.float32),
            )
            return str(text or "").strip()

        async def _infer(self, image, textlines, config, verbose: bool = False, bubble_mask=None):
            import numpy as np

            text_height = 48
            ignore_bubble = config.ignore_bubble
            use_model_bubble_filter = bool(getattr(config, "use_model_bubble_filter", False))
            image_height, image_width = image.shape[:2]

            quadrilaterals = list(self._generate_text_direction(textlines))
            pending = []
            crop_pil_images = []

            for idx, (q, direction) in enumerate(quadrilaterals):
                q.assigned_direction = direction
                x1 = max(int(np.floor(q.pts[:, 0].min())), 0)
                y1 = max(int(np.floor(q.pts[:, 1].min())), 0)
                x2 = min(int(np.ceil(q.pts[:, 0].max())) + 1, image_width)
                y2 = min(int(np.ceil(q.pts[:, 1].max())) + 1, image_height)
                region_img = image[y1:y2, x1:x2]
                if region_img.size == 0:
                    region_img = np.full((2, 2, 3), 255, dtype=np.uint8)

                if ignore_bubble > 0 or use_model_bubble_filter:
                    filter_region = q.get_transformed_region(image, direction, text_height)
                    should_ignore = self._should_ignore_region(
                        filter_region, ignore_bubble, image, q, config, bubble_mask=bubble_mask
                    )
                    self._cleanup_ocr_memory(filter_region)
                    if should_ignore:
                        self.logger.info(
                            f"[FILTERED] Region {idx} ignored - Non-bubble area detected "
                            f"(ignore_bubble={ignore_bubble}, model_filter={use_model_bubble_filter})"
                        )
                        continue

                pil_img = normalize_rgb_image(Image.fromarray(region_img))
                pending.append((idx, q, direction))
                crop_pil_images.append(pil_img)

            if not pending:
                return []

            try:
                texts = self.model.ocr(
                    crop_pil_images,
                    processor=self.processor,
                    max_new_tokens=128,
                    max_patches="auto",
                    use_cuda_graph=False,
                    dtype=getattr(self, "model_dtype", torch.float16 if self.device != "cpu" else torch.float32),
                    batch_size=16,
                )
            except Exception as exc:
                self.logger.warning(f"Hayai v2.7 batch OCR fallback to per-region: {exc}")
                texts = []
                for pil_img in crop_pil_images:
                    try:
                        texts.append(self._recognize_single(pil_img, ""))
                    except Exception as inner_exc:
                        self.logger.error(f"Region OCR failed: {inner_exc}")
                        texts.append("")

            output_regions = []
            for (idx, q, direction), raw_text in zip(pending, texts):
                text = str(raw_text or "").strip()
                if not text:
                    self.logger.info(f"[EMPTY] Region {idx} - No text detected")
                    q.text = ""
                    q.prob = 0.0
                else:
                    self.logger.info(f"[OCR] Region {idx}: {text}")
                    q.text = text
                    q.prob = 0.9
                self._estimate_colors_48px(image, q, direction)
                output_regions.append(q)

            return output_regions

    return ModelHayaiOCRV27


_BABERU_COMMIT = "b9868433dbda3ed9ba1357d008599ff4ada873d5"
_BABERU_HF_BASE = (
    f"https://huggingface.co/genshiai-daichi/baberu-ocr/resolve/{_BABERU_COMMIT}"
)
_BABERU_MIRROR_BASE = (
    f"https://hf-mirror.com/genshiai-daichi/baberu-ocr/resolve/{_BABERU_COMMIT}"
)


def _baberu_mapping(filename: str, sha256: str) -> dict[str, Any]:
    return {
        "url": [
            f"{_BABERU_HF_BASE}/{filename}",
            f"{_BABERU_MIRROR_BASE}/{filename}",
        ],
        "hash": sha256,
        "file": os.path.join("baberu-ocr", *filename.split("/")),
    }


def _get_baberu_ocr_class():
    import torch
    from PIL import Image
    from manga_translator.ocr.model_hayai import ModelHayaiOCR
    from manga_translator.ocr.model_paddleocr_vl import ModelPaddleOCRVL
    from manga_translator.utils.image_modes import normalize_rgb_image

    class ModelBaberuOCR(ModelHayaiOCR):
        """Baberu OCR (DINOv2 + 6-layer GQA decoder, ~115M) local OCR backend."""

        MODEL_DIR_NAME = "baberu-ocr"
        _MODEL_MAPPING = {
            "config": _baberu_mapping(
                "config.json",
                "243f4199d5f9dc702480895d5c85085bf72a7ccd19fd56c2b57074b15f16a6b0",
            ),
            "generation_config": _baberu_mapping(
                "generation_config.json",
                "1941f05f35c3528c002f1577d5ab32454313d09a556f22c687384d1893fd968f",
            ),
            "configuration": _baberu_mapping(
                "configuration_baberu.py",
                "1746d4c5f20851a7f1db1ab996c7e4d6c0e22a30068e932951b114d47dce0a36",
            ),
            "modeling": _baberu_mapping(
                "modeling_baberu.py",
                "1cb3601d3712430784c3ed091d3b146b5454c7fe00bbab235e85a7255c34e47d",
            ),
            "tokenization": _baberu_mapping(
                "tokenization_baberu.py",
                "e3045630779ce61d71877cefb6034172e2defd5e0be5611c45dedbaebcdf035c",
            ),
            "inference": _baberu_mapping(
                "inference.py",
                "7320ae2bd874a3237495693e2556949105e097a2283887ac42d6bbd804d2ddc2",
            ),
            "model": _baberu_mapping(
                "model.safetensors",
                "653e08348a6cc7e91222a784c339d89904208d9e86ca31321837f592ef718d99",
            ),
            "tokenizer_config": _baberu_mapping(
                "tokenizer/tokenizer_config.json",
                "c6c8004b1d310bd7c56455387c25cdf4da28594bbd5713aaa3fddfd5eac8f483",
            ),
            "tokenizer_vocab": _baberu_mapping(
                "tokenizer/vocab.json",
                "681de4eb83154a397af49e2ddae4705041b12a22e16fe00860b829e889e5f47c",
            ),
            "color_model": dict(ModelPaddleOCRVL._MODEL_MAPPING["color_model"]),
            "color_dict": dict(ModelPaddleOCRVL._MODEL_MAPPING["color_dict"]),
        }

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._logits_processors = None

        async def _download(self):
            os.makedirs(self._get_file_path(self.MODEL_DIR_NAME, "tokenizer"), exist_ok=True)
            await ModelPaddleOCRVL._download(self)

        async def _load(self, device: str):
            if device == "cuda" and torch.cuda.is_available():
                self.device = "cuda"
                self.use_gpu = True
                model_dtype = torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
            elif device == "mps" and hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
                self.device = "mps"
                self.use_gpu = True
                model_dtype = torch.float16
            else:
                self.device = "cpu"
                self.use_gpu = False
                model_dtype = torch.float32

            import importlib.util
            from safetensors.torch import load_file as load_safetensors
            from transformers import BitImageProcessor, LogitsProcessorList

            model_path = self._get_file_path(self.MODEL_DIR_NAME)

            def _load_local_mod(mod_name: str, file_name: str):
                full_path = os.path.join(model_path, file_name)
                spec = importlib.util.spec_from_file_location(mod_name, full_path)
                module = importlib.util.module_from_spec(spec)
                sys.modules[mod_name] = module
                spec.loader.exec_module(module)
                return module

            added_path = False
            if model_path not in sys.path:
                sys.path.insert(0, model_path)
                added_path = True
            try:
                cfg_mod = _load_local_mod("configuration_baberu", "configuration_baberu.py")
                mdl_mod = _load_local_mod("modeling_baberu", "modeling_baberu.py")
                tok_mod = _load_local_mod("tokenization_baberu", "tokenization_baberu.py")
                inf_mod = _load_local_mod("baberu_inference", "inference.py")
            finally:
                if added_path and model_path in sys.path:
                    sys.path.remove(model_path)

            config = cfg_mod.BaberuOCRConfig.from_pretrained(model_path)
            self.model = mdl_mod.BaberuOCRModel(config)
            self.model.load_state_dict(
                load_safetensors(os.path.join(model_path, "model.safetensors")),
                strict=False,
            )
            self.model = self.model.to(device=self.device, dtype=model_dtype).eval()

            tok_dir = os.path.join(model_path, "tokenizer")
            self.tokenizer = tok_mod.BaberuTokenizer.from_pretrained(
                tok_dir if os.path.isdir(tok_dir) else model_path
            )
            # 100% 离线等价 DINOv2 224x224 整框无裁切预处理
            self.processor = BitImageProcessor(
                do_resize=True,
                size={"height": 224, "width": 224},
                resample=3,
                do_center_crop=False,
                do_rescale=True,
                rescale_factor=1.0 / 255.0,
                do_normalize=True,
                image_mean=[0.485, 0.456, 0.406],
                image_std=[0.229, 0.224, 0.225],
            )
            content_ids = inf_mod._build_content_ids(self.tokenizer)
            self._logits_processors = LogitsProcessorList(
                [inf_mod.CapContentRun(content_ids, max_run=12, max_symbol_run=16)]
            )
            await self._load_color_model(device)

        async def _unload(self):
            await super()._unload()
            self._logits_processors = None

        def _recognize_single(self, img, prompt_text: str) -> str:
            if not isinstance(img, Image.Image):
                pil_img = Image.fromarray(img)
            else:
                pil_img = img
            pil_img = normalize_rgb_image(pil_img)

            pixel_values = self.processor(pil_img, return_tensors="pt")["pixel_values"].to(
                device=self.device,
                dtype=self.model.dtype,
            )
            input_ids = torch.tensor([[self.tokenizer.bos_token_id]], device=self.device)
            with torch.inference_mode():
                output_ids = self.model.generate(
                    input_ids=input_ids,
                    pixel_values=pixel_values,
                    max_new_tokens=256,
                    do_sample=False,
                    repetition_penalty=1.2,
                    logits_processor=self._logits_processors,
                    eos_token_id=self.tokenizer.eos_token_id,
                    pad_token_id=self.tokenizer.pad_token_id,
                    bos_token_id=self.tokenizer.bos_token_id,
                    use_cache=True,
                )
            pred_ids = output_ids[0, input_ids.shape[1]:].detach().cpu().tolist()
            return self.tokenizer.decode(pred_ids, skip_special_tokens=True).strip()

    return ModelBaberuOCR


def _patch_ocr_registry_module(mod: Any) -> bool:
    ocrs = getattr(mod, "OCRS", None)
    if not isinstance(ocrs, dict):
        return False

    cfg_mod = sys.modules.get("manga_translator.config")
    if cfg_mod is None:
        return False
    _patch_config_ocr_enum_module(cfg_mod)

    ocr_enum = getattr(cfg_mod, "Ocr", None)
    if ocr_enum is None:
        return False

    registrations = (
        ("hayai_ocr_v2_7", _get_hayai_v27_ocr_class),
        ("baberu_ocr", _get_baberu_ocr_class),
    )
    for attr_name, factory in registrations:
        key = getattr(ocr_enum, attr_name, None)
        if key is None:
            return False
        if key not in ocrs:
            ocrs[key] = factory
            logger.debug("Registered Ocr.%s in manga_translator.ocr.OCRS", attr_name)
    return True


# ============================================================================
# 3.5 提示词与术语表/自动提取解耦（默认阅后即焚 + 可选保存/加载独立术语表）
# ============================================================================

GLOSSARIES_DIR = os.path.join(PROJECT_ROOT, "dict", "glossaries")
_GLOSSARY_CATEGORIES = ("Person", "Location", "Org", "Item", "Skill", "Creature")
_GLOSSARY_CAT_MAP = {
    "person": "Person",
    "location": "Location",
    "org": "Org",
    "organization": "Org",
    "item": "Item",
    "skill": "Skill",
    "creature": "Creature",
}
_GLOSSARY_LOCK = threading.RLock()
_SESSION_GLOSSARY: Dict[str, List[Dict[str, Any]]] = {c: [] for c in _GLOSSARY_CATEGORIES}
_SESSION_GLOSSARY_ACTIVE: bool = False
_SESSION_GLOSSARY_DEPTH: int = 0
_SESSION_SOURCE_HINT: str = ""
_SESSION_MODIFIED: bool = False


def get_selected_glossary_path() -> str:
    return str(_load_state().get("selected_glossary_path") or "").strip()


def set_selected_glossary_path(path: str) -> None:
    with _STATE_LOCK:
        state = _load_state()
        state["selected_glossary_path"] = str(path or "").strip()
        _save_state()


def is_save_extracted_glossary_enabled() -> bool:
    return bool(_load_state().get("save_extracted_glossary", False))


def set_save_extracted_glossary_enabled(enabled: bool) -> None:
    with _STATE_LOCK:
        state = _load_state()
        state["save_extracted_glossary"] = bool(enabled)
        _save_state()


def get_save_glossary_name() -> str:
    return str(_load_state().get("save_glossary_name") or "").strip()


def set_save_glossary_name(name: str) -> None:
    with _STATE_LOCK:
        state = _load_state()
        state["save_glossary_name"] = str(name or "").strip()
        _save_state()


def _empty_glossary_dict() -> Dict[str, List[Dict[str, Any]]]:
    return {c: [] for c in _GLOSSARY_CATEGORIES}


def _glossary_term_count(data: Dict[str, List[Dict[str, Any]]]) -> int:
    return sum(len(v) for v in data.values() if isinstance(v, list))


def _load_raw_glossary_yaml(file_path: str) -> Dict[str, List[Dict[str, Any]]]:
    result = _empty_glossary_dict()
    if not file_path or not os.path.isfile(file_path):
        return result
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            raw = f.read()
        ext = os.path.splitext(file_path)[1].lower()
        if ext in (".yaml", ".yml"):
            import yaml  # type: ignore

            loaded = yaml.safe_load(raw)
        else:
            loaded = json.loads(raw)
    except Exception as exc:
        logger.warning("Failed to load glossary file %s: %s", file_path, exc)
        return result

    if not isinstance(loaded, dict):
        return result
    src = loaded.get("glossary") if isinstance(loaded.get("glossary"), dict) else loaded
    if not isinstance(src, dict):
        return result

    for cat_key, entries in src.items():
        norm_cat = _GLOSSARY_CAT_MAP.get(str(cat_key).strip().lower())
        if norm_cat and isinstance(entries, list):
            for item in entries:
                if isinstance(item, dict) and str(item.get("original") or "").strip():
                    result[norm_cat].append(dict(item))
        elif isinstance(entries, str) and str(cat_key).strip() and entries.strip():
            result["Person"].append({"original": str(cat_key).strip(), "translation": entries.strip()})
    return result


def _save_raw_glossary_yaml(file_path: str, data: Dict[str, List[Dict[str, Any]]]) -> str:
    os.makedirs(os.path.dirname(os.path.abspath(file_path)), exist_ok=True)
    merged = _load_raw_glossary_yaml(file_path) if os.path.isfile(file_path) else _empty_glossary_dict()
    seen: set[str] = set()
    for entries in merged.values():
        for entry in entries:
            k = str(entry.get("original") or "").strip().casefold()
            if k:
                seen.add(k)
    for cat in _GLOSSARY_CATEGORIES:
        for entry in data.get(cat, []):
            orig = str(entry.get("original") or "").strip()
            if not orig or orig.casefold() in seen:
                continue
            merged[cat].append(dict(entry))
            seen.add(orig.casefold())

    payload = {"glossary": merged}
    tmp_path = file_path + ".tmp"
    try:
        import yaml  # type: ignore

        text = yaml.safe_dump(payload, allow_unicode=True, sort_keys=False)
    except Exception:
        text = json.dumps(payload, ensure_ascii=False, indent=2)
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp_path, file_path)
    return file_path


def list_available_glossaries() -> List[Dict[str, str]]:
    items: List[Dict[str, str]] = []
    if not os.path.isdir(GLOSSARIES_DIR):
        return items
    for fname in sorted(os.listdir(GLOSSARIES_DIR)):
        ext = os.path.splitext(fname)[1].lower()
        if ext not in (".yaml", ".yml", ".json"):
            continue
        full_p = os.path.join(GLOSSARIES_DIR, fname)
        if not os.path.isfile(full_p):
            continue
        rel_p = os.path.join("dict", "glossaries", fname).replace("\\", "/")
        items.append({"name": os.path.splitext(fname)[0], "filename": fname, "rel_path": rel_p, "path": full_p})
    return items


def begin_glossary_session(source_hint: str = "", glossary_path_override: str | None = None) -> None:
    global _SESSION_GLOSSARY, _SESSION_GLOSSARY_ACTIVE, _SESSION_GLOSSARY_DEPTH, _SESSION_SOURCE_HINT, _SESSION_MODIFIED
    with _GLOSSARY_LOCK:
        _SESSION_GLOSSARY_DEPTH += 1
        if _SESSION_GLOSSARY_DEPTH > 1:
            return
        _SESSION_GLOSSARY = _empty_glossary_dict()
        _SESSION_GLOSSARY_ACTIVE = True
        _SESSION_SOURCE_HINT = str(source_hint or "").strip()
        _SESSION_MODIFIED = False
        chosen = (
            str(glossary_path_override).strip()
            if glossary_path_override is not None
            else get_selected_glossary_path()
        )
        if chosen:
            full_p = chosen if os.path.isabs(chosen) else os.path.join(PROJECT_ROOT, chosen)
            if os.path.isfile(full_p):
                _SESSION_GLOSSARY = _load_raw_glossary_yaml(full_p)
                logger.info(
                    "Loaded standalone glossary (%d terms) from %s",
                    _glossary_term_count(_SESSION_GLOSSARY),
                    full_p,
                )


def merge_session_glossary_terms(new_terms: List[Dict[str, Any]]) -> bool:
    global _SESSION_MODIFIED
    if not new_terms:
        return False
    with _GLOSSARY_LOCK:
        seen: set[str] = set()
        for entries in _SESSION_GLOSSARY.values():
            for entry in entries:
                k = str(entry.get("original") or "").strip().casefold()
                if k:
                    seen.add(k)
        added = False
        for term in new_terms:
            if not isinstance(term, dict):
                continue
            orig = str(term.get("original") or "").strip()
            if not orig or orig.casefold() in seen:
                continue
            trans = str(term.get("translation") or "").strip()
            aliases = term.get("aliases")
            if not trans and isinstance(aliases, list) and aliases:
                first_alias = aliases[0]
                if isinstance(first_alias, dict):
                    trans = str(first_alias.get("translation") or "").strip()
            if not trans:
                continue
            cat = _GLOSSARY_CAT_MAP.get(str(term.get("category") or "person").strip().lower(), "Person")
            _SESSION_GLOSSARY[cat].append({"original": orig, "translation": trans})
            seen.add(orig.casefold())
            added = True
        if added:
            _SESSION_MODIFIED = True
        return added


def get_session_glossary_snapshot() -> Dict[str, List[Dict[str, Any]]]:
    with _GLOSSARY_LOCK:
        return {k: [dict(item) for item in v] for k, v in _SESSION_GLOSSARY.items()}


def end_glossary_session(source_hint: str = "", save_override: bool | None = None, save_name_override: str | None = None) -> str:
    global _SESSION_GLOSSARY, _SESSION_GLOSSARY_ACTIVE, _SESSION_GLOSSARY_DEPTH, _SESSION_SOURCE_HINT, _SESSION_MODIFIED
    saved_path = ""
    with _GLOSSARY_LOCK:
        if _SESSION_GLOSSARY_DEPTH > 1:
            _SESSION_GLOSSARY_DEPTH -= 1
            return ""
        _SESSION_GLOSSARY_DEPTH = 0
        should_save = is_save_extracted_glossary_enabled() if save_override is None else bool(save_override)
        term_count = _glossary_term_count(_SESSION_GLOSSARY)
        if should_save and term_count > 0:
            raw_name = (
                str(save_name_override).strip()
                if save_name_override is not None
                else get_save_glossary_name()
            )
            if not raw_name:
                selected = get_selected_glossary_path()
                if selected:
                    raw_name = os.path.splitext(os.path.basename(selected))[0]
                else:
                    raw_name = str(source_hint or _SESSION_SOURCE_HINT or "auto_glossary").strip()
            safe_name = "".join(ch if ch not in '<>:"/\\|?*' else "_" for ch in raw_name).strip() or "auto_glossary"
            if not os.path.splitext(safe_name)[1]:
                safe_name += ".yaml"
            target = os.path.join(GLOSSARIES_DIR, safe_name)
            try:
                saved_path = _save_raw_glossary_yaml(target, _SESSION_GLOSSARY)
                logger.info("Saved session glossary (%d terms) to %s", term_count, saved_path)
            except Exception as exc:
                logger.warning("Failed to save session glossary to %s: %s", target, exc)
        # 默认阅后即焚：无论是否保存，结束时均彻底清空会话内存术语表
        _SESSION_GLOSSARY = _empty_glossary_dict()
        _SESSION_GLOSSARY_ACTIVE = False
        _SESSION_SOURCE_HINT = ""
        _SESSION_MODIFIED = False
    return saved_path


def _is_user_prompt_file(file_path: str) -> bool:
    """判断路径是否是 dict/ 下的用户自定义提示词文件（而非内置系统模板或 dict/glossaries/）。"""
    if not file_path:
        return False
    norm = os.path.normcase(os.path.abspath(file_path))
    dict_root = os.path.normcase(os.path.abspath(os.path.join(PROJECT_ROOT, "dict")))
    gloss_root = os.path.normcase(os.path.abspath(GLOSSARIES_DIR))
    if norm.startswith(gloss_root + os.sep):
        return False
    if not norm.startswith(dict_root + os.sep):
        return False
    base = os.path.basename(norm)
    if base.startswith("system_prompt_"):
        return False
    return True


def _patch_prompt_loader_module(mod: Any) -> bool:
    if getattr(mod, "_custom_glossary_decoupled_patched", False):
        return True
    orig_load = getattr(mod, "load_prompt_file", None)
    if not callable(orig_load):
        return False

    def _hooked_load_prompt_file(path: str):
        data = orig_load(path)
        if isinstance(data, dict) and _is_user_prompt_file(path):
            copied = dict(data)
            # 彻底切断提示词自带的旧 glossary，改由独立会话术语表注入
            copied.pop("glossary", None)
            snap = get_session_glossary_snapshot()
            if _glossary_term_count(snap) > 0:
                copied["glossary"] = snap
            return copied
        return data

    mod.load_prompt_file = _hooked_load_prompt_file
    mod._custom_glossary_decoupled_patched = True
    logger.debug("Patched prompt_loader.load_prompt_file for prompt/glossary decoupling")
    return True


def _hooked_merge_glossary_to_file(file_path: str, new_terms: List[Dict[str, Any]]) -> bool:
    """拦截所有内置翻译器的术语写回：绝不修改提示词文件，仅写入内存会话术语表。"""
    return merge_session_glossary_terms(new_terms)


def _patch_translators_common_module(mod: Any) -> bool:
    if getattr(mod, "_custom_glossary_merge_patched", False):
        return True
    if not callable(getattr(mod, "merge_glossary_to_file", None)):
        return False
    mod._orig_merge_glossary_to_file = mod.merge_glossary_to_file
    mod.merge_glossary_to_file = _hooked_merge_glossary_to_file
    mod._custom_glossary_merge_patched = True
    for sub in (
        "manga_translator.translators.gemini",
        "manga_translator.translators.gemini_hq",
        "manga_translator.translators.openai",
        "manga_translator.translators.openai_hq",
    ):
        sub_mod = sys.modules.get(sub)
        if sub_mod is not None and hasattr(sub_mod, "merge_glossary_to_file"):
            sub_mod.merge_glossary_to_file = _hooked_merge_glossary_to_file
    logger.debug("Patched translators.common.merge_glossary_to_file to ephemeral session glossary")
    return True


def _patch_translator_submodule(mod: Any) -> bool:
    if getattr(mod, "_custom_glossary_sub_patched", False):
        return True
    if hasattr(mod, "merge_glossary_to_file"):
        mod.merge_glossary_to_file = _hooked_merge_glossary_to_file
    mod._custom_glossary_sub_patched = True
    return True


def _patch_translation_service_module(mod: Any) -> bool:
    cls = getattr(mod, "TranslationService", None)
    if cls is None:
        return False
    if getattr(cls, "_custom_glossary_service_patched", False):
        return True
    orig_translate_batch = getattr(cls, "translate_batch", None)
    if not callable(orig_translate_batch):
        return False

    async def _hooked_translate_batch(self, *args, **kwargs):
        begin_glossary_session(source_hint="editor_batch")
        try:
            return await orig_translate_batch(self, *args, **kwargs)
        finally:
            end_glossary_session(source_hint="editor_batch")

    cls.translate_batch = _hooked_translate_batch
    cls._custom_glossary_service_patched = True
    return True


# ============================================================================
# 4. 导入钩子注册（监控目标模块加载并自动注入补丁）
# ============================================================================

_TARGET_PATCHERS = {
    "manga_translator.config": _patch_config_ocr_enum_module,
    "manga_translator.ocr": _patch_ocr_registry_module,
    "manga_translator.manga_translator": _patch_manga_translator_module,
    "manga_translator.rendering.text_render._fonts": _patch_fonts_runtime_module,
    "manga_translator.translators.prompt_loader": _patch_prompt_loader_module,
    "manga_translator.translators.common": _patch_translators_common_module,
    "manga_translator.translators.gemini": _patch_translator_submodule,
    "manga_translator.translators.gemini_hq": _patch_translator_submodule,
    "manga_translator.translators.openai": _patch_translator_submodule,
    "manga_translator.translators.openai_hq": _patch_translator_submodule,
    "app_logic": _patch_app_logic_module,
    "desktop_qt_ui.app_logic": _patch_app_logic_module,
    "services.translation_service": _patch_translation_service_module,
    "desktop_qt_ui.services.translation_service": _patch_translation_service_module,
    "services.export_service": _patch_export_service_module,
    "desktop_qt_ui.services.export_service": _patch_export_service_module,
    "services.file_service": _patch_file_service_module,
    "desktop_qt_ui.services.file_service": _patch_file_service_module,
    "services.file_list_data_service": _patch_file_list_data_service_module,
    "desktop_qt_ui.services.file_list_data_service": _patch_file_list_data_service_module,
    "ui.main_page.pages.translation_page": _patch_translation_page_module,
    "desktop_qt_ui.ui.main_page.pages.translation_page": _patch_translation_page_module,
    "ui.main_page.view": _patch_main_view_module,
    "desktop_qt_ui.ui.main_page.view": _patch_main_view_module,
    "utils.font_list": _patch_font_list_module,
    "desktop_qt_ui.utils.font_list": _patch_font_list_module,
    "ui.widgets.property_panel": _patch_property_panel_module,
    "desktop_qt_ui.ui.widgets.property_panel": _patch_property_panel_module,
    "ui.widgets.rich_text_editor_components": _patch_rich_text_editor_components_module,
    "desktop_qt_ui.ui.widgets.rich_text_editor_components": _patch_rich_text_editor_components_module,
    "editor.editor_controller": _patch_editor_controller_module,
    "desktop_qt_ui.editor.editor_controller": _patch_editor_controller_module,
    "ui.editor.shortcut_manager": _patch_shortcut_manager_module,
    "desktop_qt_ui.ui.editor.shortcut_manager": _patch_shortcut_manager_module,
    "ui.editor.view": _patch_editor_view_module,
    "desktop_qt_ui.ui.editor.view": _patch_editor_view_module,
    "ui.editor.graphics_view_input": _patch_graphics_view_input_module,
    "desktop_qt_ui.ui.editor.graphics_view_input": _patch_graphics_view_input_module,
}

_WATCH_TOP_PACKAGES = frozenset({
    "manga_translator",
    "desktop_qt_ui",
    "app_logic",
    "services",
    "ui",
    "utils",
    "editor",
})


_PATCHING_IN_PROGRESS: set[str] = set()


def scan_and_patch_loaded_modules() -> None:
    """检查当前已加载的目标模块并应用补丁（幂等安全，仅当模块定义执行完毕且补丁成功时标记）。"""
    for mod_name, patcher in _TARGET_PATCHERS.items():
        if mod_name in _PATCHED_MODULES or mod_name in _PATCHING_IN_PROGRESS:
            continue
        mod = sys.modules.get(mod_name)
        if mod is not None:
            _PATCHING_IN_PROGRESS.add(mod_name)
            try:
                if patcher(mod):
                    _PATCHED_MODULES.add(mod_name)
            except Exception as exc:
                logger.warning("Error patching module %s: %s", mod_name, exc)
            finally:
                _PATCHING_IN_PROGRESS.discard(mod_name)


_IMPORT_HOOK_INSTALLED = False


def install_import_hook() -> None:
    """安装轻量级 import 钩子，确保目标模块导入完成后立即完成补丁挂载。"""
    global _IMPORT_HOOK_INSTALLED
    if _IMPORT_HOOK_INSTALLED:
        return
    _IMPORT_HOOK_INSTALLED = True

    orig_import = builtins.__import__

    def _custom_import(name, globals=None, locals=None, fromlist=(), level=0):
        mod = orig_import(name, globals, locals, fromlist, level)
        if level != 0 or (name and name.split(".", 1)[0] in _WATCH_TOP_PACKAGES):
            for target_name in _TARGET_PATCHERS:
                if target_name not in _PATCHED_MODULES and target_name in sys.modules:
                    scan_and_patch_loaded_modules()
                    break
        return mod

    builtins.__import__ = _custom_import
    scan_and_patch_loaded_modules()
