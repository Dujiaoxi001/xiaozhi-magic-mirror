"""本地音频文件元数据."""

from pathlib import Path

from src.logging import get_logger

logger = get_logger()

try:
    from mutagen import File as MutagenFile
    from mutagen.id3 import ID3NoHeaderError

    MUTAGEN_AVAILABLE = True
except ImportError:
    MUTAGEN_AVAILABLE = False


class MusicMetadata:
    """一首缓存文件的标题/艺人等信息."""

    def __init__(self, file_path: Path):
        self.file_path = file_path
        self.filename = file_path.name
        self.file_id = file_path.stem
        self.file_size = file_path.stat().st_size

        self.title: str | None = None
        self.artist: str | None = None
        self.album: str | None = None
        self.duration: float | None = None

    def extract_metadata(self) -> bool:
        if not MUTAGEN_AVAILABLE:
            return False

        try:
            audio_file = MutagenFile(self.file_path)
            if audio_file is None:
                return False

            if hasattr(audio_file, "info"):
                self.duration = getattr(audio_file.info, "length", None)

            tags = audio_file.tags if audio_file.tags else {}
            # 顺序有讲究：前三个是 ID3/MP4 的键；flac/ogg/opus 的 Vorbis
            # 注释用同名小写键，放在非 ASCII 键之前，避免后者触发异常。
            self.title = self._get_tag_value(
                tags, ["TIT2", "TITLE", "title", "\xa9nam"]
            )
            self.artist = self._get_tag_value(
                tags, ["TPE1", "ARTIST", "artist", "\xa9ART"]
            )
            self.album = self._get_tag_value(
                tags, ["TALB", "ALBUM", "album", "\xa9alb"]
            )
            return True

        except ID3NoHeaderError:
            return True
        except Exception as e:
            logger.debug(f"提取元数据失败 {self.filename}: {e}")
            return False

    def _get_tag_value(self, tags: dict, tag_names: list[str]) -> str | None:
        for tag_name in tag_names:
            try:
                if tag_name not in tags:
                    continue
                value = tags[tag_name]
            except Exception:
                # mutagen 的 Vorbis 注释对非 ASCII 键（MP4 的 ©nam 等）
                # 会直接 raise ValueError，这里逐个键容错，别让整首歌失败
                continue
            if isinstance(value, (list, tuple)) and value:
                return str(value[0])
            if value:
                return str(value)
        return None

    def format_duration(self) -> str:
        if self.duration is None:
            return "未知"
        minutes = int(self.duration) // 60
        seconds = int(self.duration) % 60
        return f"{minutes:02d}:{seconds:02d}"

    def display_name(self) -> str:
        """歌单/播报用的名字。

        有标签显示「歌名 - 歌手」；没有标签（wav、ape 等常见情况）
        回退到文件名（带后缀），否则一堆文件都变成「未知标题」分不清。
        """
        if self.title:
            artist = self.artist or "未知艺术家"
            return f"{self.title} - {artist}"
        return self.filename
