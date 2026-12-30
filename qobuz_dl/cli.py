import sys
import difflib
import string
import configparser
import logging
import glob
import os
import getpass
import hashlib
import signal
from urllib.parse import urlparse
import keyring
import requests

from qobuz_dl.bundle import Bundle
from qobuz_dl.color import GREEN, RED, YELLOW, OFF, CYAN
from qobuz_dl.commands import qobuz_dl_args
from qobuz_dl.core import QobuzDL
from qobuz_dl.downloader import DEFAULT_FOLDER, DEFAULT_TRACK
from qobuz_dl.constants import DEFAULT_VARIOUS_ARTISTS_ALIASES
from qobuz_dl.settings import QobuzDLSettings
from qobuz_dl.utils import read_config_file

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

logging.basicConfig(
    level=logging.INFO,
    format="%(message)s",
    stream=sys.stdout,
)

CONFIG_DIR = os.environ.get("CONFIG_DIR")
if not CONFIG_DIR:
    if os.name == "nt":
        CONFIG_DIR = os.environ.get("APPDATA")
    else:
        CONFIG_DIR = os.path.join(os.environ["HOME"], ".config")

CONFIG_PATH = os.path.join(CONFIG_DIR, "qobuz-dl")
CONFIG_FILE = os.path.join(CONFIG_PATH, "config.ini")
QOBUZ_DB = os.path.join(CONFIG_PATH, "qobuz_dl.db")

KEYRING_SERVICE = "qobuz-dl"


def _keyring_save(key, value):
    """
    Securely stores a credential in the operating system's native Credential Manager.

    Args:
        key (str): The credential identifier (e.g., 'auth_token').
        value (str): The sensitive token or password to store.

    Returns:
        bool: True if the credential was successfully saved, False otherwise.
    """
    if not value:
        return False
    try:
        keyring.set_password(KEYRING_SERVICE, key, value)
        return True
    except Exception:
        return False


def _keyring_load(key):
    """
    Retrieves a stored credential from the OS Credential Manager.

    Args:
        key (str): The credential identifier to retrieve.

    Returns:
        str or None: The stored credential, or None if not found or on error.
    """
    try:
        return keyring.get_password(KEYRING_SERVICE, key)
    except Exception:
        return None


def validate_config_formats(formats_to_check):
    """
    Pre-Flight Config Validation.
    
    Scans the configuration format strings for unknown variables to prevent
    silent KeyErrors during the download process. Implements a heuristic engine 
    using difflib to suggest typing corrections to the user.

    Args:
        formats_to_check (dict): A dictionary mapping format setting names to their string values.
    """
    VALID_KEYS = {
        "artist", "album", "album_id", "album_url", "album_title", 
        "album_title_base", "album_artist", "album_genre", "primary_genre", "album_composer", 
        "label", "copyright", "upc", "barcode", "release_date", "year", 
        "media_type", "format", "bit_depth", "sampling_rate", "album_version", 
        "version_tag", "disc_count", "track_count", "ExplicitFlag", "explicit", 
        "release_type", "tracktitle", "track_title", "track_title_base", 
        "track_id", "track_artist", "track_composer", "track_number",
        "isrc", "version", "disc_number", "quality_tag", "albumartist"
    }

    has_errors = False
    
    # Define color strings locally to ensure they print correctly in terminal
    C_RED = '\033[91m'
    C_YEL = '\033[93m'
    C_GRE = '\033[92m'
    C_OFF = '\033[0m'

    for config_name, format_string in formats_to_check.items():
        if not format_string:
            continue
            
        try:
            parsed_vars = [tup[1] for tup in string.Formatter().parse(str(format_string)) if tup[1] is not None]
            
            for var in parsed_vars:
                base_var = var.split(':')[0].split('!')[0]
                
                if base_var not in VALID_KEYS:
                    print(f"{C_YEL}[!] Config Warning: Unknown variable '{{{base_var}}}' detected in '{config_name}'.{C_OFF}")
                    
                    # --- NEW: 'Did you mean' logic using difflib ---
                    similar_keys = difflib.get_close_matches(base_var, VALID_KEYS, n=1, cutoff=0.6)
                    if similar_keys:
                        print(f"    {C_GRE}-> Did you mean '{{{similar_keys[0]}}}'?{C_OFF}")
                    # -----------------------------------------------
                    
                    print(f"    {C_RED}-> This will cause the entire format string to be discarded during download.{C_OFF}")
                    has_errors = True
                    
        except ValueError as e:
            print(f"{C_RED}[!] Config Error: Syntax error in '{config_name}' -> {e}{C_OFF}")
            has_errors = True

    if has_errors:
        print(f"\n{C_YEL}[*] Tip: Please check your config.ini file or your command line arguments and fix any typos before downloading.{C_OFF}\n")
        # Abort the process immediately
        sys.exit(1)


def _reset_config(config_file):
    """
    Interactive configuration wizard for initializing or resetting the config.ini file.
    
    Prompts the user for authentication tokens, folder preferences, and Keyring settings.

    Args:
        config_file (str): The absolute path where the config.ini should be saved.
    """
    logging.info(f"\n{YELLOW}--- QOBUZ-DL CONFIGURATION WIZARD (2026 Update) ---{OFF}")
    config = configparser.ConfigParser(interpolation=None)
    
    config["qobuz"] = {}
    
    email = input("Enter your Qobuz email:\n- ").strip()
    config["qobuz"]["email"] = email
    
    print(f"\n{YELLOW}[!] ATTENTION: Qobuz API blocked direct password login for 3rd party apps.{OFF}")
    print(f"{YELLOW}[!] You must use your browser Auth Token (F12 > Storage > Local Storage > localuser > token).{OFF}")
    
    auth_token = input("Paste your browser token here:\n- ").strip()

    config["qobuz"]["password"] = ""

    # --- NEW KEYRING PROMPT ---
    print(f"\n{YELLOW}[?] OS Keyring Security:{OFF}")
    print("    By default, tokens are encrypted in your OS Credential Manager.")
    print("    If you are on a headless Linux/NAS/Docker, this might fail silently.")
    disable_kr = input("    Disable OS Keyring and save tokens in config.ini? (yes/no) [Default: no]\n- ").strip().lower()
    
    use_keyring = False if disable_kr in ['yes', 'y', 'true'] else True
    config["qobuz"]["disable_keyring"] = "true" if not use_keyring else "false"

    if use_keyring and _keyring_save("auth_token", auth_token):
        config["qobuz"]["auth_token"] = ""
    else:
        config["qobuz"]["auth_token"] = auth_token

    fetch_lyrics = input("\nDo you want to automatically download and inject lyrics? (yes/no) [Default: yes]\n- ").strip().lower()
    config["qobuz"]["fetch_lyrics"] = "false" if fetch_lyrics in ['no', 'n', 'false'] else "true"
    
    genius_token = ""
    if config["qobuz"]["fetch_lyrics"] == "true":
        print(f"{YELLOW}[!] To use Genius as a fallback, enter your API Token. Leave blank to only use LRCLIB (Free/No API).{OFF}")
        genius_token = input("Genius API Token:\n- ").strip()
        
    if use_keyring and _keyring_save("genius_token", genius_token):
        config["qobuz"]["genius_token"] = ""
    else:
        config["qobuz"]["genius_token"] = genius_token

    config["qobuz"]["directory"] = (
        input("Download folder (press Enter for 'Qobuz Downloads')\n- ")
        or "Qobuz Downloads"
    )
    
    # FIX: Use correct prompt and key for folder formatting
    config["qobuz"]["folder_format"] = (
        input(f"Folder format (press Enter for '{DEFAULT_FOLDER}')\n- ")
        or DEFAULT_FOLDER
    )
    
    config["qobuz"]["default_quality"] = (
        input("Download quality (5:MP3, 6:FLAC, 7:24b<96, 27:24b>96) [Default 27]\n- ")
        or "27"
    )
    
    config["qobuz"]["default_limit"] = "500"
    config["qobuz"]["no_m3u"] = "false"
    config["qobuz"]["albums_only"] = "false"
    config["qobuz"]["no_fallback"] = "false"
    config["qobuz"]["og_cover"] = "true" 
    config["qobuz"]["embed_art"] = "true"
    config["qobuz"]["no_cover"] = "false"
    config["qobuz"]["no_database"] = "false"
    config["qobuz"]["no_lrc_files"] = "true"
    config["qobuz"]["embed_lyrics"] = "true"
    config["qobuz"]["synced_lyrics_only"] = "false"
    config["qobuz"]["lyrics_sources"] = "qobuz,lrclib,genius"
    config["qobuz"]["multi_value_tags"] = "false"
    config["qobuz"]["legacy_charmap"] = "false"
    config["qobuz"]["interactive_sort_date"] = "false"
    config["qobuz"]["interactive_skip_quality"] = "false"
    config["qobuz"]["blacklist"] = "blacklist.txt"

    logging.info(f"{YELLOW}Getting tokens. Please wait...{OFF}")
    bundle = Bundle()
    config["qobuz"]["app_id"] = str(bundle.get_app_id())
    config["qobuz"]["secrets"] = ",".join(bundle.get_secrets().values())

    # Removed old folder_format override that caused custom format resets
    config["qobuz"]["track_format"] = "{track_number} - {track_title}"
    config["qobuz"]["fallback_folder_format"] = "{artist} - {album}"
    config["qobuz"]["smart_discography"] = "false"
    
    config["qobuz"]["album_tag_format"] = ""
    config["qobuz"]["date_tag_format"] = ""
    config["qobuz"]["genre_tag_format"] = ""

    config["qobuz"]["no_album_artist_tag"] = "false"
    config["qobuz"]["no_album_title_tag"] = "false"
    config["qobuz"]["no_track_artist_tag"] = "false"
    config["qobuz"]["no_track_title_tag"] = "false"
    config["qobuz"]["no_release_date_tag"] = "false"
    config["qobuz"]["no_media_type_tag"] = "false"
    config["qobuz"]["no_genre_tag"] = "false"
    config["qobuz"]["no_track_number_tag"] = "false"
    config["qobuz"]["no_track_total_tag"] = "false"
    config["qobuz"]["no_disc_number_tag"] = "false"
    config["qobuz"]["no_disc_total_tag"] = "false"
    config["qobuz"]["no_composer_tag"] = "false"
    config["qobuz"]["no_replaygain_tag"] = "false"
    config["qobuz"]["no_album_url_tag"] = "false"
    
    config["qobuz"]["no_explicit_tag"] = "false"
    config["qobuz"]["no_copyright_tag"] = "false"
    config["qobuz"]["no_label_tag"] = "false"
    
    config["qobuz"]["no_credits"] = "false"
    
    config["qobuz"]["no_upc_tag"] = "false"
    config["qobuz"]["no_isrc_tag"] = "false"
          
    config["qobuz"]["embedded_art_size"] = "600"
    config["qobuz"]["saved_art_size"] = "org"
    
    config["qobuz"]["multiple_disc_prefix"] = "CD"
    config["qobuz"]["multiple_disc_one_dir"] = "false"
    config["qobuz"]["multiple_disc_track_format"] = "{disc_number}.{track_number} - {track_title}"

    # Album artist names that mark a compilation (COMPILATION=1); add names in your language
    config["qobuz"]["various_artists_aliases"] = DEFAULT_VARIOUS_ARTISTS_ALIASES
    
    config["qobuz"]["max_workers"] = "3"
    config["qobuz"]["delay"] = "0"
    config["qobuz"]["random_delay"] = "0"
    config["qobuz"]["user_auth_token"] = ""
    
    with open(config_file, "w", encoding="utf-8") as configfile:
        config.write(configfile)
        
    logging.info(f"\n{GREEN}[+] Configuration successfully saved in {config_file}!{OFF}")
    

def _remove_leftovers(directory):
    """
    Cleans up any partial or temporary files (~tmp_*.tmp) left behind after an interruption.

    Args:
        directory (str): The root directory to scan for temporary files.
    """
    for pattern in [".*.tmp", "~tmp_*.tmp"]:
        search_dir = os.path.join(directory, "**", pattern)
        for i in glob.glob(search_dir, recursive=True):
            try:
                os.remove(i)
            except:  # noqa
                pass


def _handle_commands(qobuz, arguments):
    """
    Routes parsed command-line arguments to the appropriate QobuzDL core methods.
    
    Implements the Terminal Recovery & CTRL+C Shield (Signal Hijacking) to safely 
    catch interruptions and prevent terminal state corruption.

    Args:
        qobuz (QobuzDL): The initialized QobuzDL core instance.
        arguments (Namespace): The parsed command-line arguments.
    """
    def sigint_handler(sig, frame):
        print(f"\n\n\033[91m[!] Download forcibly interrupted by the user.\033[0m")
        print(f"\033[93mPartially downloaded files will be ignored or overwritten on the next run.\033[0m")
        try:
            _remove_leftovers(qobuz.directory) # nosec
        except Exception:
            pass
        sys.exit(1)
        
    signal.signal(signal.SIGINT, sigint_handler)

    try:
        if arguments.command == "dl":
            qobuz.download_list_of_urls(arguments.SOURCE)
        elif arguments.command in ("sync-playlist", "sp"):
            from qobuz_dl.sync_playlist import sync_playlist
            sync_playlist(
                qobuz,
                arguments.URL,
                qobuz.directory,  # <-- MODIFIED: Previously it was arguments.FOLDER
                auto_confirm=arguments.yes,
            )
        elif arguments.command == "lucky":
            query = " ".join(arguments.QUERY)
            qobuz.lucky_type = arguments.type
            qobuz.lucky_limit = arguments.number
            qobuz.lucky_mode(query)
        else:
            qobuz.interactive_limit = arguments.limit
            qobuz.interactive()

    except KeyboardInterrupt:
        pass
    finally:
        _remove_leftovers(qobuz.directory)


def _initial_checks():
    """Verifies the existence of the configuration file and basic CLI inputs."""
    if not os.path.isdir(CONFIG_PATH) or not os.path.isfile(CONFIG_FILE):
        os.makedirs(CONFIG_PATH, exist_ok=True)
        if "-r" not in sys.argv and "--reset" not in sys.argv:
            _reset_config(CONFIG_FILE)

    if len(sys.argv) < 2:
        sys.exit(qobuz_dl_args().print_help())

def check_for_updates():
    """Queries the GitHub API to notify the user of new Qobuz-DL Ultimate Edition releases."""
    try:
        from qobuz_dl import __version__
        
        url = "https://api.github.com/repos/Sei969/qobuz-dl/releases/latest"
        response = requests.get(url, timeout=2)
        response.raise_for_status()
        
        latest_version_str = response.json().get("tag_name", "").replace("v", "")
        current_version_str = __version__
        
        latest_tuple = tuple(map(int, latest_version_str.split(".")))
        current_tuple = tuple(map(int, current_version_str.split(".")))
        
        if latest_tuple > current_tuple:
            print(f"\n{YELLOW}[*] UPDATE AVAILABLE: Ultimate Edition v{latest_version_str} is out!{OFF}")
            print(f"{YELLOW}    - PyPI: run 'pip install -U qobuz-dl-ultimate'{OFF}")
            print(f"{YELLOW}    - Docker: pull the latest image{OFF}")
            print(f"{YELLOW}    - Standalone: download the new release from GitHub{OFF}\n")
            
    except Exception:
        pass

def main():
    """
    The main entry point for the Qobuz-DL Ultimate Edition CLI.
    
    Orchestrates configuration parsing, update checks, and routes standalone 
    modules (Radar, Stats, Retro Lyrics) before initializing the main core application.
    """
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            try:
                _stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    _initial_checks()
    check_for_updates()

    # --- RADAR FEATURE (Standalone Intercept) ---
    if len(sys.argv) > 1 and sys.argv[1] == "radar":
        from qobuz_dl.radar import run_radar
        
        try:
            run_radar(CONFIG_FILE)
        except KeyboardInterrupt:
            print("\n\n\033[91m[!] Radar manually interrupted by the user (CTRL+C).\033[0m")
        sys.exit(0)
    # --------------------------------------------

    # --- STATS COMMAND INTEGRATION ---
    if len(sys.argv) > 1 and sys.argv[1] == "stats":
        from qobuz_dl.db import get_stats
        
        # QOBUZ_DB is already defined at module level
        artists = get_stats(QOBUZ_DB)
        
        print(f"\n{CYAN}--- QOBUZ-DL ULTIMATE STATISTICS ---{OFF}")
        if not artists:
            print(f"{YELLOW}No artist data found yet. Start downloading to populate your stats!{OFF}")
        else:
            print(f"Total Unique Artists Downloaded: {len(artists)}\n")
            for artist in artists:
                print(f" - {artist}")
        print(f"{CYAN}-------------------------------------{OFF}\n")
        sys.exit(0) # Exit immediately after printing stats
    # -------------------------------------------------

    config = configparser.ConfigParser(interpolation=None)
    read_config_file(config, CONFIG_FILE)

    try:
        section = "qobuz" if config.has_section("qobuz") else "DEFAULT"
        
        email = config.get(section, "email")
        
        # --- KEYRING BYPASS PATCH ---
        ini_token = config.get(section, "auth_token", fallback="")
        ini_genius = config.get(section, "genius_token", fallback="")
        disable_keyring = str(config.get(section, "disable_keyring", fallback="false")).strip().lower() in ['true', 'yes', 'y', '1']

        if disable_keyring:
            ini_password = config.get(section, "password", fallback="")
            token = ini_token if ini_token else ini_password
            genius_token = ini_genius
            password = token if token else ini_password
        else:
            token = _keyring_load("auth_token") or ini_token
            password = token if token else config.get(section, "password", fallback="")
            genius_token = _keyring_load("genius_token") or ini_genius

            # Safe Migration Block
            migrated = False
            for k, v in (("auth_token", ini_token), ("genius_token", ini_genius)):
                if v and _keyring_save(k, v):
                    config.set(section, k, "")
                    migrated = True
            if migrated:
                try:
                    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                        config.write(f)
                except OSError:
                    pass
        # --- KEYRING BYPASS PATCH ---

        fetch_lyrics = config.getboolean(section, "fetch_lyrics", fallback=False)

        # --- FIX: Backward compatibility for default_folder ---
        directory_val = config.get(section, "directory", fallback=None)
        if directory_val is not None:
            default_folder = directory_val
        else:
            legacy_val = config.get(section, "default_folder", fallback=None)
            if legacy_val is not None:
                # If the legacy key is used, accept it but print a yellow warning
                print(f"\033[93m[!] Notice: 'default_folder' in config.ini is deprecated. Please rename it to 'directory' for future updates.\033[0m")
                default_folder = legacy_val
            else:
                default_folder = "Qobuz Downloads"
        # ------------------------------------------------------
        default_limit = config.get(section, "default_limit")
        default_quality = config.get(section, "default_quality")
        
        no_m3u = config.getboolean(section, "no_m3u", fallback=False)
        no_lrc_files_config = config.getboolean(section, "no_lrc_files", fallback=False)
        synced_lyrics_only_config = config.getboolean(section, "synced_lyrics_only", fallback=False)
        albums_only = config.getboolean(section, "albums_only", fallback=False)
        no_fallback = config.getboolean(section, "no_fallback", fallback=False)
        og_cover = config.getboolean(section, "og_cover", fallback=True)
        embed_art = config.getboolean(section, "embed_art", fallback=True)
        no_cover = config.getboolean(section, "no_cover", fallback=False)
        no_database = config.getboolean(section, "no_database", fallback=False)
        legacy_charmap = config.getboolean(section, "legacy_charmap", fallback=False)
        
        no_credits_config = config.getboolean(section, "no_credits", fallback=False)
        blacklist_config = config.get(section, "blacklist", fallback="blacklist.txt")
        playlist_as_albums_config = config.getboolean(section, "playlist_as_albums", fallback=False)
        interactive_sort_date_config = config.getboolean(section, "interactive_sort_date", fallback=False)
        interactive_skip_quality_config = config.getboolean(section, "interactive_skip_quality", fallback=False)
        
        app_id = config.get(section, "app_id")
        secrets = [s for s in config.get(section, "secrets").split(",") if s]
        
        smart_discography = config.getboolean(section, "smart_discography", fallback=False)
        folder_format = config.get(section, "folder_format", fallback=DEFAULT_FOLDER)
        track_format = config.get(section, "track_format", fallback=DEFAULT_TRACK)
        
        album_tag_format = config.get(section, "album_tag_format", fallback="")
        date_tag_format = config.get(section, "date_tag_format", fallback="")
        genre_tag_format = config.get(section, "genre_tag_format", fallback="")

        arguments = qobuz_dl_args(
            default_quality, default_limit, default_folder
        ).parse_args()
        
        if getattr(arguments, 'no_lyrics', False):
            fetch_lyrics = False
            
        force_english = not getattr(arguments, 'native_lang', False)
        # --with-credits overrides no_credits = true from config.ini
        no_credits_flag = (getattr(arguments, 'no_credits', False) or no_credits_config) and not getattr(arguments, 'with_credits', False)
        
    except (configparser.Error, KeyError) as error:
        arguments = qobuz_dl_args().parse_args()
        if not arguments.reset:
            # FIX: Define ANSI codes locally to bypass UnboundLocalError
            RED_C = '\033[91m'
            YELLOW_C = '\033[93m'
            OFF_C = '\033[0m'
            sys.exit(
                f"{RED_C}Invalid or corrupted configuration ({error}).\n{OFF_C}"
                f"{YELLOW_C}Run 'python -m qobuz_dl -r' to fix this.{OFF_C}"
            )

    if arguments.reset:
        sys.exit(_reset_config(CONFIG_FILE))

    if arguments.show_config:
        print(f"Configuration: {CONFIG_FILE}\nDatabase: {QOBUZ_DB}\n---")
        with open(CONFIG_FILE, "r", encoding="utf-8", errors="replace") as f:
            print(f.read())
        sys.exit()

    if arguments.purge:
        try:
            os.remove(QOBUZ_DB)
        except FileNotFoundError:
            pass
        sys.exit(f"{GREEN}Database has been purged.{OFF}")

    # --- NEW DB SYNC FEATURE (Lightweight Mode) ---
    if getattr(arguments, 'sync_db', None):
        from qobuz_dl.db import create_db
        from qobuz_dl.sync import sync_database
        from qobuz_dl.qopy import Client
                
        # Initialize a lightweight API client for Reverse Lookup (bypassing the heavy downloader)
        sync_client = Client(email, password, app_id, secrets, user_auth_token=token, force_english=force_english)
        
        # Path management
        sync_dir = os.path.expanduser(default_folder if arguments.sync_db == "DEFAULT" else arguments.sync_db)
        
        if os.name == "nt":
            sync_dir = os.path.abspath(sync_dir)
            if not sync_dir.startswith("\\\\?\\"):
                sync_dir = "\\\\?\\" + sync_dir
                
        # Record the entries with the usual quality: downloads look them up by ID and quality
        sync_quality = int(default_quality) if str(default_quality).strip().isdigit() else 27
        # The downloads table is otherwise only created when the downloader starts, so on
        # a fresh (or lost) database there would be nothing to write the entries into
        create_db(QOBUZ_DB)
        sync_database(sync_dir, QOBUZ_DB, sync_client, quality=sync_quality)
        sys.exit(f"\n{GREEN}Database synchronization finished successfully.{OFF}")
    # ----------------------------------------------

    # --- RETRO LYRICS FEATURE (Standalone Mode) ---
    if arguments.command == "lyrics":
        from qobuz_dl.retro_tagger import inject_lyrics_retroactively
        from qobuz_dl.qopy import Client
        
        target_dir = arguments.DIR
        if os.name == "nt":
            target_dir = os.path.abspath(target_dir)
            if not target_dir.startswith("\\\\?\\"):
                target_dir = "\\\\?\\" + target_dir
        
        lrc_pref = getattr(arguments, 'lrc_files', not config.getboolean(section, "no_lrc_files", fallback=False))
        embed_pref = False if getattr(arguments, 'no_embed_lyrics', False) else config.getboolean(section, "embed_lyrics", fallback=True)
        synced_pref = getattr(arguments, 'synced_only', False) or config.getboolean(section, "synced_lyrics_only", fallback=False)
        raw_sources = getattr(arguments, 'lyrics_sources', None) or config.get(section, "lyrics_sources", fallback="qobuz,lrclib,genius")
        l_sources = [src.strip().lower() for src in raw_sources.split(',') if src.strip()]
        local_settings = QobuzDLSettings(
            lrc_files=lrc_pref, 
            embed_lyrics=embed_pref, 
            synced_lyrics_only=synced_pref,
            lyrics_sources=l_sources,
            overwrite_lyrics=getattr(arguments, 'overwrite_lyrics', False)
        )
        
        # Initialize an authenticated API client to fetch native Qobuz lyrics
        print(f"\n\033[96m[*] Initializing Qobuz API Client for native lyrics fetch...\033[0m")
        lyrics_client = Client(email, password, app_id, secrets, user_auth_token=token, force_english=force_english)
                
        try:
            inject_lyrics_retroactively(target_dir, genius_token=genius_token, settings=local_settings, client=lyrics_client)
        except KeyboardInterrupt:
            print("\n\n\033[91m[!] Operation manually interrupted by the user (CTRL+C).\033[0m")
            print("\033[93mAlready processed files are safe. Exiting...\033[0m")
        sys.exit(0)
    # ----------------------------------------------
    
    directory_to_use = arguments.directory if hasattr(arguments, 'directory') and arguments.directory else default_folder
    directory_to_use = os.path.expanduser(directory_to_use)

    # --- WINDOWS LONG PATH BYPASS ---
    if os.name == "nt":
        directory_to_use = os.path.abspath(directory_to_use)
        if not directory_to_use.startswith("\\\\?\\"):
            directory_to_use = "\\\\?\\" + directory_to_use
    # --------------------------------

    settings = QobuzDLSettings.from_arguments_configparser(arguments, config)
    settings.legacy_charmap = legacy_charmap
    
    # --- LABEL INTERSECTION FILTER ---
    """
    Safely injects the parsed --filter-label CLI argument into settings.
    Accepts both standard string names or direct Qobuz Label URLs to extract the exact ID.
    """
    filter_label_val = getattr(arguments, 'filter_label', None)
    if filter_label_val:
        if "label/" in filter_label_val:
            # Use only the URL path, so query strings like "?ref=..." are ignored.
            filter_label_val = urlparse(filter_label_val).path.rstrip('/').split('/')[-1]
    settings.filter_label = filter_label_val
    # --------------------------------------
    
    # Execute the Pre-flight Config Check
    # --- PRE-FLIGHT CONFIG CHECK ---
    formats_to_validate = {
        "folder_format": arguments.folder_format or folder_format,
        "track_format": arguments.track_format or track_format,
        "fallback_folder_format": config.get(section, "fallback_folder_format", fallback="{artist} - {album}"),
        "multiple_disc_track_format": config.get(section, "multiple_disc_track_format", fallback="{disc_number}.{track_number} - {track_title}"), # <-- VIRGOLA AGGIUNTA QUI
        "album_tag_format": album_tag_format,
        "date_tag_format": date_tag_format,
        "genre_tag_format": genre_tag_format
    }
    validate_config_formats(formats_to_validate)
    # -------------------------------

    qobuz = QobuzDL(
        directory_to_use,
        arguments.quality,
        arguments.embed_art or embed_art,
        interactive_sort_date=getattr(arguments, 'sort_date', False) or interactive_sort_date_config,
        interactive_skip_quality=getattr(arguments, 'skip_quality', False) or interactive_skip_quality_config,
        ignore_singles_eps=arguments.albums_only or albums_only,
        no_m3u_for_playlists=arguments.no_m3u or no_m3u,
        quality_fallback=not (arguments.no_fallback or no_fallback),
        cover_og_quality=arguments.og_cover or og_cover,
        no_cover=arguments.no_cover or no_cover,
        downloads_db=None if no_database or arguments.no_db else QOBUZ_DB,
        folder_format=arguments.folder_format or folder_format,
        track_format=arguments.track_format or track_format,
        smart_discography=arguments.smart_discography or smart_discography,
        fetch_lyrics=fetch_lyrics,
        no_lrc_files=not getattr(arguments, 'lrc_files', True) or no_lrc_files_config,
        synced_lyrics_only=getattr(arguments, 'synced_only', False) or synced_lyrics_only_config,
        genius_token=genius_token,
        force_english=force_english,
        no_credits=no_credits_flag,
        settings=settings,
        booklet_only=getattr(arguments, 'booklet_only', False),
        blacklist=getattr(arguments, 'blacklist', None) or blacklist_config,
        playlist_as_albums=getattr(arguments, 'playlist_as_albums', False) or playlist_as_albums_config,
        album_tag_format=album_tag_format,
        date_tag_format=date_tag_format,
        genre_tag_format=genre_tag_format,
    )
    
    qobuz.initialize_client(email, password, app_id, secrets)

    _handle_commands(qobuz, arguments)


if __name__ == "__main__":
    main()