"""PyTube: baixa vídeos e áudios do YouTube."""
import ctypes
import hashlib
import io
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
from dataclasses import dataclass
from tkinter import filedialog, messagebox, ttk
from typing import Any, Optional
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from PIL import Image, ImageOps, ImageTk
from pytubefix import YouTube

APP_NAME = "PyTube"
# Aumente a cada release. O app só se atualiza se a tag da última release for maior que isto.
APP_VERSION = "1.0.0"

# Atualização automática: o exe procura a última release deste repositório e baixa o
# arquivo UPDATE_ASSET anexado a ela.
GITHUB_REPO = "brunoguns17/pyTubeSaver"
UPDATE_ASSET = "PyTube.exe"
UPDATE_API_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
UPDATE_CHUNK = 256 * 1024

MODE_VIDEO = "video"
MODE_AUDIO = "audio"
FORMAT_NONE = "Nenhum"
AUDIO_FORMATS = [FORMAT_NONE, "MP3", "WAV"]
QUALITY_DEFAULT = "Padrão"
AUDIO_QUALITIES = [QUALITY_DEFAULT, "64k", "128k", "192k", "320k"]
DEFAULT_BITRATE = "128k"

POLL_INTERVAL_MS = 50
THUMBNAIL_SIZE = (160, 90)
SEM_FAILCRITICALERRORS = 0x0001
RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

COLOR_BG = "#f4f5f7"
COLOR_CARD = "#ffffff"
COLOR_BORDER = "#d9dce1"
COLOR_TEXT = "#1f2328"
COLOR_MUTED = "#626a73"
COLOR_ACCENT = "#c62f2f"
COLOR_ACCENT_HOVER = "#a92626"
COLOR_ACCENT_DISABLED = "#e5b5b5"
COLOR_BUTTON = "#eceef1"
COLOR_BUTTON_HOVER = "#e0e3e7"
COLOR_DISABLED_TEXT = "#9aa1a9"
COLOR_BLUE = "#1a73e8"
COLOR_BLUE_HOVER = "#1557b0"
COLOR_SUCCESS = "#1e8e3e"
COLOR_SUCCESS_HOVER = "#187533"

# Os links de download do YouTube são assinados, vencem e às vezes são recusados com 403.
# Quando isso acontece, o vídeo é recarregado para obter links novos: primeiro com o cliente
# padrão e depois com o ANDROID_VR. No pytubefix 11.2.1, os clientes web (WEB, MWEB, TV) falham
# ao ler o player do YouTube e o IOS usa SABR, por isso ficaram de fora.
RETRY_CLIENTS = (None, "ANDROID_VR")  # None = cliente padrão do pytubefix

HINT_PASTE_LINK = "Cole o link e clique em Carregar."
HINT_OUTDATED = (
    "o YouTube bloqueou este pedido, o que costuma indicar que o PyTube está desatualizado.\n\n"
    "Feche e abra o PyTube: ao abrir, ele procura e instala as atualizações publicadas."
)

# Vídeos do autoteste: a versão 8.12.1 do pytubefix falhou neles quando o YouTube passou a
# bloqueá-la. Todos precisam funcionar, porque alguns vídeos continuam abrindo em versões velhas.
SELF_TEST_URLS = (
    "https://www.youtube.com/watch?v=jNQXAC9IVRw",
    "https://www.youtube.com/watch?v=aqz-KE-bpKQ",
    "https://www.youtube.com/watch?v=9bZkp7q19f0",
)


class DownloadCancelled(Exception):
    """O usuário fechou a janela durante o download."""


@dataclass
class DownloadJob:
    """Tudo o que a thread de download precisa, lido da interface ao clicar em Baixar."""
    yt: YouTube
    folder: str
    video_stream: Optional[Any]  # None significa apenas áudio
    audio_format: str
    audio_quality: str

    @property
    def needs_ffmpeg(self):
        return self.video_stream is not None or self.audio_format != FORMAT_NONE


@dataclass
class UpdateInfo:
    """Uma release do GitHub mais nova que esta versão."""
    tag: str
    url: str
    size: int
    sha256: Optional[str]
    page: str


def parse_version(text):
    """'v1.2.3' -> (1, 2, 3); None se o texto não for uma versão."""
    match = re.fullmatch(r"[vV]?(\d+(?:\.\d+)*)", (text or "").strip())
    return tuple(int(part) for part in match.group(1).split(".")) if match else None


def check_for_update():
    """Devolve a última release, se for mais nova e tiver o exe anexado; senão, None."""
    request = Request(UPDATE_API_URL, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": f"{APP_NAME}/{APP_VERSION}",
    })
    try:
        with urlopen(request, timeout=10) as response:
            release = json.load(response)
    except HTTPError as e:
        if e.code == 404:  # o repositório ainda não tem nenhuma release
            return None
        raise
    latest = parse_version(release.get("tag_name"))
    if latest is None or latest <= parse_version(APP_VERSION):
        return None
    asset = next((a for a in release.get("assets", [])
                  if a.get("name", "").lower() == UPDATE_ASSET.lower()), None)
    if asset is None:
        return None
    digest = asset.get("digest") or ""
    return UpdateInfo(
        tag=release["tag_name"],
        url=asset["browser_download_url"],
        size=asset["size"],
        sha256=digest.split(":", 1)[1].lower() if digest.startswith("sha256:") else None,
        page=release.get("html_url") or f"https://github.com/{GITHUB_REPO}/releases/latest",
    )


def download_update(info, target, on_progress):
    """Baixa o exe novo e confere tamanho e SHA-256, para nunca instalar um arquivo corrompido."""
    request = Request(info.url, headers={"User-Agent": f"{APP_NAME}/{APP_VERSION}"})
    digest = hashlib.sha256()
    done = 0
    try:
        with urlopen(request, timeout=30) as response, open(target, "wb") as f:
            while chunk := response.read(UPDATE_CHUNK):
                f.write(chunk)
                digest.update(chunk)
                done += len(chunk)
                if info.size:
                    on_progress(min(100, done * 100 // info.size))
        if done != info.size:
            raise RuntimeError("o arquivo baixado está incompleto.")
        if info.sha256 and digest.hexdigest() != info.sha256:
            raise RuntimeError("o arquivo baixado está corrompido.")
    except BaseException:
        remove_quietly(target)
        raise


def remove_quietly(path):
    try:
        os.remove(path)
    except OSError:
        pass


def old_exe_path(exe):
    return exe + ".old"


def install_update(exe, new_file):
    """Troca o exe. O Windows não deixa apagar um exe aberto, mas deixa renomeá-lo."""
    old = old_exe_path(exe)
    remove_quietly(old)
    os.replace(exe, old)
    try:
        os.replace(new_file, exe)
    except OSError:
        os.replace(old, exe)
        raise


def restart(exe):
    # Sem esta variável, o exe novo do PyInstaller usaria a pasta temporária deste, que é
    # apagada quando este processo fecha.
    env = {**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"}
    subprocess.Popen([exe], env=env, cwd=os.path.dirname(exe), close_fds=True)


def cleanup_previous_update(exe):
    """Apaga o exe da versão anterior. Ele pode ainda estar fechando, então tenta algumas vezes."""
    old = old_exe_path(exe)
    remove_quietly(exe + ".new")
    for _ in range(20):
        if not os.path.exists(old):
            return
        remove_quietly(old)
        time.sleep(1)


def get_application_path():
    """Retorna a pasta do script ou, no executável do PyInstaller, a pasta extraída."""
    if getattr(sys, "frozen", False):
        return sys._MEIPASS
    return os.path.dirname(os.path.abspath(__file__))


def ffmpeg_works(path):
    """Executa o FFmpeg de verdade, pois o arquivo pode existir e faltar alguma DLL."""
    try:
        result = subprocess.run(
            [path, "-version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def find_ffmpeg():
    """Prefere o FFmpeg da pasta ffmpeg/ e usa o do PATH como alternativa."""
    executable = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    bundled = os.path.join(get_application_path(), "ffmpeg", executable)
    for candidate in (bundled, shutil.which("ffmpeg")):
        if candidate and ffmpeg_works(candidate):
            return candidate
    return None


def run_ffmpeg(ffmpeg, *args):
    """Executa o FFmpeg sem shell, para que títulos nunca sejam interpretados como comandos."""
    result = subprocess.run(
        [ffmpeg, "-hide_banner", "-nostdin", *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        details = "\n".join(result.stderr.strip().splitlines()[-5:])
        raise RuntimeError(f"O FFmpeg falhou:\n{details}")


def safe_filename(title, fallback):
    """Remove o que o Windows não aceita e usa `fallback` se não sobrar um nome válido."""
    name = re.sub(r'[\\/*?:"<>|\x00-\x1f]', "", title).strip().rstrip(".")
    if not name or name.upper() in RESERVED_NAMES:
        return fallback
    return name


def unique_path(folder, name, extension):
    """Devolve um caminho livre, para nunca sobrescrever um arquivo existente."""
    path = os.path.join(folder, f"{name}.{extension}")
    counter = 1
    while os.path.exists(path):
        path = os.path.join(folder, f"{name} ({counter}).{extension}")
        counter += 1
    return path


def default_folder():
    downloads = os.path.join(os.path.expanduser("~"), "Downloads")
    return downloads if os.path.isdir(downloads) else os.path.expanduser("~")


def resolution_value(stream):
    match = re.match(r"\d+", stream.resolution)
    return int(match.group()) if match else 0


def list_video_streams(yt):
    """Lista uma opção por resolução e fps, preferindo H.264, o codec mais compatível."""
    query = (
        yt.streams.filter(adaptive=True, only_video=True, file_extension="mp4")
        .order_by("resolution")
        .desc()
    )
    by_quality = {}
    for stream in query:
        key = (stream.resolution, stream.fps)
        if key not in by_quality or (stream.video_codec or "").startswith("avc1"):
            by_quality[key] = stream
    streams = list(by_quality.values())
    in_range = [s for s in streams if 360 <= resolution_value(s) <= 2160]
    return in_range or streams


def same_video_stream(yt, chosen):
    """Acha em `yt` o stream escolhido pelo usuário, que muda quando o vídeo é recarregado."""
    streams = list_video_streams(yt)
    for match in (
        lambda s: s.itag == chosen.itag,
        lambda s: (s.resolution, s.fps) == (chosen.resolution, chosen.fps),
    ):
        found = next((s for s in streams if match(s)), None)
        if found is not None:
            return found
    if not streams:
        raise RuntimeError("Nenhuma qualidade de vídeo disponível.")
    # A qualidade escolhida sumiu: usa a mais próxima abaixo dela, ou a menor que houver.
    below = [s for s in streams if resolution_value(s) <= resolution_value(chosen)]
    return below[0] if below else streams[-1]


def best_audio_stream(yt, prefer_mp4):
    """Escolhe a faixa original, sem dublagem, de maior bitrate."""
    streams = list(yt.streams.filter(only_audio=True))
    if not streams:
        raise RuntimeError("Nenhuma faixa de áudio encontrada.")
    # Cada critério só vale se sobrar alguma faixa depois de aplicá-lo.
    for keep in (
        lambda s: s.is_default_audio_track,
        lambda s: not s.is_drc,
        lambda s: not prefer_mp4 or s.mime_type == "audio/mp4",
    ):
        streams = [s for s in streams if keep(s)] or streams
    return max(streams, key=lambda s: s.bitrate or 0)


def fetch_thumbnail(yt):
    """Baixa a miniatura. Ela é só visual, então uma falha não pode impedir o download."""
    try:
        request = Request(yt.thumbnail_url, headers={"User-Agent": "Mozilla/5.0"})
        with urlopen(request, timeout=10) as response:
            image = Image.open(io.BytesIO(response.read())).convert("RGB")
        # Corta em 16:9, o que também remove as faixas pretas de algumas miniaturas.
        return ImageOps.fit(image, THUMBNAIL_SIZE, Image.LANCZOS)
    except Exception:
        return None


def format_duration(seconds):
    minutes, secs = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def format_size(size):
    for unit in ("B", "KB", "MB"):
        if size < 1024:
            break
        size /= 1024
    else:
        unit = "GB"
    text = f"{size:.0f}" if unit == "B" else f"{size:.1f}".replace(".", ",")
    return f"{text} {unit}"


def open_path(path):
    """Abre um arquivo ou uma pasta com o programa padrão do sistema."""
    if os.name == "nt":
        os.startfile(path)
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


def show_in_folder(path):
    """Abre a pasta do arquivo, deixando-o selecionado quando o sistema permite."""
    if os.name != "nt":
        open_path(os.path.dirname(path))
        return

    # API oficial do Windows: nos testes, "explorer /select" abriu a pasta sem selecionar o arquivo.
    shell32 = ctypes.windll.shell32
    shell32.ILCreateFromPathW.restype = ctypes.c_void_p
    shell32.ILCreateFromPathW.argtypes = [ctypes.c_wchar_p]
    shell32.SHOpenFolderAndSelectItems.argtypes = [
        ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_ulong]
    shell32.ILFree.argtypes = [ctypes.c_void_p]

    ctypes.windll.ole32.CoInitialize(None)
    item = shell32.ILCreateFromPathW(os.path.normpath(path))
    if not item:
        raise FileNotFoundError(f"Arquivo não encontrado: {path}")
    try:
        result = shell32.SHOpenFolderAndSelectItems(item, 0, None, 0)
    finally:
        shell32.ILFree(item)
    if result != 0:
        open_path(os.path.dirname(path))


class PyTubeApp:
    def __init__(self, master):
        self.master = master
        self.yt = None
        self.video_streams = []
        self.loaded_url = ""
        self.busy = False
        self.downloading = False
        self.progress_range = (0, 100)
        self.cancel_event = threading.Event()
        self.events = queue.Queue()
        self.pending_update = None
        self.updating = False

        self.url_var = tk.StringVar()
        self.load_state_var = tk.StringVar(value=HINT_PASTE_LINK)
        self.video_title_var = tk.StringVar()
        self.video_meta_var = tk.StringVar()
        self.mode_var = tk.StringVar(value=MODE_VIDEO)
        self.quality_var = tk.StringVar()
        self.audio_format_var = tk.StringVar(value=FORMAT_NONE)
        self.audio_quality_var = tk.StringVar(value=QUALITY_DEFAULT)
        self.folder_var = tk.StringVar(value=default_folder())
        self.status_var = tk.StringVar()

        master.title(APP_NAME)
        if os.name == "nt":
            # default= vale também para o popup e os demais diálogos do app.
            master.iconbitmap(default=os.path.join(get_application_path(), "PyTube.ico"))
        master.configure(bg=COLOR_BG)
        master.resizable(False, False)
        master.protocol("WM_DELETE_WINDOW", self.on_close)

        self._configure_style()
        self._build_ui()
        self._on_mode_changed()
        self.url_var.trace_add("write", lambda *_args: self._refresh_controls())
        self._poll_events()
        # Só o exe se atualiza: rodando pelo .py, quem atualiza é o git.
        if getattr(sys, "frozen", False):
            threading.Thread(target=self._update_check_worker, daemon=True).start()

    # ---------- Interface ----------

    def _configure_style(self):
        family = tkfont.nametofont("TkDefaultFont").actual("family")
        tkfont.nametofont("TkTextFont").configure(size=10)  # fonte dos campos de texto
        style = ttk.Style(self.master)
        style.theme_use("clam")

        style.configure(".", background=COLOR_BG, foreground=COLOR_TEXT, font=(family, 10))
        style.configure("TFrame", background=COLOR_BG)
        style.configure("Card.TFrame", background=COLOR_CARD)

        style.configure("Title.TLabel", font=(family, 20, "bold"))
        style.configure("Muted.TLabel", foreground=COLOR_MUTED)
        style.configure("Card.TLabel", background=COLOR_CARD)
        style.configure("CardTitle.TLabel", background=COLOR_CARD, font=(family, 10, "bold"))
        style.configure("CardMuted.TLabel", background=COLOR_CARD, foreground=COLOR_MUTED)
        style.configure("Success.TLabel", background=COLOR_CARD, foreground=COLOR_SUCCESS,
                        font=(family, 10, "bold"), space=8)
        style.configure("Failure.TLabel", background=COLOR_CARD, foreground=COLOR_ACCENT,
                        font=(family, 10, "bold"))
        style.configure("DialogTitle.TLabel", background=COLOR_CARD, font=(family, 14, "bold"))
        style.configure("VideoTitle.TLabel", font=(family, 10, "bold"))

        style.configure(
            "TButton",
            background=COLOR_BUTTON,
            bordercolor=COLOR_BORDER,
            lightcolor=COLOR_BUTTON,
            darkcolor=COLOR_BUTTON,
            focuscolor=COLOR_BUTTON,
            padding=(12, 5),
        )
        style.map(
            "TButton",
            background=[("disabled", COLOR_BUTTON), ("active", COLOR_BUTTON_HOVER)],
            lightcolor=[("active", COLOR_BUTTON_HOVER)],
            darkcolor=[("active", COLOR_BUTTON_HOVER)],
            foreground=[("disabled", COLOR_DISABLED_TEXT)],
        )

        style.configure(
            "LinkReady.TButton",
            background=COLOR_BLUE,
            foreground="#ffffff",
            bordercolor=COLOR_BLUE,
            lightcolor=COLOR_BLUE,
            darkcolor=COLOR_BLUE,
            focuscolor=COLOR_BLUE,
        )
        style.map(
            "LinkReady.TButton",
            background=[("active", COLOR_BLUE_HOVER)],
            bordercolor=[("active", COLOR_BLUE_HOVER)],
            lightcolor=[("active", COLOR_BLUE_HOVER)],
            darkcolor=[("active", COLOR_BLUE_HOVER)],
        )

        style.configure(
            "Accent.TButton",
            background=COLOR_ACCENT,
            foreground="#ffffff",
            bordercolor=COLOR_ACCENT,
            lightcolor=COLOR_ACCENT,
            darkcolor=COLOR_ACCENT,
            focuscolor=COLOR_ACCENT,
            font=(family, 11, "bold"),
            padding=(26, 8),
        )
        style.map(
            "Accent.TButton",
            background=[("disabled", COLOR_ACCENT_DISABLED), ("active", COLOR_ACCENT_HOVER)],
            bordercolor=[("disabled", COLOR_ACCENT_DISABLED), ("active", COLOR_ACCENT_HOVER)],
            lightcolor=[("disabled", COLOR_ACCENT_DISABLED), ("active", COLOR_ACCENT_HOVER)],
            darkcolor=[("disabled", COLOR_ACCENT_DISABLED), ("active", COLOR_ACCENT_HOVER)],
            foreground=[("disabled", "#ffffff")],
        )

        style.configure(
            "Primary.TButton",
            background=COLOR_SUCCESS,
            foreground="#ffffff",
            bordercolor=COLOR_SUCCESS,
            lightcolor=COLOR_SUCCESS,
            darkcolor=COLOR_SUCCESS,
            focuscolor=COLOR_SUCCESS,
        )
        style.map(
            "Primary.TButton",
            background=[("active", COLOR_SUCCESS_HOVER)],
            bordercolor=[("active", COLOR_SUCCESS_HOVER)],
            lightcolor=[("active", COLOR_SUCCESS_HOVER)],
            darkcolor=[("active", COLOR_SUCCESS_HOVER)],
        )

        for segment_style, selected_color in (
            ("VideoSegment.Toolbutton", COLOR_TEXT),
            ("AudioSegment.Toolbutton", COLOR_BLUE),
        ):
            style.configure(
                segment_style,
                background=COLOR_BUTTON,
                bordercolor=COLOR_BORDER,
                lightcolor=COLOR_BUTTON,
                darkcolor=COLOR_BUTTON,
                focuscolor=COLOR_BUTTON,
                anchor="center",
                padding=(18, 6),
            )
            style.map(
                segment_style,
                background=[("selected", selected_color), ("active", COLOR_BUTTON_HOVER)],
                bordercolor=[("selected", selected_color)],
                lightcolor=[("selected", selected_color), ("active", COLOR_BUTTON_HOVER)],
                darkcolor=[("selected", selected_color), ("active", COLOR_BUTTON_HOVER)],
                foreground=[("selected", "#ffffff")],
            )

        field = dict(
            fieldbackground=COLOR_CARD,
            bordercolor=COLOR_BORDER,
            lightcolor=COLOR_CARD,
            darkcolor=COLOR_CARD,
            padding=5,
        )
        style.configure("TEntry", **field)
        style.map(
            "TEntry",
            fieldbackground=[("readonly", COLOR_BG)],
            lightcolor=[("focus", COLOR_ACCENT)],
            darkcolor=[("focus", COLOR_ACCENT)],
            bordercolor=[("focus", COLOR_ACCENT)],
        )
        style.configure("TCombobox", arrowcolor=COLOR_TEXT, arrowsize=16,
                        background=COLOR_BUTTON, **field)
        style.map(
            "TCombobox",
            fieldbackground=[("disabled", COLOR_BG), ("readonly", COLOR_CARD)],
            foreground=[("disabled", COLOR_DISABLED_TEXT)],
            arrowcolor=[("disabled", COLOR_DISABLED_TEXT)],
            selectbackground=[("readonly", COLOR_CARD)],
            selectforeground=[("readonly", COLOR_TEXT)],
        )
        self.master.option_add("*TCombobox*Listbox.font", (family, 10))
        self.master.option_add("*TCombobox*Listbox.background", COLOR_CARD)
        self.master.option_add("*TCombobox*Listbox.foreground", COLOR_TEXT)
        self.master.option_add("*TCombobox*Listbox.selectBackground", COLOR_TEXT)
        self.master.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")

        style.configure(
            "Horizontal.TProgressbar",
            background=COLOR_ACCENT,
            troughcolor=COLOR_BUTTON,
            bordercolor=COLOR_BUTTON,
            lightcolor=COLOR_ACCENT,
            darkcolor=COLOR_ACCENT,
            thickness=8,
        )

    def _card(self, parent, title):
        border = tk.Frame(parent, bg=COLOR_CARD, highlightthickness=1,
                          highlightbackground=COLOR_BORDER)
        border.pack(fill="x", pady=(0, 10))
        body = ttk.Frame(border, style="Card.TFrame", padding=14)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text=title, style="CardTitle.TLabel").grid(
            row=0, column=0, columnspan=3, sticky="w", pady=(0, 8))
        body.columnconfigure(0, weight=1)
        return body

    def _build_ui(self):
        root = ttk.Frame(self.master, padding=18)
        root.pack(fill="both", expand=True)

        # Guardadas em self: sem uma referência, o Tk descarta as imagens e elas não aparecem.
        self.logo = tk.PhotoImage(file=os.path.join(get_application_path(), "youtube_logo.png"))
        self.ok_icon = tk.PhotoImage(file=os.path.join(get_application_path(), "check_icon.png"))
        self.success_icon = tk.PhotoImage(
            file=os.path.join(get_application_path(), "success_icon.png"))
        ttk.Label(root, image=self.logo).pack(anchor="w", pady=(0, 6))
        ttk.Label(root, text=APP_NAME, style="Title.TLabel").pack(anchor="w")
        ttk.Label(root, text="Baixe vídeos e áudios do YouTube", style="Muted.TLabel").pack(
            anchor="w", pady=(0, 14))

        self._build_source_card(root)
        self._build_options_card(root)
        self._build_folder_card(root)
        self._build_footer(root)

    def _build_source_card(self, root):
        card = self._card(root, "Link do vídeo")
        self.url_entry = ttk.Entry(card, textvariable=self.url_var, width=58)
        self.url_entry.grid(row=1, column=0, sticky="ew", padx=(0, 8))
        self.url_entry.bind("<Return>", self.load_video)
        self.load_button = ttk.Button(card, text="Carregar", width=12, command=self.load_video)
        self.load_button.grid(row=1, column=1)
        self.load_state_label = ttk.Label(card, textvariable=self.load_state_var,
                                          style="CardMuted.TLabel")
        self.load_state_label.grid(row=2, column=0, columnspan=2, sticky="w", pady=(8, 0))
        self._build_video_card(card)

    def _build_video_card(self, parent):
        """Cartão pequeno com a miniatura e os dados do vídeo; só aparece depois de carregar."""
        self.video_card = tk.Frame(parent, bg=COLOR_BG, highlightthickness=1,
                                   highlightbackground=COLOR_BORDER)
        self.video_card.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        self.thumbnail_label = ttk.Label(self.video_card)
        self.thumbnail_label.pack(side="left", padx=8, pady=8)
        details = ttk.Frame(self.video_card)
        details.pack(side="left", fill="x", expand=True, padx=(4, 12), pady=8)
        ttk.Label(details, textvariable=self.video_title_var, style="VideoTitle.TLabel",
                  wraplength=440, justify="left").pack(anchor="w")
        ttk.Label(details, textvariable=self.video_meta_var, style="Muted.TLabel").pack(
            anchor="w", pady=(4, 0))
        self.video_card.grid_remove()

    def _build_options_card(self, root):
        card = self._card(root, "O que baixar")

        segments = ttk.Frame(card, style="Card.TFrame")
        segments.grid(row=1, column=0, sticky="w")
        for text, value, segment_style in (
            ("Vídeo", MODE_VIDEO, "VideoSegment.Toolbutton"),
            ("Apenas áudio", MODE_AUDIO, "AudioSegment.Toolbutton"),
        ):
            ttk.Radiobutton(segments, text=text, value=value, variable=self.mode_var,
                            style=segment_style, width=14,
                            command=self._on_mode_changed).pack(side="left")

        self.video_options = ttk.Frame(card, style="Card.TFrame")
        self.video_options.grid(row=2, column=0, sticky="w", pady=(12, 0))
        ttk.Label(self.video_options, text="Qualidade", style="Card.TLabel").pack(
            side="left", padx=(0, 8))
        self.quality_combo = ttk.Combobox(self.video_options, textvariable=self.quality_var,
                                          state="readonly", width=20)
        self.quality_combo.pack(side="left")
        self.quality_combo.bind("<<ComboboxSelected>>", self._reset_progress)

        self.audio_options = ttk.Frame(card, style="Card.TFrame")
        self.audio_options.grid(row=2, column=0, sticky="w", pady=(12, 0))
        ttk.Label(self.audio_options, text="Converter para", style="Card.TLabel").pack(
            side="left", padx=(0, 8))
        self.audio_format_combo = ttk.Combobox(self.audio_options, state="readonly", width=9,
                                               textvariable=self.audio_format_var,
                                               values=AUDIO_FORMATS)
        self.audio_format_combo.pack(side="left", padx=(0, 18))
        self.audio_format_combo.bind("<<ComboboxSelected>>", self._on_audio_format_changed)
        self.audio_format_combo.bind("<<ComboboxSelected>>", self._reset_progress, add="+")
        ttk.Label(self.audio_options, text="Qualidade", style="Card.TLabel").pack(
            side="left", padx=(0, 8))
        self.audio_quality_combo = ttk.Combobox(self.audio_options, state="readonly", width=9,
                                                textvariable=self.audio_quality_var,
                                                values=AUDIO_QUALITIES)
        self.audio_quality_combo.pack(side="left")
        self.audio_quality_combo.bind("<<ComboboxSelected>>", self._reset_progress)

    def _build_folder_card(self, root):
        card = self._card(root, "Salvar em")
        ttk.Entry(card, textvariable=self.folder_var, state="readonly").grid(
            row=1, column=0, sticky="ew", padx=(0, 8))
        ttk.Button(card, text="Alterar", command=self.select_folder).grid(
            row=1, column=1, padx=(0, 6))
        ttk.Button(card, text="Abrir", command=self.open_folder).grid(row=1, column=2)

    def _build_footer(self, root):
        self.progress_bar = ttk.Progressbar(root, maximum=100, mode="determinate")
        self.progress_bar.pack(fill="x", pady=(4, 10))

        footer = ttk.Frame(root)
        footer.pack(fill="x")
        footer.columnconfigure(0, weight=1)
        ttk.Label(footer, textvariable=self.status_var, style="Muted.TLabel",
                  wraplength=360, justify="left").grid(row=0, column=0, sticky="w")
        self.download_button = ttk.Button(footer, text="Baixar", style="Accent.TButton",
                                          command=self.start_download)
        self.download_button.grid(row=0, column=1, sticky="e", padx=(12, 0))

    def _on_mode_changed(self):
        if self.mode_var.get() == MODE_VIDEO:
            self.audio_options.grid_remove()
            self.video_options.grid()
        else:
            self.video_options.grid_remove()
            self.audio_options.grid()
        self._on_audio_format_changed()
        self._refresh_controls()
        self._reset_progress()

    def _reset_progress(self, _event=None):
        """Esvazia a barra do download anterior quando o usuário segue para o próximo passo."""
        if self.busy:
            return
        self.progress_bar["value"] = 0
        self.status_var.set("Pronto para baixar." if self.yt is not None else "")

    def _on_audio_format_changed(self, _event=None):
        # Sem conversão ou em WAV (sem compressão), não há bitrate para escolher.
        uses_bitrate = self.audio_format_var.get() == "MP3"
        self.audio_quality_combo.configure(state="readonly" if uses_bitrate else "disabled")

    def _refresh_controls(self):
        self.load_button.state(["disabled" if self.busy else "!disabled"])
        # Azul indica que há um link novo para carregar.
        url = self.url_var.get().strip()
        has_new_link = bool(url) and url != self.loaded_url and not self.busy
        self.load_button.configure(style="LinkReady.TButton" if has_new_link else "TButton")
        has_content = self.yt is not None and (
            self.mode_var.get() == MODE_AUDIO or bool(self.video_streams))
        can_download = has_content and not self.busy
        self.download_button.state(["!disabled" if can_download else "disabled"])

    def _set_busy(self, busy):
        self.busy = busy
        self._refresh_controls()
        if not busy and self.pending_update is not None:
            # Espera a tela atualizar antes de abrir a pergunta.
            self.master.after(300, self._offer_update)

    def _set_progress(self, percent):
        self.progress_bar["value"] = percent
        self.status_var.set(f"Baixando: {percent}%")

    def _show_load_state(self, text, label_style, icon=""):
        self.load_state_var.set(text)
        self.load_state_label.configure(style=label_style, image=icon, compound="left")

    def _show_video_card(self, title, meta, thumbnail):
        self.video_title_var.set(title)
        self.video_meta_var.set(meta)
        # Sem miniatura, um bloco cinza mantém o tamanho do cartão.
        image = thumbnail or Image.new("RGB", THUMBNAIL_SIZE, COLOR_BORDER)
        # Guardada em self pelo mesmo motivo das outras imagens.
        self.thumbnail = ImageTk.PhotoImage(image, master=self.master)
        self.thumbnail_label.configure(image=self.thumbnail)
        self.video_card.grid()

    def _stop_load_animation(self):
        self.load_button.configure(text="Carregar")
        self.progress_bar.stop()
        self.progress_bar.configure(mode="determinate")
        self.progress_bar["value"] = 0

    # ---------- Comunicação entre threads ----------

    def _post(self, callback, *args):
        """Agenda `callback` na thread principal; é a única forma de as threads tocarem no Tk."""
        self.events.put((callback, args))

    def _poll_events(self):
        try:
            while True:
                callback, args = self.events.get_nowait()
                callback(*args)
        except queue.Empty:
            pass
        finally:
            self.master.after(POLL_INTERVAL_MS, self._poll_events)

    # ---------- Atualização ----------

    def _update_check_worker(self):
        cleanup_previous_update(sys.executable)
        try:
            info = check_for_update()
        except Exception:
            return  # sem internet ou GitHub fora do ar: tenta na próxima vez que abrir
        if info is not None:
            self._post(self._on_update_found, info)

    def _on_update_found(self, info):
        self.pending_update = info
        if not self.busy:
            self._offer_update()

    def _offer_update(self):
        """Pergunta se pode atualizar; nunca interrompe um carregamento ou download."""
        info = self.pending_update
        if info is None or self.busy:
            return
        self.pending_update = None
        if not messagebox.askyesno(
                APP_NAME,
                f"Há uma nova versão do {APP_NAME}: {info.tag} (você tem a {APP_VERSION}).\n\n"
                "Deseja atualizar agora? O app será reiniciado."):
            return
        self.updating = True
        self.progress_bar["value"] = 0
        self.status_var.set("Baixando atualização...")
        self._set_busy(True)
        threading.Thread(target=self._update_worker, args=(info,), daemon=True).start()

    def _update_worker(self, info):
        exe = sys.executable
        new_file = exe + ".new"
        try:
            download_update(info, new_file, lambda p: self._post(self._set_update_progress, p))
            install_update(exe, new_file)
        except Exception as e:
            remove_quietly(new_file)
            self._post(self._on_update_error, info, e)
        else:
            self._post(self._on_update_installed, exe)

    def _set_update_progress(self, percent):
        self.progress_bar["value"] = percent
        self.status_var.set(f"Baixando atualização: {percent}%")

    def _on_update_installed(self, exe):
        try:
            restart(exe)
        except OSError as e:
            self.updating = False
            self._set_busy(False)
            self.status_var.set("Atualização instalada. Abra o PyTube de novo.")
            messagebox.showinfo(APP_NAME, f"Atualização instalada, mas o app não reiniciou: {e}\n\n"
                                          "Abra o PyTube de novo.")
            return
        self.master.destroy()

    def _on_update_error(self, info, error):
        self.updating = False
        self.progress_bar["value"] = 0
        self.status_var.set("A atualização falhou.")
        self._set_busy(False)
        if isinstance(error, PermissionError):
            reason = "sem permissão para alterar a pasta do PyTube"
        else:
            reason = str(error)
        if messagebox.askyesno(
                "Erro",
                f"Não foi possível atualizar: {reason}\n\n"
                "Deseja abrir a página da nova versão para baixá-la manualmente?"):
            try:
                open_path(info.page)
            except OSError as e:
                messagebox.showerror("Erro", f"Não foi possível abrir: {e}")

    # ---------- Pasta de destino ----------

    def select_folder(self):
        folder = filedialog.askdirectory(initialdir=self.folder_var.get())
        if folder:
            self.folder_var.set(folder)
            self._reset_progress()

    def open_folder(self):
        folder = self.folder_var.get()
        if not os.path.isdir(folder):
            messagebox.showerror("Erro", "Pasta não encontrada.")
            return
        try:
            open_path(folder)
        except OSError as e:
            messagebox.showerror("Erro", f"Não foi possível abrir a pasta: {e}")

    # ---------- Carregamento ----------

    def load_video(self, _event=None):
        if self.busy:
            return
        url = self.url_var.get().strip()
        if not url:
            messagebox.showerror("Erro", "Insira o link do vídeo.")
            return

        self.yt = None
        self.video_streams = []
        self.loaded_url = url
        self.quality_combo.configure(values=[])
        self.quality_var.set("")
        self.status_var.set("")
        self._show_load_state("Carregando vídeo...", "CardMuted.TLabel")
        self.video_card.grid_remove()
        self.load_button.configure(text="Carregando...")
        self.progress_bar.configure(mode="indeterminate")
        self.progress_bar.start(15)
        self._set_busy(True)
        threading.Thread(target=self._load_worker, args=(url,), daemon=True).start()

    def _load_worker(self, url):
        try:
            yt = YouTube(url, on_progress_callback=self._on_progress)
            streams = list_video_streams(yt)
            title = yt.title
            meta = f"{yt.author} · {format_duration(yt.length)}"
            thumbnail = fetch_thumbnail(yt)
        except Exception as e:
            # Comparado pelo nome para o app não depender de uma classe interna do pytubefix,
            # que pode mudar quando a biblioteca for atualizada.
            outdated = type(e).__name__ == "BotDetection"
            self._post(self._on_load_error, HINT_OUTDATED if outdated else str(e))
        else:
            self._post(self._on_load_done, yt, streams, title, meta, thumbnail)

    def _on_load_done(self, yt, streams, title, meta, thumbnail):
        self._stop_load_animation()
        self.yt = yt
        self.video_streams = streams
        self.quality_combo.configure(values=[f"{s.resolution} · {s.fps} fps" for s in streams])
        if streams:
            self.quality_combo.current(0)
        self._show_load_state("Vídeo carregado", "Success.TLabel", icon=self.ok_icon)
        self._show_video_card(title, meta, thumbnail)
        self.status_var.set("Pronto para baixar.")
        self._set_busy(False)

    def _on_load_error(self, message):
        self._stop_load_animation()
        self.loaded_url = ""  # o link continua pendente: azul convida a tentar de novo
        self._show_load_state("✕ Não foi possível carregar o vídeo.", "Failure.TLabel")
        self._set_busy(False)
        messagebox.showerror("Erro", f"Erro ao carregar vídeo: {message}")

    # ---------- Download ----------

    def start_download(self):
        if self.busy or self.yt is None:
            return

        video_stream = None
        audio_format = self.audio_format_var.get()
        if self.mode_var.get() == MODE_VIDEO:
            index = self.quality_combo.current()
            if index < 0:
                messagebox.showerror("Erro", "Selecione uma qualidade de vídeo.")
                return
            video_stream = self.video_streams[index]
            audio_format = FORMAT_NONE

        job = DownloadJob(
            yt=self.yt,
            folder=self.folder_var.get(),
            video_stream=video_stream,
            audio_format=audio_format,
            audio_quality=self.audio_quality_var.get(),
        )
        self.downloading = True
        self.progress_bar["value"] = 0
        self.status_var.set("Iniciando...")
        self._set_busy(True)
        threading.Thread(target=self._download_worker, args=(job,)).start()

    def _on_progress(self, stream, _chunk, bytes_remaining):
        if self.cancel_event.is_set():
            raise DownloadCancelled()
        total = stream.filesize
        if not total:
            return
        start, width = self.progress_range
        self._post(self._set_progress, start + (total - bytes_remaining) * width // total)

    def _download_worker(self, job):
        try:
            ffmpeg = None
            if job.needs_ffmpeg:
                ffmpeg = find_ffmpeg()
                if ffmpeg is None:
                    raise RuntimeError(
                        "FFmpeg não encontrado. Coloque-o na pasta ffmpeg ou no PATH.")
            os.makedirs(job.folder, exist_ok=True)
            # Temporários ficam em uma subpasta do destino, que é apagada mesmo em caso de falha.
            with tempfile.TemporaryDirectory(prefix=".pytube_", dir=job.folder,
                                             ignore_cleanup_errors=True) as temp:
                if job.video_stream is not None:
                    saved = self._save_video(job, ffmpeg, temp)
                else:
                    saved = self._save_audio(job, ffmpeg, temp)
        except DownloadCancelled:
            pass
        except Exception as e:
            self._post(self._on_download_error, str(e))
        else:
            self._post(self._on_download_done, saved)

    def _fetch(self, job, pick, temp, filename, start, width):
        """Baixa o stream que `pick(yt)` escolhe e devolve (caminho, stream).

        Se o YouTube recusar o link com 403, recarrega o vídeo para obter links novos e tenta de
        novo, com cada cliente de RETRY_CLIENTS.
        """
        yt = job.yt
        retries = iter(RETRY_CLIENTS)
        while True:
            stream = pick(yt)
            self.progress_range = (start, width)
            self._post(self._set_progress, start)
            try:
                path = stream.download(output_path=temp, filename=filename, skip_existing=False)
            except HTTPError as e:
                if e.code != 403:
                    raise
                yt = self._reload_for_retry(job.yt.watch_url, retries)
                if yt is None:
                    raise RuntimeError(
                        "o YouTube recusou o download (HTTP 403), mesmo após novas tentativas. "
                        "Tente de novo em alguns minutos. Se continuar, feche e abra o PyTube "
                        "para procurar uma atualização.") from e
                continue
            if not path or not os.path.getsize(path):
                raise RuntimeError("O YouTube não entregou o arquivo. Tente novamente.")
            return path, stream

    def _reload_for_retry(self, url, retries):
        """Carrega o vídeo de novo, o que gera links novos; devolve None se acabarem os clientes."""
        for client in retries:
            if self.cancel_event.is_set():
                raise DownloadCancelled()
            self._post(self.status_var.set, "O YouTube recusou o link. Tentando de novo...")
            options = {"client": client} if client else {}
            try:
                yt = YouTube(url, on_progress_callback=self._on_progress, **options)
                yt.streams  # força a leitura dos links agora, dentro do try
                return yt
            except Exception:
                continue
        return None

    def _reload(self, url, client):
        """Carrega o vídeo de novo, o que gera links de download novos."""
        options = {"client": client} if client else {}
        return YouTube(url, on_progress_callback=self._on_progress, **options)

    def _prepare_processing(self, message):
        if self.cancel_event.is_set():
            raise DownloadCancelled()
        self._post(self.status_var.set, message)

    def _publish(self, source, job, extension):
        """Move o arquivo pronto para o destino, para nunca deixar um resultado incompleto lá."""
        name = safe_filename(job.yt.title, job.yt.video_id)
        target = unique_path(job.folder, name, extension)
        shutil.move(source, target)
        return target

    def _save_video(self, job, ffmpeg, temp):
        chosen = job.video_stream
        video_file, _ = self._fetch(
            job, lambda yt: same_video_stream(yt, chosen), temp, "video.mp4", 0, 50)
        audio_file, audio_stream = self._fetch(
            job, lambda yt: best_audio_stream(yt, prefer_mp4=True), temp, "audio.tmp", 50, 50)
        # AAC entra no MP4 sem recodificar, então evita perda de qualidade e é mais rápido.
        audio_codec = "copy" if audio_stream.mime_type == "audio/mp4" else "aac"

        self._prepare_processing("Mesclando vídeo e áudio...")
        output = os.path.join(temp, "saida.mp4")
        run_ffmpeg(ffmpeg, "-i", video_file, "-i", audio_file, "-map", "0:v:0", "-map", "1:a:0",
                   "-c:v", "copy", "-c:a", audio_codec, output)
        return self._publish(output, job, "mp4")

    def _save_audio(self, job, ffmpeg, temp):
        convert = job.audio_format != FORMAT_NONE
        # Sem conversão, o M4A é o formato que mais players abrem.
        audio_file, stream = self._fetch(
            job, lambda yt: best_audio_stream(yt, prefer_mp4=not convert),
            temp, "audio.tmp", 0, 100)

        if not convert:
            is_mp4 = stream.mime_type == "audio/mp4"
            extension = "m4a" if is_mp4 else stream.mime_type.split("/")[-1]
            return self._publish(audio_file, job, extension)

        extension = job.audio_format.lower()
        self._prepare_processing(f"Convertendo para {job.audio_format}...")
        output = os.path.join(temp, f"saida.{extension}")
        args = ["-i", audio_file, "-vn", "-ar", "44100", "-ac", "2"]
        if extension == "mp3":
            quality = job.audio_quality
            args += ["-b:a", DEFAULT_BITRATE if quality == QUALITY_DEFAULT else quality]
        run_ffmpeg(ffmpeg, *args, output)
        return self._publish(output, job, extension)

    def _on_download_done(self, path):
        self.downloading = False
        self.progress_bar["value"] = 100
        self.status_var.set(f"Concluído: {os.path.basename(path)}")
        self._set_busy(False)
        self._show_success_dialog(path)

    def _show_success_dialog(self, path):
        dialog = tk.Toplevel(self.master, bg=COLOR_CARD)
        dialog.withdraw()
        dialog.title(APP_NAME)
        dialog.resizable(False, False)
        dialog.transient(self.master)

        body = ttk.Frame(dialog, style="Card.TFrame", padding=22)
        body.pack(fill="both", expand=True)
        ttk.Label(body, image=self.success_icon, style="Card.TLabel").grid(
            row=0, column=0, rowspan=3, sticky="n", padx=(0, 18))
        ttk.Label(body, text="Download concluído!", style="DialogTitle.TLabel").grid(
            row=0, column=1, sticky="w")
        ttk.Label(body, text=os.path.basename(path), style="Card.TLabel",
                  wraplength=380, justify="left").grid(
            row=1, column=1, sticky="w", pady=(8, 2))
        folder = os.path.normpath(os.path.dirname(path))
        details = f"{format_size(os.path.getsize(path))}\n{folder}"
        ttk.Label(body, text=details, style="CardMuted.TLabel",
                  wraplength=380, justify="left").grid(row=2, column=1, sticky="w")

        def close():
            dialog.destroy()
            self._reset_progress()

        def run_and_close(action):
            close()
            try:
                action(path)
            except OSError as e:
                messagebox.showerror("Erro", f"Não foi possível abrir: {e}")

        buttons = ttk.Frame(body, style="Card.TFrame")
        buttons.grid(row=3, column=0, columnspan=2, sticky="e", pady=(20, 0))
        open_button = ttk.Button(buttons, text="Abrir arquivo", style="Primary.TButton",
                                 command=lambda: run_and_close(open_path))
        open_button.pack(side="left")
        ttk.Button(buttons, text="Mostrar na pasta",
                   command=lambda: run_and_close(show_in_folder)).pack(side="left", padx=(8, 0))
        ttk.Button(buttons, text="Fechar", command=close).pack(side="left", padx=(8, 0))

        dialog.protocol("WM_DELETE_WINDOW", close)
        dialog.bind("<Return>", lambda _event: open_button.invoke())
        dialog.bind("<Escape>", lambda _event: close())

        # Centraliza sobre a janela principal.
        dialog.update_idletasks()
        x = self.master.winfo_rootx() + (self.master.winfo_width() - dialog.winfo_reqwidth()) // 2
        y = self.master.winfo_rooty() + (self.master.winfo_height() - dialog.winfo_reqheight()) // 3
        dialog.geometry(f"+{x}+{y}")
        dialog.deiconify()
        dialog.grab_set()
        open_button.focus_set()
        self.master.bell()

    def _on_download_error(self, message):
        self.downloading = False
        self.progress_bar["value"] = 0
        self.status_var.set("O download falhou.")
        self._set_busy(False)
        messagebox.showerror("Erro", f"Erro no download: {message}")

    def on_close(self):
        if self.downloading:
            if not messagebox.askyesno(
                    APP_NAME, "Há um download em andamento. Deseja cancelar e fechar?"):
                return
            # A thread percebe no próximo bloco baixado, limpa os temporários e termina.
            self.cancel_event.set()
        self.master.destroy()


def hide_child_consoles():
    """Evita janelas pretas no exe sem console.

    Vale para todos os subprocessos porque o pytubefix também abre o Node e não permite
    configurar isso.
    """
    class HiddenPopen(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            flags = kwargs.get("creationflags", 0) | subprocess.CREATE_NO_WINDOW
            super().__init__(*args, **{**kwargs, "creationflags": flags})

    subprocess.Popen = HiddenPopen


def self_test(log_path):
    """Testa o app sem abrir a janela, para o atualizar.py. Retorna 0 só se tudo funcionar."""
    def log(message):
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(message + "\n")

    if find_ffmpeg() is None:
        log("FALHOU: FFmpeg não encontrado.")
        return 1

    failed = False
    for url in SELF_TEST_URLS:
        try:
            yt = YouTube(url)
            title = yt.title
            if not list_video_streams(yt):
                raise RuntimeError("nenhuma qualidade de vídeo disponível")
            stream = best_audio_stream(yt, prefer_mp4=True)
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
                path = stream.download(output_path=temp, filename="audio.tmp")
                if not path or not os.path.getsize(path):
                    raise RuntimeError("o áudio veio vazio")
            log(f"OK: {title}")
        except Exception as e:
            log(f"FALHOU: {url}: {type(e).__name__}: {e}")
            failed = True
    return 1 if failed else 0


def main():
    if os.name == "nt":
        hide_child_consoles()
        # Sem isto, o Windows abre um diálogo se o FFmpeg testado não achar suas DLLs.
        ctypes.windll.kernel32.SetErrorMode(SEM_FAILCRITICALERRORS)
        if len(sys.argv) == 3 and sys.argv[1] == "--testar":
            sys.exit(self_test(sys.argv[2]))
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (AttributeError, OSError):
            pass
    root = tk.Tk()
    PyTubeApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
