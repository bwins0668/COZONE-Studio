"""音乐：搜索 → 结果（封面/专辑）→ 在线播放，或按音质下载。

播放条在页面底部：点结果右侧“播放”或双击一行就开始在线播放，队列就是当前
结果列表；音质由底部下拉框决定，来源缺少该档位时自动降档。下载仍走原来的
“选择音质/格式”菜单，两种动作互不影响。
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import replace
from pathlib import PurePosixPath

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QIcon, QPixmap
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QDialog, QDialogButtonBox, QFrame, QHBoxLayout,
                               QHeaderView, QLabel, QLineEdit, QListWidget, QListWidgetItem, QPushButton,
                               QSizePolicy, QTableWidgetItem, QVBoxLayout, QWidget)

from .studio.theme import studio_theme
from ..core.aggregation_models import select_best_option
from ..core.music_favorites import PlaylistFavorites, new_tracks
from ..core.settings import app_dir
from ..core.audio_quality import AudioQuality, quality_rank
from ..core.collection_admission import resolve_collection_format
from ..core.collection_intent import SUPPORTED_AUDIO_FORMATS, supports_collection_format
from ..core.music_playback import level_label, next_index, previous_index
from .music_player import CoverCache, MusicPlayerBar, PlaybackResolver, placeholder_cover, rounded, thumb_url
from .music_playlist_loader import BatchDownloadResolver, PlaylistLoader
from .simple_collection import (MAX_FILES, MAX_MENU_ROWS, Choice, SimpleCollectionWorkspace, condition_text,
                                size_text)

_OGG = frozenset(('ogg', 'oga', 'opus'))
_MAX_TRACK_BYTES = 200 * 1024 * 1024
_SINGLE_TRACKS = '只下载其中一首'
_COVER_PX = 34


def _duration(value):
    if not value:
        return ''
    seconds = int(value)
    return f'{seconds // 3600}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}' if seconds >= 3600 \
        else f'{seconds // 60}:{seconds % 60:02d}'


def _saveable(option):
    if not option.downloadable:
        return False
    media_format = resolve_collection_format(option)
    if not supports_collection_format('music', media_format):
        return False
    mime = option.mime.lower()
    if mime and not (mime.startswith('audio/') or mime == 'application/octet-stream'
                     or (mime in ('application/ogg', 'application/x-ogg') and media_format in _OGG)):
        return False
    return mime.startswith('audio/') or bool(media_format and media_format in SUPPORTED_AUDIO_FORMATS)


def _format_name(option):
    name = resolve_collection_format(option) or (option.quality.codec if option.quality else '')
    return name.upper() if name else '音频'


def _quality_words(option):
    quality = option.quality
    if quality is None:
        return ''
    if quality.lossless is True:
        detail = ''
        if quality.bit_depth:
            detail += f' {quality.bit_depth}bit'
        if quality.sample_rate:
            detail += ('/' if detail else ' ') + f'{quality.sample_rate / 1000:g}kHz'
        return '无损' + detail
    if quality.bitrate:
        return f'{round(quality.bitrate / 1000)}kbps'
    return '有损' if quality.lossless is False else ''


def _audio_label(option):
    """一个音频文件的说明：格式 · 音质 · 大小（· 来源转码）。"""
    if option.quality and option.quality.label and 'qing:gateway' in option.evidence:
        parts = [option.quality.label, size_text(option.size_bytes)]
        if not option.is_original:
            parts.append('来源转码')
        return ' · '.join(part for part in parts if part)
    parts = [_format_name(option), _quality_words(option), size_text(option.size_bytes)]
    if not option.is_original:
        parts.append('来源转码')
    return ' · '.join(part for part in parts if part)


def _order(option):
    quality = option.quality or AudioQuality()
    return quality_rank(quality), quality.bitrate or 0, option.size_bytes or 0


def _best(group):
    """一首曲目里的推荐文件：最高可用音质，但不选整张唱片合并成的超大文件。"""
    normal = [o for o in group if o.size_bytes is None or o.size_bytes <= _MAX_TRACK_BYTES]
    if not normal:
        normal = [min(group, key=lambda o: o.size_bytes)]
    if any('qing:gateway' in o.evidence for o in normal):
        return max(normal, key=_order)
    try:
        return select_best_option(tuple(normal), lossless_only=False, allow_preview=False) or normal[0]
    except ValueError:
        return max(normal, key=_order)


def _track_name(option):
    return PurePosixPath(option.title.replace('\\', '/')).stem.strip() if option.title else ''


def _total(options):
    sizes = [option.size_bytes for option in options]
    return size_text(sum(sizes)) if sizes and all(sizes) else ''


class MusicWorkspace(SimpleCollectionWorkspace):
    cnhifi_account_requested = Signal()
    netdisk_handoff_requested = Signal(object, object, bool)  # item, DownloadOption, pick_files
    netdisk_lossless_search_requested = Signal(str)  # keyword -> 15-netdisk lossless search
    KIND = 'music'
    OBJECT_NAME = 'musicWorkspace'
    PLACEHOLDER = '搜索歌曲、歌手或专辑'
    COLUMNS = ('歌曲', '歌手 / 作者', '专辑', '时长', '来源', '播放')
    V3_TITLE = '音乐'
    V3_DESC = ''
    EMPTY_ICON = 'music'
    EMPTY_TITLE = '搜索歌曲、歌手或导入歌单'
    EMPTY_SUB = '可导入 QQ 音乐或网易云的公开歌单。'
    FILTERS = (('artist', '歌手'), ('source', '来源'))
    ACTION = '播放或下载'
    ACTION_HINT = '：在线播放，或选择音质下载'
    NOISE_WORDS = ('翻唱', 'cover', '伴奏', 'dj', 'remix', '现场', 'live', '女声', '男声', '女声版', '男声版',
                   '改编', '钢琴', '钢琴版', '吉他', '教学', '铃声', '片段', '试听', 'ktv', '合集', '串烧',
                   '小时', '纯音乐', 'reaction', '弹唱', '指弹', '倍速', '降调', '升调', '童声', '童声版',
                   '翻自', '翻奏', '原唱', '深情版', '治愈版', '合唱版', '0.8x', '1.2x', '片段版')
    _SOURCE_ORDER = {'cnhifi_music': 0, 'qing_kg': 0, 'qing_tx': 0, 'qing_wy': 1, 'qing_kw': 2,
                     'netease_music': 3, 'bilibili_music': 4}

    def _row_values(self, item, provider_name):
        return item.title, '、'.join(item.creators), item.album, _duration(item.duration), provider_name

    def _rank(self, item):
        return self._SOURCE_ORDER.get(item.provider_id, 3)

    def _accept(self, item):
        # 旧网易云来源只列匿名免费完整曲目；青听线路由公开聚合接口解析，
        # 会员/付费条目的可用性在“下载”菜单中按实际返回结果显示。
        fees = [entry for entry in item.evidence if entry.startswith('source_fee:')]
        return not fees or fees[0] == 'source_fee:0'

    # ---- 界面：在共享表格下加播放条 ----
    def _build_ui(self):
        super()._build_ui()
        self.covers = CoverCache(self)
        self.resolver = PlaybackResolver(registry=getattr(self.controller, 'registry', None),
                                         proxy=getattr(self.controller, 'proxy', None), parent=self)
        self.player = MusicPlayerBar(self, cover_cache=self.covers)
        if self._embedded:

            self.player.setObjectName('studioSurfaceCard')
            self.player.btn_play.setProperty('tier', 'primary')
            self.player.btn_mode.setProperty('pill', True)
            self.player.style().unpolish(self.player)
            self.player.style().polish(self.player)
        self.playlist_loader = PlaylistLoader(proxy=getattr(self.controller, 'proxy', None), parent=self)
        self.batch_resolver = BatchDownloadResolver(proxy=getattr(self.controller, 'proxy', None), parent=self)
        self.favorites = PlaylistFavorites(app_dir())
        self._favorite_active_key = ''
        self._favorite_pending_download = None
        self._playlist_bar = self._build_playlist_bar()
        self.layout().insertWidget(1, self._playlist_bar)
        self._playlist_mode = False
        self._playlist = None
        self._search_items = ()
        self._pending_playlist = False
        self._playlist_request = 0
        self._batch_active = False
        self._batch_total = self._batch_ok = self._batch_failed = 0
        self._placeholder = None
        self._cover_rows = {}
        self._cover_requested = set()
        self._play_buttons = {}
        self._play_queue = ()
        self._play_index = -1
        self._current_key = ''
        self._pending_key = ''
        self._resume_ms = 0
        self._loading = False
        self._play_retry_used = False     # 当前这首是否已用掉“绕过缓存重解析一次”
        self._auto_fail_streak = 0        # 连续自动跳曲失败数：整圈都失败就停下
        table = self.results_table
        table.verticalHeader().setDefaultSectionSize(46)
        table.setIconSize(QSize(_COVER_PX, _COVER_PX))
        header = table.horizontalHeader()
        play_column = len(self.COLUMNS) - 1
        header.setSectionResizeMode(play_column, QHeaderView.Fixed)
        table.setColumnWidth(play_column, 76)
        table.setColumnWidth(len(self.COLUMNS), 88)
        table.setHorizontalHeaderItem(len(self.COLUMNS), QTableWidgetItem('下载'))
        for column, width in ((1, 150), (2, 170), (3, 76), (4, 128)):
            table.setColumnWidth(column, width)
        separator = QFrame(self)
        separator.setFrameShape(QFrame.HLine)
        separator.setFrameShadow(QFrame.Plain)
        self.layout().addWidget(separator)
        self.layout().addWidget(self.player)
        self.covers.loaded.connect(self._cover_loaded)
        self.resolver.resolved.connect(self._on_play_resolved)
        self.resolver.failed.connect(self._on_play_failed)
        self.player.prev_requested.connect(lambda: self._step_playback(previous=True, automatic=False))
        self.player.next_requested.connect(lambda: self._step_playback(previous=False, automatic=False))
        self.player.track_finished.connect(self._track_finished)
        self.player.track_failed.connect(self._on_track_failed)
        self.player.playback_error.connect(self._on_playback_error)
        self.player.quality_changed.connect(self._quality_changed)
        self.player.play_state_changed.connect(lambda _playing: self._sync_play_buttons())
        self.player.notice.connect(self._player_notice)
        table.verticalScrollBar().valueChanged.connect(lambda _value: self._refresh_covers())
        self.playlist_loader.loaded.connect(self._on_playlist_loaded)
        self.playlist_loader.failed.connect(self._on_playlist_failed)
        self.batch_resolver.resolved.connect(self._on_batch_resolved)
        self.batch_resolver.failed.connect(self._on_batch_failed)
        self.batch_resolver.progress.connect(self._on_batch_progress)
        self.batch_resolver.finished.connect(self._on_batch_finished)
        table.itemSelectionChanged.connect(self._selection_changed)

    def _build_playlist_bar(self):
        bar = QWidget(self)
        bar.setObjectName('musicPlaylistBar')
        layout = QVBoxLayout(bar)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(5)

        # Compact single-line action strip; playlist URL input folds on demand to eliminate 3-row toolbar stacking
        fav_row = QHBoxLayout()
        fav_row.setContentsMargins(0, 0, 0, 0)
        fav_row.setSpacing(6)
        self.playlist_drawer_btn = QPushButton('歌单/专辑导入 ▾', bar)
        self.playlist_drawer_btn.setObjectName('musicPlaylistToggle')
        self.playlist_drawer_btn.setCheckable(True)
        self.playlist_drawer_btn.setToolTip('展开或收起歌单与专辑导入栏')
        self.favorites_button = QPushButton('我的收藏歌单', bar)
        self.favorites_button.setObjectName('musicPlaylistFavorites')
        self.favorites_button.setToolTip('管理收藏并下载歌单')
        self.favorite_save_button = QPushButton('收藏当前歌单', bar)
        self.favorite_save_button.setObjectName('musicPlaylistFavoriteSave')
        self.favorite_save_button.setToolTip('收藏歌单，可下载新增歌曲')
        self.favorite_save_button.setEnabled(False)
        self.playlist_back = QPushButton('返回搜索', bar)
        self.playlist_back.setObjectName('musicPlaylistBack')
        self.playlist_back.setVisible(False)
        fav_row.addWidget(self.playlist_drawer_btn)
        fav_row.addWidget(self.favorites_button)
        fav_row.addWidget(self.favorite_save_button)
        fav_row.addWidget(self.playlist_back)
        fav_row.addStretch(1)
        self.netdisk_lossless_btn = QPushButton('网盘搜无损', bar)
        self.netdisk_lossless_btn.setObjectName('musicNetdiskLossless')
        self.netdisk_lossless_btn.setToolTip('搜索网盘中的无损原盘')
        self.netdisk_lossless_btn.clicked.connect(self._trigger_netdisk_lossless_search)
        fav_row.addWidget(self.netdisk_lossless_btn)
        self.cnhifi_account_button = QPushButton('CNHiFi 账号', bar)
        self.cnhifi_account_button.setObjectName('musicCnhifiAccount')
        self.cnhifi_account_button.clicked.connect(lambda: self.cnhifi_account_requested.emit())
        fav_row.addWidget(self.cnhifi_account_button)
        layout.addLayout(fav_row)

        self._playlist_drawer = QWidget(bar)
        row = QHBoxLayout(self._playlist_drawer)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        self.playlist_edit = QLineEdit(self._playlist_drawer)
        self.playlist_edit.setObjectName('musicPlaylistEdit')
        self.playlist_edit.setAccessibleName('歌单或专辑链接')
        self.playlist_edit.addAction(studio_theme.icon('link', 'muted', 14), QLineEdit.LeadingPosition)
        self.playlist_edit.setMaxLength(1024)
        self.playlist_edit.setClearButtonEnabled(True)
        self.playlist_button = QPushButton('解析歌单/专辑', self._playlist_drawer)
        self.playlist_button.setObjectName('musicPlaylistParse')
        self.playlist_button.setToolTip('解析公开歌单、专辑或分享短链')
        row.addWidget(self.playlist_edit, 1)
        row.addWidget(self.playlist_button)
        self._playlist_drawer.setVisible(False)
        self.playlist_drawer_btn.toggled.connect(self._playlist_drawer.setVisible)
        layout.addWidget(self._playlist_drawer)
        self.favorites_button.clicked.connect(self._open_favorites)
        self.favorite_save_button.clicked.connect(self._save_favorite)
        self.refresh_account_button()

        info = QWidget(bar)
        info_layout = QHBoxLayout(info)
        info_layout.setContentsMargins(0, 0, 0, 0)
        info_layout.setSpacing(8)
        self.playlist_cover = QLabel(info)
        self.playlist_cover.setFixedSize(38, 38)
        self.playlist_cover.setPixmap(placeholder_cover(self, 38))
        self.playlist_label = QLabel('', info)
        self.playlist_label.setTextFormat(Qt.PlainText)
        self.playlist_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.select_all_button = QPushButton('全选', info)
        self.select_all_button.setObjectName('musicPlaylistSelectAll')
        self.select_all_button.setToolTip('选中当前显示的全部歌曲')
        self.batch_button = QPushButton('下载选中', info)
        self.batch_button.setObjectName('musicPlaylistBatch')
        self.batch_button.setToolTip('按最高可用音质加入下载')
        for button in (self.select_all_button, self.batch_button):
            button.setFocusPolicy(Qt.NoFocus)
            button.setEnabled(False)
        self._playlist_info = info
        info.setVisible(False)
        info_layout.addWidget(self.playlist_cover)
        info_layout.addWidget(self.playlist_label, 1)
        info_layout.addWidget(self.select_all_button)
        info_layout.addWidget(self.batch_button)
        if self._embedded:
            self.playlist_edit.setFixedHeight(32)
            for b in (
                self.playlist_button,
                self.playlist_back,
                self.favorites_button,
                self.favorite_save_button,
                self.cnhifi_account_button,
                self.select_all_button,
            ):
                b.setProperty('pill', True)
                b.style().unpolish(b)
                b.style().polish(b)
            self.batch_button.setProperty('tier', 'primary')
            self.batch_button.style().unpolish(self.batch_button)
            self.batch_button.style().polish(self.batch_button)
        layout.addWidget(info)
        self.playlist_button.clicked.connect(self.load_playlist)
        self.playlist_edit.returnPressed.connect(self.load_playlist)
        self.playlist_back.clicked.connect(self.exit_playlist)
        self.select_all_button.clicked.connect(self.results_table.selectAll)
        self.batch_button.clicked.connect(self.download_selected)
        return bar

    def _trigger_netdisk_lossless_search(self):
        kw = str(self.query_edit.text() if hasattr(self, 'query_edit') else '').strip()
        if not kw:
            self._set_status('输入歌曲、歌手或专辑以搜索无损原盘。')
            return
        low = kw.lower()
        if not any(tok in low for tok in ('flac', 'dsd', 'wav', 'ape', 'hi-res', 'hires', '无损')):
            kw = f'{kw} FLAC 无损'
        self.netdisk_lossless_search_requested.emit(kw)

    # ---- 歌单/专辑 ----
    def load_playlist(self):
        if self.closed:
            return
        if self._pending_playlist:
            # 解析中按钮就是“取消解析”：再点一次即取消，而不是重新发起。
            self._cancel_playlist_parse()
            self._set_status('已取消歌单/专辑解析。')
            return
        text = self.playlist_edit.text().strip()
        if not text:
            self._set_status('粘贴 QQ 音乐或网易云的歌单、专辑或分享短链。')
            return
        if self._favorite_pending_download is None:
            self._favorite_active_key = ''
        self._stop_batch()
        self._pending_playlist = True
        self.playlist_button.setEnabled(True)
        self.playlist_button.setText('取消解析')
        self.playlist_button.setToolTip('取消解析')
        try:
            self._playlist_request = self.playlist_loader.load(text, timeout=40)
        except Exception as error:  # noqa: BLE001 - loader raises only setup errors
            self._pending_playlist = False
            self._playlist_request = 0
            self._reset_playlist_button()
            self._set_status(f'无法开始解析：{error}')
            return
        self._set_status('正在解析歌单/专辑…')

    def _reset_playlist_button(self):
        self.playlist_button.setEnabled(True)
        self.playlist_button.setText('解析歌单/专辑')
        self.playlist_button.setToolTip('私密歌单需在网页版公开后解析')

    def _cancel_playlist_parse(self):
        if not self._pending_playlist:
            return
        self._pending_playlist = False
        self._playlist_request = 0
        self.playlist_loader.cancel()
        self._reset_playlist_button()

    def _on_playlist_loaded(self, request, playlist):
        # 请求号校验：搜索/取消/新解析之后的迟到结果不得劫持当前视图。
        if self.closed or not self._pending_playlist or request != self._playlist_request:
            return
        self._pending_playlist = False
        self._playlist_request = 0
        self._reset_playlist_button()
        if not getattr(playlist, 'tracks', None):
            self._set_status('歌单/专辑里没有可解析的歌曲。')
            return
        self._enter_playlist(playlist)
        self._maybe_favorite_download(playlist)

    def _maybe_favorite_download(self, playlist):
        mode, self._favorite_pending_download = self._favorite_pending_download, None
        if mode is None:
            return
        fav = self.favorites.get(self._favorite_active_key) if self._favorite_active_key else None
        items = new_tracks(fav, playlist) if mode == 'new' else tuple(playlist.tracks)
        if not items:
            self._set_status('没有需要增量下载的新歌（已全部下载过）。' if mode == 'new'
                             else '歌单/专辑里没有可解析的歌曲。')
            return
        self._set_status(f'开始{"增量" if mode == "new" else "全部"}下载 {len(items)} 首…')
        self._start_batch(list(items))

    # ---- 歌单收藏 ----
    def _save_favorite(self):
        if self.closed or not self._playlist_mode or self._playlist is None:
            self._set_status('解析歌单或专辑后可收藏。')
            return
        playlist = self._playlist
        dialog = QDialog(self)
        dialog.setWindowTitle('收藏歌单/专辑')
        lay = QVBoxLayout(dialog)
        lay.addWidget(QLabel(f'收藏{playlist.kind_name}《{playlist.title}》（{playlist.track_count} 首）', dialog))
        incremental = QCheckBox('增量下载：只下载未下载过的新歌', dialog)
        incremental.setChecked(True)
        lay.addWidget(incremental)
        buttons = QDialogButtonBox(dialog)
        save_only = buttons.addButton('仅收藏', QDialogButtonBox.ActionRole)
        save_dl = buttons.addButton('收藏并下载', QDialogButtonBox.AcceptRole)
        buttons.addButton(QDialogButtonBox.Cancel)
        buttons.rejected.connect(dialog.reject)
        save_only.clicked.connect(lambda: dialog.done(1))
        save_dl.clicked.connect(lambda: dialog.done(2))
        result = dialog.exec()
        if result not in (1, 2):
            return
        fav = self.favorites.add(playlist)
        self._favorite_active_key = fav.key
        if result == 2:
            items = new_tracks(fav, playlist) if incremental.isChecked() else tuple(playlist.tracks)
            if not items:
                self._set_status(f'已收藏《{playlist.title}》；没有需要下载的新歌。')
                return
            self._start_batch(list(items))
        else:
            self._set_status(f'已收藏{playlist.kind_name}《{playlist.title}》，可在“我的收藏歌单”里打开或下载。')

    def _open_favorites(self):
        if self.closed:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle('我的收藏歌单/专辑')
        dialog.resize(560, 420)
        lay = QVBoxLayout(dialog)
        listing = QListWidget(dialog)
        lay.addWidget(listing, 1)
        favs = self.favorites.list()
        for fav in favs:
            item = QListWidgetItem(f'{fav.kind_name}《{fav.title}》 · {fav.creator or "未知作者"} · '
                                   f'已下载 {len(fav.downloaded)} 首')
            item.setData(Qt.UserRole, fav.key)
            listing.addItem(item)
        if favs:
            listing.setCurrentRow(0)
        hint = QLabel('打开=重新解析；增量下载=只补未下载过的新歌；全部下载=整单下载。', dialog)
        hint.setWordWrap(True)
        lay.addWidget(hint)
        buttons = QDialogButtonBox(dialog)
        open_b = buttons.addButton('打开', QDialogButtonBox.ActionRole)
        inc_b = buttons.addButton('增量下载', QDialogButtonBox.ActionRole)
        all_b = buttons.addButton('全部下载', QDialogButtonBox.ActionRole)
        del_b = buttons.addButton('删除', QDialogButtonBox.ActionRole)
        buttons.addButton(QDialogButtonBox.Close)
        buttons.rejected.connect(dialog.reject)

        def selected_key():
            item = listing.currentItem()
            return item.data(Qt.UserRole) if item is not None else ''

        def load_and_download(mode):
            key = selected_key()
            fav = self.favorites.get(key)
            if fav is None:
                return
            dialog.accept()
            self._favorite_active_key = fav.key
            self._favorite_pending_download = mode
            self.playlist_edit.setText(fav.ref)
            self.load_playlist()

        open_b.clicked.connect(lambda: load_and_download(None))
        inc_b.clicked.connect(lambda: load_and_download('new'))
        all_b.clicked.connect(lambda: load_and_download('all'))

        def remove():
            key = selected_key()
            if not key:
                return
            self.favorites.remove(key)
            if self._favorite_active_key == key:
                self._favorite_active_key = ''
            row = listing.currentRow()
            listing.takeItem(row)
            if listing.count():
                listing.setCurrentRow(min(row, listing.count() - 1))

        del_b.clicked.connect(remove)
        dialog.exec()

    def _on_playlist_failed(self, request, message):
        if self.closed or not self._pending_playlist or request != self._playlist_request:
            return
        self._pending_playlist = False
        self._playlist_request = 0
        self._reset_playlist_button()
        self._set_status(f'歌单/专辑解析失败：{str(message)[:300]}')

    def _enter_playlist(self, playlist):
        if not self._playlist_mode:
            self._search_items = tuple(self._all_items)
        self._playlist = playlist
        self._playlist_mode = True
        if playlist.cover_url:
            self.covers.request(playlist.cover_url, front=True)
        self._all_items = tuple(playlist.tracks)
        self._populate_filters(self._all_items)
        self._show_items(self._filtered(self._all_items))
        self.results_table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self._playlist_info.setVisible(True)
        self.playlist_back.setVisible(True)
        creator = playlist.creator or '未知作者'
        label = f'{playlist.kind_name}《{playlist.title}》 · {creator} · {playlist.track_count} 首'
        if playlist.truncated:
            label += f'（原 {playlist.total} 首，已截取 {playlist.track_count} 首）'
        self.playlist_label.setText(label)
        self.playlist_label.setToolTip(label + (('\n' + playlist.description) if playlist.description else ''))
        if playlist.cover_url:
            self.covers.request(playlist.cover_url, front=True)
        pixmap = self.covers.pixmap(playlist.cover_url, 120) if playlist.cover_url else QPixmap()
        if pixmap is None or pixmap.isNull():
            self.playlist_cover.setPixmap(placeholder_cover(self, 38))
        else:
            self.playlist_cover.setPixmap(rounded(pixmap, 38, 7))
        self.select_all_button.setEnabled(True)
        self.favorite_save_button.setEnabled(True)
        self._selection_changed()
        self._set_status(f'已解析{playlist.kind_name}《{playlist.title}》'
                         f'（{playlist.track_count} 首，{playlist.source_name}）。双击播放，'
                         f'或选中多行后点“下载选中”。')

    def exit_playlist(self):
        if not self._playlist_mode:
            return
        self._stop_batch()
        self._playlist_mode = False
        self._playlist = None
        self._favorite_active_key = ''
        self._favorite_pending_download = None
        self.favorite_save_button.setEnabled(False)
        self._playlist_info.setVisible(False)
        self.playlist_back.setVisible(False)
        self.results_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._all_items = tuple(self._search_items)
        self._populate_filters(self._all_items)
        self._show_items(self._filtered(self._all_items))
        self._set_status('已返回搜索结果。' if self._all_items else '已退出歌单，请输入关键词搜索。')

    def _leave_playlist_ui(self):
        if not self._playlist_mode:
            return
        self._stop_batch()
        self._playlist_mode = False
        self._playlist = None
        self._favorite_active_key = ''
        self._favorite_pending_download = None
        self.favorite_save_button.setEnabled(False)
        self._playlist_info.setVisible(False)
        self.playlist_back.setVisible(False)
        self.results_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)

    def _selected_rows(self):
        model = self.results_table.selectionModel()
        if model is None:
            return []
        return sorted(index.row() for index in model.selectedRows())

    def _selection_changed(self):
        rows = self._selected_rows()
        count = len(rows)
        self.batch_button.setText(f'下载选中（{count}）' if count else '下载选中')
        self.batch_button.setEnabled(bool(count) and not self._batch_active)
        self.select_all_button.setEnabled(bool(self._playlist_mode) and not self._batch_active)

    def download_selected(self):
        if self.closed or self._batch_active:
            return
        keys = tuple(self._items)
        items = [self._items[keys[row]] for row in self._selected_rows() if 0 <= row < len(keys)]
        if not items:
            self._set_status('选中要下载的歌曲，可用 Ctrl 或 Shift 多选。')
            return
        self._start_batch(items)

    def _start_batch(self, items):
        if self.closed or self._batch_active or not items:
            return
        if any(item.provider_id not in ('qing_wy', 'qing_tx') for item in items):
            self._set_status('批量下载只支持 QQ音乐/网易云线路的条目。')
            return
        self._batch_active = True
        self._batch_total = len(items)
        self._batch_ok = self._batch_failed = 0
        self.batch_button.setEnabled(False)
        self.select_all_button.setEnabled(False)
        self._set_status(f'开始为 {len(items)} 首解析下载地址…')
        try:
            self.batch_resolver.start(items, preference='lossless')
        except Exception as error:  # noqa: BLE001
            self._batch_active = False
            self._set_status(f'批量下载未能开始：{error}')
            self._selection_changed()

    def _on_batch_resolved(self, item, option):
        if not self._batch_active or self.closed:
            return
        if self._enqueue(item, Choice(_audio_label(option), (option,))):
            self._batch_ok += 1
            if self._favorite_active_key:
                self.favorites.mark_downloaded(self._favorite_active_key, (item.item_id,))
        else:
            self._batch_failed += 1
            self._mark(item.key, '无法加入', tip='下载队列未接受这一项')

    def _on_batch_failed(self, item, message):
        if not self._batch_active or self.closed:
            return
        self._batch_failed += 1
        self._mark(item.key, '无法下载', tip=str(message)[:300])

    def _on_batch_progress(self, done, total):
        if not self._batch_active or self.closed:
            return
        self._set_status(f'正在解析下载地址 {done}/{total}…已加入 {self._batch_ok} 首，'
                         f'跳过 {self._batch_failed} 首')

    def _on_batch_finished(self, ok, failed):
        if self.closed:
            return
        self._batch_active = False
        self._selection_changed()
        skipped = f'，跳过 {failed} 首（来源没有可下载文件）' if failed else ''
        self._set_status(f'批量下载完成：已加入 {ok} 首{skipped}。进度见“下载”页。')

    def _stop_batch(self):
        if self._batch_active or self.batch_resolver.active:
            self.batch_resolver.cancel()
        self._batch_active = False
        self._batch_total = self._batch_ok = self._batch_failed = 0
        self._selection_changed()

    # ---- 封面 ----
    def _placeholder_pixmap(self):
        if self._placeholder is None:
            self._placeholder = placeholder_cover(self, _COVER_PX)
        return self._placeholder

    def _cover_pixmap(self, url):
        pixmap = self.covers.pixmap(url, 120) if url else QPixmap()
        if pixmap is None or pixmap.isNull():
            return self._placeholder_pixmap()
        return rounded(pixmap, _COVER_PX, 6)

    def _show_items(self, items):
        super()._show_items(items)
        table = self.results_table
        self._cover_rows = {}
        self._cover_requested = set()
        self._play_buttons = {}
        play_column = len(self.COLUMNS) - 1
        for row, item in enumerate(self._items.values()):
            cell = table.item(row, 0)
            url = thumb_url(item.artwork_url)
            if cell is not None:
                cell.setIcon(QIcon(self._cover_pixmap(url)))
                self._cover_rows[row] = url
            button = QPushButton('播放', table)
            button.setObjectName('musicRowPlay')
            button.setCursor(Qt.PointingHandCursor)
            button.setToolTip('播放歌曲，也可双击整行')
            button.setFocusPolicy(Qt.NoFocus)
            button.clicked.connect(lambda _checked=False, key=item.key: self.play(key))
            table.setCellWidget(row, play_column, button)
            self._play_buttons[item.key] = button
        self._sync_play_buttons()
        self._refresh_covers()

    def _refresh_covers(self):
        """只为看得见（及前后几行）的封面发请求，300 行结果不会一次拉 300 张图。"""
        table = self.results_table
        rows = len(self._cover_rows)
        if not rows:
            return
        first = table.rowAt(0)
        last = table.rowAt(table.viewport().height())
        if first < 0:
            first = 0
        if last < 0:
            last = min(rows - 1, 36)
        start = max(0, first - 6)
        stop = min(rows - 1, last + 12)
        for row in range(start, stop + 1):
            url = self._cover_rows.get(row)
            if url and url not in self._cover_requested:
                self._cover_requested.add(url)
                self.covers.request(url)

    def _cover_loaded(self, url):
        if self.closed:
            return
        pixmap = self.covers.pixmap(url, 120)
        if pixmap is None or pixmap.isNull():
            return
        icon = QIcon(rounded(pixmap, _COVER_PX, 6))
        table = self.results_table
        for row, mapped in self._cover_rows.items():
            if mapped != url or row >= table.rowCount():
                continue
            cell = table.item(row, 0)
            if cell is not None:
                cell.setIcon(icon)
        self.player.cover_loaded(url)
        playlist = self._playlist
        if playlist is not None and thumb_url(playlist.cover_url) == url:
            pixmap = self.covers.pixmap(url, 120)
            if pixmap is not None and not pixmap.isNull():
                self.playlist_cover.setPixmap(rounded(pixmap, 38, 7))

    # ---- 播放 ----
    def play(self, key):
        """播放或暂停这一行的歌；队列就是当前结果列表。"""
        if self.closed:
            return
        item = self._items.get(key)
        if item is None:
            return
        if key == self._current_key and self.player.item is not None and self.player.has_source:
            self.player.toggle()
            self._sync_play_buttons()
            return
        keys = tuple(self._items)
        self._play_queue = tuple(self._items[k] for k in keys)
        try:
            self._play_index = keys.index(key)
        except ValueError:
            self._play_index = -1
        self._auto_fail_streak = 0
        self._start(item)

    def _start(self, item, resume_ms=0):
        self._pending_key = item.key
        self._current_key = item.key
        self._resume_ms = max(0, int(resume_ms or 0))
        self._loading = True
        self._play_retry_used = False     # 新的一首：重新拥有一次“绕过缓存重解析”
        self.player.show_item(item, '正在解析播放地址…')
        self.player.set_notice('正在解析播放地址…')
        self._sync_play_buttons()
        if not self.player.available:
            self._loading = False
            self.player.set_notice('当前构建没有 QtMultimedia，只能下载，不能在线播放')
            self._sync_play_buttons()
            return
        try:
            self.resolver.play(item, self.player.preference)
        except Exception as error:  # noqa: BLE001 - 解析器抛的都是面向用户的短句
            self._loading = False
            self.player.set_notice(f'无法在线播放：{error}')
            self._set_status(f'{item.title}：{error}')
            self._sync_play_buttons()
            return
        self._set_status(f'正在解析播放地址：{item.title}')

    def _on_play_resolved(self, _request, item, url, label):
        if self.closed or item is None or item.key != self._pending_key:
            return
        resume = self._resume_ms
        self._resume_ms = 0
        self._loading = False
        self._auto_fail_streak = 0
        self.player.set_track(item, url, label, resume_ms=resume)
        self._set_status(f'正在播放：{item.title} · {label}。')
        self._sync_play_buttons()

    def _on_play_failed(self, _request, message):
        if self.closed:
            return
        item = self._items.get(self._pending_key) if self._pending_key else None
        title = item.title if item is not None else '这首歌'
        if item is not None and not self._play_retry_used:
            # 直链可能只是过期：绕过网关缓存把这一首重解析一次，再决定是否跳曲。
            self._play_retry_used = True
            self.player.set_notice('正在重新解析播放地址…')
            self._set_status(f'{title}：播放地址失效，正在重新解析…')
            try:
                self.resolver.play(item, self.player.preference, fresh=True)
            except Exception as error:  # noqa: BLE001 - 解析器抛的都是面向用户的短句
                self._loading = False
                self._sync_play_buttons()
                self.player.fail_track(str(error))
            return
        self._loading = False
        self._set_status(f'{title}：无法在线播放，{str(message)[:300]}')
        self._sync_play_buttons()
        self.player.fail_track(str(message)[:160])

    def _on_playback_error(self, message):
        """播放条报错（地址失效/网络受限）：同样先绕过缓存重解析一次。"""
        if self.closed:
            return
        item = self._items.get(self._current_key) if self._current_key else None
        if item is None or self._play_retry_used:
            self.player.fail_track(message)
            return
        self._play_retry_used = True
        self._loading = True
        self._pending_key = item.key
        self.player.set_notice('播放出错，正在重新解析地址…')
        self._sync_play_buttons()
        try:
            self.resolver.play(item, self.player.preference, fresh=True)
        except Exception as error:  # noqa: BLE001 - 解析器抛的都是面向用户的短句
            self._loading = False
            self._sync_play_buttons()
            self.player.fail_track(str(error))

    def _on_track_failed(self):
        """重解析也没救回来：按播放模式步进——列表/随机跳过，单曲循环停止并提示。"""
        if self.closed:
            return
        self._loading = False
        if self.player.mode == 'one':
            self.player.stop()
            self.player.set_notice('单曲循环：这首歌无法播放，已停止；可手动换歌或切换播放模式')
            self._set_status('这首歌无法在线播放；单曲循环不会自动跳曲。')
            self._sync_play_buttons()
            return
        self._auto_fail_streak += 1
        if self._play_queue and self._auto_fail_streak >= len(self._play_queue):
            # 整圈都失败：停下，避免在坏队列里无限自动跳曲。
            self.player.stop()
            self.player.set_notice('队列里的歌都无法播放，已停止')
            self._set_status('队列里的歌都无法在线播放，已停止自动跳曲。')
            self._sync_play_buttons()
            return
        self._step_playback(previous=False, automatic=True)

    def _player_notice(self, text):
        # 播放条自己有状态行；这里只把“无法播放/没有可用地址”带到页面状态里。
        if text and ('无法' in text or '没有' in text or '只能下载' in text):
            self.status_message.emit(str(text)[:500])

    def _track_finished(self):
        if not self._play_queue or self._play_index < 0:
            return
        if self.player.mode == 'one':
            self.player.restart()
            return
        self._step_playback(previous=False, automatic=True)

    def _step_playback(self, *, previous, automatic):
        if not self._play_queue:
            return
        if previous:
            index = previous_index(self._play_index, len(self._play_queue), self.player.mode)
        else:
            index = next_index(self._play_index, len(self._play_queue), self.player.mode, automatic=automatic)
        if index < 0:
            return
        self._play_index = index
        self._start(self._play_queue[index])

    def _quality_changed(self, level):
        if not self._current_key or self.player.item is None:
            return
        item = self._items.get(self._current_key)
        if item is None:
            return
        position = self.player.position()
        self._start(item, resume_ms=position)
        self._set_status(f'正在切换到 {level_label(level)}：{item.title}')

    def _sync_play_buttons(self):
        for key, button in self._play_buttons.items():
            try:
                if key == self._current_key and self._loading:
                    button.setText('解析中…')
                    button.setToolTip('正在解析播放地址')
                elif key == self._current_key and self.player.item is not None:
                    playing = self.player.playing
                    button.setText('暂停' if playing else '播放')
                    button.setToolTip('暂停' if playing else '继续播放')
                else:
                    button.setText('播放')
                    button.setToolTip('播放歌曲，也可双击整行')
            except RuntimeError:
                continue

    def search(self):
        if self.closed:
            return
        self._cancel_playlist_parse()
        self._leave_playlist_ui()
        super().search()

    def _row_double_clicked(self, row, _column):
        keys = tuple(self._items)
        if 0 <= row < len(keys):
            self.play(keys[row])

    def _stop_playback(self):
        self.resolver.cancel()
        self.player.stop()
        self._play_queue = ()
        self._play_index = -1
        self._current_key = self._pending_key = ''
        self._resume_ms = 0
        self._loading = False
        self._play_retry_used = False
        self._auto_fail_streak = 0
        self._sync_play_buttons()

    def reset_context(self):
        self._stop_playback()
        self._cancel_playlist_parse()
        self._leave_playlist_ui()
        proxy = getattr(self.controller, 'proxy', None)
        registry = getattr(self.controller, 'registry', None)
        if hasattr(self.resolver, 'set_context'):
            self.resolver.set_context(registry=registry, proxy=proxy)
        if hasattr(self.playlist_loader, 'set_proxy'):
            self.playlist_loader.set_proxy(proxy)
        if hasattr(self.batch_resolver, 'set_proxy'):
            self.batch_resolver.set_proxy(proxy)
        super().reset_context()

    def close_workspace(self):
        if self.closed:
            return
        for step in (self.resolver.close, self.playlist_loader.close, self.batch_resolver.close,
                     self.player.release, self.covers.close):
            try:
                step()
            except (RuntimeError, TypeError):
                pass
        super().close_workspace()

    def refresh_account_button(self):
        button = getattr(self, 'cnhifi_account_button', None)
        if button is None:
            return
        from ..core import cnhifi_account

        account = cnhifi_account.active_account()
        logged = account is not None and account.logged_in
        cd = account.cooldown_remaining if account is not None else 0.0
        if logged and cd > 0:
            button.setText('CNHiFi 冷却保护中')
        elif logged:
            vip = account.vip_level or 'VIP'
            button.setText(f'CNHiFi 已登录 ({vip[:12]})')
        else:
            button.setText('CNHiFi 账号')
        button.setToolTip(
            f'已登录：{account.account_label or "VIP 账号"}（串行限速）。管理账号或核验 VIP。'
            if logged
            else '登录本人 VIP 账号，网盘下载自动限速。'
        )

    @staticmethod
    def _is_netdisk_option(option) -> bool:
        return (
            getattr(option, 'format', '') == 'netdisk'
            or getattr(option, 'mime', '') == 'application/x-cozone-netdisk'
            or 'cnhifi:netdisk' in getattr(option, 'evidence', ())
        )

    def _enqueue(self, item, choice):
        chosen = tuple(getattr(choice, 'options', ()) or ())
        if chosen and self._is_netdisk_option(chosen[0]):
            opt = chosen[0]
            pick_files = opt.option_id.endswith('::pick')
            self.netdisk_handoff_requested.emit(item, opt, pick_files)
            self._mark(item.key, '已转交网盘', tip='已通过网盘通道提交：' + choice.label)
            self._set_status(f'已转交网盘下载通道：{item.title}（{choice.label}）。')
            return True
        return super()._enqueue(item, choice)

    def _choices(self, item, options):
        choices = []
        netdisk_opts = [o for o in options if o.availability == 'public' and self._is_netdisk_option(o)]
        for option in netdisk_opts[:MAX_MENU_ROWS]:
            note = f'（{option.note}）' if option.note else ''
            choices.append(Choice(f'{option.title} · 整包转网盘下载{note}', (option,)))
            choices.append(Choice(f'{option.title} · 浏览目录挑单曲下载…', (replace(option, option_id=option.option_id + '::pick'),)))

        groups = OrderedDict()          # 曲目 -> 可保存的文件
        for option in options:
            if _saveable(option):
                groups.setdefault(option.recording_id, []).append(option)
        if len(groups) == 1:
            group = next(iter(groups.values()))
            best = _best(group)
            ordered = [best] + sorted((o for o in group if o is not best), key=_order, reverse=True)
            for option in ordered[:MAX_MENU_ROWS]:
                mark = '（推荐）' if option is best and len(ordered) > 1 else ''
                choices.append(Choice(_audio_label(option) + mark, (option,)))
        elif groups:
            best_each = [_best(group) for group in groups.values()]
            total = _total(best_each[:MAX_FILES])
            choices.append(Choice(f'全部 {min(len(best_each), MAX_FILES)} 首 · 最高可用音质'
                                  + (f' · 共 {total}' if total else '') + '（推荐）', tuple(best_each),
                                  per_track=True))
            by_format = OrderedDict()   # 格式 -> 每首曲目在该格式下的最好文件
            for group in groups.values():
                per = OrderedDict()
                for option in group:
                    per.setdefault(_format_name(option), []).append(option)
                for name, same in per.items():
                    by_format.setdefault(name, []).append(_best(same))
            if len(by_format) > 1:
                for name, picked in by_format.items():
                    total = _total(picked[:MAX_FILES])
                    choices.append(Choice(f'全部 · 仅 {name}（{min(len(picked), MAX_FILES)} 首'
                                          + (f' · 共 {total}' if total else '') + '）', tuple(picked),
                                          per_track=True))
            for option in best_each[:MAX_MENU_ROWS * 2]:
                name = _track_name(option) or item.title
                choices.append(Choice(f'{name[:60]} · {_audio_label(option)}', (option,), _SINGLE_TRACKS,
                                      per_track=True))
        seen = set()
        for option in options:          # 不能下载的版本：说明条件
            if _saveable(option) or self._is_netdisk_option(option):
                continue
            supported = supports_collection_format('music', resolve_collection_format(option))
            has_format = bool(option.format.strip() or option.quality)
            label = ((_audio_label(option) + ' — ') if has_format else '') + (
                condition_text(option, supported=supported) if has_format or not option.note
                else option.note.strip()[:60])
            if label not in seen and len(seen) < 8:
                seen.add(label)
                choices.append(Choice(label))
        return choices


__all__ = ['MusicWorkspace']
