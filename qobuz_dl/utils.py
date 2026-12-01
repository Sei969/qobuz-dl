import re
import string
import locale
import os
import logging
import subprocess
import time
from qobuz_dl.color import GREEN, RED, YELLOW, CYAN, OFF
import unicodedata

from mutagen import MutagenError
from mutagen.mp3 import EasyMP3, MP3
from mutagen.flac import FLAC

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

EXTENSIONS = (".mp3", ".flac")


class PartialFormatter(string.Formatter):
    """
    A custom string formatter that safely handles missing variables during string evaluation.
    Prevents KeyErrors when a requested metadata tag is missing from the API response.
    """
    def __init__(self, missing="n/a", bad_fmt="n/a"):
        self.missing, self.bad_fmt = missing, bad_fmt

    def get_field(self, field_name, args, kwargs):
        try:
            val = super(PartialFormatter, self).get_field(field_name, args, kwargs)
        except (KeyError, AttributeError):
            val = None, field_name
        return val

    def format_field(self, value, spec):
        if not value:
            return self.missing
        try:
            return super(PartialFormatter, self).format_field(value, spec)
        except ValueError:
            if self.bad_fmt:
                return self.bad_fmt
            raise

def read_config_file(config, path):
    """
    Reads config.ini into a ConfigParser as UTF-8, like every other text file
    written by qobuz-dl.

    A UTF-8 BOM (added by some editors, e.g. older Windows Notepad) is skipped.
    Files saved by older versions in the system encoding (e.g. cp1252 on Windows)
    are still read by falling back to that encoding.

    Args:
        config (configparser.ConfigParser): The parser to fill.
        path (str): Path to config.ini.

    Returns:
        list: The files that were successfully read (as ConfigParser.read).
    """
    try:
        return config.read(path, encoding="utf-8-sig")
    except UnicodeDecodeError:
        for section in config.sections():
            config.remove_section(section)
        config[config.default_section].clear()
        return config.read(path, encoding=locale.getpreferredencoding(False))


def make_m3u(pl_directory, remote_items=None):
    """
    Generates a UTF-8 encoded .m3u8 playlist file.
    
    If remote_items (Qobuz API playlist order) is provided, it utilizes a robust O(1) 
    4-pass matching algorithm (ID -> ISRC -> Title -> Filename) to preserve the exact 
    online track order, completely ignoring physical local filenames.

    Args:
        pl_directory (str): The local directory containing the downloaded audio files.
        remote_items (list, optional): The list of track dictionaries from the Qobuz API. Defaults to None.
    """
    import os
    import re
    import logging
    from mutagen.id3 import ID3
    from mutagen.flac import FLAC
    from mutagen import File
    
    logger = logging.getLogger(__name__)
    EXTENSIONS = (".mp3", ".flac")

    track_list = ["#EXTM3U"]
    rel_folder = os.path.basename(os.path.normpath(pl_directory))
    pl_name = rel_folder + ".m3u8"
    pl_full_path = os.path.join(pl_directory, pl_name)

    # 1. Scan the local folder and extract deep tags
    local_files_info = []
    for local, dirs, files in os.walk(pl_directory):
        dirs.sort()
        for f in files:
            if os.path.splitext(f)[-1].lower() in EXTENSIONS:
                audio_full_path = os.path.abspath(os.path.join(local, f))
                info = {
                    'path': audio_full_path, 
                    'title': '', 
                    'artist': '', 
                    'isrc': '', 
                    'qobuz_id': '',
                    'duration': 0
                }
                try:
                    # Generic length via mutagen.File
                    audio_gen = File(audio_full_path)
                    if audio_gen and audio_gen.info:
                        info['duration'] = int(audio_gen.info.length)

                    # Deep Tag Parsing
                    if audio_full_path.lower().endswith('.flac'):
                        audio = FLAC(audio_full_path)
                        info['qobuz_id'] = audio.get("QOBUZTRACKID", [None])[0]
                        info['isrc'] = audio.get("ISRC", [None])[0]
                        info['title'] = audio.get("TITLE", [""])[0]
                        info['artist'] = audio.get("ARTIST", [""])[0]
                    else:
                        audio = ID3(audio_full_path)
                        # Correct way to find custom TXXX frames in ID3
                        for frame in audio.getall("TXXX"):
                            if frame.desc.upper() == "QOBUZTRACKID":
                                info['qobuz_id'] = frame.text[0]
                                break
                        isrc_frame = audio.get("TSRC")
                        info['isrc'] = isrc_frame.text[0] if isrc_frame else None
                        tit2 = audio.get("TIT2")
                        info['title'] = tit2.text[0] if tit2 else ""
                        tpe1 = audio.get("TPE1")
                        info['artist'] = tpe1.text[0] if tpe1 else ""
                except Exception as e:
                    logger.debug(f"Error reading tags for {f}: {e}")
                    info['title'] = os.path.splitext(f)[0] # Fallback title
                
                local_files_info.append(info)

    ordered_files = []

    # 2. Match with Qobuz API order (4-Pass Algorithm)
    if remote_items:
        # Pre-index the local files into dictionaries for O(1) single lookups
        by_tid = {str(f['qobuz_id']): f for f in local_files_info if f.get('qobuz_id')}
        by_isrc = {str(f['isrc']): f for f in local_files_info if f.get('isrc')}
        by_title = {str(f['title']).strip().lower(): f for f in local_files_info if f.get('title')}
        
        missing_count = 0
        table_header = (
            f"\n{RED}{'━'*80}\n"
            f"{YELLOW}{'MISSING LOCAL TRACKS':^80}\n"
            f"{RED}{'━'*80}{OFF}\n"
            f"{CYAN}{'TITLE':<35} │ {'ARTIST':<25} │ {'ID':<12}{OFF}\n"
            f"{'─'*80}"
        )
        
        for item in remote_items:
            tid = str(item.get("id", ""))
            isrc = str(item.get("isrc", ""))
            track_title = item.get("title", "Unknown Title")
            album_artist = item.get("album", {}).get("artist", {}).get("name")
            performer_name = item.get("performer", {}).get("name", "Unknown Artist")
            final_artist = performer_name if album_artist in [None, "Various Artists"] else album_artist
            
            # Pass 1-3: Fast dictionary lookups
            best_match = by_tid.get(tid) or by_isrc.get(isrc) or by_title.get(track_title.strip().lower())
            
            # Pass 4: Fallback to filename substring match
            if not best_match and track_title != "Unknown Title":
                for f_info in local_files_info:
                    if track_title.lower() in os.path.basename(f_info['path']).lower():
                        best_match = f_info
                        break
            
            if best_match:
                ordered_files.append(best_match)
                # La riga available_files.remove(best_match) è stata rimossa
                # per permettere tracce duplicate all'interno della stessa playlist.
            else:
                if missing_count == 0:
                    logger.warning(table_header)
                row = f"{track_title[:35]:<35} │ {final_artist[:25]:<25} │ {tid:<12}"
                logger.warning(f"{YELLOW}{row}{OFF}")
                missing_count += 1
                
        if missing_count > 0:
            logger.warning(f"{RED}{'━'*80}{OFF}\n")

    # 3. Fallback (Albums or failed matching): Natural sort
    if not remote_items or len(ordered_files) == 0:
        def natural_sort_key(s):
            return [int(text) if text.isdigit() else text.lower() for text in re.split(r'(\d+)', s)]
        
        ordered_files = sorted(local_files_info, key=lambda x: natural_sort_key(os.path.basename(x['path'])))

    # 4. Generate M3U
    for f_info in ordered_files:
        audio_rel_path = os.path.relpath(f_info['path'], pl_directory)
        
        disp_title = f_info['title'] or "Unknown Title"
        disp_artist = f_info['artist'] or "Unknown Artist"
        length = f_info['duration']

        index = f"#EXTINF:{length}, {disp_artist} - {disp_title}\n{audio_rel_path}"
        track_list.append(index)

    if len(track_list) > 1:
        with open(pl_full_path, "w", encoding="utf-8") as pl:
            pl.write("\n".join(track_list))


def label_matches(label, filter_label):
    """
    Checks whether a Qobuz label matches the --filter-label value.

    A numeric filter must equal the label ID; any filter also matches when it is
    contained in the label name (case-insensitive). A missing label never matches.

    Args:
        label (dict | None): The "label" object from the Qobuz API.
        filter_label (str): The label name or numeric label ID given by the user.

    Returns:
        bool: True if the label matches the filter.
    """
    label = label or {}
    name = str(label.get("name") or "").strip()
    label_id = str(label.get("id") or "").strip()
    if filter_label.isdigit() and filter_label == label_id:
        return True
    return bool(name) and filter_label.lower() in name.lower()


def smart_discography_filter(
    contents: list, save_space: bool = False, skip_extras: bool = False
) -> list:
    """
    Heuristic Engine for intelligent discography filtering.
    
    When downloading some artists' discography, many random and spam-like
    albums can get downloaded. This filters out duplicates and unwanted releases.

    This function removes:
        * albums by other artists, which may contain a feature from the requested artist
        * duplicate albums in different qualities
        * (optionally) removes collector's, deluxe, live albums

    Args:
        contents (list): Contents returned by Qobuz API.
        save_space (bool): If True, chooses highest bit depth but lowest sampling rate.
        skip_extras (bool): If True, removes albums with extra material (i.e. live, deluxe).

    Returns:
        list: The filtered items list.
    """

    # for debugging
    def print_album(album: dict) -> None:
        logger.debug(
            f"{album['title']} - {album.get('version', '~~')} "
            "({album['maximum_bit_depth']}/{album['maximum_sampling_rate']}"
            " by {album['artist']['name']}) {album['id']}"
        )

    TYPE_REGEXES = {
        "remaster": r"(?i)(re)?master(ed)?",
        "extra": r"(?i)(anniversary|deluxe|live|collector|demo|expanded)",
    }

    def is_type(album_t: str, album: dict) -> bool:
        """Check if album is of type `album_t`"""
        version = album.get("version", "")
        title = album.get("title", "")
        regex = TYPE_REGEXES[album_t]
        return re.search(regex, f"{title} {version}") is not None

    def essence(album: str) -> str:
        """Ignore text in parens/brackets, return all lowercase.
        Used to group two albums that may be named similarly, but not exactly
        the same.
        """
        # Skip leading parentheses, e.g. "(What's the Story) Morning Glory?"
        title = re.sub(r"^\s*(?:\([^)]*\)\s*)+", "", album)
        r = re.match(r"[^\(]+", title)
        return (r.group(0) if r else album).strip().lower()

    requested_artist = contents[0]["name"]
    # The discography comes in pages of 50 releases; use all of them, not just the first
    items = [album for page in contents for album in page["albums"]["items"]]

    # use dicts to group duplicate albums together by title
    title_grouped = dict()
    for item in items:
        title_ = essence(item["title"])
        if title_ not in title_grouped:  # ?
            #            if (t := essence(item["title"])) not in title_grouped:
            title_grouped[title_] = []
        title_grouped[title_].append(item)

    items = []
    for albums in title_grouped.values():
        best_bit_depth = max(a["maximum_bit_depth"] for a in albums)
        get_best = min if save_space else max
        best_sampling_rate = get_best(
            a["maximum_sampling_rate"]
            for a in albums
            if a["maximum_bit_depth"] == best_bit_depth
        )
        remaster_exists = any(is_type("remaster", a) for a in albums)

        def is_valid(album: dict) -> bool:
            return (
                album["maximum_bit_depth"] == best_bit_depth
                and album["maximum_sampling_rate"] == best_sampling_rate
                and album["artist"]["name"] == requested_artist
                and not (  # states that are not allowed
                    (remaster_exists and not is_type("remaster", album))
                    or (skip_extras and is_type("extra", album))
                )
            )

        filtered = tuple(filter(is_valid, albums))
        # most of the time, len is 0 or 1.
        # if greater, it is a complete duplicate,
        # so it doesn't matter which is chosen
        if len(filtered) >= 1:
            items.append(filtered[0])

    return items


def format_duration(duration):
    """
    Formats a duration given in seconds into a HH:MM:SS string.
    
    Args:
        duration (int): The duration in seconds.
        
    Returns:
        str: The formatted time string.
    """
    return time.strftime("%H:%M:%S", time.gmtime(duration))


def create_and_return_dir(directory):
    """
    Safely creates a directory path and returns its absolute path.
    
    Args:
        directory (str): The desired directory path.
        
    Returns:
        str: The absolute path of the created directory.
    """
    fix = os.path.abspath(os.path.expanduser(directory))
    os.makedirs(fix, exist_ok=True)
    return fix


def get_url_info(url):
    """
    Parses a Qobuz URL to extract the media type and ID using regular expressions.

    Compatible with urls of the form:
        https://www.qobuz.com/us-en/{type}/{name}/{id}
        https://open.qobuz.com/{type}/{id}
        https://play.qobuz.com/{type}/{id}
        /us-en/{type}/-/{id}
        
    Args:
        url (str): The input URL string.
        
    Returns:
        tuple: A tuple containing the extracted type (e.g., 'album', 'track') and the ID.
    """
    r = re.search(
        r"(?:https:\/\/(?:w{3}|open|play)\.qobuz\.com)?(?:\/[a-z]{2}-[a-z]{2})"
        r"?\/(album|artist|track|playlist|label)(?:\/[-\w\d]+)?\/([\w\d]+)",
        url,
    )
    return r.groups()


def get_album_artist(qobuz_album: dict) -> list:
    """
    Extracts the album's main artists from the Qobuz API response.
    Returns a list of strings to ensure true Native Multi-Artist Tagging 
    (discrete Vorbis Comments for FLAC files).
    
    Args:
        qobuz_album (dict): Qobuz API response dictionary.
        
    Returns:
        list: A list of the album's main artists.
    """
    try:
        # Se la chiave 'artists' non esiste, ritorna il singolo artista in una lista
        if not qobuz_album.get("artists"):
            single_artist = qobuz_album.get("artist", {}).get("name", "")
            return [single_artist] if single_artist else []

        # Filtra l'array isolando solo chi ha il ruolo 'main-artist'
        main_artists = list(filter(lambda a: "main-artist" in a.get("roles", []),
                                   qobuz_album.get("artists", [])))
        
        # Estrae i nomi puri e li restituisce come lista separata
        if main_artists:
            return [a["name"] for a in main_artists]
        else:
            single_artist = qobuz_album.get("artist", {}).get("name", "")
            return [single_artist] if single_artist else []
            
    except Exception as e:
        logger.error(f"Error getting album artist: {str(e)}")
        single_artist = qobuz_album.get("artist", {}).get("name", "")
        return [single_artist] if single_artist else []


def apply_legacy_charmap(filename: str) -> str:
    """
    Applies legacy character replacement rules for Windows path compatibility.
    Specifically requested for users who prefer standard ASCII over Unicode fullwidth characters.
    
    Args:
        filename (str): The raw string.
        
    Returns:
        str: The sanitized string utilizing basic ASCII replacements.
    """
    # Specific rules requested by the community (JosiahDanger)
    filename = filename.replace(':', '-')
    filename = filename.replace('?', '')
    
    # Standard legacy replacements for other invalid Windows characters
    filename = filename.replace('/', '-')
    filename = filename.replace('\\', '-')
    filename = filename.replace('*', '-')
    filename = filename.replace('"', "'")
    filename = filename.replace('<', '[')
    filename = filename.replace('>', ']')
    filename = filename.replace('|', '-')
    
    # Clean up potential double dashes created by multiple replacements (e.g., "A / B" -> "A - B")
    filename = re.sub(r'\s*-\s*-+', ' -', filename)
    
    return filename


def clean_filename(filename: str, legacy_charmap: bool = False) -> str:
    """
    Cleans up redundant special characters, spaces, and separators in filenames.
    Normalizes Unicode characters to NFC form to ensure cross-platform safety.
    
    Args:
        filename (str): The raw string to clean.
        legacy_charmap (bool, optional): If True, uses basic ASCII replacements instead of Unicode full-width characters. Defaults to False.
        
    Returns:
        str: The fully sanitized filename string.
    """
    # First normalize the Unicode string to NFC form
    filename = unicodedata.normalize('NFC', filename)
    
    # Clean up redundant spaces, separators, and brackets

    # Merge multiple separators (supports spaces, commas, periods, Chinese commas, colons, semicolons, vertical bars, slashes, backslashes, underscores. Does not support the - symbol) into one
    filename = re.sub(r'(?:\s*([,\.\:\;\|/\\_])\s*){2,}', r'\1 ', filename)

    # Define all paired bracket patterns
    patterns = [
        # Handle paired brackets containing only special characters
        (r'\(\s*\W*\s*\)', ''),  # (...)
        (r'\[\s*\W*\s*\]', ''),  # [...]
        (r'\{\s*\W*\s*\}', ''),  # {...}
        (r'<\s*\W*\s*>', ''),  # <...>
        (r'《\s*\W*\s*》', ''),  # 《...》
        (r'〈\s*\W*\s*〉', ''),  # 〈...〉
        (r'「\s*\W*\s*」', ''),  # 「...」
        (r'『\s*\W*\s*』', ''),  # 『...』
        (r'（\s*\W*\s*）', ''),  # （...）
        (r'［\s*\W*\s*］', ''),  # ［...］
        (r'【\s*\W*\s*】', ''),  # 【...】

        # Handle edge cases - remove all special characters and spaces at boundaries
        # If a left bracket is followed by a separator, or a separator is followed by a right bracket, remove them
        (r'(?<=[\(\[\{<《〈「『（［【])(\s*[,\.\:\;\|/\\_]\s*)\b', ''),
        (r'\b(\s*[,\.\:\;\|/\\_]\s*)(?=[】］）』」〉》>\}\]\)])', ''),
    ]

    # Apply each pattern sequentially
    for pattern, replacement in patterns:
        filename = re.sub(pattern, replacement, filename)

    # Merge multiple spaces
    filename = re.sub(r'\s+', ' ', filename)
    
    # Strip trailing dots and spaces
    filename = filename.strip().strip(".").strip()
    
    # --- NEW LOGIC FOR LEGACY CHARMAP ---
    if legacy_charmap:
        return apply_legacy_charmap(filename)
    else:
        return invalid_chars_to_fullwidth(filename)


def invalid_chars_to_fullwidth(filename):
    """
    Converts illegal Windows filename characters to visually similar full-width Unicode characters.
    
    Args:
        filename (str): The raw string.
        
    Returns:
        str: The safely converted string.
    """
    # Illegal characters to full-width characters
    invalid_to_fullwidth = {
        '/': '／',
        '\\': '＼',
        ':': '：',
        '*': '＊',
        '?': '？',
        '"': '＂',
        '<': '＜',
        '>': '＞',
        '|': '｜',
    }

    for invalid_char, fullwidth_char in invalid_to_fullwidth.items():
        filename = filename.replace(invalid_char, fullwidth_char)
    return filename
    
def is_valid_audio_file(file_path: str, is_mp3: bool = False) -> bool:
    """
    Validates that an audio file is non-empty and has a valid format header.

    Performs a lightweight multi-stage integrity check:
    1. File existence and non-zero size check.
    2. Format magic bytes verification ('fLaC' for FLAC, ID3/MPEG sync for MP3).
    3. Structural header verification using Mutagen.

    Args:
        file_path (str): Path to the local audio file to verify.
        is_mp3 (bool): Set to True for MP3 files, False for FLAC files.

    Returns:
        bool: True if the file appears to be a valid, readable audio file; False otherwise.
    """
    if not file_path or not os.path.isfile(file_path):
        return False

    try:
        if os.path.getsize(file_path) == 0:
            return False

        with open(file_path, "rb") as audio_file:
            header = audio_file.read(4)

        if len(header) < 4:
            return False

        if not is_mp3:
            if header != b"fLaC":
                return False
            audio = FLAC(file_path)
            return bool(audio.info and audio.info.length > 0)
        else:
            has_id3 = header[:3] == b"ID3"
            has_mpeg_sync = header[0] == 0xFF and (header[1] & 0xE0) == 0xE0
            if not (has_id3 or has_mpeg_sync):
                return False
            audio = MP3(file_path)
            return bool(audio.info and audio.info.length > 0)

    except (OSError, MutagenError):
        return False    