#!/usr/bin/python3
import os, sys, subprocess, re, pwd, json, shlex, shutil, html, gzip, hashlib, time, socket, sqlite3, http.client, urllib.request, urllib.parse, xml.etree.ElementTree as ET, pty, select, errno, codecs, platform, tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from html.parser import HTMLParser
from pathlib import Path
from PySide6.QtCore import Qt, QSize, QThread, Signal, QSettings, QTimer, QAbstractTableModel, QModelIndex
from PySide6.QtGui import QAction, QIcon, QPixmap, QImage, QPainter, QFont, QColor, QPen
from PySide6.QtWidgets import *
from shiboken6 import isValid
VERSION="0.1.54"


def _desktop_user_account():
    """Return the real desktop account when LunaPaket was started through pkexec."""
    if os.geteuid() == 0:
        uid_text = os.environ.get("PKEXEC_UID") or os.environ.get("SUDO_UID")
        if uid_text and uid_text.isdigit():
            try:
                account = pwd.getpwuid(int(uid_text))
                if account.pw_uid != 0:
                    return account
            except KeyError:
                pass
    try:
        return pwd.getpwuid(os.getuid())
    except KeyError:
        return pwd.getpwuid(0)


def _desktop_user_home():
    """Home directory belonging to the logged-in desktop user, not root."""
    return Path(_desktop_user_account().pw_dir)


def _desktop_user_command(command):
    """Prepare a command to run as the desktop user even when the GUI is root."""
    account = _desktop_user_account()
    env = os.environ.copy()
    if os.geteuid() == 0 and account.pw_uid != 0:
        setpriv = shutil.which("setpriv")
        if not setpriv:
            raise RuntimeError("setpriv aus util-linux fehlt; Aktion kann nicht sicher als Desktop-Benutzer ausgeführt werden.")
        runtime_dir = f"/run/user/{account.pw_uid}"
        env.update({"HOME": account.pw_dir, "USER": account.pw_name, "LOGNAME": account.pw_name,
                    "XDG_CONFIG_HOME": str(Path(account.pw_dir) / ".config"),
                    "XDG_DATA_HOME": str(Path(account.pw_dir) / ".local" / "share"),
                    "XDG_RUNTIME_DIR": runtime_dir})
        # pkexec/sudo may leave the privileged process connected to the wrong
        # D-Bus session. gtk-launch must talk to the logged-in desktop user's
        # session bus, just as it does when called from that user's terminal.
        session_bus = Path(runtime_dir) / "bus"
        if session_bus.exists():
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={session_bus}"
        else:
            env.pop("DBUS_SESSION_BUS_ADDRESS", None)
        # Do not leak privilege-escalation markers into the launched AppImage;
        # some AppImages use them when deciding whether desktop integration is
        # still pending or whether they were started by a privileged installer.
        for key in ("PKEXEC_UID", "SUDO_UID", "SUDO_GID", "SUDO_USER", "SUDO_COMMAND"):
            env.pop(key, None)
        command = [setpriv, f"--reuid={account.pw_uid}", f"--regid={account.pw_gid}",
                   "--init-groups", "--", *command]
    return command, env



def _start_as_desktop_user(command, cwd=None, env=None, desktop_id=None):
    """Launch through the logged-in user's real desktop session.

    LunaPaket may run as root for package management, but AppImages must be
    launched as the desktop user. Reuse gtk-launch, which was verified to work
    from that user's terminal, rather than trying several experimental methods.
    """
    account = _desktop_user_account()
    if account.pw_uid == 0:
        raise RuntimeError("Kein nicht privilegierter Desktop-Benutzer ermittelt.")
    runuser = shutil.which("runuser")
    gtk_launch = shutil.which("gtk-launch")
    env_bin = shutil.which("env") or "/usr/bin/env"
    if not runuser or not gtk_launch:
        raise RuntimeError("runuser oder gtk-launch fehlt.")
    if not desktop_id:
        raise RuntimeError("Kein Desktop-Starter für den AppImage-Start angegeben.")

    runtime_dir = f"/run/user/{account.pw_uid}"
    launch_env = dict(os.environ if env is None else env)
    launch_env.update({
        "HOME": account.pw_dir, "USER": account.pw_name, "LOGNAME": account.pw_name,
        "XDG_CONFIG_HOME": str(Path(account.pw_dir) / ".config"),
        "XDG_DATA_HOME": str(Path(account.pw_dir) / ".local/share"),
        "XDG_RUNTIME_DIR": runtime_dir,
    })
    session_bus = Path(runtime_dir) / "bus"
    if not session_bus.exists():
        raise RuntimeError(f"Der Benutzerbus fehlt: {session_bus}")
    launch_env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={session_bus}"
    for key in ("PKEXEC_UID", "SUDO_UID", "SUDO_GID", "SUDO_USER", "SUDO_COMMAND", "DESKTOPINTEGRATION"):
        launch_env.pop(key, None)

    workdir = str(Path(cwd or account.pw_dir).expanduser())
    if not os.path.isabs(workdir):
        workdir = str(Path(account.pw_dir) / workdir)
    if not Path(workdir).is_dir():
        workdir = account.pw_dir

    env_args = [f"{key}={value}" for key, value in launch_env.items()
                if isinstance(value, str) and "\x00" not in value]
    argv = [runuser, "-u", account.pw_name, "--preserve-environment", "--",
            env_bin, *env_args, gtk_launch, desktop_id]
    log_dir = Path(account.pw_dir) / ".cache/lunapaket"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        if os.geteuid() == 0:
            os.chown(log_dir, account.pw_uid, account.pw_gid)
    except OSError:
        pass
    log_path = log_dir / "appimage-launch.log"
    with open(log_path, "a", encoding="utf-8") as log:
        log.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] user={account.pw_name} "
                  f"uid={account.pw_uid} cwd={workdir} desktop_id={desktop_id}\n")
        log.flush()
        proc = subprocess.Popen(argv, env=os.environ.copy(), cwd=workdir,
                                start_new_session=True, stdout=log, stderr=log)
    return [f"gtk-launch als {account.pw_name} (PID {proc.pid})"]

def _discover_user_appimages(extra_roots=None):
    """Find AppImages only in the user's configured AppImage installation folder."""
    home = _desktop_user_home()
    configured = (extra_roots or [str(home / "Applications")])[0]
    roots = [Path(configured).expanduser()]
    excluded = {".cache", "cache", ".trash", "trash", ".local/share/Trash",
                "node_modules", "__pycache__", ".venv", "venv", ".mozilla",
                ".thumbnails", ".var", "snap", ".config/chromium", ".config/google-chrome"}
    found = {}
    for root in roots:
        if not root.is_dir():
            continue
        for current, dirs, files in os.walk(root, followlinks=False):
            current_path = Path(current)
            kept = []
            for dirname in dirs:
                child = (current_path / dirname)
                try:
                    rel = child.relative_to(home).as_posix()
                except ValueError:
                    rel = dirname
                if dirname.casefold() in excluded or rel in excluded:
                    continue
                kept.append(dirname)
            dirs[:] = kept
            for filename in files:
                if filename.casefold().endswith(".appimage"):
                    candidate = current_path / filename
                    try:
                        if candidate.is_file():
                            resolved = candidate.resolve()
                            found[str(resolved)] = resolved
                    except OSError:
                        pass
    # The configured installation folder is the single source of truth.
    # Do not pull launchers from Downloads or other unrelated locations into
    # the managed AppImage list.
    # Same AppImage may exist in several folders (for example Downloads and
    # Applications) and may also be referenced by a desktop launcher. Show one
    # entry per application filename; prefer the newest actual file.
    unique = {}
    for candidate in found.values():
        key = candidate.name.casefold()
        try:
            stamp = candidate.stat().st_mtime
        except OSError:
            stamp = 0
        previous = unique.get(key)
        if previous is None or stamp > previous[0]:
            unique[key] = (stamp, candidate)
    return sorted((entry[1] for entry in unique.values()),
                  key=lambda item: (item.stem.casefold(), str(item).casefold()))


def _find_appimage_updater():
    """Find AppImageUpdate as a system command or as the user's downloaded AppImage."""
    for command in ("appimageupdatetool", "appimageupdate", "AppImageUpdate"):
        found = shutil.which(command)
        if found:
            return found
    home = _desktop_user_home()
    candidates = []
    skip = {".cache", ".local/share/trash", ".mozilla", ".var", "snap",
            "node_modules", "__pycache__", ".venv", "venv"}
    for current, dirs, files in os.walk(home, followlinks=False):
        base = Path(current)
        dirs[:] = [d for d in dirs if d.casefold() not in skip]
        for filename in files:
            lower = filename.casefold()
            if lower.startswith("appimageupdate") and lower.endswith(".appimage"):
                path = base / filename
                try:
                    if path.is_file():
                        candidates.append(path.resolve())
                except OSError:
                    pass
    if not candidates:
        return None
    candidates.sort(key=lambda p: (p.stat().st_mtime if p.exists() else 0,
                                   p.name.casefold()), reverse=True)
    return str(candidates[0])

# Thematische Filter auf dem bereits geladenen Paketbestand.
# Die Muster durchsuchen Paketname und Kurzbeschreibung; ein Paket kann
# dadurch in mehreren Bereichen erscheinen.
TOPIC_CATEGORIES = [
    ("amateurfunk", "Amateurfunk", "Amateur Radio", r"\b(hamradio|amateur.?radio|radio.?signal|meshtastic|hamclock|morse|gnuradio|gqrx|sdr|rtl.?sdr|soapysdr|direwolf|fldigi|chirp|qsstv|wsjtx|js8call|hamlib|ax25|aprs|cqrlog|xastir|qtel|sdrangel|m17)\b"),
    ("network", "Internet & Netzwerk", "Internet & Network", r"\b(network|netzwerk|browser|firefox|chromium|curl|wget|ssh|openssh|ftp|sftp|wifi|wireless|wireshark|tcpdump|nmap| traceroute|dns|vpn)\b"),
    ("audio", "Audio & Musik", "Audio & Music", r"\b(audio|musik|music|sound|alsa|pulseaudio|pipewire|vlc|audacity|ardour|lmms|mpd|mplayer|rhythmbox|strawberry|lame|flac|vorbis)\b"),
    ("video", "Video & Multimedia", "Video & Multimedia", r"\b(video|multimedia|ffmpeg|ffplay|handbrake|makemkv|mkvtoolnix|kdenlive|shotcut|obs-studio|mpv|totem|dvd|bluray|gstreamer)\b"),
    ("graphics", "Grafik & Design", "Graphics & Design", r"\b(graphics|grafik|image|bildbearbeitung|gimp|inkscape|krita|blender|darktable|scribus|imagemagick|inkscape|freecad|openscad|cad)\b"),
    ("programming", "Programmierung", "Programming", r"\b(programming|programmierung|compiler|debugger|python|python3|gcc|g\+\+|clang|cmake|git|geany|kate|vim|emacs|code editor|ide|qtcreator| Lazarus|rustc|nodejs|golang)\b"),
    ("system", "System & Verwaltung", "System & Administration", r"\b(system|administration|verwaltung|systemd|gnome-system|partition|disk|laufwerk|backup|monitor|htop|lshw|hardinfo|gparted|timeshift|grub|udev|aptitude)\b"),
    ("security", "Sicherheit", "Security", r"\b(security|sicherheit|firewall|ufw|gufw|clamav|antivirus|crypt|verschlüssel|gnupg|gpg|keepass|fail2ban|apparmor|selinux|rkhunter|chkrootkit)\b"),
    ("electronics", "Elektronik & Hardware", "Electronics & Hardware", r"\b(electronics|elektronik|hardware|arduino|raspberry|raspi|esp32|esp-idf|platformio|avrdude|openocd|esptool|kicad|electronics|microcontroller|mikrocontroller|i2c|spi|serial)\b"),
    ("office", "Büro & Bildung", "Office & Education", r"\b(office|büro|bildung|education|libreoffice|openoffice|pdf|okular|evince|texlive|latex|dictionary|wörterbuch|learning|lernprogramm|stellarium|kalzium)\b"),
    ("games", "Spiele", "Games", r"\b(game|games|spiel|spiele|steam|lutris|dosbox|retroarch|scummvm|minecraft|supertux|xonotic|emulator)\b"),
    ("science", "Wissenschaft & Navigation", "Science & Navigation", r"\b(science|wissenschaft|navigation|gps|gpsd|qgis|map|karte|kartographie|stellarium|celestia|gnuplot|octave|scipy|r-?base|geography|astronomy|astronomie)\b"),
]
TOPIC_REGEX = {key: re.compile(pattern, re.IGNORECASE) for key, _de, _en, pattern in TOPIC_CATEGORIES}


class _SnapUpdatesHTMLParser(HTMLParser):
    """Liest nur öffentliche Kataloglinks aus den serverseitigen SnapUpdates-Seiten."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links=[]; self._anchor=None; self._pending_image=""; self.max_page=1
    def handle_starttag(self, tag, attrs):
        attrs=dict(attrs)
        href=attrs.get("href", "")
        if tag == "img":
            src=attrs.get("src", "")
            if src.startswith("https://"):
                if self._anchor is not None:
                    self._anchor["image"] = src
                else:
                    self._pending_image=src
        if tag == "a":
            is_snap_link = href.startswith("/snap/")
            self._anchor={"href":href, "text":[] , "image":self._pending_image if is_snap_link else ""}
            if is_snap_link:
                self._pending_image=""
        if href:
            match=re.search(r"[?&]page=(\d+)", href)
            if match:
                self.max_page=max(self.max_page, int(match.group(1)))
    def handle_data(self, data):
        if self._anchor is not None:
            self._anchor["text"].append(data)
    def handle_endtag(self, tag):
        if tag == "a" and self._anchor is not None:
            item=self._anchor; self._anchor=None
            item["text"]=" ".join(" ".join(item["text"]).split())
            if item.get("image") and not item.get("href", "").startswith("/snap/"):
                self._pending_image=item["image"]
            self.links.append(item)


def _native_debian_architecture():
    """Return the Debian package architecture used by this running system."""
    try:
        result = subprocess.run(["dpkg", "--print-architecture"], text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=5, check=False)
        value = result.stdout.strip().lower()
        if result.returncode == 0 and value:
            return value
    except Exception:
        pass
    machine = platform.machine().lower()
    return {"aarch64": "arm64", "x86_64": "amd64"}.get(machine, machine)


def _native_flatpak_architecture():
    """Return Flatpak's architecture name (aarch64/x86_64) for this host."""
    try:
        result = subprocess.run(["flatpak", "--default-arch"], text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=5, check=False)
        value = result.stdout.strip().lower()
        if result.returncode == 0 and value:
            return value
    except Exception:
        pass
    return {"arm64": "aarch64", "amd64": "x86_64"}.get(_native_debian_architecture(), platform.machine().lower())


def _snap_catalog_id(channel, architecture=None):
    """Eindeutiger Schlüssel je Track/Channel und CPU-Architektur."""
    channel = str(channel or "latest/stable").strip().lower()
    if not re.fullmatch(r"[a-z0-9-]+/[a-z0-9-]+", channel):
        channel = "latest/stable"
    architecture = str(architecture or _native_debian_architecture()).strip().lower()
    if not re.fullmatch(r"[a-z0-9_-]+", architecture):
        architecture = _native_debian_architecture()
    return "store-" + channel.replace("/", "-") + "-" + architecture


def _snap_cache_connection(catalog="snapupdates"):
    """Öffnet einen persistenten Katalog. Jeder Snap-Channel erhält eine eigene SQLite-Datei."""
    root = Path.home() / ".cache" / "LunaPaket"
    root.mkdir(parents=True, exist_ok=True)
    if str(catalog).startswith("store-"):
        safe_catalog = re.sub(r"[^a-z0-9_-]", "-", str(catalog).lower())
        db_path = root / ("snap_catalog_" + safe_catalog + ".sqlite3")
    else:
        db_path = root / "snap_catalog.sqlite3"
    connection = sqlite3.connect(str(db_path), timeout=30)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=NORMAL")
    connection.execute("""CREATE TABLE IF NOT EXISTS catalog_rows (
        catalog TEXT NOT NULL, name TEXT NOT NULL, payload TEXT NOT NULL,
        updated_at INTEGER NOT NULL, PRIMARY KEY (catalog, name))""")
    connection.execute("CREATE INDEX IF NOT EXISTS idx_catalog_name ON catalog_rows(catalog, name)")
    connection.commit()
    return connection


def _snap_cache_read(catalog):
    try:
        with _snap_cache_connection(catalog) as db:
            result = db.execute("SELECT payload FROM catalog_rows WHERE catalog=? ORDER BY name COLLATE NOCASE", (catalog,)).fetchall()
        rows=[]
        for (payload,) in result:
            try:
                rows.append(json.loads(payload))
            except (TypeError, ValueError):
                continue
        return rows
    except (OSError, sqlite3.Error):
        return []


def _snap_cache_write(catalog, rows):
    """Ersetzt nur den angegebenen Katalog atomar; andere Channels bleiben unberührt."""
    now=int(time.time())
    try:
        with _snap_cache_connection(catalog) as db:
            db.execute("DELETE FROM catalog_rows WHERE catalog=?", (catalog,))
            db.executemany(
                "INSERT OR REPLACE INTO catalog_rows(catalog,name,payload,updated_at) VALUES(?,?,?,?)",
                [(catalog, str(row[0]), json.dumps(row, ensure_ascii=False), now)
                 for row in rows if isinstance(row, (list, tuple)) and len(row) >= 1 and row[0]]
            )
            db.commit()
        return True
    except (OSError, sqlite3.Error, TypeError, ValueError):
        return False


def _snap_cache_age_hours(catalog):
    try:
        with _snap_cache_connection(catalog) as db:
            row=db.execute("SELECT MAX(updated_at) FROM catalog_rows WHERE catalog=?", (catalog,)).fetchone()
        return (time.time()-row[0])/3600 if row and row[0] else None
    except (OSError, sqlite3.Error):
        return None


class PackageTableModel(QAbstractTableModel):
    """Modellbasierte Paketliste ohne tausende QTableWidgetItems."""
    HEADERS = ("", "Paket", "Version", "Status", "Beschreibung")
    def __init__(self, parent=None):
        super().__init__(parent); self.rows=[]; self.checked=[]; self.installed=[]; self.visible_rows=[]; self.search_texts=[]
    def rowCount(self, parent=QModelIndex()): return 0 if parent.isValid() else len(self.visible_rows)
    def columnCount(self, parent=QModelIndex()): return 0 if parent.isValid() else 5
    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if role == Qt.DisplayRole and orientation == Qt.Horizontal and 0 <= section < 5:
            headers = self.HEADERS
            if getattr(self, "language", "de") == "en":
                headers = ("", "Package", "Version", "Status", "Description")
            return headers[section]
        return None
    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid() or not 0 <= index.row() < len(self.rows): return None
        r,c=index.row(),index.column()
        if r >= len(self.visible_rows): return None
        source_row = self.visible_rows[r]
        if c == 0:
            if role == Qt.CheckStateRole: return Qt.Checked if self.checked[source_row] else Qt.Unchecked
            if role == Qt.UserRole: return self.rows[source_row][0]
            if role == Qt.UserRole+1: return self.installed[source_row]
            return None
        if role == Qt.DecorationRole and c == 1 and len(self.rows[source_row]) > 5:
            icon_path = self.rows[source_row][5]
            if icon_path and os.path.isfile(icon_path):
                # APT-Icons explizit auf Flathub-ähnliche Größe rendern.
                pixmap = QPixmap(icon_path)
                if not pixmap.isNull():
                    return QIcon(pixmap.scaled(44, 44, Qt.KeepAspectRatio, Qt.SmoothTransformation))
                return QIcon(icon_path)
            return QIcon.fromTheme("application-x-executable")
        if role == Qt.DisplayRole:
            if c == 1 and len(self.rows[source_row]) > 6:
                value = str(self.rows[source_row][6] or self.rows[source_row][0])
            else:
                value = str(self.rows[source_row][c-1] if c-1 < len(self.rows[source_row]) else "")
            if getattr(self, "language", "de") == "en" and c == 3:
                value = {"Nicht installiert": "Not installed", "Installiert": "Installed"}.get(value, value)
            return value
        if role == Qt.UserRole: return self.rows[source_row][0]
        return None
    def flags(self,index):
        if not index.isValid(): return Qt.NoItemFlags
        f=Qt.ItemIsEnabled|Qt.ItemIsSelectable
        return f|Qt.ItemIsUserCheckable if index.column()==0 else f
    def setData(self,index,value,role=Qt.EditRole):
        if not index.isValid() or index.column()!=0 or role!=Qt.CheckStateRole: return False
        r=index.row()
        if r >= len(self.visible_rows): return False
        source_row = self.visible_rows[r]
        v=(value==Qt.Checked or value is True)
        if self.checked[source_row] != v:
            self.checked[source_row]=v; self.dataChanged.emit(index,index,[Qt.CheckStateRole])
        return True
    def replace_rows(self, rows, queue):
        self.beginResetModel(); self.rows=list(rows)
        self.visible_rows=list(range(len(self.rows)))
        self.search_texts=[" ".join(str(v) for v in x).casefold() for x in self.rows]
        self.installed=[len(x)>2 and str(x[2])=="Installiert" for x in self.rows]
        self.checked=[]
        for x,inst in zip(self.rows,self.installed):
            a=queue.get(x[0],""); v=inst
            if a in ("install","reinstall") or a.startswith("version:"): v=True
            elif a in ("remove","purge"): v=False
            self.checked.append(v)
        self.endResetModel()
    def set_icon_path(self, source_row, icon_path):
        if not (0 <= source_row < len(self.rows)) or not icon_path:
            return
        row = list(self.rows[source_row])
        if len(row) <= 5 or row[5]:
            return
        row[5] = icon_path
        self.rows[source_row] = tuple(row)
        try:
            visible_row = self.visible_rows.index(source_row)
        except ValueError:
            return
        index = self.index(visible_row, 1)
        self.dataChanged.emit(index, index, [Qt.DecorationRole])

    def set_checked_for_name(self,name,checked):
        for source_row,x in enumerate(self.rows):
            if x and x[0]==name:
                value=bool(checked)
                if self.checked[source_row] != value:
                    self.checked[source_row]=value
                    try: visible_row=self.visible_rows.index(source_row)
                    except ValueError: return source_row
                    idx=self.index(visible_row,0); self.dataChanged.emit(idx,idx,[Qt.CheckStateRole])
                return source_row
        return -1
    def apply_filter(self, category, term, autoremove, queue):
        term=(term or "").casefold()
        auto=autoremove or set()
        selected=[]
        for source_row,row in enumerate(self.rows):
            name=row[0] if row else ""
            installed=self.installed[source_row]
            if category==1 and not installed: continue
            if category==2 and installed: continue
            if category==3 and name.split(":",1)[0] not in auto: continue
            if category==4 and not queue.get(name): continue
            if category >= 6:
                topic_index = category - 6
                if topic_index >= len(TOPIC_CATEGORIES): continue
                topic_key = TOPIC_CATEGORIES[topic_index][0]
                searchable = self.search_texts[source_row]
                # Debian verwendet "games" bzw. "games/..." als Section.
                # Die Regel gilt automatisch für alle Pakete dieser Sektion.
                section = str(row[4] if len(row) > 4 else "").casefold()
                is_game_section = section == "games" or section.startswith("games/")
                if topic_key == "games":
                    if not is_game_section and not TOPIC_REGEX[topic_key].search(searchable):
                        continue
                elif not TOPIC_REGEX[topic_key].search(searchable):
                    continue
            if term and term not in self.search_texts[source_row]: continue
            selected.append(source_row)
        if selected == self.visible_rows: return len(selected)
        self.beginResetModel(); self.visible_rows=selected; self.endResetModel()
        return len(selected)

class _PackageItemProxy:
    def __init__(self,view,row,col): self.view,self._row,self._column=view,row,col
    def row(self): return self._row
    def column(self): return self._column
    def data(self,role): return self.view.package_model.data(self.view.package_model.index(self._row,self._column),role)
    def text(self): return str(self.view.package_model.data(self.view.package_model.index(self._row,self._column),Qt.DisplayRole) or "")
    def checkState(self): return self.view.package_model.data(self.view.package_model.index(self._row,self._column),Qt.CheckStateRole)
    def setCheckState(self,state): self.view.package_model.setData(self.view.package_model.index(self._row,self._column),state,Qt.CheckStateRole)

class PackageTableView(QTableView):
    itemChanged=Signal(object)
    def __init__(self,parent=None):
        super().__init__(parent); self.package_model=PackageTableModel(self); self.setModel(self.package_model)
        self.package_model.dataChanged.connect(self._changed); self.setSelectionBehavior(QAbstractItemView.SelectRows); self.setEditTriggers(QAbstractItemView.AllEditTriggers)
    def mousePressEvent(self, event):
        # Die Check-Spalte wird explizit per einfachem Linksklick umgeschaltet.
        # Damit hängt die Bedienung nicht vom Edit-Trigger des QTableView-Delegates ab.
        if event.button() == Qt.LeftButton:
            index = self.indexAt(event.position().toPoint())
            if index.isValid() and index.column() == 0:
                self.setCurrentIndex(index)
                self.selectRow(index.row())
                current = self.package_model.data(index, Qt.CheckStateRole)
                target = Qt.Unchecked if current == Qt.Checked else Qt.Checked
                self.package_model.setData(index, target, Qt.CheckStateRole)
                event.accept()
                return
        super().mousePressEvent(event)
    def _changed(self,a,b,roles):
        if a.column()==0 and (not roles or Qt.CheckStateRole in roles): self.itemChanged.emit(_PackageItemProxy(self,a.row(),0))
    def setHorizontalHeaderLabels(self,labels): self.package_model.HEADERS=tuple(labels)
    def rowCount(self): return self.package_model.rowCount()
    def columnCount(self): return self.package_model.columnCount()
    def item(self,r,c): return _PackageItemProxy(self,r,c) if 0<=r<self.rowCount() and 0<=c<5 else None
    def selectedItems(self):
        i=self.currentIndex(); return [_PackageItemProxy(self,i.row(),i.column())] if i.isValid() else []
    def currentColumn(self): return self.currentIndex().column()
    def sortItems(self,*args): pass
    def setSortingEnabled(self,*args): pass

def privileged(args):
    """Führt Systembefehle direkt aus, wenn LunaPaket als root läuft."""
    return list(args) if os.geteuid() == 0 else ["pkexec", *args]


def _snapd_in_progress_changes():
    """Read live task progress from snapd's local REST socket (open endpoint)."""
    class _SnapdUnixHTTPConnection(http.client.HTTPConnection):
        def connect(self):
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.settimeout(1.0)
            self.sock.connect("/run/snapd.socket")
    connection = None
    try:
        connection = _SnapdUnixHTTPConnection("localhost", timeout=1.0)
        connection.request("GET", "/v2/changes?select=in-progress")
        response = connection.getresponse()
        payload = json.loads(response.read().decode("utf-8", "replace"))
        result = payload.get("result", [])
        return result if response.status == 200 and isinstance(result, list) else []
    except Exception:
        return []
    finally:
        if connection is not None:
            connection.close()


def _snapd_change_progress(change):
    """Return a task-weighted percentage and a useful active-task description."""
    tasks=change.get("tasks", [])
    if not tasks:
        return None
    fractions=[]
    active=[]
    for task in tasks:
        status=str(task.get("status", ""))
        progress=task.get("progress") or {}
        done=progress.get("done", 0)
        total=progress.get("total", 0)
        if status == "Done":
            fraction=1.0
        elif isinstance(done, (int, float)) and isinstance(total, (int, float)) and total > 0:
            fraction=max(0.0, min(1.0, done / total))
        else:
            fraction=0.0
        fractions.append(fraction)
        if status in ("Doing", "Undoing", "Wait"):
            label=progress.get("label") or task.get("summary") or change.get("summary", "Snap-Aktion")
            active.append(str(label))
            # snapd meldet für manche Einrichtungs-/Aktivierungsschritte
            # keinen messbaren Byte- oder Teilfortschritt. In dieser Phase
            # darf der Balken keinen scheinbar exakten Prozentwert vortäuschen.
            measurable = (isinstance(done, (int, float)) and
                          isinstance(total, (int, float)) and total > 0)
            if status in ("Doing", "Undoing") and not measurable:
                return None, str(label)
    if not fractions:
        return None
    percent=max(0, min(99, int(sum(fractions) * 100 / len(fractions))))
    return percent, (active[-1] if active else str(change.get("summary", "Snap-Aktion")))


def run_snap_command_live(command, emit_output, timeout=1800, progress_callback=None):
    """Run snap with live terminal output and snapd's real task progress."""
    master_fd, slave_fd = pty.openpty()
    process = None
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    pending = ""
    started = time.monotonic()
    last_progress_poll = 0.0
    known_change_ids = {str(item.get("id")) for item in _snapd_in_progress_changes() if item.get("id")}
    active_change_id = None
    last_reported_progress = 0
    try:
        env = {**os.environ, "LC_ALL": "C", "LANG": "C", "TERM": "xterm"}
        process = subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=slave_fd, stderr=slave_fd,
            close_fds=True, env=env, start_new_session=True
        )
        os.close(slave_fd)
        slave_fd = -1
        while True:
            now = time.monotonic()
            if progress_callback and now - last_progress_poll >= 0.7:
                last_progress_poll = now
                changes = _snapd_in_progress_changes()
                if active_change_id is None:
                    candidates = [item for item in changes if str(item.get("id")) not in known_change_ids]
                    if candidates:
                        active_change_id = str(candidates[-1].get("id"))
                if active_change_id is not None:
                    current = next((item for item in changes if str(item.get("id")) == active_change_id), None)
                    if current:
                        measured = _snapd_change_progress(current)
                        if measured:
                            try:
                                if measured[0] is None:
                                    # Nicht messbare Snap-Phasen (z. B. Setup)
                                    # als laufende Aktivität anzeigen, nicht bei
                                    # einem alten Prozentwert stehen bleiben.
                                    progress_callback(None, measured[1])
                                else:
                                    # Messbare Phasen bleiben monoton.
                                    last_reported_progress = max(last_reported_progress, measured[0])
                                    progress_callback(last_reported_progress, measured[1])
                            except Exception:
                                pass
            if now - started > timeout:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill(); process.wait()
                raise TimeoutError("Snap command timed out")
            readable, _, _ = select.select([master_fd], [], [], 0.2)
            if readable:
                try:
                    data = os.read(master_fd, 4096)
                except OSError as exc:
                    if exc.errno == errno.EIO:
                        data = b""
                    else:
                        raise
                if data:
                    pending += decoder.decode(data)
                    # Snap refresh/install/remove updates terminal lines with CR as well
                    # as ordinary LF. Emit each completed terminal update immediately.
                    while "\n" in pending or "\r" in pending:
                        positions = [pos for pos in (pending.find("\n"), pending.find("\r")) if pos >= 0]
                        end = min(positions)
                        line, pending = pending[:end], pending[end + 1:]
                        if pending.startswith("\n") and end < len(pending):
                            pending = pending[1:]
                        if line.strip():
                            emit_output(line.rstrip())
                elif process.poll() is not None:
                    break
            elif process.poll() is not None:
                # Drain any final bytes left in the PTY before exiting.
                try:
                    data = os.read(master_fd, 4096)
                except OSError as exc:
                    if exc.errno == errno.EIO:
                        data = b""
                    else:
                        raise
                if not data:
                    break
                pending += decoder.decode(data)
        pending += decoder.decode(b"", final=True)
        if pending.strip():
            emit_output(pending.rstrip())
        return process.wait()
    finally:
        if slave_fd >= 0:
            os.close(slave_fd)
        os.close(master_fd)
        if process is not None and process.poll() is None:
            process.kill(); process.wait()


def is_apt_command(args):
    """Erkennt direkte APT-Aufrufe sowie APT-Befehle innerhalb einer Shell-Kette."""
    values = [str(value) for value in args]
    for value in values:
        if os.path.basename(value) == "apt":
            return True
    # Vorgemerkte Änderungen werden als "sh -c 'apt ... && apt ...'" gestartet.
    # In diesem Fall steht apt nicht als eigenes argv-Element zur Verfügung.
    joined = " ".join(values)
    return bool(re.search(r"""(?<![A-Za-z0-9_./+-])(?:'apt'|"apt"|apt)(?=[\s'"])""", joined))

def log_apt_problem(args, returncode, output):
    """Schreibt ausschließlich fehlgeschlagene APT-Aufrufe in ein begrenztes Benutzer-Log."""
    try:
        from datetime import datetime
        uid = int(os.environ.get("LUNAPAKET_DESKTOP_UID", os.environ.get("PKEXEC_UID", os.environ.get("SUDO_UID", os.getuid()))))
        account = pwd.getpwuid(uid)
        home = Path(account.pw_dir)
        log_dir = home / ".local" / "share" / "LunaPaket" / "logs"
        # LunaPaket kann für die Installation als root laufen. Das Protokoll
        # bleibt trotzdem im Besitz des angemeldeten Desktop-Benutzers.
        for directory in (home / ".local", home / ".local" / "share",
                          home / ".local" / "share" / "LunaPaket", log_dir):
            directory.mkdir(parents=True, exist_ok=True)
            if os.geteuid() == 0:
                os.chown(directory, account.pw_uid, account.pw_gid)
        os.chmod(log_dir, 0o700)
        log_file = log_dir / "apt-errors.log"
        backup_file = log_dir / "apt-errors.log.1"
        max_bytes = 512 * 1024
        command = shlex.join([str(x) for x in args])
        timestamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
        details = str(output or "(Keine Programmausgabe vorhanden.)")
        # Ein einzelner Fehler darf die Größenbegrenzung nicht umgehen.
        details = details[-(max_bytes - 4096):]
        entry = (
            f"\n{'=' * 72}\n"
            f"Zeit: {timestamp}\n"
            f"Befehl: {command}\n"
            f"Exit-Code: {returncode}\n"
            f"Ausgabe:\n{details.rstrip()}\n"
        ).encode("utf-8", errors="replace")
        if log_file.exists() and log_file.stat().st_size + len(entry) > max_bytes:
            if backup_file.exists():
                backup_file.unlink()
            os.replace(log_file, backup_file)
        with log_file.open("ab") as stream:
            stream.write(entry)
        if os.geteuid() == 0:
            os.chown(log_file, account.pw_uid, account.pw_gid)
            if backup_file.exists():
                os.chown(backup_file, account.pw_uid, account.pw_gid)
        os.chmod(log_file, 0o600)
        if backup_file.exists():
            os.chmod(backup_file, 0o600)
    except Exception:
        # Das Logging darf den eigentlichen APT-Fehler nicht verdecken.
        pass

def relaunch_as_root():
    """Startet die GUI mit Root-Rechten und erhält den Zugriff auf die Desktop-Sitzung."""
    if os.geteuid() == 0:
        return
    env = os.environ.copy()
    # pkexec entfernt absichtlich fast alle Umgebungsvariablen. Die GUI muss
    # trotzdem in der bereits angemeldeten Desktop-Sitzung laufen: insbesondere
    # Tray/D-Bus und die Einstellungen des aufrufenden Benutzers.
    desktop_uid = os.getuid()
    keep = ["DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR",
            "DBUS_SESSION_BUS_ADDRESS", "XDG_CURRENT_DESKTOP", "XDG_SESSION_TYPE",
            "XDG_DATA_DIRS", "DESKTOP_SESSION", "SESSION_MANAGER",
            "QT_QPA_PLATFORM", "QT_QPA_PLATFORM_PLUGIN_PATH"]
    command = ["pkexec", "/usr/bin/env", f"LUNAPAKET_DESKTOP_UID={desktop_uid}"]
    for key in keep:
        value = env.get(key)
        if value:
            command.append(f"{key}={value}")
    command += ["/usr/bin/python3", os.path.abspath(__file__), *sys.argv[1:]]
    os.execvp(command[0], command)
def _clean_apt_cli_output(output):
    """Entfernt nur den generischen apt-CLI-Hinweis; echte Quellenfehler bleiben sichtbar."""
    warning = "WARNING: apt does not have a stable CLI interface"
    lines = str(output or "").splitlines()
    return "\n".join(line for line in lines if warning not in line).strip()


def _apt_update_has_usable_indexes(output):
    """Erkennt erfolgreich geladene Paketquellen trotz eines Fehlers bei einer Fremdquelle."""
    return any(re.match(r"^(?:OK|Holen|Get|Hit):\s*\d+", line.strip(), re.IGNORECASE)
               for line in _clean_apt_cli_output(output).splitlines())


def cmd(args):
    try:
        timeout = 90 if len(args) > 1 and args[0] == "flatpak" and args[1] in ("remote-ls", "remotes", "list") else 1800
        p=subprocess.run(args,text=True,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=timeout)
    except Exception as exc:
        if is_apt_command(args):
            log_apt_problem(args, 1, str(exc))
        raise
    output = _clean_apt_cli_output(p.stdout) if is_apt_command(args) else p.stdout
    if p.returncode != 0 and is_apt_command(args):
        log_apt_problem(args, p.returncode, output)
    return p.returncode,output

def flatpak_user_cmd(args):
    """Führt einen Flatpak-Befehl im echten Desktop-Benutzerkonto aus.

    LunaPaket läuft für APT mit pkexec als root. Ein einfaches `flatpak --user`
    würde deshalb /root/.local/share/flatpak verwenden. PKEXEC_UID/SUDO_UID
    identifiziert den angemeldeten Benutzer; runuser wechselt vor dem Flatpak-
    Aufruf zu diesem Konto und setzt dessen Home-/XDG-Pfade explizit.
    """
    uid = int(os.environ.get("PKEXEC_UID", os.environ.get("SUDO_UID", os.getuid())))
    account = pwd.getpwuid(uid)
    if os.geteuid() != 0 or uid == os.getuid():
        return cmd(args)
    runuser = shutil.which("runuser")
    if not runuser:
        return 127, "runuser is required to access the desktop user's Flatpak installation."
    user_env = [
        f"HOME={account.pw_dir}",
        f"USER={account.pw_name}",
        f"LOGNAME={account.pw_name}",
        f"XDG_CONFIG_HOME={Path(account.pw_dir) / '.config'}",
        f"XDG_DATA_HOME={Path(account.pw_dir) / '.local' / 'share'}",
    ]
    command = [runuser, "-u", account.pw_name, "--", "env", *user_env, *[str(x) for x in args]]
    try:
        timeout = 90 if len(args) > 1 and args[0] in ("flatpak",) and args[1] in ("remote-ls", "remotes", "list") else 1800
        p = subprocess.run(command, text=True, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, timeout=timeout)
        return p.returncode, p.stdout
    except Exception as exc:
        return 1, str(exc)
class Job(QThread):
    finished_text=Signal(int,str)
    def __init__(self,args): super().__init__(); self.args=args
    def run(self):
        try: r,o=cmd(self.args)
        except Exception as e: r,o=1,str(e)
        self.finished_text.emit(r,o)



def dpkg_log_snapshot():
    """Merkt die aktuelle Position im DPKG-Protokoll vor einer Paketaktion."""
    try:
        path = Path("/var/log/dpkg.log")
        return path.stat().st_size if path.exists() else 0
    except OSError:
        return 0


def dpkg_changes_since(offset):
    """Liest tatsächliche install/upgrade/remove/purge-Ereignisse aus dpkg.log."""
    changes = []
    try:
        path = Path("/var/log/dpkg.log")
        if not path.exists():
            return changes
        size = path.stat().st_size
        if size < offset:  # dpkg.log wurde während der Aktion rotiert/neu angelegt
            offset = 0
        with path.open("r", encoding="utf-8", errors="replace") as stream:
            stream.seek(offset)
            for line in stream:
                match = re.match(
                    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) "
                    r"(install|upgrade|remove|purge) (\S+) (\S+) (\S+)",
                    line.strip()
                )
                if not match:
                    continue
                timestamp, operation, package, old_version, new_version = match.groups()
                if operation == "install":
                    label = "Erneut installiert" if old_version != "<none>" else "Installiert"
                    version = new_version
                elif operation == "upgrade":
                    label, version = "Aktualisiert", f"{old_version} -> {new_version}"
                elif operation == "remove":
                    label, version = "Entfernt", old_version
                else:
                    label, version = "Vollständig entfernt", old_version
                changes.append((label, package, version, timestamp))
    except OSError:
        pass
    return changes

def package_snapshot():
    """Ermittelt die aktuell installierten Pakete samt Version."""
    try:
        result = subprocess.run(
            ["dpkg-query", "-W", "-f=${binary:Package}\\t${Version}\\t${db:Status-Status}\n"],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=120
        )
        if result.returncode != 0:
            return None
        packages = {}
        for line in result.stdout.splitlines():
            fields = line.split("\t")
            if len(fields) >= 3 and fields[2] == "installed":
                packages[fields[0]] = fields[1]
        return packages
    except Exception:
        return None


def write_package_history(args, before, after, returncode, dpkg_changes=None):
    """Schreibt Paketänderungen in einen auf 1 MiB begrenzten Verlauf."""
    changes = []
    if dpkg_changes:
        changes.extend((action, name, version) for action, name, version, _timestamp in dpkg_changes)
    logged_names = {name for _action, name, _version in changes}
    if before is not None and after is not None:
        for name in sorted(set(before) | set(after)):
            old_version, new_version = before.get(name), after.get(name)
            if name not in logged_names:
                if old_version is None and new_version is not None:
                    changes.append(("Installiert", name, new_version))
                elif old_version is not None and new_version is None:
                    changes.append(("Entfernt", name, old_version))
                elif old_version != new_version:
                    changes.append(("Aktualisiert", name, f"{old_version} -> {new_version}"))
    # Bei einer echten Neuinstallation derselben Version bleibt der dpkg-
    # Versionsbestand unverändert. Diese Aktion muss trotzdem im Verlauf stehen.
    args_list = [str(value) for value in args]
    if "--reinstall" in args_list:
        already_listed = {name for _action, name, _version in changes}
        for value in args_list:
            if value.lower().endswith(".deb") and Path(value).is_file():
                try:
                    result = subprocess.run(
                        ["dpkg-deb", "-f", value, "Package", "Version"],
                        text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30
                    )
                    fields = {}
                    for line in result.stdout.splitlines():
                        if ":" in line:
                            key, val = line.split(":", 1)
                            fields[key.strip()] = val.strip()
                    name = fields.get("Package", "")
                    version = fields.get("Version", "")
                    if name and name not in already_listed:
                        changes.append(("Erneut installiert", name, version or after.get(name, "unbekannt")))
                        already_listed.add(name)
                except Exception:
                    pass
            elif value and not value.startswith("-") and value not in ("apt", "install"):
                # Paketname bei apt install --reinstall paketname.
                name = value.split("=", 1)[0].split(":", 1)[0]
                if name in before and name in after and name not in already_listed:
                    changes.append(("Erneut installiert", name, after[name]))
                    already_listed.add(name)
    if not changes:
        return
    try:
        from datetime import datetime
        uid = int(os.environ.get("PKEXEC_UID", os.environ.get("SUDO_UID", os.getuid())))
        account = pwd.getpwuid(uid)
        home = Path(account.pw_dir)
        log_dir = home / ".local" / "share" / "LunaPaket" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        if os.geteuid() == 0:
            os.chown(log_dir, account.pw_uid, account.pw_gid)
        os.chmod(log_dir, 0o700)
        history_file = log_dir / "package-history.log"
        max_bytes = 1024 * 1024
        timestamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
        command = shlex.join([str(x) for x in args])
        result_text = "Erfolgreich" if returncode == 0 else f"Fehler (Exit-Code {returncode})"
        lines = ["", "=" * 72, f"Zeit: {timestamp}", f"Befehl: {command}",
                 f"Ergebnis: {result_text}", "Paketänderungen:"]
        lines.extend(f"  {action}: {name} ({version})" for action, name, version in changes)
        entry = ("\n".join(lines) + "\n").encode("utf-8", errors="replace")
        if len(entry) > max_bytes:
            entry = entry[-max_bytes:]
        existing = history_file.read_bytes() if history_file.exists() else b""
        combined = existing + entry
        if len(combined) > max_bytes:
            combined = combined[-max_bytes:]
            first_newline = combined.find(b"\n")
            if first_newline >= 0:
                combined = combined[first_newline + 1:]
        history_file.write_bytes(combined)
        if os.geteuid() == 0:
            os.chown(history_file, account.pw_uid, account.pw_gid)
        os.chmod(history_file, 0o600)
    except Exception:
        # Der Verlauf darf die Paketverwaltung niemals blockieren.
        pass


def read_package_history():
    """Liest den Paketverlauf des angemeldeten Desktop-Benutzers."""
    try:
        uid = int(os.environ.get("PKEXEC_UID", os.environ.get("SUDO_UID", os.getuid())))
        home = Path(pwd.getpwuid(uid).pw_dir)
        path = home / ".local" / "share" / "LunaPaket" / "logs" / "package-history.log"
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""

class StreamJob(QThread):
    output = Signal(str)
    finished_text = Signal(int, str)
    def __init__(self, args):
        super().__init__(); self.args = args
    def run(self):
        chunks = []
        tracks_packages = is_apt_command(self.args)
        before = package_snapshot() if tracks_packages else None
        dpkg_offset = dpkg_log_snapshot() if tracks_packages else 0
        try:
            proc = subprocess.Popen(self.args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, bufsize=1, universal_newlines=True,
                                    env={**os.environ, "LC_ALL": "C", "LANG": "C"})
            for line in iter(proc.stdout.readline, ''):
                chunks.append(line); self.output.emit(line.rstrip())
            proc.stdout.close(); rc = proc.wait()
            output = ''.join(chunks)
            if tracks_packages:
                dpkg_changes = dpkg_changes_since(dpkg_offset)
                write_package_history(self.args, before, package_snapshot(), rc, dpkg_changes)
            if rc != 0 and tracks_packages:
                log_apt_problem(self.args, rc, output)
            self.finished_text.emit(rc, output)
        except Exception as exc:
            if tracks_packages:
                dpkg_changes = dpkg_changes_since(dpkg_offset)
                write_package_history(self.args, before, package_snapshot(), 1, dpkg_changes)
                log_apt_problem(self.args, 1, str(exc))
            self.finished_text.emit(1, str(exc))

class CommandStreamJob(QThread):
    """Führt einen einzelnen Befehl aus und liefert seine Ausgabe zeilenweise."""
    output = Signal(str)
    finished_text = Signal(int, str)

    def __init__(self, args):
        super().__init__()
        self.args = [str(value) for value in args]

    def run(self):
        chunks = []
        try:
            proc = subprocess.Popen(
                self.args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, bufsize=1, universal_newlines=True,
                env={**os.environ, "LC_ALL": "C", "LANG": "C"})
            for line in iter(proc.stdout.readline, ''):
                chunks.append(line)
                self.output.emit(line.rstrip())
            proc.stdout.close()
            rc = proc.wait()
            self.finished_text.emit(rc, ''.join(chunks))
        except Exception as exc:
            self.finished_text.emit(1, str(exc))


class FunctionJob(QThread):
    # A central strong-reference set prevents Python from collecting a QThread
    # when a view is switched quickly and its per-view job list is reset.
    _live_jobs = set()
    result=Signal(object)
    failed=Signal(str)
    progress=Signal(int, int)
    progress_detail=Signal(int, int, str)
    output=Signal(str)
    def __init__(self, fn, with_progress=False, with_progress_detail=False, with_progress_detail_output=False):
        super().__init__()
        self.fn=fn
        self.with_progress=with_progress
        self.with_progress_detail=with_progress_detail
        self.with_progress_detail_output=with_progress_detail_output
        self._live_jobs.add(self)
        self.finished.connect(lambda job=self: self._live_jobs.discard(job))
    def cancel(self):
        """Bittet einen laufenden Hintergrundjob, kontrolliert abzubrechen."""
        self.requestInterruption()

    def run(self):
        try:
            if self.with_progress_detail_output:
                result = self.fn(self.progress_detail.emit, self.output.emit)
            elif self.with_progress_detail:
                result = self.fn(self.progress_detail.emit)
            else:
                result = self.fn(self.progress.emit) if self.with_progress else self.fn()
            self.result.emit(result)
        except Exception as e:
            self.failed.emit(str(e))

class ActionProgressDialog(QDialog):
    """Separates live action output from the normal protocol/details pane."""
    def __init__(self, parent, title, description, english=False, settings=None, setting_key=None):
        super().__init__(parent)
        self.english = english
        if english:
            title = {"Paketaktionen": "Package actions", "Paketaktionen bestätigen": "Confirm package actions"}.get(title, title)
            description = {"1 ausgewählte Paketaktion(en) werden ausgeführt.": "1 selected package action(s) are being executed."}.get(description, description)
        self.setWindowTitle(title)
        self._main_progress_key = "action-dialog-" + str(id(self))
        if parent is not None and hasattr(parent, "_catalog_activity_start"):
            parent._catalog_activity_start(self._main_progress_key, title)
            parent._main_progress_set(None, title)
        self.resize(800, 520)
        self.setWindowModality(Qt.WindowModal)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(description))
        self.current = QLabel("Starting operation …" if english else "Vorgang wird gestartet …")
        layout.addWidget(self.current)
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setFormat("%p %")
        layout.addWidget(self.progress)
        self.output = QTextEdit()
        self.output.setReadOnly(True)
        self.output.setContextMenuPolicy(Qt.CustomContextMenu)
        self.output.customContextMenuRequested.connect(self.show_output_context_menu)
        layout.addWidget(self.output, 1)
        self.auto_close = QCheckBox("Close window after successful action" if english else "Fenster nach erfolgreicher Aktion schließen")
        self._settings = settings
        self._setting_key = setting_key
        remembered = True
        if settings is not None and setting_key:
            shared_key = "progress/auto_close_after_success"
            if settings.contains(shared_key):
                remembered = settings.value(shared_key, True, type=bool)
            else:
                # Migrate the earlier per-window preferences. If any prior
                # dialog explicitly disabled auto-close, preserve that safer
                # choice instead of silently closing the next window.
                legacy_keys = (
                    "snap/auto_close_updates", "snap/auto_close_queued_actions",
                    "apt/auto_close_package_actions", "apt/auto_close_system_updates",
                    "apt/auto_close_security_install", "apt/auto_close_repository_check",
                )
                legacy_values = [settings.value(key, type=bool) for key in legacy_keys if settings.contains(key)]
                remembered = all(legacy_values) if legacy_values else True
            settings.setValue(shared_key, bool(remembered))
            settings.sync()
        self.auto_close.setChecked(bool(remembered))
        if settings is not None and setting_key:
            def save_auto_close(checked):
                # Keep one authoritative preference for every progress dialog
                # and mirror it to the legacy/action-specific key.
                settings.setValue("progress/auto_close_after_success", bool(checked))
                settings.setValue(setting_key, bool(checked))
                settings.sync()
            self.auto_close.toggled.connect(save_auto_close)
            # Persist the initial state too, so all dialogs read the same value.
            settings.setValue("progress/auto_close_after_success", bool(remembered))
            settings.setValue(setting_key, bool(remembered))
            settings.sync()
        layout.addWidget(self.auto_close)
        self.close_button = QPushButton("Operation in progress …" if english else "Vorgang läuft …")
        self.close_button.setEnabled(False)
        self.close_button.clicked.connect(self.accept)
        layout.addWidget(self.close_button)

    def show_output_context_menu(self, position):
        menu = QMenu(self.output)
        copy_action = menu.addAction("Copy" if self.english else "Kopieren")
        copy_action.setEnabled(bool(self.output.textCursor().hasSelection()))
        copy_action.triggered.connect(self.output.copy)
        select_action = menu.addAction("Select all" if self.english else "Alles auswählen")
        select_action.setEnabled(bool(self.output.toPlainText()))
        select_action.triggered.connect(self.output.selectAll)
        menu.exec(self.output.mapToGlobal(position))

    def append_output(self, line):
        if not line:
            return

        # Normalize only stable APT/dpkg status text. Package identifiers,
        # versions, paths and free-form error details are deliberately kept.
        if self.english:
            replacements = (
                ("Paketlisten werden gelesen", "Reading package lists"),
                ("Abhängigkeitsbaum wird aufgebaut", "Building dependency tree"),
                ("Statusinformationen werden eingelesen", "Reading state information"),
                ("Datenbank wird gelesen", "Reading database"),
                ("Vorbereitung zum Entfernen", "Preparing for removal"),
                ("Vorbereitung zum Entpacken von ", "Preparing to unpack "),
                ("Vorbereitung zum Entpacken", "Preparing to unpack"),
                ("Entpacken von ", "Unpacking "),
                ("Entpacken", "Unpacking"),
                ("Einrichten von ", "Setting up "),
                ("Einrichten", "Setting up"),
                ("Entfernen von ", "Removing "),
                ("Entfernen", "Removing"),
                ("Trigger werden verarbeitet für ", "Processing triggers for "),
                ("Trigger werden verarbeitet", "Processing triggers"),
                ("Verarbeite Trigger für ", "Processing triggers for "),
                ("Konfigurieren", "Configuring"),
                ("Installiert", "Installed"),
                ("Holen:", "Get:"),
                ("Treffer:", "Hit:"),
                ("Ignoriert:", "Ign:"),
                ("Fehler:", "Err:"),
                ("Paketlisten sind aktuell.", "All packages are up to date."),
                ("Alle Pakete sind aktuell.", "All packages are up to date."),
                ("Die folgenden Pakete werden aktualisiert:", "The following packages will be upgraded:"),
                ("Die folgenden Pakete werden ENTFERNT:", "The following packages will be REMOVED:"),
                ("Die folgenden NEUEN Pakete werden installiert:", "The following NEW packages will be installed:"),
                ("Die folgenden Pakete werden HERABGESTUFT:", "The following packages will be DOWNGRADED:"),
                ("Möchten Sie fortfahren?", "Do you want to continue?"),
                ("Abbruch.", "Aborted."),
                ("Paket wird verarbeitet", "Processing package"),
                ("Pakete werden heruntergeladen", "Downloading packages"),
            )
            for old, new in replacements:
                line = line.replace(old, new)
            line = re.sub(r"^\(Datenbank wird gelesen …\s*(\d+)\s*%\)$",
                          r"(Reading database ... \1%)", line)
            line = re.sub(
                r"^\(Datenbank wird gelesen …\s*(\d+) Dateien und Verzeichnisse sind derzeit installiert\.\)$",
                r"(Reading database ... \1 files and directories currently installed.)", line)
            line = re.sub(r"^Es wurden ([\d.,]+) ([^ ]+) in ([\d.,]+) ([^ ]+) geholt\.$",
                          r"Fetched \1 \2 in \3 \4.", line)
        else:
            replacements = (
                ("Reading package lists", "Paketlisten werden gelesen"),
                ("Building dependency tree", "Abhängigkeitsbaum wird aufgebaut"),
                ("Reading state information", "Statusinformationen werden eingelesen"),
                ("Reading database", "Datenbank wird gelesen"),
                ("Preparing for removal", "Vorbereitung zum Entfernen"),
                ("Preparing to unpack ", "Vorbereitung zum Entpacken von "),
                ("Preparing to unpack", "Vorbereitung zum Entpacken"),
                ("Unpacking ", "Entpacken von "),
                ("Unpacking", "Entpacken"),
                ("Setting up ", "Einrichten von "),
                ("Setting up", "Einrichten"),
                ("Removing ", "Entfernen von "),
                ("Removing", "Entfernen"),
                ("Processing triggers for ", "Trigger werden verarbeitet für "),
                ("Processing triggers", "Trigger werden verarbeitet"),
                ("Configuring", "Konfigurieren"),
                ("Installed", "Installiert"),
                ("Get:", "Holen:"),
                ("Hit:", "Treffer:"),
                ("Ign:", "Ignoriert:"),
                ("Err:", "Fehler:"),
                ("All packages are up to date.", "Alle Pakete sind aktuell."),
                ("The following packages will be upgraded:", "Die folgenden Pakete werden aktualisiert:"),
                ("The following packages will be REMOVED:", "Die folgenden Pakete werden ENTFERNT:"),
                ("The following NEW packages will be installed:", "Die folgenden NEUEN Pakete werden installiert:"),
                ("The following packages will be DOWNGRADED:", "Die folgenden Pakete werden HERABGESTUFT:"),
                ("Do you want to continue?", "Möchten Sie fortfahren?"),
                ("Aborted.", "Abbruch."),
                ("Processing package", "Paket wird verarbeitet"),
                ("Downloading packages", "Pakete werden heruntergeladen"),
            )
            for old, new in replacements:
                line = line.replace(old, new)

            # dpkg status-fd lines: keep the machine fields, translate only the action.
            match = re.match(
                r"^(pmstatus:[^:]+:[^:]+:)(Preparing for removal|Removing|Preparing to unpack|Unpacking|Configuring|Setting up|Installed)(.*)$",
                line)
            if match:
                labels = {
                    "Preparing for removal": "Vorbereitung zum Entfernen",
                    "Removing": "Entfernen",
                    "Preparing to unpack": "Vorbereitung zum Entpacken",
                    "Unpacking": "Entpacken",
                    "Configuring": "Konfigurieren",
                    "Setting up": "Einrichten",
                    "Installed": "Installiert",
                }
                line = match.group(1) + labels[match.group(2)] + match.group(3)

            # dpkg database counters; leave the numeric count untouched.
            line = re.sub(r"^\(Reading database \.{3}\s*(\d+)%\)$",
                          r"(Datenbank wird gelesen … \1 %)", line)
            line = re.sub(
                r"^\(Reading database \.{3}\s*(\d+) files and directories currently installed\.\)$",
                r"(Datenbank wird gelesen … \1 Dateien und Verzeichnisse sind derzeit installiert.)", line)
            line = re.sub(r"^Fetched ([\d.,]+) ([^ ]+) in ([\d.,]+) ([^ ]+)\.$",
                          r"\1 \2 wurden in \3 \4 geholt.", line)

        self.output.append(line)

    def set_progress(self, percent, message):
        if percent is not None:
            self.progress.setRange(0, 100)
            self.progress.setValue(max(0, min(100, int(percent))))
        else:
            self.progress.setRange(0, 0)
        if message:
            self.current.setText(("Current: " if self.english else "Aktuell: ") + message)
        parent = self.parent()
        if parent is not None and hasattr(parent, "_main_progress_set"):
            parent._main_progress_set(percent, message or self.windowTitle())

    def finish(self, code):
        if code == 0:
            self.progress.setValue(100)
            self.current.setText("Action completed successfully." if self.english else "Aktion erfolgreich abgeschlossen.")
            self.close_button.setText("Close" if self.english else "Schließen")
        else:
            self.current.setText((f"Action failed (error code {code})." if self.english else f"Aktion fehlgeschlagen (Fehlercode {code})."))
            self.close_button.setText("Close" if self.english else "Schließen")
        self.close_button.setEnabled(True)
        parent = self.parent()
        if parent is not None and hasattr(parent, "_catalog_activity_finish"):
            parent._catalog_activity_finish(self._main_progress_key)
            if not getattr(parent, "_catalog_activity", {}):
                parent.catalog_activity_bar.setRange(0, 0)
                parent.catalog_activity_bar.setTextVisible(False)
        # Nur bei erfolgreichem Abschluss automatisch schließen. Bei Fehlern
        # bleibt das Protokoll sichtbar, damit die Ursache gelesen werden kann.
        should_close = self.auto_close.isChecked()
        if self._settings is not None and self._setting_key:
            self._settings.sync()
            should_close = self._settings.value(self._setting_key, should_close, type=bool)
        if code == 0 and should_close:
            QTimer.singleShot(1200, self.accept)
class Window(QMainWindow):
    def __init__(self):
        super().__init__(); self.setWindowTitle("LunaPaket – Paketverwaltung · "+VERSION); self.resize(1100,720); self.queue={}
        self.catalog_cache = None
        self._catalog_loading = False
        self._table_catalog_ready = False
        self._table_mode = None
        self._theme_placeholder = True
        # Auch bei pkexec muss LunaPaket die Einstellungen des angemeldeten
        # Desktop-Benutzers verwenden und nicht /root/.config.
        desktop_uid = int(os.environ.get("LUNAPAKET_DESKTOP_UID", os.environ.get("PKEXEC_UID", os.environ.get("SUDO_UID", os.getuid()))))
        desktop_user = pwd.getpwuid(desktop_uid)
        config_home = os.environ.get("XDG_CONFIG_HOME") if desktop_uid == os.getuid() else None
        if not config_home:
            config_home = os.path.join(desktop_user.pw_dir, ".config")
        settings_dir = os.path.join(config_home, "LunaPaket")
        os.makedirs(settings_dir, mode=0o700, exist_ok=True)
        self.settings = QSettings(os.path.join(settings_dir, "LunaPaket.conf"), QSettings.IniFormat)
        self.language = str(self.settings.value("language", "de"))
        self.theme = str(self.settings.value("theme", "dark"))
        self.font_size = int(self.settings.value("font_size", 11))
        app_font = QApplication.font(); app_font.setPointSize(self.font_size); QApplication.setFont(app_font)
        self.apply_theme()
        w=QWidget(); self.setCentralWidget(w); outer=QHBoxLayout(w)
        main_splitter = QSplitter(Qt.Horizontal)
        self.main_splitter = main_splitter
        main_splitter.setChildrenCollapsible(False)
        main_splitter.setHandleWidth(7)
        outer.addWidget(main_splitter)
        # Zwei getrennte Listen: Grundansichten bleiben oben, Themenbereiche
        # werden mit einem Stretch-Element am unteren Rand der Seitenleiste verankert.
        self.sidebar_panel = QWidget()
        self.sidebar_panel.setMinimumWidth(205)
        self.sidebar_panel.setMaximumWidth(600)
        sidebar_layout = QVBoxLayout(self.sidebar_panel)
        sidebar_layout.setContentsMargins(0, 0, 0, 0)
        sidebar_layout.setSpacing(0)
        self.sidebar = QListWidget()
        self.sidebar.setObjectName("packageSidebar")
        self.sidebar.addItems(["Alle Pakete", "Installiert", "Nicht installiert", "Aufräumen", "Vorgemerkt"])
        self.sidebar.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.sidebar.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        sidebar_layout.addWidget(self.sidebar)
        sidebar_layout.addStretch(1)
        self.topic_sidebar = QListWidget()
        self.topic_sidebar.setObjectName("packageSidebar")
        for _key, label_de, _label_en, _pattern in TOPIC_CATEGORIES:
            self.topic_sidebar.addItem(label_de)
        # Die Themenliste bleibt unten verankert; Scrollleisten werden ausgeblendet.
        # Scrollen per Mausrad bleibt bei Bedarf weiterhin möglich.
        self.topic_sidebar.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.topic_sidebar.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.topic_sidebar.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        sidebar_layout.addWidget(self.topic_sidebar)
        self._sidebar_sync = False
        self.sidebar.setCurrentRow(0)
        self.sidebar.currentRowChanged.connect(self._base_sidebar_changed)
        self.topic_sidebar.currentRowChanged.connect(self._topic_sidebar_changed)
        main_splitter.addWidget(self.sidebar_panel)
        self.sidebar.setFixedHeight(5 * 40 + 12)
        self.topic_sidebar.setFixedHeight(len(TOPIC_CATEGORIES) * 40 + 12)
        content=QWidget(); main_splitter.addWidget(content); main_splitter.setStretchFactor(0, 0); main_splitter.setStretchFactor(1, 1); main_splitter.setSizes([280, 1320]); l=QVBoxLayout(content)
        h=QHBoxLayout(); title=QLabel("<span style='font-size:22pt;color:#b99aff;font-weight:bold'>LunaPaket</span><br>" + ("Package management: Debian / Flathub / Snap" if self.language == "en" else "Paketverwaltung: Debian / Flathub / Snap")); self._main_subtitle_label = title; h.addWidget(title)
        h.addSpacing(14)
        self.apt_mode_btn = QPushButton("🐧  APT (Debian)")
        self.flatpak_mode_btn = QPushButton("🧊  Flathub (Flatpak)")
        self.snap_mode_btn = QPushButton("🟠  Snap")
        self.apt_mode_btn.setCheckable(True); self.flatpak_mode_btn.setCheckable(True); self.snap_mode_btn.setCheckable(True)
        self.apt_mode_btn.clicked.connect(lambda: self.set_package_mode("apt"))
        self.flatpak_mode_btn.clicked.connect(lambda: self.set_package_mode("flatpak"))
        self.snap_mode_btn.clicked.connect(lambda: self.set_package_mode("snap"))
        h.addWidget(self.apt_mode_btn); h.addWidget(self.flatpak_mode_btn); h.addWidget(self.snap_mode_btn)
        self.snap_channel_label = QLabel("Snap-Kanal:" if self.language == "de" else "Snap channel:")
        self.snap_channel_combo = QComboBox()
        for channel, label_de, label_en in (("latest/stable", "Stable", "Stable"),
                                             ("latest/candidate", "Candidate", "Candidate"),
                                             ("latest/beta", "Beta", "Beta"),
                                             ("latest/edge", "Edge", "Edge")):
            self.snap_channel_combo.addItem(label_de if self.language == "de" else label_en, channel)
        saved_channel = str(self.settings.value("snap/channel", "latest/stable"))
        channel_index = self.snap_channel_combo.findData(saved_channel)
        self.snap_channel_combo.setCurrentIndex(channel_index if channel_index >= 0 else 0)
        self.snap_channel_combo.currentIndexChanged.connect(self._snap_channel_changed)
        # Die Kanalzähler werden erst nach dem Anzeigen des Hauptfensters
        # im Hintergrund aus den vier Snap-Katalogen gelesen.
        self._set_snap_channel_labels({})
        QTimer.singleShot(0, self._update_snap_channel_labels)
        h.addWidget(self.snap_channel_label); h.addWidget(self.snap_channel_combo)
        self.snap_channel_label.setVisible(False); self.snap_channel_combo.setVisible(False)
        h.addStretch()
        self.repo_btn=QPushButton("Paketquellen verwalten")
        self.repo_btn.setToolTip("APT-Repositories hinzufügen, bearbeiten, aktivieren oder deaktivieren")
        self.repo_btn.clicked.connect(self.manage_sources)
        h.addWidget(self.repo_btn)
        self.flatpak_update_btn = QPushButton("Flatpak-Updates suchen")
        self.flatpak_update_btn.clicked.connect(self.check_flatpak_updates)
        self.flatpak_update_btn.setVisible(False)
        h.addWidget(self.flatpak_update_btn)
        self.flatpak_catalog_refresh_btn = QPushButton("Flathub-Katalog aktualisieren")
        self.flatpak_catalog_refresh_btn.clicked.connect(self.refresh_flatpak_catalog)
        self.flatpak_catalog_refresh_btn.setVisible(False)
        self.snap_update_btn = QPushButton("Snap-Updates suchen")
        self.snap_update_btn.clicked.connect(self.check_snap_updates)
        self.snap_update_btn.setVisible(False)
        h.addWidget(self.snap_update_btn)
        self.snap_catalog_refresh_btn = QPushButton("Snap-Katalog aktualisieren")
        self.snap_catalog_refresh_btn.clicked.connect(self.refresh_snap_catalog)
        self.snap_catalog_refresh_btn.setVisible(False)
        self.upgrade_btn=QPushButton("System aktualisieren"); self.upgrade_btn.clicked.connect(self.upgrade); h.addWidget(self.upgrade_btn)
        self.security_updates_btn=QPushButton("Sicherheitsupdates verwalten"); self.security_updates_btn.clicked.connect(self.manage_security_updates); h.addWidget(self.security_updates_btn); l.addLayout(h)
        # Direkter Zugriff auf die beiden Zusatzfunktionen – nicht nur im Dateimenü.
        tools_row = QHBoxLayout()
        self.appimage_toolbar_btn = QPushButton("AppImage-Verwaltung" if self.language == "de" else "AppImage Management")
        self.appimage_toolbar_btn.setToolTip("AppImages importieren, starten, aktualisieren und entfernen" if self.language == "de" else "Import, launch, update and remove AppImages")
        self.appimage_toolbar_btn.clicked.connect(self.manage_appimages)
        tools_row.addWidget(self.appimage_toolbar_btn)
        self.update_watcher_toolbar_btn = QPushButton()
        self.update_watcher_toolbar_btn.clicked.connect(self.show_update_watcher_settings)
        tools_row.addWidget(self.update_watcher_toolbar_btn)
        self.update_watcher_toolbar_status = QLabel("")
        tools_row.addWidget(self.update_watcher_toolbar_status)
        tools_row.addStretch(1)
        l.addLayout(tools_row)
        # Globale Aktivitätsanzeige: bleibt beim Wechsel zwischen APT, Flathub und Snap sichtbar.
        self._catalog_activity = {}
        self.catalog_activity_panel = QWidget()
        activity_layout = QVBoxLayout(self.catalog_activity_panel)
        activity_layout.setContentsMargins(2, 3, 2, 3)
        activity_layout.setSpacing(3)
        self.catalog_activity_label = QLabel("")
        self.catalog_activity_label.setStyleSheet("color: #c7b2ff; font-weight: 600;")
        activity_layout.addWidget(self.catalog_activity_label)
        self.catalog_activity_bar = QProgressBar()
        self.catalog_activity_bar.setRange(0, 0)
        self.catalog_activity_bar.setTextVisible(False)
        self.catalog_activity_bar.setMaximumHeight(8)
        activity_layout.addWidget(self.catalog_activity_bar)
        self.catalog_activity_panel.hide()
        l.addWidget(self.catalog_activity_panel)
        self.security_auto_timer = QTimer(self)
        self.security_auto_timer.timeout.connect(self.check_security_updates_silently)
        self.configure_security_timer()
        self.update_watcher_timer = QTimer(self)
        self.update_watcher_timer.timeout.connect(self.check_all_updates_silently)
        self.configure_update_watcher()
        self._init_tray_icon()
        # Beim JEDEN Programmstart einmal prüfen – unabhängig davon, ob die
        # wiederkehrende Hintergrundprüfung in den Einstellungen aktiv ist.
        QTimer.singleShot(5000, self.check_all_updates_silently)
        bar=QHBoxLayout(); self.search=QLineEdit(); self.search.setPlaceholderText("Pakete suchen …"); self.search.returnPressed.connect(self.search_pkgs); self.search.setContextMenuPolicy(Qt.CustomContextMenu); self.search.customContextMenuRequested.connect(lambda pos, w=self.search: self.show_german_text_context_menu(w, pos)); bar.addWidget(self.search,1)
        self.filter=QComboBox(); self.filter.addItems(["Suchergebnisse","Installierte Pakete"]); self.filter.currentIndexChanged.connect(self.search_pkgs); bar.addWidget(self.filter)
        b=QPushButton("Suchen"); b.clicked.connect(self.search_pkgs); bar.addWidget(b); l.addLayout(bar)
        self.cleanup_select_all = QCheckBox("Alle Pakete vormerken")
        self.cleanup_select_all.setToolTip("Alle von APT als entbehrlich erkannten Pakete zur Entfernung vormerken")
        self.cleanup_select_all.setVisible(False)
        self.cleanup_select_all.toggled.connect(self.toggle_all_cleanup_packages)
        l.addWidget(self.cleanup_select_all)
        self.show_system_apps = QCheckBox("System-Apps anzeigen")
        self.show_system_apps.setToolTip("Auch Snap-Systemkomponenten und Flatpak-Laufzeitumgebungen in der Installiert-Liste anzeigen")
        self.show_system_apps.setChecked(str(self.settings.value("packages/show_system_apps", "false")).lower() in ("1", "true", "yes"))
        self.show_system_apps.toggled.connect(self._system_apps_filter_changed)
        self.show_system_apps.setVisible(False)
        l.addWidget(self.show_system_apps)
        # Vertikaler Teiler: Tabellenbereich oben, Paketdetails/Status unten.
        self.work_splitter = QSplitter(Qt.Vertical)
        self.work_splitter.setChildrenCollapsible(False)
        self.work_splitter.setHandleWidth(7)
        upper_panel = QWidget(); upper_layout = QVBoxLayout(upper_panel)
        upper_layout.setContentsMargins(0, 0, 0, 0)
        self.table=PackageTableView(self); self.table.setHorizontalHeaderLabels(["","Paket","Version","Status","Beschreibung"]); self.table.horizontalHeader().setSortIndicatorShown(True); self.table.horizontalHeader().setStretchLastSection(True); self.table.setColumnWidth(0,34); self.table.setColumnWidth(1,270); self.table.setColumnWidth(2,135); self.table.setColumnWidth(3,145); self.table.setIconSize(QSize(44,44)); self.table.verticalHeader().setDefaultSectionSize(54); self.table.selectionModel().selectionChanged.connect(self.details_for_selected); self.table.itemChanged.connect(self.checkbox_changed); self.table.setContextMenuPolicy(Qt.CustomContextMenu); self.table.customContextMenuRequested.connect(self.package_context_menu); upper_layout.addWidget(self.table, 1)
        self.table.verticalScrollBar().valueChanged.connect(lambda _value: self._load_visible_apt_icons() if not self.flatpak_mode else None)
        # Snap-Symbole werden bedarfsgesteuert für sichtbare Tabellenzeilen geladen.
        self._snap_icon_job = None
        self._snap_icon_prefetch_job = None
        self._snap_icon_pending = set()
        self._snap_icon_timer = QTimer(self)
        self._snap_icon_timer.setInterval(180)
        self._snap_icon_timer.timeout.connect(self._load_visible_snap_icons)
        self._snap_icon_timer.start()
        row=QHBoxLayout()
        clear_queue_btn=QPushButton("Vormerkung löschen")
        clear_queue_btn.clicked.connect(self.clear_queue)
        row.addWidget(clear_queue_btn)
        apply_queue_btn=QPushButton("Vorgemerkte Änderungen anwenden")
        apply_queue_btn.clicked.connect(self.apply_queued_changes)
        row.addWidget(apply_queue_btn)
        self.apt_queue_widgets = [clear_queue_btn, apply_queue_btn]
        # Dieselben Vormerkungsaktionen wie in der APT-Ansicht werden auch
        # für Flatpak verwendet; nur die Ausführung unterscheidet sich intern.
        self.flatpak_queue_widgets = self.apt_queue_widgets
        upper_layout.addLayout(row)
        lower_panel = QWidget(); lower_layout = QVBoxLayout(lower_panel)
        lower_layout.setContentsMargins(0, 0, 0, 0)
        self.details_title = QLabel("Anwendungsdetails")
        self.details_title.setStyleSheet("font-weight: bold; color: #b99aff;")
        lower_layout.addWidget(self.details_title)
        self.lower_content = QSplitter(Qt.Horizontal)
        self.lower_content.setChildrenCollapsible(False)
        self.lower_content.setHandleWidth(6)
        self.details = QTextEdit()
        self.details.setReadOnly(True)
        self.details.setContextMenuPolicy(Qt.CustomContextMenu)
        self.details.customContextMenuRequested.connect(lambda pos, w=self.details: self.show_german_text_context_menu(w, pos))
        self.details.setMinimumWidth(320)
        self.lower_content.addWidget(self.details)
        self.flatpak_gallery = QWidget()
        self.flatpak_gallery_layout = QHBoxLayout(self.flatpak_gallery)
        self.flatpak_gallery_layout.setContentsMargins(4, 4, 4, 4)
        self.flatpak_gallery_layout.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.flatpak_gallery_scroll = QScrollArea()
        self.flatpak_gallery_scroll.setWidgetResizable(True)
        self.flatpak_gallery_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.flatpak_gallery_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.flatpak_gallery_scroll.setWidget(self.flatpak_gallery)
        self.lower_content.addWidget(self.flatpak_gallery_scroll)
        self.lower_content.setStretchFactor(0, 0)
        self.lower_content.setStretchFactor(1, 1)
        lower_layout.addWidget(self.lower_content, 1)
        self.lower_content.setSizes([560, 840])
        self.flatpak_screenshot = QLabel()  # compatibility placeholder; gallery is used instead
        self.flatpak_screenshot.setVisible(False)
        self.queue_label = QLabel("Keine vorgemerkten Änderungen")
        self.queue_label.setWordWrap(True)
        self.queue_label.setMinimumWidth(0)
        self.queue_label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.queue_scroll = QScrollArea()
        self.queue_scroll.setWidgetResizable(True)
        self.queue_scroll.setFrameShape(QFrame.NoFrame)
        self.queue_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.queue_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.queue_scroll.setMinimumWidth(0)
        self.queue_scroll.setMaximumHeight(82)
        self.queue_scroll.setWidget(self.queue_label)
        lower_layout.addWidget(self.queue_scroll)
        self.status=QLabel("Bereit"); lower_layout.addWidget(self.status)
        # Compatibility alias: every legacy progress call now targets the
        # single activity bar at the top of the main window.
        self.catalog_progress_bar = self.catalog_activity_bar
        self.work_splitter.addWidget(upper_panel); self.work_splitter.addWidget(lower_panel)
        self.work_splitter.setStretchFactor(0, 4); self.work_splitter.setStretchFactor(1, 1)
        self.work_splitter.setSizes([560, 180])
        saved_h = self.settings.value("layout/horizontal_splitter")
        saved_v = self.settings.value("layout/vertical_splitter")
        # Standardwerte nur beim allerersten Start setzen. Gespeicherte Werte
        # werden nach dem Layout-Aufbau erneut angewendet, damit Qt sie nicht
        # durch die anfänglichen Widget-Größen überschreibt.
        if not saved_h:
            main_splitter.setSizes([220, 1100])
        if not saved_v:
            self.work_splitter.setSizes([680, 150])
        def save_splitter_states(*_):
            self.settings.setValue("layout/horizontal_splitter", main_splitter.saveState())
            self.settings.setValue("layout/vertical_splitter", self.work_splitter.saveState())
        main_splitter.splitterMoved.connect(save_splitter_states)
        self.work_splitter.splitterMoved.connect(save_splitter_states)
        QTimer.singleShot(0, lambda: (
            main_splitter.restoreState(saved_h) if saved_h else None,
            self.work_splitter.restoreState(saved_v) if saved_v else None
        ))
        l.addWidget(self.work_splitter, 1)
        # Hauptmenü „Datei“ mit den wichtigsten Datei- und Programmaktionen.
        file_menu = self.menuBar().addMenu("Datei")

        open_deb_action = QAction("DEB-Pakete öffnen …", self)
        open_deb_action.setShortcut("Ctrl+O")
        open_deb_action.setToolTip("Eine oder mehrere lokale Debian-Paketdateien auswählen und installieren")
        open_deb_action.triggered.connect(lambda checked=False: self.install_local_deb())
        file_menu.addAction(open_deb_action)

        apply_queue_action = QAction("Vorgemerkte Änderungen anwenden", self)
        apply_queue_action.setShortcut("Ctrl+Return")
        apply_queue_action.setToolTip("Vorgemerkte Paketinstallationen und -entfernungen ausführen")
        apply_queue_action.triggered.connect(self.apply_queued_changes)
        file_menu.addAction(apply_queue_action)

        refresh_action = QAction("Paketlisten aktualisieren", self)
        refresh_action.setShortcut("Ctrl+R")
        refresh_action.triggered.connect(self.update_lists)
        file_menu.addAction(refresh_action)

        history_action = QAction("Paketverlauf anzeigen …", self)
        history_action.setToolTip("Zuletzt installierte, entfernte und aktualisierte Pakete anzeigen")
        history_action.triggered.connect(self.show_package_history)
        file_menu.addAction(history_action)

        appimage_action = QAction("AppImage Management …" if self.language == "en" else "AppImage-Verwaltung …", self)
        appimage_action.triggered.connect(self.manage_appimages)
        file_menu.addAction(appimage_action)
        watcher_action = QAction("Update Watcher …" if self.language == "en" else "Update-Wächter …", self)
        watcher_action.triggered.connect(self.show_update_watcher_settings)
        file_menu.addAction(watcher_action)

        file_menu.addSeparator()
        exit_action = QAction("Beenden", self)
        exit_action.setShortcut("Ctrl+Q")
        exit_action.triggered.connect(self.close)
        file_menu.addAction(exit_action)

        m=self.menuBar().addMenu("Paketquellen")
        manage_sources_action=QAction("Paketquellen verwalten …",self)
        manage_sources_action.triggered.connect(self.manage_sources)
        m.addAction(manage_sources_action)
        m.addSeparator()
        check_sources_action=QAction("Paketquellen prüfen / Paketlisten aktualisieren",self)
        check_sources_action.triggered.connect(self.check_sources)
        m.addAction(check_sources_action)
        view_sources_action=QAction("Paketquellen anzeigen",self)
        view_sources_action.triggered.connect(self.sources)
        m.addAction(view_sources_action)
        settings_menu=self.menuBar().addMenu("Einstellungen")
        distribution_action = QAction("Distribution …", self)
        distribution_action.triggered.connect(self.distribution_settings)
        settings_menu.addAction(distribution_action)
        font_action=QAction("Schriftgröße …",self); font_action.triggered.connect(self.choose_font_size); settings_menu.addAction(font_action)
        settings_menu.addSeparator()
        settings_action = QAction("Allgemeine Einstellungen …", self)
        settings_action.triggered.connect(self.show_settings)
        settings_menu.addAction(settings_action)
        self.remember_window_enabled = self.settings.value("window/remember", True, type=bool)
        self.clean_cache_enabled = self.settings.value("package/clean_cache_after_install", True, type=bool)
        help_menu = self.menuBar().addMenu("Hilfe")
        def show_about():
            title = "Über LunaPaket" if self.language == "de" else "About LunaPaket"
            description = ("Grafische Paketverwaltung für Debian." if self.language == "de"
                           else "Graphical package manager for Debian.")
            about_html = (
                "<div style='min-width:300px;'>"
                "<div style='font-size:20pt;font-weight:700;color:#a98bff;'>LunaPaket</div>"
                f"<div style='font-size:10pt;margin-top:3px;'>Version {VERSION}</div>"
                "<hr style='border:0;border-top:1px solid #666;margin:12px 0;'>"
                "<div style='font-size:12pt;font-weight:600;'>Goldisoft 2026</div>"
                f"<div style='font-size:10pt;margin-top:7px;'>{description}</div>"
                "</div>"
            )
            QMessageBox.about(self, title, about_html)

        help_menu.addAction("Über LunaPaket", show_about)
        self.flatpak_mode = False
        self.snap_mode = False
        self.flatpak_queue = {}
        self.flatpak_catalog = []
        self.flatpak_loading = False
        self.snap_catalog = []
        self.snap_loading = False
        self.table.package_model.flatpak_mode = False
        self.set_package_mode("apt", initial=True)
        self.translate_main_window()
        self.load_installed()
        if self.remember_window_enabled and self.settings.contains("window/geometry"):
            geometry = self.settings.value("window/geometry")
            if geometry:
                self.restoreGeometry(geometry)
        self._settings_uid = desktop_uid
        self._settings_gid = desktop_user.pw_gid
        self._settings_dir = settings_dir
        self._settings_file = os.path.join(settings_dir, "LunaPaket.conf")
        self._sync_settings_permissions()
        # Flathub-Katalog nach dem ersten Anzeigen der Oberfläche vorladen.
        # Der Worker läuft unabhängig von der gerade sichtbaren APT-Ansicht.
        QTimer.singleShot(1200, self._preload_flatpak_catalog)
        QTimer.singleShot(1800, self._run_first_start_snap_rebuild)

    def _clear_snap_catalog_cache(self):
        """Delete only LunaPaket's Snap catalog databases, never APT/Flathub/settings."""
        cache_root = Path.home() / ".cache" / "LunaPaket"
        if not cache_root.is_dir():
            return
        for path in cache_root.glob("snap_catalog*.sqlite3*"):
            try:
                if path.is_file():
                    path.unlink()
            except OSError:
                pass

    def _snap_rebuild_marker_path(self):
        cache_root = Path.home() / ".cache" / "LunaPaket"
        cache_root.mkdir(parents=True, exist_ok=True)
        return cache_root / "snap_full_rebuild_done_0_1_47_v3"

    def _write_snap_rebuild_marker(self):
        """Persistiert den erfolgreichen Einmal-Neuaufbau unabhängig von QSettings."""
        marker_path = self._snap_rebuild_marker_path()
        try:
            tmp = marker_path.with_suffix(".tmp")
            with open(tmp, "w", encoding="ascii") as handle:
                handle.write("done\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, marker_path)
        except OSError:
            pass
        self.settings.setValue("cache/snap_full_rebuild_done_0_1_47_v3", True)
        self.settings.sync()

    def _remove_legacy_snap_rebuild_markers(self):
        """Entfernt alte 0.1.47-Marker vor der Prüfung des neuen Markers."""
        try:
            self.settings.remove("cache/snap_full_rebuild_done_0_1_47")
            self.settings.remove("cache/snap_full_rebuild_done_0_1_47_v2")
            self.settings.sync()
        except Exception:
            pass
        cache_root = Path.home() / ".cache" / "LunaPaket"
        legacy_files = (
            cache_root / "snap_full_rebuild_done_0_1_47",
            cache_root / "snap_full_rebuild_done_0_1_47_v2",
        )
        for legacy_file in legacy_files:
            for path in (legacy_file, legacy_file.with_suffix(".tmp")):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _run_first_start_snap_rebuild(self):
        # Alte Marker dürfen den einmaligen Neuaufbau nicht blockieren.
        self._remove_legacy_snap_rebuild_markers()
        marker = "cache/snap_full_rebuild_done_0_1_47_v3"
        marker_path = self._snap_rebuild_marker_path()
        settings_done = self.settings.value(marker, False, type=bool)
        file_done = marker_path.is_file()
        if settings_done or file_done:
            if not settings_done:
                self.settings.setValue(marker, True)
                self.settings.sync()
            return
        if not shutil.which("snap"):
            return
        # Diese Migration verwendet absichtlich einen neuen Marker (v3): Auch Nutzer,
        # bei denen ein vorheriger 0.1.47-Testlauf bereits den alten Marker oder
        # teilweise gefüllte Daten hinterlassen hat, erhalten genau einen sauberen
        # Neuaufbau. Vorhandene Katalogdaten dürfen diesen Migrationslauf nicht
        # überspringen. Der Marker wird erst nach geprüftem Abschluss gesetzt.
        self._clear_snap_catalog_cache()
        self.snap_catalog = []
        self._snap_first_rebuild_pending = True
        self.status.setText("Snap-Katalog wird beim ersten Start einmalig vollständig neu aufgebaut …" if self.language == "de" else "Rebuilding the complete Snap catalog once on first launch …")
        # Die bisherige globale Anzeige oben im Hauptfenster ist die maßgebliche
        # Aktivitätsanzeige. Sie bleibt während des gesamten Worker-Laufs sichtbar,
        # auch wenn der Nutzer zwischen APT, Flathub und Snap wechselt.
        self._catalog_activity_start(
            "snap",
            "Snap-Katalog wird vollständig neu aufgebaut …" if self.language == "de"
            else "Rebuilding the complete Snap catalog …"
        )
        self.load_snap_catalog(force_refresh=True)

    def _preload_flatpak_catalog(self):
        if self.flatpak_catalog or self.flatpak_loading or not shutil.which("flatpak"):
            return
        self.load_flatpak_catalog(preload=True)

    def _bind_auto_close_preference(self, checkbox, setting_key=None, default=True):
        """Persist the close-after-success choice across every action dialog."""
        key = "progress/auto_close_after_success"
        if not self.settings.contains(key):
            legacy_keys = (
                "snap/auto_close_updates", "snap/auto_close_queued_actions",
                "apt/auto_close_package_actions", "apt/auto_close_system_updates",
                "apt/auto_close_security_install", "apt/auto_close_repository_check",
            )
            legacy_values = [self.settings.value(old_key, type=bool) for old_key in legacy_keys
                             if self.settings.contains(old_key)]
            self.settings.setValue(key, all(legacy_values) if legacy_values else default)
            self.settings.sync()
        checkbox.setChecked(self.settings.value(key, default, type=bool))
        checkbox.toggled.connect(
            lambda checked: (self.settings.setValue(key, bool(checked)), self.settings.sync())
        )
        return checkbox

    def apply_theme(self):
        if self.theme == "light":
            self.setStyleSheet("QMainWindow,QWidget{background:#f3f4f8;color:#252638;font-size:11pt} QLineEdit,QComboBox,QTextEdit,QTableWidget,QTableView{background:#ffffff;color:#252638;border:1px solid #c9cbd8;padding:6px} QPushButton{background:#6746b8;color:white;border:0;border-radius:6px;padding:8px 13px} QPushButton:hover{background:#7959cb} QHeaderView::section{background:#e4e2ee;color:#37334b;padding:7px} QListWidget#packageSidebar{background:#e9e8f0;border:1px solid #c9c6d6;padding:5px} QListWidget#packageSidebar::item{padding:11px 8px;border-radius:5px} QListWidget#packageSidebar::item:selected{background:#6746b8;color:white} QTableWidget::indicator,QTableView::indicator{width:18px;height:18px} QTableWidget::indicator:checked,QTableView::indicator:checked{background:#7652c8;border:2px solid #c9b5ff;border-radius:3px} QTableWidget::indicator:unchecked,QTableView::indicator:unchecked{background:#ffffff;border:2px solid #8d899e;border-radius:3px} QCheckBox::indicator{width:18px;height:18px} QCheckBox::indicator:checked{background:#7652c8;border:2px solid #c9b5ff;border-radius:3px} QCheckBox::indicator:unchecked{background:#ffffff;border:2px solid #8d899e;border-radius:3px}".replace("font-size:11pt", f"font-size:{self.font_size}pt"))
        else:
            self.setStyleSheet("QMainWindow,QWidget{background:#20212a;color:#eeeef5;font-size:11pt} QLineEdit,QComboBox,QTextEdit,QTableWidget,QTableView{background:#292b37;color:#f2f1fa;border:1px solid #48495d;padding:6px} QPushButton{background:#6746b8;color:white;border:0;border-radius:6px;padding:8px 13px} QPushButton:hover{background:#7959cb} QHeaderView::section{background:#343545;color:#ddd9f4;padding:7px} QListWidget#packageSidebar{background:#252633;border:1px solid #414253;padding:5px} QListWidget#packageSidebar::item{padding:11px 8px;border-radius:5px} QListWidget#packageSidebar::item:selected{background:#6746b8;color:white} QTableWidget::indicator,QTableView::indicator{width:18px;height:18px} QTableWidget::indicator:checked,QTableView::indicator:checked{background:#7652c8;border:2px solid #c9b5ff;border-radius:3px} QTableWidget::indicator:unchecked,QTableView::indicator:unchecked{background:#ffffff;border:2px solid #8d899e;border-radius:3px} QCheckBox::indicator{width:18px;height:18px} QCheckBox::indicator:checked{background:#7652c8;border:2px solid #c9b5ff;border-radius:3px} QCheckBox::indicator:unchecked{background:#ffffff;border:2px solid #c9b5ff;border-radius:3px}".replace("font-size:11pt", f"font-size:{self.font_size}pt"))
    def translate_dialog(self, dialog):
        if self.language != "en":
            return
        translations = {
            "Paketverlauf":"Package history", "Installierte, entfernte und aktualisierte Pakete. Der Verlauf ist auf maximal 1 MB begrenzt.":"Installed, removed and upgraded packages. History is limited to 1 MB.",
            "Noch keine Paketänderungen durch LunaPaket protokolliert.":"No package changes have been logged by LunaPaket yet.",
            "Sicherheitsupdates verwalten":"Manage security updates", "Auswahl":"Selection", "Paket":"Package", "Installiert":"Installed", "Verfügbar":"Available", "Status":"Status", "Sicherheitsquelle":"Security origin",
            "Ausgewählte zurückstellen":"Defer selected", "Ausgewählte wieder aktivieren":"Reactivate selected", "Jetzt nach Updates suchen":"Check for updates now", "Ausgewählte installieren":"Install selected", "Verlauf anzeigen":"Show history", "Automatisch nach Sicherheitsupdates suchen":"Automatically check for security updates", "Prüfintervall:":"Check interval:", "Schließen":"Close", "Alle 15 Minuten":"Every 15 minutes", "Alle 30 Minuten":"Every 30 minutes", "Stündlich":"Hourly", "Alle 6 Stunden":"Every 6 hours", "Täglich":"Daily", "Bereit":"Ready", "Zurückgestellt":"Deferred",
            "Paketquellen (Repository-Verwaltung)":"Repositories (repository management)", "APT-Paketquellen aktivieren, bearbeiten und verwalten.":"Enable, edit and manage APT repositories.", "Aktiviert":"Enabled", "Typ:":"Type:", "Adresse:":"Address:", "Distribution:":"Distribution:", "Bereiche:":"Components:", "Ausgewählte Paketquelle bearbeiten":"Edit selected repository", "Hoch":"Up", "Runter":"Down", "Neu":"New", "Löschen":"Delete", "Übernehmen":"Apply", "Abbrechen":"Cancel", "OK":"OK",
            "Einstellungen – Distribution":"Distribution settings", "⚠  Diese Einstellungen betreffen die elementaren Bestandteile Ihres Systems. Überdenken Sie solche Änderungen daher eingehend.":"⚠  These settings affect essential components of your system. Consider such changes carefully.", "Paketaktualisierungsverhalten (vorgegebene Distribution)":"Package upgrade policy (default distribution)", "Anwenden":"Apply", "Immer die höchste Version bevorzugen":"Always prefer the highest version", "Immer die installierte Version bevorzugen":"Always prefer the installed version", "Version bevorzugen von:":"Prefer version from:",
        }
        translations.update({
            "Paketaktionen bestätigen":"Confirm package actions",
            "Prüfe die geplanten Aktionen. Entferne Häkchen, um einzelne Aktionen abzuwählen.":"Review the planned actions. Uncheck items to omit individual actions.",
            "Installieren":"Install", "Neu installieren":"Reinstall", "Entfernen":"Remove",
            "Vollständig entfernen":"Purge", "Version sperren":"Hold version",
            "Versionssperre aufheben":"Unhold version", "APT-Prüfung (Simulation, noch keine Änderungen ausgeführt):":"APT check (simulation; no changes have been made):",
            "Fenster nach erfolgreicher Aktion schließen":"Close window after successful action",
            "Jetzt ausführen":"Run now", "Aufräumen bestätigen":"Confirm cleanup",
            "Diese Pakete hat APT als nicht mehr benötigt erkannt. Sollen sie entfernt werden?":"APT identified these packages as no longer required. Remove them?",
            "Jetzt aufräumen":"Clean up now", "Abbrechen":"Cancel",
            "Aufräumen":"Cleanup", "Der Paketkatalog wird noch geladen.":"The package catalog is still loading.",
            "Es werden keine nicht mehr benötigten Pakete gefunden.":"No packages eligible for autoremove were found.",
            "Aufräumen abgebrochen – keine Pakete entfernt":"Cleanup cancelled – no packages were removed",
            "Paketaktionen":"Package actions", "Vorgemerkte Änderungen":"Queued changes",
            "Es sind keine Änderungen vorgemerkt. Bitte Pakete zuerst über die Kontrollkästchen auswählen.":"No changes are queued. Select packages using the checkboxes first.",
            "Bitte zuerst Pakete auswählen oder vormerken.":"Please select or queue packages first.",
            "Bitte zuerst ein Paket auswählen.":"Please select a package first.",
            "Keine Paketaktionen ausgewählt":"No package actions selected", "Keine APT-Änderungen.":"No APT changes.",
            "Prüfung fehlgeschlagen":"Check failed", "APT-Prüfung fehlgeschlagen":"APT check failed",
            "Änderungen werden im Hintergrund geprüft …":"Checking changes in the background …",
            "Vorgemerkte Änderungen bleiben erhalten":"Queued changes have been kept",
            "Keine Paketdetails verfügbar.":"No package details available.", "Keine Eigenschaften verfügbar.":"No properties available.",
            "Version auswählen":"Select version", "Für dieses Paket wurden keine verfügbaren Versionen gefunden.":"No available versions were found for this package.",
            "Installierte Dateien":"Installed files", "Das Paket ist nicht installiert oder dpkg konnte die Dateiliste nicht lesen.":"The package is not installed or dpkg could not read its file list.",
            "Paketeigenschaften":"Package properties", "Installierte Dateien anzeigen":"Show installed files",
            "Installieren vormerken":"Queue for installation", "Neu installieren vormerken":"Queue for reinstallation",
            "Entfernen vormerken":"Queue for removal", "Vollständig entfernen (Purge) vormerken":"Queue for purge",
            "Version auswählen …":"Select version …", "Versionssperre aufheben vormerken":"Queue unhold",
            "Version sperren vormerken":"Queue hold", "Abhängigkeiten und Konflikte …":"Dependencies and conflicts …",
            "Eigenschaften …":"Properties …", "Installierte Dateien anzeigen …":"Show installed files …",
            "Schriftgröße":"Font size", "Schriftgröße in Punkt:":"Font size in points:",
            "Ungültiges DEB-Paket":"Invalid DEB package", "Paketverlauf anzeigen":"Show package history",
            "Keine Paketänderungen durch LunaPaket protokolliert.":"No package changes have been logged by LunaPaket.",
            "Paketquellen":"Repositories", "Paketquellen verwalten":"Manage repositories",
            "Sicherheitsupdates":"Security updates", "Sicherheitsupdates installieren":"Install security updates",
            "Bitte mindestens ein Update auswählen.":"Please select at least one update.",
            "APT-Vorschau fehlgeschlagen":"APT preview failed", "Abhängigkeiten und Konflikte":"Dependencies and conflicts",
        })
        dialog.setWindowTitle(translations.get(dialog.windowTitle(), dialog.windowTitle()))
        for w in dialog.findChildren(QWidget):
            if isinstance(w, (QPushButton, QLabel, QCheckBox, QRadioButton, QGroupBox)):
                w.setText(translations.get(w.text(), w.text()))
            elif isinstance(w, QComboBox):
                for i in range(w.count()): w.setItemText(i, translations.get(w.itemText(i), w.itemText(i)))
            elif isinstance(w, QTableWidget):
                for i in range(w.columnCount()):
                    h=w.horizontalHeaderItem(i)
                    if h: h.setText(translations.get(h.text(),h.text()))
        for menu in dialog.findChildren(QMenu): menu.setTitle(translations.get(menu.title(),menu.title()))

    def translate_main_window(self):
        translations = {
            "LunaPaket – Paketverwaltung":"LunaPaket – Package Manager",
            "Alle Pakete":"All packages","Installiert":"Installed","Nicht installiert":"Not installed",
            "Aufräumen":"Cleanup","Vorgemerkt":"Queued","Amateurfunk":"Amateur Radio",
            "Internet & Netzwerk":"Internet & Network","Audio & Musik":"Audio & Music",
            "Video & Multimedia":"Video & Multimedia","Grafik & Design":"Graphics & Design",
            "Programmierung":"Programming","System & Verwaltung":"System & Administration",
            "Sicherheit":"Security","Elektronik & Hardware":"Electronics & Hardware",
            "Büro & Bildung":"Office & Education","Spiele":"Games",
            "Wissenschaft & Navigation":"Science & Navigation",
            "Paketquellen verwalten":"Manage repositories",
            "APT-Repositories hinzufügen, bearbeiten, aktivieren oder deaktivieren":"Add, edit, enable or disable APT repositories",
            "Paketlisten aktualisieren":"Refresh package lists","System aktualisieren":"Upgrade system",
            "Sicherheitsupdates verwalten":"Manage security updates","AppImage-Verwaltung":"AppImage Management",
            "Pakete suchen …":"Search packages …",
            "Suchergebnisse":"Search results","Installierte Pakete":"Installed packages","Suchen":"Search",
            "Paket":"Package","Version":"Version","Status":"Status","Beschreibung":"Description",
            "Vormerkung löschen":"Clear queue","Vorgemerkte Änderungen anwenden":"Apply queued changes",
            "Keine vorgemerkten Änderungen":"No queued changes","Alle Pakete vormerken":"Mark all packages","Bereit":"Ready","Datei":"File",
            "DEB-Pakete öffnen …":"Open DEB packages …",
            "Eine oder mehrere lokale Debian-Paketdateien auswählen und installieren":"Select and install one or more local Debian package files",
            "Vorgemerkte Paketinstallationen und -entfernungen ausführen":"Execute queued package installations and removals",
            "Beenden":"Quit","Paketquellen":"Repositories","Paketquellen verwalten …":"Manage repositories …",
            "Paketquellen prüfen / Paketlisten aktualisieren":"Check repositories / refresh package lists",
            "Paketquellen anzeigen":"Show repositories","Einstellungen":"Settings",
            "Distribution …":"Distribution …","Schriftgröße …":"Font size …",
            "Allgemeine Einstellungen …":"General settings …","Hilfe":"Help","Über LunaPaket":"About LunaPaket",
            "Debian-Paketverwaltung":"Debian package manager",
            "Fenstergröße und Fensterposition merken":"Remember window size and position",
            "Heruntergeladene Paketdateien nach erfolgreicher Installation löschen":"Delete downloaded package files after successful installation",
            "Schließen":"Close", "Paketverlauf anzeigen …":"Show package history …",
            "Paketverlauf":"Package history", "Installierte, entfernte und aktualisierte Pakete. Der Verlauf ist auf maximal 1 MB begrenzt.":"Installed, removed and upgraded packages. History is limited to 1 MB.",
            "Noch keine Paketänderungen durch LunaPaket protokolliert.":"No package changes have been logged by LunaPaket yet.",
            "Sicherheitsupdates werden gesucht …":"Searching for security updates …", "System ist auf dem neuesten Stand":"System is up to date",
            "Es sind keine Paketaktualisierungen verfügbar.\n\nDas System ist aktuell.":"No package updates are available.\n\nThe system is up to date.",
            "Schriftgröße":"Font size", "Schriftgröße in Punkt:":"Font size in points:",
            "Schriftgröße auf {size} pt gesetzt":"Font size set to {size} pt",
            "Sicherheitsupdates verwalten":"Manage security updates", "Auswahl":"Selection", "Installiert":"Installed", "Verfügbar":"Available", "Sicherheitsquelle":"Security origin",
            "Ausgewählte zurückstellen":"Defer selected", "Ausgewählte wieder aktivieren":"Reactivate selected", "Jetzt nach Updates suchen":"Check for updates now", "Ausgewählte installieren":"Install selected", "Verlauf anzeigen":"Show history",
            "Automatisch nach Sicherheitsupdates suchen":"Automatically check for security updates", "Prüfintervall:":"Check interval:", "Alle 15 Minuten":"Every 15 minutes", "Alle 30 Minuten":"Every 30 minutes", "Stündlich":"Hourly", "Alle 6 Stunden":"Every 6 hours", "Täglich":"Daily", "Zurückgestellt":"Deferred",
            "Paketquellen (Repository-Verwaltung)":"Repositories (repository management)", "APT-Paketquellen aktivieren, bearbeiten und verwalten.":"Enable, edit and manage APT repositories.",
            "Aktiviert":"Enabled", "Typ:":"Type:", "Adresse:":"Address:", "Distribution:":"Distribution:", "Bereiche:":"Components:",
            "Ausgewählte Paketquelle bearbeiten":"Edit selected repository", "Hoch":"Up", "Runter":"Down", "Neu":"New", "Löschen":"Delete", "Übernehmen":"Apply", "Abbrechen":"Cancel",
            "Einstellungen – Distribution":"Distribution settings", "⚠  Diese Einstellungen betreffen die elementaren Bestandteile Ihres Systems. Überdenken Sie solche Änderungen daher eingehend.":"⚠  These settings affect essential components of your system. Consider such changes carefully.",
            "Paketaktualisierungsverhalten (vorgegebene Distribution)":"Package upgrade policy (default distribution)", "Anwenden":"Apply", "Immer die höchste Version bevorzugen":"Always prefer the highest version", "Immer die installierte Version bevorzugen":"Always prefer the installed version", "Version bevorzugen von:":"Prefer version from:", "Anwenden":"Apply"
        }
        translations.update({
            "Paketquellen verwalten":"Manage repositories", "Paketlisten aktualisieren":"Refresh package lists",
            "System aktualisieren":"Upgrade system", "Sicherheitsupdates verwalten":"Manage security updates",
            "Vormerkung löschen":"Clear queue", "Vorgemerkte Änderungen anwenden":"Apply queued changes",
            "Keine vorgemerkten Änderungen":"No queued changes", "Bereit":"Ready",
            "Datei":"File", "Beenden":"Quit", "Paketquellen":"Repositories", "Einstellungen":"Settings",
            "Hilfe":"Help", "Paket":"Package", "Beschreibung":"Description", "Nicht installiert":"Not installed",
            "Installiert":"Installed", "Alle Pakete":"All packages", "Aufräumen":"Cleanup", "Vorgemerkt":"Queued",
            "Pakete suchen …":"Search packages …", "Suchergebnisse":"Search results", "Installierte Pakete":"Installed packages",
            "Suchen":"Search", "DEB-Pakete öffnen …":"Open DEB packages …",
            "Paketquellen prüfen / Paketlisten aktualisieren":"Check repositories / refresh package lists",
            "Paketquellen anzeigen":"Show repositories", "Distribution …":"Distribution …",
            "Schriftgröße …":"Font size …", "Allgemeine Einstellungen …":"General settings …",
            "Über LunaPaket":"About LunaPaket", "Paketverlauf anzeigen …":"Show package history …",
            "Paketaktion läuft …":"Package operation in progress …", "Änderungen werden im Hintergrund geprüft …":"Checking changes in the background …",
            "Keine entbehrlichen Pakete gefunden":"No removable packages found",
            "Paketkatalog wird geladen …":"Loading package catalog …",
            "Paketkatalog wird noch geladen.":"The package catalog is still loading.",
            "Paketaktion läuft …":"Package operation in progress …",
            "Keine vorgemerkten Änderungen":"No queued changes",
            "Paketliste wird aktualisiert …":"Refreshing package lists …",
            "System wird aktualisiert …":"Upgrading system …",
        })
        mapping = translations if self.language == "en" else {v: k for k, v in translations.items()}

        current_title = self.windowTitle()
        german_prefix = "LunaPaket – Paketverwaltung"
        english_prefix = "LunaPaket – Package Manager"
        if self.language == "en" and current_title.startswith(german_prefix):
            current_title = current_title.replace(german_prefix, english_prefix, 1)
        elif self.language == "de" and current_title.startswith(english_prefix):
            current_title = current_title.replace(english_prefix, german_prefix, 1)
        self.setWindowTitle(current_title)

        # The main package table is a QTableView backed by a custom model;
        # translate its model headers and package status values explicitly.
        if hasattr(self, "table") and hasattr(self.table, "package_model"):
            self.table.package_model.language = self.language
            self.table.package_model.headerDataChanged.emit(Qt.Horizontal, 0, 4)
            if self.table.package_model.rowCount():
                self.table.package_model.dataChanged.emit(
                    self.table.package_model.index(0, 3),
                    self.table.package_model.index(self.table.package_model.rowCount()-1, 3),
                    [Qt.DisplayRole])
        for obj in self.findChildren(QWidget):
            if isinstance(obj, (QPushButton, QLabel, QCheckBox, QRadioButton, QGroupBox)):
                value = obj.text()
                # The main subtitle is rich text, so translate its embedded phrase.
                if obj is getattr(self, "_main_subtitle_label", None):
                    obj.setText(value.replace("Debian-Paketverwaltung", mapping.get("Debian-Paketverwaltung", "Debian-Paketverwaltung"))
                                    .replace("Debian package manager", mapping.get("Debian package manager", "Debian package manager")))
                elif value in mapping:
                    obj.setText(mapping[value])
            if isinstance(obj, QLineEdit):
                value = obj.placeholderText()
                if value in mapping: obj.setPlaceholderText(mapping[value])
            if isinstance(obj, QListWidget):
                for i in range(obj.count()):
                    item = obj.item(i)
                    item.setText(mapping.get(item.text(), item.text()))
            if isinstance(obj, QComboBox):
                for i in range(obj.count()):
                    value = obj.itemText(i)
                    obj.setItemText(i, mapping.get(value, value))
            if isinstance(obj, QTableWidget):
                for i in range(obj.columnCount()):
                    item = obj.horizontalHeaderItem(i)
                    if item: item.setText(mapping.get(item.text(), item.text()))
                for row in range(obj.rowCount()):
                    status_item = obj.item(row, 3)
                    if status_item:
                        status_item.setText(mapping.get(status_item.text(), status_item.text()))
        for action in self.findChildren(QAction):
            action.setText(mapping.get(action.text(), action.text()))
        for menu in self.findChildren(QMenu):
            menu.setTitle(mapping.get(menu.title(), menu.title()))
        # Visibility is based on the active package mode, never on translated button text.
        if hasattr(self, "flatpak_mode"):
            apt_visible = not self.flatpak_mode
            self.repo_btn.setVisible(apt_visible)
            self.upgrade_btn.setVisible(apt_visible)
            self.security_updates_btn.setVisible(apt_visible)
            self.flatpak_update_btn.setVisible(self.flatpak_mode and not getattr(self, "snap_mode", False))
            if hasattr(self, "snap_update_btn"):
                self.snap_update_btn.setVisible(getattr(self, "snap_mode", False))

    def _sync_settings_permissions(self):
        # Settings belong to the logged-in desktop user even when the GUI
        # itself was started with pkexec.
        try:
            self.settings.sync()
            os.chown(self._settings_dir, self._settings_uid, self._settings_gid)
            os.chmod(self._settings_dir, 0o700)
            if os.path.exists(self._settings_file):
                os.chown(self._settings_file, self._settings_uid, self._settings_gid)
                os.chmod(self._settings_file, 0o600)
        except OSError:
            pass

    def set_remember_window(self, enabled):
        self.remember_window_enabled = bool(enabled)
        self.settings.setValue("window/remember", self.remember_window_enabled)
        if self.remember_window_enabled:
            self.settings.setValue("window/geometry", self.saveGeometry())
        if hasattr(self, "work_splitter"):
            self.settings.setValue("layout/vertical_splitter", self.work_splitter.saveState())
        else:
            self.settings.remove("window/geometry")
        self._sync_settings_permissions()

    def distribution_settings(self):
        d = QDialog(self)
        d.setWindowTitle("Einstellungen – Distribution")
        d.resize(760, 390)
        layout = QVBoxLayout(d)
        # Eigenständiger Dialog: nur die Distribution-Einstellungen anzeigen.
        page = QWidget()
        page_layout = QVBoxLayout(page)
        warning = QLabel("⚠  Diese Einstellungen betreffen die elementaren Bestandteile Ihres Systems. Überdenken Sie solche Änderungen daher eingehend.")
        warning.setWordWrap(True); warning.setStyleSheet("font-weight:bold;padding:12px;color:#e4dce9")
        page_layout.addWidget(warning)
        page_layout.addWidget(QLabel("Paketaktualisierungsverhalten (vorgegebene Distribution)"))
        highest = QRadioButton("Immer die höchste Version bevorzugen")
        installed = QRadioButton("Immer die installierte Version bevorzugen")
        selected = QRadioButton("Version bevorzugen von:")
        release = QComboBox(); release.setEditable(True)
        releases = set()
        for path in self._source_files():
            try:
                raw = Path(path).read_text(encoding="utf-8", errors="replace")
                for line in raw.splitlines():
                    if line.strip() and not line.lstrip().startswith('#'):
                        parts=line.split()
                        if len(parts) >= 3 and parts[0] in ("deb", "deb-src"):
                            releases.add(parts[2])
                for match in re.finditer(r"(?im)^Suites?:\s*(.+)$", raw):
                    releases.update(match.group(1).split())
            except OSError: pass
        release.addItems(sorted(releases) or ["stable", "testing", "trixie"])
        saved_mode = self.settings.value("distribution/mode", "highest")
        saved_release = self.settings.value("distribution/release", "stable")
        if release.findText(str(saved_release)) < 0: release.addItem(str(saved_release))
        release.setCurrentText(str(saved_release))
        {"highest": highest, "installed": installed, "release": selected}.get(str(saved_mode), highest).setChecked(True)
        page_layout.addWidget(highest); page_layout.addWidget(installed)
        release_row = QHBoxLayout(); release_row.addWidget(selected); release_row.addWidget(release, 1); page_layout.addLayout(release_row)
        page_layout.addStretch(1); layout.addWidget(page, 1)
        buttons = QDialogButtonBox()
        apply_btn = buttons.addButton("Anwenden", QDialogButtonBox.ApplyRole)
        cancel_btn = buttons.addButton("Abbrechen", QDialogButtonBox.RejectRole)
        ok_btn = buttons.addButton("OK", QDialogButtonBox.AcceptRole)
        layout.addWidget(buttons)
        def save():
            mode = "highest" if highest.isChecked() else "installed" if installed.isChecked() else "release"
            self.settings.setValue("distribution/mode", mode)
            self.settings.setValue("distribution/release", release.currentText().strip() or "stable")
            self._sync_settings_permissions()
        apply_btn.clicked.connect(save)
        cancel_btn.clicked.connect(d.reject)
        ok_btn.clicked.connect(lambda: (save(), d.accept()))
        self.translate_dialog(d)
        d.exec()

    def _appimage_directory(self):
        account = _desktop_user_account()
        path = Path(account.pw_dir) / "Applications"
        path.mkdir(parents=True, exist_ok=True)
        if os.geteuid() == 0 and account.pw_uid != 0:
            os.chown(path, account.pw_uid, account.pw_gid)
        return path

    def _appimage_desktop_directory(self):
        account = _desktop_user_account()
        path = Path(account.pw_dir) / ".local" / "share" / "applications"
        path.mkdir(parents=True, exist_ok=True)
        if os.geteuid() == 0 and account.pw_uid != 0:
            # Repair ownership only on the directory LunaPaket writes to.
            os.chown(path, account.pw_uid, account.pw_gid)
        return path

    def _appimage_entries(self, extra_roots=None):
        """Discover AppImages in the single configured installation folder."""
        folder = self.settings.value("appimage/import_folder", str(self._appimage_directory()), type=str)
        return _discover_user_appimages([folder])

    def manage_appimages(self):
        en = self.language == "en"
        dlg = QDialog(self)
        dlg.setWindowTitle("AppImage Management" if en else "AppImage-Verwaltung")
        dlg.resize(960, 650)
        dlg.setMinimumSize(820, 560)
        layout = QVBoxLayout(dlg)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        heading = QLabel("Installed AppImages" if en else "Installierte AppImages")
        heading.setStyleSheet("font-size: 16px; font-weight: 600;")
        layout.addWidget(heading)
        intro = QLabel(("Manage AppImages independently. Add files by copying or moving them to a folder you choose; existing files and desktop launchers are detected." if en else "AppImages unabhängig verwalten. Dateien wahlweise kopieren oder verschieben und den Zielordner selbst auswählen; vorhandene Dateien und Anwendungsstarter werden erkannt."))
        intro.setWordWrap(True)
        layout.addWidget(intro)

        # One canonical folder: it is the visible installation location and the
        # only folder scanned for managed AppImages.
        import_row = QHBoxLayout()
        import_folder_label = QLabel("AppImage-Installationsordner:" if not en else "AppImage installation folder:")
        saved_import_folder = self.settings.value("appimage/import_folder", str(self._appimage_directory()), type=str)
        import_folder_value = QLabel(saved_import_folder)
        import_folder_value.setTextInteractionFlags(Qt.TextSelectableByMouse)
        import_folder_value.setStyleSheet("color: palette(text); font-weight: 600;")
        import_folder_btn = QPushButton("Importordner wählen …" if not en else "Choose import folder …")
        import_default_btn = QPushButton("Standard" if not en else "Default")
        import_row.addWidget(import_folder_label)
        import_row.addWidget(import_folder_value, 1)
        import_row.addWidget(import_folder_btn)
        import_row.addWidget(import_default_btn)
        layout.addLayout(import_row)

        listing = QListWidget()
        listing.setIconSize(QSize(42, 42))
        listing.setSpacing(4)
        listing.setUniformItemSizes(False)
        listing.setStyleSheet("QListWidget::item { padding: 7px 8px; min-height: 48px; } QListWidget::item:selected { border-radius: 5px; }")
        layout.addWidget(listing, 1)
        path_label = QLabel("" if en else "")
        path_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        path_label.setStyleSheet("color: palette(mid); font-size: 11px;")
        layout.addWidget(path_label)
        status = QLabel("")
        layout.addWidget(status)

        buttons = QHBoxLayout()
        buttons.setSpacing(7)
        add_btn = QPushButton("Add AppImage …" if en else "AppImage hinzufügen …")
        launch_btn = QPushButton("Launch" if en else "Starten")
        update_btn = QPushButton("Update …" if en else "Aktualisieren …")
        remove_btn = QPushButton("Remove" if en else "Entfernen")
        close_btn = QPushButton("Close" if en else "Schließen")
        for button in (add_btn, launch_btn, update_btn, remove_btn):
            button.setMinimumHeight(34)
            buttons.addWidget(button)
        buttons.addStretch(1)
        close_btn.setMinimumHeight(34)
        buttons.addWidget(close_btn)
        layout.addLayout(buttons)

        entries = []
        # Retire the old independent scan-folder setting; the installation folder
        # is now the single source of truth.
        self.settings.remove("appimage/scan_folder")
        icon_cache = _desktop_user_home() / ".local/share/lunapaket/appimage-icons"
        # Persist AppImage metadata between dialog openings. Without this cache,
        # every refresh re-extracts every AppImage just to rediscover its icon.
        metadata_cache_file = _desktop_user_home() / ".cache/lunapaket/appimage-metadata-v2.json"
        metadata_cache = {}
        try:
            loaded = json.loads(metadata_cache_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                metadata_cache = loaded
        except (OSError, ValueError, TypeError):
            pass

        def save_appimage_metadata_cache():
            try:
                metadata_cache_file.parent.mkdir(parents=True, exist_ok=True)
                temp_file = metadata_cache_file.with_suffix(".tmp")
                temp_file.write_text(json.dumps(metadata_cache, ensure_ascii=False), encoding="utf-8")
                os.replace(temp_file, metadata_cache_file)
                if os.geteuid() == 0:
                    account = _desktop_user_account()
                    os.chown(metadata_cache_file, account.pw_uid, account.pw_gid)
            except OSError:
                pass

        def desktop_metadata(path):
            """Extract the AppImage's real icon into the per-user cache (worker thread only)."""
            home = _desktop_user_home()
            icon_cache.mkdir(parents=True, exist_ok=True)
            if os.geteuid() == 0:
                try:
                    account = _desktop_user_account()
                    os.chown(icon_cache, account.pw_uid, account.pw_gid)
                except OSError:
                    pass
            try:
                stat = path.stat()
                cache_key = hashlib.sha256((str(path.resolve()) + str(stat.st_mtime_ns) + str(stat.st_size)).encode()).hexdigest()[:24]
            except OSError:
                cache_key = hashlib.sha256(str(path).encode()).hexdigest()[:24]
            cached_record = metadata_cache.get(cache_key)
            if isinstance(cached_record, dict):
                cached_icon = cached_record.get("icon", "")
                if not cached_icon or Path(cached_icon).is_file():
                    return (cached_record.get("name", ""), cached_icon,
                            cached_record.get("categories", ""), cached_record.get("hint", ""))

            def remember_metadata(name, icon, categories, hint):
                metadata_cache[cache_key] = {"path": str(path), "name": name or "", "icon": icon or "",
                                             "categories": categories or "", "hint": hint or ""}
                return name, icon, categories, hint

            def parse_desktop(desktop_file):
                values = {}
                in_entry = False
                try:
                    for line in desktop_file.read_text(encoding="utf-8", errors="replace").splitlines():
                        line = line.strip()
                        if line == "[Desktop Entry]":
                            in_entry = True
                            continue
                        if line.startswith("[") and line.endswith("]"):
                            in_entry = False
                        if in_entry and "=" in line:
                            key, value = line.split("=", 1)
                            values[key] = value
                except OSError:
                    pass
                return values

            def icon_candidates(root, icon_value):
                if not root.is_dir() or not icon_value:
                    return []
                wanted = Path(icon_value).name
                stems = {wanted.casefold()}
                if Path(wanted).suffix:
                    stems.add(Path(wanted).stem.casefold())
                candidates = []
                try:
                    for base, _dirs, files in os.walk(root):
                        for filename in files:
                            lower = filename.casefold()
                            stem = Path(filename).stem.casefold()
                            if lower in stems or (not Path(wanted).suffix and stem in stems):
                                candidate = Path(base) / filename
                                if candidate.suffix.casefold() in {".png", ".svg", ".xpm", ".ico"}:
                                    candidates.append(candidate)
                except OSError:
                    pass
                # Prefer scalable/high-resolution artwork over tiny theme variants.
                candidates.sort(key=lambda item: (0 if "scalable" in item.parts else 1,
                                                   -sum(int(x) for x in re.findall(r"\d+", str(item.parent))[-2:]) if re.findall(r"\d+", str(item.parent)) else 0,
                                                   item.suffix.casefold() != ".svg", str(item)))
                return candidates

            def cache_icon(source):
                try:
                    source = source.resolve(strict=True)
                    if not source.is_file():
                        return None
                    ext = source.suffix.lower()
                    if ext not in {".png", ".svg", ".xpm", ".ico"}:
                        return None
                    target = icon_cache / (cache_key + ext)
                    shutil.copy2(source, target)
                    if os.geteuid() == 0:
                        account = _desktop_user_account()
                        os.chown(target, account.pw_uid, account.pw_gid)
                    return str(target)
                except (OSError, RuntimeError):
                    return None

            # Desktop launchers often already contain the exact icon path/name.
            desktop_roots = [home / ".local/share/applications", Path("/usr/share/applications"),
                             Path("/usr/local/share/applications")]
            desktop_name = ""
            desktop_categories = ""
            desktop_hint = ""
            desktop_icon = ""
            for desktop_root in desktop_roots:
                if not desktop_root.is_dir():
                    continue
                try:
                    desktop_files = list(desktop_root.glob("*.desktop"))
                except OSError:
                    continue
                for desktop in desktop_files:
                    values = parse_desktop(desktop)
                    command = values.get("Exec", "")
                    try:
                        parts = shlex.split(command, posix=True)
                    except ValueError:
                        parts = command.split()
                    executable = next((token for token in parts if token and not token.startswith("%")), "")
                    if executable:
                        candidate = Path(executable).expanduser()
                        if not candidate.is_absolute():
                            candidate = desktop.parent / candidate
                        try:
                            matches = candidate.resolve() == path.resolve()
                        except OSError:
                            matches = False
                        if matches:
                            desktop_name = values.get("Name", "")
                            desktop_hint = " ".join(values.get(key, "") for key in ("GenericName", "Comment", "Keywords"))
                            if values.get("X-LunaPaket-Managed", "").lower() == "true":
                                desktop_categories = values.get("X-LunaPaket-AppImageCategories", "")
                                # Earlier LunaPaket versions wrote Utility for every
                                # AppImage. It is only a fallback, not source metadata.
                                stored = [item.strip() for item in desktop_categories.split(";") if item.strip()]
                                if stored == ["Utility"]:
                                    desktop_categories = ""
                            else:
                                desktop_categories = values.get("Categories", "")
                            icon_value = values.get("Icon", "")
                            direct = Path(icon_value).expanduser() if icon_value else None
                            if direct and direct.is_file():
                                desktop_icon = str(direct)
                            if not desktop_icon:
                                for candidate_icon in icon_candidates(Path("/usr/share/icons"), icon_value) + icon_candidates(Path("/usr/share/pixmaps"), icon_value):
                                    if candidate_icon.is_file():
                                        desktop_icon = str(candidate_icon)
                                        break

            # Reuse an icon already extracted for this AppImage after reading any
            # matching desktop entry, so its categories are retained as well.
            for ext in (".png", ".svg", ".xpm", ".ico"):
                cached = icon_cache / (cache_key + ext)
                cached_categories = [item.strip() for item in desktop_categories.split(";") if item.strip()]
                # Only skip AppImage extraction when the cached launcher has a
                # real primary menu category. Utility and malformed metadata
                # must be checked against the AppImage itself.
                known_primary_categories = {
                    "AudioVideo", "Development", "Education", "Game", "Graphics",
                    "Network", "Office", "Science", "Settings", "System",
                }
                if cached.is_file() and cached.stat().st_size and any(
                    item in known_primary_categories for item in cached_categories
                ):
                    return remember_metadata(desktop_name, str(cached), desktop_categories, desktop_hint)

            # Extract through the AppImage runtime; if available, unsquashfs is a fallback.
            try:
                with tempfile.TemporaryDirectory(prefix="lunapaket-appicon-") as temp_root:
                    work = Path(temp_root)
                    # pkexec runs the GUI as root, but extraction is intentionally
                    # dropped to the desktop user. Give that user access to the
                    # temporary directory or extraction fails with EACCES.
                    if os.geteuid() == 0:
                        account = _desktop_user_account()
                        os.chown(work, account.pw_uid, account.pw_gid)
                        os.chmod(work, 0o700)
                    root = work / "squashfs-root"
                    extracted = False
                    unsquashfs = shutil.which("unsquashfs")
                    if unsquashfs:
                        command, env = _desktop_user_command([unsquashfs, "-no-progress", "-d", str(root), str(path)])
                        result = subprocess.run(command, cwd=str(work), env=env, stdout=subprocess.DEVNULL,
                                                 stderr=subprocess.DEVNULL, timeout=120, check=False)
                        extracted = result.returncode == 0 and root.is_dir()
                    if not extracted:
                        command, env = _desktop_user_command([str(path), "--appimage-extract"])
                        result = subprocess.run(command, cwd=str(work), env=env, stdout=subprocess.DEVNULL,
                                                 stderr=subprocess.DEVNULL, timeout=120, check=False)
                        extracted = result.returncode == 0 and root.is_dir()
                    if extracted:
                        embedded_desktops = []
                        try:
                            embedded_desktops = list(root.rglob("*.desktop"))
                        except OSError:
                            pass
                        embedded_name = desktop_name
                        embedded_categories = desktop_categories
                        embedded_hint = desktop_hint
                        icon_values = []
                        for desktop in embedded_desktops:
                            values = parse_desktop(desktop)
                            if not embedded_name:
                                embedded_name = values.get("Name", "")
                            if not embedded_categories:
                                embedded_categories = values.get("Categories", "")
                            if not embedded_hint:
                                embedded_hint = " ".join(values.get(key, "") for key in ("GenericName", "Comment", "Keywords"))
                            value = values.get("Icon", "")
                            if value and value not in icon_values:
                                icon_values.append(value)

                        # .DirIcon is commonly a symlink to usr/share/icons/...; resolve it.
                        dir_icon = root / ".DirIcon"
                        if dir_icon.exists() or dir_icon.is_symlink():
                            # Treat absolute-looking AppDir symlink targets as paths
                            # inside the extracted image, not on the host filesystem.
                            try:
                                target_text = os.readlink(dir_icon) if dir_icon.is_symlink() else ""
                                if target_text.startswith("/"):
                                    dir_icon = root / target_text.lstrip("/")
                            except OSError:
                                pass
                            cached = cache_icon(dir_icon)
                            if cached:
                                return remember_metadata(embedded_name, cached, embedded_categories, embedded_hint)
                        icon_roots = [root / "usr/share/icons", root / "usr/share/pixmaps",
                                      root / "usr/share/pixmaps/hicolor", root]
                        for icon_value in icon_values:
                            direct = Path(icon_value)
                            if not direct.is_absolute():
                                direct = root / icon_value
                            if direct.is_file():
                                cached = cache_icon(direct)
                                if cached:
                                    return remember_metadata(embedded_name, cached, embedded_categories, embedded_hint)
                            for icon_root in icon_roots:
                                for candidate_icon in icon_candidates(icon_root, icon_value):
                                    cached = cache_icon(candidate_icon)
                                    if cached:
                                        return remember_metadata(embedded_name, cached, embedded_categories, embedded_hint)
            except Exception:
                pass
            return remember_metadata(desktop_name, desktop_icon, desktop_categories, desktop_hint)

        class AppImageScanWorker(QThread):
            completed = Signal(object)
            failed = Signal(str)

            def __init__(self, extra_roots):
                super().__init__(dlg)
                self.extra_roots = extra_roots

            def run(self):
                try:
                    paths = self_outer._appimage_entries(self.extra_roots)
                    result = []
                    for app_path in paths:
                        name, app_icon, app_categories, category_hint = desktop_metadata(app_path)
                        result.append((str(app_path), name, app_icon, app_categories, category_hint))
                    save_appimage_metadata_cache()
                    self.completed.emit(result)
                except Exception as exc:
                    self.failed.emit(str(exc))

        self_outer = self

        def apply_scan(records):
            nonlocal entries
            entries = [Path(record[0]) for record in records]
            launcher_errors = []
            listing.clear()
            for path_text, display_name, icon_path, categories, category_hint in records:
                app_path = Path(path_text)
                if not display_name:
                    display_name = app_path.stem.replace("_", " ").replace("-", " ")
                icon = QIcon(icon_path) if icon_path else QIcon()
                if icon.isNull():
                    icon = self.style().standardIcon(QStyle.SP_DesktopIcon)
                item = QListWidgetItem(icon, display_name)
                item.setToolTip(str(app_path))
                item.setData(Qt.UserRole, str(app_path))
                item.setSizeHint(QSize(0, 58))
                listing.addItem(item)
                try:
                    register(app_path, icon_path, display_name, categories, category_hint)
                except Exception as exc:
                    # Keep the app visible in LunaPaket even if launcher creation fails.
                    launcher_errors.append(f"{app_path.name}: {exc}")
            status.setText(("No AppImages found." if en else "Keine AppImages gefunden.") if not entries else (f"{len(entries)} AppImage(s) found." if en else f"{len(entries)} AppImage(s) gefunden."))
            if launcher_errors:
                status.setText(status.text() + (" · Launcher errors: " if en else " · Starterfehler: ") + " | ".join(launcher_errors[:3]))
            update_btn.setEnabled(bool(entries))
            launch_btn.setEnabled(bool(entries))
            remove_btn.setEnabled(bool(entries))
            wanted_path = getattr(dlg, "_appimage_scan_select_path", None)
            if wanted_path:
                wanted = str(Path(wanted_path).resolve())
                for i in range(listing.count()):
                    if str(Path(listing.item(i).data(Qt.UserRole)).resolve()) == wanted:
                        listing.setCurrentRow(i)
                        break
                dlg._appimage_scan_select_path = None

        def scan_finished(records):
            apply_scan(records)
            add_btn.setEnabled(True)
            status.setText(status.text() + (" · Scan abgeschlossen" if not en else " · Scan complete"))

        def scan_failed(message):
            status.setText(("Scan failed: " if en else "Suche fehlgeschlagen: ") + message)
            add_btn.setEnabled(True)

        def refresh(select_path=None):
            if select_path:
                dlg._appimage_scan_select_path = str(select_path)
            worker = getattr(dlg, "_appimage_scan_worker", None)
            if worker is not None and worker.isRunning():
                return
            install_folder = Path(import_folder_value.text()).expanduser()
            try:
                install_folder.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                status.setText(("Installation folder unavailable: " if en else "Installationsordner nicht verfügbar: ") + str(exc))
                return
            status.setText(("Loading AppImages and original icons in the installation folder …" if en else "AppImages und Originalsymbole im Installationsordner werden geladen …"))
            add_btn.setEnabled(False)
            worker = AppImageScanWorker([str(install_folder)])
            dlg._appimage_scan_worker = worker
            worker.completed.connect(scan_finished)
            worker.failed.connect(scan_failed)
            worker.finished.connect(lambda: setattr(dlg, "_appimage_scan_worker", None))
            worker.start()

        def configure_folder_dialog(chooser, title):
            chooser.setWindowTitle(title)
            chooser.setFileMode(QFileDialog.Directory)
            chooser.setOption(QFileDialog.ShowDirsOnly, True)
            chooser.setOption(QFileDialog.DontUseNativeDialog, True)
            chooser.setLabelText(QFileDialog.Accept, "Auswählen" if not en else "Choose")
            chooser.setLabelText(QFileDialog.Reject, "Abbrechen" if not en else "Cancel")
            chooser.setLabelText(QFileDialog.LookIn, "Suchen in:" if not en else "Look in:")
            chooser.setLabelText(QFileDialog.FileName, "Ordner:" if not en else "Folder:")
            chooser.setLabelText(QFileDialog.FileType, "Dateityp:" if not en else "File type:")

        def choose_import_folder():
            chooser = QFileDialog(dlg)
            configure_folder_dialog(chooser, "Importordner auswählen" if not en else "Choose import folder")
            current = import_folder_value.text()
            chooser.setDirectory(current if Path(current).is_dir() else str(_desktop_user_home()))
            if chooser.exec() == QDialog.Accepted and chooser.selectedFiles():
                selected_folder = chooser.selectedFiles()[0]
                import_folder_value.setText(selected_folder)
                self.settings.setValue("appimage/import_folder", selected_folder)
                self._sync_settings_permissions()
                refresh()

        def reset_import_folder():
            default_folder = str(self._appimage_directory())
            import_folder_value.setText(default_folder)
            self.settings.setValue("appimage/import_folder", default_folder)
            self._sync_settings_permissions()
            refresh()

        def selected():
            item = listing.currentItem()
            return Path(item.data(Qt.UserRole)) if item else None

        def register(path, icon_path="", display_name="", categories="", category_hint=""):
            """Create a LunaPaket-owned launcher without touching other desktop entries."""
            path = Path(path).expanduser().resolve()
            if not path.is_file():
                raise FileNotFoundError(str(path))
            if not os.access(path, os.X_OK):
                # AppImages need the executable bit; prepare the user's file as the old launcher did.
                path.chmod(path.stat().st_mode | 0o111)
            if not os.access(path, os.X_OK):
                raise PermissionError(("AppImage is not executable: " if en else "AppImage ist nicht ausführbar: ") + str(path))

            safe = re.sub(r"[^A-Za-z0-9._-]+", "-", path.stem).strip("-.") or "appimage"
            identity = hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:12]
            desktop = self._appimage_desktop_directory() / f"lunapaket-appimage-{safe}-{identity}.desktop"
            # Never replace a file that is not demonstrably owned by LunaPaket.
            if desktop.exists():
                try:
                    existing = desktop.read_text(encoding="utf-8", errors="replace")
                except OSError as exc:
                    raise RuntimeError(str(exc))
                if "X-LunaPaket-Managed=true" not in existing:
                    raise FileExistsError(("A foreign desktop entry already uses the launcher name: " if en else "Ein fremder Starter verwendet bereits diesen Dateinamen: ") + str(desktop))

            def desktop_value(value):
                return str(value).replace("\\", "\\\\").replace("\n", " ").replace("\r", " ")

            def exec_quote(value):
                # Desktop Entry Exec quoting (not shell quoting).
                value = str(value).replace("%", "%%")
                for old, replacement in (("\\", "\\\\"), ('"', '\\"'), ("`", "\\`"), ("$", "\\$")):
                    value = value.replace(old, replacement)
                return '"' + value + '"'

            account = _desktop_user_account()
            name = display_name.strip() if display_name else path.stem.replace("_", " ").replace("-", " ")
            lines = ["[Desktop Entry]", "Version=1.0", "Type=Application",
                     "Name=" + desktop_value(name),
                     "Exec=" + exec_quote(path) + " %U",
                     "Path=" + desktop_value(account.pw_dir),
                     "TryExec=" + desktop_value(path),
                     "Terminal=false", "StartupNotify=true", "DBusActivatable=false",
                     "X-LunaPaket-Managed=true",
                     "X-LunaPaket-AppImagePath=" + desktop_value(path)]
            # AppImage metadata is not always valid when category tokens are malformed
            # Categories=G;;Qt;). Keep only registered menu categories and
            # infer a main category from the app's descriptive name when needed.
            main_categories = {
                "AudioVideo", "Development", "Education", "Game", "Graphics",
                "Network", "Office", "Science", "Settings", "System", "Utility",
            }
            additional_categories = {
                "Accessibility", "ActionGame", "AdventureGame", "Amusement",
                "ArcadeGame", "Archiving", "Art", "BoardGame", "Building",
                "Calculator", "Calendar", "CardGame", "Chart", "Chat",
                "Compression", "ContactManagement", "Database", "Debugger",
                "Dictionary", "Email", "Emulator", "Engineering", "FileManager",
                "FileTools", "Finance", "FlowChart", "GUIDesigner", "HamRadio",
                "InstantMessaging", "IRCClient", "KidsGame", "LogicGame", "Maps",
                "Monitor", "Music", "News", "P2P", "Photography",
                "Presentation", "ProjectManagement", "RasterGraphics",
                "RevisionControl", "RolePlaying", "Scanning", "Science",
                "Security", "Shooter", "Simulation", "SportsGame", "Spreadsheet",
                "StrategyGame", "System", "Telephony", "TerminalEmulator",
                "TextEditor", "Translation", "TV", "Video", "VideoConference",
                "WebBrowser", "WordProcessor",
            }
            valid_categories = []
            for value in categories.split(";"):
                value = value.strip()
                if value in main_categories or value in additional_categories:
                    if value not in valid_categories:
                        valid_categories.append(value)
            description = (name + " " + path.stem + " " + categories + " " + category_hint).casefold()
            inferred = ""
            # System tools must be tested before graphics: "imager" contains
            # the substring "image", but is not an image editor.
            if re.search(r"appimageupdate|\bimager\b|system monitor|task manager|package manager|software center|\bflash(?:ing)?\b|os image|updater|update manager", description):
                inferred = "System"
            elif re.search(r"\bemulator\b|retroarch|pcsx2|dolphin|yuzu|\bgame\b|gaming|playstation|nintendo|xbox", description):
                inferred = "Game"
            elif re.search(r"video|audio|music|media|player|vlc|kodi|spotify|stream|\baudacity\b|podcast", description):
                inferred = "AudioVideo"
            elif re.search(r"browser|web browser|firefox|chromium|\bmeshsense\b|meshtastic|mesh network", description):
                inferred = "Network"
            elif re.search(r"\bphoto\b|\bimage\b|graphics|drawing|paint|gimp|inkscape|\bslicer\b|3d print|\bcad\b|prusaslicer", description):
                inferred = "Graphics"
            elif re.search(r"office|spreadsheet|writer|word processor|document", description):
                inferred = "Office"
            elif re.search(r"develop|program|code editor|ide|debugger", description):
                inferred = "Development"
            elif re.search(r"education|learning|training|course", description):
                inferred = "Education"
            elif re.search(r"science|chemistry|physics|astronomy", description):
                inferred = "Science"
            elif re.search(r"settings|configuration|preferences", description):
                inferred = "Settings"
            has_specific_main_category = any(
                value in main_categories and value != "Utility" for value in valid_categories
            )
            if inferred and not has_specific_main_category:
                valid_categories = [value for value in valid_categories if value != "Utility"]
                valid_categories.insert(0, inferred)
            elif not any(value in main_categories for value in valid_categories) and inferred:
                valid_categories.insert(0, inferred)
            normalized_categories = ";".join(valid_categories) + (";" if valid_categories else "")
            lines.insert(11, "X-LunaPaket-AppImageCategories=" + desktop_value(normalized_categories))
            if valid_categories:
                lines.insert(9, "Categories=" + normalized_categories)
            if icon_path and Path(icon_path).is_file():
                lines.insert(5, "Icon=" + desktop_value(icon_path))
            content = "\n".join(lines) + "\n"
            desktop.write_text(content, encoding="utf-8")
            desktop.chmod(0o644)
            if os.geteuid() == 0 and account.pw_uid != 0:
                os.chown(desktop, account.pw_uid, account.pw_gid)

            validator = shutil.which("desktop-file-validate")
            if validator:
                command, env = _desktop_user_command([validator, str(desktop)])
                result = subprocess.run(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        text=True, timeout=15, check=False)
                if result.returncode != 0:
                    desktop.unlink(missing_ok=True)
                    raise RuntimeError((result.stderr or result.stdout or "Desktop launcher validation failed").strip())
            updater = shutil.which("update-desktop-database")
            if updater:
                command, env = _desktop_user_command([updater, str(desktop.parent)])
                subprocess.run(command, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=15, check=False)
            return desktop

        def choose_import_options(source):
            options = QDialog(dlg)
            options.setWindowTitle("Import options" if en else "Importoptionen")
            options.setMinimumWidth(520)
            form = QVBoxLayout(options)
            form.addWidget(QLabel(("Choose where to store the AppImage and whether the original file should be moved or copied." if en else "Wähle den Speicherort und ob die Originaldatei verschoben oder kopiert werden soll.")))
            folder_row = QHBoxLayout()
            folder_edit = QLineEdit(import_folder_value.text())
            browse = QPushButton("Browse …" if en else "Ordner wählen …")
            folder_row.addWidget(folder_edit, 1)
            folder_row.addWidget(browse)
            form.addWidget(QLabel("Destination folder:" if en else "Zielordner:"))
            form.addLayout(folder_row)
            copy_radio = QRadioButton("Copy original (keep source file)" if en else "Original kopieren (Quelldatei behalten)")
            move_radio = QRadioButton("Move original (remove it from source folder)" if en else "Original verschieben (Quelldatei am Ursprungsort entfernen)")
            copy_radio.setChecked(True)
            form.addWidget(copy_radio)
            form.addWidget(move_radio)
            box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
            box.button(QDialogButtonBox.Ok).setText("Import" if en else "Importieren")
            box.button(QDialogButtonBox.Cancel).setText("Cancel" if en else "Abbrechen")
            form.addWidget(box)
            def browse_folder():
                chooser = QFileDialog(options)
                configure_folder_dialog(chooser, "Choose destination folder" if en else "Zielordner auswählen")
                chooser.setDirectory(folder_edit.text())
                if chooser.exec() == QDialog.Accepted and chooser.selectedFiles():
                    folder_edit.setText(chooser.selectedFiles()[0])
            browse.clicked.connect(browse_folder)
            box.accepted.connect(options.accept)
            box.rejected.connect(options.reject)
            if options.exec() != QDialog.Accepted:
                return None
            destination = Path(folder_edit.text()).expanduser()
            if not destination.is_absolute():
                QMessageBox.warning(options, "Invalid folder" if en else "Ungültiger Ordner", "Please choose an absolute folder path." if en else "Bitte einen absoluten Ordnerpfad auswählen.")
                return None
            self.settings.setValue("appimage/import_folder", str(destination))
            self._sync_settings_permissions()
            import_folder_value.setText(str(destination))
            return destination, move_radio.isChecked()

        def add():
            file_dialog = QFileDialog(dlg)
            file_dialog.setWindowTitle("Select AppImages" if en else "AppImages auswählen")
            file_dialog.setDirectory(str(_desktop_user_home()))
            file_dialog.setFileMode(QFileDialog.ExistingFiles)
            file_dialog.setNameFilter("AppImage (*.AppImage *.appimage);;All files (*)" if en else "AppImage (*.AppImage *.appimage);;Alle Dateien (*)")
            file_dialog.setOption(QFileDialog.DontUseNativeDialog, True)
            file_dialog.setLabelText(QFileDialog.Accept, "Öffnen" if not en else "Open")
            file_dialog.setLabelText(QFileDialog.Reject, "Abbrechen" if not en else "Cancel")
            file_dialog.setLabelText(QFileDialog.LookIn, "Suchen in:" if not en else "Look in:")
            file_dialog.setLabelText(QFileDialog.FileName, "Dateiname:" if not en else "File name:")
            file_dialog.setLabelText(QFileDialog.FileType, "Dateityp:" if not en else "File type:")
            button_box = file_dialog.findChild(QDialogButtonBox)
            if button_box is not None:
                for button in button_box.buttons():
                    role = button_box.buttonRole(button)
                    if role == QDialogButtonBox.AcceptRole:
                        button.setText("Open" if en else "Öffnen")
                    elif role == QDialogButtonBox.RejectRole:
                        button.setText("Cancel" if en else "Abbrechen")
            if file_dialog.exec() != QDialog.Accepted:
                return
            selected_files = [Path(value) for value in file_dialog.selectedFiles()]
            imported = None
            for src in selected_files:
                if not src.is_file():
                    continue
                choice = choose_import_options(src)
                if choice is None:
                    continue
                destination_dir, move_original = choice
                try:
                    destination_dir.mkdir(parents=True, exist_ok=True)
                    account = _desktop_user_account()
                    if os.geteuid() == 0 and account.pw_uid != 0:
                        os.chown(destination_dir, account.pw_uid, account.pw_gid)
                    target = destination_dir / src.name
                    if src.resolve() == target.resolve():
                        target = src
                    elif target.exists():
                        confirm = QMessageBox(dlg)
                        confirm.setIcon(QMessageBox.Warning)
                        confirm.setWindowTitle("Replace file?" if en else "Datei ersetzen?")
                        confirm.setText(f"{target.name} already exists. Replace it?" if en else f"{target.name} existiert bereits. Ersetzen?")
                        yes_button = confirm.addButton("Yes" if en else "Ja", QMessageBox.YesRole)
                        confirm.addButton("No" if en else "Nein", QMessageBox.NoRole)
                        confirm.exec()
                        if confirm.clickedButton() is not yes_button:
                            continue
                    if src.resolve() != target.resolve():
                        if move_original:
                            shutil.move(str(src), str(target))
                        else:
                            shutil.copy2(src, target)
                    target.chmod(target.stat().st_mode | 0o111)
                    if os.geteuid() == 0 and account.pw_uid != 0:
                        os.chown(target, account.pw_uid, account.pw_gid)
                    register(target)
                    imported = target
                except Exception as exc:
                    detail = ("The import could not be completed: " if en else "Der Import konnte nicht abgeschlossen werden: ") + str(exc)
                    QMessageBox.critical(dlg, "Import failed" if en else "Import fehlgeschlagen", detail)
            refresh(imported)

        def launch():
            path = selected()
            if not path:
                return
            try:
                path = path.expanduser().resolve()
                if not path.is_file():
                    raise FileNotFoundError(str(path))
                if not os.access(path, os.X_OK):
                    path.chmod(path.stat().st_mode | 0o111)

                # Prefer the exact desktop entry already used by the user's
                # application menu. This preserves AppImage-specific arguments,
                # environment variables, working directory and integration.
                account = _desktop_user_account()
                data_home = Path(account.pw_dir) / ".local/share"
                desktop_dirs = [data_home / "applications", Path("/usr/local/share/applications"),
                                Path("/usr/share/applications")]
                matches = []
                target = str(path)
                for directory in desktop_dirs:
                    if not directory.is_dir():
                        continue
                    try:
                        candidates = sorted(directory.glob("*.desktop"))
                    except OSError:
                        continue
                    for desktop_file in candidates:
                        # Include LunaPaket-managed launchers too: they are valid
                        # existing menu entries and must be reused on subsequent
                        # Start clicks instead of prompting to create another one.
                        try:
                            content = desktop_file.read_text(encoding="utf-8", errors="replace")
                        except OSError:
                            continue
                        if not any(line.startswith("Exec=") and target in line for line in content.splitlines()):
                            continue
                        if "X-LunaPaket-Managed=true" in content and not any(line.startswith("Path=") for line in content.splitlines()):
                            updated = content.rstrip("\n") + "\nPath=" + str(account.pw_dir) + "\n"
                            desktop_file.write_text(updated, encoding="utf-8")
                            if os.geteuid() == 0 and account.pw_uid != 0:
                                os.chown(desktop_file, account.pw_uid, account.pw_gid)
                        matches.append(desktop_file)

                if matches:
                    # Do not delegate to gtk-launch: LunaPaket itself may be
                    # running as root, and the desktop launcher can then be
                    # resolved/executed through a second session mechanism.
                    # Execute the matching user's Desktop Entry directly after
                    # dropping privileges with setpriv.
                    matches.sort(key=lambda item: (0 if item.parent == desktop_dirs[0] else 1,
                                                   -len(item.name), item.name))
                    desktop_file = matches[0]
                    desktop_values = {}
                    in_entry = False
                    for raw_line in desktop_file.read_text(encoding="utf-8", errors="replace").splitlines():
                        line = raw_line.strip()
                        if line.startswith("[") and line.endswith("]"):
                            in_entry = (line == "[Desktop Entry]")
                            continue
                        if in_entry and "=" in line and not line.startswith("#"):
                            key, value = line.split("=", 1)
                            desktop_values[key] = value
                    exec_line = desktop_values.get("Exec", "").strip()
                    if not exec_line:
                        raise RuntimeError(f"Der Starter {desktop_file.name} enthält keinen Exec-Eintrag.")
                    # Desktop Entry field codes are arguments supplied by the
                    # desktop shell. For a plain app launch, file/URL codes
                    # are omitted; literal %% becomes %.
                    argv = shlex.split(exec_line, posix=True)
                    field_codes = {"%f", "%F", "%u", "%U", "%i", "%c", "%k", "%d", "%D", "%n", "%N", "%v", "%m"}
                    cleaned = []
                    for arg in argv:
                        if arg in field_codes:
                            continue
                        arg = arg.replace("%%", "%")
                        for code in field_codes:
                            arg = arg.replace(code, "")
                        if arg:
                            cleaned.append(arg)
                    if not cleaned:
                        raise RuntimeError(f"Der Starter {desktop_file.name} enthält keinen ausführbaren Befehl.")
                    working_dir = desktop_values.get("Path", "").strip() or account.pw_dir
                    working_dir = os.path.expanduser(working_dir)
                    if not os.path.isabs(working_dir):
                        working_dir = os.path.join(account.pw_dir, working_dir)
                    # Desktop Entry files may use an absolute executable or
                    # rely on PATH. Preserve the desktop user's session env.
                    desktop_id = desktop_file.name[:-len(".desktop")]
                    _start_as_desktop_user(cleaned, cwd=working_dir, desktop_id=desktop_id)
                    return

                # No existing menu launcher: ask before creating a LunaPaket
                # launcher, rather than silently starting an AppImage in a
                # different way from the user's normal menu entry.
                question = ("Kein vorhandener Startmenüeintrag für dieses AppImage gefunden.\n"
                            "Soll LunaPaket einen eigenen Starter anlegen?") if not en else (
                            "No existing application-menu entry was found for this AppImage.\n"
                            "Should LunaPaket create its own launcher?")
                answer = QMessageBox.question(dlg, "AppImage-Starter" if not en else "AppImage launcher",
                                              question, QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
                if answer != QMessageBox.Yes:
                    return
                launcher = register(path)
                desktop_id = Path(launcher).name[:-len(".desktop")]
                _start_as_desktop_user([str(path)], cwd=account.pw_dir, desktop_id=desktop_id)
            except Exception as exc:
                detail = ("The AppImage could not be started: " if en else "Das AppImage konnte nicht gestartet werden: ") + str(exc)
                QMessageBox.critical(dlg, "Launch AppImage" if en else "AppImage starten", detail)

        def update_one():
            path = selected()
            if not path:
                return
            updater = _find_appimage_updater()
            if not updater:
                QMessageBox.information(dlg, "AppImageUpdate", ("AppImageUpdate was not found. Place its AppImage in your home folder or install its command-line version." if en else "AppImageUpdate wurde nicht gefunden. Lege die AppImage-Datei in deinem Benutzerordner ab oder installiere die Kommandozeilenversion."))
                return
            if updater.lower().endswith(".appimage"):
                try:
                    updater_path = Path(updater)
                    updater_path.chmod(updater_path.stat().st_mode | 0o111)
                    account = _desktop_user_account()
                    if os.geteuid() == 0 and account.pw_uid != 0:
                        os.chown(updater_path, account.pw_uid, account.pw_gid)
                except OSError as exc:
                    detail = ("AppImageUpdate could not be prepared: " if en else "AppImageUpdate konnte nicht vorbereitet werden: ") + str(exc)
                    QMessageBox.critical(dlg, "AppImageUpdate", detail)
                    return
            if getattr(dlg, "_appimage_update_process", None) is not None and dlg._appimage_update_process.poll() is None:
                return
            label = ("Updating AppImage: " if en else "AppImage wird aktualisiert: ") + path.name
            status.setText(label)
            close_btn.setEnabled(False)
            self._catalog_activity_start("appimage_update", label)
            self._main_progress_set(None, label)
            try:
                updater_executable = updater
                updater_is_cli = Path(updater).name.casefold() in {"appimageupdatetool", "appimageupdate"}
                # The legacy AppImageUpdate GUI bundle often also contains the CLI
                # helper. Prefer that helper so progress and errors stay inside LunaPaket.
                if updater.lower().endswith(".appimage"):
                    tool_cache = _desktop_user_home() / ".local/share/lunapaket/tools/appimageupdatetool"
                    if not tool_cache.is_file():
                        try:
                            with tempfile.TemporaryDirectory(prefix="lunapaket-updater-") as temp_dir:
                                extract_command, extract_env = _desktop_user_command([updater, "--appimage-extract", "usr/bin/appimageupdatetool"])
                                subprocess.run(extract_command, cwd=temp_dir, env=extract_env, stdout=subprocess.DEVNULL,
                                               stderr=subprocess.DEVNULL, timeout=60, check=False)
                                extracted = Path(temp_dir) / "squashfs-root/usr/bin/appimageupdatetool"
                                if extracted.is_file():
                                    tool_cache.parent.mkdir(parents=True, exist_ok=True)
                                    shutil.copy2(extracted, tool_cache)
                                    tool_cache.chmod(tool_cache.stat().st_mode | 0o111)
                                    if os.geteuid() == 0:
                                        account = _desktop_user_account()
                                        os.chown(_desktop_user_home() / ".local/share/lunapaket", account.pw_uid, account.pw_gid)
                                        os.chown(tool_cache.parent, account.pw_uid, account.pw_gid)
                                        os.chown(tool_cache, account.pw_uid, account.pw_gid)
                        except Exception:
                            pass
                    if tool_cache.is_file():
                        updater_executable = str(tool_cache)
                        updater_is_cli = True
                update_args = ([updater_executable, "-O", str(path)] if updater_is_cli
                               else [updater_executable, str(path)])
                update_command, update_env = _desktop_user_command(update_args)
                process = subprocess.Popen(update_command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0, env=update_env)
                dlg._appimage_update_process = process
                dlg._appimage_update_output = []
                dlg._appimage_update_timer = QTimer(dlg)
                def poll_update():
                    try:
                        if process.stdout:
                            fd = process.stdout.fileno()
                            os.set_blocking(fd, False)
                            try:
                                raw_chunk = os.read(fd, 65536)
                            except BlockingIOError:
                                raw_chunk = b""
                            chunk = raw_chunk.decode("utf-8", errors="replace") if raw_chunk else ""
                            if chunk:
                                dlg._appimage_update_output.append(chunk)
                                joined = "".join(dlg._appimage_update_output)
                                matches = re.findall(r"(?<!\d)(\d{1,3})\s*%", joined)
                                self._main_progress_set(max(0, min(99, int(matches[-1]))) if matches else None, label)
                                status.setText(("Updater output: " if en else "Updater-Ausgabe: ") + joined[-500:].strip())
                        code = process.poll()
                        if code is None:
                            return
                        dlg._appimage_update_timer.stop()
                        close_btn.setEnabled(True)
                        self._catalog_activity_finish("appimage_update")
                        if code == 0:
                            self._main_progress_set(100, "AppImage update completed" if en else "AppImage-Aktualisierung abgeschlossen")
                            status.setText("Update completed." if en else "Aktualisierung abgeschlossen.")
                            refresh(path)
                        else:
                            output = "".join(dlg._appimage_update_output)[-700:]
                            status.setText(("Update failed: " if en else "Aktualisierung fehlgeschlagen: ") + output)
                            lowered = output.casefold()
                            if "http status 404" in lowered or "status 404" in lowered or "not found" in lowered:
                                explanation = ("The AppImage's embedded update information points to a release or tag that the hosting service cannot find (HTTP 404). This is an upstream publishing/update-metadata problem, not an installation problem. The existing AppImage was not replaced." if en else "Die in diesem AppImage eingebetteten Update-Informationen verweisen auf eine Release oder einen Tag, den der Server nicht findet (HTTP 404). Das ist ein Problem der Upstream-Veröffentlichung bzw. Update-Metadaten, kein Installationsfehler. Das vorhandene AppImage wurde nicht ersetzt.")
                            else:
                                explanation = ("The updater returned an error. The existing AppImage was not replaced. Details:" if en else "Das Aktualisierungsprogramm hat einen Fehler gemeldet. Das vorhandene AppImage wurde nicht ersetzt. Details:")
                            QMessageBox.warning(dlg, "Update failed" if en else "Aktualisierung fehlgeschlagen", explanation + "\n\n" + (output or ("No details were provided." if en else "Es wurden keine Details ausgegeben.")))
                        QTimer.singleShot(1800, lambda: self._catalog_activity_finish("appimage_update") if not self._catalog_activity else None)
                    except Exception as exc:
                        dlg._appimage_update_timer.stop()
                        close_btn.setEnabled(True)
                        self._catalog_activity_finish("appimage_update")
                        status.setText(("Update process error: " if en else "Fehler im Aktualisierungsvorgang: ") + str(exc))
                dlg._appimage_update_timer.timeout.connect(poll_update)
                dlg._appimage_update_timer.start(250)
            except Exception as exc:
                close_btn.setEnabled(True)
                self._catalog_activity_finish("appimage_update")
                status.setText(("Could not start update: " if en else "Aktualisierung konnte nicht gestartet werden: ") + str(exc))

        def remove():
            path = selected()
            if not path:
                return
            question = (f"Remove {path.name} and its menu entry? The source file will be deleted." if en else f"{path.name} und den Menüeintrag entfernen? Die AppImage-Datei wird gelöscht.")
            confirm = QMessageBox(dlg)
            confirm.setIcon(QMessageBox.Question)
            confirm.setWindowTitle("Remove AppImage" if en else "AppImage entfernen")
            confirm.setText(question)
            yes_button = confirm.addButton("Yes" if en else "Ja", QMessageBox.YesRole)
            confirm.addButton("No" if en else "Nein", QMessageBox.NoRole)
            confirm.exec()
            if confirm.clickedButton() is not yes_button:
                return
            try:
                path.unlink()
                safe = re.sub(r"[^A-Za-z0-9._-]+", "-", path.stem).strip("-.") or "appimage"
                identity = hashlib.sha256(str(path.expanduser().resolve()).encode("utf-8")).hexdigest()[:12]
                desktop = self._appimage_desktop_directory() / f"lunapaket-appimage-{safe}-{identity}.desktop"
                if desktop.is_file():
                    try:
                        owned = "X-LunaPaket-Managed=true" in desktop.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        owned = False
                    if owned:
                        desktop.unlink()
                        updater = shutil.which("update-desktop-database")
                        if updater:
                            command, env = _desktop_user_command([updater, str(desktop.parent)])
                            subprocess.run(command, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                           timeout=15, check=False)
                refresh()
            except Exception as exc:
                detail = ("The AppImage could not be removed: " if en else "Das AppImage konnte nicht entfernt werden: ") + str(exc)
                QMessageBox.critical(dlg, "Remove AppImage" if en else "AppImage entfernen", detail)

        def show_selected_path():
            path = selected()
            path_label.setText(str(path) if path else "")

        listing.currentItemChanged.connect(lambda *_: show_selected_path())
        import_folder_btn.clicked.connect(choose_import_folder)
        import_default_btn.clicked.connect(reset_import_folder)
        add_btn.clicked.connect(add)
        launch_btn.clicked.connect(launch)
        update_btn.clicked.connect(update_one)
        remove_btn.clicked.connect(remove)
        def close_dialog():
            worker = getattr(dlg, "_appimage_scan_worker", None)
            if worker is not None and worker.isRunning():
                worker.wait()
            dlg.accept()
        close_btn.clicked.connect(close_dialog)
        refresh()
        dlg.exec()

    def _refresh_update_watcher_toolbar(self):
        if not hasattr(self, "update_watcher_toolbar_btn"):
            return
        enabled = self.settings.value("updates/watcher_enabled", False, type=bool)
        minutes = max(30, self.settings.value("updates/watcher_interval_minutes", 360, type=int))
        if self.language == "en":
            self.update_watcher_toolbar_btn.setText("Update Watcher: ON" if enabled else "Update Watcher: OFF")
            labels = {30: "every 30 minutes", 60: "hourly", 360: "every 6 hours", 1440: "daily"}
            self.update_watcher_toolbar_status.setText(f"Background check {labels.get(minutes, f'every {minutes} minutes')}" if enabled else "Background checking disabled")
        else:
            self.update_watcher_toolbar_btn.setText("Update-Wächter: EIN" if enabled else "Update-Wächter: AUS")
            labels = {30: "alle 30 Minuten", 60: "stündlich", 360: "alle 6 Stunden", 1440: "täglich"}
            self.update_watcher_toolbar_status.setText(f"Hintergrundprüfung {labels.get(minutes, f'alle {minutes} Minuten')}" if enabled else "Hintergrundprüfung deaktiviert")

    def configure_update_watcher(self):
        enabled = self.settings.value("updates/watcher_enabled", False, type=bool)
        minutes = max(30, self.settings.value("updates/watcher_interval_minutes", 360, type=int))
        self.update_watcher_timer.stop()
        if enabled:
            self.update_watcher_timer.start(minutes * 60 * 1000)
        self._refresh_update_watcher_toolbar()

    def _collect_update_watcher_status(self):
        """Collect concrete pending package names from each supported package manager."""
        results = {}
        checks = (
            ("APT", ["apt", "-s", "full-upgrade"]),
            ("Flatpak", ["flatpak", "remote-ls", "--updates", "--all"]),
            ("Snap", ["snap", "refresh", "--list"]),
        )
        for name, command in checks:
            if not shutil.which(command[0]):
                results[name] = {"available": False, "count": 0, "packages": [], "error": "Nicht installiert"}
                continue
            try:
                p = subprocess.run(command, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=90)
                output = p.stdout.strip()
                packages = []
                snap_table_started = False
                if p.returncode == 0:
                    for line in output.splitlines():
                        line = line.strip()
                        if not line:
                            continue
                        if name == "APT":
                            match = re.match(r"^Inst\s+([^\s]+)", line)
                            if match:
                                packages.append(match.group(1))
                        elif name == "Flatpak":
                            if line.lower().startswith(("ref", "name", "no updates", "nothing to do", "application", "runtime")):
                                continue
                            # remote-ls --updates prints refs; preserve the full ref for clarity.
                            packages.append(line.split()[0])
                        else:
                            # snap refresh --list liefert eine Tabelle. Warnungen
                            # (z. B. "WARNING: ...") stehen außerhalb der Tabelle
                            # und dürfen niemals als Update gezählt werden.
                            fields = line.split()
                            if len(fields) >= 3 and fields[0].lower() == "name" and fields[1].lower() == "version" and fields[2].lower() == "rev":
                                snap_table_started = True
                                continue
                            if not snap_table_started or len(fields) < 3:
                                continue
                            snap_name, _version, revision = fields[:3]
                            if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", snap_name):
                                continue
                            if not revision.isdigit():
                                continue
                            packages.append(snap_name)
                results[name] = {"available": True, "count": len(packages), "packages": packages,
                                 "error": "" if p.returncode == 0 else output or f"Exit-Code {p.returncode}"}
            except Exception as exc:
                results[name] = {"available": True, "count": 0, "packages": [], "error": str(exc)}
        appimages = self._discover_appimages_for_watcher()
        updater = _find_appimage_updater()
        results["AppImage"] = {"available": True, "count": 0, "packages": [],
                                "detected": len(appimages), "updater": bool(updater),
                                "note": "Nur Dateien erkannt; keine Updatequelle/Versionsprüfung."}
        return results

    def _discover_appimages_for_watcher(self):
        folder = self.settings.value("appimage/import_folder", str(self._appimage_directory()), type=str)
        return {str(path) for path in _discover_user_appimages([folder])}

    def _format_update_watcher_message(self, results):
        en = self.language == "en"
        lines = []
        total = 0
        for key in ("APT", "Flatpak", "Snap"):
            item = results.get(key, {})
            if not isinstance(item, dict):
                continue
            count = int(item.get("count", 0)); total += count
            label = {"APT": "APT (Debian)", "Flatpak": "Flatpak / Flathub", "Snap": "Snap"}[key]
            if count:
                lines.append(f"{label}: {count} " + ("update(s)" if en else "Update(s)"))
                lines.extend("  • " + name for name in item.get("packages", []))
            elif item.get("error"):
                lines.append(f"{label}: " + ("check failed" if en else "Prüfung fehlgeschlagen") + f" ({item['error']})")
            else:
                lines.append(f"{label}: " + ("no updates" if en else "keine Updates"))
        app = results.get("AppImage", {})
        detected = int(app.get("detected", 0))
        lines.append((f"AppImages: {detected} detected; no version check available" if en else
                      f"AppImages: {detected} erkannt; keine Versionsprüfung verfügbar"))
        return total, "\n".join(lines)

    def _show_update_watcher_dialog(self, title, message):
        """Show the complete update list in a screen-bounded, scrollable dialog."""
        dialog = QDialog(self)
        dialog.setWindowTitle(title)
        dialog.setModal(True)

        screen = self.screen() or QApplication.primaryScreen()
        available = screen.availableGeometry() if screen else None
        max_height = max(280, available.height() - 100) if available else 600
        max_width = max(420, min(680, available.width() - 80)) if available else 680
        dialog.resize(max_width, min(520, max_height))
        dialog.setMaximumSize(max_width, max_height)

        layout = QVBoxLayout(dialog)
        scroll = QScrollArea(dialog)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)

        content = QWidget()
        content_layout = QVBoxLayout(content)
        text_label = QLabel(message)
        text_label.setWordWrap(True)
        text_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        text_label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        content_layout.addWidget(text_label)
        content_layout.addStretch(1)
        scroll.setWidget(content)
        layout.addWidget(scroll, 1)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok)
        buttons.accepted.connect(dialog.accept)
        layout.addWidget(buttons)
        dialog.exec()

    def _init_tray_icon(self):
        self.tray_icon = QSystemTrayIcon(self)
        # Einheitliches LunaPaket-Programmsymbol statt des generischen Computer-Icons.
        icon_path = Path(__file__).resolve().parent / "icons" / "lunapaket.png"
        app_icon = QIcon(str(icon_path)) if icon_path.is_file() else QIcon.fromTheme("system-software-install")
        self._tray_base_icon = app_icon
        self.tray_icon.setIcon(app_icon)
        self.tray_menu = QMenu()
        self.tray_open_action = QAction("LunaPaket öffnen", self)
        self.tray_open_action.triggered.connect(self._show_from_tray)
        self.tray_check_action = QAction("Jetzt nach Updates suchen", self)
        self.tray_check_action.triggered.connect(self.check_all_updates_silently)
        self.tray_menu.addAction(self.tray_open_action)
        self.tray_menu.addAction(self.tray_check_action)
        self.tray_menu.addSeparator()
        quit_action = QAction("LunaPaket beenden", self)
        quit_action.triggered.connect(self._quit_from_tray)
        self.tray_menu.addAction(quit_action)
        self.tray_icon.setContextMenu(self.tray_menu)
        self.tray_icon.activated.connect(self._on_tray_activated)
        self.tray_icon.messageClicked.connect(self._show_tray_update_results)
        self._tray_update_message = ""
        self._quit_requested = False
        self._apply_tray_setting()

    def _apply_tray_setting(self):
        if not hasattr(self, "tray_icon"):
            return
        enabled = self.settings.value("tray/enabled", False, type=bool)
        if enabled:
            self.tray_icon.show()
            self._update_tray_tooltip()
        else:
            self.tray_icon.hide()

    def _update_tray_tooltip(self, total=None):
        if not hasattr(self, "tray_icon"):
            return
        if total is None:
            raw = self.settings.value("updates/last_results", "{}", type=str)
            try:
                results = json.loads(raw)
                total = sum(int(results.get(k, {}).get("count", 0)) for k in ("APT", "Flatpak", "Snap"))
            except Exception:
                total = 0
        label = (f"LunaPaket – {total} Updates verfügbar" if self.language == "de" else f"LunaPaket – {total} updates available") if total else "LunaPaket"
        self.tray_icon.setToolTip(label)
        # Draw the current update count directly onto the tray icon. The
        # tooltip alone is not sufficient: the number must remain visible
        # without hovering over the icon.
        base_icon = getattr(self, "_tray_base_icon", self.tray_icon.icon())
        if total > 0:
            size = QSize(64, 64)
            pixmap = base_icon.pixmap(size)
            if pixmap.isNull():
                pixmap = QPixmap(size)
                pixmap.fill(Qt.transparent)
            painter = QPainter(pixmap)
            painter.setRenderHint(QPainter.Antialiasing, True)
            badge_text = str(total) if total < 100 else "99+"
            diameter = 27 if len(badge_text) <= 2 else 34
            x = size.width() - diameter - 1
            y = size.height() - diameter - 1
            painter.setPen(QPen(QColor("white"), 2))
            painter.setBrush(QColor("#d93025"))
            painter.drawEllipse(x, y, diameter, diameter)
            font = QFont()
            font.setBold(True)
            font.setPixelSize(16 if len(badge_text) <= 2 else 13)
            painter.setFont(font)
            painter.setPen(QColor("white"))
            painter.drawText(x, y, diameter, diameter, Qt.AlignCenter, badge_text)
            painter.end()
            self.tray_icon.setIcon(QIcon(pixmap))
        else:
            self.tray_icon.setIcon(base_icon)

    def _show_from_tray(self):
        # Den vorherigen Maximierungszustand beim Öffnen aus dem Tray erhalten.
        # showNormal() würde ein maximiertes Hauptfenster unnötig verkleinern.
        was_maximized = bool(self.windowState() & Qt.WindowMaximized)
        if was_maximized:
            self.showMaximized()
        else:
            self.showNormal()
        self.raise_()
        self.activateWindow()

    def _on_tray_activated(self, reason):
        if reason == QSystemTrayIcon.Trigger:
            self._show_from_tray()
        elif reason == QSystemTrayIcon.MessageClicked:
            self._show_tray_update_results()

    def _show_tray_update_results(self):
        message = getattr(self, "_tray_update_message", "")
        if not message:
            self._show_from_tray()
            return
        self._show_from_tray()
        title = "LunaPaket – Updates gefunden"
        self._show_update_watcher_dialog(title, message)

    def _quit_from_tray(self):
        self._quit_requested = True
        self.tray_icon.hide()
        QApplication.quit()

    def _schedule_post_install_update_check(self):
        """Refresh the saved update count after a successful package update."""
        # Do not clear the tray count optimistically: the next real scan decides
        # whether updates remain. A short delay lets package-manager locks settle.
        QTimer.singleShot(8000, self.check_all_updates_silently)

    def check_all_updates_silently(self):
        if getattr(self, "_update_watcher_running", False):
            return
        if getattr(self, "_busy", False):
            # Wenn beim Start gerade ein Katalog-/Paketjob läuft, die Prüfung
            # nicht verlieren, sondern nach dessen Ende erneut versuchen.
            QTimer.singleShot(15000, self.check_all_updates_silently)
            return
        self._update_watcher_running = True
        self.update_watcher_job = FunctionJob(self._collect_update_watcher_status)
        def done(results):
            self._update_watcher_running = False
            self.settings.setValue("updates/last_check", __import__("datetime").datetime.now().astimezone().strftime("%d.%m.%Y %H:%M"))
            self.settings.setValue("updates/last_results", json.dumps(results, ensure_ascii=False)); self.settings.sync()
            total, message = self._format_update_watcher_message(results)
            self.status.setText((f"Update-Wächter: {total} Update(s) gefunden" if self.language == "de" else f"Update watcher: {total} update(s) found"))
            self._update_tray_tooltip(total)
            # Im Tray-Modus eine echte Desktop-Benachrichtigung anzeigen.
            # Ein Klick auf die Meldung öffnet anschließend die vollständige Liste.
            if total > 0:
                tray_enabled = self.settings.value("tray/enabled", False, type=bool)
                if tray_enabled and self.tray_icon.isVisible():
                    self._tray_update_message = message
                    body = (f"{total} Updates verfügbar – anklicken für Details" if self.language == "de"
                            else f"{total} updates available – click for details")
                    self.tray_icon.showMessage(
                        "LunaPaket – Updates verfügbar" if self.language == "de" else "LunaPaket – Updates available",
                        body, QSystemTrayIcon.Information, 10000)
                else:
                    title = "LunaPaket – Updates gefunden"
                    self._show_update_watcher_dialog(title, message)
            self.settings.setValue("updates/last_notified_total", total)
            self.settings.sync()
        def failed(error):
            self._update_watcher_running = False
            self.status.setText(("Update watcher failed: " if self.language == "en" else "Update-Wächter fehlgeschlagen: ") + str(error))
        self.update_watcher_job.result.connect(done); self.update_watcher_job.failed.connect(failed); self.update_watcher_job.start()

    def show_update_watcher_settings(self):
        en = self.language == "en"
        dlg = QDialog(self); dlg.setWindowTitle("Update Watcher" if en else "Update-Wächter"); dlg.setMinimumWidth(480)
        layout = QVBoxLayout(dlg)
        enabled = QCheckBox("Automatically check for updates" if en else "Automatisch nach Updates suchen")
        enabled.setChecked(self.settings.value("updates/watcher_enabled", False, type=bool))
        tray_enabled = QCheckBox("Tray-Symbol aktivieren und beim Schließen im Tray weiterlaufen lassen" if not en else "Enable tray icon and keep running when the window is closed")
        tray_enabled.setChecked(self.settings.value("tray/enabled", False, type=bool))
        layout.addWidget(tray_enabled)
        interval_row = QHBoxLayout(); interval_row.addWidget(QLabel("Check interval:" if en else "Prüfintervall:"))
        interval = QComboBox()
        for label, value in ((("Every 30 minutes",30),("Hourly",60),("Every 6 hours",360),("Daily",1440)) if en else (("Alle 30 Minuten",30),("Stündlich",60),("Alle 6 Stunden",360),("Täglich",1440))): interval.addItem(label, value)
        current = self.settings.value("updates/watcher_interval_minutes", 360, type=int)
        idx = interval.findData(current); interval.setCurrentIndex(idx if idx >= 0 else 2)
        interval_row.addWidget(interval, 1); layout.addWidget(enabled); layout.addLayout(interval_row)
        info = QLabel(("Checks APT, Flatpak and Snap in the background. No updates are installed automatically. AppImages in common user folders are detected; AppImageUpdate is needed for in-place updates." if en else "Prüft APT, Flatpak und Snap im Hintergrund. Es werden keine Updates automatisch installiert. AppImages in üblichen Benutzerordnern werden erkannt; für Aktualisierungen an Ort und Stelle wird AppImageUpdate benötigt."))
        info.setWordWrap(True); layout.addWidget(info)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Save).setText("Save" if en else "Speichern")
        buttons.button(QDialogButtonBox.Cancel).setText("Cancel" if en else "Abbrechen")
        layout.addWidget(buttons)
        def save():
            self.settings.setValue("updates/watcher_enabled", enabled.isChecked()); self.settings.setValue("updates/watcher_interval_minutes", interval.currentData())
            self.settings.setValue("tray/enabled", tray_enabled.isChecked())
            self.settings.sync(); self.configure_update_watcher(); self._apply_tray_setting(); dlg.accept()
        buttons.accepted.connect(save); buttons.rejected.connect(dlg.reject); dlg.exec()

    def show_settings(self):
        dlg = QDialog(self)
        dlg.setWindowTitle("LunaPaket – Einstellungen" if self.language == "de" else "LunaPaket – Settings")
        dlg.setMinimumWidth(520)
        layout = QVBoxLayout(dlg)
        language_row = QHBoxLayout()
        language_label = QLabel("Sprache / Language")
        language_combo = QComboBox()
        language_combo.addItem("Deutsch", "de")
        language_combo.addItem("English", "en")
        language_combo.setCurrentIndex(0 if self.language == "de" else 1)
        language_row.addWidget(language_label); language_row.addWidget(language_combo, 1)
        layout.addLayout(language_row)
        theme_row = QHBoxLayout()
        theme_label = QLabel("Farbschema / Theme")
        theme_combo = QComboBox()
        theme_combo.addItem("Dunkel / Dark", "dark")
        theme_combo.addItem("Hell / Light", "light")
        theme_combo.setCurrentIndex(0 if self.theme == "dark" else 1)
        theme_row.addWidget(theme_label); theme_row.addWidget(theme_combo, 1)
        layout.addLayout(theme_row)
        remember = QCheckBox()
        remember.setChecked(self.remember_window_enabled)
        tray_enabled = QCheckBox()
        tray_enabled.setChecked(self.settings.value("tray/enabled", False, type=bool))
        cache = QCheckBox()
        catalog_label = QLabel()
        catalog_retention = QComboBox()
        catalog_retention.addItem("1 day" if self.language == "en" else "1 Tag", 1)
        catalog_retention.addItem("3 days" if self.language == "en" else "3 Tage", 3)
        catalog_retention.addItem("7 days" if self.language == "en" else "7 Tage", 7)
        catalog_retention.addItem("14 days" if self.language == "en" else "14 Tage", 14)
        catalog_retention.addItem("30 days" if self.language == "en" else "30 Tage", 30)
        catalog_retention.addItem("Never expire" if self.language == "en" else "Nie automatisch löschen", 0)
        current_retention = int(self.settings.value("cache/appstream_retention_days", 7))
        retention_index = catalog_retention.findData(current_retention)
        catalog_retention.setCurrentIndex(retention_index if retention_index >= 0 else 2)
        catalog_row = QHBoxLayout()
        catalog_row.addWidget(catalog_label)
        catalog_row.addWidget(catalog_retention, 1)
        flathub_catalog_label = QLabel()
        flathub_catalog_retention = QComboBox()
        for label, days in (
            (("1 day" if self.language == "en" else "1 Tag"), 1),
            (("3 days" if self.language == "en" else "3 Tage"), 3),
            (("7 days" if self.language == "en" else "7 Tage"), 7),
            (("14 days" if self.language == "en" else "14 Tage"), 14),
            (("30 days" if self.language == "en" else "30 Tage"), 30),
            (("Never expire" if self.language == "en" else "Nie automatisch löschen"), 0),
        ):
            flathub_catalog_retention.addItem(label, days)
        flathub_days = int(self.settings.value("cache/flathub_catalog_retention_days", 7))
        flathub_index = flathub_catalog_retention.findData(flathub_days)
        flathub_catalog_retention.setCurrentIndex(flathub_index if flathub_index >= 0 else 2)
        flathub_catalog_row = QHBoxLayout()
        flathub_catalog_row.addWidget(flathub_catalog_label)
        flathub_catalog_row.addWidget(flathub_catalog_retention, 1)
        snap_catalog_label = QLabel()
        snap_catalog_retention = QComboBox()
        for label, days in (
            (("1 day" if self.language == "en" else "1 Tag"), 1),
            (("3 days" if self.language == "en" else "3 Tage"), 3),
            (("7 days" if self.language == "en" else "7 Tage"), 7),
            (("14 days" if self.language == "en" else "14 Tage"), 14),
            (("30 days" if self.language == "en" else "30 Tage"), 30),
            (("Never expire" if self.language == "en" else "Nie automatisch löschen"), 0),
        ):
            snap_catalog_retention.addItem(label, days)
        snap_days = int(self.settings.value("cache/snap_catalog_retention_days", 7))
        snap_index = snap_catalog_retention.findData(snap_days)
        snap_catalog_retention.setCurrentIndex(snap_index if snap_index >= 0 else 2)
        snap_catalog_row = QHBoxLayout()
        snap_catalog_row.addWidget(snap_catalog_label)
        snap_catalog_row.addWidget(snap_catalog_retention, 1)
        delete_catalog = QPushButton()
        refresh_catalog = QPushButton()
        def update_settings_language():
            english = self.language == "en"
            dlg.setWindowTitle("LunaPaket – Settings" if english else "LunaPaket – Einstellungen")
            remember.setText("Remember window size and position" if english else "Fenstergröße und Fensterposition merken")
            tray_enabled.setText("Enable tray icon; keep LunaPaket running when closing" if english else "Tray-Symbol aktivieren; LunaPaket beim Schließen weiterlaufen lassen")
            remember.setToolTip("Saves the window size and position on exit and restores them next time." if english else "Speichert Größe und Position beim Schließen und stellt sie beim nächsten Start wieder her.")
            cache.setText("Delete downloaded package files after successful installation" if english else "Heruntergeladene Paketdateien nach erfolgreicher Installation löschen")
            catalog_label.setText("Keep APT image catalog:" if english else "APT-Bilderkatalog speichern für:")
            flathub_catalog_label.setText(
                "Keep Flathub application list:" if english else "Flathub-Anwendungsliste speichern für:"
            )
            snap_catalog_label.setText("Keep Snap application catalog:" if english else "Snap-Anwendungskatalog speichern für:")
            retention_labels = (
                ["1 day", "3 days", "7 days", "14 days", "30 days", "Never expire"]
                if english else ["1 Tag", "3 Tage", "7 Tage", "14 Tage", "30 Tage", "Nie automatisch löschen"]
            )
            for item_index, item_label in enumerate(retention_labels):
                catalog_retention.setItemText(item_index, item_label)
                flathub_catalog_retention.setItemText(item_index, item_label)
                snap_catalog_retention.setItemText(item_index, item_label)
            delete_catalog.setText("Delete saved APT catalog" if english else "Gespeicherten APT-Katalog löschen")
            refresh_catalog.setText("Refresh APT AppStream catalog now" if english else "APT-AppStream-Katalog jetzt aktualisieren")
            sources_group.setTitle("Software sources" if english else "Paketquellen")
            apt_lists_button.setText("Refresh APT package lists" if english else "APT-Paketlisten aktualisieren")
            flatpak_refresh_button.setText("Refresh Flathub catalog" if english else "Flathub-Katalog aktualisieren")
            snap_refresh_button.setText("Refresh Snap catalog" if english else "Snap-Katalog aktualisieren")
            buttons.button(QDialogButtonBox.Close).setText("Close" if english else "Schließen")
        cache.setChecked(self.clean_cache_enabled)
        cache.setChecked(self.clean_cache_enabled)
        layout.addWidget(remember)
        layout.addWidget(tray_enabled)
        layout.addWidget(cache)
        layout.addLayout(catalog_row)
        layout.addLayout(flathub_catalog_row)
        layout.addLayout(snap_catalog_row)

        # Manuelle Quellen-/Katalogaktualisierung gehört ausschließlich in diesen Dialog.
        sources_group = QGroupBox("Paketquellen" if self.language == "de" else "Software sources")
        sources_layout = QVBoxLayout(sources_group)
        apt_lists_button = QPushButton("APT-Paketlisten aktualisieren" if self.language == "de" else "Refresh APT package lists")
        flatpak_refresh_button = QPushButton("Flathub-Katalog aktualisieren" if self.language == "de" else "Refresh Flathub catalog")
        snap_refresh_button = QPushButton("Snap-Katalog aktualisieren" if self.language == "de" else "Refresh Snap catalog")
        sources_layout.addWidget(apt_lists_button)
        sources_layout.addWidget(flatpak_refresh_button)
        sources_layout.addWidget(snap_refresh_button)
        layout.addWidget(sources_group)
        layout.addWidget(refresh_catalog)
        layout.addWidget(delete_catalog)
        self._settings_apt_lists_button = apt_lists_button
        self._settings_flatpak_refresh_button = flatpak_refresh_button
        self._settings_snap_refresh_button = snap_refresh_button
        apt_lists_button.clicked.connect(self.update_lists)
        flatpak_refresh_button.clicked.connect(self.refresh_flatpak_catalog)
        snap_refresh_button.clicked.connect(self.refresh_snap_catalog)
        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.rejected.connect(dlg.reject)
        buttons.accepted.connect(dlg.accept)
        layout.addWidget(buttons)
        update_settings_language()
        remember.toggled.connect(self.set_remember_window)
        def tray_setting_changed(enabled):
            self.settings.setValue("tray/enabled", bool(enabled))
            self.settings.sync()
            self._apply_tray_setting()
        tray_enabled.toggled.connect(tray_setting_changed)
        def language_changed(index):
            self.language = language_combo.currentData()
            self.settings.setValue("language", self.language)
            self.translate_main_window()
            # Modeabhängige Schaltflächen und Beschriftungen sofort neu setzen.
            # Dadurch hängt die Sichtbarkeit nicht davon ab, ob die Anwendung
            # nach einem Sprachwechsel neu gestartet wurde.
            self.set_package_mode("snap" if self.snap_mode else ("flatpak" if self.flatpak_mode else "apt"))
            self.translate_main_window()
            self._populate_topic_sidebar()
            if self.snap_mode and self.snap_catalog:
                selected_app = self.selected_flatpak_id()
                self.apply_table_filters()
                if selected_app:
                    self.show_snap_details(selected_app)
            elif self.flatpak_mode and self.flatpak_catalog:
                selected_app = self.selected_flatpak_id()
                self.apply_table_filters()
                if selected_app:
                    self.show_flatpak_details(selected_app)
            update_settings_language()
            self._sync_settings_permissions()
        def theme_changed(index):
            self.theme = theme_combo.currentData()
            self.settings.setValue("theme", self.theme)
            self.apply_theme()
            self._sync_settings_permissions()
        language_combo.currentIndexChanged.connect(language_changed)
        theme_combo.currentIndexChanged.connect(theme_changed)
        def cache_changed(enabled):
            self.clean_cache_enabled = bool(enabled)
            self.settings.setValue("package/clean_cache_after_install", self.clean_cache_enabled)
            self._sync_settings_permissions()
        cache.toggled.connect(cache_changed)
        def retention_changed(index):
            value = int(catalog_retention.currentData())
            self.settings.setValue("cache/appstream_retention_days", value)
            self._apt_appstream_cache = None
            self._sync_settings_permissions()
        catalog_retention.currentIndexChanged.connect(retention_changed)
        def flathub_retention_changed(index):
            value = int(flathub_catalog_retention.currentData())
            self.settings.setValue("cache/flathub_catalog_retention_days", value)
        flathub_catalog_retention.currentIndexChanged.connect(flathub_retention_changed)
        def snap_retention_changed(index):
            value = int(snap_catalog_retention.currentData())
            self.settings.setValue("cache/snap_catalog_retention_days", value)
        snap_catalog_retention.currentIndexChanged.connect(snap_retention_changed)
        def delete_saved_catalog():
            english = self.language == "en"
            title = "Delete APT image catalog" if english else "APT-Bilderkatalog löschen"
            question = (
                "Delete the saved APT image catalog and downloaded AppStream metadata?\n"
                "Downloaded screenshot images will be kept."
                if english else
                "Den gespeicherten APT-Bilderkatalog und die heruntergeladenen AppStream-Metadaten löschen?\n"
                "Bereits heruntergeladene Screenshot-Bilder bleiben erhalten."
            )
            answer = QMessageBox.question(
                dlg, title, question,
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No
            )
            if answer != QMessageBox.Yes:
                return
            cache_root = Path.home() / ".cache" / "LunaPaket"
            removed = 0
            try:
                for pattern in ("apt-appstream-index-*.json", "flathub_catalog.json", "snap_catalog.json", "snapupdates_catalog.json", "snap_catalog.sqlite3", "snap_catalog.sqlite3-wal", "snap_catalog.sqlite3-shm"):
                    for item in cache_root.glob(pattern):
                        try:
                            item.unlink()
                            removed += 1
                        except OSError:
                            pass
                appstream_dir = cache_root / "appstream"
                if appstream_dir.exists():
                    for item in appstream_dir.iterdir():
                        if item.is_file():
                            try:
                                item.unlink()
                                removed += 1
                            except OSError:
                                pass
                self._apt_appstream_cache = None
                QMessageBox.information(
                    dlg, title,
                    (f"Saved catalog files deleted ({removed})." if english else
                     f"Gespeicherte Katalogdateien gelöscht ({removed}).")
                )
            except Exception as error:
                QMessageBox.warning(dlg, title, str(error))
        delete_catalog.clicked.connect(delete_saved_catalog)

        def refresh_saved_catalog():
            if getattr(self, "_apt_catalog_refresh_running", False):
                return
            english = self.language == "en"
            refresh_catalog.setEnabled(False)
            refresh_catalog.setText("Refreshing catalog …" if english else "Katalog wird aktualisiert …")
            self._apt_catalog_refresh_running = True
            activity_label = (
                "Refreshing APT AppStream catalog …" if english
                else "APT-AppStream-Katalog wird aktualisiert …"
            )
            self._catalog_activity_start("apt-appstream", activity_label)
            self.status.setText(
                "Refreshing APT AppStream catalog in the background …" if english
                else "APT-AppStream-Katalog wird im Hintergrund aktualisiert …"
            )
            self.apt_catalog_refresh_job = FunctionJob(lambda: self._read_apt_appstream_metadata(force_refresh=True))

            def refresh_done(data):
                self._apt_catalog_refresh_running = False
                self._catalog_activity_finish("apt-appstream")
                self._apt_appstream_cache = data
                refresh_catalog.setEnabled(True)
                refresh_catalog.setText(
                    "Refresh APT AppStream catalog now" if self.language == "en"
                    else "APT-AppStream-Katalog jetzt aktualisieren"
                )
                self.status.setText(
                    (f"APT AppStream catalog updated ({len(data)} packages)." if self.language == "en"
                     else f"APT-AppStream-Katalog aktualisiert ({len(data)} Pakete).")
                )
                if not self.flatpak_mode:
                    selected_name = self.selected()
                    if selected_name:
                        self.show_apt_screenshots(selected_name)
                QMessageBox.information(
                    dlg,
                    "APT AppStream" if self.language == "en" else "APT-AppStream",
                    (f"Catalog refreshed. {len(data)} package entries loaded." if self.language == "en"
                     else f"Katalog aktualisiert. {len(data)} Paketeinträge geladen.")
                )

            def refresh_failed(error):
                self._apt_catalog_refresh_running = False
                self._catalog_activity_finish("apt-appstream")
                refresh_catalog.setEnabled(True)
                refresh_catalog.setText(
                    "Refresh APT AppStream catalog now" if self.language == "en"
                    else "APT-AppStream-Katalog jetzt aktualisieren"
                )
                self.status.setText(
                    ("APT AppStream refresh failed: " if self.language == "en" else "APT-AppStream-Aktualisierung fehlgeschlagen: ")
                    + str(error)
                )
                QMessageBox.warning(dlg, "APT AppStream", str(error))

            self.apt_catalog_refresh_job.result.connect(refresh_done)
            self.apt_catalog_refresh_job.failed.connect(refresh_failed)
            self.apt_catalog_refresh_job.start()

        refresh_catalog.clicked.connect(refresh_saved_catalog)
        dlg.exec()

    def closeEvent(self, event):
        if (not getattr(self, "_quit_requested", False)
                and self.settings.value("tray/enabled", False, type=bool)):
            event.ignore()
            self.hide()
            return
        # Icon-Nachladen beim Beenden sofort stoppen. Diese Jobs haben kurze
        # Netzwerk-Timeouts und werden separat begrenzt abgewartet.
        icon_timer = getattr(self, "_snap_icon_timer", None)
        if icon_timer is not None:
            icon_timer.stop()
        icon_jobs = []
        for attr in ("_snap_icon_job", "_snap_icon_prefetch_job"):
            job = getattr(self, attr, None)
            if job is not None and job.isRunning():
                icon_jobs.append(job)
                job.requestInterruption()
        for job in icon_jobs:
            job.wait(4500)
        # Andere laufende Hintergrundarbeiten wie bisher kooperativ stoppen.
        running_jobs = [job for job in list(FunctionJob._live_jobs)
                        if job.isRunning() and job not in icon_jobs]
        for job in running_jobs:
            job.requestInterruption()
        for job in running_jobs:
            job.wait(14000)
        if self.remember_window_enabled:
            self.settings.setValue("window/geometry", self.saveGeometry())
        if hasattr(self, "work_splitter"):
            self.settings.setValue("layout/vertical_splitter", self.work_splitter.saveState())
        if hasattr(self, "main_splitter"):
            self.settings.setValue("layout/horizontal_splitter", self.main_splitter.saveState())
        self._sync_settings_permissions()
        super().closeEvent(event)
    def _populate_topic_sidebar(self):
        """Zeigt dieselben zwölf Themenkategorien in APT und Flathub."""
        self.topic_sidebar.blockSignals(True)
        self.topic_sidebar.clear()
        for _key, label_de, label_en, _pattern in TOPIC_CATEGORIES:
            self.topic_sidebar.addItem(label_en if self.language == "en" else label_de)
        self.topic_sidebar.setCurrentRow(-1)
        self.topic_sidebar.blockSignals(False)

    def _set_snap_channel_labels(self, counts):
        """Aktualisiert die vier Kanalbeschriftungen ausschließlich im GUI-Thread."""
        labels = {"latest/stable": "Stable", "latest/candidate": "Candidate",
                  "latest/beta": "Beta", "latest/edge": "Edge"}
        for index in range(self.snap_channel_combo.count()):
            channel = str(self.snap_channel_combo.itemData(index) or "latest/stable")
            count = counts.get(channel)
            count_text = str(count) if count else "—"
            self.snap_channel_combo.setItemText(index, f"{labels.get(channel, channel)} ({count_text})")

    def _update_snap_channel_labels(self):
        """Liest die vier Snap-Kataloge asynchron, ohne den Programmstart auszubremsen."""
        if not hasattr(self, "snap_channel_combo"):
            return
        job = getattr(self, "_snap_channel_labels_job", None)
        if job is not None and job.isRunning():
            return
        channels = ("latest/stable", "latest/candidate", "latest/beta", "latest/edge")
        architecture = _native_debian_architecture()

        def read_counts():
            return {
                channel: len(_snap_cache_read(_snap_catalog_id(channel, architecture)))
                for channel in channels
            }

        job = FunctionJob(read_counts)
        self._snap_channel_labels_job = job
        job.result.connect(self._set_snap_channel_labels)
        job.start()

    def _snap_channel_changed(self, _index):
        """Speichert den Snap-Kanal und zeigt sofort dessen eigenen Cache."""
        channel = str(self.snap_channel_combo.currentData() or "latest/stable")
        self.settings.setValue("snap/channel", channel)
        if getattr(self, "snap_mode", False):
            # Nie den zuvor sichtbaren Kanal weiter anzeigen, während der neue
            # Kanal geladen wird. Jeder Kanal besitzt einen eigenen Cache.
            cached = _snap_cache_read(_snap_catalog_id(channel, _native_debian_architecture()))
            self.snap_catalog = [tuple(row) for row in cached
                                 if isinstance(row, (list, tuple)) and len(row) >= 8]
            self.apply_table_filters()
            self.load_snap_catalog()

    def set_package_mode(self, mode, initial=False):
        """Schaltet zwischen APT, Flathub und Snap um."""
        flatpak = mode in ("flatpak", "snap")
        snap = mode == "snap"
        self.flatpak_mode = flatpak
        self.snap_mode = snap
        self.table.package_model.flatpak_mode = flatpak
        # Einheitliche große Programmsymbole für APT, Flathub und Snap.
        self.table.setIconSize(QSize(44,44))
        self.table.verticalHeader().setDefaultSectionSize(54)
        self.apt_mode_btn.setChecked(not flatpak)
        self.flatpak_mode_btn.setChecked(mode == "flatpak")
        self.snap_mode_btn.setChecked(snap)
        self.repo_btn.setVisible(not flatpak)
        self.flatpak_update_btn.setVisible(mode == "flatpak")
        self.flatpak_catalog_refresh_btn.setVisible(False)
        self.snap_update_btn.setVisible(snap)
        self.snap_catalog_refresh_btn.setVisible(False)
        self.snap_channel_label.setVisible(snap)
        self.snap_channel_combo.setVisible(snap)
        self.flatpak_update_btn.setText("Check for Flatpak updates" if self.language == "en" else "Flatpak-Updates suchen")
        self.snap_update_btn.setText("Check for Snap updates" if self.language == "en" else "Snap-Updates suchen")
        self.flatpak_catalog_refresh_btn.setText("Refresh Flathub catalog" if self.language == "en" else "Flathub-Katalog aktualisieren")
        self.snap_catalog_refresh_btn.setText("Refresh Snap catalog" if self.language == "en" else "Snap-Katalog aktualisieren")
        self._main_subtitle_label.setText(
            "Package management: Debian / Flathub / Snap" if self.language == "en"
            else "Paketverwaltung: Debian / Flathub / Snap"
        )
        self.upgrade_btn.setVisible(not flatpak)
        self.security_updates_btn.setVisible(not flatpak)
        for widget in self.apt_queue_widgets:
            widget.setVisible(True)
        if self.language == "en":
            self.apt_queue_widgets[0].setText("Clear queue")
            self.apt_queue_widgets[1].setText("Apply queued changes")
        else:
            self.apt_queue_widgets[0].setText("Vormerkung löschen")
            self.apt_queue_widgets[1].setText("Vorgemerkte Änderungen anwenden")
        self.topic_sidebar.setVisible(True)
        self._populate_topic_sidebar()
        self.flatpak_gallery_scroll.setVisible(True)
        self.cleanup_select_all.setVisible(False)
        if flatpak:
            self.sidebar.blockSignals(True)
            self.sidebar.clear()
            if snap:
                self.sidebar.addItems(
                    ["All applications", "Installed", "Not installed", "Clean up Snap"] if self.language == "en"
                    else ["Alle Anwendungen", "Installiert", "Nicht installiert", "Snap aufräumen"]
                )
            else:
                self.sidebar.addItems(["All applications", "Installed", "Not installed", "Cleanup"] if self.language == "en"
                                      else ["Alle Anwendungen", "Installiert", "Nicht installiert", "Aufräumen"])
            self.sidebar.setCurrentRow(0)
            self.sidebar.blockSignals(False)
            if snap:
                self.search.setPlaceholderText("Search Snap applications …" if self.language == "en" else "Snap-Anwendungen suchen …")
                self.details_title.setText("Snap application details" if self.language == "en" else "Snap-Anwendungsdetails")
                self.details.setPlainText("Select a Snap to view its details." if self.language == "en" else "Wähle einen Snap aus, um seine Details anzuzeigen.")
                self.clear_flatpak_gallery()
                self.flatpak_gallery_layout.addWidget(QLabel(
                    "Snap command-line metadata does not provide screenshots." if self.language == "en"
                    else "Die Snap-Kommandozeile stellt keine Anwendungs-Screenshots bereit."))
                # Den Cache des aktuell gewählten Kanals sofort übernehmen;
                # dadurch können keine APT-/Flathub-Zeilen stehen bleiben.
                selected_channel = str(self.snap_channel_combo.currentData() or "latest/stable")
                cached = _snap_cache_read(_snap_catalog_id(selected_channel, _native_debian_architecture()))
                self.snap_catalog = [tuple(row) for row in cached
                                     if isinstance(row, (list, tuple)) and len(row) >= 8]
                self.apply_table_filters()
                if not initial:
                    self.load_snap_catalog()
                elif self.snap_catalog:
                    self.apply_table_filters()
            else:
                self.search.setPlaceholderText("Search Flathub applications …" if self.language == "en" else "Flathub-Anwendungen suchen …")
                self.filter.setVisible(False)
                self.details_title.setText("Application details" if self.language == "en" else "Anwendungsdetails")
                self.details.setPlainText("Select an application from the list. App information will appear here." if self.language == "en" else "Wähle eine Anwendung aus der Liste aus. Die App-Informationen erscheinen hier.")
                self.clear_flatpak_gallery()
                self.flatpak_gallery_layout.addWidget(QLabel("App images appear here when Flathub provides screenshots." if self.language == "en" else "App-Bilder erscheinen hier, sofern Flathub Screenshots bereitstellt."))
                if self.flatpak_catalog:
                    self.apply_table_filters()
                else:
                    self.load_flatpak_catalog()
            self.filter.setVisible(False)
        else:
            self.clear_flatpak_gallery()
            self.flatpak_gallery_layout.addWidget(QLabel("Select an APT package to view available screenshots." if self.language == "en" else "Wähle ein APT-Paket aus, um verfügbare Screenshots anzuzeigen."))
            self.details_title.setText("Package details" if self.language == "en" else "Paketdetails")
            self.topic_sidebar.blockSignals(True); self.topic_sidebar.setCurrentRow(-1); self.topic_sidebar.blockSignals(False)
            self.sidebar.blockSignals(True); self.sidebar.clear()
            self.sidebar.addItems(["All packages", "Installed", "Not installed", "Cleanup", "Queued"] if self.language == "en" else ["Alle Pakete", "Installiert", "Nicht installiert", "Aufräumen", "Vorgemerkt"])
            self.sidebar.setCurrentRow(0); self.sidebar.blockSignals(False)
            self.filter.setVisible(True)
            self.search.setPlaceholderText("Search packages …" if self.language == "en" else "Pakete suchen …")
            if self.catalog_cache is not None and self._table_catalog_ready and self._table_mode == "apt":
                self.apply_table_filters()
            elif self.catalog_cache is not None:
                self.rows(self.catalog_cache["rows"])
            elif not initial:
                self.search_pkgs()
        self.update_queue_label()
        if snap:
            if not shutil.which("snap"):
                self.status.setText("snapd ist nicht installiert. Bitte zuerst snapd installieren." if self.language == "de" else "snapd is not installed. Install snapd first.")
            elif self.snap_catalog:
                self.status.setText((f"{len(self.snap_catalog)} Snap applications loaded" if self.language == "en" else f"{len(self.snap_catalog)} Snap-Anwendungen geladen"))
            else:
                self.status.setText("Loading Snap catalog …" if self.language == "en" else "Snap-Katalog wird geladen …")
        elif mode == "flatpak":
            if self.flatpak_catalog:
                count=len(self.flatpak_catalog)
                self.status.setText(f"{count} Flatpak applications found · Flathub" if self.language == "en" else f"{count} Flatpak-Anwendungen gefunden · Flathub")
            else:
                self.status.setText("Loading Flathub catalog …" if self.language == "en" else "Flathub wird geladen …")
        else:
            if self.catalog_cache is not None:
                apt_count = len(self.catalog_cache.get("rows", []))
                self.status.setText(
                    f"{apt_count:,} packages loaded" if self.language == "en"
                    else f"{apt_count:,} APT-Pakete vollständig geladen"
                )
            else:
                self.status.setText("APT mode active" if self.language == "en" else "APT-Modus aktiv")

    @staticmethod
    def _flatpak_icon_path(app_id):
        roots = [
            Path.home() / ".local/share/flatpak/appstream",
            Path("/var/lib/flatpak/appstream"),
        ]
        for base in roots:
            if not base.exists():
                continue
            try:
                for path in base.glob(f"*/**/icons/*/*/{app_id}.*"):
                    if path.suffix.lower() in (".png", ".svg", ".webp"):
                        return str(path)
                for path in base.glob(f"*/**/icons/*/{app_id}.*"):
                    if path.suffix.lower() in (".png", ".svg", ".webp"):
                        return str(path)
            except OSError:
                pass
        return ""

    @staticmethod
    def _read_flatpak_appstream_metadata():
        """Liest optionale AppStream-Metadaten aus dem lokalen Flatpak-Cache."""
        metadata = {}
        roots = [Path.home() / ".local/share/flatpak/appstream",
                 Path("/var/lib/flatpak/appstream")]
        files = []
        for base in roots:
            if base.exists():
                files.extend(base.glob("*/**/active/appstream.xml.gz"))
                files.extend(base.glob("*/**/active/appstream.xml"))
        for path in files:
            try:
                opener = gzip.open if path.suffix == ".gz" else open
                with opener(path, "rb") as stream:
                    for _event, elem in ET.iterparse(stream, events=("end",)):
                        if elem.tag.rsplit("}", 1)[-1] != "component":
                            continue
                        def node_text(node):
                            return " ".join("".join(node.itertext()).split()) if node is not None else ""
                        def child_node(parent, tag):
                            return next((x for x in parent if x.tag.rsplit("}",1)[-1] == tag), None)
                        def localized_child(parent, tag):
                            default_node = next((x for x in parent
                                                 if x.tag.rsplit("}",1)[-1] == tag
                                                 and not x.attrib.get("{http://www.w3.org/XML/1998/namespace}lang")), None)
                            if default_node is None:
                                default_node = child_node(parent, tag)
                            default_value = node_text(default_node)
                            translations = {}
                            for candidate in parent:
                                if candidate.tag.rsplit("}",1)[-1] != tag:
                                    continue
                                locale = candidate.attrib.get("{http://www.w3.org/XML/1998/namespace}lang", "").strip()
                                value = node_text(candidate)
                                if locale and value:
                                    translations[locale] = value
                            return default_value, translations
                        app_id = node_text(child_node(elem, "id"))
                        if app_id:
                            app_name, app_name_locales = localized_child(elem, "name")
                            app_summary, app_summary_locales = localized_child(elem, "summary")
                            description_node = next((x for x in elem
                                                     if x.tag.rsplit("}",1)[-1] == "description"
                                                     and not x.attrib.get("{http://www.w3.org/XML/1998/namespace}lang")), None)
                            if description_node is None:
                                description_node = child_node(elem, "description")
                            app_description = node_text(description_node)
                            app_description_locales = {}
                            if description_node is not None:
                                for candidate in elem:
                                    if candidate.tag.rsplit("}",1)[-1] != "description":
                                        continue
                                    locale = candidate.attrib.get("{http://www.w3.org/XML/1998/namespace}lang", "").strip()
                                    value = node_text(candidate)
                                    if locale and value:
                                        app_description_locales[locale] = value
                            developer = ""
                            developer_locales = {}
                            for node in elem.iter():
                                if node.tag.rsplit("}",1)[-1] == "developer":
                                    developer, developer_locales = localized_child(node, "name")
                                    break
                            homepage = ""
                            for node in elem:
                                if node.tag.rsplit("}",1)[-1] == "url" and node.attrib.get("type") == "homepage":
                                    homepage = (node.text or "").strip()
                            screenshots = []
                            for node in elem.iter():
                                if node.tag.rsplit("}",1)[-1] == "screenshot":
                                    image_url = ""
                                    caption = ""
                                    for sub in node.iter():
                                        tag = sub.tag.rsplit("}",1)[-1]
                                        if tag == "image" and sub.text and not image_url:
                                            image_url = sub.text.strip()
                                        elif tag == "caption" and sub.text and not caption:
                                            caption = sub.text.strip()
                                    if image_url:
                                        screenshots.append((image_url, caption))
                            category_values = []
                            categories_node = next((x for x in elem if x.tag.rsplit("}", 1)[-1] == "categories"), None)
                            if categories_node is not None:
                                for category_node in categories_node:
                                    if category_node.tag.rsplit("}", 1)[-1] == "category":
                                        value = " ".join("".join(category_node.itertext()).split())
                                        if value:
                                            category_values.append(value)
                            metadata[app_id] = {
                                "name": app_name,
                                "summary": app_summary,
                                "description": app_description,
                                "localized": {
                                    "name": app_name_locales,
                                    "summary": app_summary_locales,
                                    "description": app_description_locales,
                                    "developer": developer_locales,
                                },
                                "developer": developer,
                                "license": node_text(child_node(elem, "project_license")),
                                "homepage": homepage,
                                "screenshots": screenshots,
                                "categories": category_values,
                            }
                        elem.clear()
            except Exception:
                continue
        return metadata

    @staticmethod
    def _flatpak_icon_index(roots=None):
        """Indexiert Flatpak-AppStream-Icons, auch wenn 'active' ein Symlink ist."""
        if roots is None:
            roots = [
                Path.home() / ".local/share/flatpak/appstream",
                Path("/var/lib/flatpak/appstream"),
            ]
        index = {}
        for base in roots:
            base = Path(base)
            if not base.exists():
                continue
            try:
                # Flatpak verwendet für AppStream häufig einen 'active'-Symlink.
                # Path.glob("**") läuft nicht zuverlässig durch solche Symlinks.
                for current, dirs, files in os.walk(str(base), followlinks=True):
                    current_path = Path(current)
                    if "icons" not in current_path.parts:
                        continue
                    for filename in files:
                        suffix = Path(filename).suffix.lower()
                        if suffix not in (".png", ".svg", ".webp"):
                            continue
                        icon_id = Path(filename).stem
                        index.setdefault(icon_id, str(Path(current) / filename))
            except OSError:
                continue
        return index

    @staticmethod
    def _snap_icon_path(snap_name):
        roots = [Path("/snap") / snap_name / "current" / "meta" / "gui",
                 Path("/var/lib/snapd/snap") / snap_name]
        for root in roots:
            try:
                patterns = ("icon.png", "*.png", "*.svg", "*/meta/gui/icon.png", "*/meta/gui/*.png", "*/meta/gui/*.svg")
                for pattern in patterns:
                    found = next(root.glob(pattern), None)
                    if found and found.is_file():
                        return str(found)
            except OSError:
                pass
        return ""

    @staticmethod
    def _snapd_store_find(search_term="", section=""):
        """Liest Store-Ergebnisse über die lokale, öffentliche snapd-REST-Schnittstelle.

        snapd liefert bei /v2/find neben den Suchtreffern auch die offiziellen
        Store-Mediendaten (Icon und Screenshots). Dafür ist kein Store-Login nötig.
        """
        socket_path = "/run/snapd.socket"
        if not os.path.exists(socket_path):
            return []

        class _SnapdUnixConnection(http.client.HTTPConnection):
            def connect(self):
                self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                self.sock.settimeout(8)
                self.sock.connect(socket_path)

        params = {}
        if search_term:
            params["q"] = search_term
        if section:
            params["section"] = section
        if not params:
            return []
        path = "/v2/find?" + urllib.parse.urlencode(params)
        connection = _SnapdUnixConnection("localhost", timeout=8)
        try:
            connection.request("GET", path, headers={"Accept": "application/json"})
            response = connection.getresponse()
            raw = response.read(16 * 1024 * 1024)
            if response.status != 200:
                return []
            payload = json.loads(raw.decode("utf-8"))
            records = payload.get("result", []) if isinstance(payload, dict) else []
            return records if isinstance(records, list) else []
        except Exception:
            return []
        finally:
            try:
                connection.close()
            except Exception:
                pass

    @staticmethod
    def _snapd_store_sections():
        """Liefert die vom lokalen snapd gemeldeten Store-Sections."""
        socket_path = "/run/snapd.socket"
        if not os.path.exists(socket_path):
            return []
        class _SnapdUnixConnection(http.client.HTTPConnection):
            def connect(self):
                self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                self.sock.settimeout(15)
                self.sock.connect(socket_path)
        connection = _SnapdUnixConnection("localhost", timeout=15)
        try:
            connection.request("GET", "/v2/sections", headers={"Accept": "application/json"})
            response = connection.getresponse()
            if response.status != 200:
                return []
            payload = json.loads(response.read(1024 * 1024).decode("utf-8"))
            result = payload.get("result", []) if isinstance(payload, dict) else []
            values = []
            for entry in result if isinstance(result, list) else []:
                value = entry.get("name") if isinstance(entry, dict) else entry
                value = str(value or "").strip()
                if value and re.fullmatch(r"[a-z0-9-]+", value):
                    values.append(value)
            return list(dict.fromkeys(values))
        except Exception:
            return []
        finally:
            try:
                connection.close()
            except Exception:
                pass

    @staticmethod
    def _snap_media_fields(item):
        """Normalisiert Icon- und Screenshot-Medien aus snapd/Store-Antworten."""
        icon_url = item.get("icon") or item.get("icon_url") or item.get("iconUrl") or ""
        if isinstance(icon_url, dict):
            icon_url = icon_url.get("url") or icon_url.get("src") or ""
        screenshots = []
        media = item.get("media") or item.get("screenshots") or []
        if isinstance(media, dict):
            media = media.get("items") or media.get("media") or media.get("screenshots") or []
        if isinstance(media, list):
            for entry in media:
                if not isinstance(entry, dict):
                    continue
                kind = str(entry.get("type") or entry.get("kind") or "").lower()
                media_url = str(entry.get("url") or entry.get("src") or entry.get("uri") or "")
                if not media_url:
                    continue
                if kind in ("icon", "package-icon", "app-icon") and not icon_url:
                    icon_url = media_url
                elif kind in ("screenshot", "screenshot-small", "screenshot-large"):
                    screenshots.append((media_url, str(entry.get("caption") or entry.get("description") or "")))
        return str(icon_url or ""), screenshots

    @staticmethod
    def _snap_import_cancelled():
        try:
            thread = QThread.currentThread()
            return bool(thread and thread.isInterruptionRequested())
        except Exception:
            return False

    @staticmethod
    def collect_snapupdates_catalog(retention_days=1, progress_callback=None):
        """Importiert den öffentlichen, paginierten SnapUpdates-Katalog.

        SnapUpdates ist ein unabhängiges Community-Projekt. Es wird nur dessen
        öffentlich sichtbarer, serverseitig gerenderter Katalog gelesen; Aktionen
        und Installationsstatus bleiben ausschließlich bei snapd.
        """
        cached = _snap_cache_read("snapupdates")
        # Der Community-Katalog folgt derselben konfigurierten 7-Tage-Laufzeit.
        cache_age = _snap_cache_age_hours("snapupdates")
        if cached and cache_age is not None and (retention_days == 0 or cache_age < retention_days * 24):
            if progress_callback:
                try: progress_callback(len(cached))
                except Exception: pass
            return cached

        base="https://snapupdates.popey.com"
        headers={"User-Agent":"LunaPaket/0.1.45 (Snap catalogue; read-only)",
                 "Accept":"text/html,application/xhtml+xml"}
        def fetch(url):
            request=urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(request, timeout=8) as response:
                if response.status != 200:
                    raise RuntimeError("HTTP " + str(response.status))
                data=response.read(3*1024*1024)
            return data.decode("utf-8", "replace")

        existing={}
        for row in cached:
            if isinstance(row, list) and len(row)>=8 and row[0]:
                existing[str(row[0])]=row
        categories=[]
        try:
            parser=_SnapUpdatesHTMLParser(); parser.feed(fetch(base+"/categories"))
            for link in parser.links:
                href=link.get("href", "")
                match=re.fullmatch(r"/categories/([a-z0-9-]+)", href)
                if match:
                    slug=match.group(1)
                    if slug not in {"categories"}:
                        categories.append(slug)
        except Exception:
            categories=[]
        if not categories:
            categories=["utilities","games","productivity","development","server","education",
                        "photo-video","security","devices","music-audio","social","entertainment",
                        "science","finance","art-design","books-reference","personalisation",
                        "health-fitness","news-weather","featured"]
        categories=list(dict.fromkeys(categories))
        pages_done=0
        # Jede Kategorie ist paginiert. Die Seiten werden bewusst sequenziell
        # abgerufen, damit der Raspberry Pi und der Community-Dienst nicht überlastet werden.
        for category in categories:
            if Window._snap_import_cancelled():
                break
            first_url=base+"/categories/"+category
            try:
                first_html=fetch(first_url)
            except Exception:
                continue
            first_parser=_SnapUpdatesHTMLParser(); first_parser.feed(first_html)
            page_count=min(max(1, first_parser.max_page), 80)
            page_htmls=[(1, first_parser)]
            for page_no in range(2, page_count+1):
                if Window._snap_import_cancelled():
                    break
                try:
                    parser=_SnapUpdatesHTMLParser()
                    parser.feed(fetch(first_url+"?page="+str(page_no)))
                    if not any(re.fullmatch(r"/snap/[a-z0-9][a-z0-9-]{0,39}", x.get("href", "")) for x in parser.links):
                        break
                    page_htmls.append((page_no, parser)); pages_done+=1
                    time.sleep(0.15)
                except Exception:
                    break
            for page_no, parser in page_htmls:
                if Window._snap_import_cancelled():
                    break
                for link in parser.links:
                    match=re.fullmatch(r"/snap/([a-z0-9][a-z0-9-]{0,39})", link.get("href", ""))
                    if not match:
                        continue
                    name=match.group(1)
                    title=link.get("text") or name
                    prior=existing.get(name)
                    if prior:
                        row=list(prior)
                        meta=row[7] if isinstance(row[7], dict) else {}
                    else:
                        row=[name, "", "Nicht installiert", title, "snap", "", title, {}]
                        meta={}
                    meta=dict(meta)
                    cats=list(meta.get("snapupdates_categories", []))
                    if category not in cats: cats.append(category)
                    meta["snapupdates_categories"]=cats
                    meta["snapupdates_title"]=title
                    if link.get("image") and not meta.get("icon_url"):
                        meta["icon_url"]=link["image"]
                    if not row[3] or row[3] == name:
                        row[3]=title
                    row[7]=meta
                    existing[name]=row
                # Jede Seite sofort atomar sichern. Ein Abbruch durch Schließen
                # verliert damit höchstens den gerade laufenden HTTP-Aufruf.
                _snap_cache_write("snapupdates", list(existing.values()))
                if progress_callback:
                    try: progress_callback(len(existing))
                    except Exception: pass
            # Nach jeder Kategorie ebenfalls den Importstand sichern.
            _snap_cache_write("snapupdates", list(existing.values()))
        rows=list(existing.values())
        if rows:
            _snap_cache_write("snapupdates", rows)
        return rows

    @staticmethod
    def _snap_channel_release(name, channel, architecture):
        """Lädt die channel-map eines Snaps genau einmal; alle Channels sind enthalten."""
        try:
            url = "https://api.snapcraft.io/v2/snaps/info/" + urllib.parse.quote(str(name), safe="")
            request = urllib.request.Request(url, headers={
                "Accept": "application/json", "Snap-Device-Series": "16",
                "Snap-Device-Architecture": str(architecture),
                "User-Agent": "LunaPaket/0.1.45"
            })
            with urllib.request.urlopen(request, timeout=12) as response:
                payload = json.loads(response.read(8 * 1024 * 1024).decode("utf-8"))
            channel_map = payload.get("channel-map", []) if isinstance(payload, dict) else []
            return True, channel_map if isinstance(channel_map, list) else []
        except Exception:
            return False, []

    @staticmethod
    def _snap_release_from_map(channel_map, channel, architecture):
        wanted_track, wanted_risk = str(channel or "latest/stable").split("/", 1)
        for entry in channel_map if isinstance(channel_map, list) else []:
            if not isinstance(entry, dict):
                continue
            channel_data = entry.get("channel") or {}
            if not isinstance(channel_data, dict):
                continue
            track = str(channel_data.get("track") or "latest").lower()
            risk = str(channel_data.get("risk") or channel_data.get("name") or "").lower()
            entry_arch = str(channel_data.get("architecture") or "").lower()
            if track == wanted_track and risk == wanted_risk and entry_arch == str(architecture).lower():
                version = str(entry.get("version") or entry.get("revision") or "")
                revision = str(entry.get("revision") or "")
                return version, revision
        return "", ""

    @staticmethod
    def _snap_rows_for_channel(rows, channel, architecture, allow_network=True):
        """Leitet einen Channel aus dem Master-Katalog ab; Netzwerk nur beim echten Neuaufbau."""
        unique = {}
        for row in rows:
            if isinstance(row, (list, tuple)) and len(row) >= 8 and row[0]:
                unique[str(row[0])] = list(row)
        if not unique:
            return [], 0, 0
        verified = {}
        failures = 0
        pending = {}
        for name, row in unique.items():
            meta = dict(row[7]) if isinstance(row[7], dict) else {}
            channel_map = meta.get("snap_channel_map")
            if isinstance(channel_map, list):
                version, revision = Window._snap_release_from_map(channel_map, channel, architecture)
                if version:
                    meta.update({"selected_channel": channel, "channel_version_verified": True,
                                 "channel_architecture": architecture, "channel_revision": revision})
                    row[1] = version; row[7] = meta; verified[name] = row
            elif allow_network:
                # Fehlgeschlagene Channel-Abfragen werden sechs Stunden lang
                # nicht erneut gestartet. Der Zeitstempel liegt im Master-Cache.
                retry_after = meta.get("snap_channel_retry_after", {})
                retry_at = float(retry_after.get(channel, 0) or 0) if isinstance(retry_after, dict) else 0
                if retry_at <= time.time():
                    pending[name] = row
        if pending and allow_network:
            # Snapcraft wird bewusst stark begrenzt: höchstens zwei Requests
            # gleichzeitig statt zwölf.
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = {pool.submit(Window._snap_channel_release, name, channel, architecture): name
                           for name in pending}
                for future in as_completed(futures):
                    if Window._snap_import_cancelled():
                        break
                    name = futures[future]
                    try:
                        ok, channel_map = future.result()
                    except Exception:
                        ok, channel_map = False, []
                    row = pending[name]
                    meta = dict(row[7]) if isinstance(row[7], dict) else {}
                    if not ok:
                        failures += 1
                        retry_after = dict(meta.get("snap_channel_retry_after", {}))
                        retry_after[channel] = int(time.time()) + 6 * 3600
                        meta["snap_channel_retry_after"] = retry_after
                        row[7] = meta
                        continue
                    # Vollständige channel-map speichern: Stable/Candidate/Beta/Edge
                    # können danach ohne erneuten Store-Download gefiltert werden.
                    meta["snap_channel_map"] = channel_map
                    retry_after = dict(meta.get("snap_channel_retry_after", {}))
                    retry_after.pop(channel, None)
                    meta["snap_channel_retry_after"] = retry_after
                    version, revision = Window._snap_release_from_map(channel_map, channel, architecture)
                    if version:
                        row[1] = version
                        meta.update({"selected_channel": channel, "channel_version_verified": True,
                                     "channel_architecture": architecture, "channel_revision": revision})
                        row[7] = meta; verified[name] = row
                    else:
                        row[7] = meta
        return sorted(verified.values(), key=lambda row: str(row[0]).casefold()), len(unique), failures, sorted(unique.values(), key=lambda row: str(row[0]).casefold())

    @staticmethod
    def collect_snap_catalog(search_term="", section="featured", retention_days=7, channel="latest/stable", force_refresh=False, progress_callback=None):
        """Lädt Snap-Store-Metadaten, verwendet einen dauerhaften Offline-Cache
        und ergänzt ihn mit dem lokalen snapd-Bestand. Store-Suche bleibt read-only;
        Installationen laufen weiterhin ausschließlich über snapd.
        """
        def report_count(count):
            if progress_callback:
                try:
                    progress_callback(int(count), 0)
                except Exception:
                    pass

        if not shutil.which("snap"):
            raise RuntimeError("snapd ist nicht installiert. Installiere zuerst das Debian-Paket snapd.")

        def query(args, timeout=20):
            if Window._snap_import_cancelled():
                return 130, "Snap-Katalogimport wurde beim Beenden angehalten."
            try:
                proc = subprocess.run(args, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                      stdin=subprocess.DEVNULL, timeout=min(timeout, 20))
                return proc.returncode, proc.stdout
            except subprocess.TimeoutExpired:
                return 124, "Snap-Abfrage hat zu lange gedauert."
            except Exception as exc:
                return 1, str(exc)

        if Window._snap_import_cancelled():
            return []
        rc, installed_output = query(["snap", "list"], 12)
        if rc != 0:
            raise RuntimeError("snapd ist nicht erreichbar: " + installed_output.strip())
        # snap list meldet den installierten Tracking-Kanal zusätzlich zur Version.
        installed = {}
        table_started = False
        for line in installed_output.splitlines():
            fields = line.split()
            if not fields:
                continue
            if fields[0].lower() == "name" and len(fields) >= 3 and fields[1].lower() == "version":
                table_started = True
                continue
            if not table_started or len(fields) < 2:
                continue
            name = fields[0]
            if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name):
                continue
            tracking = fields[3] if len(fields) >= 4 and "/" in fields[3] else "unbekannt"
            installed[name] = {"version": fields[1], "tracking": tracking}

        def apply_installed_state(row):
            """Speichert den lokalen Installationskanal getrennt vom Store-Kanal."""
            if not isinstance(row, list):
                row = list(row)
            info = installed.get(str(row[0]))
            row[2] = "Installiert" if info else "Nicht installiert"
            while len(row) < 8:
                row.append({})
            meta = dict(row[7]) if isinstance(row[7], dict) else {}
            meta.pop("installed_version", None)
            meta.pop("installed_channel", None)
            if info:
                meta["installed_version"] = info.get("version", "")
                meta["installed_channel"] = info.get("tracking", "unbekannt")
            row[7] = meta
            return row

        term = search_term.strip()
        selected_channel = str(channel or "latest/stable")
        native_arch = _native_debian_architecture()
        catalog_id = _snap_catalog_id(selected_channel, native_arch)
        cache_rows = [tuple(x) for x in _snap_cache_read(catalog_id) if isinstance(x, (list, tuple)) and len(x) >= 8]
        master_id = "store-master-" + native_arch
        # Der gemeinsame Master-Katalog wird auch im Suchpfad benötigt, um
        # bereits bekannte Channel-Metadaten zu ergänzen. Deshalb vor jeder
        # Verzweigung initialisieren (nicht erst im Katalogpfad ohne Suchbegriff).
        master_rows = [list(x) for x in _snap_cache_read(master_id) if isinstance(x, (list, tuple)) and len(x) >= 8]

        # Schneller Suchpfad: Suchtreffer separat je Begriff/Channel/Architektur
        # cachen. Die Suche verwendet genau eine native snapd-Abfrage; Store-API,
        # doppelte Abfrage, Channel-Info-Downloads und Icon-Downloads blockieren
        # die Ergebnisanzeige nicht.
        if term:
            search_key = hashlib.sha256((term.casefold() + "\0" + selected_channel + "\0" + native_arch).encode("utf-8")).hexdigest()[:24]
            search_catalog_id = "store-search-" + search_key
            search_cache_age = _snap_cache_age_hours(search_catalog_id)
            search_cache_rows = _snap_cache_read(search_catalog_id)
            if search_cache_rows and search_cache_age is not None and search_cache_age < 6:
                refreshed = []
                for cached_row in search_cache_rows:
                    row = list(cached_row)
                    if len(row) >= 8:
                        row = apply_installed_state(row)
                        if row[5] and not Path(str(row[5])).is_file():
                            row[5] = ""
                        refreshed.append(tuple(row))
                return refreshed

            # /v2/find wird von snapd bereits auf die Gerätearchitektur begrenzt
            # und liefert Icon-URLs. Bilder werden erst nach Anzeige der Treffer
            # über den vorhandenen sichtbaren Icon-Lader nachgeladen.
            native_records = Window._snapd_store_find(search_term=term)
            search_rows = {}
            for item in native_records:
                if Window._snap_import_cancelled() or not isinstance(item, dict):
                    continue
                name = str(item.get("name") or "").strip()
                if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", name):
                    continue
                icon_url, screenshots = Window._snap_media_fields(item)
                publisher_obj = item.get("publisher") or {}
                publisher = (publisher_obj.get("display-name") or publisher_obj.get("username") or "") if isinstance(publisher_obj, dict) else str(publisher_obj)
                summary = str(item.get("summary") or item.get("description") or name)
                prior = next((r for r in master_rows if str(r[0]) == name), None)
                meta = dict(prior[7]) if prior and isinstance(prior[7], dict) else {}
                meta.update({"publisher": publisher or meta.get("publisher", ""),
                             "description": str(item.get("description") or summary),
                             "icon_url": icon_url or meta.get("icon_url", ""),
                             "screenshots": screenshots or meta.get("screenshots", []),
                             "categories": item.get("categories") or meta.get("categories", [])})
                # Bereits bekannte channel-map nutzen, aber keine Einzelabfragen
                # für jeden Suchtreffer starten.
                channel_map = meta.get("snap_channel_map")
                if isinstance(channel_map, list):
                    channel_version, channel_revision = Window._snap_release_from_map(channel_map, selected_channel, native_arch)
                    if not channel_version:
                        continue
                    version = channel_version
                    meta.update({"selected_channel": selected_channel, "channel_version_verified": True,
                                 "channel_architecture": native_arch, "channel_revision": channel_revision})
                else:
                    version = str(item.get("version") or "")
                    meta["channel_verification_pending"] = True
                icon_path = Window._snap_icon_path(name)
                search_rows[name] = [name, version,
                    "Installiert" if name in installed else "Nicht installiert", summary,
                    "snap", icon_path, name, meta]
            if not search_rows and not native_records:
                # Nur wenn snapd-Suche nicht verfügbar ist, einmalig auf CLI
                # zurückfallen. Kein zusätzlicher paralleler Store-API-Aufruf.
                rc, output = query(["snap", "find", term], 10)
                if rc == 0:
                    for line in output.splitlines():
                        fields = line.strip().split(None, 4)
                        if len(fields) < 4 or fields[0].lower() == "name":
                            continue
                        name = fields[0]
                        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", name):
                            continue
                        search_rows[name] = [name, fields[1],
                            "Installiert" if name in installed else "Nicht installiert",
                            fields[4] if len(fields) > 4 else name, "snap",
                            Window._snap_icon_path(name), name, {"publisher": fields[2], "channel_verification_pending": True}]
            result_rows = sorted((tuple(row) for row in search_rows.values()), key=lambda row: str(row[0]).casefold())
            if result_rows:
                _snap_cache_write(search_catalog_id, result_rows)
            return result_rows

        # Ein frischer Channel-Cache hat immer Vorrang. Beim Umschalten wird
        # ausschließlich lokal gelesen; dadurch startet kein neuer Store-Job.
        cache_age = _snap_cache_age_hours(catalog_id)
        channel_cache_fresh = (
            cache_age is not None
            and (retention_days == 0 or cache_age < retention_days * 24)
        )
        if channel_cache_fresh and cache_rows and not term and not force_refresh:
            refreshed_cache_rows = []
            for cached_row in cache_rows:
                cached_row = list(cached_row)
                cached_row = apply_installed_state(cached_row)
                if len(cached_row) > 5 and cached_row[5] and not Path(str(cached_row[5])).is_file():
                    cached_row[5] = ""
                refreshed_cache_rows.append(tuple(cached_row))
            report_count(len(refreshed_cache_rows))
            return sorted(refreshed_cache_rows, key=lambda row: str(row[0]).casefold())

        # Sobald der gemeinsame Master-Katalog existiert, werden alle vier
        # Channel-Kataloge ausschließlich lokal daraus aufgebaut. Kein erneuter
        # SnapUpdates-/Store-Download und keine erneuten Einzelabfragen beim Wechsel.
        master_cache_age = _snap_cache_age_hours(master_id)
        master_cache_fresh = (
            master_cache_age is not None
            and (retention_days == 0 or master_cache_age < retention_days * 24)
        )
        if master_rows and master_cache_fresh and not term and not force_refresh:
            for master_row in master_rows:
                apply_installed_state(master_row)
            channel_rows, checked_count, failed_count, enriched_master = Window._snap_rows_for_channel(
                master_rows, selected_channel, native_arch, allow_network=False)
            if enriched_master:
                _snap_cache_write(master_id, enriched_master)
            _snap_cache_write(catalog_id, channel_rows)
            report_count(len(channel_rows))
            return [tuple(row) for row in channel_rows]

        # Ein frischer lokaler Katalog ist die primäre Startquelle. Bei einem
        # normalen Start werden KEINE Store-/SnapUpdates-Netzwerkabfragen und
        # KEINE massenhaften Icon-Downloads ausgelöst. Aktualisiert wird erst,
        # wenn die konfigurierte Cache-Laufzeit abgelaufen ist oder der Nutzer
        # ausdrücklich sucht.
        cache_age = _snap_cache_age_hours(catalog_id)
        fresh = cache_age is not None and (retention_days == 0 or cache_age < retention_days * 24)
        store_rows = {} if term else {r[0]: list(r) for r in cache_rows}
        report_count(len(store_rows))
        if fresh and not term and not force_refresh:
            for cached_name, cached_row in store_rows.items():
                cached_row = apply_installed_state(cached_row)
                # Veraltete lokale Icon-Pfade nicht als gültige Bilder ausgeben.
                if len(cached_row) > 5 and cached_row[5] and not Path(str(cached_row[5])).is_file():
                    cached_row[5] = ""
            report_count(len(store_rows))
            return sorted((tuple(row) for row in store_rows.values()),
                          key=lambda row: str(row[0]).casefold())
        # Fehlende Icons werden NICHT beim Katalogstart für tausende Einträge
        # synchron geladen. Das erfolgt später gezielt in der Detailansicht.
        for cached_name, cached_row in store_rows.items():
            if len(cached_row) > 5 and cached_row[5] and not Path(str(cached_row[5])).is_file():
                cached_row[5] = ""

        # Public Snap Store search API. The developer metadata endpoints are
        # deliberately not used: Canonical documents those as requiring a macaroon.
        # Store-Sektionen sind nicht identisch mit unseren zwölf LunaPaket-Themen.
        # Ein Thema kann deshalb mehrere echte Snap-Store-Sektionen abfragen.
        section_values = [v.strip() for v in str(section or "").split("|") if v.strip()]
        if not term and not section_values:
            # Keine vollständige Store-Export-API: möglichst breit über alle
            # vom snapd gemeldeten offiziellen Sections sammeln.
            section_values = Window._snapd_store_sections()
            if not section_values:
                section_values = [""]  # allgemeine Store-Suche / Featured
        api_ok = False
        queried_any = False
        # Category browsing deliberately uses the same supported interface as
        # Discover/GNOME's Snap backend: `snap find --section=<official-id>`.
        # The legacy public search endpoint does not reliably honor the newer
        # Store section IDs and could silently return an unrelated empty set.
        category_browse = bool(section_values and not term)
        for current_section in ([] if category_browse or term else section_values):
            if Window._snap_import_cancelled():
                break
            params = {}
            if term:
                params["query"] = term
            elif current_section:
                params["section"] = current_section
            url = "https://api.snapcraft.io/api/v1/snaps/search"
            if params:
                url += "?" + urllib.parse.urlencode(params)
            request = urllib.request.Request(url, headers={
                "Accept": "application/json", "X-Ubuntu-Series": "16",
                "User-Agent": "LunaPaket/0.1.45"
            })
            try:
                # Store liefert paginierte Ergebnisse; Folgeseiten ebenfalls lesen.
                next_url = url
                pages = 0
                while next_url and pages < 8 and not Window._snap_import_cancelled():
                    req = urllib.request.Request(next_url, headers={
                        "Accept": "application/json", "X-Ubuntu-Series": "16",
                        "User-Agent": "LunaPaket/0.1.45"
                    })
                    with urllib.request.urlopen(req, timeout=8) as response:
                        payload = json.loads(response.read(16 * 1024 * 1024).decode("utf-8"))
                    if isinstance(payload, list):
                        records = payload
                        next_url = ""
                    else:
                        embedded = payload.get("_embedded", {}) if isinstance(payload, dict) else {}
                        records = embedded.get("clickindex:package", payload.get("results", [])) if isinstance(embedded, dict) else []
                        links = payload.get("_links", {}) if isinstance(payload, dict) else {}
                        nxt = links.get("next", {}) if isinstance(links, dict) else {}
                        next_url = nxt.get("href", "") if isinstance(nxt, dict) else ""
                        if next_url and next_url.startswith("/"):
                            next_url = "https://api.snapcraft.io" + next_url
                    if not isinstance(records, list):
                        records = []
                    queried_any = queried_any or bool(records)
                    for item in records:
                        if not isinstance(item, dict):
                            continue
                        name = str(item.get("name") or item.get("snap_name") or "").strip()
                        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", name):
                            continue
                        version = str(item.get("version") or item.get("revision") or "")
                        publisher_obj = item.get("publisher") or {}
                        publisher = (publisher_obj.get("display-name") or publisher_obj.get("username") or
                                     publisher_obj.get("name") or "") if isinstance(publisher_obj, dict) else str(publisher_obj)
                        summary = str(item.get("summary") or item.get("description") or name)
                        description = str(item.get("description") or summary)
                        icon_url, screenshots = Window._snap_media_fields(item)
                        categories = item.get("categories") or []
                        existing = store_rows.get(name)
                        prior_meta = existing[7] if existing and len(existing) > 7 and isinstance(existing[7], dict) else {}
                        merged_sections = list(prior_meta.get("snap_sections", []))
                        if current_section and current_section not in merged_sections:
                            merged_sections.append(current_section)
                        merged_categories = list(prior_meta.get("categories", []))
                        for category in categories if isinstance(categories, list) else []:
                            if category not in merged_categories:
                                merged_categories.append(category)
                        meta = {"publisher": publisher or prior_meta.get("publisher", ""),
                                "description": description, "snap_section": current_section,
                                "snap_sections": merged_sections, "screenshots": screenshots or prior_meta.get("screenshots", []),
                                "icon_url": icon_url or prior_meta.get("icon_url", ""),
                                "categories": merged_categories,
                                "license": item.get("license", prior_meta.get("license", "")),
                                "website": item.get("website", prior_meta.get("website", ""))}
                        icon_path = Window._snap_icon_path(name)
                        if not icon_path and meta["icon_url"]:
                            icon_path = Window._snap_cached_media(name, meta["icon_url"], "icon")
                        store_rows[name] = [name, version or (existing[1] if existing else ""),
                            "Installiert" if name in installed else "Nicht installiert",
                            summary, "snap", icon_path or (existing[5] if existing else ""), name, meta]
                        if len(store_rows) % 20 == 0:
                            report_count(len(store_rows))
                    pages += 1
            except Exception:
                continue
        # Public Store search may return packages for foreign CPU architectures.
        # Restrict those results to the names returned by this machine's snapd.
        if term:
            native_names = {
                str(item.get("name") or "").strip()
                for item in Window._snapd_store_find(search_term=term)
                if isinstance(item, dict) and item.get("name")
            }
            store_rows = {name: row for name, row in store_rows.items()
                          if name in native_names or name in installed}
            queried_any = bool(native_names) or queried_any
        api_ok = queried_any

        # Prefer snapd's own /v2/find response for category browsing. Unlike
        # `snap find` text output it includes the Store media array (icons/screenshots)
        # and returns only snaps supported by this host architecture.
        if category_browse:
            for current_section in section_values:
                if Window._snap_import_cancelled():
                    break
                for item in Window._snapd_store_find(section=current_section):
                    if Window._snap_import_cancelled():
                        break
                    if not isinstance(item, dict):
                        continue
                    name = str(item.get("name") or "").strip()
                    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", name):
                        continue
                    icon_url, screenshots = Window._snap_media_fields(item)
                    prior = store_rows.get(name)
                    prior_meta = prior[7] if prior and len(prior) > 7 and isinstance(prior[7], dict) else {}
                    sections = list(prior_meta.get("snap_sections", []))
                    if current_section not in sections:
                        sections.append(current_section)
                    publisher_obj = item.get("publisher") or {}
                    publisher = (publisher_obj.get("display-name") or publisher_obj.get("username") or "") if isinstance(publisher_obj, dict) else str(publisher_obj)
                    summary = str(item.get("summary") or item.get("description") or name)
                    meta = dict(prior_meta)
                    meta.update({"publisher": publisher or prior_meta.get("publisher", ""),
                                 "description": str(item.get("description") or summary),
                                 "snap_section": current_section, "snap_sections": sections,
                                 "icon_url": icon_url or prior_meta.get("icon_url", ""),
                                 "screenshots": screenshots or prior_meta.get("screenshots", []),
                                 "categories": item.get("categories") or prior_meta.get("categories", [])})
                    icon_path = Window._snap_icon_path(name)
                    if not icon_path and meta.get("icon_url"):
                        icon_path = Window._snap_cached_media(name, meta["icon_url"], "icon")
                    store_rows[name] = [name, str(item.get("version") or (prior[1] if prior else "")),
                        "Installiert" if name in installed else "Nicht installiert", summary,
                        "snap", icon_path or (prior[5] if prior else ""), name, meta]
            api_ok = api_ok or any(row[4] == "snap" for row in store_rows.values())
            report_count(len(store_rows))

        # Search through the local snapd Store endpoint as well. Unlike the
        # public global Store search API, /v2/find is evaluated for this host
        # and therefore excludes snaps that have no build for its architecture.
        elif term:
            for item in Window._snapd_store_find(search_term=term):
                if Window._snap_import_cancelled():
                    break
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or "").strip()
                if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", name):
                    continue
                icon_url, screenshots = Window._snap_media_fields(item)
                prior = store_rows.get(name)
                prior_meta = prior[7] if prior and len(prior) > 7 and isinstance(prior[7], dict) else {}
                publisher_obj = item.get("publisher") or {}
                publisher = (publisher_obj.get("display-name") or publisher_obj.get("username") or "") if isinstance(publisher_obj, dict) else str(publisher_obj)
                summary = str(item.get("summary") or item.get("description") or name)
                meta = dict(prior_meta)
                meta.update({"publisher": publisher or prior_meta.get("publisher", ""),
                             "description": str(item.get("description") or summary),
                             "icon_url": icon_url or prior_meta.get("icon_url", ""),
                             "screenshots": screenshots or prior_meta.get("screenshots", []),
                             "categories": item.get("categories") or prior_meta.get("categories", [])})
                icon_path = Window._snap_icon_path(name)
                if not icon_path and meta.get("icon_url"):
                    icon_path = Window._snap_cached_media(name, meta["icon_url"], "icon")
                store_rows[name] = [name, str(item.get("version") or (prior[1] if prior else "")),
                    "Installiert" if name in installed else "Nicht installiert", summary,
                    "snap", icon_path or (prior[5] if prior else ""), name, meta]
            api_ok = bool(store_rows)
            report_count(len(store_rows))

        # CLI is the established fallback and keeps the existing behavior on
        # systems where the public Store API/local snapd socket is unavailable.
        if not api_ok or category_browse:
            fallback_sections = section_values if not term else [""]
            if not fallback_sections:
                fallback_sections = [""]
            last_error = ""
            for current_section in fallback_sections:
                args = ["snap", "find"]
                if current_section:
                    args.append("--section=" + current_section)
                if term:
                    args.append(term)
                if Window._snap_import_cancelled():
                    break
                rc, output = query(args, 20)
                if rc != 0:
                    last_error = output.strip()
                    continue
                for line in output.splitlines():
                    stripped = line.strip()
                    if not stripped or stripped.lower().startswith(("name ", "no snaps")):
                        continue
                    fields = stripped.split(None, 4)
                    if len(fields) < 4:
                        continue
                    name = fields[0]
                    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", name):
                        continue
                    version = fields[1] if len(fields) > 1 else ""
                    publisher = fields[2] if len(fields) > 2 else ""
                    summary = fields[4] if len(fields) > 4 else name
                    prior = store_rows.get(name)
                    meta = prior[7] if prior and len(prior) > 7 and isinstance(prior[7], dict) else {}
                    sections = list(meta.get("snap_sections", []))
                    if current_section and current_section not in sections:
                        sections.append(current_section)
                    meta.update({"publisher": publisher or meta.get("publisher", ""),
                                 "description": summary, "snap_section": current_section,
                                 "snap_sections": sections, "screenshots": meta.get("screenshots", [])})
                    store_rows[name] = [name, version,
                        "Installiert" if name in installed else "Nicht installiert",
                        summary, "snap", Window._snap_icon_path(name), name, meta]
            if not store_rows and not installed:
                raise RuntimeError("Snap-Store-Suche fehlgeschlagen: " + (last_error or "keine Store-Ergebnisse"))

        # Vollständigerer Community-Katalog als zusätzliche Quelle: SnapUpdates
        # führt den Store-Katalog über paginierte Kategorieansichten. Die Daten
        # werden nur im Hintergrund geladen und lokal zwischengespeichert.
        if not term and not Window._snap_import_cancelled():
            try:
                community_rows = Window.collect_snapupdates_catalog(
                    retention_days, progress_callback=lambda count: report_count(max(len(store_rows), int(count)))
                )
                for community_row in community_rows:
                    if not isinstance(community_row, list) or len(community_row) < 8:
                        continue
                    community_name = str(community_row[0])
                    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", community_name):
                        continue
                    prior = store_rows.get(community_name)
                    if prior:
                        merged = list(prior)
                        merged_meta = dict(merged[7]) if len(merged) > 7 and isinstance(merged[7], dict) else {}
                        incoming_meta = community_row[7] if isinstance(community_row[7], dict) else {}
                        for key, value in incoming_meta.items():
                            if value and not merged_meta.get(key):
                                merged_meta[key] = value
                        merged[7] = merged_meta
                        if not merged[3] or merged[3] == community_name:
                            merged[3] = community_row[3]
                        if not merged[5] and merged_meta.get("icon_url"):
                            # Icons nicht massenhaft herunterladen; die URL wird
                            # gespeichert und erst bei Bedarf in der Detailansicht geladen.
                            merged[5] = ""
                        store_rows[community_name] = merged
                    else:
                        store_rows[community_name] = list(community_row)
            except Exception:
                pass

        for name in list(store_rows):
            store_rows[name] = apply_installed_state(store_rows[name])
        # Alle gefundenen Kandidaten (Store-Suche und Community-Katalog) werden
        # anhand der offiziellen Snapcraft-v2-channel-map für Track, Channel und
        # native Architektur geprüft. Stable wird niemals als Ersatz verwendet.
        candidate_rows = list(store_rows.values())
        if candidate_rows:
            channel_rows, checked_count, failed_count, enriched_master = Window._snap_rows_for_channel(
                candidate_rows, selected_channel, native_arch)
            # Der gemeinsame Master speichert jeden Kandidaten samt kompletter
            # channel-map. Auch bei einzelnen Netzwerkfehlern bleiben die
            # erfolgreich geladenen Metadaten erhalten und werden nachgeladen.
            if enriched_master:
                # Den vollständigen Master mit den offiziellen channel-maps sichern.
                # Anschließend alle vier Channel-Kataloge aus genau diesem Master
                # erzeugen; der aktuell ausgewählte Channel darf die übrigen nicht
                # auslassen.
                master_saved = _snap_cache_write(master_id, enriched_master)
                if master_saved:
                    for channel_name in ("latest/stable", "latest/candidate", "latest/beta", "latest/edge"):
                        channel_id = _snap_catalog_id(channel_name, native_arch)
                        derived_rows, _checked, _failed, _unchanged = Window._snap_rows_for_channel(
                            enriched_master, channel_name, native_arch, allow_network=False
                        )
                        _snap_cache_write(channel_id, derived_rows)
            store_rows = {str(row[0]): list(row) for row in channel_rows}
            report_count(len(store_rows))

        # Lokale Snaps nach dem Channel-Abgleich ergänzen: Dieser ersetzt
        # store_rows vollständig. Fehlende Store-Metadaten dürfen die lokale
        # Installiert-Liste nicht verhindern.
        for local_name, local_info in installed.items():
            if local_name not in store_rows:
                store_rows[local_name] = [
                    local_name, str(local_info.get("version", "")), "Installiert",
                    "Lokal installiertes Snap-Paket", "snap", "", local_name,
                    {"publisher": "", "description": "Lokal installiertes Snap-Paket",
                     "snap_section": "installed-local", "snap_sections": ["installed-local"],
                     "screenshots": [], "icon_url": "", "categories": [], "license": "",
                     "website": "", "local_inventory": True}
                ]

        # Persist accumulated results, not only the last search. This makes
        # discovered applications available offline until the configured expiry.
        rows = sorted((tuple(apply_installed_state(list(row))) for row in store_rows.values()), key=lambda row: str(row[0]).casefold())
        report_count(len(rows))
        if not term:
            _snap_cache_write(catalog_id, rows)
        if term:
            rows = [r for r in rows if term.casefold() in (str(r[0]) + " " + str(r[3]) + " " + str(r[6])).casefold()]
        return rows

    @staticmethod
    def _snap_cached_media(snap_name, url, kind="screenshot"):
        """Lädt Store-Bilder einmalig in den LunaPaket-Cache."""
        try:
            suffix = Path(urllib.parse.urlparse(url).path).suffix.lower()
            if suffix not in (".png", ".jpg", ".jpeg", ".webp", ".svg"):
                suffix = ".img"
            digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
            folder = Path.home() / ".cache" / "LunaPaket" / "snap-media" / re.sub(r"[^a-z0-9-]", "", snap_name.lower())
            folder.mkdir(parents=True, exist_ok=True)
            target = folder / (kind + "-" + digest + suffix)
            if target.is_file() and target.stat().st_size:
                return str(target)
            req = urllib.request.Request(url, headers={"User-Agent": "LunaPaket/0.1.45"})
            # Kurze Netzwerk-Timeouts halten das Beenden zuverlässig flott.
            # Icon-Worker prüfen zusätzlich vor und nach dem Request den Abbruch.
            current = QThread.currentThread()
            if current is not None and current.isInterruptionRequested():
                return ""
            with urllib.request.urlopen(req, timeout=4) as response:
                data = response.read(4 * 1024 * 1024)
                content_type = str(response.headers.get("Content-Type", "")).split(";", 1)[0].lower()
            if current is not None and current.isInterruptionRequested():
                return ""
            if suffix == ".img":
                suffix = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp",
                          "image/svg+xml": ".svg"}.get(content_type, ".img")
                target = folder / (kind + "-" + digest + suffix)
            if not data:
                return ""
            # Keine HTML-Fehlerseiten als vermeintliche Icons speichern.
            if kind == "icon":
                probe = data.lstrip()[:512].lower()
                valid_image = (data.startswith(b"\x89PNG\r\n\x1a\n") or
                               data.startswith(b"\xff\xd8\xff") or
                               data.startswith(b"RIFF") and data[8:12] == b"WEBP" or
                               b"<svg" in probe)
                if not valid_image:
                    return ""
            target.write_bytes(data)
            return str(target)
        except Exception:
            return ""

    def _catalog_activity_start(self, key, label):
        self.catalog_activity_bar.setRange(0, 0)
        self.catalog_activity_bar.setTextVisible(False)
        self._catalog_activity[key] = label
        self.catalog_activity_label.setText("  •  ".join(self._catalog_activity.values()))
        self.catalog_activity_panel.show()

    def _catalog_activity_update(self, key, label):
        if key in self._catalog_activity:
            self._catalog_activity[key] = label
            self.catalog_activity_label.setText("  •  ".join(self._catalog_activity.values()))

    def _catalog_activity_finish(self, key):
        self._catalog_activity.pop(key, None)
        if self._catalog_activity:
            self.catalog_activity_label.setText("  •  ".join(self._catalog_activity.values()))
        else:
            self.catalog_activity_panel.hide()

    def _main_progress_set(self, percent=None, message=None):
        """Spiegelt echten Paketmanager-Fortschritt in den einzigen Balken oben."""
        if not hasattr(self, "catalog_activity_bar"):
            return
        if percent is None:
            self.catalog_activity_bar.setRange(0, 0)
            self.catalog_activity_bar.setTextVisible(False)
        else:
            value = max(0, min(100, int(percent)))
            self.catalog_activity_bar.setRange(0, 100)
            self.catalog_activity_bar.setValue(value)
            self.catalog_activity_bar.setTextVisible(False)
            if message:
                self.catalog_activity_label.setText(f"{message} ({value}%)")
        if message and percent is None:
            self.catalog_activity_label.setText(message)
        self.catalog_activity_panel.show()

    def _update_progress_start(self, key, label):
        """Zeigt Update-Aktivität ausschließlich oben im Hauptfenster."""
        self._catalog_activity_start(key, label)
        self._main_progress_set(None, "  •  ".join(self._catalog_activity.values()))

    def _update_progress_finish(self, key):
        self._catalog_activity_finish(key)
        if not self._catalog_activity:
            self.catalog_activity_bar.setRange(0, 0)
            self.catalog_activity_bar.setTextVisible(False)
        else:
            self.catalog_activity_bar.setRange(0, 0)

    def snap_catalog_progress(self, current, total):
        """Zeigt den laufenden Snap-Katalogfortschritt unabhängig von der Ansicht."""
        label = (f"Snap-Katalog wird geladen – bisher {current:,} Anwendungen gefunden …"
                 if self.language == "de" else
                 f"Loading Snap catalog – {current:,} applications found so far …")
        self._catalog_activity_update("snap", label)
        """Zeigt die bisher ermittelte Anzahl eindeutiger Snap-Anwendungen."""
        self.status.setText(
            f"Snap-Katalog: bisher {current:,} Anwendungen gefunden …" if self.language == "de"
            else f"Snap catalog: {current:,} applications found so far …"
        )

    def load_snap_catalog(self, force_refresh=False):
        if self.snap_loading:
            # Ein Kanalwechsel während eines laufenden Imports benötigt
            # anschließend einen neuen Abruf mit dem dann ausgewählten Kanal.
            self.snap_reload_pending = True
            return
        if not shutil.which("snap"):
            self.snap_catalog=[]
            self.table.package_model.replace_rows([], self.flatpak_queue)
            self.status.setText("snapd ist nicht installiert. Bitte zuerst snapd installieren." if self.language == "de" else "snapd is not installed. Install snapd first.")
            return
        self.snap_loading=True
        self._catalog_activity_start(
            "snap",
            "Snap-Katalog wird heruntergeladen und eingelesen …" if self.language == "de"
            else "Downloading and reading Snap catalog …"
        )
        self.snap_reload_pending = False
        # Bei jedem vollständigen Laden ausschließlich den Cache des aktuell
        # gewählten Kanals anzeigen. Ein alter Stable-/APT-/Flathub-Bestand darf
        # niemals als Platzhalter in der neuen Ansicht stehen bleiben.
        term = "" if force_refresh else self.search.text().strip()
        if not term:
            try:
                selected_channel = str(self.snap_channel_combo.currentData() or "latest/stable")
                cached = _snap_cache_read(_snap_catalog_id(selected_channel, _native_debian_architecture()))
                self.snap_catalog = [tuple(row) for row in cached
                                     if isinstance(row, (list, tuple)) and len(row) >= 8]
                self.apply_table_filters()
                if self.snap_catalog:
                    self._preload_snap_catalog_icons()
                self._update_snap_channel_labels()
            except (OSError, ValueError, TypeError):
                self.snap_catalog = []
                self.apply_table_filters()
        self.status.setText("Snap-Katalog wird im Hintergrund aktualisiert …" if self.language == "de" else "Updating Snap catalog in the background …")
        self.catalog_progress_bar.show()
        # Eine erzwungene Aktualisierung muss immer den gesamten Katalog laden,
        # unabhängig vom zuletzt gewählten Suchbegriff oder Themenfilter.
        topic_row = -1 if force_refresh else self.topic_sidebar.currentRow()
        section=""
        if topic_row >= 0:
            topic_key=TOPIC_CATEGORIES[topic_row][0]
            # Offizielle Snap-Store-Sections (snap find --section).
            # Die LunaPaket-Themen werden wie bei GNOME Software auf diese
            # Sections abgebildet; es werden ausschließlich gültige IDs benutzt.
            section_map={
                "amateurfunk":"devices-and-iot|science",
                "network":"social|news-and-weather|utilities",
                "audio":"music-and-audio",
                "video":"photo-and-video|entertainment",
                "graphics":"art-and-design|photo-and-video",
                "programming":"development",
                "system":"utilities|server-and-cloud",
                "security":"security",
                "electronics":"devices-and-iot",
                "office":"productivity|books-and-reference|education",
                "games":"games",
                "science":"science|education"
            }
            section=section_map.get(topic_key, "")
        retention=int(self.settings.value("cache/snap_catalog_retention_days", 7))
        self.snap_job=FunctionJob(
            lambda progress: self.collect_snap_catalog(
                term, section, retention,
                str(self.snap_channel_combo.currentData() or "latest/stable"),
                force_refresh=force_refresh, progress_callback=progress
            ),
            with_progress=True
        )
        self.snap_job.progress.connect(self.snap_catalog_progress)
        def loaded(rows):
            self.snap_loading=False
            self._catalog_activity_finish("snap")
            self.catalog_progress_bar.hide()
            if hasattr(self, "snap_catalog_refresh_btn"):
                self.snap_catalog_refresh_btn.setEnabled(True)
            if isValid(getattr(self, "_settings_snap_refresh_button", None)):
                self._settings_snap_refresh_button.setEnabled(True)
            if self.snap_reload_pending and self.snap_mode:
                self.snap_reload_pending = False
                self.load_snap_catalog()
                return
            self.snap_catalog=rows
            if getattr(self, "_snap_first_rebuild_pending", False):
                # Der Snap-Worker hat erfolgreich abgeschlossen und sein Ergebnis
                # an diesen Callback übergeben. Genau hier den Einmal-Marker
                # sofort und ohne weitere Katalog-/Channel-Prüfungen dauerhaft
                # setzen. Der nächste Programmstart darf den Erstaufbau nicht
                # erneut starten.
                self._write_snap_rebuild_marker()
                self._snap_first_rebuild_pending = False
            elif force_refresh:
                self.catalog_progress_bar.hide()
            self._update_snap_channel_labels()
            self.status.setText(
                f"Snap-Katalog: {len(rows):,} Anwendungen geladen" if self.language == "de"
                else f"Snap catalog: {len(rows):,} applications loaded"
            )
            if not self.snap_mode: return
            self.apply_table_filters()
            if getattr(self, "_snap_installed_refresh_pending", False):
                # Ein ausstehender Abgleich gehört zum lokalen Installationsbestand,
                # nicht nur zur Ansicht "Installiert". Nach einer Installation
                # muss auch die Ansicht "Alle Anwendungen" sofort aktualisiert werden.
                self._snap_installed_refresh_pending = False
                QTimer.singleShot(0, self.refresh_snap_installed_view)
            # Symbole für den gesamten geladenen Katalog vorladen, nicht erst
            # dann, wenn eine Zeile beim Scrollen sichtbar wird.
            self._preload_snap_catalog_icons()
            post_action_message = getattr(self, "snap_post_action_message", "")
            if post_action_message:
                self.snap_post_action_message = ""
                self.status.setText(
                    (f"{post_action_message} Snap catalog refreshed: {len(rows)} applications loaded." if self.language == "en"
                     else f"{post_action_message} Snap-Katalog aktualisiert: {len(rows)} Anwendungen geladen.")
                )
            else:
                self.status.setText((f"{len(rows)} Snap applications loaded" if self.language == "en" else f"{len(rows)} Snap-Anwendungen geladen"))
        def failed(error):
            self.snap_loading=False
            self._catalog_activity_finish("snap")
            self.catalog_progress_bar.hide()
            if hasattr(self, "snap_catalog_refresh_btn"):
                self.snap_catalog_refresh_btn.setEnabled(True)
            if isValid(getattr(self, "_settings_snap_refresh_button", None)):
                self._settings_snap_refresh_button.setEnabled(True)
            if self.snap_reload_pending and self.snap_mode:
                self.snap_reload_pending = False
                self.load_snap_catalog()
                return
            if not self.snap_mode: return
            self.snap_catalog=[]
            if getattr(self, "_snap_first_rebuild_pending", False):
                self._snap_first_rebuild_pending = False
                self.catalog_progress_bar.hide()
            elif force_refresh:
                self.catalog_progress_bar.hide()
            self.table.package_model.replace_rows([], self.flatpak_queue)
            post_action_message = getattr(self, "snap_post_action_message", "")
            self.snap_post_action_message = ""
            prefix = (post_action_message + " Snap catalog refresh failed: ") if post_action_message and self.language == "en" else ((post_action_message + " Snap-Katalog-Aktualisierung fehlgeschlagen: ") if post_action_message else "Snap: ")
            self.status.setText(prefix + str(error))
        self.snap_job.result.connect(loaded)
        self.snap_job.failed.connect(failed)
        self.snap_job.start()

    def _snap_icon_cache_path(snap_name, url):
        """Gibt den deterministischen lokalen Cachepfad für ein Store-Icon zurück."""
        suffix = Path(urllib.parse.urlparse(str(url)).path).suffix.lower()
        if suffix not in (".png", ".jpg", ".jpeg", ".webp", ".svg"):
            suffix = ".img"
        digest = hashlib.sha256(str(url).encode("utf-8")).hexdigest()[:16]
        folder = Path.home() / ".cache" / "LunaPaket" / "snap-media" / re.sub(r"[^a-z0-9-]", "", str(snap_name).lower())
        expected = folder / ("icon-" + digest + suffix)
        if suffix == ".img" and not expected.is_file():
            matches = list(folder.glob("icon-" + digest + ".*"))
            if matches:
                return matches[0]
        return expected

    def _preload_snap_catalog_icons(self):
        """Startet nur das Laden der sichtbaren Symbole; kein Vollkatalog-Download."""
        if not getattr(self, "snap_mode", False) or not self.snap_catalog:
            return
        # Das frühere Vorladen sämtlicher Store-Bilder blockierte sichtbare
        # Symbole und ließ beim Schließen zahlreiche HTTP-Aufträge zurück.
        # Die regelmäßige Sichtbarkeitsprüfung lädt nun kleine, priorisierte
        # Portionen und legt jedes Bild sofort nach Fertigstellung in die UI.
        self._load_visible_snap_icons()

    def _load_visible_snap_icons(self):
        """Lädt nur sichtbare Snap-Icons in kleinen, abbrechbaren Portionen."""
        if not getattr(self, "snap_mode", False):
            return
        job = getattr(self, "_snap_icon_job", None)
        if job is not None and job.isRunning():
            return
        model = self.table.package_model
        if not model.visible_rows:
            return
        viewport = self.table.viewport().rect()
        top_index = self.table.indexAt(viewport.topLeft())
        bottom_index = self.table.indexAt(viewport.bottomLeft())
        if not top_index.isValid():
            return
        first = top_index.row()
        last = bottom_index.row() if bottom_index.isValid() else min(model.rowCount() - 1, first + 18)
        candidates = []
        for visible_row in range(max(0, first), min(model.rowCount() - 1, last) + 1):
            source_row = model.visible_rows[visible_row]
            if source_row in self._snap_icon_pending:
                continue
            row = model.rows[source_row]
            if len(row) <= 7 or (len(row) > 5 and row[5]):
                continue
            meta = row[7] if isinstance(row[7], dict) else {}
            url = str(meta.get("icon_url") or "")
            if not url.startswith(("https://", "http://")):
                continue
            cached = Window._snap_icon_cache_path(str(row[0]), url)
            if cached.is_file() and cached.stat().st_size:
                model.set_icon_path(source_row, str(cached))
                continue
            candidates.append((source_row, str(row[0]), url))
        if not candidates:
            return
        # Kleine Portion: schnelles Scrollen kann den nächsten sichtbaren
        # Bereich erreichen, ohne hinter hunderten Hintergrund-Downloads zu warten.
        candidates = candidates[:8]
        self._snap_icon_pending.update(item[0] for item in candidates)

        def fetch_icons(_progress, emit):
            results = []
            pool = ThreadPoolExecutor(max_workers=2)
            futures = {
                pool.submit(Window._snap_cached_media, name, url, "icon"): (source_row, name, url)
                for source_row, name, url in candidates
            }
            try:
                for future in as_completed(futures):
                    if QThread.currentThread().isInterruptionRequested():
                        for pending in futures:
                            pending.cancel()
                        break
                    source_row, name, url = futures[future]
                    try:
                        path = future.result()
                    except Exception:
                        path = ""
                    if path:
                        # Sofortige Einzelmeldung statt erst nach dem gesamten Batch.
                        emit(json.dumps({"row": source_row, "name": name, "url": url, "path": path}))
                        results.append(source_row)
            finally:
                pool.shutdown(wait=True, cancel_futures=True)
            return results

        job = FunctionJob(fetch_icons, with_progress_detail_output=True)
        self._snap_icon_job = job

        def icon_loaded(payload):
            try:
                item = json.loads(payload)
                source_row = int(item.get("row", -1))
                # Nach Suche/Filterwechsel niemals ein Icon in eine fremde
                # Tabellenzeile schreiben.
                rows = self.table.package_model.rows
                if (0 <= source_row < len(rows) and str(rows[source_row][0]) == item.get("name")
                        and str((rows[source_row][7] or {}).get("icon_url", "")) == item.get("url")):
                    self.table.package_model.set_icon_path(source_row, item["path"])
            except Exception:
                pass

        def icons_done(_rows):
            self._snap_icon_pending.difference_update(item[0] for item in candidates)

        def icons_failed(_error):
            self._snap_icon_pending.difference_update(item[0] for item in candidates)

        job.output.connect(icon_loaded)
        job.result.connect(icons_done)
        job.failed.connect(icons_failed)
        job.start()

    def show_snap_details(self, snap_name):
        row = next((item for item in self.snap_catalog if item and item[0] == snap_name), None)
        self.details_title.setText("Snap application details" if self.language == "en" else "Snap-Anwendungsdetails")
        self.clear_flatpak_gallery()
        self.flatpak_gallery_scroll.setVisible(True)
        if not row:
            self.details.setPlainText("Keine Snap-Details für " + snap_name)
            return
        meta = row[7] if len(row) > 7 and isinstance(row[7], dict) else {}
        summary = row[3] or meta.get("description", "")
        installed_channel = str(meta.get("installed_channel") or "—")
        installed_version = str(meta.get("installed_version") or "—")
        fields = [("Snap", snap_name), ("Version", row[1] or "—"),
                  ("Installierte Version", installed_version), ("Installierter Kanal", installed_channel),
                  ("Status", row[2]), ("Quelle", "Snap Store / snapd"),
                  ("Herausgeber", meta.get("publisher") or "Keine Angabe im Store-Katalog"),
                  ("Lizenz", meta.get("license") or "Keine Angabe im Store-Katalog"),
                  ("Website", meta.get("website") or "Keine Angabe im Store-Katalog")]
        if self.language == "en":
            fields = [("Snap", snap_name), ("Version", row[1] or "—"),
                      ("Installed version", installed_version), ("Installed channel", installed_channel),
                      ("Status", "Installed" if row[2] == "Installiert" else "Not installed"),
                      ("Source", "Snap Store / snapd"),
                      ("Publisher", meta.get("publisher") or "Not provided in store catalog"),
                      ("License", meta.get("license") or "Not provided in store catalog"),
                      ("Website", meta.get("website") or "Not provided in store catalog")]
        safe = lambda value: html.escape(str(value or ""))
        fields_html = "".join(f"<tr><td><b>{safe(k)}</b></td><td>{safe(v)}</td></tr>" for k, v in fields)
        description = meta.get("description") or summary
        self.details.setHtml("<html><body style='font-family:sans-serif;color:#e8e8ee;'>"
            f"<h2 style='color:#b99aff;'>{safe(snap_name)}</h2><table cellpadding='5'>{fields_html}</table>"
            f"<hr><h3 style='color:#b99aff;'>{'Description' if self.language == 'en' else 'Beschreibung'}</h3>"
            f"<p>{safe(description)}</p></body></html>")
        shots = meta.get("screenshots", [])
        if not shots:
            label = ("The Snap Store did not return screenshots for this application."
                     if self.language == "en" else
                     "Für diese Anwendung wurden vom Snap Store keine Screenshots geliefert.")
            self.flatpak_gallery_layout.addWidget(QLabel(label))
            return
        if not hasattr(self, "snap_image_jobs"):
            self.snap_image_jobs = []
        for image_url, caption in shots[:6]:
            tile = QWidget()
            tile_layout = QVBoxLayout(tile)
            tile_layout.setContentsMargins(4, 4, 4, 4)
            preview = QLabel("Bild wird geladen …" if self.language == "de" else "Loading image …")
            preview.setAlignment(Qt.AlignCenter)
            preview.setMinimumSize(220, 145)
            preview.setMaximumSize(360, 190)
            preview.setStyleSheet("background:#20212a;border:1px solid #484858;border-radius:5px;padding:4px;")
            tile_layout.addWidget(preview)
            self.flatpak_gallery_layout.addWidget(tile)
            job = FunctionJob(lambda u=image_url, n=snap_name: Window._snap_cached_media(n, u, "screenshot"))
            def image_loaded(path, target=preview, selected=snap_name):
                if not path or not isValid(target) or not self.snap_mode or self.selected_flatpak_id() != selected:
                    if isValid(target): target.setText("Bild nicht verfügbar" if self.language == "de" else "Image unavailable")
                    return
                pixmap = QPixmap(path)
                if not pixmap.isNull():
                    target.setPixmap(pixmap.scaled(340, 180, Qt.KeepAspectRatio, Qt.SmoothTransformation))
                else:
                    target.setText("Bildformat nicht unterstützt" if self.language == "de" else "Unsupported image format")
            job.result.connect(image_loaded)
            job.failed.connect(lambda _e, target=preview: target.setText("Bild nicht verfügbar" if self.language == "de" else "Image unavailable") if isValid(target) else None)
            self.snap_image_jobs.append(job)
            job.start()

    def _enable_settings_refresh_button(self, source):
        attr = "_settings_snap_refresh_button" if source == "snap" else "_settings_flatpak_refresh_button"
        button = getattr(self, attr, None)
        if button is not None and isValid(button):
            button.setEnabled(True)

    def refresh_snap_catalog(self):
        if self.snap_loading:
            return
        self.snap_catalog_refresh_btn.setEnabled(False)
        if isValid(getattr(self, "_settings_snap_refresh_button", None)):
            self._settings_snap_refresh_button.setEnabled(False)
        self.status.setText("Snap-Katalog wird vollständig aktualisiert …" if self.language == "de" else "Refreshing the complete Snap catalog …")
        self.catalog_progress_bar.show()
        self.snap_post_action_message = "Manuelle Aktualisierung abgeschlossen." if self.language == "de" else "Manual refresh completed."
        self.load_snap_catalog(force_refresh=True)

    def refresh_flatpak_catalog(self):
        if self.flatpak_loading:
            return
        self.flatpak_catalog_refresh_btn.setEnabled(False)
        if isValid(getattr(self, "_settings_flatpak_refresh_button", None)):
            self._settings_flatpak_refresh_button.setEnabled(False)
        self.status.setText("Flathub-Katalog wird manuell aktualisiert …" if self.language == "de" else "Refreshing Flathub catalog …")
        self.catalog_progress_bar.show()
        cache_file = Path.home() / ".cache" / "LunaPaket" / f"flathub_catalog_{_native_flatpak_architecture()}.json"
        try:
            if cache_file.exists():
                cache_file.unlink()
        except OSError as exc:
            self.flatpak_catalog_refresh_btn.setEnabled(True)
            if isValid(getattr(self, "_settings_flatpak_refresh_button", None)):
                self._settings_flatpak_refresh_button.setEnabled(True)
            self.catalog_progress_bar.hide()
            self.status.setText("Flathub-Cache konnte nicht erneuert werden: " + str(exc))
            return
        self.flatpak_post_action_message = "Manuelle Aktualisierung abgeschlossen." if self.language == "de" else "Manual refresh completed."
        self.flatpak_loading = False
        self.load_flatpak_catalog(preload=False, force_refresh=True)
        job = getattr(self, "flatpak_job", None)
        if job is not None:
            job.result.connect(lambda _rows: (self.flatpak_catalog_refresh_btn.setEnabled(True), self._enable_settings_refresh_button("flatpak"), self.catalog_progress_bar.hide()))
            job.failed.connect(lambda _error: (self.flatpak_catalog_refresh_btn.setEnabled(True), self._enable_settings_refresh_button("flatpak"), self.catalog_progress_bar.hide()))

    def check_snap_updates(self):
        english=self.language=="en"
        if not shutil.which("snap"):
            QMessageBox.warning(self, "Snap", "snapd is not installed." if english else "snapd ist nicht installiert.")
            return
        self.snap_update_btn.setEnabled(False)
        self._update_progress_start("snap_updates", "Checking Snap updates …" if english else "Snap-Updates werden gesucht …")
        self.status.setText("Checking Snap updates …" if english else "Snap-Updates werden gesucht …")
        def scan():
            proc=subprocess.run(["snap", "refresh", "--list"], text=True, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, timeout=90, stdin=subprocess.DEVNULL)
            if proc.returncode != 0:
                raise RuntimeError(proc.stdout.strip())
            updates=[]
            table_started=False
            for line in proc.stdout.splitlines():
                fields=line.split()
                if not fields:
                    continue
                # snapd kann vor/nach der Tabelle Warnungen ausgeben. Nur
                # Zeilen hinter dem echten Tabellenkopf auswerten.
                if len(fields)>=3 and fields[0].lower()=="name" and fields[1].lower()=="version" and fields[2].lower()=="rev":
                    table_started=True
                    continue
                if not table_started or len(fields)<3:
                    continue
                name, version, revision = fields[0], fields[1], fields[2]
                # Snap-Namen bestehen aus Kleinbuchstaben, Ziffern und Bindestrichen.
                # Warntexte wie "WARNING: There ..." dürfen nie als Paket gelten.
                if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", name):
                    continue
                if not revision.isdigit():
                    continue
                updates.append((name, version))
            return sorted(set(updates))
        self.snap_update_scan_job=FunctionJob(scan)
        def ready(updates):
            self._update_progress_finish("snap_updates")
            self.snap_update_btn.setEnabled(True)
            if not updates:
                self.status.setText("Keine Snap-Updates verfügbar." if not english else "No Snap updates available.")
                QMessageBox.information(self, "Snap", "Alle installierten Snaps sind aktuell." if not english else "All installed Snaps are up to date.")
                return
            dlg=QDialog(self); dlg.setWindowTitle("Verfügbare Snap-Updates" if not english else "Available Snap updates"); dlg.resize(560,440)
            layout=QVBoxLayout(dlg); layout.addWidget(QLabel(f"{len(updates)} Snap-Updates verfügbar." if not english else f"{len(updates)} Snap updates available."))
            select_all=QCheckBox("Alle auswählen" if not english else "Select all"); select_all.setChecked(True); layout.addWidget(select_all)
            scroll=QScrollArea(); scroll.setWidgetResizable(True); content=QWidget(); box=QVBoxLayout(content); checks=[]
            for name,version in updates:
                check=QCheckBox(f"{name}  ·  {version}"); check.setChecked(True); check.setProperty("snap_name",name); checks.append(check); box.addWidget(check)
            box.addStretch(1); scroll.setWidget(content); layout.addWidget(scroll,1)
            select_all.toggled.connect(lambda checked:[item.setChecked(checked) for item in checks])
            buttons=QDialogButtonBox(); selected_btn=buttons.addButton("Ausgewählte aktualisieren" if not english else "Update selected", QDialogButtonBox.AcceptRole); all_btn=buttons.addButton("Alle aktualisieren" if not english else "Update all", QDialogButtonBox.ActionRole); close_btn=buttons.addButton(QDialogButtonBox.Close); close_btn.setText("Schließen" if not english else "Close"); close_btn.clicked.connect(dlg.reject); layout.addWidget(buttons)
            def run_updates(all_items=False):
                names=[name for name,_version in updates] if all_items else [str(item.property("snap_name")) for item in checks if item.isChecked()]
                if not names:
                    QMessageBox.information(dlg,"Snap","Bitte mindestens ein Update auswählen." if not english else "Select at least one update."); return
                confirm = QMessageBox(dlg)
                confirm.setIcon(QMessageBox.Question)
                confirm.setWindowTitle("Snap")
                confirm.setText(f"{len(names)} Snap(s) aktualisieren?" if not english else f"Update {len(names)} Snap(s)?")
                yes_button = confirm.addButton("Ja" if not english else "Yes", QMessageBox.YesRole)
                no_button = confirm.addButton("Nein" if not english else "No", QMessageBox.NoRole)
                confirm.setDefaultButton(no_button)
                confirm.exec()
                if confirm.clickedButton() is not yes_button:
                    return
                dlg.accept(); self.set_busy(True); self.snap_update_btn.setEnabled(False)
                self._update_progress_start("snap_update_install", "Installing Snap updates …" if english else "Snap-Updates werden installiert …")
                def update(report, emit_output):
                    results=[]
                    total = len(names)
                    for index, name in enumerate(names, 1):
                        report(index - 1, total, name)
                        chunks=[]
                        try:
                            def capture(line):
                                chunks.append(line)
                                emit_output(line)
                            channel = str(self.snap_channel_combo.currentData() or "latest/stable")
                            def snap_progress(percent, detail):
                                if percent is None:
                                    report(-1, total, f"{name}: {detail}")
                                else:
                                    report((index - 1) * 100 + percent, total * 100, f"{name}: {detail}")
                            rc=run_snap_command_live(["snap", "refresh", name, "--channel=" + channel], capture,
                                                     timeout=1800, progress_callback=snap_progress)
                        except Exception as error:
                            rc=1
                            chunks.append(str(error))
                            emit_output(str(error))
                        results.append((name, rc, "\n".join(chunks)))
                        report(index, total, name)
                    return results
                progress = ActionProgressDialog(self, "Snap-Updates installieren" if not english else "Install Snap updates",
                                                "Snap-Updates werden installiert. Bitte warten …" if not english else "Snap updates are being installed. Please wait …",
                                                english=english, settings=self.settings, setting_key="progress/auto_close_after_success")
                # Echte snapd-Taskfortschritte statt künstlichem Zeilenzähler.
                progress.progress.setRange(0, 0)
                progress.close_button.setText("Installation läuft …" if not english else "Installation in progress …")
                self.snap_update_job=FunctionJob(update, with_progress_detail_output=True)
                self.snap_update_job.output.connect(progress.append_output)
                def update_progress(done, total, message):
                    if done < 0 or total <= 0:
                        progress.set_progress(None, message)
                    else:
                        progress.set_progress(max(0, min(99, int(done * 100 / total))), message)
                self.snap_update_job.progress_detail.connect(update_progress)
                def updated(results):
                    self._update_progress_finish("snap_update_install")
                    self.set_busy(False); self.snap_update_btn.setEnabled(True)
                    output = "\n\n".join(out.strip() or f"{name}: exit {rc}" for name,rc,out in results)
                    self.details.setPlainText(output)
                    failures=[name for name,rc,out in results if rc]
                    progress.progress.setRange(0, 100)
                    progress.finish(1 if failures else 0)
                    self.status.setText(("Fehler bei: " if not english else "Failed: ")+", ".join(failures) if failures else ("Snap-Updates abgeschlossen." if not english else "Snap updates completed."))
                    if any(rc == 0 for _name, rc, _output in results):
                        self._schedule_post_install_update_check()
                    self.load_snap_catalog()
                def update_failed(error):
                    self._update_progress_finish("snap_update_install")
                    self.set_busy(False); self.snap_update_btn.setEnabled(True)
                    progress.progress.setRange(0, 100); progress.append_output(str(error)); progress.finish(1)
                self.snap_update_job.result.connect(updated)
                self.snap_update_job.failed.connect(update_failed)
                # Erst den Dialog-Ereigniskreislauf öffnen, dann den Worker
                # starten. So ist das Fenster sichtbar, bevor Snap-Ausgaben
                # oder Fortschrittssignale eintreffen.
                QTimer.singleShot(0, lambda job=self.snap_update_job: job.start())
                progress.exec()
            selected_btn.clicked.connect(lambda:run_updates(False)); all_btn.clicked.connect(lambda:run_updates(True)); dlg.exec()
            # Der Update-Dialog darf nach dem Schließen nicht die Paketanzahl
            # mit der Anzahl der zuvor gefundenen Updates überschreiben.
            # Nach einer Installation aktualisiert load_snap_catalog() die
            # Anzeige nochmals mit dem frisch geladenen Katalog.
            if self.snap_catalog:
                self.status.setText(
                    f"{len(self.snap_catalog)} Snap-Anwendungen geladen"
                    if not english else
                    f"{len(self.snap_catalog)} Snap applications loaded"
                )
        self.snap_update_scan_job.result.connect(ready)
        def snap_scan_failed(error):
            self._update_progress_finish("snap_updates")
            self.snap_update_btn.setEnabled(True)
            self.status.setText(("Snap update check failed: " if english else "Snap-Updateprüfung fehlgeschlagen: ") + str(error))
        self.snap_update_scan_job.failed.connect(snap_scan_failed)
        self.snap_update_scan_job.start()

    @staticmethod
    def collect_flatpak_catalog(retention_days=7):
        """Load Flathub from a fresh local cache, otherwise refresh it in the background."""
        if not shutil.which("flatpak"):
            raise RuntimeError("Flatpak is not installed / Flatpak ist nicht installiert.")

        def flatpak_query(args, timeout=35):
            try:
                proc = subprocess.run(args, text=True, stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, timeout=timeout,
                                      stdin=subprocess.DEVNULL,
                                      env={**os.environ, "GIO_USE_VFS": "local"})
                return proc.returncode, proc.stdout
            except subprocess.TimeoutExpired:
                return 124, "Flatpak query timed out / Flatpak-Abfrage hat zu lange gedauert"
            except Exception as exc:
                return 1, str(exc)

        # Query only refs built for the host architecture. Flatpak uses
        # aarch64/x86_64 (not Debian's arm64/amd64 spelling).
        flatpak_arch = _native_flatpak_architecture()
        rc, out = flatpak_query(["flatpak", "list", "--app", f"--arch={flatpak_arch}",
                                 "--columns=application,version"], 15)
        installed = {}
        if rc == 0:
            for line in out.splitlines():
                parts = re.split(r"\s+", line.strip(), maxsplit=1)
                if parts and parts[0].strip():
                    installed[parts[0].strip()] = parts[1].strip() if len(parts) > 1 else ""
        # Flatpak-Laufzeitumgebungen sind keine Apps und werden von --app
        # absichtlich nicht geliefert. Separat erfassen, damit sie optional
        # unter Installiert sichtbar gemacht werden können.
        installed_runtimes = {}
        runtime_rc, runtime_out = flatpak_query(
            ["flatpak", "list", "--runtime", f"--arch={flatpak_arch}", "--columns=application,version"], 15
        )
        if runtime_rc == 0:
            for line in runtime_out.splitlines():
                parts = re.split(r"\s+", line.strip(), maxsplit=1)
                if parts and parts[0].strip():
                    installed_runtimes[parts[0].strip()] = parts[1].strip() if len(parts) > 1 else ""

        def append_runtime_rows(rows):
            known = {str(row[0]) for row in rows if isinstance(row, (list, tuple)) and row}
            for runtime_id, runtime_version in installed_runtimes.items():
                if runtime_id in known:
                    continue
                meta = {"system_component": True, "flatpak_runtime": True,
                        "name": runtime_id, "summary": "Installierte Flatpak-Laufzeitumgebung"}
                rows.append((runtime_id, runtime_version, "Installiert",
                             "Installierte Flatpak-Laufzeitumgebung", "flathub-runtime", "",
                             runtime_id, meta))
            return rows

        cache_file = Path.home() / ".cache" / "LunaPaket" / f"flathub_catalog_{flatpak_arch}.json"
        try:
            cache_fresh = (
                cache_file.is_file()
                and (retention_days == 0
                     or time.time() - cache_file.stat().st_mtime < retention_days * 86400)
            )
            if cache_fresh:
                cached_rows = json.loads(cache_file.read_text(encoding="utf-8"))
                if isinstance(cached_rows, list):
                    # Icon-Dateien können sich nach Flatpak-Installationen,
                    # -Entfernungen oder AppStream-Aktualisierungen ändern.
                    # Deshalb niemals alte Icon-Pfade blind aus dem JSON-Cache
                    # übernehmen, sondern den lokalen AppStream-Iconbestand
                    # bei jedem Katalogladen erneut indizieren.
                    current_icon_index = Window._flatpak_icon_index()
                    current_appstream = Window._read_flatpak_appstream_metadata()
                    refreshed_rows = []
                    for row in cached_rows:
                        if not isinstance(row, list) or len(row) < 8:
                            continue
                        row = list(row)
                        meta = dict(row[7]) if isinstance(row[7], dict) else {}
                        is_runtime = bool(meta.get("flatpak_runtime"))
                        row[2] = "Installiert" if (row[0] in (installed_runtimes if is_runtime else installed)) else "Nicht installiert"
                        row[5] = current_icon_index.get(row[0], "")
                        fresh_meta = current_appstream.get(row[0], {})
                        if fresh_meta:
                            # Neue AppStream-Sprachvarianten auch in bereits
                            # vorhandene Katalog-Caches übernehmen.
                            meta.update(fresh_meta)
                            if len(row) > 3:
                                row[3] = fresh_meta.get("summary") or row[3]
                            if len(row) > 6:
                                row[6] = fresh_meta.get("name") or row[6]
                        meta["installed_scopes"] = []
                        row[7] = meta
                        refreshed_rows.append(tuple(row))
                    if refreshed_rows:
                        return append_runtime_rows(refreshed_rows)
        except (OSError, ValueError, TypeError):
            pass

        rc, out = flatpak_query(["flatpak", "remote-ls", "--app", f"--arch={flatpak_arch}",
                                 "--columns=application,version", "flathub"], 40)
        remote_rows = {}
        if rc == 0:
            for line in out.splitlines():
                parts = re.split(r"\s+", line.strip(), maxsplit=1)
                if parts and parts[0].strip():
                    remote_rows[parts[0].strip()] = parts[1].strip() if len(parts) > 1 else ""
        elif not installed:
            raise RuntimeError("Flathub catalog could not be loaded / Flathub-Katalog konnte nicht geladen werden: " + out)

        for app_id, values in installed.items():
            remote_rows.setdefault(app_id, values)

        # Inspect local configuration, not the network, to select the installation scope.
        rc, remote_output = flatpak_query(["flatpak", "remotes", "--columns=name,options"], 10)
        remote_scope = "--user"
        if rc == 0:
            for line in remote_output.splitlines():
                fields = line.split("\t")
                if fields and fields[0].strip() == "flathub":
                    remote_scope = "--user" if len(fields) > 1 and "user" in fields[1].lower() else "--system"
                    break

        appstream_metadata = Window._read_flatpak_appstream_metadata()
        icon_index = Window._flatpak_icon_index()
        rows = []
        for app_id, version in sorted(remote_rows.items(), key=lambda x: (
                str(appstream_metadata.get(x[0], {}).get("name") or x[0]).casefold())):
            is_installed = app_id in installed
            meta = dict(appstream_metadata.get(app_id, {}))
            name = meta.get("name") or app_id
            description = meta.get("summary") or name
            meta["remote_scope"] = remote_scope
            meta["installed_scopes"] = []  # resolved before uninstall if necessary
            rows.append((app_id, version, "Installiert" if is_installed else "Nicht installiert",
                         description, "flathub", icon_index.get(app_id, ""), name, meta))
        rows = append_runtime_rows(rows)
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            temporary = cache_file.with_suffix(".json.tmp")
            temporary.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
            temporary.replace(cache_file)
        except OSError:
            pass
        return rows

    def load_flatpak_catalog(self, preload=False, force_refresh=False):
        # Nach Installationen/Entfernungen muss der vorhandene Tabellenkatalog
        # ausdrücklich neu eingelesen werden. Ein gefüllter Cache darf diesen
        # Statusabgleich nicht blockieren. Laufende Abfragen bleiben geschützt.
        if self.flatpak_loading:
            return
        if self.flatpak_catalog and not force_refresh:
            return
        self.flatpak_loading = True
        self._catalog_activity_start(
            "flathub",
            "Flathub-Katalog wird heruntergeladen und eingelesen …" if self.language == "de"
            else "Downloading and reading Flathub catalog …"
        )
        self.catalog_progress_bar.show()
        if self.flatpak_mode and not self.snap_mode:
            self.status.setText(
                "Flathub-Katalog wird im Hintergrund geladen …" if self.language == "de"
                else "Flathub catalog is loading in the background …"
            )
        retention_days = int(self.settings.value("cache/flathub_catalog_retention_days", 7))
        self.flatpak_job = FunctionJob(lambda: self.collect_flatpak_catalog(retention_days))
        self.flatpak_job.result.connect(self.flatpak_catalog_loaded)
        self.flatpak_job.failed.connect(self.flatpak_catalog_failed)
        self.flatpak_job.start()

    def flatpak_catalog_loaded(self, rows):
        self.flatpak_loading = False
        self._catalog_activity_finish("flathub")
        self.catalog_progress_bar.hide()
        if hasattr(self, "flatpak_catalog_refresh_btn"):
            self.flatpak_catalog_refresh_btn.setEnabled(True)
        self.flatpak_catalog = rows
        # Ergebnisse dürfen im Hintergrund gespeichert werden, aber nur die
        # aktive Flathub-Ansicht darf das gemeinsame Tabellenmodell aktualisieren.
        if not self.flatpak_mode or self.snap_mode:
            return
        self.apply_table_filters()
        if not self.table.currentIndex().isValid():
            self.details_title.setText("Application details" if self.language == "en" else "Anwendungsdetails")
            self.details.setPlainText(
                "Select an application from the list. App information will appear here."
                if self.language == "en" else
                "Wähle eine Anwendung aus der Liste aus. Die App-Informationen erscheinen hier."
            )
        post_action = getattr(self, "flatpak_post_action_message", None)
        if post_action:
            self.status.setText(
                post_action + (f" Flathub catalog updated ({len(rows)} applications)." if self.language == "en"
                               else f" Flathub-Katalog aktualisiert ({len(rows)} Anwendungen).")
            )
            self.flatpak_post_action_message = None
        else:
            self.status.setText(
                f"{len(rows)} Flatpak applications found · Flathub" if self.language == "en"
                else f"{len(rows)} Flatpak-Anwendungen gefunden · Flathub")

    def flatpak_catalog_failed(self, error):
        self.flatpak_loading = False
        self._catalog_activity_finish("flathub")
        self.catalog_progress_bar.hide()
        if hasattr(self, "flatpak_catalog_refresh_btn"):
            self.flatpak_catalog_refresh_btn.setEnabled(True)
        if not self.flatpak_mode or self.snap_mode:
            return
        self.table.package_model.replace_rows([], {})
        self._table_mode = "flatpak"
        post_action = getattr(self, "flatpak_post_action_message", None)
        if post_action:
            self.status.setText(post_action + (" Flathub catalog refresh failed: " if self.language == "en" else " Flathub-Katalog konnte nicht aktualisiert werden: ") + str(error))
            self.flatpak_post_action_message = None
        else:
            self.status.setText("Flathub: " + str(error))

    def queue_flatpak_action(self, app_id, action):
        if action is None:
            self.flatpak_queue.pop(app_id, None)
        else:
            self.flatpak_queue[app_id] = action
        self.update_queue_label()
        self.apply_table_filters()

    def selected_flatpak_id(self):
        index = self.table.currentIndex()
        if not index.isValid():
            return None
        return str(self.table.package_model.data(index, Qt.UserRole) or "")

    def install_selected_flatpak(self):
        app_id = self.selected_flatpak_id()
        if not app_id:
            QMessageBox.information(
                self, "Flathub",
                "Please select an application first." if self.language == "en"
                else "Bitte zuerst eine Anwendung auswählen."
            )
            return
        self.status.setText(f"{app_id} wird installiert …")
        self.set_busy(True)
        self.flatpak_action_job = FunctionJob(lambda: cmd(self._flatpak_command_for_action(app_id, "install")))
        def finished(result):
            rc, output = result
            self.set_busy(False)
            self.details.setPlainText(output)
            if rc == 0:
                self.load_flatpak_catalog()
            else:
                self.status.setText(
                    "Flatpak installation failed." if self.language == "en"
                    else "Flatpak-Installation fehlgeschlagen."
                )
        self.flatpak_action_job.result.connect(finished)
        self.flatpak_action_job.failed.connect(
            lambda e: (
                self.set_busy(False),
                self.status.setText(("Flatpak error: " if self.language == "en" else "Flatpak-Fehler: ") + str(e))
            )
        )
        self.flatpak_action_job.start()

    def remove_selected_flatpak(self):
        app_id = self.selected_flatpak_id()
        if not app_id:
            QMessageBox.information(self, "Flathub", "Bitte zuerst eine Anwendung auswählen.")
            return
        answer = QMessageBox.question(
            self,
            "Remove Flatpak application" if self.language == "en" else "Flatpak entfernen",
            (f"Really remove {app_id}?" if self.language == "en" else f"{app_id} wirklich entfernen?"),
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        )
        if answer != QMessageBox.Yes:
            return
        self.set_busy(True)
        self.flatpak_action_job = FunctionJob(lambda: cmd(self._flatpak_command_for_action(app_id, "remove")))
        def finished(result):
            rc, output = result
            self.set_busy(False)
            self.details.setPlainText(output)
            if rc == 0:
                self.load_flatpak_catalog()
            else:
                self.status.setText(
                    "Flatpak removal failed." if self.language == "en"
                    else "Flatpak-Deinstallation fehlgeschlagen."
                )
        self.flatpak_action_job.result.connect(finished)
        self.flatpak_action_job.failed.connect(lambda e: (self.set_busy(False), self.status.setText("Flatpak-Fehler: " + str(e))))
        self.flatpak_action_job.start()

    def rows(self, data):
        # Ein Modell-Reset übernimmt den gesamten APT-Katalog in einem Schritt.
        # Qt erzeugt keine individuellen Items für jede sichtbare Tabellenzelle.
        self._table_mode = "apt"
        self._rows_generation = getattr(self, "_rows_generation", 0) + 1
        if not hasattr(self, "_apt_icon_index"):
            self._apt_icon_index = None
        self.table.setUpdatesEnabled(False)
        self.table.package_model.replace_rows(data, self.queue)
        self.table.setUpdatesEnabled(True)
        self._table_catalog_ready = True
        self.apply_table_filters()
        count=len(data)
        self.status.setText((f"{count} packages loaded · Categories are filtered without reloading" if self.language == "en" else f"{count} Pakete vollständig geladen · Kategorien werden ohne Neuladen gefiltert"))

    def checkbox_changed(self, item):
        # Checkbox-Änderungen, die durch mark()/refresh_checkbox() ausgelöst
        # werden, dürfen die ausdrücklich gewählte Aktion (insbesondere purge)
        # nicht als normales remove zurück in die Vormerkliste schreiben.
        if getattr(self, "_syncing_queue_checkbox", False):
            return
        if item.column() != 0 or self.table.signalsBlocked():
            return
        name=item.data(Qt.UserRole)
        if not name:
            return
        installed = bool(item.data(Qt.UserRole + 1))
        checked = item.checkState() == Qt.Checked
        if self.flatpak_mode:
            if checked and not installed:
                self.flatpak_queue[name] = "install"
            elif not checked and installed:
                self.flatpak_queue[name] = "remove"
            else:
                self.flatpak_queue.pop(name, None)
            self.update_queue_label()
            return
        # Checked means installed / installation requested; unchecked means absent / removal requested.
        if checked and not installed:
            self.queue[name] = "install"
        elif not checked and installed:
            self.queue[name] = "remove"
        else:
            self.queue.pop(name, None)
        self.update_queue_label()
        if getattr(self, "_table_catalog_ready", False):
            self.apply_row_filter(item.row())

    def installed(self):
        _,o=cmd(["dpkg-query","-W","-f=${binary:Package}\t${Version}\t${db:Status-Status}\t${binary:Summary}\n"])
        out=[]
        for x in o.splitlines():
            p=x.split("\t",3)
            if len(p)>=3 and p[2]=="installed": out.append((p[0],p[1],"Installiert",p[3] if len(p)>3 else ""))
        return out
    def load_installed(self):
        self.search_pkgs()
    def _base_sidebar_changed(self, row):
        if self._sidebar_sync or row < 0:
            return
        self._sidebar_sync = True
        self.topic_sidebar.setCurrentRow(-1)
        self._sidebar_sync = False
        self.sidebar_changed(row)

    def _topic_sidebar_changed(self, row):
        if self._sidebar_sync or row < 0:
            return
        self._sidebar_sync = True
        self.sidebar.setCurrentRow(-1)
        self._sidebar_sync = False
        if self.snap_mode:
            # Snap-Kategorien filtern immer den vollständigen lokalen Katalog.
            # Ein erneuter Store-Aufruf pro Kategorie würde nur eine Teilmenge
            # laden und anschließend die Zählung auf dieser Teilmenge basieren.
            self.apply_table_filters()
        else:
            self.sidebar_changed(6 + row)

    def refresh_snap_installed_view(self):
        """Liest den echten snapd-Bestand bei jedem Öffnen von 'Installiert' neu ein."""
        if not self.snap_mode or not shutil.which("snap"):
            return
        if getattr(self, "_snap_installed_refresh_running", False):
            self._snap_installed_refresh_pending = True
            return
        if self.snap_loading:
            self._snap_installed_refresh_pending = True
            return
        self._snap_installed_refresh_running = True
        channel = str(self.snap_channel_combo.currentData() or "latest/stable")
        catalog_id = _snap_catalog_id(channel, _native_debian_architecture())
        base_rows = [list(row) for row in self.snap_catalog if isinstance(row, (list, tuple)) and len(row) >= 8]
        if not base_rows:
            base_rows = [list(row) for row in _snap_cache_read(catalog_id) if isinstance(row, (list, tuple)) and len(row) >= 8]
        self.status.setText("Installierte Snaps werden direkt von snapd neu eingelesen …" if self.language == "de" else "Refreshing installed Snaps directly from snapd …")

        def read_and_reconcile():
            proc = subprocess.run(["snap", "list"], text=True, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                  timeout=20, check=False, env={**os.environ, "LC_ALL": "C"})
            if proc.returncode != 0:
                raise RuntimeError(proc.stdout.strip() or "snap list fehlgeschlagen")
            installed = {}
            header_seen = False
            for line in proc.stdout.splitlines():
                fields = line.split()
                if not fields:
                    continue
                if fields[0].lower() == "name" and len(fields) >= 3 and fields[1].lower() == "version":
                    header_seen = True
                    continue
                if not header_seen or len(fields) < 2:
                    continue
                name = fields[0].strip()
                if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name):
                    continue
                tracking = fields[3] if len(fields) >= 4 and "/" in fields[3] else "unbekannt"
                installed[name] = {"version": fields[1], "tracking": tracking}

            by_name = {str(row[0]): row for row in base_rows}
            for name, info in installed.items():
                if name not in by_name:
                    by_name[name] = [name, info["version"], "Installiert", "Lokal installiertes Snap-Paket",
                                     "snap", "", name, {"publisher": "", "description": "Lokal installiertes Snap-Paket",
                                     "snap_section": "installed-local", "snap_sections": ["installed-local"],
                                     "screenshots": [], "icon_url": "", "categories": [], "license": "", "website": "",
                                     "local_inventory": True}]
            rows = []
            for name, row in by_name.items():
                row = list(row)
                row[2] = "Installiert" if name in installed else "Nicht installiert"
                while len(row) < 8:
                    row.append({})
                meta = dict(row[7]) if isinstance(row[7], dict) else {}
                meta.pop("installed_version", None)
                meta.pop("installed_channel", None)
                if name in installed:
                    meta["installed_version"] = installed[name]["version"]
                    meta["installed_channel"] = installed[name]["tracking"]
                row[7] = meta
                rows.append(tuple(row))
            rows.sort(key=lambda row: str(row[0]).casefold())
            if not _snap_cache_write(catalog_id, rows):
                raise RuntimeError("Der aktualisierte Snap-Bestand konnte nicht im Cache gespeichert werden.")
            return rows

        self.snap_installed_refresh_job = FunctionJob(read_and_reconcile)
        def refreshed(rows):
            self._snap_installed_refresh_running = False
            self.snap_catalog = rows
            self.apply_table_filters()
            self.status.setText((f"Installierte Snaps aktualisiert: {sum(1 for row in rows if row[2] == 'Installiert')}" if self.language == "de" else f"Installed Snaps refreshed: {sum(1 for row in rows if row[2] == 'Installiert')}"))
            if getattr(self, "_snap_installed_refresh_pending", False):
                self._snap_installed_refresh_pending = False
                if self.snap_mode and self.sidebar.currentRow() == 1:
                    QTimer.singleShot(0, self.refresh_snap_installed_view)
        def refresh_failed(error):
            self._snap_installed_refresh_running = False
            self.status.setText(("Installierte Snaps konnten nicht aktualisiert werden: " if self.language == "de" else "Could not refresh installed Snaps: ") + str(error))
        self.snap_installed_refresh_job.result.connect(refreshed)
        self.snap_installed_refresh_job.failed.connect(refresh_failed)
        self.snap_installed_refresh_job.start()

    def sidebar_changed(self, _row):
        if self.flatpak_mode:
            if self.snap_mode:
                if _row == 3:
                    self.show_snap_cleanup_dialog()
                    self.sidebar.blockSignals(True); self.sidebar.setCurrentRow(2); self.sidebar.blockSignals(False)
                    return
                self.apply_table_filters()
                if _row == 1:
                    self.refresh_snap_installed_view()
                elif not self.snap_catalog and not self.snap_loading:
                    self.load_snap_catalog()
            else:
                if _row == 3:
                    self.show_flatpak_cleanup_dialog()
                    self.sidebar.blockSignals(True); self.sidebar.setCurrentRow(2); self.sidebar.blockSignals(False)
                self.apply_table_filters()
            return
        # Das Sammelkästchen ist ausschließlich im Bereich „Aufräumen“ sichtbar.
        self.cleanup_select_all.blockSignals(True)
        self.cleanup_select_all.setChecked(False)
        self.cleanup_select_all.blockSignals(False)
        self.cleanup_select_all.setVisible(_row == 3)
        # Kategorien werden direkt in der bereits geladenen Tabelle gefiltert.
        # Kein erneuter APT-/DPKG-Aufruf und kein erneuter Tabellenaufbau.
        if getattr(self, "_table_catalog_ready", False):
            self.apply_table_filters()
        else:
            self.search_pkgs()

    def toggle_all_cleanup_packages(self, checked):
        """Merkt alle APT-Autoremove-Kandidaten gesammelt zur Entfernung vor."""
        if self.catalog_cache is None:
            return
        candidates = set(self.catalog_cache.get("autoremove", set()))
        if not candidates:
            self.status.setText("Keine entbehrlichen Pakete gefunden.")
            return
        self.table.blockSignals(True)
        changed = 0
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item is None:
                continue
            name = str(item.data(Qt.UserRole) or "")
            if name.split(":", 1)[0] not in candidates:
                continue
            installed = bool(item.data(Qt.UserRole + 1))
            if not installed:
                continue
            if checked:
                item.setCheckState(Qt.Unchecked)
                self.queue[name] = "remove"
            else:
                item.setCheckState(Qt.Checked)
                if self.queue.get(name) == "remove":
                    self.queue.pop(name, None)
            changed += 1
        self.table.blockSignals(False)
        self.update_queue_label()
        self.status.setText(f"{changed} Aufräum-Pakete {'zur Entfernung vorgemerkt' if checked else 'aus der Vormerkung entfernt'}.")
    def choose_font_size(self):
        size, ok = QInputDialog.getInt(self, "Font size" if self.language == "en" else "Schriftgröße", "Font size in points:" if self.language == "en" else "Schriftgröße in Punkt:", self.font_size, 8, 24, 1)
        if ok:
            self.font_size = size
            self.settings.setValue("font_size", size)
            font = QApplication.font(); font.setPointSize(size); QApplication.setFont(font)
            # QSS-Schriftgrößen überschreiben die Qt-Anwendungsfont; Theme daher
            # mit der neuen Größe erneut anwenden.
            self.apply_theme()
            self.status.setText((f"Font size set to {size} pt" if self.language == "en" else f"Schriftgröße auf {size} pt gesetzt"))
    def search_pkgs(self):
        if getattr(self, "snap_mode", False):
            # Der Suchknopf muss exakt denselben Aktualisierungspfad auslösen
            # wie die Snap-Schaltfläche. set_package_mode("snap") setzt den
            # Themenfilter zurück, aktiviert "Alle Anwendungen" und startet
            # anschließend load_snap_catalog(), das den aktuellen Suchbegriff
            # direkt aus self.search übernimmt.
            self.set_package_mode("snap")
            return
        if getattr(self, "flatpak_mode", False):
            if self.flatpak_catalog:
                self.apply_table_filters()
            else:
                self.load_flatpak_catalog()
            return
        # Der Katalog wird genau einmal aufgebaut. Solange die erste
        # Tabellenbefüllung läuft, dürfen Filter-/Sidebar-Klicks keinen
        # weiteren APT-Lesejob starten.
        if self.catalog_cache is not None:
            if getattr(self, "_table_catalog_ready", False):
                self.apply_table_filters()
            # Während der initialen Tabellenbefüllung nur den aktuellen
            # Filterzustand merken; _fill_rows_chunk wendet ihn am Ende an.
            return
        if getattr(self, "_catalog_loading", False):
            return
        self._catalog_loading = True
        self.status.setText("Paketkatalog wird einmalig im Hintergrund geladen …")
        self.status.setText("Paketkatalog: 0 Pakete eingelesen …" if self.language != "en" else "Package catalog: 0 packages read …")
        self.search_job = FunctionJob(self.collect_catalog, with_progress=True)
        self.search_job.progress.connect(self.catalog_progress)
        self.search_job.result.connect(self.catalog_loaded)
        self.search_job.failed.connect(self.catalog_load_failed)
        self.search_job.start()

    def catalog_progress(self, current, total):
        """Zeigt den laufenden Katalogaufbau sichtbar im Statusbereich an."""
        if self.language == "en":
            self.status.setText(f"Reading package catalog: {current:,} / {total:,} packages …")
        else:
            self.status.setText(f"Paketkatalog wird eingelesen: {current:,} / {total:,} Pakete …")

    def apply_row_filter(self, row):
        """Aktualisiert den gefilterten Modellindex ohne tausende setRowHidden-Aufrufe."""
        self.apply_table_filters()

    def _current_sidebar_category(self):
        topic_row = self.topic_sidebar.currentRow()
        return 6 + topic_row if topic_row >= 0 else max(0, self.sidebar.currentRow())

    @staticmethod
    def _flatpak_appstream_category_ids(topic_key):
        """Nur eindeutige AppStream-Kategorien verwenden, keine Sammelbegriffe."""
        mapping = {
            "amateurfunk": {"hamradio"},
            "network": {"network", "webbrowser", "chat", "email", "instantmessaging",
                        "telephony", "ircclient", "feed", "news"},
            "audio": {"audio", "music", "audioplayer", "midi", "sequencer",
                      "synthesizer", "disc burning"},
            "video": {"video", "audiovideo", "videoplayer", "tv"},
            "graphics": {"graphics", "photography", "2dgraphics", "3dgraphics",
                         "vectorgraphics", "rastergraphics", "publishing"},
            "programming": {"development", "ide", "debugger", "building",
                            "profiling", "revisioncontrol"},
            "system": {"system", "settings", "utility", "filemanager",
                       "filesystem", "terminalemulator", "monitor"},
            "security": {"security", "encryption", "passwordmanager"},
            "electronics": {"electronics", "hamradio"},
            "office": {"office", "education", "wordprocessor", "spreadsheet",
                       "presentation", "calendar", "dictionary"},
            "games": {"game", "arcadegame", "boardgame", "cardgame",
                      "logicgame", "strategygame", "actiongame"},
            "science": {"science", "geography", "astronomy", "biology",
                        "chemistry", "math", "numericalanalysis"},
        }
        return mapping.get(topic_key, set())

    def _system_apps_filter_changed(self, checked):
        self.settings.setValue("packages/show_system_apps", bool(checked))
        self.apply_table_filters()

    @staticmethod
    def _is_system_snap_component(row):
        name = str(row[0] if row else "").strip().lower()
        meta = row[7] if len(row) > 7 and isinstance(row[7], dict) else {}
        # Snap-Bases, Desktop-Runtimes, Grafik-Stacks und technische System-Snaps.
        return bool(meta.get("system_component")) or (
            name in {"bare", "snapd", "gtk-common-themes"}
            or name.startswith(("core", "gnome-", "gnome-core", "mesa-", "kf6-core"))
        )

    def apply_table_filters(self):
        if self.flatpak_mode:
            term = self.search.text().strip().casefold()
            row_filter = self.sidebar.currentRow()
            topic_row = self.topic_sidebar.currentRow()
            rows = []
            active_catalog = self.snap_catalog if self.snap_mode else self.flatpak_catalog
            show_system = bool(self.show_system_apps.isChecked()) if hasattr(self, "show_system_apps") else False
            if hasattr(self, "show_system_apps"):
                self.show_system_apps.setVisible(row_filter == 1 and (self.snap_mode or self.flatpak_mode))
                self.show_system_apps.setText("Show system apps" if self.language == "en" else "System-Apps anzeigen")
                self.show_system_apps.setToolTip(
                    "Also show Snap system components and Flatpak runtimes" if self.language == "en"
                    else "Auch Snap-Systemkomponenten und Flatpak-Laufzeitumgebungen anzeigen"
                )
            snap_sections = {
                "amateurfunk": {"devices-and-iot", "science"}, "network": {"social", "utilities", "news-and-weather"},
                "audio": {"music-and-audio"}, "video": {"photo-and-video", "entertainment"},
                "graphics": {"art-and-design", "photo-and-video"}, "programming": {"development"},
                "system": {"utilities", "server-and-cloud"}, "security": {"security"},
                "electronics": {"devices-and-iot"}, "office": {"productivity", "education", "books-and-reference"},
                "games": {"games"}, "science": {"science", "education"},
            }
            for original_row in active_catalog:
                row = list(original_row)
                meta = row[7] if len(row) > 7 and isinstance(row[7], dict) else {}
                if len(row) > 6:
                    row[6] = self._flatpak_localized_value(meta, "name", self.language, row[6] or row[0])
                if len(row) > 3:
                    row[3] = self._flatpak_localized_value(meta, "summary", self.language, row[3])
                row = tuple(row)
                installed = row[2] == "Installiert"
                if row_filter == 1 and not installed:
                    continue
                if row_filter == 1 and installed and not show_system:
                    is_system = self._is_system_snap_component(row) if self.snap_mode else bool(meta.get("system_component") or meta.get("flatpak_runtime"))
                    if is_system:
                        continue
                if row_filter == 2 and installed:
                    continue
                searchable = " ".join(str(v) for v in row[:4]) + " " + str(row[6] if len(row) > 6 else row[0])
                searchable_folded = searchable.casefold()
                if term and term not in searchable_folded:
                    continue
                if self.snap_mode and row_filter == 1 and installed:
                    rows.append(row)
                    continue
                if topic_row >= 0:
                    topic_key, _label_de, _label_en, pattern = TOPIC_CATEGORIES[topic_row]
                    meta = row[7] if len(row) > 7 and isinstance(row[7], dict) else {}
                    appstream_categories = {
                        str(value).strip().casefold()
                        for value in meta.get("categories", [])
                        if str(value).strip()
                    }
                    # AppStream-Kategorien werden als vollständige IDs verglichen.
                    # Allgemeine Oberbegriffe wie "Science" oder "Engineering"
                    # dürfen nicht hunderte fachfremde Anwendungen einsortieren.
                    if self.snap_mode:
                        stored_sections = meta.get("snap_sections", [])
                        if not isinstance(stored_sections, list):
                            stored_sections = [str(meta.get("snap_section", ""))]
                        category_match = bool(set(str(v) for v in stored_sections) & snap_sections.get(topic_key, set()))
                        # Amateurfunk ist deutlich enger als die Snap-Sections
                        # devices-and-iot/science. Diese Oberbereiche dürfen nicht
                        # sämtliche IoT- oder Wissenschaftsprogramme einsortieren.
                        if topic_key == "amateurfunk":
                            category_match = False
                        if not category_match:
                            store_categories = {str(v.get("name") or v.get("id") or v.get("slug") or "").casefold()
                                                if isinstance(v, dict) else str(v).casefold()
                                                for v in meta.get("categories", [])}
                            category_match = bool(store_categories & self._flatpak_appstream_category_ids(topic_key))
                    else:
                        category_match = bool(appstream_categories & self._flatpak_appstream_category_ids(topic_key))
                    # Kategoriezuordnung ist bewusst strikt: Suchbegriffe dürfen
                    # nur bei fehlenden Store-Kategorien als Fallback dienen.
                    text_match = bool(re.search(pattern, searchable_folded, re.IGNORECASE))
                    if self.snap_mode and topic_key == "amateurfunk":
                        ham_categories = {str(v.get("name") or v.get("id") or v.get("slug") or "").casefold()
                                          if isinstance(v, dict) else str(v).casefold()
                                          for v in meta.get("categories", [])}
                        if not text_match and "hamradio" not in ham_categories:
                            continue
                    elif not category_match and not text_match:
                        continue
                rows.append(row)
            rows.sort(key=lambda row: str(row[6] if len(row) > 6 else row[0]).casefold())
            self.table.package_model.replace_rows(rows, self.flatpak_queue)
            self.table.package_model.flatpak_mode = True
            self._table_mode = "flatpak"
            # Dieses Flag gehört ausschließlich zum APT-Katalog. Ein geladener
            # Flathub-Katalog darf den APT-Ladezustand nicht vortäuschen.
            if self.snap_mode:
                self.status.setText(f"{len(rows)} Snap applications shown" if self.language == "en" else f"{len(rows)} Snap-Anwendungen angezeigt")
            else:
                self.status.setText(f"{len(rows)} Flatpak applications shown · Flathub" if self.language == "en" else f"{len(rows)} Flatpak-Anwendungen angezeigt · Flathub")
            return
        if self.catalog_cache is None or not getattr(self, "_table_catalog_ready", False):
            return
        category = self._current_sidebar_category()
        autoremove = self.catalog_cache.get("autoremove", set())
        visible = self.table.package_model.apply_filter(
            category, self.search.text().strip(), autoremove, self.queue)
        self.status.setText((f"{visible} packages shown · Full list remains in memory" if self.language == "en" else f"{visible} Pakete angezeigt · Gesamtliste bleibt im Speicher"))
        self._load_visible_apt_icons()

    @staticmethod
    def collect_catalog(progress=None):
        """
        Nutzt apt-cache pkgnames als maßgebliche Paketnamensliste (wie die
        bisherige vollständige LunaPaket-Liste) und python-apt für Details.
        So bleiben Paketanzahl und Namensbestand konsistent, während Version,
        Installationsstatus und Beschreibung direkt aus libapt-pkg kommen.
        """
        import apt
        import apt_pkg

        cache = apt.Cache()
        native_arch = apt_pkg.config.find("APT::Architecture") or os.uname().machine

        # Exakt dieselbe eindeutige Namensbasis wie apt-cache pkgnames.
        rc, names_out = cmd(["apt-cache", "pkgnames"])
        if rc != 0:
            raise RuntimeError("Paketnamen konnten nicht aus APT gelesen werden.\n" + names_out)
        names = sorted({line.strip() for line in names_out.splitlines() if line.strip()},
                       key=str.casefold)

        # Cache-Einträge nach unqualifiziertem Paketnamen gruppieren. Bei
        # Multiarch-Paketen wird der native Eintrag bevorzugt; "all" ist
        # ebenfalls zulässig. Fremdarchitekturvarianten erzeugen keine Extras.
        candidates = {}
        for package in cache:
            installed = package.installed
            candidate = package.candidate
            selected = installed if installed is not None else candidate
            arch = getattr(selected, "architecture", "") if selected else ""
            base_name = package.name.split(":", 1)[0]
            # Only native packages and architecture-independent packages belong
            # in the normal catalog. Foreign multiarch variants are not offered.
            if arch and arch not in (native_arch, "all"):
                continue
            rank = 0 if arch == native_arch else 1
            current = candidates.get(base_name)
            if current is None or rank < current[0]:
                candidates[base_name] = (rank, package)

        rows = []
        upgradable = set()
        autoremove = set()
        total_names = len(names)
        if progress:
            progress(0, total_names)
        for position, name in enumerate(names, 1):
            entry = candidates.get(name.split(":", 1)[0])
            if entry is None:
                rows.append((name, "", "Nicht installiert", "", "", ""))
                if progress and (position % 250 == 0 or position == total_names):
                    progress(position, total_names)
                continue
            package = entry[1]
            installed = package.installed
            candidate = package.candidate
            is_installed = installed is not None
            selected = installed if is_installed else candidate
            version = selected.version if selected is not None else ""
            summary = (selected.summary or "") if selected is not None else ""
            # Debian-Sektion als zusätzliche, nicht sichtbare Filter-Metainformation.
            # Spiele werden anhand der Paketmetadaten erkannt, nicht über Paketnamen.
            section = (getattr(selected, "section", "") or "") if selected is not None else ""
            rows.append((name, version,
                         "Installiert" if is_installed else "Nicht installiert",
                         summary, section, ""))
            if package.is_upgradable:
                upgradable.add(name.split(":", 1)[0])
            if package.is_auto_removable:
                autoremove.add(name.split(":", 1)[0])
            if progress and (position % 250 == 0 or position == total_names):
                progress(position, total_names)

        _, hold_out = cmd(["apt-mark", "showhold"])
        held = set(x.strip().split(":", 1)[0]
                   for x in hold_out.splitlines() if x.strip())

        return {"rows": rows, "upgradable": upgradable,
                "held": held, "autoremove": autoremove}

    @staticmethod
    def filter_catalog(catalog, term, category, queue):
        needle = term.casefold()
        result = []
        for original in catalog["rows"]:
            row = original
            name = row[0]
            key = name.split(":", 1)[0]
            installed = row[2] == "Installiert"
            if category == 1 and not installed:
                continue
            if category == 2 and installed:
                continue
            if category == 3 and key not in catalog.get("autoremove", set()):
                continue
            if category == 4:
                if name not in queue:
                    continue
                action = queue[name]
                row = (name, action.split(":", 1)[1] if action.startswith("version:") else row[1], "Vorgemerkt", action)
            if needle and needle not in " ".join(str(v) for v in row).casefold():
                continue
            result.append(row)
        return result

    def catalog_loaded(self, catalog):
        self._catalog_loading = False
        self.catalog_cache = catalog
        self._table_catalog_ready = False
        # APT-Ergebnisse nur anzeigen, wenn APT noch der aktive Modus ist.
        # Beim zwischenzeitlichen Wechsel zu Flathub bleibt dessen Tabelle erhalten.
        if not self.flatpak_mode:
            self.rows(catalog["rows"])

    def catalog_load_failed(self, error):
        self._catalog_loading = False
        if not self.flatpak_mode:
            self.status.setText("Fehler beim Laden: " + str(error))

    def search_done(self, rows):
        self.rows(rows)
        if getattr(self, "search_again", False): self.search_pkgs()
    def selected(self):
        x=self.table.selectedItems(); return x[0].data(Qt.UserRole) if x else None
    def clear_flatpak_gallery(self):
        while self.flatpak_gallery_layout.count():
            item = self.flatpak_gallery_layout.takeAt(0)
            widget = item.widget()
            if widget:
                widget.deleteLater()

    def _screenshot_caption(self, caption, fallback=""):
        """Return one short caption in the active UI language, never a locale map."""
        value = caption
        if isinstance(value, dict):
            preferred = ("de", "de_DE", "de-DE", "C", "en", "en_US", "en-US") if self.language != "en" else (
                "en", "en_US", "en-US", "C", "de", "de_DE", "de-DE"
            )
            selected = ""
            for key in preferred:
                candidate = value.get(key)
                if isinstance(candidate, str) and candidate.strip():
                    selected = candidate.strip()
                    break
            if not selected:
                language_prefix = "en" if self.language == "en" else "de"
                candidate = next((v for k, v in value.items()
                                  if str(k).lower().replace("-", "_").startswith(language_prefix)
                                  and isinstance(v, str) and v.strip()), "")
                selected = candidate.strip() if candidate else ""
            value = selected
        if isinstance(value, (list, tuple)):
            value = next((v for v in value if isinstance(v, str) and v.strip()), "")
        if not isinstance(value, str):
            value = ""
        value = " ".join(value.replace("\\n", " ").split())
        # Avoid dumping serialized dictionaries or unexpectedly long metadata.
        if value.startswith("{") or value.startswith("[") or len(value) > 220:
            value = ""
        return value or fallback

    @staticmethod
    def _flatpak_localized_value(meta, field, language, fallback=""):
        """Wählt AppStream-Texte passend zur UI-Sprache mit sauberem Fallback."""
        localized = meta.get("localized", {}) if isinstance(meta, dict) else {}
        values = localized.get(field, {}) if isinstance(localized, dict) else {}
        if not isinstance(values, dict):
            values = {}
        wanted = "en" if language == "en" else "de"
        # Exakte Sprachcodes zuerst, danach regionale Varianten (de_DE, en-GB …).
        for key in (wanted, wanted + "_", wanted + "-"):
            if key in values and isinstance(values[key], str) and values[key].strip():
                return values[key].strip()
        regional = next((value for key, value in values.items()
                         if str(key).lower().replace("-", "_").startswith(wanted + "_")
                         and isinstance(value, str) and value.strip()), "")
        if regional:
            return regional.strip()
        base = meta.get(field, "") if isinstance(meta, dict) else ""
        if isinstance(base, str) and base.strip():
            return base.strip()
        # Falls die Basissprache fehlt, Englisch/Deutsch als zweite Wahl nutzen.
        alternate = "de" if wanted == "en" else "en"
        candidate = values.get(alternate, "")
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
        candidate = next((value for key, value in values.items()
                          if str(key).lower().replace("-", "_").startswith(alternate + "_")
                          and isinstance(value, str) and value.strip()), "")
        return candidate.strip() if candidate else fallback

    def show_flatpak_details(self, app_id):
        """Zeigt die App-Detailseite im unteren Fensterbereich."""
        row = next((item for item in self.flatpak_catalog if item[0] == app_id), None)
        self.flatpak_screenshot.clear()
        self.flatpak_screenshot.setVisible(False)
        self.details_title.setText("Application details" if self.language == "en" else "Anwendungsdetails")
        if not row:
            self.details.setPlainText(
                f"No details found for {app_id} in the Flathub catalog."
                if self.language == "en" else
                f"Keine Detaildaten für {app_id} im Flathub-Katalog gefunden."
            )
            return
        meta = row[7] if len(row) > 7 and isinstance(row[7], dict) else {}
        name = self._flatpak_localized_value(meta, "name", self.language,
                                             row[6] if len(row) > 6 else row[0])
        description = self._flatpak_localized_value(meta, "description", self.language,
                                                    meta.get("description") or row[3]) or (
            "No detailed description is available in the AppStream catalog."
            if self.language == "en" else
            "Für diese Anwendung ist keine ausführliche Beschreibung im AppStream-Katalog hinterlegt."
        )
        safe = lambda value: html.escape(str(value or ""))
        if self.language == "en":
            fields = [("App ID", row[0]), ("Version", row[1] or "Not specified"),
                      ("Status", "Installed" if row[2] == "Installiert" else "Not installed"),
                      ("Source", "Flathub / Flatpak"),
                      ("Developer", self._flatpak_localized_value(meta, "developer", self.language, meta.get("developer")) or "Not provided in AppStream metadata"),
                      ("License", meta.get("license") or "Not provided in AppStream metadata"),
                      ("Homepage", meta.get("homepage") or "Not provided in AppStream metadata")]
            details_heading = "Application details: "
            description_heading = "Description"
        else:
            fields = [("App-ID", row[0]), ("Version", row[1] or "Nicht angegeben"),
                      ("Status", row[2]), ("Quelle", "Flathub / Flatpak"),
                      ("Entwickler", self._flatpak_localized_value(meta, "developer", self.language, meta.get("developer")) or "Keine Angabe im AppStream-Katalog"),
                      ("Lizenz", meta.get("license") or "Keine Angabe im AppStream-Katalog"),
                      ("Homepage", meta.get("homepage") or "Keine Angabe im AppStream-Katalog")]
            details_heading = "Anwendungsdetails: "
            description_heading = "Beschreibung"
        table = "".join(f"<tr><td><b>{safe(k)}</b></td><td>{safe(v)}</td></tr>" for k,v in fields)
        desc_html = "".join(f"<p>{safe(part)}</p>" for part in re.split(r"\n+", description) if part.strip())
        shots = meta.get("screenshots", [])
        shot_html = ""
        # Screenshots werden ausschließlich als Bildergalerie angezeigt,
        # ohne Bildunterschriften oder zusätzliche Textlinks.
        self.details.setHtml(
            "<html><body style='font-family:sans-serif;color:#e8e8ee;'>"
            "<h2 style='color:#b99aff;'>" + safe(details_heading + name) + "</h2>"
            "<table cellpadding='5' cellspacing='0'>" + table + "</table><hr>"
            "<h3 style='color:#b99aff;'>" + safe(description_heading) + "</h3>" + desc_html +
            "</body></html>"
        )
        self.clear_flatpak_gallery()
        if shots:
            self.flatpak_gallery_scroll.setVisible(True)
            if not hasattr(self, "flatpak_image_jobs"):
                self.flatpak_image_jobs = []
            for image_url, caption in shots[:4]:
                tile = QWidget()
                tile_layout = QVBoxLayout(tile)
                tile_layout.setContentsMargins(4, 4, 4, 4)
                preview = QLabel(
                    "Loading screenshot in the background …" if self.language == "en"
                    else "Screenshot wird im Hintergrund geladen …"
                )
                preview.setAlignment(Qt.AlignCenter)
                preview.setMinimumSize(220, 145)
                preview.setMaximumSize(360, 190)
                preview.setWordWrap(True)
                preview.setStyleSheet("background:#20212a;border:1px solid #484858;border-radius:5px;padding:4px;")
                tile_layout.addWidget(preview)
                self.flatpak_gallery_layout.addWidget(tile)
                def fetch_image(url=image_url):
                    request = urllib.request.Request(url, headers={"User-Agent": "LunaPaket/0.1.41"})
                    with urllib.request.urlopen(request, timeout=8) as response:
                        return response.read(8 * 1024 * 1024)
                job = FunctionJob(fetch_image)
                def image_loaded(data, target=preview, selected_app=app_id):
                    if (not isValid(target) or not self.flatpak_mode
                            or self.selected_flatpak_id() != selected_app):
                        return
                    pixmap = QPixmap()
                    if pixmap.loadFromData(data):
                        target.setPixmap(pixmap.scaled(340, 180, Qt.KeepAspectRatio, Qt.SmoothTransformation))
                    else:
                        target.setText("Image format not supported" if self.language == "en" else "Bildformat nicht unterstützt")
                job.result.connect(image_loaded)
                def image_failed(_error, target=preview, selected_app=app_id):
                    if (isValid(target) and self.flatpak_mode
                            and self.selected_flatpak_id() == selected_app):
                        target.setText(
                            "Image currently unavailable" if self.language == "en"
                            else "Bild derzeit nicht verfügbar"
                        )
                job.failed.connect(image_failed)
                self.flatpak_image_jobs.append(job)
                job.start()
        else:
            self.flatpak_gallery_scroll.setVisible(True)
            empty = QLabel("Für diese Anwendung sind keine Screenshots in den Flathub-Metadaten hinterlegt.")
            empty.setAlignment(Qt.AlignCenter)
            empty.setWordWrap(True)
            self.flatpak_gallery_layout.addWidget(empty)

    def _read_apt_appstream_metadata(self, force_refresh=False):
        """Liest Debian DEP-11/AppStream-Metadaten einschließlich .yml.xz."""
        result = {}
        try:
            import yaml
        except Exception:
            return result

        import lzma
        roots = [Path("/var/lib/apt/lists"), Path("/var/cache/app-info/xmls")]
        files = []

        # Debian Trixie stable APT DEP-11 metadata kann veraltete Screenshot-
        # Hashes enthalten. Deshalb bevorzugt LunaPaket den aktuellen Katalog
        # des offiziellen Debian-AppStream-Generators. Download/Parsing laufen
        # bereits in FunctionJob und blockieren somit nicht die GUI.
        try:
            import platform, time
            os_release = {}
            try:
                for line in Path("/etc/os-release").read_text(encoding="utf-8").splitlines():
                    if "=" in line:
                        key, value = line.split("=", 1)
                        os_release[key] = value.strip().strip('"')
            except Exception:
                pass
            suite = os_release.get("VERSION_CODENAME") or os_release.get("UBUNTU_CODENAME") or "trixie"
            machine = platform.machine().lower()
            arch = {"aarch64": "arm64", "armv8l": "arm64", "x86_64": "amd64", "i386": "i386", "i686": "i386"}.get(machine, machine)
            metadata_cache_dir = Path.home() / ".cache" / "LunaPaket"
            metadata_cache_dir.mkdir(parents=True, exist_ok=True)
            metadata_cache_file = metadata_cache_dir / f"apt-appstream-index-v2-{suite}-{arch}.json"
            # Der bereits aufbereitete Index wird zuerst von der Festplatte
            # gelesen. So muss der große AppStream-Katalog nicht bei jedem
            # Programmstart erneut heruntergeladen und vollständig geparst werden.
            retention_days = int(self.settings.value("cache/appstream_retention_days", 7))
            index_is_fresh = (
                metadata_cache_file.exists()
                and (retention_days == 0 or time.time() - metadata_cache_file.stat().st_mtime < retention_days * 86400)
            )
            if index_is_fresh and not force_refresh:
                try:
                    cached_index = json.loads(metadata_cache_file.read_text(encoding="utf-8"))
                    if isinstance(cached_index, dict):
                        return cached_index
                except Exception:
                    pass
            cache_dir = metadata_cache_dir / "appstream"
            cache_dir.mkdir(parents=True, exist_ok=True)
            for component in ("main", "contrib", "non-free", "non-free-firmware"):
                cache_file = cache_dir / f"{suite}-{component}-{arch}.yml.gz"
                component_cache_expired = (
                    force_refresh
                    or not cache_file.exists()
                    or (retention_days != 0 and time.time() - cache_file.stat().st_mtime > retention_days * 86400)
                )
                if component_cache_expired:
                    url = f"https://appstream.debian.org/data/{suite}/{component}/Components-{arch}.yml.gz"
                    try:
                        request = urllib.request.Request(url, headers={"User-Agent": "LunaPaket/0.1.41 AppStream"})
                        with urllib.request.urlopen(request, timeout=25) as response:
                            payload = response.read(40 * 1024 * 1024)
                        if payload[:2] == b"\x1f\x8b":
                            temp_file = cache_file.with_suffix(cache_file.suffix + ".tmp")
                            temp_file.write_bytes(payload)
                            temp_file.replace(cache_file)
                    except Exception:
                        pass
                if cache_file.exists():
                    files.append(cache_file)
        except Exception:
            pass

        for root in roots:
            if root.exists():
                files.extend(root.glob("*dep11*Components*.yml*"))
                files.extend(root.glob("*Components*.yml*"))
                files.extend(root.glob("*.xml.gz"))
                files.extend(root.glob("*.xml"))
        for path in sorted(set(files), key=lambda item: "LunaPaket" in str(item)):
            try:
                if path.name.endswith(".xz"):
                    opener = lzma.open
                elif path.name.endswith(".gz"):
                    opener = gzip.open
                else:
                    opener = open
                with opener(path, "rt", encoding="utf-8", errors="replace") as stream:
                    if path.name.endswith((".xml", ".xml.gz")):
                        for _event, elem in ET.iterparse(stream, events=("end",)):
                            if elem.tag.rsplit("}", 1)[-1] != "component":
                                continue
                            package_names = []
                            for node in elem.iter():
                                if node.tag.rsplit("}", 1)[-1] in ("pkgname", "package"):
                                    value = (node.text or "").strip()
                                    if value:
                                        package_names.append(value)
                            screenshots = []
                            for node in elem.iter():
                                if node.tag.rsplit("}", 1)[-1] == "screenshot":
                                    for sub in node.iter():
                                        if sub.tag.rsplit("}", 1)[-1] == "image" and sub.text:
                                            screenshots.append((sub.text.strip(), ""))
                                            break
                            for package_name in package_names:
                                result[package_name] = {"screenshots": screenshots}
                            elem.clear()
                        continue

                    documents = [doc for doc in yaml.safe_load_all(stream) if isinstance(doc, dict)]
                base_url = ""
                for doc in documents:
                    base_url = (doc.get("MediaBaseUrl") or doc.get("media_base_url") or base_url)
                for doc in documents:
                    components = doc.get("Components") or doc.get("components")
                    if isinstance(components, list):
                        component_list = [item for item in components if isinstance(item, dict)]
                    else:
                        # DEP-11 legt Komponenten normalerweise als einzelne YAML-Dokumente ab.
                        component_list = [doc] if (doc.get("Package") or doc.get("Pkgname") or doc.get("package")) else []
                    for component in component_list:
                        package_names = component.get("Package") or component.get("Pkgname") or component.get("package") or []
                        if isinstance(package_names, str):
                            package_names = [package_names]
                        screenshots = []
                        for shot in component.get("Screenshots") or component.get("screenshots") or []:
                            if not isinstance(shot, dict):
                                continue
                            source = (shot.get("source-image") or shot.get("SourceImage") or
                                      shot.get("source") or shot.get("Source") or {})
                            url = source.get("url") or source.get("Url") or "" if isinstance(source, dict) else str(source or "")
                            if not url:
                                thumbs = shot.get("thumbnails") or shot.get("Thumbnails") or []
                                if thumbs and isinstance(thumbs[0], dict):
                                    url = thumbs[0].get("url") or thumbs[0].get("Url") or ""
                            if url:
                                if url.startswith("/") and base_url:
                                    url = base_url.rstrip("/") + url
                                elif not url.startswith(("http://", "https://")) and base_url:
                                    url = base_url.rstrip("/") + "/" + url.lstrip("/")
                                screenshots.append((url, shot.get("caption") or ""))
                        for package_name in package_names:
                            result[str(package_name)] = {"screenshots": screenshots}
            except Exception:
                continue
        # Index atomar speichern, damit bei einem Abbruch keine beschädigte
        # Cache-Datei zurückbleibt.
        try:
            if "metadata_cache_file" in locals():
                temp_index = metadata_cache_file.with_suffix(".json.tmp")
                temp_index.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
                temp_index.replace(metadata_cache_file)
        except Exception:
            pass
        return result

    @staticmethod
    def _read_apt_icon_index_local():
        """Ordnet APT-Paketnamen lokalen Debian-AppStream-Icons zu (ohne Netz-Downloads)."""
        import lzma
        cache_file = Path.home() / ".cache" / "LunaPaket" / "apt-icon-index-v1.json"
        try:
            if cache_file.is_file() and time.time() - cache_file.stat().st_mtime < 7 * 86400:
                cached = json.loads(cache_file.read_text(encoding="utf-8"))
                if isinstance(cached, dict) and any(Path(v).is_file() for v in cached.values()):
                    return cached
        except Exception:
            pass

        icon_roots = (Path("/var/lib/swcatalog/icons"), Path("/var/cache/swcatalog/icons"),
                      Path("/usr/share/swcatalog/icons"), Path("/var/cache/app-info/icons"))
        icon_files = {}
        for root in icon_roots:
            if not root.is_dir():
                continue
            try:
                for origin in root.iterdir():
                    if not origin.is_dir():
                        continue
                    for size in ("64x64", "128x128", "48x48", "scalable"):
                        folder = origin / size
                        if not folder.is_dir():
                            continue
                        try:
                            for item in folder.iterdir():
                                if item.is_file() and item.suffix.lower() in (".png", ".svg", ".webp"):
                                    icon_files.setdefault(item.name, str(item))
                        except OSError:
                            continue
            except OSError:
                continue
        if not icon_files:
            return {}

        metadata_files = []
        for folder in (Path("/var/lib/apt/lists"), Path("/var/cache/app-info/xmls")):
            if folder.is_dir():
                for pattern in ("*dep11*Components*.yml*", "*Components*.yml*", "*.xml.gz", "*.xml"):
                    try:
                        metadata_files.extend(folder.glob(pattern))
                    except OSError:
                        pass
        try:
            import yaml
        except Exception:
            yaml = None

        result = {}
        for metadata_path in sorted(set(metadata_files)):
            try:
                if metadata_path.name.endswith(".xz"):
                    opener = lzma.open
                elif metadata_path.name.endswith(".gz"):
                    opener = gzip.open
                else:
                    opener = open
                if metadata_path.suffix == ".xml" or metadata_path.name.endswith(".xml.gz"):
                    with opener(metadata_path, "rb") as stream:
                        for _event, element in ET.iterparse(stream, events=("end",)):
                            if element.tag.rsplit("}", 1)[-1] != "component":
                                continue
                            package_names, icon_names = [], []
                            for node in element.iter():
                                tag = node.tag.rsplit("}", 1)[-1].lower()
                                if tag in ("pkgname", "package") and (node.text or "").strip():
                                    package_names.append((node.text or "").strip())
                                elif tag == "icon" and (node.text or "").strip():
                                    icon_names.append(Path((node.text or "").strip()).name)
                            found = next((icon_files[n] for n in icon_names if n in icon_files), "")
                            if found:
                                for package_name in package_names:
                                    result.setdefault(package_name.split(":", 1)[0], found)
                            element.clear()
                    continue
                if yaml is None:
                    continue
                with opener(metadata_path, "rt", encoding="utf-8", errors="replace") as stream:
                    for document in yaml.safe_load_all(stream):
                        if not isinstance(document, dict):
                            continue
                        components = document.get("Components") or document.get("components")
                        component_list = components if isinstance(components, list) else [document]
                        for component in component_list:
                            if not isinstance(component, dict):
                                continue
                            packages = component.get("Package") or component.get("Pkgname") or component.get("package") or []
                            if isinstance(packages, str):
                                packages = [packages]
                            icon = component.get("Icon") or component.get("icon") or {}
                            icon_names = []
                            if isinstance(icon, str):
                                icon_names.append(Path(icon).name)
                            elif isinstance(icon, dict):
                                for key in ("cached", "Cached", "stock", "Stock"):
                                    value = icon.get(key)
                                    values = value if isinstance(value, list) else [value]
                                    for entry in values:
                                        if isinstance(entry, dict):
                                            name = entry.get("name") or entry.get("Name") or entry.get("filename") or ""
                                        else:
                                            name = entry or ""
                                        if name:
                                            icon_names.append(Path(str(name)).name)
                            found = next((icon_files[n] for n in icon_names if n in icon_files), "")
                            if found:
                                for package_name in packages:
                                    result.setdefault(str(package_name).split(":", 1)[0], found)
            except Exception:
                continue

        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            temp = cache_file.with_suffix(".json.tmp")
            temp.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
            temp.replace(cache_file)
        except Exception:
            pass
        return result

    def _load_visible_apt_icons(self):
        """Lädt lokale APT-Symbole asynchron nur für aktuell sichtbare Zeilen."""
        if getattr(self, "_table_mode", "") != "apt" or self.flatpak_mode:
            return
        if getattr(self, "_apt_icon_index", None) is None:
            if getattr(self, "_apt_icon_index_loading", False):
                return
            self._apt_icon_index_loading = True
            job = FunctionJob(Window._read_apt_icon_index_local)
            self._apt_icon_index_job = job
            def ready(index):
                self._apt_icon_index = index or {}
                self._apt_icon_index_loading = False
                self._load_visible_apt_icons()
            def failed(_error):
                self._apt_icon_index = {}
                self._apt_icon_index_loading = False
            job.result.connect(ready)
            job.failed.connect(failed)
            job.start()
            return

        model = self.table.package_model
        if not model.visible_rows:
            return
        viewport = self.table.viewport().rect()
        top = self.table.indexAt(viewport.topLeft())
        bottom = self.table.indexAt(viewport.bottomLeft())
        if not top.isValid():
            return
        first = top.row()
        last = bottom.row() if bottom.isValid() else min(model.rowCount() - 1, first + 20)
        for visible_row in range(max(0, first), min(model.rowCount() - 1, last) + 1):
            source_row = model.visible_rows[visible_row]
            row = model.rows[source_row]
            if len(row) <= 5 or row[5]:
                continue
            icon_path = self._apt_icon_index.get(str(row[0]).split(":", 1)[0], "")
            if icon_path and Path(icon_path).is_file():
                model.set_icon_path(source_row, icon_path)

    @staticmethod
    def _fetch_apt_screenshot(image_url):
        """Liest ein APT-Bild zuerst aus dem lokalen Cache, sonst aus dem Netz."""
        cache_dir = Path.home() / ".cache" / "LunaPaket" / "apt-screenshots"
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_file = cache_dir / (hashlib.sha256(image_url.encode("utf-8")).hexdigest() + ".img")
        if cache_file.is_file() and cache_file.stat().st_size:
            try:
                data = cache_file.read_bytes()
                image = QImage.fromData(data)
                if not image.isNull():
                    return image.scaled(340, 180, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            except Exception:
                pass
            try:
                cache_file.unlink()
            except OSError:
                pass

        request = urllib.request.Request(image_url, headers={"User-Agent": "LunaPaket/0.1.41"})
        with urllib.request.urlopen(request, timeout=15) as response:
            data = response.read(8 * 1024 * 1024)
        image = QImage.fromData(data)
        if image.isNull():
            raise ValueError("Bildformat nicht unterstützt")
        temp_file = cache_file.with_suffix(".img.tmp")
        temp_file.write_bytes(data)
        temp_file.replace(cache_file)
        return image.scaled(340, 180, Qt.KeepAspectRatio, Qt.SmoothTransformation)

    def show_apt_screenshots(self, package_name):
        """Zeigt vorhandene Debian-AppStream-Screenshots rechts neben den APT-Details."""
        self.clear_flatpak_gallery()
        self.flatpak_gallery_scroll.setVisible(True)
        cache = getattr(self, "_apt_appstream_cache", None)
        if cache is None:
            self.flatpak_gallery_layout.addWidget(QLabel("Debian-AppStream-Bilder werden gesucht …"))
            self.apt_appstream_job = FunctionJob(self._read_apt_appstream_metadata)
            def metadata_ready(data, name=package_name):
                self._apt_appstream_cache = data
                if self.selected() == name and not self.flatpak_mode:
                    self.show_apt_screenshots(name)
            self.apt_appstream_job.result.connect(metadata_ready)
            self.apt_appstream_job.failed.connect(
                lambda _e, name=package_name:
                self._show_apt_gallery_empty(
                    "Debian does not provide images for this package."
                    if self.language == "en" else
                    "Debian stellt für dieses Paket keine Bilder bereit."
                ) if not self.flatpak_mode and self.selected() == name else None
            )
            self.apt_appstream_job.start()
            return

        meta = cache.get(package_name, {})
        shots = meta.get("screenshots", [])
        if not shots:
            self._show_apt_gallery_empty(
                "Für dieses APT-Paket sind keine Screenshots in den lokalen Debian-AppStream-Metadaten vorhanden."
            )
            return

        if not hasattr(self, "apt_image_jobs"):
            self.apt_image_jobs = []
        for image_url, caption in shots[:4]:
            tile = QWidget()
            tile_layout = QVBoxLayout(tile)
            tile_layout.setContentsMargins(4, 4, 4, 4)
            preview = QLabel("Lokaler Bildcache wird geprüft …" if self.language == "de" else "Checking local image cache …")
            preview.setAlignment(Qt.AlignCenter)
            preview.setMinimumSize(220, 145)
            preview.setMaximumSize(360, 190)
            preview.setWordWrap(True)
            preview.setStyleSheet("background:#20212a;border:1px solid #484858;border-radius:5px;padding:4px;")
            tile_layout.addWidget(preview)
            self.flatpak_gallery_layout.addWidget(tile)
            def fetch_image(url=image_url):
                return self._fetch_apt_screenshot(url)
            job = FunctionJob(fetch_image)
            def image_loaded(data, target=preview, selected_package=package_name):
                if (not isValid(target) or self.flatpak_mode or self.selected() != selected_package):
                    return
                if isinstance(data, QImage) and not data.isNull():
                    # Dekodieren und Skalieren geschieht bereits im Worker;
                    # der GUI-Thread übernimmt nur noch das Anzeigen.
                    target.setPixmap(QPixmap.fromImage(data))
                else:
                    target.setText("Bildformat nicht unterstützt")
            job.result.connect(image_loaded)
            def image_failed(_error, target=preview, selected_package=package_name):
                if isValid(target) and not self.flatpak_mode and self.selected() == selected_package:
                    target.setText(
                        "Image currently unavailable" if self.language == "en"
                        else "Bild derzeit nicht verfügbar"
                    )
            job.failed.connect(image_failed)
            self.apt_image_jobs.append(job)
            job.start()

    def _show_apt_gallery_empty(self, message):
        self.clear_flatpak_gallery()
        label = QLabel(message)
        label.setAlignment(Qt.AlignCenter)
        label.setWordWrap(True)
        self.flatpak_gallery_layout.addWidget(label)

    def details_for_selected(self):
        if self.flatpak_mode:
            app_id = self.selected_flatpak_id()
            if app_id:
                self.show_snap_details(app_id) if self.snap_mode else self.show_flatpak_details(app_id)
            return
        self.details_title.setText("Paketdetails")
        n=self.selected()
        if not n or self.table.currentColumn() == 0:
            self.clear_flatpak_gallery()
            self._show_apt_gallery_empty("Wähle ein APT-Paket aus. Verfügbare Debian-AppStream-Bilder erscheinen hier.")
            return
        self.show_apt_screenshots(n)
        cache = getattr(self, "_details_cache", None)
        if cache is None:
            self._details_cache = {}; cache = self._details_cache
        if n in cache:
            self.details.setPlainText(cache[n]); return
        self.details.setPlainText("Paketinformationen werden geladen …")
        self.details_job=FunctionJob(lambda: cmd(["apt-cache","show",n])[1])
        def show_details(out, name=n):
            self._details_cache[name] = out[:16000] or "Keine Paketdetails verfügbar."
            if self.selected() == name:
                self.details.setPlainText(self._details_cache[name])
        self.details_job.result.connect(show_details)
        self.details_job.failed.connect(lambda e: self.details.setPlainText("Fehler: "+e))
        self.details_job.start()

    def show_german_text_context_menu(self, editor, position):
        """German context menu for the search field and read-only details pane."""
        menu = QMenu(editor)
        is_line_edit = isinstance(editor, QLineEdit)
        cursor = editor.textCursor() if isinstance(editor, QTextEdit) else None
        has_selection = bool(editor.hasSelectedText()) if is_line_edit else bool(cursor and cursor.hasSelection())
        has_text = bool(editor.text()) if is_line_edit else bool(editor.toPlainText())
        if is_line_edit:
            undo = menu.addAction("Rückgängig")
            undo.setEnabled(editor.isUndoAvailable())
            undo.triggered.connect(editor.undo)
            redo = menu.addAction("Wiederholen")
            redo.setEnabled(editor.isRedoAvailable())
            redo.triggered.connect(editor.redo)
            menu.addSeparator()
            cut = menu.addAction("Ausschneiden")
            cut.setEnabled(has_selection and not editor.isReadOnly())
            cut.triggered.connect(editor.cut)
            copy = menu.addAction("Kopieren")
            copy.setEnabled(has_selection)
            copy.triggered.connect(editor.copy)
            paste = menu.addAction("Einfügen")
            paste.setEnabled(not editor.isReadOnly() and bool(QApplication.clipboard().text()))
            paste.triggered.connect(editor.paste)
            delete = menu.addAction("Löschen")
            delete.setEnabled(has_selection and not editor.isReadOnly())
            delete.triggered.connect(editor.del_)
            menu.addSeparator()
            select_all = menu.addAction("Alles auswählen")
            select_all.setEnabled(has_text)
            select_all.triggered.connect(editor.selectAll)
        else:
            copy = menu.addAction("Kopieren")
            copy.setEnabled(has_selection)
            copy.triggered.connect(editor.copy)
            select_all = menu.addAction("Alles auswählen")
            select_all.setEnabled(has_text)
            select_all.triggered.connect(editor.selectAll)
        menu.exec(editor.mapToGlobal(position))

    def package_context_menu(self, pos):
        index = self.table.indexAt(pos)
        if not index.isValid():
            return
        self.table.setCurrentIndex(index)
        self.table.selectRow(index.row())
        if self.flatpak_mode:
            app_id = self.selected_flatpak_id()
            if not app_id:
                return
            active_catalog = self.snap_catalog if self.snap_mode else self.flatpak_catalog
            row = next((item for item in active_catalog if item[0] == app_id), None)
            if not row:
                return
            queued = self.flatpak_queue.get(app_id)
            installed = row[2] == "Installiert"
            menu = QMenu(self)
            menu.setStyleSheet("""
                QMenu { padding: 5px; }
                QMenu::item { padding: 8px 30px 8px 12px; min-height: 22px; margin: 1px 0px; }
                QMenu::separator { height: 1px; margin: 5px 8px; }
            """)
            if installed:
                menu.addAction("Start application" if self.language == "en" else "Anwendung starten",
                               lambda checked=False, app=app_id, is_snap=self.snap_mode: self.launch_package_application(app, "snap" if is_snap else "flatpak"))
                menu.addSeparator()
            if self.snap_mode:
                english = self.language == "en"
                if installed:
                    snap_meta = row[7] if len(row) > 7 and isinstance(row[7], dict) else {}
                    installed_channel = str(snap_meta.get("installed_channel") or "unbekannt")
                    channel_menu = menu.addMenu(("Change channel (installed: " if english else "Kanal wechseln (installiert: ") + installed_channel + ")")
                    channel_labels = (("latest/stable", "Stable"), ("latest/candidate", "Candidate"),
                                      ("latest/beta", "Beta"), ("latest/edge", "Edge"))
                    for target_channel, target_label in channel_labels:
                        channel_action = channel_menu.addAction(target_label)
                        channel_action.setEnabled(installed_channel != target_channel and not queued)
                        channel_action.triggered.connect(lambda checked=False, app=app_id, ch=target_channel: self.queue_flatpak_action(app, "channel:" + ch))
                    menu.addSeparator()
                if queued:
                    menu.addAction("Cancel queued action" if english else "Vormerkung aufheben", lambda: self.queue_flatpak_action(app_id, None))
                elif installed:
                    menu.addAction("Queue for removal" if english else "Entfernen vormerken", lambda: self.queue_flatpak_action(app_id, "remove"))
                else:
                    menu.addAction("Queue for installation" if english else "Installieren vormerken", lambda: self.queue_flatpak_action(app_id, "install"))
                menu.addSeparator()
                menu.addAction("Show Snap details" if english else "Snap-Details anzeigen", lambda checked=False, app=app_id: self.show_snap_details(app))
                menu.addAction("Copy Snap name" if english else "Snap-Name kopieren", lambda: QApplication.clipboard().setText(app_id))
            else:
                english = self.language == "en"
                if queued:
                    menu.addAction("Cancel queued action" if english else "Vormerkung aufheben", lambda: self.queue_flatpak_action(app_id, None))
                elif installed:
                    menu.addAction("Queue for removal" if english else "Entfernen vormerken", lambda: self.queue_flatpak_action(app_id, "remove"))
                else:
                    menu.addAction("Queue for installation" if english else "Installieren vormerken", lambda: self.queue_flatpak_action(app_id, "install"))
                menu.addSeparator()
                menu.addAction("Show application details" if english else "Anwendungsdetails anzeigen", lambda checked=False, app=app_id: self.show_flatpak_details(app))
                menu.addAction("Copy application ID" if english else "App-ID kopieren", lambda: QApplication.clipboard().setText(app_id))
            menu.exec(self.table.viewport().mapToGlobal(pos))
            return
        name = self.selected()
        if not name:
            return
        menu = QMenu(self)
        # Größere, gut treffbare Menüzeilen – die gewohnte native QMenu-
        # Darstellung bleibt erhalten, nur die Abstände werden verbessert.
        menu.setStyleSheet("""
            QMenu {
                padding: 5px;
            }
            QMenu::item {
                padding: 8px 30px 8px 12px;
                min-height: 22px;
                margin: 1px 0px;
            }
            QMenu::separator {
                height: 1px;
                margin: 5px 8px;
            }
        """)
        status_text = self.table.item(index.row(), 3).text() if self.table.item(index.row(), 3) else ""
        apt_installed = status_text in ("Installiert", "Installed")
        desktop_id = self._apt_desktop_id(name) if apt_installed else ""
        if desktop_id:
            menu.addAction("Anwendung starten" if self.language != "en" else "Start application",
                           lambda checked=False, app=name: self.launch_package_application(app, "apt", desktop_id))
            menu.addSeparator()
        menu.addAction("Queue for installation" if self.language == "en" else "Installieren vormerken", lambda: self.mark("install"))
        menu.addAction("Queue for reinstallation" if self.language == "en" else "Neu installieren vormerken", lambda: self.mark("reinstall"))
        menu.addAction("Queue for removal" if self.language == "en" else "Entfernen vormerken", lambda: self.mark("remove"))
        menu.addAction("Queue for purge" if self.language == "en" else "Vollständig entfernen (Purge) vormerken", lambda: self.mark("purge"))
        menu.addSeparator()
        menu.addAction("Select version …" if self.language == "en" else "Version auswählen …", self.choose_version)
        held = self.package_is_held(name)
        menu.addAction(("Queue unhold" if held else "Queue hold") if self.language == "en" else ("Versionssperre aufheben vormerken" if held else "Version sperren vormerken"),
                       lambda: self.mark("unhold" if held else "hold"))
        menu.addSeparator()
        menu.addAction("Dependencies and conflicts …" if self.language == "en" else "Abhängigkeiten und Konflikte …", self.show_dependency_analysis)
        menu.addAction("Properties …" if self.language == "en" else "Eigenschaften …", self.show_properties)
        menu.addAction("Show installed files …" if self.language == "en" else "Installierte Dateien anzeigen …", self.show_package_files)
        menu.exec(self.table.viewport().mapToGlobal(pos))

    @staticmethod
    def _apt_desktop_id(package_name):
        """Find a visible desktop launcher shipped by an installed APT package."""
        try:
            result = subprocess.run(
                ["dpkg-query", "-L", package_name], text=True,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=5, check=False
            )
            if result.returncode != 0:
                return ""
            for raw_path in sorted(result.stdout.splitlines()):
                path = raw_path.strip()
                if not path.endswith(".desktop") or not os.path.isfile(path):
                    continue
                try:
                    content = Path(path).read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                if re.search(r"(?im)^\s*(Hidden|NoDisplay)\s*=\s*true\s*$", content):
                    continue
                if not re.search(r"(?im)^\s*Exec\s*=\s*\S+", content):
                    continue
                return Path(path).name[:-8]
        except (OSError, subprocess.TimeoutExpired):
            pass
        return ""

    def launch_package_application(self, app_id, source, desktop_id=""):
        """Start applications as the logged-in desktop user, never as root."""
        if source == "flatpak":
            command = ["flatpak", "run", str(app_id)]
        elif source == "snap":
            command = ["snap", "run", str(app_id)]
        elif source == "apt" and desktop_id:
            command = ["gtk-launch", str(desktop_id)]
        else:
            return
        try:
            env = os.environ.copy()
            if os.geteuid() == 0:
                # The package manager GUI may have been relaunched via pkexec.
                # Drop privileges for *all* application launchers, regardless
                # of package source, and restore the desktop user's session env.
                uid_text = os.environ.get("PKEXEC_UID") or os.environ.get("SUDO_UID")
                if not uid_text or not uid_text.isdigit():
                    raise RuntimeError("Angemeldeter Desktop-Benutzer konnte nicht ermittelt werden.")
                account = pwd.getpwuid(int(uid_text))
                if account.pw_uid == 0:
                    raise RuntimeError("Start als root ist aus Sicherheitsgründen gesperrt.")
                setpriv = shutil.which("setpriv")
                if not setpriv:
                    raise RuntimeError("setpriv aus util-linux fehlt; sicherer Benutzerwechsel nicht möglich.")
                env.update({"HOME": account.pw_dir, "USER": account.pw_name,
                            "LOGNAME": account.pw_name})
                runtime_dir = f"/run/user/{account.pw_uid}"
                if os.path.isdir(runtime_dir):
                    env["XDG_RUNTIME_DIR"] = runtime_dir
                command = [setpriv, f"--reuid={account.pw_uid}",
                           f"--regid={account.pw_gid}", "--init-groups", "--", *command]
            if not shutil.which(command[0]) and not os.path.isabs(command[0]):
                raise FileNotFoundError(command[0])
            subprocess.Popen(
                command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True,
                env=env
            )
        except (OSError, subprocess.SubprocessError, RuntimeError, KeyError) as exc:
            title = "Application could not be started" if self.language == "en" else "Anwendung konnte nicht gestartet werden"
            message = f"{app_id}: {exc}"
            QMessageBox.warning(self, title, message)

    def package_is_held(self, name):
        r, out = cmd(["apt-mark", "showhold"])
        return name in out.splitlines()

    def choose_version(self):
        name = self.selected()
        if not name:
            return
        _, out = cmd(["apt-cache", "madison", name])
        versions = []
        for line in out.splitlines():
            parts = [x.strip() for x in line.split("|")]
            if len(parts) >= 2 and parts[1] and parts[1] not in versions:
                versions.append(parts[1])
        if not versions:
            QMessageBox.information(self, "Version auswählen", "Für dieses Paket wurden keine verfügbaren Versionen gefunden.")
            return
        version, ok = QInputDialog.getItem(self, "Select version" if self.language == "en" else "Version auswählen", (f"Version for {name}:" if self.language == "en" else f"Version für {name}:"), versions, 0, False)
        if ok and version:
            self.queue[name] = "version:" + version
            self.update_queue_label()
            self.refresh_checkbox(name)

    def update_queue_label(self):
        active_queue = self.flatpak_queue if getattr(self, "flatpak_mode", False) else self.queue
        if not active_queue:
            self.queue_label.setText("No queued changes" if self.language == "en" else "Keine vorgemerkten Änderungen")
        else:
            labels_de = {"install":"Installieren", "reinstall":"Neu installieren", "remove":"Entfernen", "purge":"Vollständig entfernen", "hold":"Version sperren", "unhold":"Versionssperre aufheben"}
            labels_en = {"install":"Install", "reinstall":"Reinstall", "remove":"Remove", "purge":"Purge", "hold":"Hold", "unhold":"Unhold"}
            labels = labels_en if self.language == "en" else labels_de
            prefix = "Queued: " if self.language == "en" else "Vorgemerkt: "
            def describe_action(value):
                if isinstance(value, str) and value.startswith("channel:"):
                    target = value.split(":", 1)[1]
                    return ("Kanalwechsel → " if self.language != "en" else "Switch channel → ") + target
                return labels.get(value, value)
            self.queue_label.setText(prefix + ", ".join(f"{k} ({describe_action(v)})" for k, v in active_queue.items()))

    def show_properties(self):
        name = self.selected()
        if not name:
            return
        _, out = cmd(["apt-cache", "show", name])
        english = self.language == "en"
        d = QDialog(self); d.setWindowTitle(("Package properties – " if english else "Paketeigenschaften – ") + name); d.resize(820, 560)
        lay = QVBoxLayout(d); t = QTextEdit(); t.setReadOnly(True); t.setPlainText(out or ("No properties available." if english else "Keine Eigenschaften verfügbar.")); lay.addWidget(t)
        bb = QDialogButtonBox(QDialogButtonBox.Close); bb.rejected.connect(d.reject); bb.accepted.connect(d.accept); lay.addWidget(bb); d.exec()

    def show_package_files(self):
        name = self.selected()
        if not name:
            return
        r, out = cmd(["dpkg", "-L", name])
        english = self.language == "en"
        if r != 0:
            QMessageBox.information(self, "Installed files" if english else "Installierte Dateien", ("The package is not installed or dpkg could not read its file list.\n\n" if english else "Das Paket ist nicht installiert oder dpkg konnte die Dateiliste nicht lesen.\n\n") + out)
            return
        d = QDialog(self); d.setWindowTitle(("Installed files – " if english else "Installierte Dateien – ") + name); d.resize(760, 520)
        lay = QVBoxLayout(d); t = QTextEdit(); t.setReadOnly(True); t.setPlainText(out); lay.addWidget(t)
        bb = QDialogButtonBox(QDialogButtonBox.Close); bb.rejected.connect(d.reject); lay.addWidget(bb); d.exec()

    def sync_queue_from_checkboxes(self):
        """Gleicht die interne Vormerkliste vor dem Anwenden mit allen Checkboxen ab.

        Dadurch gehen Klicks nicht verloren, falls Qt ein itemChanged-Signal
        während eines Tabellen-Updates unterdrückt oder verzögert hat.
        Spezielle Vormerkungen wie Purge, Neuinstallation, Versionswahl und
        Versionssperren bleiben unverändert erhalten.
        """
        special_actions = {"reinstall", "purge", "hold", "unhold"}
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item is None:
                continue
            name = item.data(Qt.UserRole)
            if not name:
                continue
            current = self.queue.get(name)
            if current in special_actions or (isinstance(current, str) and current.startswith("version:")):
                continue

            installed = bool(item.data(Qt.UserRole + 1))
            checked = item.checkState() == Qt.Checked
            if checked and not installed:
                self.queue[name] = "install"
            elif not checked and installed:
                self.queue[name] = "remove"
            else:
                self.queue.pop(name, None)

        self.update_queue_label()

    def _flatpak_command_for_action(self, app_id, action):
        if self.snap_mode:
            if action == "install":
                channel = str(self.snap_channel_combo.currentData() or "latest/stable")
                return privileged(["snap", "install", "--channel=" + channel, app_id])
            if isinstance(action, str) and action.startswith("channel:"):
                target_channel = action.split(":", 1)[1]
                if not re.fullmatch(r"[a-z0-9-]+/[a-z0-9-]+", target_channel):
                    raise ValueError("Ungültiger Snap-Kanal: " + target_channel)
                return privileged(["snap", "refresh", app_id, "--channel=" + target_channel])
            return privileged(["snap", "remove", app_id])
        row = next((item for item in self.flatpak_catalog if item and item[0] == app_id), None)
        meta = row[7] if row and len(row) > 7 and isinstance(row[7], dict) else {}
        if action == "install":
            scope = meta.get("remote_scope", "--user")
            args = ["flatpak", "install", scope, "-y", "flathub", app_id]
            return privileged(args) if scope == "--system" else args
        # Flatpak selects the installed scope itself when only one exists.
        # Do not force --user for a system-installed application.
        return ["flatpak", "uninstall", "-y", app_id]

    def apply_queued_changes(self):
        """Führt ausschließlich die ausdrücklich vorgemerkten Paketaktionen aus."""
        if self.snap_mode:
            if not self.flatpak_queue:
                QMessageBox.information(self, "Vorgemerkte Änderungen", "Es sind keine Snap-Änderungen vorgemerkt." if self.language == "de" else "There are no queued Snap changes.")
                return
            actions = dict(self.flatpak_queue)
            self.set_busy(True)
            self.status.setText("Snap-Änderungen werden angewendet …" if self.language == "de" else "Applying queued Snap changes …")
            def run_snap_queue(report, emit_output):
                results=[]
                total = len(actions)
                for index, (snap_name, action) in enumerate(actions.items(), 1):
                    report(index - 1, total, f"{snap_name} ({action})")
                    chunks=[]
                    try:
                        command=self._flatpak_command_for_action(snap_name, action)
                        def capture(line):
                            chunks.append(line)
                            emit_output(line)
                        def snap_progress(percent, detail):
                            report((index - 1) * 100 + percent, total * 100,
                                   f"{snap_name}: {detail}")
                        rc=run_snap_command_live(command, capture, timeout=1800,
                                                 progress_callback=snap_progress)
                    except Exception as error:
                        rc=1
                        chunks.append(str(error))
                        emit_output(str(error))
                    results.append((snap_name, action, rc, "\n".join(chunks)))
                    report(index, total, f"{snap_name} ({action})")
                return results
            english = self.language == "en"
            progress = ActionProgressDialog(self, "Snap-Änderungen ausführen" if not english else "Apply Snap changes",
                                            "Vorgemerkte Snap-Aktionen werden ausgeführt. Bitte warten …" if not english else "Queued Snap actions are running. Please wait …",
                                            english=english, settings=self.settings, setting_key="progress/auto_close_after_success")
            # Prozentwerte kommen aus den echten snapd-Taskfortschritten.
            # Ohne verfügbare API-Daten bleibt der Balken bewusst unbestimmt,
            # statt einen erfundenen Fortschritt aus Terminalzeilen abzuleiten.
            progress.progress.setRange(0, 0)
            self.snap_queue_job = FunctionJob(run_snap_queue, with_progress_detail_output=True)
            def append_snap_queue_output(line):
                progress.append_output(line)
            self.snap_queue_job.output.connect(append_snap_queue_output)
            def update_snap_queue_progress(done, total, message):
                if done < 0:
                    progress.progress.setRange(0, 0)
                elif total > 0:
                    if progress.progress.maximum() == 0:
                        progress.progress.setRange(0, 100)
                    progress.progress.setValue(max(0, min(99, int(done * 100 / total))))
                progress.current.setText(("Aktuell: " if not english else "Current: ") + message)
            self.snap_queue_job.progress_detail.connect(update_snap_queue_progress)
            progress.close_button.setText("Installation läuft …" if not english else "Installation in progress …")
            def snap_queue_finished(results):
                self.set_busy(False)
                failures=[name for name, action, rc, output in results if rc != 0]
                output_text = "\n\n".join(output.strip() or f"{name}: exit {rc}" for name, action, rc, output in results)
                self.details.setPlainText(output_text)
                for name, action, rc, output in results:
                    if rc == 0: self.flatpak_queue.pop(name, None)
                self.update_queue_label()
                if failures:
                    action_message = (("Snap-Aktionen teilweise fehlgeschlagen (" if self.language == "de" else "Some Snap actions failed (") + ", ".join(failures) + ").")
                elif any(isinstance(action, str) and action.startswith("channel:") for _name, action in actions.items()):
                    action_message = ("Snap-Kanalwechsel abgeschlossen." if self.language == "de" else "Snap channel switch completed.")
                else:
                    action_message = ("Installation/Deinstallation abgeschlossen." if self.language == "de" else "Installation/removal completed.")
                self.snap_post_action_message = action_message
                progress.progress.setRange(0, 100); progress.finish(1 if failures else 0)
                # Der Status bleibt während des anschließenden Katalogimports sichtbar.
                self.status.setText(action_message + (" Installierte Snap-Status werden aktualisiert …" if self.language == "de" else " Refreshing installed Snap status …"))
                # Nur den lokalen Installationsbestand direkt neu einlesen und
                # auf den vorhandenen Store-Katalog anwenden. Kein unnötiger
                # Wechsel der Ansicht und kein erneuter Store-Katalogdownload.
                self.refresh_snap_installed_view()
            def snap_queue_failed(error):
                self.set_busy(False); progress.progress.setRange(0, 100); progress.append_output(str(error)); progress.finish(1)
                self.status.setText("Snap-Fehler: " + str(error))
            self.snap_queue_job.result.connect(snap_queue_finished)
            self.snap_queue_job.failed.connect(snap_queue_failed)
            # Den Snap-Worker erst starten, nachdem exec() den Dialog
            # angezeigt und seine Ereignisschleife geöffnet hat.
            QTimer.singleShot(0, lambda job=self.snap_queue_job: job.start())
            progress.exec()
            return
        if self.flatpak_mode:
            if not self.flatpak_queue:
                QMessageBox.information(
                    self,
                    "Queued changes" if self.language == "en" else "Vorgemerkte Änderungen",
                    "There are no queued Flatpak changes." if self.language == "en"
                    else "Es sind keine Flatpak-Änderungen vorgemerkt."
                )
                return
            actions = list(self.flatpak_queue.items())
            english = self.language == "en"
            self.status.setText(
                "Applying queued Flatpak changes …" if english
                else "Vorgemerkte Flatpak-Änderungen werden angewendet …"
            )
            self.set_busy(True)
            progress = ActionProgressDialog(
                self,
                "Apply Flatpak changes" if english else "Flatpak-Änderungen ausführen",
                (f"Applying {len(actions)} queued Flatpak action(s). Please wait …" if english
                 else f"{len(actions)} vorgemerkte Flatpak-Aktionen werden ausgeführt. Bitte warten …"),
                english=english, settings=self.settings,
                setting_key="progress/auto_close_after_success"
            )
            progress.set_progress(0, "Preparing Flatpak changes" if english else "Flatpak-Änderungen werden vorbereitet")
            results = []
            details = []
            current_index = {"value": 0}
            active_job = {"job": None}

            def start_next_flatpak_action():
                index = current_index["value"]
                if index >= len(actions):
                    failures = [app_id for app_id, _action, rc, _output in results if rc != 0]
                    self.set_busy(False)
                    self.details.setPlainText("\n\n".join(details))
                    for app_id, _action, rc, _output in results:
                        if rc == 0:
                            self.flatpak_queue.pop(app_id, None)
                    self.update_queue_label()
                    if failures:
                        post_action = (("Flatpak actions partly failed: " if english else "Flatpak-Aktionen teilweise fehlgeschlagen: ")
                                       + ", ".join(failures) + ".")
                    else:
                        post_action = ("Installation/removal completed." if english else "Installation/Deinstallation abgeschlossen.")
                    self.flatpak_post_action_message = post_action
                    self.status.setText(post_action + (" Flathub catalog is refreshing in the background …" if english else " Flathub-Katalog wird im Hintergrund aktualisiert …"))
                    # Lokale Installationszustände und Paketanzahl unmittelbar
                    # nach allen vorgemerkten Aktionen neu ermitteln.
                    self.load_flatpak_catalog(force_refresh=True)
                    progress.finish(1 if failures else 0)
                    if failures:
                        QMessageBox.warning(
                            self, "Flatpak",
                            ("Some Flatpak actions failed:" if english else "Einige Flatpak-Aktionen sind fehlgeschlagen:")
                            + "\n\n" + "\n".join(failures)
                        )
                    return

                app_id, action = actions[index]
                action_label = "Install" if action == "install" else "Uninstall"
                progress.set_progress(int(index * 100 / len(actions)), f"{action_label}: {app_id}")
                progress.append_output(("Installing " if action == "install" and english else
                                        "Removing " if english else
                                        "Installiere " if action == "install" else "Entferne ") + app_id)
                try:
                    args = self._flatpak_command_for_action(app_id, action)
                    job = CommandStreamJob(args)
                except Exception as error:
                    results.append((app_id, action, 1, str(error)))
                    details.append(f"{app_id}: {error}")
                    progress.append_output(str(error))
                    current_index["value"] += 1
                    start_next_flatpak_action()
                    return

                active_job["job"] = job
                job.output.connect(progress.append_output)

                def action_finished(rc, output, app_id=app_id, action=action, index=index):
                    results.append((app_id, action, rc, output))
                    details.append(output.strip() or f"{app_id}: exit {rc}")
                    if rc != 0:
                        progress.append_output(f"{app_id}: exit {rc}")
                    current_index["value"] = index + 1
                    progress.set_progress(int(current_index["value"] * 100 / len(actions)), app_id)
                    start_next_flatpak_action()

                job.finished_text.connect(action_finished)
                job.start()

            progress.close_button.setText("Installation in progress …" if english else "Installation läuft …")
            QTimer.singleShot(0, start_next_flatpak_action)
            progress.exec()
            return
        self.sync_queue_from_checkboxes()
        if not self.queue:
            QMessageBox.information(
                self,
                "Vorgemerkte Änderungen",
                "Es sind keine Änderungen vorgemerkt. Bitte Pakete zuerst über die Kontrollkästchen auswählen."
            )
            return
        self.commit()

    def install_action(self):
        # Kompatible interne Einzelaktion; die Hauptoberfläche verwendet
        # ausschließlich apply_queued_changes().
        name = self.selected()
        if not self.queue and name:
            self.queue[name] = "install"
            self.update_queue_label()
            self.refresh_checkbox(name)
        if not self.queue:
            QMessageBox.information(self, "Installieren", "Bitte zuerst Pakete auswählen oder vormerken.")
            return
        self.commit()

    def remove_action(self):
        # In der Kategorie „Aufräumen“ bleibt APTs bestehende Autoremove-Erkennung erhalten.
        if self._current_sidebar_category() == 3:
            self.show_autoremove_dialog()
            return
        name = self.selected()
        if not self.queue and name:
            self.queue[name] = "remove"
            self.update_queue_label()
            self.refresh_checkbox(name)
        if not self.queue:
            QMessageBox.information(self, "Entfernen", "Bitte zuerst Pakete auswählen oder vormerken.")
            return
        self.commit()

    def check_flatpak_updates(self):
        """Sucht App- und Runtime-Updates in Benutzer- und System-Flatpak."""
        english = self.language == "en"
        if not shutil.which("flatpak"):
            QMessageBox.warning(self, "Flatpak", "Flatpak is not installed." if english else "Flatpak ist nicht installiert.")
            return
        self.flatpak_update_btn.setEnabled(False)
        self._update_progress_start("flatpak_updates", "Checking Flatpak updates …" if english else "Flatpak-Updates werden gesucht …")
        self.status.setText("Checking Flatpak updates …" if english else "Flatpak-Updates werden gesucht …")

        def scan():
            found = []
            errors = []
            for scope, flag in (("user", "--user"), ("system", "--system")):
                # remote-ls erwartet das Remote als Positionsargument. Ohne
                # "flathub" wird die Update-Abfrage nicht zuverlässig ausgeführt.
                flatpak_args = ["flatpak", "remote-ls", "--updates", "--all", "--columns=ref", flag]
                rc, output = flatpak_user_cmd(flatpak_args) if scope == "user" else cmd(flatpak_args)
                if rc != 0:
                    errors.append((scope, output.strip()))
                    continue
                for line in output.splitlines():
                    ref = line.strip()
                    if not ref or ref.lower() == "ref" or not (ref.startswith("app/") or ref.startswith("runtime/")):
                        continue
                    found.append((scope, ref))
            # Ein Ref kann in beiden Installationen vorkommen und bleibt dann getrennt auswählbar.
            return sorted(set(found), key=lambda item: (item[0], item[1])), errors

        self.flatpak_update_scan_job = FunctionJob(scan)
        def ready(result):
            self._update_progress_finish("flatpak_updates")
            self.flatpak_update_btn.setEnabled(True)
            updates, errors = result
            if not updates:
                self.status.setText("No Flatpak updates available." if english else "Keine Flatpak-Updates verfügbar.")
                message = "No application or runtime updates are available." if english else "Es sind keine App- oder Runtime-Updates verfügbar."
                if errors:
                    message += "\n\n" + ("Some installation scopes could not be checked:" if english else "Einige Installationsbereiche konnten nicht geprüft werden:")
                    message += "\n" + "\n".join(f"{scope}: {output}" for scope, output in errors)
                    QMessageBox.warning(self, "Flatpak", message)
                else:
                    QMessageBox.information(self, "Flatpak", message)
                return

            dlg = QDialog(self)
            dlg.setWindowTitle("Available Flatpak updates" if english else "Verfügbare Flatpak-Updates")
            dlg.resize(760, 560)
            layout = QVBoxLayout(dlg)
            update_count = len(updates)
            if english:
                intro_text = ("1 update found. Applications and runtimes are included." if update_count == 1 else
                              f"{update_count} updates found. Applications and runtimes are included.")
            else:
                intro_text = ("1 Update gefunden. Anwendungen und Laufzeitumgebungen sind enthalten." if update_count == 1 else
                              f"{update_count} Updates gefunden. Anwendungen und Laufzeitumgebungen sind enthalten.")
            intro = QLabel(intro_text)
            layout.addWidget(intro)
            select_all = QCheckBox("Select all" if english else "Alle auswählen")
            select_all.setChecked(True)
            layout.addWidget(select_all)
            scroll = QScrollArea(); scroll.setWidgetResizable(True)
            content = QWidget(); rows_layout = QVBoxLayout(content)
            checks = []
            for scope, ref in updates:
                kind = "Runtime" if ref.startswith("runtime/") else "Application"
                kind_label = ("Runtime" if english else "Laufzeit") if kind == "Runtime" else ("Application" if english else "Anwendung")
                scope_label = ("User" if scope == "user" else "System") if english else ("Benutzer" if scope == "user" else "System")
                check = QCheckBox(f"{ref.split('/')[1]}   ·   {kind_label}   ·   {scope_label}")
                check.setChecked(True)
                check.setProperty("flatpak_scope", scope)
                check.setProperty("flatpak_ref", ref)
                checks.append(check); rows_layout.addWidget(check)
            rows_layout.addStretch(1)
            scroll.setWidget(content); layout.addWidget(scroll, 1)
            select_all.toggled.connect(lambda checked: [item.setChecked(checked) for item in checks])
            buttons = QDialogButtonBox()
            update_selected = buttons.addButton("Update selected" if english else "Ausgewählte aktualisieren", QDialogButtonBox.AcceptRole)
            update_all = buttons.addButton("Update all" if english else "Alle aktualisieren", QDialogButtonBox.ActionRole)
            close_btn = buttons.addButton(QDialogButtonBox.Close)
            close_btn.setText("Close" if english else "Schließen")
            buttons.rejected.connect(dlg.reject)
            close_btn.clicked.connect(dlg.reject)
            layout.addWidget(buttons)

            def start_updates(all_items=False):
                selected = updates if all_items else [(item.property("flatpak_scope"), item.property("flatpak_ref")) for item in checks if item.isChecked()]
                if not selected:
                    QMessageBox.information(dlg, "Flatpak", "Select at least one update." if english else "Bitte mindestens ein Update auswählen.")
                    return
                question = (f"Install {len(selected)} selected update(s)?" if english else f"{len(selected)} ausgewählte Updates installieren?")
                confirm = QMessageBox(dlg)
                confirm.setIcon(QMessageBox.Question)
                confirm.setWindowTitle("Flatpak")
                confirm.setText(question)
                confirm.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
                confirm.setDefaultButton(QMessageBox.No)
                yes_button = confirm.button(QMessageBox.Yes)
                no_button = confirm.button(QMessageBox.No)
                if english:
                    yes_button.setText("Yes")
                    no_button.setText("No")
                else:
                    yes_button.setText("Ja")
                    no_button.setText("Nein")
                if confirm.exec() != QMessageBox.Yes:
                    return
                dlg.accept()
                self.flatpak_update_btn.setEnabled(False)
                self.set_busy(True)
                self._update_progress_start("flatpak_update_install", "Installing Flatpak updates …" if english else "Flatpak-Updates werden installiert …")
                self.status.setText("Installing Flatpak updates …" if english else "Flatpak-Updates werden installiert …")
                progress = ActionProgressDialog(
                    self,
                    "Installing Flatpak updates" if english else "Flatpak-Updates installieren",
                    (f"Installing {len(selected)} selected Flatpak update(s)." if english
                     else f"{len(selected)} ausgewählte Flatpak-Updates werden installiert."),
                    english=english, settings=self.settings,
                    setting_key="progress/auto_close_after_success")
                progress.set_progress(0, "Preparing Flatpak updates" if english else "Flatpak-Updates werden vorbereitet")
                results = []
                details = []
                current_index = {"value": 0}

                def user_command(args):
                    uid = int(os.environ.get("PKEXEC_UID", os.environ.get("SUDO_UID", os.getuid())))
                    account = pwd.getpwuid(uid)
                    if os.geteuid() != 0 or uid == os.getuid():
                        return args
                    runuser = shutil.which("runuser")
                    if not runuser:
                        raise RuntimeError("runuser is required to access the desktop user's Flatpak installation.")
                    user_env = [f"HOME={account.pw_dir}", f"USER={account.pw_name}",
                                f"LOGNAME={account.pw_name}",
                                f"XDG_CONFIG_HOME={Path(account.pw_dir) / '.config'}",
                                f"XDG_DATA_HOME={Path(account.pw_dir) / '.local' / 'share'}"]
                    return [runuser, "-u", account.pw_name, "--", "env", *user_env, *args]

                def start_next_flatpak_update():
                    index = current_index["value"]
                    if index >= len(selected):
                        self._update_progress_finish("flatpak_update_install")
                        progress.finish(1 if any(item[2] != 0 for item in results) else 0)
                        self.set_busy(False)
                        self.flatpak_update_btn.setEnabled(True)
                        self.details.setPlainText("\n\n".join(details))
                        failures = [(scope, ref, output) for scope, ref, rc, output in results if rc != 0]
                        if failures:
                            self.status.setText("Some Flatpak updates failed." if english else "Einige Flatpak-Updates sind fehlgeschlagen.")
                            QMessageBox.warning(self, "Flatpak", ("Some updates could not be installed:" if english else "Einige Updates konnten nicht installiert werden:") + "\n\n" + "\n".join(ref for _scope, ref, _output in failures))
                        else:
                            self.status.setText("Flatpak updates completed." if english else "Flatpak-Updates abgeschlossen.")
                            QMessageBox.information(self, "Flatpak", "All selected Flatpak updates were installed." if english else "Alle ausgewählten Flatpak-Updates wurden installiert.")
                        if any(rc == 0 for _scope, _ref, rc, _output in results):
                            self._schedule_post_install_update_check()
                        self.load_flatpak_catalog()
                        return
                    scope, ref = selected[index]
                    progress.set_progress(int(index * 100 / len(selected)), ref)
                    progress.append_output(("Updating " if english else "Aktualisiere ") + ref)
                    args = ["flatpak", "update", "-y", "--noninteractive", scope_flag(scope), ref]
                    command = privileged(args) if scope == "system" else user_command(args)
                    job = CommandStreamJob(command)
                    self.flatpak_update_stream = job
                    def flatpak_output(line, index=index, ref=ref):
                        progress.append_output(line)
                        matches = re.findall(r"(?<!\d)(\d{1,3})\s*%", line)
                        if matches:
                            local_percent = max(0, min(99, int(matches[-1])))
                            overall = int((index * 100 + local_percent) / max(1, len(selected)))
                            progress.set_progress(overall, ref)
                        elif line.strip():
                            progress.set_progress(None, ref)
                    job.output.connect(flatpak_output)
                    def one_finished(rc, output, scope=scope, ref=ref, index=index):
                        results.append((scope, ref, rc, output))
                        details.append(output.strip() or f"{ref}: exit {rc}")
                        current_index["value"] = index + 1
                        progress.set_progress(int(current_index["value"] * 100 / len(selected)), ref)
                        start_next_flatpak_update()
                    job.finished_text.connect(one_finished)
                    job.start()

                start_next_flatpak_update()
                progress.exec()

            def scope_flag(scope):
                return "--user" if scope == "user" else "--system"
            update_selected.clicked.connect(lambda: start_updates(False))
            update_all.clicked.connect(lambda: start_updates(True))
            if errors:
                intro.setText(intro.text() + "\n" + ("Warning: one installation scope could not be checked." if english else "Hinweis: Ein Installationsbereich konnte nicht geprüft werden."))
            self.status.setText((f"{len(updates)} Flatpak update(s) available." if english else f"{len(updates)} Flatpak-Updates verfügbar."))
            dlg.exec()
        self.flatpak_update_scan_job.result.connect(ready)
        def flatpak_scan_failed(error):
            self._update_progress_finish("flatpak_updates")
            self.flatpak_update_btn.setEnabled(True)
            self.status.setText("Flatpak update check failed" if english else "Flatpak-Updateprüfung fehlgeschlagen")
            QMessageBox.warning(self, "Flatpak", str(error))
        self.flatpak_update_scan_job.failed.connect(flatpak_scan_failed)
        self.flatpak_update_scan_job.start()

    def show_snap_cleanup_dialog(self):
        """Zeigt deaktivierte Snap-Revisionen und gespeicherte Snapshots zur gezielten Bereinigung."""
        english = self.language == "en"
        if not shutil.which("snap"):
            QMessageBox.warning(self, "Snap", "Snap is not installed." if english else "Snap ist nicht installiert.")
            return
        self.status.setText("Checking old Snap revisions and saved snapshots …" if english
                            else "Prüfe alte Snap-Revisionen und Sicherungen …")
        self.set_busy(True)

        def inspect_snap():
            revisions, snapshots = [], []
            result = subprocess.run(["snap", "list", "--all"], text=True,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120)
            if result.returncode != 0:
                raise RuntimeError(result.stdout.strip() or "snap list --all failed")
            for line in result.stdout.splitlines()[1:]:
                parts = line.split()
                if len(parts) >= 6 and parts[-1].lower() == "disabled":
                    revisions.append((parts[0], parts[2], parts[1]))
            saved = subprocess.run(["snap", "saved"], text=True, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, timeout=120)
            if saved.returncode == 0:
                for line in saved.stdout.splitlines()[1:]:
                    parts = line.split()
                    if len(parts) >= 2 and parts[0].isdigit():
                        snapshots.append((parts[0], parts[1]))
            return revisions, sorted(set(snapshots), key=lambda item: (int(item[0]), item[1]))

        self.snap_cleanup_scan_job = FunctionJob(inspect_snap)

        def scan_ready(result):
            self.set_busy(False)
            revisions, snapshots = result
            if not revisions and not snapshots:
                QMessageBox.information(self, "Snap",
                    "No disabled revisions or saved snapshots were found." if english
                    else "Es wurden keine alten Snap-Revisionen oder Snap-Sicherungen gefunden.")
                self.status.setText("Snap is already clean." if english else "Snap ist bereits aufgeräumt.")
                return
            dlg = QDialog(self)
            dlg.setWindowTitle("Clean up Snap" if english else "Snap aufräumen")
            dlg.resize(680, 480)
            layout = QVBoxLayout(dlg)
            intro = QLabel(
                "Select old revisions and backup sets to remove. Active revisions are protected."
                if english else
                "Wähle alte Revisionen und Sicherungen zum Entfernen aus. Aktive Revisionen bleiben geschützt."
            )
            intro.setWordWrap(True)
            layout.addWidget(intro)
            listing = QListWidget()
            listing.setSelectionMode(QAbstractItemView.NoSelection)
            entries = []
            for name, revision, version in revisions:
                label = (f"Old revision: {name} · revision {revision} · {version}" if english
                         else f"Alte Revision: {name} · Revision {revision} · {version}")
                item = QListWidgetItem(label)
                item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
                item.setCheckState(Qt.Checked)
                listing.addItem(item)
                entries.append(("revision", name, revision))
            for set_id, snap_name in snapshots:
                label = (f"Saved backup: set {set_id} · {snap_name}" if english
                         else f"Snap-Sicherung: Satz {set_id} · {snap_name}")
                item = QListWidgetItem(label)
                item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
                item.setCheckState(Qt.Checked)
                listing.addItem(item)
                entries.append(("snapshot", set_id, snap_name))
            layout.addWidget(listing, 1)
            buttons = QDialogButtonBox(QDialogButtonBox.Cancel | QDialogButtonBox.Ok)
            buttons.button(QDialogButtonBox.Ok).setText("Remove selected" if english else "Ausgewählte entfernen")
            buttons.button(QDialogButtonBox.Cancel).setText("Cancel" if english else "Abbrechen")
            buttons.accepted.connect(dlg.accept)
            buttons.rejected.connect(dlg.reject)
            layout.addWidget(buttons)
            if dlg.exec() != QDialog.Accepted:
                self.status.setText("Snap cleanup cancelled." if english else "Snap-Aufräumen abgebrochen.")
                return
            selected = [entry for index, entry in enumerate(entries)
                        if listing.item(index).checkState() == Qt.Checked]
            if not selected:
                self.status.setText("Nothing selected." if english else "Nichts ausgewählt.")
                return
            self.status.setText("Removing selected Snap data …" if english else "Ausgewählte Snap-Daten werden entfernt …")
            self.set_busy(True)

            def remove_selected(report, emit_output):
                outputs, failures = [], []
                total = len(selected)
                for index, entry in enumerate(selected, 1):
                    if entry[0] == "revision":
                        label = f"{entry[1]} · revision {entry[2]}"
                        command = privileged(["snap", "remove", entry[1], "--revision", entry[2]])
                    else:
                        label = f"snapshot set {entry[1]}"
                        command = privileged(["snap", "forget", entry[1]])
                    report(index - 1, total, label)
                    chunks = []
                    def capture(line):
                        chunks.append(line)
                        emit_output(line)
                    try:
                        rc = run_snap_command_live(command, capture, timeout=600)
                    except Exception as error:
                        rc = 1
                        chunks.append(str(error))
                        emit_output(str(error))
                    output_text = "\\n".join(chunks)
                    if output_text.strip():
                        outputs.append(output_text)
                    if rc != 0:
                        failures.append(" ".join(command[1:]) + ": " + output_text)
                    report(index, total, label)
                return outputs, failures

            progress = ActionProgressDialog(
                self,
                "Clean up Snap" if english else "Snap aufräumen",
                ("Selected old revisions and backups are being removed. Please wait."
                 if english else
                 "Die ausgewählten alten Revisionen und Sicherungen werden entfernt. Bitte warten."),
                english=english, settings=self.settings,
                setting_key="progress/auto_close_after_success"
            )
            progress.progress.setRange(0, 100)
            progress.progress.setValue(0)
            progress._snap_activity_value = 0
            self.snap_cleanup_job = FunctionJob(remove_selected, with_progress_detail_output=True)

            def append_cleanup_output(line):
                progress.append_output(line)
                progress._snap_activity_value = min(95, progress._snap_activity_value + 1)
                progress.progress.setValue(progress._snap_activity_value)

            def update_cleanup_progress(done, total, message):
                if total > 1 and done > 0:
                    progress.progress.setValue(min(95, int(done * 100 / total)))
                progress.current.setText(("Current: " if english else "Aktuell: ") + message)

            self.snap_cleanup_job.output.connect(append_cleanup_output)
            self.snap_cleanup_job.progress_detail.connect(update_cleanup_progress)
            progress.close_button.setText("Removal in progress …" if english else "Löschung läuft …")

            def cleanup_ready(result):
                self.set_busy(False)
                outputs, failures = result
                if outputs:
                    self.details.setPlainText("\\n\\n".join(outputs))
                progress.progress.setRange(0, 100)
                progress.finish(1 if failures else 0)
                if failures:
                    self.status.setText("Snap cleanup completed with errors." if english
                                         else "Snap-Aufräumen mit Fehlern beendet.")
                else:
                    self.status.setText("Snap cleanup completed." if english
                                         else "Snap-Aufräumen abgeschlossen.")
                if failures:
                    progress.append_output(("\\nSome items could not be removed:\\n" if english
                                            else "\\nEinige Einträge konnten nicht entfernt werden:\\n")
                                           + "\\n".join(failures))

            def cleanup_failed(error):
                self.set_busy(False)
                progress.append_output(str(error))
                progress.progress.setRange(0, 100)
                progress.finish(1)
                self.status.setText(("Snap cleanup failed: " if english else "Snap-Aufräumen fehlgeschlagen: ") + str(error))

            self.snap_cleanup_job.result.connect(cleanup_ready)
            self.snap_cleanup_job.failed.connect(cleanup_failed)
            QTimer.singleShot(0, lambda job=self.snap_cleanup_job: job.start())
            progress.exec()

        self.snap_cleanup_scan_job.result.connect(scan_ready)
        self.snap_cleanup_scan_job.failed.connect(lambda error: (
            self.set_busy(False),
            QMessageBox.warning(self, "Snap",
                ("Could not inspect Snap data: " if english else "Snap-Daten konnten nicht geprüft werden: ") + str(error))
        ))
        self.snap_cleanup_scan_job.start()

    def show_flatpak_cleanup_dialog(self):
        """Findet ungenutzte Flatpak-Runtimes getrennt in Benutzer- und Systeminstallation."""
        if not shutil.which("flatpak"):
            QMessageBox.warning(
                self, "Flatpak",
                "Flatpak is not installed." if self.language == "en"
                else "Flatpak ist nicht installiert."
            )
            return

        scopes = (
            ["User installation", "System installation"] if self.language == "en"
            else ["Benutzerinstallation", "Systeminstallation"]
        )
        scope, accepted = QInputDialog.getItem(
            self,
            "Flatpak cleanup" if self.language == "en" else "Flatpak aufräumen",
            "Which installation should be checked?" if self.language == "en"
            else "Welche Installation soll geprüft werden?",
            scopes, 0, False
        )
        if not accepted:
            return
        system_scope = scope == scopes[1]
        scope_flag = "--system" if system_scope else "--user"
        scope_name = (
            ("system installation" if self.language == "en" else "Systeminstallation")
            if system_scope else
            ("user installation" if self.language == "en" else "Benutzerinstallation")
        )

        self.status.setText(
            (f"Checking unused runtimes in the {scope_name} …" if self.language == "en"
             else f"Suche nach ungenutzten Runtimes in der {scope_name} …")
        )
        self.set_busy(True)

        def preview():
            # Read-only preview: explicitly decline Flatpak's own confirmation prompt.
            result = subprocess.run(
                ["flatpak", "uninstall", "--unused", scope_flag],
                input="n\\n", text=True, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, timeout=180
            )
            return result.returncode, result.stdout

        self.flatpak_cleanup_preview_job = FunctionJob(preview)

        def preview_ready(result):
            self.set_busy(False)
            rc, output = result
            if rc not in (0, 1) and not output.strip():
                QMessageBox.warning(
                    self, "Flatpak",
                    ("Could not check unused runtimes.\\n\\n" if self.language == "en"
                     else "Ungenutzte Runtimes konnten nicht geprüft werden.\\n\\n") + output
                )
                return
            refs = list(dict.fromkeys(re.findall(r"(?m)^\\s*(runtime/[^\\s]+)", output)))
            if not refs:
                QMessageBox.information(
                    self,
                    "Cleanup" if self.language == "en" else "Aufräumen",
                    (f"No unused runtimes were found in the {scope_name}." if self.language == "en"
                     else f"In der {scope_name} wurden keine ungenutzten Runtimes gefunden.")
                )
                self.status.setText(
                    ("No unused runtimes found." if self.language == "en"
                     else "Keine ungenutzten Runtimes gefunden.")
                )
                return

            dlg = QDialog(self)
            dlg.setWindowTitle(
                "Confirm Flatpak cleanup" if self.language == "en"
                else "Flatpak-Aufräumen bestätigen"
            )
            dlg.resize(680, 440)
            layout = QVBoxLayout(dlg)
            intro = QLabel(
                (f"{len(refs)} unused runtimes/extensions in the {scope_name} can be removed. "
                 "Installed applications and app data will be kept.")
                if self.language == "en"
                else (f"{len(refs)} ungenutzte Runtimes/Erweiterungen in der {scope_name} können entfernt werden. "
                      "Installierte Anwendungen und App-Daten bleiben erhalten.")
            )
            intro.setWordWrap(True)
            layout.addWidget(intro)
            listing = QListWidget()
            listing.addItems(refs)
            listing.setSelectionMode(QAbstractItemView.NoSelection)
            layout.addWidget(listing, 1)
            buttons = QDialogButtonBox(QDialogButtonBox.Cancel | QDialogButtonBox.Ok)
            buttons.button(QDialogButtonBox.Ok).setText(
                "Clean up now" if self.language == "en" else "Jetzt aufräumen"
            )
            buttons.button(QDialogButtonBox.Cancel).setText(
                "Cancel" if self.language == "en" else "Abbrechen"
            )
            buttons.accepted.connect(dlg.accept)
            buttons.rejected.connect(dlg.reject)
            layout.addWidget(buttons)
            if dlg.exec() != QDialog.Accepted:
                self.status.setText(
                    "Cleanup cancelled – nothing was removed." if self.language == "en"
                    else "Aufräumen abgebrochen – nichts wurde entfernt."
                )
                return

            self.status.setText(
                (f"Removing unused runtimes from the {scope_name} …" if self.language == "en"
                 else f"Ungenutzte Runtimes aus der {scope_name} werden entfernt …")
            )
            self.set_busy(True)
            self.flatpak_cleanup_job = FunctionJob(
                lambda: cmd(["flatpak", "uninstall", "--unused", scope_flag, "--assumeyes"])
            )

            def cleanup_finished(cleanup_result):
                self.set_busy(False)
                cleanup_rc, cleanup_output = cleanup_result
                self.details.setPlainText(cleanup_output)
                if cleanup_rc == 0:
                    self.status.setText(
                        (f"Removed unused runtimes from the {scope_name}." if self.language == "en"
                         else f"Ungenutzte Runtimes aus der {scope_name} entfernt.")
                    )
                else:
                    self.status.setText(
                        ("Flatpak cleanup failed: " if self.language == "en"
                         else "Flatpak-Aufräumen fehlgeschlagen: ") + cleanup_output
                    )

            self.flatpak_cleanup_job.result.connect(cleanup_finished)
            self.flatpak_cleanup_job.failed.connect(
                lambda error: (
                    self.set_busy(False),
                    self.status.setText(
                        ("Flatpak cleanup error: " if self.language == "en"
                         else "Flatpak-Aufräumfehler: ") + str(error)
                    )
                )
            )
            self.flatpak_cleanup_job.start()

        self.flatpak_cleanup_preview_job.result.connect(preview_ready)
        self.flatpak_cleanup_preview_job.failed.connect(
            lambda error: (
                self.set_busy(False),
                self.status.setText(
                    ("Could not check Flatpak cleanup: " if self.language == "en"
                     else "Flatpak-Aufräumen konnte nicht geprüft werden: ") + str(error)
                )
            )
        )
        self.flatpak_cleanup_preview_job.start()

    def show_autoremove_dialog(self):
        if self.catalog_cache is None:
            QMessageBox.information(self, "Aufräumen", "Der Paketkatalog wird noch geladen.")
            return
        candidates = sorted(self.catalog_cache.get("autoremove", set()), key=str.casefold)
        if not candidates:
            QMessageBox.information(self, "Aufräumen", "Es werden keine nicht mehr benötigten Pakete gefunden.")
            return
        dlg = QDialog(self)
        dlg.setWindowTitle(f"Aufräumen bestätigen – {len(candidates)} Pakete")
        dlg.resize(720, 480)
        layout = QVBoxLayout(dlg)
        layout.addWidget(QLabel("Diese Pakete hat APT als nicht mehr benötigt erkannt. Sollen sie entfernt werden?"))
        listing = QListWidget()
        listing.addItems(candidates)
        listing.setSelectionMode(QAbstractItemView.NoSelection)
        layout.addWidget(listing, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.Cancel | QDialogButtonBox.Ok)
        buttons.button(QDialogButtonBox.Ok).setText("Jetzt aufräumen")
        buttons.button(QDialogButtonBox.Cancel).setText("Abbrechen")
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        layout.addWidget(buttons)
        self.translate_dialog(dlg)
        if dlg.exec() != QDialog.Accepted:
            self.status.setText("Aufräumen abgebrochen – keine Pakete entfernt")
            return
        # Beibehalten: die tatsächlich funktionierende APT-Autoremove-Ausführung.
        self.run_action_job(privileged(["apt", "-o", "APT::Status-Fd=2", "-y", "autoremove"]),
                            "Aufräumen", f"APT entfernt nicht mehr benötigte Pakete ({len(candidates)} gefunden).",
                            len(candidates))

    def mark(self,action):
        n=self.selected()
        if not n: QMessageBox.information(self,"LunaPaket","Bitte zuerst ein Paket auswählen."); return
        self.queue[n]=action; self.update_queue_label(); self.refresh_checkbox(n)
    def refresh_checkbox(self, name):
        model=self.table.package_model; installed=False
        for row,values in enumerate(model.rows):
            if values and values[0]==name: installed=model.installed[row]; break
        action=self.queue.get(name, ""); checked=installed
        if action in ("install","reinstall") or action.startswith("version:"): checked=True
        elif action in ("remove","purge"): checked=False
        # Das Modell-Signal darf checkbox_changed nicht als Benutzereingabe
        # interpretieren: sonst wird "purge" unmittelbar zu "remove".
        self._syncing_queue_checkbox = True
        try:
            model.set_checked_for_name(name,checked)
        finally:
            self._syncing_queue_checkbox = False

    def clear_queue(self):
        if self.flatpak_mode:
            self.flatpak_queue.clear()
            self.update_queue_label()
            model = self.table.package_model
            model.checked = list(model.installed)
            if model.rowCount():
                model.dataChanged.emit(model.index(0, 0), model.index(model.rowCount()-1, 0), [Qt.CheckStateRole])
            return
        self.queue.clear(); self.update_queue_label()
        model=self.table.package_model; model.checked=list(model.installed)
        if model.rowCount(): model.dataChanged.emit(model.index(0,0),model.index(model.rowCount()-1,0),[Qt.CheckStateRole])

    def commit(self):
        if not self.queue:
            return
        actions = dict(self.queue)
        self.status.setText("Checking changes in the background …" if self.language == "en" else "Änderungen werden im Hintergrund geprüft …")
        self.set_busy(True)
        self.preview_job = FunctionJob(lambda: self.build_preview(actions))
        self.preview_job.result.connect(lambda result: self.show_commit_preview(actions, result))
        self.preview_job.failed.connect(self.preview_failed)
        self.preview_job.start()

    @staticmethod
    def build_preview(actions):
        apt_commands = []
        groups = [("install", ["install"]), ("reinstall", ["install", "--reinstall"]), ("remove", ["remove"]), ("purge", ["purge"])]
        for action, apt_args in groups:
            names = [n for n, a in actions.items() if a == action]
            if names:
                apt_commands.append(["apt", "-s"] + apt_args + names)
        versions = [(n, a.split(":", 1)[1]) for n, a in actions.items() if a.startswith("version:")]
        for n, version in versions:
            apt_commands.append(["apt", "-s", "install", f"{n}={version}"])
        previews = []
        for command in apt_commands:
            rc, output = cmd(command)
            previews.append("$ " + " ".join(command) + "\n" + output)
            if rc != 0:
                raise RuntimeError(output or "APT-Simulation fehlgeschlagen")
        for n, a in actions.items():
            if a in ("hold", "unhold"):
                previews.append(f"$ apt-mark {a} {n}\nVersionssperre {'aktivieren' if a == 'hold' else 'aufheben'}")
        return "\n\n".join(previews) or "Keine APT-Änderungen."

    def preview_failed(self, error):
        self.set_busy(False)
        self.status.setText("Prüfung fehlgeschlagen")
        QMessageBox.critical(self, "APT-Prüfung fehlgeschlagen", str(error))

    def show_commit_preview(self, actions, preview):
        self.set_busy(False)
        dlg = QDialog(self)
        en = self.language == "en"
        dlg.setWindowTitle("Confirm package actions" if en else "Paketaktionen bestätigen")
        dlg.resize(800, 560)
        layout = QVBoxLayout(dlg)
        layout.addWidget(QLabel("Review the planned actions. Uncheck items to exclude individual actions." if en else "Prüfe die geplanten Aktionen. Entferne Häkchen, um einzelne Aktionen abzuwählen."))
        listing = QListWidget()
        labels = ({"install":"Install", "reinstall":"Reinstall", "remove":"Remove",
                   "purge":"Purge", "hold":"Hold version", "unhold":"Release version hold"} if en else
                  {"install":"Installieren", "reinstall":"Neu installieren", "remove":"Entfernen",
                   "purge":"Vollständig entfernen", "hold":"Version sperren", "unhold":"Versionssperre aufheben"})
        for name, action in actions.items():
            label = f"{labels.get(action, action)}: {name}"
            if action.startswith("version:"):
                label = (f"Install version {action.split(':', 1)[1]}: {name}" if en else
                         f"Version {action.split(':', 1)[1]} installieren: {name}")
            item = QListWidgetItem(label)
            item.setData(Qt.UserRole, name)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked)
            listing.addItem(item)
        layout.addWidget(listing, 2)
        layout.addWidget(QLabel("APT check (simulation; no changes have been made):" if en else "APT-Prüfung (Simulation, noch keine Änderungen ausgeführt):"))
        details = QTextEdit()
        details.setReadOnly(True)
        details.setPlainText(preview)
        layout.addWidget(details, 1)
        auto_close = QCheckBox("Close window after successful action" if en else "Fenster nach erfolgreicher Aktion schließen")
        self._bind_auto_close_preference(auto_close, "progress/auto_close_after_success")
        layout.addWidget(auto_close)
        buttons = QDialogButtonBox(QDialogButtonBox.Cancel | QDialogButtonBox.Ok)
        buttons.button(QDialogButtonBox.Ok).setText("Run now" if en else "Jetzt ausführen")
        buttons.button(QDialogButtonBox.Cancel).setText("Cancel" if en else "Abbrechen")
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        layout.addWidget(buttons)
        self.translate_dialog(dlg)
        if dlg.exec() != QDialog.Accepted:
            self.status.setText("Queued changes have been kept" if en else "Vorgemerkte Änderungen bleiben erhalten")
            return
        actions = {listing.item(i).data(Qt.UserRole): actions[listing.item(i).data(Qt.UserRole)]
                   for i in range(listing.count()) if listing.item(i).checkState() == Qt.Checked}
        if not actions:
            self.status.setText("Keine Paketaktionen ausgewählt")
            return
        commands = []
        groups = [("install", ["install"]), ("reinstall", ["install", "--reinstall"]),
                  ("remove", ["remove"]), ("purge", ["purge"])]
        versions = [(n, a.split(":", 1)[1]) for n, a in actions.items() if a.startswith("version:")]
        for action, apt_args in groups:
            names = [n for n, a in actions.items() if a == action]
            if names:
                commands.append(["apt", "-o", "APT::Status-Fd=2", "-y"] + apt_args + names)
        commands.extend([["apt", "-o", "APT::Status-Fd=2", "-y", "install", f"{n}={version}"] for n, version in versions])
        commands.extend([["apt-mark", a, n] for n, a in actions.items() if a in ("hold", "unhold")])
        if not commands:
            return
        has_installation = any(a in ("install", "reinstall") or a.startswith("version:") for a in actions.values())
        if has_installation and self.clean_cache_enabled:
            commands.append(["apt", "clean"])
        self.queue.clear()
        self.update_queue_label()
        shell = "set -e; " + " && ".join(" ".join("'" + x.replace("'", "'\\''") + "'" for x in c) for c in commands)
        expected = sum(1 for action in actions.values()
                       if action in ("install", "reinstall", "remove", "purge") or action.startswith("version:"))
        action_title = "Package actions" if self.language == "en" else "Paketaktionen"
        action_description = (
            f"{len(actions)} selected package action(s) are being executed."
            if self.language == "en" else
            f"{len(actions)} ausgewählte Paketaktion(en) werden ausgeführt."
        )
        self.run_action_job(privileged(["/bin/sh", "-c", shell]), action_title,
                            action_description, expected,
                            auto_close=auto_close.isChecked(), auto_close_key="progress/auto_close_after_success")

    def show_package_history(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("Paketverlauf")
        dialog.resize(850, 600)
        layout = QVBoxLayout(dialog)
        info = QLabel("Installierte, entfernte und aktualisierte Pakete. Der Verlauf ist auf maximal 1 MB begrenzt.")
        info.setWordWrap(True)
        layout.addWidget(info)
        view = QPlainTextEdit()
        view.setReadOnly(True)
        history = read_package_history()
        if self.language == "en":
            history = history.replace(r"\n", "\n")
            for de, en in (("Zeit:", "Time:"), ("Befehl:", "Command:"), ("Ergebnis:", "Result:"), ("Erfolgreich", "Successful"), ("Fehler (Exit-Code", "Error (exit code"), ("Paketänderungen:", "Package changes:"), ("Installiert:", "Installed:"), ("Entfernt:", "Removed:"), ("Aktualisiert:", "Upgraded:"), ("Erneut installiert:", "Reinstalled:")):
                history = history.replace(de, en)
        view.setPlainText(history if history else ("No package changes have been logged by LunaPaket yet." if self.language == "en" else "Noch keine Paketänderungen durch LunaPaket protokolliert."))
        layout.addWidget(view, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.rejected.connect(dialog.reject)
        buttons.accepted.connect(dialog.accept)
        layout.addWidget(buttons)
        self.translate_dialog(dialog)
        dialog.exec()

    def set_busy(self, busy):
        self._busy = bool(busy)

    @staticmethod
    def apt_status_progress(line):
        """Liest APTs maschinenlesbares dlstatus-/pmstatus-Protokoll."""
        clean = line.strip().lstrip("\x1b")
        fields = clean.split(":", 3)
        if len(fields) < 4:
            return None, None
        kind = fields[0].strip().lower()
        if kind == "dlstatus":
            # Format: dlstatus:AlreadyDownloaded:TotalPercentage:description
            try:
                percent = float(fields[2].strip())
            except (TypeError, ValueError):
                return None, None
            message = fields[3].strip() or "Pakete werden heruntergeladen"
            return max(0, min(99, round(percent))), message
        if kind == "pmstatus":
            # Format: pmstatus:package:TotalPercentage:description
            package = fields[1].strip()
            try:
                percent = float(fields[2].strip())
            except (TypeError, ValueError):
                return None, None
            message = fields[3].strip() or "Paket wird verarbeitet"
            label = f"{package} – {message}" if package else message
            return max(0, min(99, round(percent))), label
        return None, None

    def run_action_job(self, args, title, description, expected=0, auto_close=True, auto_close_key="progress/auto_close_after_success"):
        self.status.setText("Package operation in progress …" if self.language == "en" else "Paketaktion läuft …")
        self.set_busy(True)
        dialog = ActionProgressDialog(self, title, description, english=self.language == "en",
                                      settings=self.settings, setting_key=auto_close_key)
        # ActionProgressDialog already loaded the persisted preference.
        # Do not overwrite it with the method's legacy default argument.
        self.action_stream = StreamJob(args)
        completed = set()
        def output_line(line):
            dialog.append_output(line)
            apt_percent, apt_message = self.apt_status_progress(line)
            if apt_percent is not None:
                dialog.set_progress(apt_percent, apt_message)
                return
            # Fallback for APT versions without status-fd progress.
            match = re.match(r"^(?:Setting up|Removing|Purging|Unpacking)\s+([^ :]+)", line)
            if match:
                package = match.group(1)
                completed.add(package)
                percent = min(99, int(len(completed) * 100 / max(1, expected))) if expected else None
                dialog.set_progress(percent, package)
            elif line:
                dialog.set_progress(None, line[:180])
        self.action_stream.output.connect(output_line)
        def finished(code, output):
            dialog.finish(code)
            self.set_busy(False)
            self.details.setPlainText(output[-18000:])
            self.status.setText(("Package operation completed" if code == 0 else f"Package operation failed (APT code {code})") if self.language == "en" else ("Paketaktion abgeschlossen" if code == 0 else f"Paketaktion fehlgeschlagen (APT-Code {code})"))
            if code == 0:
                self.catalog_cache = None
                self._table_catalog_ready = False
                self.search_pkgs()
        self.action_stream.finished_text.connect(finished)
        self.action_stream.start()
        dialog.exec()

    def run_job(self,args):
        self.status.setText("APT is working in the background …" if self.language == "en" else "APT arbeitet im Hintergrund …"); self.set_busy(True)
        self.job=Job(args); self.job.finished_text.connect(self.job_done); self.job.start()
    def job_done(self,r,o):
        self.set_busy(False)
        self._catalog_activity_finish("apt")
        self.catalog_progress_bar.hide()
        self.details.setPlainText(o[-18000:])
        self.status.setText(("Completed" if r == 0 else "Error – see details below") if self.language == "en" else ("Abgeschlossen" if r==0 else "Fehler – Details unten"))
        if r == 0:
            self.catalog_cache = None
            self._table_catalog_ready = False
        self.search_pkgs()
    def update_lists(self):
        self.catalog_cache = None
        self._table_catalog_ready = False
        self._catalog_activity_start(
            "apt",
            "APT lädt Paketlisten von den Paketquellen herunter …" if self.language == "de"
            else "APT is downloading package lists from repositories …"
        )
        self.catalog_progress_bar.show()
        self.run_job(privileged(["apt","update"]))
    def upgrade(self):
        self.catalog_cache = None
        self._table_catalog_ready = False
        # Erst Paketlisten aktualisieren und Upgrade-Kandidaten ermitteln.
        self.status.setText("Updating package sources …" if self.language == "en" else "Paketquellen werden aktualisiert …")
        self.set_busy(True)
        self.upgrade_check_job = FunctionJob(self.check_upgrades)
        self.upgrade_check_job.result.connect(self.upgrade_check_done)
        self.upgrade_check_job.failed.connect(self.upgrade_check_failed)
        self.upgrade_check_job.start()

    @staticmethod
    def check_upgrades():
        rc, update_output = cmd(privileged(["apt", "update"]))
        partial_source_failure = rc != 0 and _apt_update_has_usable_indexes(update_output)
        if rc != 0 and not partial_source_failure:
            raise RuntimeError("Paketlisten konnten nicht aktualisiert werden.\n\n" + update_output)
        rc, listing = cmd(["apt", "list", "--upgradable"])
        if rc != 0:
            raise RuntimeError(listing or "Aktualisierungen konnten nicht ermittelt werden.")
        packages = [line.strip() for line in listing.splitlines()[1:] if line.strip() and "/" in line]
        # APT nennt bei der Upgrade-Simulation die Herkunft der Zielversion.
        # Debian-Sicherheitsquellen sind an security.debian.org bzw.
        # trixie-security/bookworm-security und Debian-Security erkennbar.
        rc, simulation = cmd(["apt", "-s", "full-upgrade"])
        if rc != 0:
            raise RuntimeError(simulation or "Sicherheitsaktualisierungen konnten nicht erkannt werden.")
        security_names = set()
        for line in simulation.splitlines():
            match = re.match(r"^Inst\s+(\S+).*\(([^)]*)\)", line)
            if not match:
                continue
            origin = match.group(2).lower()
            if ("security.debian.org" in origin or "debian-security" in origin or
                    "trixie-security" in origin or "bookworm-security" in origin or
                    "bullseye-security" in origin):
                security_names.add(match.group(1).split(":", 1)[0])
        security_packages = []
        for line in packages:
            name_arch = line.split()[0].split("/", 1)[0]
            if name_arch.split(":", 1)[0] in security_names:
                security_packages.append(line)
        if partial_source_failure:
            update_output = ("Paketlisten teilweise aktualisiert. Mindestens eine Paketquelle "
                             "hat einen Fehler gemeldet; erfolgreich geladene Quellen werden verwendet.\n\n"
                             + update_output)
        return update_output, packages, security_packages

    def upgrade_check_failed(self, error):
        en = self.language == "en"
        self.set_busy(False)
        self.status.setText("Update check failed" if en else "Aktualisierungsprüfung fehlgeschlagen")
        QMessageBox.critical(
            self,
            "System update failed" if en else "System aktualisieren",
            (str(error).replace("Paketlisten konnten nicht aktualisiert werden.", "Could not refresh package lists.")
                    .replace("Aktualisierungen konnten nicht ermittelt werden.", "Could not determine available updates.")
                    .replace("Sicherheitsaktualisierungen konnten nicht erkannt werden.", "Could not identify security updates.")
             if en else str(error))
        )

    def upgrade_check_done(self, result):
        update_output, packages, security_packages = result
        self.set_busy(False)
        en = self.language == "en"
        if not packages:
            self.status.setText("System is up to date" if en else "System ist auf dem neuesten Stand")
            QMessageBox.information(self, "System update" if en else "System aktualisieren",
                "No package updates are available.\n\nThe system is up to date." if en else
                "Es sind keine Paketaktualisierungen verfügbar.\n\nDas System ist aktuell.")
            return
        dlg = QDialog(self)
        dlg.setWindowTitle((f"Available updates – {len(packages)} packages" if en else f"Verfügbare Aktualisierungen – {len(packages)} Pakete"))
        dlg.resize(900, 590)
        lay = QVBoxLayout(dlg)
        lay.addWidget(QLabel(
            (f"{len(packages)} update(s) found, including {len(security_packages)} security update(s).\nNothing has been installed yet." if en else
             f"{len(packages)} Aktualisierung(en) gefunden, davon {len(security_packages)} Sicherheitsaktualisierung(en).\nNoch wurde nichts installiert.")
        ))
        table = QTableWidget(len(packages), 4)
        table.setHorizontalHeaderLabels(["Package", "New version", "Source / architecture", "Type"] if en else ["Paket", "Neue Version", "Quelle / Architektur", "Art"])
        table.setEditTriggers(QTableWidget.NoEditTriggers)
        table.setSelectionBehavior(QTableWidget.SelectRows)
        table.horizontalHeader().setStretchLastSection(True)
        security_set = {line.split()[0].split("/", 1)[0].split(":", 1)[0] for line in security_packages}
        for row, line in enumerate(packages):
            fields = line.split()
            name_arch = fields[0] if fields else line
            name = name_arch.split("/", 1)[0]
            version = fields[1] if len(fields) > 1 else ""
            source = fields[2].strip("[]") if len(fields) > 2 else ""
            is_security = name.split(":", 1)[0] in security_set
            kind = (("Security update" if is_security else "Regular update") if en else ("Sicherheitsupdate" if is_security else "Normales Update"))
            for col, value in enumerate((name, version, source, kind)):
                table.setItem(row, col, QTableWidgetItem(value))
        lay.addWidget(table, 3)
        lay.addWidget(QLabel("APT check and available packages:" if en else "APT-Prüfung und verfügbare Pakete:"))
        log = QTextEdit(); log.setReadOnly(True); log.setMaximumHeight(110)
        partial_source_failure = update_output.startswith("Paketlisten teilweise aktualisiert.")
        if partial_source_failure:
            summary = ("Some repositories reported errors; updates from successfully refreshed repositories are shown below.\n"
                       if en else
                       "Mindestens eine Paketquelle hat einen Fehler gemeldet. Aktualisierungen aus erfolgreich geladenen Quellen werden trotzdem angezeigt.\n")
        else:
            summary = "Package lists updated successfully.\n" if en else "Paketlisten erfolgreich aktualisiert.\n"
        log.setPlainText(summary + "\n".join(packages))
        lay.addWidget(log, 1)
        auto_close = QCheckBox("Close window after successful action" if en else "Fenster nach erfolgreicher Aktion schließen")
        self._bind_auto_close_preference(auto_close, "progress/auto_close_after_success")
        lay.addWidget(auto_close)
        buttons = QDialogButtonBox()
        cancel = buttons.addButton("Cancel" if en else "Abbrechen", QDialogButtonBox.RejectRole)
        security_btn = None
        if security_packages:
            security_btn = buttons.addButton("Install security updates only" if en else "Nur Sicherheitsupdates installieren", QDialogButtonBox.ActionRole)
        all_btn = buttons.addButton("Install all updates" if en else "Alle Aktualisierungen installieren", QDialogButtonBox.AcceptRole)
        lay.addWidget(buttons)
        choice = {"mode": None}
        cancel.clicked.connect(dlg.reject)
        all_btn.clicked.connect(lambda: (choice.update(mode="all"), dlg.accept()))
        if security_btn:
            security_btn.clicked.connect(lambda: (choice.update(mode="security"), dlg.accept()))
        if dlg.exec() != QDialog.Accepted or not choice["mode"]:
            self.status.setText("Update cancelled – nothing installed" if en else "Aktualisierung abgebrochen – nichts installiert")
            return
        selected = security_packages if choice["mode"] == "security" else packages
        self.start_upgrade_install(selected, security_only=(choice["mode"] == "security"), auto_close=auto_close.isChecked(),
                                   auto_close_key="progress/auto_close_after_success")

    def start_upgrade_install(self, packages, security_only=False, auto_close=True, auto_close_key="progress/auto_close_after_success"):
        en = self.language == "en"
        if en:
            title = "Installing security updates" if security_only else "Updating system"
            description = f"Installing {len(packages)} package update(s)."
        else:
            title = "Sicherheitsaktualisierungen installieren" if security_only else "System wird aktualisiert"
            description = f"{len(packages)} Paketaktualisierung(en) werden installiert."
        progress = ActionProgressDialog(self, title, description, english=en,
                                        settings=self.settings, setting_key=auto_close_key)
        # Keep the persisted checkbox state loaded by ActionProgressDialog.
        self.set_busy(True)
        if security_only:
            names = [line.split()[0].split("/", 1)[0] for line in packages]
            args = privileged(["apt", "-o", "APT::Status-Fd=2", "-y", "--only-upgrade", "install", *names])
        else:
            args = privileged(["apt", "-o", "APT::Status-Fd=2", "-y", "full-upgrade"])
        self.upgrade_stream = StreamJob(args)
        unpacked = set()
        configured = set()

        def upgrade_output_line(line):
            progress.append_output(line)
            apt_percent, apt_message = self.apt_status_progress(line)
            if apt_percent is not None:
                progress.set_progress(apt_percent, apt_message)
                return
            # dpkg progress output follows the system locale; normalize the
            # common German and English package-action prefixes for the UI.
            unpack_match = re.match(r"^(?:Unpacking|Preparing to unpack|Entpacken von|Entpacke)\s+([^ :]+)", line)
            setup_match = re.match(r"^(?:Setting up|Einrichten von|Richte ein)\s+([^ :]+)", line)
            if unpack_match:
                package = unpack_match.group(1)
                unpacked.add(package)
                percent = min(50, int(len(unpacked) * 50 / max(1, len(packages))))
                progress.set_progress(percent, package + (" (Unpacking)" if en else " (Entpacken)"))
            elif setup_match:
                package = setup_match.group(1)
                configured.add(package)
                percent = 50 + min(49, int(len(configured) * 49 / max(1, len(packages))))
                progress.set_progress(percent, package + (" (Configuring)" if en else " (Einrichten)"))
            elif line:
                progress.set_progress(None, line[:180])

        self.upgrade_stream.output.connect(upgrade_output_line)
        def finished(rc, output):
            progress.finish(rc)
            self.set_busy(False)
            if rc == 0:
                self.status.setText(
                    ("Security updates completed" if security_only else "System update completed")
                    if en else
                    ("Sicherheitsaktualisierungen abgeschlossen" if security_only else "Systemaktualisierung abgeschlossen")
                )
                self._schedule_post_install_update_check()
                self.catalog_cache = None
                self._table_catalog_ready = False
            else:
                self.status.setText("Update failed" if en else "Fehler bei der Aktualisierung")
            self.search_pkgs()
        self.upgrade_stream.finished_text.connect(finished)
        self.upgrade_stream.start()
        progress.exec()


    def _security_deferred(self):
        raw = self.settings.value("security/deferred", "{}")
        try:
            value = json.loads(raw) if isinstance(raw, str) else dict(raw)
            return value if isinstance(value, dict) else {}
        except Exception:
            return {}

    def _security_history(self):
        raw = self.settings.value("security/history", "[]")
        try:
            value = json.loads(raw) if isinstance(raw, str) else list(raw)
            return value if isinstance(value, list) else []
        except Exception:
            return []

    def _save_security_history(self, action, package, version, result):
        from datetime import datetime
        history = self._security_history()
        history.insert(0, {"time": datetime.now().astimezone().strftime("%d.%m.%Y %H:%M"),
                           "action": action, "package": package, "version": version, "result": result})
        self.settings.setValue("security/history", json.dumps(history[:250], ensure_ascii=False))
        self.settings.sync()

    def configure_security_timer(self):
        enabled = self.settings.value("security/auto_check", False, type=bool)
        minutes = max(15, self.settings.value("security/check_interval_minutes", 360, type=int))
        self.security_auto_timer.stop()
        if enabled:
            self.security_auto_timer.start(minutes * 60 * 1000)

    def check_security_updates_silently(self):
        if getattr(self, "_security_check_running", False) or getattr(self, "_busy", False):
            return
        self._security_check_running = True
        self.security_silent_job = FunctionJob(self.find_security_updates)
        def done(items):
            self._security_check_running = False
            active = [x for x in items if not x["deferred"]]
            self.status.setText((f"Automatic security check: {len(active)} pending security updates" if self.language == "en" else f"Automatische Sicherheitsprüfung: {len(active)} offene Sicherheitsupdates"))
            previous = self.settings.value("security/last_count", -1, type=int)
            self.settings.setValue("security/last_count", len(active))
            self.settings.setValue("security/last_check", __import__("datetime").datetime.now().astimezone().strftime("%d.%m.%Y %H:%M"))
            if len(active) > max(0, previous):
                self.status.setText((f"New security updates found: {len(active)}" if self.language == "en" else f"Neue Sicherheitsupdates gefunden: {len(active)}"))
        def failed(error):
            self._security_check_running = False
            self.status.setText("Automatic security check failed" if self.language == "en" else "Automatische Sicherheitsprüfung fehlgeschlagen")
        self.security_silent_job.result.connect(done)
        self.security_silent_job.failed.connect(failed)
        self.security_silent_job.start()

    @staticmethod
    def find_security_updates():
        rc, update_out = cmd(privileged(["apt", "update"]))
        partial_source_failure = rc != 0 and _apt_update_has_usable_indexes(update_out)
        if rc and not partial_source_failure:
            raise RuntimeError("Paketlisten konnten nicht aktualisiert werden:\n" + update_out)
        rc, listing = cmd(["apt", "list", "--upgradable"])
        if rc:
            raise RuntimeError(listing)
        items = []
        for line in listing.splitlines()[1:]:
            fields = line.strip().split()
            if len(fields) < 2 or "/" not in fields[0]:
                continue
            package_arch = fields[0].split("/", 1)[0]
            package = package_arch.split(":", 1)[0]
            candidate = fields[1]
            rc, policy = cmd(["apt-cache", "policy", package])
            if rc:
                continue
            # APT kennzeichnet die installierte Version ggf. mit "***".
            # Verfügbare Kandidatenversionen stehen dagegen als normale
            # eingerückte Zeile "<Version> <Priorität>" in der Versionstabelle.
            # Beide Formen müssen ausgewertet werden, sonst werden gerade
            # noch nicht installierte Sicherheitsupdates übersehen.
            security_origins = []
            candidate_block = False
            for row in policy.splitlines():
                stripped = row.strip()
                if stripped.startswith("*** "):
                    parts = stripped[4:].split()
                    version_token = parts[0] if parts else ""
                    candidate_block = (version_token == candidate)
                    continue

                version_match = re.match(r"^\s+(\S+)\s+\d+\s*$", row)
                if version_match:
                    candidate_block = (version_match.group(1) == candidate)
                    continue

                if candidate_block:
                    low = stripped.lower()
                    # Debian-Sicherheitsarchive können über Codenamen oder
                    # bewegliche Suites sowie über den offiziellen Hostnamen
                    # identifiziert werden.
                    suite_security = bool(re.search(
                        r"(?:^|[\s/])(?:old)?stable-security(?:[/\s]|$)", low
                    ))
                    if ("security.debian.org" in low or "debian-security" in low or
                        "trixie-security" in low or "bookworm-security" in low or
                        "bullseye-security" in low or suite_security):
                        security_origins.append(stripped)
            if security_origins:
                rc, installed = cmd(["dpkg-query", "-W", "-f=${Version}", package])
                items.append({"package": package, "candidate": candidate,
                              "installed": installed.strip() if rc == 0 else "nicht installiert",
                              "origin": "; ".join(security_origins)})
        return items

    def manage_security_updates(self):
        self.status.setText("Searching for security updates …" if self.language == "en" else "Sicherheitsupdates werden gesucht …")
        self.set_busy(True)
        self.security_manage_job = FunctionJob(self.find_security_updates)
        self.security_manage_job.result.connect(self.security_updates_dialog)
        def failed(error):
            self.set_busy(False)
            self.status.setText(
                ("Security update check failed: " if self.language == "en" else
                 "Sicherheitsupdate-Prüfung fehlgeschlagen: ") + str(error)
            )
            QMessageBox.critical(self, "Sicherheitsupdates", str(error))
        self.security_manage_job.failed.connect(failed)
        self.security_manage_job.start()

    def security_updates_dialog(self, items):
        self.set_busy(False)
        count = len(items)
        self.status.setText(
            (f"Security update check complete: {count} found" if self.language == "en" else
             f"Sicherheitsupdate-Prüfung abgeschlossen: {count} gefunden")
        )
        deferred = self._security_deferred()
        for item in items:
            item["deferred"] = deferred.get(item["package"]) == item["candidate"]
        dlg = QDialog(self); dlg.setWindowTitle("Manage security updates" if self.language == "en" else "Sicherheitsupdates verwalten"); dlg.resize(980, 650)
        layout = QVBoxLayout(dlg)
        active = sum(not x["deferred"] for x in items)
        summary = (f"{len(items)} security update(s) found · {active} active · {len(items)-active} deferred" if self.language == "en" else f"{len(items)} Sicherheitsupdate(s) gefunden · {active} aktiv · {len(items)-active} zurückgestellt")
        layout.addWidget(QLabel(summary))
        table = QTableWidget(len(items), 6)
        table.setHorizontalHeaderLabels(["Auswahl", "Paket", "Installiert", "Verfügbar", "Status", "Sicherheitsquelle"])
        table.setEditTriggers(QTableWidget.NoEditTriggers); table.horizontalHeader().setStretchLastSection(True)
        table.setSelectionBehavior(QTableWidget.SelectRows)
        for row, item in enumerate(items):
            check = QTableWidgetItem()
            check.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
            check.setCheckState(Qt.Unchecked if item["deferred"] else Qt.Checked)
            table.setItem(row, 0, check)
            values = [item["package"], item["installed"], item["candidate"],
                      "Zurückgestellt" if item["deferred"] else "Bereit", item["origin"]]
            for col, value in enumerate(values, 1):
                table.setItem(row, col, QTableWidgetItem(value))
        layout.addWidget(table, 1)
        controls = QHBoxLayout()
        defer_btn = QPushButton("Ausgewählte zurückstellen")
        restore_btn = QPushButton("Ausgewählte wieder aktivieren")
        search_btn = QPushButton("Jetzt nach Updates suchen")
        install_btn = QPushButton("Ausgewählte installieren")
        history_btn = QPushButton("Verlauf anzeigen")
        controls.addWidget(defer_btn); controls.addWidget(restore_btn); controls.addWidget(search_btn); controls.addWidget(install_btn); controls.addWidget(history_btn)
        layout.addLayout(controls)
        auto = QCheckBox("Automatisch nach Sicherheitsupdates suchen")
        auto.setChecked(self.settings.value("security/auto_check", False, type=bool))
        interval = QComboBox()
        interval.addItem("Alle 15 Minuten", 15); interval.addItem("Alle 30 Minuten", 30)
        interval.addItem("Stündlich", 60); interval.addItem("Alle 6 Stunden", 360)
        interval.addItem("Täglich", 1440)
        current = self.settings.value("security/check_interval_minutes", 360, type=int)
        ix = interval.findData(current)
        interval.setCurrentIndex(ix if ix >= 0 else 3)
        auto_row = QHBoxLayout(); auto_row.addWidget(auto); auto_row.addWidget(QLabel("Prüfintervall:")); auto_row.addWidget(interval); auto_row.addStretch()
        layout.addLayout(auto_row)
        close = QPushButton("Schließen"); layout.addWidget(close)
        def selected_items():
            return [items[r] for r in range(table.rowCount())
                    if table.item(r,0).checkState() == Qt.Checked]
        def save_auto():
            self.settings.setValue("security/auto_check", auto.isChecked())
            self.settings.setValue("security/check_interval_minutes", interval.currentData())
            self.settings.sync(); self.configure_security_timer()
        auto.toggled.connect(lambda _=None: save_auto()); interval.currentIndexChanged.connect(lambda _=None: save_auto())
        def defer_selected():
            d = self._security_deferred()
            for item in selected_items():
                d[item["package"]] = item["candidate"]
                self._save_security_history("Zurückgestellt", item["package"], item["candidate"], "Gespeichert")
            self.settings.setValue("security/deferred", json.dumps(d, ensure_ascii=False)); self.settings.sync()
            dlg.accept(); self.manage_security_updates()
        def restore_selected():
            d = self._security_deferred()
            for item in selected_items():
                d.pop(item["package"], None)
                self._save_security_history("Wieder aktiviert", item["package"], item["candidate"], "Gespeichert")
            self.settings.setValue("security/deferred", json.dumps(d, ensure_ascii=False)); self.settings.sync()
            dlg.accept(); self.manage_security_updates()
        def install_selected():
            chosen = selected_items()
            if not chosen:
                QMessageBox.information(dlg, "Sicherheitsupdates", "Bitte mindestens ein Update auswählen."); return
            names = [x["package"] for x in chosen]
            preview_rc, preview = cmd(["apt", "-s", "--only-upgrade", "install", *names])
            if preview_rc:
                QMessageBox.critical(dlg, "APT-Vorschau fehlgeschlagen", preview); return
            # Begrenzter Bestätigungsdialog: lange Paket-/APT-Ausgaben laufen
            # in einem Scrollfeld, die Aktionsknöpfe bleiben immer sichtbar.
            english = self.language == "en"
            confirm = QDialog(dlg)
            confirm.setWindowTitle(
                "Install security updates" if english else "Sicherheitsupdates installieren"
            )
            confirm_layout = QVBoxLayout(confirm)
            heading = QLabel(
                "The following security updates will be installed:" if english
                else "Folgende Sicherheitsupdates werden installiert:"
            )
            confirm_layout.addWidget(heading)
            preview_view = QPlainTextEdit()
            preview_view.setReadOnly(True)
            preview_view.setLineWrapMode(QPlainTextEdit.NoWrap)
            preview_view.setPlainText("\\n".join(names) + "\\n\\n" + preview[-12000:])
            confirm_layout.addWidget(preview_view, 1)
            buttons = QDialogButtonBox(
                (QDialogButtonBox.Yes | QDialogButtonBox.No)
            )
            buttons.button(QDialogButtonBox.Yes).setText(
                "Install updates" if english else "Updates installieren"
            )
            buttons.button(QDialogButtonBox.No).setText(
                "Cancel" if english else "Abbrechen"
            )
            buttons.button(QDialogButtonBox.No).setDefault(True)
            buttons.accepted.connect(confirm.accept)
            buttons.rejected.connect(confirm.reject)
            confirm_layout.addWidget(buttons)
            screen = self.screen()
            if screen is not None:
                available = screen.availableGeometry()
                confirm.resize(min(760, max(520, available.width() - 100)),
                               min(560, max(360, available.height() - 100)))
            else:
                confirm.resize(720, 520)
            if confirm.exec() != QDialog.Accepted:
                return
            dlg.accept()
            self.run_security_install(chosen)
        def show_history():
            hist = self._security_history()
            hd = QDialog(dlg); hd.setWindowTitle("Sicherheitsupdate-Verlauf"); hd.resize(760,500)
            hl = QVBoxLayout(hd); view = QTableWidget(len(hist),5)
            view.setHorizontalHeaderLabels(["Zeitpunkt","Aktion","Paket","Version","Ergebnis"])
            view.horizontalHeader().setStretchLastSection(True); view.setEditTriggers(QTableWidget.NoEditTriggers)
            for r,entry in enumerate(hist):
                for c,key in enumerate(("time","action","package","version","result")):
                    view.setItem(r,c,QTableWidgetItem(str(entry.get(key,""))))
            hl.addWidget(view); b=QPushButton("Schließen"); b.clicked.connect(hd.accept); hl.addWidget(b); self.translate_dialog(hd); hd.exec()
        defer_btn.clicked.connect(defer_selected); restore_btn.clicked.connect(restore_selected)
        # Dialog schließen und Sicherheitsupdate-Suche erneut im Hintergrund starten.
        search_btn.clicked.connect(lambda: (dlg.accept(), self.manage_security_updates()))
        install_btn.clicked.connect(install_selected); history_btn.clicked.connect(show_history)
        close.clicked.connect(dlg.accept)
        self.translate_dialog(dlg)
        dlg.exec()

    def run_security_install(self, chosen):
        names = [x["package"] for x in chosen]
        progress = ActionProgressDialog(self, "Install security updates" if self.language == "en" else "Sicherheitsupdates installieren",
                                        (f"Installing {len(names)} selected security updates." if self.language == "en" else f"{len(names)} ausgewählte Sicherheitsupdates werden installiert."),
                                        english=self.language == "en", settings=self.settings,
                                        setting_key="progress/auto_close_after_success")
        self.set_busy(True)
        args = privileged(["apt", "-o", "APT::Status-Fd=2", "-y", "--only-upgrade", "install", *names])
        self.security_install_stream = StreamJob(args)
        self.security_install_stream.output.connect(lambda line: (
            progress.append_output(line),
            (lambda parsed: progress.set_progress(parsed[0], parsed[1]) if parsed[0] is not None else None)(self.apt_status_progress(line))
        ))
        def finished(rc, output):
            progress.finish(rc); self.set_busy(False)
            result = "Erfolgreich" if rc == 0 else f"Fehler (APT {rc})"
            for item in chosen:
                self._save_security_history("Installiert", item["package"], item["candidate"], result)
            if rc == 0:
                deferred = self._security_deferred()
                for item in chosen: deferred.pop(item["package"], None)
                self.settings.setValue("security/deferred", json.dumps(deferred, ensure_ascii=False))
                self.settings.sync()
                self.status.setText("Security updates installed" if self.language == "en" else "Sicherheitsupdates installiert")
            else:
                self.status.setText("Security update installation failed" if self.language == "en" else "Installation der Sicherheitsupdates fehlgeschlagen")
            self.search_pkgs()
        self.security_install_stream.finished_text.connect(finished)
        self.security_install_stream.start(); progress.exec()

    def _source_files(self):
        files=[]
        for f in ["/etc/apt/sources.list"]:
            if os.path.isfile(f): files.append(f)
        folder="/etc/apt/sources.list.d"
        try:
            files += [os.path.join(folder,x) for x in sorted(os.listdir(folder)) if x.endswith((".list",".sources")) and os.path.isfile(os.path.join(folder,x))]
        except OSError: pass
        return files

    def manage_sources(self):
        files = self._source_files()
        english = self.language == "en"
        d = QDialog(self)
        d.setWindowTitle("Repositories (repository management)" if english else "Paketquellen (Repository-Verwaltung)")
        d.resize(1050, 650)
        layout = QVBoxLayout(d)
        layout.addWidget(QLabel("Enable, edit and manage APT repositories." if english else "APT-Paketquellen aktivieren, bearbeiten und verwalten."))
        table = QTableWidget(0, 5)
        table.setHorizontalHeaderLabels(["Enabled", "Type", "Address", "Distribution", "Components"] if english else ["Aktiviert", "Typ", "Adresse", "Distribution", "Bereiche"])
        table.setSelectionBehavior(QAbstractItemView.SelectRows); table.setSelectionMode(QAbstractItemView.SingleSelection)
        table.horizontalHeader().setStretchLastSection(True); table.setColumnWidth(0, 85); table.setColumnWidth(1, 80)
        layout.addWidget(table, 1)
        source_entries = []
        def load_entries():
            source_entries.clear(); table.setRowCount(0)
            for path in files:
                try: raw = Path(path).read_text(encoding="utf-8", errors="replace")
                except OSError: continue
                if path.endswith(".sources"):
                    for block in re.split(r"\n\s*\n", raw.strip()):
                        if not block.strip(): continue
                        fields = {}
                        for line in block.splitlines():
                            if ":" in line and not line[:1].isspace():
                                k,v=line.split(":",1); fields[k.strip().lower()]=v.strip()
                        uris=fields.get("uris", "").split(); suites=fields.get("suites", "").split()
                        comps=fields.get("components", "").split()
                        types=fields.get("types", "deb").split()
                        for uri in uris:
                            for suite in suites:
                                source_entries.append({"path":path,"format":"sources","block":block,"enabled":fields.get("enabled","yes").lower()!="no","type":" ".join(types),"uri":uri,"suite":suite,"components":" ".join(comps)})
                else:
                    for idx,line in enumerate(raw.splitlines()):
                        stripped=line.strip(); enabled=not stripped.startswith("#")
                        content=stripped[1:].strip() if not enabled else stripped
                        parts=content.split()
                        if len(parts)>=3 and parts[0] in ("deb","deb-src"):
                            source_entries.append({"path":path,"format":"list","line":idx,"original":line,"enabled":enabled,"type":parts[0],"uri":parts[1],"suite":parts[2],"components":" ".join(parts[3:])})
            for entry in source_entries:
                r=table.rowCount(); table.insertRow(r)
                check=QTableWidgetItem(); check.setFlags(Qt.ItemIsEnabled|Qt.ItemIsSelectable|Qt.ItemIsUserCheckable); check.setCheckState(Qt.Checked if entry["enabled"] else Qt.Unchecked)
                table.setItem(r,0,check)
                for c,key in enumerate(("type","uri","suite","components"),1):
                    item=QTableWidgetItem(entry[key]); item.setFlags(Qt.ItemIsEnabled|Qt.ItemIsSelectable)
                    table.setItem(r,c,item)
                table.item(r,0).setData(Qt.UserRole, entry)
        load_entries()
        editor_box=QGroupBox("Edit selected repository" if english else "Ausgewählte Paketquelle bearbeiten"); form=QFormLayout(editor_box)
        typ=QComboBox(); typ.addItems(["deb","deb-src"]); uri=QLineEdit(); suite=QLineEdit(); components=QLineEdit()
        form.addRow("Type:" if english else "Typ:",typ); form.addRow("Address:" if english else "Adresse:",uri); form.addRow("Distribution:",suite); form.addRow("Components:" if english else "Bereiche:",components); layout.addWidget(editor_box)
        def selected_entry():
            r=table.currentRow(); return source_entries[r] if 0<=r<len(source_entries) else None
        def fill_form():
            e=selected_entry()
            if e:
                typ.setCurrentText(e["type"]); uri.setText(e["uri"]); suite.setText(e["suite"]); components.setText(e["components"])
        table.itemSelectionChanged.connect(fill_form)
        def save_all():
            # Jede .list-Zeile wird gezielt ersetzt; nicht bearbeitete Zeilen bleiben erhalten.
            by_file={}
            for e in source_entries:
                if e["format"]=="list":
                    by_file.setdefault(e["path"],{})[e["line"]]=e
            for path, changes in by_file.items():
                lines=Path(path).read_text(encoding="utf-8",errors="replace").splitlines()
                for idx,e in changes.items():
                    if idx>=len(lines): continue
                    prefix="" if e["enabled"] else "# "
                    lines[idx]=prefix+" ".join([e["type"],e["uri"],e["suite"],e["components"]]).rstrip()
                Path(path).write_text("\n".join(lines)+"\n",encoding="utf-8")
            new_entries=[e for e in source_entries if e["format"]=="list" and e["line"]<0]
            for path in {e["path"] for e in new_entries}:
                Path(path).parent.mkdir(parents=True,exist_ok=True)
                with open(path,"a",encoding="utf-8") as f:
                    for e in [x for x in new_entries if x["path"]==path]:
                        f.write(("" if e["enabled"] else "# ")+" ".join([e["type"],e["uri"],e["suite"],e["components"]]).rstrip()+"\n")
            # Deb822-Dateien werden nur geändert, wenn der Status umgeschaltet wurde.
            for path in {e["path"] for e in source_entries if e["format"]=="sources"}:
                raw=Path(path).read_text(encoding="utf-8",errors="replace")
                original=raw
                for e in [x for x in source_entries if x["path"]==path and x["format"]=="sources"]:
                    if e["enabled"]: raw=re.sub(r"(?im)^Enabled:\\s*no\\s*$","Enabled: yes",raw)
                    else:
                        if re.search(r"(?im)^Enabled:",raw): raw=re.sub(r"(?im)^Enabled:.*$","Enabled: no",raw)
                        else: raw=raw.rstrip()+"\nEnabled: no\n"
                if raw!=original: Path(path).write_text(raw,encoding="utf-8")
            QMessageBox.information(d, "Repositories" if english else "Paketquellen", "Changes saved. Refresh the package lists afterwards." if english else "Änderungen gespeichert. Aktualisiere anschließend die Paketlisten.")
            load_entries()
        def apply_form():
            e=selected_entry()
            if not e: return
            e.update(type=typ.currentText(),uri=uri.text().strip(),suite=suite.text().strip(),components=components.text().strip())
            r=table.currentRow()
            for c,val in enumerate((e["type"],e["uri"],e["suite"],e["components"]),1): table.item(r,c).setText(val)
        def toggle(row,col):
            if col==0 and 0<=row<len(source_entries): source_entries[row]["enabled"]=(table.item(row,0).checkState()==Qt.Checked)
        table.itemChanged.connect(toggle)
        def move(delta):
            r=table.currentRow(); target=r+delta
            if not (0<=r<table.rowCount() and 0<=target<table.rowCount()): return
            e=source_entries.pop(r); source_entries.insert(target,e); load_entries(); table.selectRow(target)
        def add_entry():
            e={"path":"/etc/apt/sources.list.d/lunapaket-extra.list","format":"list","line":-1,"original":"","enabled":True,"type":"deb","uri":"https://","suite":"stable","components":"main"}
            if not os.path.exists(e["path"]): files.append(e["path"])
            source_entries.append(e)
            r=table.rowCount(); table.insertRow(r)
            check=QTableWidgetItem(); check.setFlags(Qt.ItemIsEnabled|Qt.ItemIsSelectable|Qt.ItemIsUserCheckable); check.setCheckState(Qt.Checked); table.setItem(r,0,check)
            for c,key in enumerate(("type","uri","suite","components"),1): table.setItem(r,c,QTableWidgetItem(e[key]))
            table.selectRow(r)
        def delete_entry():
            e=selected_entry()
            if not e: return
            if e["format"]=="list" and e["line"]>=0:
                lines=Path(e["path"]).read_text(encoding="utf-8",errors="replace").splitlines()
                if e["line"]<len(lines): lines[e["line"]]="# ENTFERNT: "+lines[e["line"]].lstrip("# ")
                Path(e["path"]).write_text("\n".join(lines)+"\n",encoding="utf-8")
            source_entries.remove(e); load_entries()
        actions=QHBoxLayout()
        for label,fn in ((("Up",lambda:move(-1)),("Down",lambda:move(1)),("New",add_entry),("Delete",delete_entry),("Apply",apply_form)) if english else (("Hoch",lambda:move(-1)),("Runter",lambda:move(1)),("Neu",add_entry),("Löschen",delete_entry),("Übernehmen",apply_form))):
            b=QPushButton(label); b.clicked.connect(fn); actions.addWidget(b)
        actions.addStretch(1); layout.addLayout(actions)
        buttons=QDialogButtonBox(); save=buttons.addButton("OK",QDialogButtonBox.AcceptRole); cancel=buttons.addButton("Cancel" if english else "Abbrechen",QDialogButtonBox.RejectRole)
        save.clicked.connect(lambda:(apply_form(),save_all(),d.accept())); cancel.clicked.connect(d.reject); layout.addWidget(buttons)
        d.exec()

    def check_sources(self):
        progress=ActionProgressDialog(self, "Check repositories" if self.language == "en" else "Paketquellen prüfen", "APT checks all configured repositories and reports invalid or unreachable sources." if self.language == "en" else "APT prüft alle konfigurierten Paketquellen und meldet fehlerhafte oder nicht erreichbare Repositories.",
                                      english=self.language == "en", settings=self.settings,
                                      setting_key="progress/auto_close_after_success")
        job=StreamJob(privileged(["apt","update"]))
        job.output.connect(progress.append_output)
        result={"code":1}
        def done(rc,out):
            result["code"]=rc; progress.finish(rc)
        job.finished_text.connect(done)
        job.start(); progress.exec()
        if job.isRunning(): job.wait()
        if result["code"] == 0: QMessageBox.information(self, "Repositories" if self.language == "en" else "Paketquellen", "Package lists were refreshed successfully." if self.language == "en" else "Die Paketlisten wurden erfolgreich aktualisiert.")
        else: QMessageBox.warning(self, "Repositories" if self.language == "en" else "Paketquellen", "At least one repository could not be refreshed successfully. See the check log for details." if self.language == "en" else "Mindestens eine Paketquelle konnte nicht fehlerfrei aktualisiert werden. Details stehen im Prüfprotokoll.")

    def install_local_deb(self, paths=None):
        if paths is None:
            paths,_=QFileDialog.getOpenFileNames(self, "Select local DEB files" if self.language == "en" else "Lokale DEB-Dateien auswählen", "", "Debian packages (*.deb)" if self.language == "en" else "Debian-Pakete (*.deb)")
        else:
            paths=[os.path.abspath(x) for x in paths if x.lower().endswith(".deb") and os.path.isfile(x)]
        if not paths: return

        details=[]
        reinstall_paths=[]
        normal_paths=[]
        for path in paths:
            rc,out=cmd(["dpkg-deb","-f",path,"Package","Version","Architecture","Description"])
            if rc != 0:
                QMessageBox.warning(self,"Ungültiges DEB-Paket",f"{os.path.basename(path)} konnte nicht gelesen werden.\n\n{out}")
                continue
            fields={}
            current_key=None
            for line in out.splitlines():
                if line and not line[0].isspace() and ":" in line:
                    current_key,value=line.split(":",1); fields[current_key.strip()]=value.strip()
                elif current_key == "Description" and line:
                    fields[current_key] += "\n" + line
            package=fields.get("Package","").strip()
            version=fields.get("Version","").strip()
            if not package:
                QMessageBox.warning(self,"Ungültiges DEB-Paket",f"Im Paket {os.path.basename(path)} fehlt der Paketname.")
                continue
            qrc,qout=cmd(["dpkg-query","-W","-f=${db:Status-Status}\\t${Version}",package])
            installed=False
            installed_version=""
            if qrc == 0:
                parts=qout.strip().split("\t",1)
                installed=bool(parts and parts[0] == "installed")
                installed_version=parts[1] if len(parts)>1 else ""
            details.append(f"{os.path.basename(path)}\n{out.strip()}"+
                           (f"\nInstalliert: {installed_version}" if installed else "\nStatus: derzeit nicht installiert"))
            if installed and installed_version == version:
                reinstall_paths.append(path)
            else:
                normal_paths.append(path)

        if not normal_paths and not reinstall_paths:
            return

        if not normal_paths and not reinstall_paths:
            return

        # Eigenes Fenster für eine per "Öffnen mit" übergebene DEB-Datei.
        dialog=QDialog(self)
        english = self.language == "en"
        dialog.setWindowTitle("Local Debian package" if english else "Lokales Debian-Paket")
        dialog.resize(680,420)
        layout=QVBoxLayout(dialog)
        heading=QLabel("Selected Debian packages" if english else "Ausgewählte Debian-Pakete")
        heading.setStyleSheet("font-size: 16px; font-weight: bold;")
        layout.addWidget(heading)
        info=QLabel("Check package status and version, then choose the desired action." if english else "Prüfe Paketstatus und Version. Wähle anschließend die gewünschte Aktion.")
        info.setWordWrap(True)
        layout.addWidget(info)
        table=QTableWidget(len(details),4)
        table.setHorizontalHeaderLabels(["File / package","Version","Installed status","Action"] if english else ["Datei / Paket","Version","Installierter Status","Aktion"])
        table.horizontalHeader().setSectionResizeMode(0,QHeaderView.Stretch)
        table.horizontalHeader().setSectionResizeMode(1,QHeaderView.ResizeToContents)
        table.horizontalHeader().setSectionResizeMode(2,QHeaderView.ResizeToContents)
        table.horizontalHeader().setSectionResizeMode(3,QHeaderView.ResizeToContents)
        for row,path in enumerate(paths):
            if row >= len(details): break
            rc,out=cmd(["dpkg-deb","-f",path,"Package","Version"])
            fields={}
            for line in out.splitlines():
                if ":" in line:
                    k,v=line.split(":",1); fields[k.strip()]=v.strip()
            package=fields.get("Package","")
            version=fields.get("Version","")
            qrc,qout=cmd(["dpkg-query","-W","-f=${db:Status-Status}\\t${Version}",package]) if package else (1,"")
            parts=qout.strip().split("\t",1)
            installed=bool(qrc==0 and parts and parts[0]=="installed")
            installed_version=parts[1] if len(parts)>1 else ""
            values=[os.path.basename(path),version,
                    (f"Installed: {installed_version}" if english else f"Installiert: {installed_version}") if installed else ("Not installed" if english else "Nicht installiert"),
                    (("Reinstall" if english else "Erneut installieren") if installed else ("Install" if english else "Installieren"))]
            for col,value in enumerate(values):
                table.setItem(row,col,QTableWidgetItem(value))
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        layout.addWidget(table,1)
        buttons=QDialogButtonBox()
        install_btn=buttons.addButton("Install / upgrade" if english else "Installieren / aktualisieren",QDialogButtonBox.AcceptRole)
        reinstall_btn=buttons.addButton("Reinstall" if english else "Erneut installieren",QDialogButtonBox.ActionRole)
        cancel_btn=buttons.addButton("Cancel" if english else "Abbrechen",QDialogButtonBox.RejectRole)
        reinstall_btn.setEnabled(bool(reinstall_paths))
        install_btn.clicked.connect(dialog.accept)
        reinstall_btn.clicked.connect(lambda: (dialog.setProperty("force_reinstall",True),dialog.accept()))
        cancel_btn.clicked.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec()!=QDialog.Accepted:
            return
        reinstall=bool(dialog.property("force_reinstall"))
        if reinstall:
            normal_paths=list(paths)
        else:
            normal_paths=list(normal_paths)
        if not normal_paths:
            QMessageBox.information(self, "No installation" if english else "Keine Installation", "There are no new or upgradable packages. Choose “Reinstall” to reinstall a package." if english else "Es gibt keine neuen oder aktualisierbaren Pakete. Für eine Neuinstallation bitte „Erneut installieren“ wählen.")
            return

        apt_args=["apt","install","-y"]
        if reinstall:
            apt_args.append("--reinstall")
        args=privileged([*apt_args,*normal_paths])
        self.run_action_job(args, "Install local DEB" if english else "Lokale DEB installieren", "Installing local Debian packages; selected already-installed packages will be reinstalled using APT --reinstall." if english else "Lokale Debian-Pakete werden installiert; bereits installierte Pakete werden bei Auswahl mit APT --reinstall erneut installiert.")

    def show_dependency_analysis(self):
        english = self.language == "en"
        name = self.selected()
        if not name:
            name, ok = QInputDialog.getText(self, "Dependency analysis" if english else "Abhängigkeitsanalyse", "Package name:" if english else "Paketname:")
            if not ok or not name.strip():
                return
            name = name.strip()

        labels = [
            ("Required dependencies" if english else "Benötigte Abhängigkeiten", ["apt-cache", "depends", name]),
            ("Reverse dependencies (packages that depend on this package)" if english else "Rückwärtsabhängigkeiten (Pakete, die dieses Paket benötigen)", ["apt-cache", "rdepends", name]),
            ("Conflicts / Replacements" if english else "Konflikte / Ersetzungen", ["apt-cache", "show", name]),
        ]
        sections = []
        for title, args in labels:
            if english:
                try:
                    result = subprocess.run(args, text=True, stdout=subprocess.PIPE,
                                            stderr=subprocess.STDOUT, timeout=1800,
                                            env={**os.environ, "LC_ALL": "C", "LANG": "C"})
                    rc, out = result.returncode, result.stdout
                except Exception as exc:
                    rc, out = 1, str(exc)
            else:
                rc, out = cmd(args)
            if "Conflicts" in title or "Konflikte" in title:
                fields = []
                for line in out.splitlines():
                    if line.startswith(("Conflicts:", "Breaks:", "Replaces:", "Depends:", "Pre-Depends:")):
                        fields.append(line)
                fallback = "No relevant conflict or dependency fields were found in the package metadata." if english else "Keine entsprechenden Konflikt-/Abhängigkeitsfelder in den Paketmetadaten gefunden."
                out = "\n".join(fields) or fallback
            no_data = "No information available." if english else "Keine Angaben verfügbar."
            sections.append(title + "\n" + "=" * len(title) + "\n" + (out.strip() or no_data))

        d = QDialog(self)
        d.setWindowTitle(("Dependency analysis – " if english else "Abhängigkeitsanalyse – ") + name)
        d.resize(850, 600)
        lay = QVBoxLayout(d)
        t = QPlainTextEdit(); t.setReadOnly(True); t.setPlainText("\n\n".join(sections)); lay.addWidget(t)
        note_text = ("Note: APT simulation also performs the final conflict and removal checks before each package change." if english else "Hinweis: Die endgültige Konflikt- und Entfernungsprüfung erfolgt zusätzlich durch APT-Simulation vor jeder Paketänderung.")
        note = QLabel(note_text); note.setWordWrap(True); lay.addWidget(note)
        b = QDialogButtonBox(QDialogButtonBox.Close); b.rejected.connect(d.reject); b.accepted.connect(d.accept); lay.addWidget(b)
        if english:
            d.setWindowTitle("Dependency analysis – " + name)
            b.button(QDialogButtonBox.Close).setText("Close")
        d.exec()

    def sources(self):
        files=["/etc/apt/sources.list"]
        try: files += ["/etc/apt/sources.list.d/"+x for x in os.listdir("/etc/apt/sources.list.d") if x.endswith((".list",".sources"))]
        except OSError: pass
        text=""
        for f in files:
            try:text+=f"### {f}\n"+open(f,encoding="utf-8",errors="replace").read()+"\n"
            except OSError:pass
        english = self.language == "en"
        d=QDialog(self); d.setWindowTitle("Repositories" if english else "Paketquellen"); d.resize(800,500); lay=QVBoxLayout(d); t=QTextEdit(); t.setReadOnly(True); t.setPlainText(text or ("No repositories found." if english else "Keine Paketquellen gefunden.")); lay.addWidget(t); b=QDialogButtonBox(QDialogButtonBox.Close); b.rejected.connect(d.reject); lay.addWidget(b); d.exec()
def main():
    relaunch_as_root()
    app=QApplication(sys.argv)
    app.setApplicationName("LunaPaket")
    icon_path = Path(__file__).resolve().parent / "icons" / "lunapaket.png"
    if icon_path.is_file():
        app.setWindowIcon(QIcon(str(icon_path)))
    win=Window(); win.show()
    # Aufruf über Dateimanager: --open-deb [datei.deb].
    # Manche Dateimanager übergeben lokale Dateien als file://-URI.
    deb_paths=[]
    for arg in sys.argv[1:]:
        if arg == "--open-deb":
            continue
        candidate = arg
        if candidate.startswith("file://"):
            from urllib.parse import unquote, urlparse
            candidate = unquote(urlparse(candidate).path)
        if candidate.lower().endswith(".deb") and os.path.isfile(candidate):
            deb_paths.append(os.path.abspath(candidate))
    # Nur bei einem tatsächlich übergebenen DEB-Dateipfad das Paketfenster öffnen.
    # Beim normalen Start aus dem Startmenü bleibt die Paketübersicht ohne Dateiauswahl.
    if deb_paths:
        QTimer.singleShot(500, lambda paths=deb_paths: win.install_local_deb(paths))
    return app.exec()
if __name__=="__main__": raise SystemExit(main())
