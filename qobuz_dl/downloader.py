from .lyrics_engine import LyricsEngine
import errno
import logging
import os
import time
import random
import subprocess
import re
import threading
import signal
from typing import Tuple
import concurrent.futures
from concurrent.futures import ThreadPoolExecutor

import requests
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from pathvalidate import sanitize_filename, sanitize_filepath
from tqdm import tqdm

import qobuz_dl.metadata as metadata
from qobuz_dl.color import OFF, GREEN, RED, YELLOW, CYAN
from qobuz_dl.exceptions import NonStreamable
from qobuz_dl.settings import QobuzDLSettings
from qobuz_dl.utils import get_album_artist, clean_filename, label_matches, is_valid_audio_file
from qobuz_dl.db import handle_download_id
from qobuz_dl.constants import DEFAULT_FOLDER, DEFAULT_TRACK, DEFAULT_MULTIPLE_DISC_TRACK, OK_MAX_CHARACTER_LENGTH

# UI Lock to prevent text scrambling during multithreading
print_lock = threading.Lock()

# Global Abort Event for graceful CTRL+C handling and file unlock
abort_event = threading.Event()

def safe_print(*args, **kwargs):
    """
    Thread-safe print function. Prevents UI glitches ("cursor wars") 
    when multiple download threads attempt to log to the terminal simultaneously.
    """
    with print_lock:
        text = " ".join(map(str, args))
        end = kwargs.get('end', '\n')
        tqdm.write(text, end=end)

# --- FIX ISSUE #216: Normalize Release Type ---
def format_release_type(release_type: str) -> str:
    """
    Normalizes the release type from Qobuz APIs.
    
    Converts raw API strings (e.g., 'ep' to 'EP', 'single' to 'Single', 'album' to 'Album').
    
    Args:
        release_type (str): The raw release type string from the API.

    Returns:
        str: The normalized release type, or 'Unknown' as a robust fallback.
    """
    if not release_type:
        return "Unknown"
    
    release_type = release_type.lower()
    if release_type == "ep":
        return "EP"
        
    return release_type.title()
# --------------------------------------------------------


# --- FILE SYSTEM NAME LENGTH LIMIT ---
# Smart truncation counts characters, but Linux and macOS limit a name to 255 bytes.
# Titles in scripts that take 2-4 bytes per character in UTF-8 (CJK, Cyrillic, ...)
# can exceed it, so names the file system refuses are shortened further.
NAME_MAX_BYTES = 255
STATE_PREFIX_BYTES = len("[IN PROGRESS] ".encode("utf-8"))


def _is_name_too_long(parent, name):
    """
    Checks whether the file system refuses a file or folder name as too long.

    The name is only looked up in the nearest existing folder, so nothing is
    created. File systems that accept the name (e.g. Windows) are left alone.

    Args:
        parent (str): The folder that will contain the name (it may not exist yet).
        name (str): The file or folder name.

    Returns:
        bool: True if the file system reports the name as too long.
    """
    while parent and not os.path.isdir(parent):
        up = os.path.dirname(parent)
        if up == parent:
            break
        parent = up
    try:
        os.stat(os.path.join(parent, name))
    except OSError as e:
        return e.errno == errno.ENAMETOOLONG
    return False


def _shorten_utf8(name, max_bytes):
    """Shortens `name` in the middle with "..." until it fits in `max_bytes` bytes of UTF-8."""
    if len(name.encode("utf-8")) <= max_bytes:
        return name
    for keep in range(len(name) - 1, -1, -1):
        head = name[:(keep + 1) // 2].rstrip(' ."-_\'')
        tail = name[len(name) - keep // 2:].lstrip(' ."-_\'')
        short = f"{head}...{tail}"
        if len(short.encode("utf-8")) <= max_bytes:
            return short
    return "..."


def _fit_name(parent, name, suffix="", reserve=0):
    """
    Returns `name` + `suffix` as it is if the file system accepts it, otherwise with
    `name` shortened in the middle until it is accepted.

    Args:
        parent (str): The folder that will contain the name.
        name (str): The part of the name that may be shortened.
        suffix (str, optional): A part kept as it is, e.g. the file extension.
        reserve (int, optional): Bytes to leave free when shortening, e.g. for a prefix.

    Returns:
        str: The name to use.
    """
    if not _is_name_too_long(parent, name + suffix):
        return name + suffix
    max_bytes = NAME_MAX_BYTES - reserve
    while True:
        short = _shorten_utf8(name, max_bytes - len(suffix.encode("utf-8")))
        if max_bytes <= 64 or not _is_name_too_long(parent, short + suffix):
            return short + suffix
        max_bytes -= 16
# -------------------------------------

def process_folder_format_with_subdirs(folder_format, attr_dict, path=None, legacy_charmap=False, disable_truncation=False):
    """
    Parses and sanitizes the user's custom folder format string, generating a safe directory path.

    Args:
        folder_format (str): The format template string (e.g., "{album_artist}/{album_title}").
        attr_dict (dict): The dictionary containing metadata attributes to format the string.
        path (str, optional): The base destination path. Defaults to None.
        legacy_charmap (bool, optional): If True, applies legacy character mapping. Defaults to False.
        disable_truncation (bool, optional): If True, bypasses smart truncation for long paths. Defaults to False.

    Returns:
        str: The fully resolved and sanitized local directory path.
    """
    path_parts = folder_format.split('/')
    cleaned_parts = []
    for part in path_parts:
        if part:
            try:
                formatted_part = part.format(**attr_dict)
                # Apply legacy_charmap support to formatted parts
                cleaned_part = sanitize_filepath(clean_filename(formatted_part, legacy_charmap=legacy_charmap), replacement_text="_")
                
                # --- FIX: SMART TRUNCATION FOR ALBUM FOLDER ---
                if not disable_truncation and cleaned_part and len(cleaned_part) > 120:
                    start_f = cleaned_part[:60].rstrip(' ."-_\'')
                    end_f = cleaned_part[-50:].lstrip(' ."-_\'')
                    cleaned_part = f"{start_f}...{end_f}"
                    
                if cleaned_part:
                    cleaned_parts.append(cleaned_part)
            except KeyError as e:
                logger.warning(f"{YELLOW}Format error ({e}), using original text.{OFF}")
                # Apply legacy_charmap fallback
                cleaned_part = sanitize_filepath(clean_filename(part, legacy_charmap=legacy_charmap), replacement_text="_")
                
                if not disable_truncation and cleaned_part and len(cleaned_part) > 120:
                    start_f = cleaned_part[:60].rstrip(' ."-_\'')
                    end_f = cleaned_part[-50:].lstrip(' ."-_\'')
                    cleaned_part = f"{start_f}...{end_f}"
                    
                if cleaned_part:
                    cleaned_parts.append(cleaned_part)

    if path is not None:
        # Parts the file system refuses as too long are shortened, keeping room for the
        # "[IN PROGRESS] " prefix of album folders; all other parts stay as they are
        parent = path
        for i, part in enumerate(cleaned_parts):
            cleaned_parts[i] = _fit_name(parent, part, reserve=STATE_PREFIX_BYTES)
            parent = os.path.join(parent, cleaned_parts[i])

    final_path = os.path.join(*cleaned_parts) if cleaned_parts else ""
    if path is not None:
        return os.path.join(path, final_path)
    return final_path

QL_DOWNGRADE = "FormatRestrictedByFormatAvailability"
DEFAULT_FORMATS = {
    "MP3": [
        "{album_artist} - {album_title} ({year}) [MP3]",
        "{track_number} - {track_title}",
    ],
    "Unknown": [
        "{album_artist} - {album_title}",
        "{track_number} - {track_title}",
    ],
}

EMB_COVER_NAME = "embed_cover.jpg"

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


class Download:
    """
    The main Download engine handling the retrieval of audio files, booklets, and metadata.
    
    Features include multithreaded queueing, intelligent quality fallbacks, SIGINT hijacking 
    for safe aborts, and on-the-fly metadata tagging.
    """

    def __init__(
        self,
        client,
        item_id: str,
        path: str,
        quality: int,
        embed_art: bool = False,
        albums_only: bool = False,
        downgrade_quality: bool = False,
        cover_og_quality: bool = False,
        no_cover: bool = False,
        folder_format=None,
        track_format=None,
        fetch_lyrics: bool = False,
        no_lrc_files: bool = False,
        synced_lyrics_only: bool = False,
        genius_token: str = None,
        no_credits: bool = False,
        settings: QobuzDLSettings = None,
        download_db=None,
        is_playlist: bool = False,           
        playlist_track_number: int = None, 
        booklet_only: bool = False,
        playlist_as_albums: bool = False,
        album_tag_format: str = "",
        date_tag_format: str = "",
        genre_tag_format: str = "",
    ):
        """
        Initializes the Download class.

        Args:
            client: The authenticated Qobuz API client instance.
            item_id (str): The target Qobuz ID (track or album).
            path (str): Base destination directory.
            quality (int): Requested audio quality format ID.
            embed_art (bool): Flag to embed cover art inside audio tags.
            albums_only (bool): If True, skips Singles and EPs.
            downgrade_quality (bool): If True, automatically fetches lower quality if requested quality is unavailable.
            cover_og_quality (bool): Flag to download original uncompressed cover art.
            no_cover (bool): If True, skips cover art download completely.
            folder_format (str, optional): Custom string format for the album folder.
            track_format (str, optional): Custom string format for the track filenames.
            fetch_lyrics (bool): Flag to fetch synchronized lyrics via LyricsEngine.
            no_lrc_files (bool): If True, lyrics are embedded but not saved as separate .lrc files.
            genius_token (str, optional): Authentication token for the Genius API.
            no_credits (bool): If True, prevents Digital Booklet generation.
            settings (QobuzDLSettings, optional): The application settings object.
            download_db (str, optional): Path to the SQLite sync database.
            is_playlist (bool): True if downloading elements as part of a playlist.
            playlist_track_number (int, optional): The overridden track number in a playlist context.
            booklet_only (bool): If True, downloads only the Digital Booklet and cover art, skipping audio.
            playlist_as_albums (bool): If True, downloads playlist tracks into their original album folders.
        """
        self.client = client
        self.item_id = item_id
        self.path = path
        self.quality = quality
        self.albums_only = albums_only
        self.embed_art = embed_art
        self.downgrade_quality = downgrade_quality
        self.cover_og_quality = cover_og_quality
        self.no_cover = no_cover
        self.folder_format = folder_format or DEFAULT_FOLDER
        self.track_format = track_format or DEFAULT_TRACK
        self.no_credits = no_credits
        self.booklet_only = booklet_only        

        self.fetch_lyrics = fetch_lyrics
        self.no_lrc_files = no_lrc_files
        self.synced_lyrics_only = synced_lyrics_only
        if self.fetch_lyrics:
            self.lyrics_engine = LyricsEngine(genius_token)

        self.settings = settings or QobuzDLSettings()
        self.download_db = download_db
        
        self.is_playlist = is_playlist                       
        self.playlist_track_number = playlist_track_number
        self.playlist_as_albums = playlist_as_albums
        
        self.album_tag_format = album_tag_format
        self.date_tag_format = date_tag_format
        self.genre_tag_format = genre_tag_format
        
        self._original_folder_format = folder_format or DEFAULT_FOLDER
        self._original_track_format = track_format or DEFAULT_TRACK
        self._original_multiple_disc_track_format = settings.multiple_disc_track_format if settings else DEFAULT_MULTIPLE_DISC_TRACK

    def download_id_by_type(self, track=True):
        """
        Routes the download request based on the item type.

        Args:
            track (bool, optional): If True, processes as a single track. Defaults to True.
        """
        self.folder_format = self._original_folder_format
        self.track_format = self._original_track_format
        if self.settings:
            self.settings.multiple_disc_track_format = self._original_multiple_disc_track_format
        
        if not track:
            self.download_release()
        else:
            self.download_track()

    def download_release(self):
        """
        Handles the full download sequence for an album/release.
        
        Features:
        - 3-Stage Fail-Safe Folders ([IN PROGRESS], [INCOMPLETE], clean name).
        - Multithreaded track fetching via ThreadPoolExecutor.
        - SIGINT hijacking to gracefully abort and release file locks.
        - Skips geoblocked/unavailable tracks automatically without crashing.
        """
        count = 0
        album_meta = self.client.get_album_meta(self.item_id)

        if not album_meta.get("streamable"):
            raise NonStreamable("This release is not streamable")

        if self.albums_only and (
            album_meta.get("release_type") != "album"
            or album_meta.get("artist").get("name") == "Various Artists"
        ):
            logger.info(f'{OFF}Ignoring Single/EP/VA: {album_meta.get("title", "n/a")}')
            return

        # --- LABEL INTERSECTION FILTER ---
        """
        Smart Label Filtering Engine.
        Cross-references the downloaded album's label metadata against the user's --filter-label request.
        Safely aborts the download queue for this specific album if there's no match.
        """
        filter_label = getattr(self.settings, 'filter_label', None)
        if filter_label:
            album_label_name = str((album_meta.get("label") or {}).get("name") or "").strip()
            if not label_matches(album_meta.get("label"), filter_label):
                logger.info(f"{OFF}Skipping '{album_meta.get('title', 'Unknown')}': Label mismatch (Found: \"{album_label_name}\", Filter: \"{filter_label}\")")
                return
        # --------------------------------------

        album_title = _get_title(album_meta)
        url = album_meta.get("url", "")
        release_date = album_meta.get("release_date_original", "")

        format_info = self._get_format(album_meta)
        file_format, quality_met, bit_depth, sampling_rate = format_info

        if not self.downgrade_quality and not quality_met:
            logger.info(f"{OFF}Skipping {album_title} as it doesn't meet quality requirement")
            return

        logger.info(
            f"\n{YELLOW}Downloading: {album_title}\nQuality: {file_format}"
            f" ({bit_depth}/{sampling_rate})\n{OFF}"
        )
        
        album_attr = self._get_album_attr(
            album_meta, album_title, file_format, bit_depth, sampling_rate
        )
        
        if int(self.quality) in (7, 27):
            track_qualities = sorted(
                {
                    (t.get("maximum_bit_depth"), t.get("maximum_sampling_rate"))
                    for t in album_meta.get("tracks", {}).get("items", [])
                    if t.get("maximum_bit_depth") and t.get("maximum_sampling_rate")
                }
            )
            if len(track_qualities) > 1:
                tiers_str = ", ".join(f"{bd}b/{sr}kHz" for bd, sr in track_qualities)
                logger.info(
                    f"{CYAN}[*] Mixed-resolution release on Qobuz ({tiers_str}): "
                    f"each track will be downloaded at the highest available quality within your selected tier.{OFF}\n"
                )
        
        self._determine_formats(album_meta=album_meta, album_attr=album_attr, tracks_meta=album_meta["tracks"]["items"],
                                track_attr=None, is_track=False, file_format=file_format, settings=self.settings)
        
        # Retrieve legacy charmap and smart truncation flags from settings
        legacy_flag = getattr(self.settings, 'legacy_charmap', False) if hasattr(self, 'settings') else False
        disable_trunc_flag = getattr(self.settings, 'disable_smart_truncation', False) if hasattr(self, 'settings') else False
        
        target_dirn = process_folder_format_with_subdirs(self.folder_format, album_attr, self.path, legacy_charmap=legacy_flag, disable_truncation=disable_trunc_flag)
        base_path, folder_name = os.path.split(target_dirn)
        
        incomplete_dirn = os.path.join(base_path, f"[INCOMPLETE] {folder_name}")
        inprogress_dirn = os.path.join(base_path, f"[IN PROGRESS] {folder_name}")
        
        is_standard_album = not getattr(self, 'is_playlist', False)

        # A folder name that only fits without the "[IN PROGRESS] " prefix is used as it is,
        # the same way as when renaming the folder fails
        if is_standard_album and _is_name_too_long(base_path, os.path.basename(inprogress_dirn)):
            is_standard_album = False

        if is_standard_album:
            working_dirn = inprogress_dirn
            try:
                if os.path.exists(incomplete_dirn):
                    os.rename(incomplete_dirn, working_dirn)
                elif os.path.exists(target_dirn):
                    os.rename(target_dirn, working_dirn)
            except OSError as e:
                logger.warning(f"{YELLOW}[!] Could not rename existing folder to [IN PROGRESS]. Operating in standard mode. ({e}){OFF}")
                working_dirn = target_dirn
        else:
            working_dirn = target_dirn
            
        os.makedirs(working_dirn, exist_ok=True)
        dirn = working_dirn

        media_count = album_meta.get("media_count", 1)
        is_multiple = True if media_count > 1 else False
        
        delay_time = getattr(self.settings, 'delay', 0)
            
        active_workers = int(getattr(self.settings, 'max_workers', 3))
        is_parallel = False
        
        if delay_time > 0 or getattr(self.settings, 'random_delay', 0) > 0:
            safe_print(f"{YELLOW}[*] Safety Delay active: Multithreading disabled (Sequential mode).{OFF}")
            active_workers = 1
        elif active_workers > 1:
            is_parallel = True
            safe_print(f"{YELLOW}[*] Multithreading Enabled ({active_workers} workers): UI optimized for clean parallel logging.{OFF}")
            
        failed_tracks = 0
        aborted_by_user = False
        abort_event.clear()

        # --- SIGINT HIJACKER (Hacker Fix) ---
        # Intercept Ctrl+C to prevent core/cli from brutally killing the process,
        # ensuring we have time to release file locks and rename the folder to [INCOMPLETE].
        original_sigint = None
        try:
            original_sigint = signal.getsignal(signal.SIGINT)
            def custom_sigint_handler(sig, frame):
                abort_event.set()
                raise KeyboardInterrupt
            signal.signal(signal.SIGINT, custom_sigint_handler)
        except Exception:
            pass

        try:
            self._generate_tracklist(album_meta, dirn, album_title, file_format, bit_depth, sampling_rate)

            if self.settings.no_cover:
                logger.info(f"{OFF}Skipping cover")
            else:
                _get_extra(album_meta["image"]["large"], dirn, art_size=self.settings.saved_art_size)

            if self.settings.embed_art:
                _get_extra(album_meta["image"]["large"], dirn, extra=EMB_COVER_NAME, art_size=self.settings.embedded_art_size)

            if "goodies" in album_meta:
                _download_goodies(album_meta, dirn)
                
            if getattr(self, 'booklet_only', False):
                safe_print(f"{YELLOW}[*] --booklet-only flag active. Skipping audio tracks.{OFF}")
                
                if is_standard_album and working_dirn == inprogress_dirn:
                    try:
                        os.rename(working_dirn, incomplete_dirn)
                    except OSError as e:
                        logger.warning(f"{YELLOW}[!] Impossibile rinominare la cartella in [INCOMPLETE]. ({e}){OFF}")
                
                return
             
            with concurrent.futures.ThreadPoolExecutor(max_workers=active_workers) as executor:
                futures = []
                for i in album_meta["tracks"]["items"]:
                    if abort_event.is_set():
                        break
                    try:
                        parse = self.client.get_track_url(i["id"], fmt_id=self.quality)
                    except Exception as e:
                        safe_print(f"{RED}[!] API Error for track {i.get('track_number', 'unknown')} (ID: {i['id']}): {e}{OFF}")
                        safe_print(f"{YELLOW}[*] Skipping track and continuing with the album...{OFF}")
                        count += 1
                        failed_tracks += 1
                        continue

                    if parse:
                        is_mp3 = True if int(self.quality) == 5 else False
                        futures.append(
                            executor.submit(
                                self._download_and_tag, dirn, count, parse, i, album_meta, False,
                                is_mp3, i.get("media_number") if is_multiple else None, is_parallel=is_parallel
                            )
                        )
                    else:
                        logger.info(f"{OFF}Demo. Skipping")
                        failed_tracks += 1
                    count += 1
                    
                try:
                    for f in futures:
                        while not f.done():
                            if abort_event.is_set():
                                break
                            time.sleep(0.2)
                            
                    if not abort_event.is_set():
                        for f in futures:
                            try:
                                res = f.result()
                                if res is False:
                                    failed_tracks += 1
                            except Exception as inner_e:
                                safe_print(f"{RED}[!] Track download failed: {inner_e}{OFF}")
                                failed_tracks += 1
                except (KeyboardInterrupt, SystemExit):
                    abort_event.set()
                    aborted_by_user = True
                    safe_print(f"\n{RED}[!] CTRL+C Intercepted: Securing files and folders...{OFF}")
                    
            if not aborted_by_user:
                _clean_embed_art(dirn, self.settings)
                if getattr(self, 'fetch_lyrics', False) and not self.no_credits:
                    self._append_lyrics_to_booklet(dirn, album_title)
                    
        except (KeyboardInterrupt, SystemExit):
            abort_event.set()
            aborted_by_user = True
            safe_print(f"\n{RED}[!] CTRL+C Intercepted: Securing files and folders...{OFF}")
            
        finally:
            # Restore original signal handler so the CLI functions normally afterwards
            try:
                if original_sigint:
                    signal.signal(signal.SIGINT, original_sigint)
            except Exception:
                pass
                
        if aborted_by_user:
            # Crucial: Wait for threads to drop OS file locks before attempting folder rename
            time.sleep(1.5)
            
        # --- FINAL DIRECTORY STATE EVALUATION ---
        if is_standard_album and working_dirn == inprogress_dirn:
            final_dirn = target_dirn if (failed_tracks == 0 and not aborted_by_user) else incomplete_dirn
            try:
                os.rename(working_dirn, final_dirn)
            except OSError as e:
                logger.warning(f"{YELLOW}[!] Could not rename final folder state (OS Lock might still be active). ({e}){OFF}")
                final_dirn = working_dirn
            
            if aborted_by_user:
                safe_print(f"{YELLOW}[!] Download aborted. Folder successfully marked as [INCOMPLETE].{OFF}")
            elif failed_tracks > 0:
                safe_print(f"\n{YELLOW}[!] Album downloaded partially ({failed_tracks} tracks skipped). Folder marked as [INCOMPLETE].{OFF}")
        else:
            final_dirn = working_dirn
        
        if aborted_by_user:
            os._exit(1)

        # An incomplete album stays out of the database, so the next run retries its missing tracks
        if failed_tracks > 0:
            safe_print(f"{YELLOW}[!] Not recorded in the database: {failed_tracks} tracks failed. Run again to retry them.{OFF}")
            return

        # --- DATABASE UPGRADE: Inject artist and album metadata ---
        db_artist = album_attr.get("album_artist", "Unknown")
        db_album = album_attr.get("album_title", "Unknown")
        
        handle_download_id(db_path=self.download_db, item_id=self.item_id, add_id=True, media_type="album",
                           quality=self.quality, file_format=file_format, quality_met=quality_met,
                           bit_depth=bit_depth, sampling_rate=sampling_rate, saved_path=final_dirn,
                           url=url, release_date=release_date, artist=db_artist, album=db_album)
        safe_print(f"{GREEN}Completed{OFF}")

    def download_track(self):
        """
        Handles the download sequence for a standalone single track.
        """
        parse = self.client.get_track_url(self.item_id, self.quality)
        if parse:
            track_meta = self.client.get_track_meta(self.item_id)
            
            if getattr(self, 'is_playlist', False) and not getattr(self, 'playlist_as_albums', False) and getattr(self, 'playlist_track_number', None):
                track_meta["track_number"] = self.playlist_track_number
            
            track_title = _get_title(track_meta)
            artist = _safe_get(track_meta, "performer", "name")

            # --- LABEL INTERSECTION FILTER ---
            """
            Smart Label Filtering Engine for standalone tracks and playlists.
            """
            filter_label = getattr(self.settings, 'filter_label', None)
            if filter_label:
                track_label = (track_meta.get("album") or {}).get("label")
                album_label_name = str((track_label or {}).get("name") or "").strip()
                if not label_matches(track_label, filter_label):
                    logger.info(f"{OFF}Skipping track '{track_title}': Label mismatch (Found: \"{album_label_name}\", Filter: \"{filter_label}\")")
                    return
            # --------------------------------------

            logger.info(f"\n{YELLOW}Downloading: {artist} - {track_title}{OFF}")

            url = track_meta.get("album", {}).get("url", "")
            release_date = track_meta.get("release_date_original", "")
            format_info = self._get_format(track_meta, is_track_id=True, track_url_dict=parse)
            file_format, quality_met, bit_depth, sampling_rate = format_info

            folder_format, track_format = _clean_format_str(self.folder_format, self.track_format, str(bit_depth))

            if not self.downgrade_quality and not quality_met:
                logger.info(f"{OFF}Skipping {track_title} as it doesn't meet quality requirement")
                return
                
            track_attr = self._get_track_attr(
                track_meta, track_title, bit_depth, sampling_rate, file_format
            )
            
            self._determine_formats(album_meta=track_meta.get("album", {}), album_attr=None, tracks_meta=[track_meta],
                                    track_attr=track_attr, is_track=True, file_format=file_format, settings=self.settings)
            
            # Retrieve legacy charmap and smart truncation flags from settings
            legacy_flag = getattr(self.settings, 'legacy_charmap', False) if hasattr(self, 'settings') else False
            disable_trunc_flag = getattr(self.settings, 'disable_smart_truncation', False) if hasattr(self, 'settings') else False
            
            dirn = process_folder_format_with_subdirs(self.folder_format, track_attr, self.path, legacy_charmap=legacy_flag, disable_truncation=disable_trunc_flag)
            os.makedirs(dirn, exist_ok=True)

            if getattr(self, 'is_playlist', False) and not getattr(self, 'playlist_as_albums', False):
                logger.info(f"{OFF}Skipping standard cover save to keep playlist folder clean")
            elif self.settings.no_cover:
                logger.info(f"{OFF}Skipping cover")
            else:
                _get_extra(track_meta["album"]["image"]["large"], dirn, art_size=self.settings.saved_art_size)

            if self.settings.embed_art:
                embed_path = os.path.join(dirn, EMB_COVER_NAME)
                if os.path.exists(embed_path):
                    try:
                        os.remove(embed_path)
                    except OSError:
                        pass
                
                _get_extra(track_meta["album"]["image"]["large"], dirn, extra=EMB_COVER_NAME,
                           art_size=self.settings.embedded_art_size)
            else:
                logger.info(f"{OFF}Skipping embedded art")
                
            is_mp3 = True if int(self.quality) == 5 else False
            
            track_ok = self._download_and_tag(
                dirn,
                1,
                parse,
                track_meta,
                track_meta,
                True,
                is_mp3,
                False,
                is_parallel=False
            )

            _clean_embed_art(dirn, self.settings)

            # A failed track stays out of the database, so the next run retries it
            if not track_ok:
                logger.info(f"{YELLOW}[!] Not recorded in the database: '{track_title}' failed. Run again to retry it.{OFF}")
                return

            # --- DATABASE UPGRADE: Inject artist and album metadata ---
            db_artist = track_attr.get("artist", "Unknown")
            db_album = track_attr.get("album", "Unknown")
            
            handle_download_id(db_path=self.download_db, item_id=self.item_id, add_id=True, media_type="track",
                               quality=self.quality, file_format=file_format, quality_met=quality_met,
                               bit_depth=bit_depth, sampling_rate=sampling_rate, saved_path=dirn,
                               url=url, release_date=release_date, artist=db_artist, album=db_album)
        else:
            logger.info(f"{OFF}Demo. Skipping")
        logger.info(f"{GREEN}Completed{OFF}")

    def _download_and_tag(
        self,
        root_dir,
        tmp_count,
        track_url_dict,
        track_metadata,
        album_or_track_metadata,
        is_track,
        is_mp3,
        multiple=None,
        is_parallel=False
    ) -> bool:
        """
        Coordinates the actual downloading, fallback mechanisms, and metadata tagging.

        Tries to download the requested quality; if blocked by the server or Akamai WAF, 
        it automatically attempts to fetch lower tiers. Applies tagging and fetches lyrics upon success.

        Args:
            root_dir (str): Base destination directory for the track.
            tmp_count (int): Temporary file counter.
            track_url_dict (dict): Dictionary containing direct or segmented URLs.
            track_metadata (dict): API metadata specific to the track.
            album_or_track_metadata (dict): The higher-level metadata containing release info.
            is_track (bool): Indicates if the context is a single track download.
            is_mp3 (bool): If True, processes the file as MP3 ID3v2.
            multiple (bool/int, optional): Indicates if part of a multi-disc set. Defaults to None.
            is_parallel (bool, optional): Mutes individual progress bars if multithreading. Defaults to False.

        Returns:
            bool: True if download and tagging succeed, False otherwise (e.g. aborted).
        """
        extension = ".mp3" if is_mp3 else ".flac"

        track_artist = _safe_get(track_metadata, "performer", "name")
        filename_attr = self._get_filename_attr(
            track_artist,
            track_metadata,
            album_or_track_metadata.get("album", {}) if is_track else album_or_track_metadata
        )
        
        from qobuz_dl.utils import PartialFormatter
        fmt = PartialFormatter(missing="", bad_fmt="")
        custom_tags = {}
        
        album_fmt = getattr(self, 'album_tag_format', "")
        if album_fmt:
            custom_tags["ALBUM"] = fmt.format(album_fmt, **filename_attr).strip()
            
        date_fmt = getattr(self, 'date_tag_format', "")
        if date_fmt:
            custom_tags["DATE"] = fmt.format(date_fmt, **filename_attr).strip()
            
        genre_fmt = getattr(self, 'genre_tag_format', "")
        if genre_fmt:
            custom_tags["GENRE"] = fmt.format(genre_fmt, **filename_attr).strip()
            
        if not getattr(self, 'no_album_version_tag', False):
            album_version = filename_attr.get("album_version")
            
            if album_version:
                custom_tags["ALBUMVERSION"] = str(album_version).strip()

        # --- FIX MARROBHD & SYNC-PLAYLIST: CLEAN PLAYLIST NAMING ---
        legacy_flag = getattr(self.settings, 'legacy_charmap', False) if hasattr(self, 'settings') else False
        
        if getattr(self, 'is_playlist', False) and not getattr(self, 'playlist_as_albums', False):
            # Forza un nome file pulito senza numero traccia per le playlist
            clean_playlist_format = "{artist} - {track_title}"
            formatted_path = sanitize_filename(clean_filename(clean_playlist_format.format(**filename_attr), legacy_charmap=legacy_flag), replacement_text="_")
        elif multiple and self.settings.multiple_disc_one_dir:
            formatted_path = sanitize_filename(clean_filename(self.settings.multiple_disc_track_format.format(**filename_attr), legacy_charmap=legacy_flag), replacement_text="_")
        else:
            # FIX MULTI-DISC PATHING: Includiamo la cartella CD nel percorso finale se ci sono più dischi
            base_formatted = sanitize_filename(clean_filename(self.track_format.format(**filename_attr), legacy_charmap=legacy_flag), replacement_text="_")
            total_discs = album_or_track_metadata.get('media_count', 1)
            if multiple and total_discs > 1:
                try: d_num = int(multiple) if not isinstance(multiple, bool) else 1
                except (ValueError, TypeError): d_num = 1
                disc_folder = f"{self.settings.multiple_disc_prefix} {d_num:02}"
                formatted_path = os.path.join(disc_folder, base_formatted)
            else:
                formatted_path = base_formatted
        # -----------------------------------------------------------
            
        # Smart Truncation bypass for file paths based on config settings
        disable_trunc_flag = getattr(self.settings, 'disable_smart_truncation', False) if hasattr(self, 'settings') else False
        max_len = 180
        if not disable_trunc_flag and len(formatted_path) > max_len:
            start_part = formatted_path[:110].rstrip(' ."-_\'')
            end_part = formatted_path[-60:].lstrip(' ."-_\'')
            formatted_path = f"{start_part}...{end_part}"
            
        # The file name is shortened further only if the file system refuses it as too long
        final_dir, final_name = os.path.split(os.path.join(root_dir, formatted_path))
        final_file = os.path.join(final_dir, _fit_name(final_dir, final_name, extension))

        if os.path.exists(final_file):
            if is_valid_audio_file(final_file, is_mp3=is_mp3):
                safe_print(f"{CYAN}[*] Skipping: {os.path.basename(final_file)} (Already exists){OFF}")
                return True
            safe_print(
                f"{YELLOW}[!] Corrupted or 0-byte file detected: {os.path.basename(final_file)}. "
                f"Removing and re-downloading...{OFF}"
            )
            try:
                os.remove(final_file)
            except OSError as e:
                safe_print(f"{RED}[!] Could not remove corrupted file {os.path.basename(final_file)}: {e}{OFF}")
                return False

        if abort_event.is_set():
            return False

        time.sleep(1)
        
        total_discs = album_or_track_metadata.get('media_count', 1)
        if multiple and total_discs > 1 and (not self.settings.multiple_disc_one_dir):
            try:
                d_num = int(multiple) if not isinstance(multiple, bool) else 1
            except (ValueError, TypeError): 
                d_num = 1
            root_dir = os.path.join(root_dir, f"{self.settings.multiple_disc_prefix} {d_num:02}")
        
        if not os.path.exists(root_dir):
            os.makedirs(root_dir, exist_ok=True)

        filename = os.path.join(root_dir, f"~tmp_{tmp_count:02}.tmp")
        track_title = _get_title(track_metadata)
        track_no = str(track_metadata.get('track_number', 0)).zfill(2)
        desc = f"{track_no}. {track_title}"

        FALLBACK_TIERS = [27, 7, 6, 5]
        TIER_NAMES = {27: "24-bit/>96kHz", 7: "24-bit/96kHz", 6: "16-bit/44.1kHz (CD)", 5: "MP3 320kbps"}
        
        try:
            start_idx = FALLBACK_TIERS.index(int(self.quality))
        except ValueError:
            start_idx = 0
            
        # With --no-fallback a track is saved in the requested quality or not at all
        qualities_to_try = FALLBACK_TIERS[start_idx:] if self.downgrade_quality else [int(self.quality)]
        success = False
        final_fmt = int(self.quality)
        sample_hits = 0
        last_error = None

        for attempt_fmt in qualities_to_try:
            if abort_event.is_set():
                return False

            if attempt_fmt != int(self.quality):
                safe_print(
                    f"{YELLOW}[!] [Track {track_no}] Automatic downgrade: "
                    f"Attempting to save in {TIER_NAMES[attempt_fmt]}...{OFF}"
                )

            def get_fresh_url(fmt=attempt_fmt, force_segments=False):
                return self.client.get_track_url(track_metadata["id"], fmt_id=fmt, force_segments=force_segments)

            try:
                fresh_track_dict = get_fresh_url(force_segments=False)

                # Skip to lower tier if current quality returns a 30s sample
                if fresh_track_dict.get("sample", False):
                    sample_hits += 1
                    continue

                try:
                    delivered_fmt = int(fresh_track_dict.get("format_id") or attempt_fmt)
                except (TypeError, ValueError):
                    delivered_fmt = attempt_fmt
                delivered_is_mp3 = (delivered_fmt == 5)

                if "url" in fresh_track_dict:
                    try:
                        tqdm_download(fresh_track_dict["url"], filename, desc, is_parallel=is_parallel)
                        if abort_event.is_set():
                            return False
                        if not is_valid_audio_file(filename, is_mp3=delivered_is_mp3):
                            if os.path.exists(filename):
                                os.remove(filename)
                            raise ValueError("Downloaded audio file failed integrity check (empty or invalid header)")
                        success = True
                        final_fmt = attempt_fmt
                        break
                    except Exception as e:
                        if abort_event.is_set():
                            return False
                        safe_print(
                            f"{YELLOW}[!] [Track {track_no}] Download error or Akamai block detected ({e}). "
                            f"Activating fallback segmented download...{OFF}"
                        )
                        fresh_track_dict = get_fresh_url(force_segments=True)

                if "url_template" in fresh_track_dict:
                    tqdm_download_segments(fresh_track_dict, filename, desc, is_parallel=is_parallel)
                    if abort_event.is_set():
                        return False
                    if not is_valid_audio_file(filename, is_mp3=False):
                        if os.path.exists(filename):
                            os.remove(filename)
                        raise ValueError("Remuxed audio file failed integrity check (empty or invalid header)")
                    success = True
                    final_fmt = attempt_fmt
                    break
                elif not success:
                    raise Exception("No valid format returned by the server.")

            except Exception as e:
                last_error = str(e)
                if os.path.exists(filename):
                    try:
                        os.remove(filename)
                    except OSError:
                        pass

        if not success and not abort_event.is_set():
            safe_print(f"\n{RED}[!] TRACK {track_no} DEFINITIVELY DISCARDED AFTER ALL DOWNGRADES.{OFF}")
            if sample_hits == len(qualities_to_try):
                safe_print(
                    f"{YELLOW}[!] Reason: Qobuz returned only 30s sample streams across all tiers "
                    f"(active paid subscription required, or track restricted in your region).{OFF}"
                )
            elif sample_hits > 0:
                reason = f"Qobuz returned 30s sample streams on {sample_hits}/{len(qualities_to_try)} tiers"
                if last_error:
                    reason += f" | Last error: {last_error}"
                safe_print(f"{YELLOW}[!] Reason: {reason}.{OFF}")
            elif last_error:
                safe_print(f"{YELLOW}[!] Last error: {last_error}{OFF}")
            safe_print(f"{YELLOW}[!] Skipping to the next track...{OFF}\n")
            return False
            
        if abort_event.is_set():
            if os.path.exists(filename):
                try:
                    os.remove(filename)
                except OSError:
                    pass
            return False

        # Use the format the server actually delivered (e.g. MP3 after falling back from
        # lossless), and give the file the matching extension instead of the requested one
        try:
            final_fmt = int(fresh_track_dict.get("format_id") or final_fmt)
        except (TypeError, ValueError):
            pass
        is_mp3 = True if final_fmt == 5 else False
        extension = ".mp3" if is_mp3 else ".flac"
        final_file = os.path.splitext(final_file)[0] + extension

        tag_function = metadata.tag_mp3 if is_mp3 else metadata.tag_flac
        try:
            tag_function(
                filename, root_dir, final_file, track_metadata,
                album_or_track_metadata, is_track, self.embed_art, settings=self.settings,
                custom_tags=custom_tags
            )
        except Exception as e:
            safe_print(f"{RED}[!] Error tagging: {e}{OFF}")
            if os.path.exists(filename):
                try:
                    os.remove(filename)
                except OSError:
                    pass
            if os.path.exists(final_file) and not is_valid_audio_file(final_file, is_mp3=is_mp3):
                try:
                    os.remove(final_file)
                except OSError:
                    pass
            return False

        if getattr(self, 'fetch_lyrics', False) and hasattr(self, 'lyrics_engine') and not abort_event.is_set():
            album_artist = _safe_get(track_metadata, "album", "artist", "name")
            performer_name = _safe_get(track_metadata, "performer", "name") or _safe_get(track_metadata, "artist", "name", default="Unknown")
            search_artist = performer_name if album_artist in [None, "Various Artists"] else album_artist

            album_dict = track_metadata.get("album", {})
            search_album = _get_title(album_dict) if album_dict else ""
            
            self.lyrics_engine.fetch_and_inject(
                file_path=final_file, 
                artist=search_artist, 
                track=track_title, 
                album=search_album,
                track_id=track_metadata.get("id"),
                qobuz_client=self.client,
                save_lrc=not self.no_lrc_files,
                embed_lyrics=getattr(self.settings, 'embed_lyrics', True),
                is_parallel=is_parallel,
                print_func=safe_print,
                synced_only=self.synced_lyrics_only,
                lyrics_sources=getattr(self.settings, 'lyrics_sources', None)
            )

        if not is_valid_audio_file(final_file, is_mp3=is_mp3):
            safe_print(
                f"{RED}[!] Integrity check failed: {os.path.basename(final_file)} "
                f"is empty or corrupted. Removing file.{OFF}"
            )
            for leftover in (final_file, filename):
                if os.path.exists(leftover):
                    try:
                        os.remove(leftover)
                    except OSError:
                        pass
            return False

        delay_time = getattr(self.settings, 'delay', 0)
            
        mean = getattr(self.settings, 'random_delay', 0)
        if mean > 0:
            delay_time = min(random.expovariate(1 / mean), 3 * mean)

        if delay_time > 0 and not abort_event.is_set():
            safe_print(f"{YELLOW}[*] Sleeping for {delay_time:.1f} seconds to prevent rate limiting...{OFF}")
            time.sleep(delay_time)
            
        return True

    @staticmethod
    def _get_filename_attr(track_artist, track_metadata: dict, album_metadata: dict): 
        """Builds a dictionary of attributes to format the final filename."""    
        def _flatten_artists(artist_data):
            if isinstance(artist_data, list): return ", ".join(artist_data)
            return str(artist_data) if artist_data else ""
           
        album_artist_raw = get_album_artist(album_metadata)
        album_artist_str = _flatten_artists(album_artist_raw) if album_artist_raw else track_artist

        # Disc number comes from the track's "media_number" (see metadata.tag_*); pad it
        # so {disc_number} renders as "01" in multiple_disc_track_format
        try:
            media_number = int(track_metadata.get("media_number", 1) or 1)
        except (ValueError, TypeError):
            media_number = 1
        disc_number = f"{media_number:02}"

        album_tracks = album_metadata.get("tracks") or {}
        track_items = album_tracks.get("items", []) if isinstance(album_tracks, dict) else []
        if track_items:
            track_count = str(sum(1 for t in track_items if t.get("media_number", 1) == media_number))
        elif isinstance(album_tracks, dict) and album_tracks.get("total"):
            track_count = str(album_tracks["total"])
        else:
            track_count = str(track_metadata.get("track_number", 0))

        return {
            "artist": track_artist,
            "albumartist": album_artist_str,
            "tracktitle": _get_title(track_metadata),
            "album_title":  _get_title(album_metadata),
            "album_title_base": album_metadata.get("title"),
            "album_artist": album_artist_str,
            "album_genre": album_metadata.get("genre", {}).get("name", ""),
            "primary_genre": re.split(r'[;/]', album_metadata.get("genre", {}).get("name", "") or "")[0].strip(),
            "track_id": track_metadata.get("id"),
            "track_artist": track_artist,
            "track_composer": _safe_get(track_metadata,"composer", "name"),
            "track_number": f'{track_metadata.get("track_number", 0):02}',
            "disc_number": disc_number,
            "disc_count": str(album_metadata.get("media_count", 1)),
            "track_count": track_count,
            "isrc": track_metadata.get("isrc"),
            "bit_depth": track_metadata.get("maximum_bit_depth"),
            "sampling_rate": track_metadata.get("maximum_sampling_rate"),
            "track_title": _get_title(track_metadata),
            "track_title_base": track_metadata.get("title"),
            "version": track_metadata.get("version"),
            "album_version": album_metadata.get("version", ""),
            "version_tag": f" - {album_metadata.get('version')}" if album_metadata.get("version") else "",
            "year": track_metadata.get("release_date_original", "").split("-")[0],
            "release_date": track_metadata.get("release_date_original"),
            "ExplicitFlag": "[E]" if track_metadata.get("parental_warning") else "",
            "explicit": "[E]" if track_metadata.get("parental_warning") else "",
        }

    @staticmethod
    def _get_track_attr(meta, track_title, bit_depth, sampling_rate, file_format):
        """Builds directory attributes when downloading a single track."""
        album_meta = meta.get("album", {})
        def _flatten_artists(artist_data):
            if isinstance(artist_data, list): return ", ".join(artist_data)
            return str(artist_data) if artist_data else ""
            
        album_artist_raw = get_album_artist(album_meta)
        album_artist_str = _flatten_artists(album_artist_raw) if album_artist_raw else _safe_get(meta, "performer", "name")

        # Disc info lives on the track ("media_number") and its nested album
        # ("media_count"/"track_count"), not on the track object itself
        try:
            media_number = int(meta.get("media_number", 1) or 1)
        except (ValueError, TypeError):
            media_number = 1

        return {
            "album": _get_title(album_meta),
            "artist": album_artist_str,
            "tracktitle": track_title,
            "track_title": track_title,
            "track_title_base": meta.get("title", ""),
            "album_id": meta.get("id", ""),
            "album_url": meta.get("url", ""),
            "album_title": _get_title(album_meta),
            "album_title_base": album_meta.get("title", ""),
            "album_artist": album_artist_str,
            "albumartist": album_artist_str,
            "album_genre": meta.get("genre", {}).get("name", ""),
            "album_composer": meta.get("composer", {}).get("name", ""),
            "label": re.sub(r'\s*[\;\/]\s*|\s+\-\s+',' ／ ', ' '.join(meta.get("label",{}).get("name", "").split())).strip(),
            "copyright": meta.get("copyright", ""),
            "upc": meta.get("upc", ""),
            "barcode": meta.get("upc", ""),
            "release_date": meta.get("release_date_original", ""),
            "year": meta.get("release_date_original", "").split("-")[0],
            "media_type": meta.get("product_type", "").capitalize(),
            "format": file_format,
            "bit_depth": bit_depth,
            "sampling_rate": sampling_rate,
            "quality_tag": "MP3" if str(file_format).upper() == "MP3" else (f"{file_format} {bit_depth}" if bit_depth else file_format),
            "album_version": meta.get("version", ""),
            "version_tag": f" - {meta.get('version')}" if meta.get("version") else "",
            "disc_number": f"{media_number:02}",
            "disc_count": str(album_meta.get("media_count") or 1),
            "track_count": str(album_meta.get("track_count") or ""),
            "ExplicitFlag": "[E]" if album_meta.get("parental_warning") else "",
            "explicit": "[E]" if album_meta.get("parental_warning") else "",
            "release_type": format_release_type(album_meta.get("release_type")),
        }

    @staticmethod
    def _get_album_attr(meta, album_title, file_format, bit_depth, sampling_rate):
        """Builds directory attributes when downloading an entire album/release."""
        def _flatten_artists(artist_data):
            if isinstance(artist_data, list): return ", ".join(artist_data)
            return str(artist_data) if artist_data else ""
            
        album_artist_raw = get_album_artist(meta)
        album_artist_str = _flatten_artists(album_artist_raw)

        return {
            "artist": meta.get("artist", {}).get("name", ""),
            "album": album_title,
            "album_id": meta.get("id", ""),
            "album_url": meta.get("url", ""),
            "album_title": album_title,
            "album_title_base": meta.get("title", ""),
            "album_artist": album_artist_str,
            "albumartist": album_artist_str,
            "album_genre": meta.get("genre", {}).get("name", ""),
            "album_composer": meta.get("composer", {}).get("name", ""),
            "label": re.sub(r'\s*[\;\/]\s*|\s+\-\s+',' ∕ ', ' '.join(meta.get("label",{}).get("name", "").split())).strip(),
            "copyright": meta.get("copyright", ""),
            "upc": meta.get("upc", ""),
            "barcode": meta.get("upc", ""),
            "release_date": meta.get("release_date_original", ""),
            "year": meta.get("release_date_original", "").split("-")[0],
            "media_type": meta.get("product_type", "").capitalize(),
            "format": file_format,
            "bit_depth": bit_depth,
            "sampling_rate": sampling_rate,
            "quality_tag": "MP3" if str(file_format).upper() == "MP3" else (f"{file_format} {bit_depth}" if bit_depth else file_format),
            "album_version": meta.get("version", ""),
            "version_tag": f" - {meta.get('version')}" if meta.get("version") else "",
            "disc_count": meta.get("media_count", 1),
            "track_count": meta.get("track_count", 1),
            "ExplicitFlag": "[E]" if meta.get("parental_warning") else "",
            "explicit": "[E]" if meta.get("parental_warning") else "",
            "release_type": format_release_type(meta.get("release_type")),
        }

    def _get_format(self, item_dict, is_track_id=False, track_url_dict=None):
        """Checks stream restrictions and determines the actual obtainable audio format."""
        if not is_track_id:
            tracks = item_dict.get("tracks", {}).get("items") or []
            if not tracks:
                from qobuz_dl.exceptions import NonStreamable
                raise NonStreamable("This release has no tracks available (possibly region-locked or removed)")

            # Probe the highest-resolution streamable track so mixed-quality releases
            # (e.g., Deluxe Editions) are not misreported based solely on track 1.
            track_dict = max(
                tracks,
                key=lambda t: (
                    bool(t.get("streamable", True)),
                    t.get("maximum_bit_depth") or 0,
                    t.get("maximum_sampling_rate") or 0,
                ),
            )
        else:
            track_dict = item_dict
        
        # INIZIALIZZAZIONE MANCANTE: Di default la qualità è rispettata!
        quality_met = True
        
        try:
                     
            # FIX PRINCIPALE: Inizializziamo sempre una variabile interna
            new_track_dict = (
                self.client.get_track_url(track_dict["id"], fmt_id=self.quality)
                if not track_url_dict
                else track_url_dict
            )
            
            # Se la chiamata API non ha restituito un dizionario valido (es. None), forziamo l'eccezione
            if not new_track_dict:
                 raise KeyError("No URL dict returned by API")

            restrictions = new_track_dict.get("restrictions")
            if isinstance(restrictions, list):
                if any(restriction.get("code") == QL_DOWNGRADE for restriction in restrictions):
                    quality_met = False

            actual_format = "MP3" if int(self.quality) == 5 else "FLAC"

            return (actual_format, quality_met, new_track_dict["bit_depth"], new_track_dict["sampling_rate"])
            
        except (KeyError, requests.exceptions.HTTPError, Exception):
            # In caso di errore (geoblocco, traccia non disponibile, ecc.), restituiamo i valori None
            # in modo che il downloader "salti" la traccia senza mandare in crash l'intero loop.
            return ("Unknown", quality_met, None, None)

    def _determine_formats(self, album_meta, album_attr, tracks_meta, track_attr, is_track, file_format, settings: QobuzDLSettings):
        """Safely evaluates the user's config formats and falls back if tags are missing."""
        format_combinations = [
            (self._original_folder_format, self._original_track_format, self._original_multiple_disc_track_format),
            (settings.fallback_folder_format, self._original_track_format, self._original_multiple_disc_track_format),
            (settings.fallback_folder_format, DEFAULT_TRACK, DEFAULT_MULTIPLE_DISC_TRACK),
            (DEFAULT_FOLDER, DEFAULT_TRACK, DEFAULT_MULTIPLE_DISC_TRACK)
        ]

        media_count = album_meta.get("media_count", 1)
        is_multiple = True if media_count > 1 else False
        extension = ".flac" if file_format.lower() == "flac" else ".mp3"
        
        # Retrieve legacy charmap and smart truncation flags to safely format directories
        legacy_flag = getattr(settings, 'legacy_charmap', False) if settings else False
        disable_trunc_flag = getattr(settings, 'disable_smart_truncation', False) if settings else False

        for folder_fmt, track_fmt, multi_disc_fmt in format_combinations:
            folder_fmt, track_fmt = _clean_format_str(folder_fmt, track_fmt, file_format)
            valid_combination = True
            
            try:
                if is_track:
                    root_dir = process_folder_format_with_subdirs(folder_fmt, track_attr, legacy_charmap=legacy_flag, disable_truncation=disable_trunc_flag)
                else:
                    root_dir = process_folder_format_with_subdirs(folder_fmt, album_attr, legacy_charmap=legacy_flag, disable_truncation=disable_trunc_flag)

                for track_metadata in tracks_meta:
                    track_artist = _safe_get(track_metadata, "performer", "name")
                    filename_attr = self._get_filename_attr(track_artist, track_metadata, album_meta)

                    curr_root_dir = root_dir
                    if is_multiple and self.settings.multiple_disc_one_dir:
                        track_path = sanitize_filename(clean_filename(multi_disc_fmt.format(**filename_attr), legacy_charmap=legacy_flag), replacement_text="_")
                    else:
                        if is_multiple and not self.settings.multiple_disc_one_dir:
                            disc_dir = f"{self.settings.multiple_disc_prefix} {track_metadata['media_number']:02}"
                            curr_root_dir = os.path.join(root_dir, disc_dir)
                        
                        track_path = sanitize_filename(clean_filename(track_fmt.format(**filename_attr), legacy_charmap=legacy_flag), replacement_text="_")

                    # --- FIX: REMOVED OBSOLETE LENGTH CHECK ---
                    # We no longer invalidate the user's custom format if the path is too long.
                    # String truncation is now safely handled downstream in _download_and_tag.

            except (KeyError, ValueError):
                # Fallback to the next format ONLY if there is a missing tag/variable in the metadata
                valid_combination = False
                continue

            if valid_combination:
                self.folder_format = folder_fmt
                self.track_format = track_fmt
                if self.settings:
                    self.settings.multiple_disc_track_format = multi_disc_fmt
                return

        self.folder_format = DEFAULT_FOLDER
        self.track_format = DEFAULT_TRACK

    def _generate_tracklist(self, meta, dirn, album_title, file_format, bit_depth, sampling_rate):
        """
        Generates the Enhanced Digital Booklet (Tracklist.txt) with full credits and reviews.
        """
        import re
        import textwrap
        
        if self.no_credits or abort_event.is_set():
            return

        safe_title = sanitize_filename(album_title)
        tracklist_path = os.path.join(dirn, _fit_name(dirn, safe_title, " - Tracklist.txt"))
        
        if os.path.isfile(tracklist_path):
            return
            
        safe_print(f"{CYAN}[+] Generating Digital Booklet...{OFF}")
        
        artist_name = _safe_get(meta, "artist", "name", default="Unknown Artist")
        composer = _safe_get(meta, "composer", "name", default="N/A")
        label = _safe_get(meta, "label", "name", default="Independent")
        raw_genre = _safe_get(meta, "genre", "name", default="Unknown Genre")
        genre = metadata.LOCAL_GENRE_MAP.get(raw_genre, raw_genre) if raw_genre != "Unknown Genre" else raw_genre
        release_date = meta.get("release_date_original", "Unknown Date")
        
        try:
            with open(tracklist_path, "w", encoding="utf-8") as f:
                explicit_tag = " [E]" if meta.get("parental_warning") else ""
                
                f.write("=" * 70 + "\n")
                
                f.write(f"ALBUM      : {album_title}{explicit_tag}\n")
                
                if composer != "N/A": f.write(f"COMPOSER   : {composer}\n")
                f.write(f"MAIN ART.  : {artist_name}\n")
                f.write(f"LABEL      : {label}\n")
                f.write(f"GENRE      : {genre}\n")
                f.write(f"RELEASE    : {release_date}\n")
                f.write(f"QUALITY    : {file_format} ({bit_depth}-Bit / {sampling_rate} kHz)\n")
                f.write("=" * 70 + "\n\n")
                
                tracks = meta.get("tracks", {}).get("items", [])
                total_discs = max((track.get("media_number", 1) for track in tracks), default=1)
                current_disc = None 
                
                for track in tracks:
                    disc_num = track.get("media_number", 1)
                    if total_discs > 1 and disc_num != current_disc:
                        if current_disc is not None: f.write("\n")
                        f.write(f"--- DISC {disc_num} ---\n\n")
                        current_disc = disc_num

                    t_num = str(track.get("track_number", 0)).zfill(2)
                    t_title_base = track.get("title", "Unknown Title")
                    explicit_flag = " [E]" if track.get("parental_warning") else ""
                    t_title = f"{t_title_base}{explicit_flag}"
                    
                    duration = int(track.get("duration", 0))
                    mins, secs = divmod(duration, 60)
                    dur_str = f"[{mins:02}:{secs:02}]"
                    
                    f.write(f"{f'{t_num}. {t_title}':<60} {dur_str}\n")
                    
                    performers_raw = track.get("performers", "")
                    if performers_raw:
                        for line in re.split(r'\r?\n|\s+-\s+', str(performers_raw)):
                            if line.strip(): f.write(f"    * {line.strip()}\n")
                    else:
                        t_artist = _safe_get(track, "performer", "name", default=artist_name)
                        f.write(f"    {t_artist}\n")
                    f.write("\n")
                
                description = meta.get("description")
                if description:
                    f.write("\n" + "=" * 70 + "\nALBUM REVIEW / NOTES\n" + "=" * 70 + "\n\n")
                    clean_desc = re.sub(r'<[^<]+>', '', re.sub(r'<br\s*/?>', '\n', str(description)))
                    for p in clean_desc.split('\n'):
                        if p.strip():
                            f.write(textwrap.fill(p.strip(), width=70) + "\n\n")

            safe_print(f"{GREEN}  L Completed: Digital Booklet.txt (Credits & Review){OFF}")
        except Exception as e:
            safe_print(f"{RED}[!] Error creating booklet: {e}{OFF}")

    def _append_lyrics_to_booklet(self, dirn, album_title):
        """Reads downloaded .lrc files, strips timecodes, and appends the raw text to the booklet."""
        import re
        if abort_event.is_set(): return

        safe_title = sanitize_filename(album_title)
        tracklist_path = os.path.join(dirn, _fit_name(dirn, safe_title, " - Tracklist.txt"))
        if not os.path.isfile(tracklist_path): return
            
        audio_files = []
        for root, _, files in os.walk(dirn):
            for f in files:
                if f.lower().endswith(('.flac', '.mp3')):
                    audio_files.append(os.path.join(root, f))
                    
        audio_files.sort()
        lyrics_to_append = []
        
        for audio_path in audio_files:
            base_path = os.path.splitext(audio_path)[0]
            lrc_path, txt_path = f"{base_path}.lrc", f"{base_path}.txt" 
            base_name = os.path.basename(base_path)
            lyrics_text = ""
            
            if os.path.exists(lrc_path):
                with open(lrc_path, "r", encoding="utf-8") as f:
                    raw_lyrics = f.read()
                clean_lyrics = re.sub(r'\[[a-zA-Z]+:.*?\]\n?|\[\d{2,}:\d{2}\.\d{2,3}\]', '', raw_lyrics)
                clean_lines = [line.strip() for line in clean_lyrics.splitlines() if line.strip() or (lyrics_text and lyrics_text[-1] != "")]
                lyrics_text = "\n".join(clean_lines).strip()
            elif os.path.exists(txt_path) and "Tracklist" not in txt_path:
                with open(txt_path, "r", encoding="utf-8") as f:
                    lyrics_text = f.read().strip()
                    
            if lyrics_text:
                lyrics_to_append.append(f"--- {base_name} ---\n\n{lyrics_text}\n\n")
                
        if lyrics_to_append:
            try:
                with open(tracklist_path, "a", encoding="utf-8") as f:
                    f.write("\n" + "=" * 70 + "\nALBUM LYRICS\n" + "=" * 70 + "\n\n")
                    f.writelines(lyrics_to_append)
                safe_print(f"{CYAN}[+] Lyrics cleanly formatted and appended to Digital Booklet.{OFF}")
            except Exception as e:
                logger.error(f"{RED}[!] Error appending lyrics to booklet: {e}{OFF}")

def _get_description(item: dict, track_title, multiple=None):
    """Formats a logging string containing track info and bit depth."""
    downloading_title = f"{track_title} [{item.get('bit_depth', '')}/{item.get('sampling_rate', '')}]"
    if multiple:
        downloading_title = f"[CD {multiple}] {downloading_title}"
    return downloading_title

def tqdm_download(url_or_callable, fname, track_name, is_parallel=False):
    """
    Standard HTTP downloader wrapped in a tqdm progress bar with retry logic.

    Args:
        url_or_callable (str|callable): Direct URL or a lambda to fetch it.
        fname (str): Target file name.
        track_name (str): Track display name for the UI logger.
        is_parallel (bool, optional): Disables progress bars for clean multithreaded logging.
    """
    if abort_event.is_set(): return
    G, Y, C, O = "\033[92m", "\033[93m", "\033[96m", "\033[0m"

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept": "audio/webm,audio/ogg,audio/wav,audio/*;q=0.9,*/*;q=0.5",
        "Connection": "keep-alive"
    }

    if not is_parallel:
        safe_print(f"{C}[+] In progress: {track_name}{O}")
        tqdm_desc = f" {G}Downloading{O}"
        b_format = "{desc}: {percentage:3.0f}%|{bar}| {n_fmt}/{total_fmt} [{elapsed}<{remaining}]"
    else:
        tqdm_desc = ""
        b_format = ""

    downloaded_size = 0
    total_size = 0
    max_retries = 5
    backoff_delays = [2, 4, 8, 16, 32] 

    for attempt in range(max_retries):
        if abort_event.is_set(): return
        try:
            url = url_or_callable() if callable(url_or_callable) else url_or_callable

            if downloaded_size > 0:
                headers['Range'] = f'bytes={downloaded_size}-'
                mode = 'ab'
            else:
                headers['Range'] = 'bytes=0-'
                mode = 'wb'
            
            with requests.Session() as s:
                r = s.get(url, allow_redirects=True, stream=True, headers=headers, timeout=(10, 60))
                
                if r.status_code == 416:
                    if downloaded_size > 0 and os.path.isfile(fname) and os.path.getsize(fname) > 0:
                        return
                    raise Exception("HTTP 416: Range not satisfiable on empty download")
                if r.status_code not in [200, 206]:
                    raise Exception(f"Status Server: {r.status_code}")

                if downloaded_size > 0 and r.status_code == 200:
                    # The server ignored the Range header and sent the whole file again:
                    # start over instead of appending it to the part already saved
                    downloaded_size = 0
                    total_size = 0
                    mode = 'wb'

                if total_size == 0:
                    total_size = downloaded_size + int(r.headers.get('content-length', 0))

                if is_parallel and downloaded_size == 0 and attempt == 0:
                    size_mb = total_size / (1024 * 1024)
                    safe_print(f"{C}[+] In progress: {track_name} [{size_mb:.1f} MB]{O}")

                with open(fname, mode) as file, tqdm(
                    total=total_size, unit="iB", unit_scale=True, unit_divisor=1024,
                    desc=tqdm_desc, initial=downloaded_size, bar_format=b_format, leave=False, disable=is_parallel
                ) as bar:
                    for data in r.iter_content(chunk_size=65536):
                        if abort_event.is_set(): return
                        if data:
                            size = file.write(data)
                            downloaded_size += size
                            if not is_parallel:
                                bar.update(size)
            
            if downloaded_size == 0:
                if os.path.exists(fname):
                    os.remove(fname)
                raise Exception("Server returned 0 bytes")
            if downloaded_size > total_size > 0:
                if os.path.exists(fname):
                    os.remove(fname)
                raise Exception(f"Downloaded {downloaded_size} bytes, but the server announced {total_size}")
            if total_size == 0 or downloaded_size >= total_size:
                safe_print(f"{G}  L Completed: {track_name}{O}")
                return 

        except Exception as e:
            if "404" in str(e):
                if os.path.exists(fname): os.remove(fname)
                raise Exception("HTTP 404: File not found on server.")
                        
            if attempt < max_retries - 1:
                wait = backoff_delays[attempt]
                safe_print(f"\n{Y}[!] Server block. Retrying in {wait}s ({attempt+1}/{max_retries}) | Error details: {e}{O}")
                time.sleep(wait)
            else:
                if os.path.exists(fname): os.remove(fname)
                raise Exception(f"Definitive timeout after {max_retries} attempts. Last error: {e}")

    if (downloaded_size == 0 or downloaded_size < total_size) and not abort_event.is_set():
        if os.path.exists(fname):
            os.remove(fname)
        raise Exception("Incomplete or empty download")

def _get_title(item_dict):
    """Safely extracts and formats the track/album title."""
    item_title = item_dict.get("title")
    version = item_dict.get("version")
    if version:
        item_title = f"{item_title} ({version})" if version.lower() not in item_title.lower() else item_title
    return item_title


def _get_extra(item, dirn, extra="cover.jpg", art_size=None, og_quality=False):
    """Downloads supplementary files (e.g., Cover Arts)."""
    if abort_event.is_set(): return
    extra_file = os.path.join(dirn, extra)
    if os.path.isfile(extra_file):
        logger.info(f"{OFF}{extra} was already downloaded")
        return
        
    if og_quality: art_size = "org"
    if art_size in ["50", "100", "150", "300", "600", "max", "org"]:
        item = item.replace("_600.", f"_{art_size}.")
        
    try:
        tqdm_download(item, extra_file, extra, is_parallel=False)
    except Exception as e:
        safe_print(f"  {YELLOW}[!] Skipping cover art '{extra}': URL unreachable ({e}){OFF}")

def _clean_format_str(folder: str, track: str, file_format: str) -> Tuple[str, str]:
    """Strips file extensions from format templates to prevent double-extensions."""
    final = []
    for i, fs in enumerate((folder, track)):
        if fs.endswith(".mp3"): fs = fs[:-4]
        elif fs.endswith(".flac"): fs = fs[:-5]
        fs = fs.strip()
           
        final.append(fs)
    return tuple(final)

def _safe_get(d: dict, *keys, default=None):
    """Safely traverses nested dictionaries."""
    curr = d
    res = default
    for key in keys:
        res = curr.get(key, default)
        if res == default or not hasattr(res, "__getitem__"):
            return res
        else:
            curr = res
    return res

def tqdm_download_segments(track_url_dict, fname, track_name, is_parallel=False):
    """
    Downloads segmented tracks via the Web Player endpoint (WAF bypass).
    
    Uses multithreading to rapidly fetch stream chunks, decrypts them via AES-CTR 
    using the Qobuz Session Key, and finally remuxes the segments into a gapless 
    audio file using FFmpeg.

    Args:
        track_url_dict (dict): API payload containing 'url_template', 'n_segments', and 'raw_key'.
        fname (str): Final target file path.
        track_name (str): Track display name for the UI.
        is_parallel (bool, optional): Disables progress bars for clean multithreaded logging.
    """
    if abort_event.is_set(): return
    G, C, O = "\033[92m", "\033[96m", "\033[0m" 
    
    tmp_fname = fname + ".mp4"
    n_segments = track_url_dict["n_segments"]
    url_template = track_url_dict["url_template"]
    raw_key = track_url_dict["raw_key"]

    def get_seg_size(seg_num):
        if abort_event.is_set(): return 0
        url = url_template.replace("$SEGMENT$", str(seg_num))
        try:
            r = requests.head(url, timeout=5)
            return int(r.headers.get("content-length", 0))
        except: return 0

    total_size = 0
    with ThreadPoolExecutor(max_workers=8) as ex:
        futures_size = [ex.submit(get_seg_size, i) for i in range(n_segments + 1)]
        for f in futures_size:
            while not f.done():
                if abort_event.is_set(): return
                time.sleep(0.1)
            total_size += f.result()

    if is_parallel:
        size_mb = total_size / (1024 * 1024)
        safe_print(f"{C}[+] In progress: {track_name} [{size_mb:.1f} MB]{O}")
        tqdm_desc, b_format = "", ""
    else:
        safe_print(f"{C}[+] In progress: {track_name}{O}")
        tqdm_desc = f" {G}Segmented Download{O}"
        b_format = "{desc}: {percentage:3.0f}%|{bar}| {n_fmt}/{total_fmt} [{elapsed}<{remaining}]"

    def fetch_segment_fluid(seg_num):
        if abort_event.is_set(): return bytearray()
        url = url_template.replace("$SEGMENT$", str(seg_num))
        r = requests.get(url, stream=True, timeout=15)
        r.raise_for_status()
        seg_data = bytearray()
        
        for chunk in r.iter_content(chunk_size=65536):
            if abort_event.is_set(): return bytearray()
            seg_data.extend(chunk)
            if not is_parallel:
                bar.update(len(chunk)) 
        return seg_data

    try:
        with open(tmp_fname, "wb") as file, tqdm(
            total=total_size, unit="iB", unit_scale=True, unit_divisor=1024,
            desc=tqdm_desc, bar_format=b_format, leave=False, disable=is_parallel
        ) as bar:

            segment_uuid = None
            for i in range(2):
                seg_data = fetch_segment_fluid(i)
                if abort_event.is_set(): return
                if i == 1:
                    segment_uuid = _get_qobuz_segment_uuid(seg_data)
                    if segment_uuid is None:
                        raise ConnectionError(f"Cannot find segment UUID for {fname}")

                file.write(_decrypt_qobuz_segment(seg_data, raw_key, segment_uuid))

            if n_segments >= 2:
                with ThreadPoolExecutor(max_workers=8) as executor:
                    futures_seg = [executor.submit(fetch_segment_fluid, i) for i in range(2, n_segments + 1)]
                    for f in futures_seg:
                        while not f.done():
                            if abort_event.is_set(): return
                            time.sleep(0.2)
                        seg_data = f.result()
                        if not abort_event.is_set():
                            file.write(_decrypt_qobuz_segment(seg_data, raw_key, segment_uuid))

        if abort_event.is_set(): return
        if not is_parallel:
            safe_print(f" {G}  > Assembling the final FLAC file...{O}")
            
        remux = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", tmp_fname, "-c:a", "copy", "-f", "flac", fname],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        if remux.returncode != 0 or not os.path.isfile(fname) or os.path.getsize(fname) == 0:
            if os.path.isfile(fname):
                try:
                    os.remove(fname)
                except OSError:
                    pass
            raise ConnectionError(
                f"FFmpeg remux failed or produced an empty file for {fname}: {remux.stderr.strip()}"
            )
        
        safe_print(f"{G}  L Completed: {track_name}{O}")

    finally:
        if os.path.isfile(tmp_fname):
            try: os.remove(tmp_fname)
            except OSError: pass


def _get_qobuz_segment_uuid(segment_data):
    """Parses segment metadata to extract the UUID required for decryption."""
    pos = 0
    while pos + 24 <= len(segment_data):
        size = int.from_bytes(segment_data[pos : pos + 4], "big")
        if size <= 0 or pos + size > len(segment_data): break

        if bytes(segment_data[pos + 4 : pos + 8]) == b"uuid":
            return bytes(segment_data[pos + 8 : pos + 24])
        pos += size
    return None


def _decrypt_qobuz_segment(segment_data, raw_key, segment_uuid):
    """
    Performs AES-CTR decryption on a single downloaded file chunk.

    Args:
        segment_data (bytearray): The raw, encrypted downloaded chunk.
        raw_key (bytes): The AES unwrapped track key.
        segment_uuid (bytes): The chunk-specific UUID initialized for AES Counter (CTR).

    Returns:
        bytes: The fully decrypted audio chunk.
    """
    if segment_uuid is None: return bytes(segment_data)

    buf = bytearray(segment_data)
    pos = 0
    while pos + 8 <= len(buf):
        size = int.from_bytes(buf[pos : pos + 4], "big")
        if size <= 0 or pos + size > len(buf): break

        if bytes(buf[pos + 4 : pos + 8]) == b"uuid" and bytes(buf[pos + 8 : pos + 24]) == segment_uuid:
            pointer = pos + 28
            data_end = pos + int.from_bytes(buf[pointer : pointer + 4], "big")
            pointer += 4
            counter_len = buf[pointer]
            pointer += 1
            frame_count = int.from_bytes(buf[pointer : pointer + 3], "big")
            pointer += 3

            for _ in range(frame_count):
                frame_len = int.from_bytes(buf[pointer : pointer + 4], "big")
                pointer += 6
                flags = int.from_bytes(buf[pointer : pointer + 2], "big")
                pointer += 2
                frame_start, data_end = data_end, data_end + frame_len

                if flags:
                    counter = bytes(buf[pointer : pointer + counter_len]) + (b"\x00" * (16 - counter_len))
                    decryptor = Cipher(algorithms.AES(raw_key), modes.CTR(counter)).decryptor()
                    buf[frame_start:data_end] = decryptor.update(bytes(buf[frame_start:data_end])) + decryptor.finalize()
                pointer += counter_len
        pos += size
    return bytes(buf)

def _download_goodies(album_meta, dirn):
    """Downloads official digital PDF booklets provided by the Qobuz API."""
    if abort_event.is_set(): return
    try:
        for goody in album_meta.get("goodies", []):
            if abort_event.is_set(): break
            if not goody.get("url"): continue
            goody_name = sanitize_filename(clean_filename(f'{album_meta.get("title")} ({goody.get("id")}).pdf'))
            _get_extra(goody.get("url"), dirn, extra=goody_name)
    except Exception as e:
        logger.error(f"{RED}Error downloading goodies: {e}", exc_info=True)


def _clean_embed_art(dirn, settings=None):
    """Cleans up the temporary embed_cover.jpg file after tagging is complete."""
    embed_file = os.path.join(dirn, EMB_COVER_NAME)
    if os.path.exists(embed_file):
        try:
            time.sleep(0.5) 
            os.remove(embed_file)
        except OSError:
            pass