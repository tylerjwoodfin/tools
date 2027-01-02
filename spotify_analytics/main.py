"""
spotipy-analytics
A tool to backup and analyze Spotify library data including title, artist, and year information.
Requires spotipy library and appropriate Spotify API credentials.
"""

import os
import sys
import errno
import atexit
import time
import datetime
import json
import subprocess
import socket
import argparse
from dataclasses import dataclass, asdict, field
from typing import List, Dict, Optional, Tuple, Any
from statistics import mean
import logging
from pathlib import Path
from collections import Counter

import re

import spotipy
from spotipy.oauth2 import SpotifyClientCredentials, SpotifyOAuth, SpotifyOauthError
from cabinet import Cabinet
from tyler_python_helpers import ChatGPT


REAUTHORIZE_MESSAGE = "Cannot authorize Spotify; reauthorize using main.py --reauthorize"


class SpotifyReauthorizationRequired(Exception):
    """Raised when Spotify OAuth tokens are invalid and the user must reauthorize."""


@dataclass
class Track:
    """Represents a Spotify track with essential metadata."""

    index: int
    artist: str
    name: str
    release_date: str
    spotify_url: str
    added_at: Optional[str] = None
    genre: Optional[str] = None
    is_local: bool = False
    album: str = ""
    local_uri: str = ""  # spotify:local:... when is_local

    @classmethod
    def from_spotify_track(
        cls,
        index: int,
        track: Dict,
        added_at: Optional[str] = None,
        genre: Optional[str] = None,
    ) -> "Track":
        """Create a Track instance from Spotify API track data."""
        is_local = bool(track.get("is_local"))
        artists = track.get("artists") or []
        artist_name = artists[0].get("name", "") if artists else ""
        album = track.get("album") or {}
        return cls(
            index=index,
            artist=artist_name,
            name=track.get("name") or "",
            release_date=str(album.get("release_date") or ""),
            spotify_url=(
                (track.get("external_urls") or {}).get("spotify", "") if not is_local else ""
            ),
            added_at=added_at,
            genre=genre,
            is_local=is_local,
            album=album.get("name") or "",
            local_uri=(track.get("uri") or "") if is_local else "",
        )


@dataclass
class PlaylistTrackRef:
    """A playlist entry with enough metadata for local duplicate checks."""

    key: str  # Spotify URL or local URI
    name: str
    artist: str
    album: str = ""
    is_local: bool = False


@dataclass
class PlaylistData:
    """Represents a Spotify playlist with its tracks."""

    name: str
    tracks: List[str]  # List of Spotify URLs (and local URIs)
    playlist_id: Optional[str] = None  # Spotify playlist ID for modifications
    track_refs: List[PlaylistTrackRef] = field(default_factory=list)


@dataclass
class SongIssue:
    """Everything wrong with one song, reported as a single warning."""

    name: str = ""
    artist: str = ""
    url: str = ""
    is_local: bool = False
    unplayable_reason: str = ""
    unplayable_in: List[str] = field(default_factory=list)
    problems: List[str] = field(default_factory=list)


class SpotifyAnalyzer:
    """Handles Spotify playlist analysis and backup."""

    VALID_GENRES = [
        "Chill and Lofi",
        "Hip-Hop and Rap",
        "Party and EDM",
        "Pop",
        "R&B",
        "Rock",
    ]

    # Batch size for ChatGPT genre classification
    # Smaller batches reduce token usage and improve reliability
    GENRE_BATCH_SIZE = 40

    # ISO 3166-1 alpha-2 market for track relinking / is_playable checks
    MARKET = "US"

    # Where local copies of songs live (files named "Title - Artist.ext")
    MUSIC_DIR = Path.home() / "syncthing" / "music"
    AUDIO_EXTENSIONS = {".mp3", ".flac", ".m4a", ".wav", ".ogg", ".opus", ".aac"}

    def __init__(self, cabinet: Cabinet):
        self.cab = cabinet
        self.logger = self._setup_logging()
        self.spotify_client = self._initialize_spotify_client()
        self.main_tracks: List[Track] = []
        self.playlist_data: List[PlaylistData] = []
        self.song_years: List[int] = []
        self.log_path = None
        self.is_git_repo = False
        self._playlists_cache: Optional[List[str]] = None
        self._oauth_client: Optional[spotipy.Spotify] = None
        self._oauth_port: Optional[int] = None
        self._oauth_headless: bool = False
        self._chatgpt: Optional[ChatGPT] = None
        self._genre_cache: Dict[str, str] = {}  # Cache spotify_url/local key -> genre
        self._pending_classifications: List[Tuple[Track, str]] = []  # Tracks needing classification
        self._unplayable_tracks: List[Dict[str, str]] = []
        self._song_issues: Dict[str, SongIssue] = {}

        # Register cleanup function to run on exit
        atexit.register(self._cleanup_oauth_port)

    @staticmethod
    def _normalize_field(text: str) -> str:
        """Case-insensitive trim for exact local-field comparisons."""
        return (text or "").strip().casefold()

    def _local_identity(self, name: str, artist: str, album: str) -> Tuple[str, str, str]:
        """Identity key for local files: title + artist + album."""
        return (
            self._normalize_field(name),
            self._normalize_field(artist),
            self._normalize_field(album),
        )

    def _local_genre_key(self, name: str, artist: str, album: str) -> str:
        """Stable genre-cache key for local files (no Spotify URL)."""
        title_k, artist_k, album_k = self._local_identity(name, artist, album)
        return f"local:{artist_k}|{title_k}|{album_k}"

    def _genre_cache_key(self, track: Track) -> str:
        """Cache key for a track's genre (URL for catalog tracks, local key otherwise)."""
        if track.spotify_url:
            return track.spotify_url
        return self._local_genre_key(track.name, track.artist, track.album)

    def _setup_logging(self) -> logging.Logger:
        """Configure logging for the application."""
        logger = logging.getLogger("spotify_analyzer")
        logger.setLevel(logging.INFO)
        return logger

    def _initialize_chatgpt(self) -> ChatGPT:
        """Initialize ChatGPT client for genre classification."""
        if self._chatgpt is None:
            self._chatgpt = ChatGPT()
        return self._chatgpt

    def _classify_genre(self, artist: str, song_name: str) -> str:
        """Classify a song's genre using ChatGPT with rate limit handling.

        Args:
            artist: Artist name
            song_name: Song name

        Returns:
            One of the valid genre options or "Error"
        """
        genres_list = "\n".join(f"- {genre}" for genre in self.VALID_GENRES)
        prompt = f"""
Select exactly one label from the following enum.
The output must be one of these exact strings or the response is invalid:

{genres_list}
---
IMPORTANT DEFINITIONS:
- "Party and EDM" means electronic dance music intended for DJ club play
  (e.g., house, techno, trance, dubstep).
  It must be primarily electronic, beat-driven, and suitable for a dance club.
  DO NOT use this genre for hip-hop, rap, pop, rock, R&B, comedy, acoustic,
  or band-based songs, even if they are upbeat or popular.
- "Chill and Lofi" means songs that are slow, mellow, and relaxing, often with a focus on instrumental or acoustic elements.
  It must be primarily acoustic, instrumental, or have a slow, relaxed tempo.
  DO NOT use this genre for hip-hop, rap, pop, rock, R&B, comedy, electronic, or band-based songs, even if they are slow or mellow.

Song: "{song_name}" by {artist}

Respond with ONLY the genre name, nothing else.
You must choose one of the options above.
If the song’s true genre is not listed, choose the closest available genre from the list.
"""

        return self._retry_chatgpt_classification(
            lambda: self._execute_chatgpt_query(prompt), song_name, artist
        )

    def _classify_genres_batch(self, songs: List[Tuple[str, str]]) -> List[str]:
        """Classify multiple songs' genres in a single ChatGPT query.

        Args:
            songs: List of (artist, song_name) tuples

        Returns:
            List of genres corresponding to each song, or "Error" for failed classifications
        """
        if not songs:
            return []

        genres_list = "\n".join(f"- {genre}" for genre in self.VALID_GENRES)
        songs_list = "\n".join(
            f'{i+1}. "{song_name}" by {artist}' for i, (artist, song_name) in enumerate(songs)
        )

        prompt = f"""Classify the following songs into exactly one of these genres:
{genres_list}

Songs:
{songs_list}

Respond with a JSON array of genres, one for each song in the same order.
Each genre must be exactly one of the options above. Example: ["Pop", "Rock", "Hip-Hop and Rap"]

IMPORTANT: The array size must exactly match the number of songs provided or the response is invalid.
"""

        # Retry logic for batch classification
        max_retries = 3
        base_delay = 2
        for attempt in range(max_retries):
            try:
                response = self._execute_chatgpt_query(prompt)

                # Try to parse as JSON array
                try:
                    # Extract JSON array from response (handle markdown code blocks)
                    response_clean = response.strip()
                    if response_clean.startswith("```"):
                        # Remove markdown code blocks
                        lines = response_clean.split("\n")
                        response_clean = (
                            "\n".join(lines[1:-1]) if len(lines) > 2 else response_clean
                        )
                    elif response_clean.startswith("```json"):
                        lines = response_clean.split("\n")
                        response_clean = (
                            "\n".join(lines[1:-1]) if len(lines) > 2 else response_clean
                        )

                    genres = json.loads(response_clean)
                    if not isinstance(genres, list):
                        raise ValueError(f"Expected list of genres, got {type(genres).__name__}")

                    # Validate we got the correct number of genres
                    # If we got fewer, we can't be sure they align correctly, so retry the batch
                    if len(genres) < len(songs):
                        raise ValueError(
                            f"Got {len(genres)} genres instead of {len(songs)}. "
                            "Cannot guarantee alignment - retrying batch."
                        )
                    elif len(genres) > len(songs):
                        self.cab.log(
                            f"SPOTIFY - ChatGPT returned {len(genres)} genres "
                            f"instead of {len(songs)}. Truncating to expected length",
                            level="warning",
                        )
                        genres = genres[: len(songs)]

                    # Validate each genre
                    validated_genres = []
                    for i, genre in enumerate(genres):
                        artist, song_name = songs[i]
                        validated = self._validate_genre_response(
                            str(genre), song_name=song_name, artist=artist
                        )
                        validated_genres.append(validated)
                        if validated == "Error":
                            self.cab.log(
                                f"SPOTIFY - Batch classification failed for song "
                                f"{i+1}: '{song_name}' by {artist}",
                                level="warning",
                            )
                    return validated_genres
                except (json.JSONDecodeError, ValueError, TypeError) as e:
                    if attempt < max_retries - 1:
                        delay = base_delay * (2**attempt)
                        self.cab.log(
                            f"SPOTIFY - Failed to parse batch classification response "
                            f"(attempt {attempt + 1}/{max_retries}): {e}. "
                            f"Retrying in {delay}s...",
                            level="info",
                        )
                        time.sleep(delay)
                        continue
                    else:
                        self.cab.log(
                            f"SPOTIFY - Failed to parse batch classification response "
                            f"after {max_retries} attempts: {e}. "
                            f"Response: {response}",
                            level="info",
                        )
                        # Fallback to individual classification
                        return self._classify_genres_individually(songs, "batch classification")
            except Exception as e:  # pylint: disable=broad-except
                error_str = str(e)
                is_rate_limit = self._is_rate_limit_error(error_str)

                if attempt < max_retries - 1:
                    # Calculate exponential backoff delay
                    delay = self._calculate_exponential_backoff_delay(
                        attempt, base_delay, is_rate_limit
                    )
                    if is_rate_limit:
                        self.cab.log(
                            f"SPOTIFY - Rate limit hit during batch classification. "
                            f"Retrying in {delay}s... (attempt {attempt + 1}/{max_retries})",
                            level="warning",
                        )
                    else:
                        self.cab.log(
                            f"SPOTIFY - Batch classification failed: {error_str}. "
                            f"Retrying in {delay}s... (attempt {attempt + 1}/{max_retries})",
                            level="warning",
                        )
                    time.sleep(delay)
                else:
                    self.cab.log(
                        f"SPOTIFY - Batch classification failed after {max_retries} "
                        f"attempts: {error_str}",
                        level="error",
                    )
                    # Fallback to individual classification
                    return self._classify_genres_individually(songs, "batch classification")

        # If we somehow exit the loop without returning, fallback to individual classification
        return self._classify_genres_individually(songs, "batch classification")

    def _execute_chatgpt_query(self, prompt: str) -> str:
        """Execute a ChatGPT query and return the response."""
        chatgpt = self._initialize_chatgpt()
        return chatgpt.query(prompt).strip()

    def _is_rate_limit_error(self, error_str: str) -> bool:
        """Check if an error string indicates a rate limit error.

        Args:
            error_str: Error string to check

        Returns:
            True if error indicates rate limit, False otherwise
        """
        return (
            "429" in error_str
            or "rate limit" in error_str.lower()
            or "too many requests" in error_str.lower()
        )

    def _calculate_exponential_backoff_delay(
        self, attempt: int, base_delay: int, is_rate_limit: bool = False
    ) -> int:
        """Calculate exponential backoff delay for retries.

        Args:
            attempt: Current attempt number (0-indexed)
            base_delay: Base delay in seconds
            is_rate_limit: Whether this is a rate limit error (uses longer delays)

        Returns:
            Delay in seconds
        """
        if is_rate_limit:
            return base_delay * (2**attempt) * 2  # Longer delay for rate limits
        return base_delay * (2**attempt)

    def _classify_genres_individually(
        self, songs: List[Tuple[str, str]], context: str = "classification"
    ) -> List[str]:
        """Classify songs individually as a fallback when batch classification fails.

        Args:
            songs: List of (artist, song_name) tuples
            context: Context string for logging (e.g., "batch classification")

        Returns:
            List of genres corresponding to each song
        """
        self.cab.log(
            f"SPOTIFY - Falling back to individual {context} for {len(songs)} songs",
            level="info",
        )
        genres = []
        for artist, song_name in songs:
            genres.append(self._classify_genre(artist, song_name))
            # Small delay between individual requests to avoid rate limits
            if len(songs) > 1:
                time.sleep(0.2)
        return genres

    def _classify_tracks_batch_or_individual(
        self,
        tracks: List[Track],
        log_context: str = "classification",
        log_level: str = "info",
    ) -> None:
        """Classify tracks in batches or individually, updating cache and track objects.

        Args:
            tracks: List of Track objects to classify
            log_context: Context string for logging (e.g., "missing genres", "invalid genres")
            log_level: Log level for batch processing message
        """
        if not tracks:
            return

        # Store old genres for logging (for invalid genres case)
        old_genres = {self._genre_cache_key(track): track.genre for track in tracks}

        if len(tracks) >= 10:
            # Process in batches
            total_tracks = len(tracks)
            self.cab.log(
                f"SPOTIFY - Batch classifying {total_tracks} tracks "
                f"({log_context}) in batches of {self.GENRE_BATCH_SIZE}",
                level=log_level,
            )

            for batch_start in range(0, total_tracks, self.GENRE_BATCH_SIZE):
                batch_end = min(batch_start + self.GENRE_BATCH_SIZE, total_tracks)
                batch = tracks[batch_start:batch_end]

                songs = [(t.artist, t.name) for t in batch]
                self.cab.log(
                    f"SPOTIFY - Batch classifying tracks "
                    f"{batch_start + 1}-{batch_end} of {total_tracks}",
                    level="info",
                )
                genres = self._classify_genres_batch(songs)

                # Update tracks and cache
                for i, track in enumerate(batch):
                    genre = genres[i] if i < len(genres) else "Error"
                    cache_key = self._genre_cache_key(track)
                    self._genre_cache[cache_key] = genre
                    old_genre = old_genres.get(cache_key)
                    track.genre = genre
                    if log_context == "classification":
                        log_msg = (
                            f"SPOTIFY - Classified '{track.name}' by {track.artist} "
                            f"as '{genre}'"
                        )
                        log_level_msg = "info"
                    else:
                        if old_genre and log_context == "invalid genres":
                            log_msg = (
                                f"SPOTIFY - Retried classification for '{track.name}' "
                                f"by {track.artist}: '{genre}' (was '{old_genre}')"
                            )
                        else:
                            log_msg = (
                                f"SPOTIFY - Retried classification for '{track.name}' "
                                f"by {track.artist}: '{genre}'"
                            )
                        log_level_msg = "debug"
                    self.cab.log(log_msg, level=log_level_msg)

                # Small delay between batches to avoid rate limits
                if batch_end < total_tracks:
                    time.sleep(1)
        else:
            # Individual classification with small delay to avoid rate limits
            for track in tracks:
                genre = self._classify_genre(track.artist, track.name)
                cache_key = self._genre_cache_key(track)
                self._genre_cache[cache_key] = genre
                old_genre = old_genres.get(cache_key)
                track.genre = genre
                if log_context == "classification":
                    log_msg = f"SPOTIFY - Classified '{track.name}' by {track.artist} as '{genre}'"
                    log_level_msg = "info"
                else:
                    if old_genre and log_context == "invalid genres":
                        log_msg = (
                            f"SPOTIFY - Retried classification for '{track.name}' "
                            f"by {track.artist}: '{genre}' (was '{old_genre}')"
                        )
                    else:
                        log_msg = (
                            f"SPOTIFY - Retried classification for '{track.name}' "
                            f"by {track.artist}: '{genre}'"
                        )
                    log_level_msg = "debug"
                self.cab.log(log_msg, level=log_level_msg)
                # Small delay between individual requests to avoid rate limits
                if len(tracks) > 1:
                    time.sleep(0.2)

    def _validate_genre_response(
        self,
        response: str,
        song_name: Optional[str] = None,
        artist: Optional[str] = None,
    ) -> str:
        """Validate and normalize a genre response from ChatGPT.

        Args:
            response: Raw response from ChatGPT
            song_name: Optional song name for logging
            artist: Optional artist name for logging

        Returns:
            Validated genre string or "Error"
        """
        response = response.strip().strip('"').strip("'")

        # Validate response matches one of the valid genres
        for genre in self.VALID_GENRES:
            if genre.lower() == response.lower():
                return genre

        # If response doesn't match exactly, try to find closest match
        response_lower = response.lower()
        for genre in self.VALID_GENRES:
            if genre.lower() in response_lower or response_lower in genre.lower():
                self.cab.log(
                    f"SPOTIFY - ChatGPT returned '{response}', mapped to '{genre}'",
                    level="debug",
                )
                return genre

        # Default fallback - return "Error" to indicate classification failure
        track_info = ""
        if song_name and artist:
            track_info = f" for '{song_name}' by {artist}"
        elif song_name:
            track_info = f" for '{song_name}'"
        self.cab.log(
            f"SPOTIFY - ChatGPT returned unexpected genre '{response}', "
            f"cannot classify{track_info}",
            level="warning",
        )
        return "Error"

    def _retry_chatgpt_classification(
        self,
        query_func,
        song_name: str,
        artist: str,
        max_retries: int = 3,
        base_delay: int = 2,
    ) -> str:
        """Retry ChatGPT classification with exponential backoff and rate limit handling.

        Args:
            query_func: Callable that executes the ChatGPT query
            song_name: Song name for logging
            artist: Artist name for logging
            max_retries: Maximum number of retry attempts
            base_delay: Base delay in seconds for exponential backoff

        Returns:
            Classified genre or "Error"
        """
        for attempt in range(max_retries):
            try:
                response = query_func()
                return self._validate_genre_response(response, song_name=song_name, artist=artist)
            except Exception as e:  # pylint: disable=broad-except
                error_str = str(e)
                is_rate_limit = self._is_rate_limit_error(error_str)

                if attempt < max_retries - 1:
                    # Calculate exponential backoff delay
                    delay = self._calculate_exponential_backoff_delay(
                        attempt, base_delay, is_rate_limit
                    )
                    if is_rate_limit:
                        self.cab.log(
                            f"SPOTIFY - Rate limit hit for '{song_name}' by {artist}. "
                            f"Retrying in {delay}s... (attempt {attempt + 1}/{max_retries})",
                            level="warning",
                        )
                    else:
                        self.cab.log(
                            f"SPOTIFY - Classification failed for '{song_name}' "
                            f"by {artist}: {error_str}. "
                            f"Retrying in {delay}s... "
                            f"(attempt {attempt + 1}/{max_retries})",
                            level="warning",
                        )
                    time.sleep(delay)
                else:
                    # Last attempt failed
                    self.cab.log(
                        f"SPOTIFY - Failed to classify genre for '{song_name}' "
                        f"by {artist} after {max_retries} attempts: {error_str}",
                        level="error",
                    )
                    return "Error"

        return "Error"

    def _initialize_spotify_client(self) -> spotipy.Spotify:
        """Initialize and return Spotify client with proper credentials."""
        try:
            client_id = self.cab.get("spotipy", "client_id")
            client_secret = self.cab.get("spotipy", "client_secret")
            if client_id is None:
                raise ValueError("Spotify client ID is not set in cabinet")
            if client_secret is None:
                raise ValueError("Spotify client secret is not set in cabinet")
            os.environ["SPOTIPY_CLIENT_ID"] = client_id
            os.environ["SPOTIPY_CLIENT_SECRET"] = client_secret
            os.environ["SPOTIPY_REDIRECT_URI"] = "http://127.0.0.1:8888"

            credentials_manager = SpotifyClientCredentials()
            return spotipy.Spotify(client_credentials_manager=credentials_manager)

        except Exception as e:
            self.cab.log(
                f"SPOTIFY - Failed to initialize Spotify client: {str(e)}",
                level="error",
            )
            raise

    def _get_playlists(self) -> List[str]:
        """Get playlist configuration from cabinet, caching the result."""
        if self._playlists_cache is None:
            self._playlists_cache = self.cab.get("spotipy", "playlists") or []
        return self._playlists_cache

    def _parse_playlist_config(self, playlist_config: str) -> Optional[Tuple[str, str]]:
        """Parse playlist configuration string into (playlist_id, playlist_name).

        Returns:
            Tuple of (playlist_id, playlist_name) if valid, None otherwise.
        """
        if not playlist_config or "," not in playlist_config:
            return None
        playlist_id, playlist_name = playlist_config.split(",", 1)
        return (playlist_id.strip(), playlist_name.strip())

    def _retry_api_call(self, api_func, max_retries=3, base_delay=1, operation_name="API call"):
        """Retry an API call with exponential backoff.

        Args:
            api_func: Callable that performs the API call
            max_retries: Maximum number of retry attempts (default: 3)
            base_delay: Base delay in seconds for exponential backoff (default: 1)
            operation_name: Name of the operation for logging (default: "API call")

        Returns:
            Result of the API call

        Raises:
            Exception: The last exception if all retries fail
        """
        for attempt in range(max_retries):
            try:
                return api_func()
            except SpotifyReauthorizationRequired:
                raise
            except Exception as e:  # pylint: disable=broad-except
                if self._is_invalid_grant_error(e):
                    self._handle_invalid_grant()
                error_str = str(e)

                if attempt < max_retries - 1:
                    # Calculate exponential backoff delay
                    delay = base_delay * (2**attempt)
                    self.cab.log(
                        f"SPOTIFY - {operation_name} attempt "
                        f"{attempt + 1}/{max_retries} failed: {error_str}. "
                        f"Retrying in {delay}s...",
                        level="info",
                    )
                    time.sleep(delay)
                else:
                    # Last attempt failed
                    self.cab.log(
                        f"SPOTIFY - {operation_name} failed after {max_retries} "
                        f"attempts: {error_str}",
                        level="error",
                    )
                    raise

    def _get_playlist(self, playlist_id: str) -> Optional[Dict]:
        """Fetch playlist data from Spotify (US market for is_playable / relinking)."""
        return self._retry_api_call(
            lambda: self.spotify_client.playlist(playlist_id, market=self.MARKET),
            operation_name=f"Fetch playlist {playlist_id}",
        )

    def _is_removed_playlist(self, playlist_name: str) -> bool:
        """True when this is the Removed graveyard playlist (not worth unplayable alerts)."""
        return (playlist_name or "").strip().lower() == "removed"

    def _song_issue(
        self, key: str, name: str = "", artist: str = "", album: str = "", is_local: bool = False
    ) -> SongIssue:
        """Get or create the issue record for a song.

        Catalog songs are keyed by track ID, local files by title + artist + album,
        so problems found by different checks land on the same record.
        """
        if is_local:
            issue_key = self._local_genre_key(name, artist, album)
        else:
            issue_key = self._extract_track_id(key) or key
        issue = self._song_issues.setdefault(issue_key, SongIssue(is_local=is_local))
        issue.name = issue.name or name
        issue.artist = issue.artist or artist
        if not is_local:
            issue.url = issue.url or key
        return issue

    def _add_song_problem(self, ref: PlaylistTrackRef, problem: str) -> None:
        """Record a problem for the song behind a playlist entry."""
        issue = self._song_issue(ref.key, ref.name, ref.artist, ref.album, ref.is_local)
        if problem not in issue.problems:
            issue.problems.append(problem)

    @staticmethod
    def _fold(text: str) -> str:
        """Reduce text to lowercase letters and digits for loose comparisons."""
        return re.sub(r"[\W_]+", "", (text or "").casefold())

    def _mp3_helper_stems(self, title: str) -> List[str]:
        """Folded file stems the mp3 helper may use: "Title", or "Title (Remix)" for remixes."""
        base = re.sub(
            r"\s+-\s[^-]*\bremix\b.*$|\s*[\[(][^)\]]*\bremix\b[^)\]]*[\])]",
            "",
            title,
            flags=re.IGNORECASE,
        )
        stems = [self._fold(title)]
        if base != title:
            stems.append(self._fold(f"{base} (Remix)"))
        return stems

    def _index_music_files(self) -> Dict[str, Path]:
        """Map folded file stems to paths for every audio file in MUSIC_DIR."""
        return {
            self._fold(path.stem): path
            for path in self.MUSIC_DIR.rglob("*")
            if path.suffix.lower() in self.AUDIO_EXTENSIONS and not path.name.startswith(".")
        }

    def _describe_local_copy(self, issue: SongIssue, music_files: Dict[str, Path]) -> str:
        """Say whether an unplayable song has a local replacement, and what to do next."""
        title, artist = self._fold(issue.name), self._fold(issue.artist)
        if not title:
            return "song details unavailable from Spotify"

        # A local entry without an artist can only be matched by title, so call it possible
        exact: List[str] = []
        possible: List[str] = []
        for playlist in self.playlist_data:
            if self._is_removed_playlist(playlist.name):
                continue
            for ref in playlist.track_refs:
                if not ref.is_local or self._fold(ref.name) != title:
                    continue
                ref_artist = self._fold(ref.artist)
                if ref_artist and ref_artist == artist:
                    exact.append(playlist.name)
                elif not ref_artist or not artist:
                    possible.append(playlist.name)
        if exact:
            names = ", ".join(dict.fromkeys(exact))
            return f"local copy already in {names}; remove the blocked version"
        if possible:
            names = ", ".join(dict.fromkeys(possible))
            return f"possible local copy (same title) in {names}"

        path = music_files.get(title + artist) if artist else None
        if path:
            return (
                f"local file available ({path.relative_to(self.MUSIC_DIR)}); "
                "add it in the Spotify app"
            )
        # These names leave out the artist (and which remix), so the match is unconfirmed
        for stem in self._mp3_helper_stems(issue.name):
            path = music_files.get(stem)
            if path:
                return (
                    f"possible local file ({path.relative_to(self.MUSIC_DIR)}); "
                    "if it is the right song, add it in the Spotify app"
                )
        if not music_files:
            return f"no local copy in playlists ({self.MUSIC_DIR} not checked)"
        return "no local copy found"

    def report_song_issues(self) -> None:
        """Log one warning per song, combining every problem found during the run."""
        if not self._song_issues:
            self.cab.log("SPOTIFY - No song issues found", level="info")
            return

        has_unplayable = any(issue.unplayable_in for issue in self._song_issues.values())
        music_files = self._index_music_files() if has_unplayable else {}

        for issue in self._song_issues.values():
            label = f"'{issue.name or '(unknown)'}'"
            if issue.artist:
                label += f" by {issue.artist}"
            if issue.is_local:
                label += " (local file)"
            elif issue.url:
                label += f" ({issue.url})"

            status: List[str] = []
            if issue.unplayable_in:
                status.append(
                    f"unplayable in {self.MARKET} ({issue.unplayable_reason}), "
                    f"listed in {', '.join(issue.unplayable_in)}"
                )
                status.append(self._describe_local_copy(issue, music_files))
            status.extend(issue.problems)
            self.cab.log(f"SPOTIFY - {label}: {'; '.join(status)}", level="warning")

        self.cab.log(
            f"SPOTIFY - Found issues with {len(self._song_issues)} song(s)", level="info"
        )
        self._song_issues.clear()

    def _report_unplayable_track(
        self,
        playlist_name: str,
        track: Optional[Dict] = None,
        reason: str = "unplayable",
    ) -> None:
        """Record a track that is unplayable in the configured market.

        The Removed playlist is skipped: unplayable tracks there are expected.
        """
        if self._is_removed_playlist(playlist_name):
            return
        if track:
            artist = ""
            artists = track.get("artists") or []
            if artists:
                artist = artists[0].get("name") or ""
            name = track.get("name") or "(unknown)"
            external_urls = track.get("external_urls") or {}
            url = external_urls.get("spotify") or track.get("uri") or track.get("id") or ""
            restrictions = track.get("restrictions") or {}
            restriction_reason = restrictions.get("reason")
            detail = reason
            if restriction_reason:
                detail = f"{reason}; restrictions.reason={restriction_reason}"
            issue = self._song_issue(url or name, track.get("name") or "", artist)
            issue.unplayable_reason = (
                f"{restriction_reason} restriction" if restriction_reason else reason
            )
            record = {
                "playlist": playlist_name,
                "name": name,
                "artist": artist,
                "url": url,
                "reason": detail,
            }
        else:
            # No song details to merge on, so group these by playlist
            issue = self._song_issue(f"null:{playlist_name}")
            issue.url = ""
            issue.unplayable_reason = reason
            record = {
                "playlist": playlist_name,
                "name": "",
                "artist": "",
                "url": "",
                "reason": reason,
            }

        if playlist_name not in issue.unplayable_in:
            issue.unplayable_in.append(playlist_name)
        self._unplayable_tracks.append(record)

    def _check_duplicates(
        self,
        tracks: List[str],
        playlist_name: str,
        playlist_id: str,
        track_refs: Optional[List[PlaylistTrackRef]] = None,
    ):
        """Check for duplicate tracks within a playlist.

        Catalog tracks are compared by Spotify URL/ID and auto-deduped when possible.
        Local files are compared by title + artist + album and only flagged (API cannot
        add/remove local URIs by id).
        """
        refs = track_refs or []

        # Local duplicates: exact title + artist + album
        local_groups: Dict[Tuple[str, str, str], List[PlaylistTrackRef]] = {}
        for ref in refs:
            if not ref.is_local:
                continue
            identity = self._local_identity(ref.name, ref.artist, ref.album)
            local_groups.setdefault(identity, []).append(ref)
        for identity, group in local_groups.items():
            if len(group) > 1:
                self._add_song_problem(
                    group[0], f"appears {len(group)} times in {playlist_name}"
                )

        # Catalog duplicates: URL / track ID
        track_ids = []
        url_to_id_map = {}  # Map track_id -> first URL seen (for logging)
        for url in tracks:
            track_id = self._extract_track_id(url)
            if not track_id:
                continue
            track_ids.append(track_id)
            if track_id not in url_to_id_map:
                url_to_id_map[track_id] = url

        track_counts = Counter(track_ids)
        duplicates = {track_id: count for track_id, count in track_counts.items() if count > 1}

        if not duplicates:
            return

        refs_by_id = {self._extract_track_id(ref.key): ref for ref in refs if not ref.is_local}

        def flag_duplicate(track_id: str, count: int, error: str) -> None:
            url = url_to_id_map.get(track_id, track_id)
            ref = refs_by_id.get(track_id) or PlaylistTrackRef(url, "", "", "")
            self._add_song_problem(
                ref, f"appears {count} times in {playlist_name} (removal failed: {error})"
            )

        oauth_client = None
        try:
            oauth_client = self._initialize_oauth_client()
        except SpotifyReauthorizationRequired:
            raise
        except Exception as e:
            self.cab.log(
                f"SPOTIFY - Failed to initialize OAuth client for duplicate "
                f"removal in {playlist_name}: {str(e)}",
                level="warning",
            )
            for track_id, count in duplicates.items():
                flag_duplicate(track_id, count, "no Spotify login")
            return

        for track_id, count in duplicates.items():
            url = url_to_id_map.get(track_id, track_id)
            try:
                self._retry_api_call(
                    lambda tid=track_id: oauth_client.playlist_remove_all_occurrences_of_items(
                        playlist_id, [tid]
                    ),
                    operation_name=f"Remove duplicate track from '{playlist_name}'",
                )
                self._retry_api_call(
                    lambda tid=track_id: oauth_client.playlist_add_items(playlist_id, [tid]),
                    operation_name=f"Re-add track to '{playlist_name}'",
                )
                self.cab.log(
                    f"SPOTIFY - Removed {count - 1} duplicate(s) of {url} from {playlist_name}",
                    level="info",
                )
            except Exception as e:
                flag_duplicate(track_id, count, str(e))

    def _process_tracks(
        self, tracks: Dict, playlist_name: str, playlist_index: int, total_tracks: int
    ) -> List[PlaylistTrackRef]:
        """Process tracks from a playlist and return track refs.

        Note: Classification is deferred to allow batching across all pages.
        Tracks needing classification are collected in self._pending_classifications.
        Local files are included (via URI) so genre/duplicate checks can see them.
        """
        track_refs: List[PlaylistTrackRef] = []

        for _, item in enumerate(tracks["items"]):
            track = item["track"]
            if not track:
                # Spotify returns null track when the item is fully unavailable
                self._report_unplayable_track(
                    playlist_name, track=None, reason="null track entry"
                )
                continue

            # market=US replaces available_markets with is_playable (track relinking).
            # Only treat explicit False as unplayable to avoid false positives.
            is_local = bool(track.get("is_local"))
            if not is_local and track.get("is_playable") is False:
                self._report_unplayable_track(
                    playlist_name, track=track, reason="is_playable=false"
                )

            artists = track.get("artists") or []
            artist_name = artists[0].get("name", "") if artists else ""
            track_name = track.get("name") or ""
            album_obj = track.get("album") or {}
            album_name = album_obj.get("name") or ""
            if is_local:
                track_key = track.get("uri") or (
                    "local:"
                    + "|".join(self._local_identity(track_name, artist_name, album_name))
                )
            else:
                track_key = (track.get("external_urls") or {}).get("spotify") or ""
                if not track_key:
                    continue

            track_refs.append(
                PlaylistTrackRef(
                    key=track_key,
                    name=track_name,
                    artist=artist_name,
                    album=album_name,
                    is_local=is_local,
                )
            )

            if playlist_index == 0:  # Main playlist
                added_at = item.get("added_at")
                spotify_url = "" if is_local else track_key
                cache_key = (
                    spotify_url
                    if spotify_url
                    else self._local_genre_key(track_name, artist_name, album_name)
                )
                genre = self._genre_cache.get(cache_key)

                track_obj = Track.from_spotify_track(
                    len(self.main_tracks) + 1, track, added_at, genre=genre
                )
                self.main_tracks.append(track_obj)

                # Queue for ChatGPT classification when genre is unknown (includes locals)
                if not genre:
                    self._pending_classifications.append((track_obj, cache_key))

                release_date = album_obj.get("release_date")
                if release_date:
                    try:
                        year = int(str(release_date).split("-", maxsplit=1)[0])
                        self.song_years.append(year)
                    except ValueError:
                        self.cab.log(
                            f"SPOTIFY - Invalid release date format for track: {track_name}",
                            level="debug",
                        )

                print(f"Processed {len(self.main_tracks)} of {total_tracks} in {playlist_name}")

        return track_refs

    def _process_pending_classifications(self):
        """Process all tracks that need classification, using batching when possible.

        Chunks large batches into smaller groups to avoid token limits.
        """
        if not hasattr(self, "_pending_classifications") or not self._pending_classifications:
            return

        tracks_needing_classification = self._pending_classifications
        self._pending_classifications = []  # Clear the list

        # Extract Track objects from tuples for batch processing
        tracks_to_classify = [track_obj for track_obj, _ in tracks_needing_classification]
        self._classify_tracks_batch_or_individual(tracks_to_classify, "classification")

    def spotify_log(self, message, level="info", log_folder_path=None, log_name=None):
        """
        Wrapper function for cab.log that uses cabinet path structure for Spotify logs.
        """
        today = datetime.date.today()
        if log_folder_path is None:
            log_base_path = self.cab.get("path", "log") or "~/.cabinet/log"
            log_folder_path = os.path.join(log_base_path, str(today))
        if log_name is None:
            log_name = f"LOG_SPOTIFY_{today}"
        self.cab.log(message, level=level, log_folder_path=log_folder_path, log_name=log_name)

    def _validate_and_retry_genres(self):
        """Validate genres; ChatGPT only for tracks not already in a genre playlist."""
        tracks_missing_genre = []
        tracks_invalid_genre = []

        for track in self.main_tracks:
            membership = self._find_genre_playlists_for_track(track)
            if membership:
                # Already categorized in Spotify — do not ask AI to "correct" it
                if len(membership) == 1 and membership[0] in self.VALID_GENRES:
                    track.genre = membership[0]
                    self._genre_cache[self._genre_cache_key(track)] = membership[0]
                continue

            if not track.genre:
                tracks_missing_genre.append(track)
            elif track.genre not in self.VALID_GENRES:
                tracks_invalid_genre.append(track)

        # Process missing genres (catalog and local — both classified by artist/title)
        if tracks_missing_genre:
            self.cab.log(
                f"SPOTIFY - Found {len(tracks_missing_genre)} tracks missing "
                f"genre (not in any genre playlist), classifying with ChatGPT",
                level="info",
            )

            tracks_needing_api_call = []
            for track in tracks_missing_genre:
                cache_key = self._genre_cache_key(track)
                genre = self._genre_cache.get(cache_key)
                if genre and genre in self.VALID_GENRES:
                    track.genre = genre
                    self.cab.log(
                        f"SPOTIFY - Found cached genre for '{track.name}' "
                        f"by {track.artist}: '{genre}'",
                        level="debug",
                    )
                else:
                    tracks_needing_api_call.append(track)

            self._classify_tracks_batch_or_individual(
                tracks_needing_api_call, "missing genres", "info"
            )

        # Process invalid genres (only when not already in a genre playlist)
        if tracks_invalid_genre:
            self.cab.log(
                f"SPOTIFY - Found {len(tracks_invalid_genre)} tracks with "
                f"invalid genres, retrying classification",
                level="warning",
            )
            self._classify_tracks_batch_or_individual(
                tracks_invalid_genre, "invalid genres", "info"
            )

        # Final validation
        still_missing = [
            t for t in self.main_tracks if not t.genre or t.genre not in self.VALID_GENRES
        ]
        # Tracks in multiple genre playlists may intentionally lack a single genre
        still_missing = [
            t for t in still_missing if not self._find_genre_playlists_for_track(t)
        ]
        if still_missing:
            track_list = ", ".join([f"'{t.name}' by {t.artist}" for t in still_missing[:5]])
            if len(still_missing) > 5:
                track_list += f" (and {len(still_missing) - 5} more)"
            self.cab.log(
                f"SPOTIFY - Warning: {len(still_missing)} tracks still missing "
                f"valid genres after retry: {track_list}",
                level="warning",
            )
        else:
            self.cab.log("SPOTIFY - All tracks have valid genres", level="info")

    def analyze_playlists(self):
        """Main method to analyze all configured playlists."""
        # Load genre cache from existing JSON before processing
        self._load_genre_cache_from_json()

        playlists = self._get_playlists()
        if not playlists or len(playlists) < 2:
            self.cab.log("SPOTIFY - Insufficient playlist configuration", level="error")
            raise ValueError("At least two playlists must be configured")

        for index, item in enumerate(playlists):
            parsed = self._parse_playlist_config(item)
            if not parsed:
                continue

            playlist_id, playlist_name = parsed
            self.cab.log(f"SPOTIFY - Processing playlist: {playlist_name}")

            playlist_data = self._get_playlist(playlist_id)
            if not playlist_data:
                continue

            tracks = playlist_data["tracks"]
            total_tracks = tracks["total"]

            if index == 0:
                self.cab.put("spotipy", "total_tracks", total_tracks)

            playlist_refs: List[PlaylistTrackRef] = []
            while True:
                if not tracks:
                    self.cab.log("SPOTIFY - No tracks found in playlist", level="warning")
                    break
                playlist_refs.extend(
                    self._process_tracks(tracks, playlist_name, index, total_tracks)
                )
                if not tracks["next"]:
                    break
                tracks = self._retry_api_call(
                    lambda t=tracks: self.spotify_client.next(t),
                    operation_name=f"Fetch next page for playlist {playlist_name}",
                )

            playlist_tracks = [ref.key for ref in playlist_refs]

            # Check for duplicates in the playlist and remove them
            self._check_duplicates(
                playlist_tracks, playlist_name, playlist_id, track_refs=playlist_refs
            )

            self.playlist_data.append(
                PlaylistData(
                    name=playlist_name,
                    tracks=playlist_tracks,
                    playlist_id=playlist_id,
                    track_refs=playlist_refs,
                )
            )

        # Prefer genre-playlist membership over cached/AI genres, then classify
        # only tracks that are not already in a genre playlist.
        self._assign_genres_from_playlists()
        self._pending_classifications = [
            (track_obj, key)
            for track_obj, key in self._pending_classifications
            if not track_obj.genre or track_obj.genre not in self.VALID_GENRES
        ]
        self._process_pending_classifications()

        # Validate and retry genres for tracks still missing a genre
        self._validate_and_retry_genres()

        unplayable_count = len(self._unplayable_tracks)
        if unplayable_count:
            self.cab.log(
                f"SPOTIFY - Found {unplayable_count} unplayable playlist entries "
                f"in market={self.MARKET}",
                level="info",
            )
        else:
            self.cab.log(
                f"SPOTIFY - No unplayable tracks found in market={self.MARKET}",
                level="info",
            )

        self._save_data()
        self._update_statistics()

    def _primary_playlist_name(self) -> str:
        """First configured playlist label (Tyler Radio in the usual setup)."""
        playlists = self._get_playlists()
        if playlists and isinstance(playlists[0], str) and "," in playlists[0]:
            return playlists[0].split(",", 1)[1].strip() or "Tyler Radio"
        return "Tyler Radio"

    def _dedupe_unplayable_tracks(self) -> List[Dict[str, Any]]:
        """Collapse unplayable records for the primary playlist only (Tyler Radio).

        Other playlists are still covered by ``report_song_issues``, but
        ``spotify unplayable.json`` is scoped to the main library playlist.
        """
        primary = self._primary_playlist_name()
        by_key: Dict[str, Dict[str, Any]] = {}
        for record in self._unplayable_tracks:
            playlist = record.get("playlist") or ""
            if playlist != primary:
                continue
            url = (record.get("url") or "").strip()
            name = record.get("name") or ""
            artist = record.get("artist") or ""
            key = url or f"{name}\0{artist}"
            existing = by_key.get(key)
            if existing is None:
                by_key[key] = {
                    "name": name,
                    "artist": artist,
                    "url": url,
                    "reason": record.get("reason") or "",
                    "playlists": [playlist] if playlist else [],
                }
                continue
            reason = record.get("reason") or ""
            if reason and reason not in (existing.get("reason") or ""):
                existing["reason"] = (
                    f"{existing['reason']}; {reason}" if existing.get("reason") else reason
                )
        return list(by_key.values())

    def _save_data(self):
        """Save processed track data to JSON file."""
        # Use existing path if already set by prepare_git_repo
        if self.log_path is None:
            log_path: str = self.cab.get("path", "log") or str(Path.home())
            self.log_path = Path(log_path)

        output_path = self.log_path
        output_path.mkdir(parents=True, exist_ok=True)

        output_file = output_path / "spotify songs.json"
        track_data = [asdict(track) for track in self.main_tracks]

        # Gracefully update existing file or create new one
        with open(output_file, "w", encoding="utf-8") as f:
            json.dump(track_data, f, indent=2, ensure_ascii=False)

        self.cab.log(f"SPOTIFY - Saved track data to {output_file}")

        unplayable_file = output_path / "spotify unplayable.json"
        unplayable_data = self._dedupe_unplayable_tracks()
        with open(unplayable_file, "w", encoding="utf-8") as f:
            json.dump(unplayable_data, f, indent=2, ensure_ascii=False)
        self.cab.log(
            f"SPOTIFY - Saved {len(unplayable_data)} unplayable track(s) to {unplayable_file}"
        )

    def _load_genre_cache_from_json(self, json_file: Optional[Path] = None) -> None:
        """Load genre cache from existing JSON file.

        Args:
            json_file: Path to JSON file. If None, uses default location.
        """
        if json_file is None:
            if self.log_path is None:
                log_path: str = self.cab.get("path", "log") or str(Path.home())
                self.log_path = Path(log_path)
            json_file = self.log_path / "spotify songs.json"
        else:
            json_file = Path(json_file)

        if not json_file.exists():
            self.cab.log(
                f"SPOTIFY - JSON file not found for genre cache: {json_file}",
                level="debug",
            )
            return

        try:
            with open(json_file, "r", encoding="utf-8") as f:
                track_data = json.load(f)

            # Build cache: spotify_url / local key -> genre
            # Skip "Error" genres so they get retried.
            # Old JSON rows for local files lacked is_local and were hard-defaulted to Pop —
            # do not cache those Pop values so they get real ChatGPT classification once.
            for track_dict in track_data:
                spotify_url = track_dict.get("spotify_url", "") or ""
                genre = track_dict.get("genre")
                if not genre or genre == "Error":
                    continue
                if spotify_url:
                    self._genre_cache[spotify_url] = genre
                    continue
                is_local = track_dict.get("is_local")
                if is_local is True:
                    artist = track_dict.get("artist", "")
                    name = track_dict.get("name", "")
                    album = track_dict.get("album", "")
                    self._genre_cache[self._local_genre_key(name, artist, album)] = genre

            self.cab.log(f"SPOTIFY - Loaded {len(self._genre_cache)} genres from cache")

        except json.JSONDecodeError as e:
            self.cab.log(f"SPOTIFY - Invalid JSON when loading genre cache: {e}", level="warning")
        except Exception as e:
            self.cab.log(f"SPOTIFY - Error loading genre cache: {e}", level="warning")

    def _load_tracks_from_json(self, json_file: Optional[str] = None) -> None:
        """Load tracks from existing JSON file into main_tracks.

        Args:
            json_file: Path to JSON file. If None, uses default location.
        """
        if json_file is None:
            # Use same path logic as _save_data
            if self.log_path is None:
                log_path: str = self.cab.get("path", "log") or str(Path.home())
                self.log_path = Path(log_path)
            json_file = self.log_path / "spotify songs.json"
        else:
            json_file = Path(json_file)

        if not json_file.exists():
            self.cab.log(f"SPOTIFY - JSON file not found: {json_file}", level="error")
            raise FileNotFoundError(f"JSON file not found: {json_file}")

        self.cab.log(f"SPOTIFY - Loading tracks from {json_file}")

        try:
            with open(json_file, "r", encoding="utf-8") as f:
                track_data = json.load(f)

            # Convert dicts back to Track objects
            self.main_tracks = []
            for track_dict in track_data:
                spotify_url = track_dict.get("spotify_url", "") or ""
                is_local = track_dict.get("is_local")
                if is_local is None:
                    is_local = not bool(spotify_url)
                track = Track(
                    index=track_dict.get("index", 0),
                    artist=track_dict.get("artist", ""),
                    name=track_dict.get("name", ""),
                    release_date=track_dict.get("release_date", ""),
                    spotify_url=spotify_url,
                    added_at=track_dict.get("added_at"),
                    genre=track_dict.get("genre"),
                    is_local=bool(is_local),
                    album=track_dict.get("album", "") or "",
                    local_uri=track_dict.get("local_uri", "") or "",
                )
                self.main_tracks.append(track)

            self.cab.log(f"SPOTIFY - Loaded {len(self.main_tracks)} tracks from JSON")

        except json.JSONDecodeError as e:
            self.cab.log(f"SPOTIFY - Invalid JSON in {json_file}: {e}", level="error")
            raise
        except Exception as e:
            self.cab.log(f"SPOTIFY - Error loading JSON: {e}", level="error")
            raise

    def _update_statistics(self):
        """Update and log statistics about the analyzed tracks."""
        if self.song_years:
            avg_year = mean(self.song_years)
            self.cab.put("spotipy", "average_year", avg_year)

            log_path = Path(self.cab.get("path", "log") or str(Path.home()))
            log_entry = f"{datetime.datetime.now().strftime('%Y-%m-%d')},{avg_year}"

            self.spotify_log(
                log_entry,
                log_name="SPOTIPY_AVERAGE_YEAR_LOG",
                log_folder_path=str(log_path),
            )

    def validate_playlists(self):
        """Validate playlist contents according to business rules."""
        self._validate_playlist_inclusion()
        self._validate_removed_tracks()
        self._check_local_duplicates_across_playlists()
        self._validate_genre_assignments()

    def _validate_playlist_inclusion(self):
        """Verify that tracks from each genre playlist are in the main playlist."""
        main_playlist = self.playlist_data[0]
        for playlist in self.playlist_data[1:8]:  # Last 25 + genre playlists
            self._check_playlist_subset(playlist, main_playlist)

    def _validate_removed_tracks(self):
        """Verify that removed tracks are not in the main playlist."""
        if len(self.playlist_data) > 8:
            self._check_playlist_exclusion(self.playlist_data[8], self.playlist_data[0])

    def _local_ref_matches_track(self, track: Track, ref: PlaylistTrackRef) -> bool:
        """True if a local playlist ref is the same song as track.

        Prefer URI, then title+artist+album. If artist/album is missing on either
        side (common for locals), fall back to title match with compatible artist.
        """
        if not ref.is_local:
            return False
        if track.local_uri and ref.key and track.local_uri == ref.key:
            return True
        if self._local_identity(track.name, track.artist, track.album) == self._local_identity(
            ref.name, ref.artist, ref.album
        ):
            return True

        title = self._normalize_field(track.name)
        if not title or title != self._normalize_field(ref.name):
            return False

        track_artist = self._normalize_field(track.artist)
        ref_artist = self._normalize_field(ref.artist)
        if track_artist and ref_artist and track_artist != ref_artist:
            return False

        track_album = self._normalize_field(track.album)
        ref_album = self._normalize_field(ref.album)
        if track_album and ref_album and track_album != ref_album:
            return False

        return True

    def _local_ref_in_playlist(self, track: Track, playlist: PlaylistData) -> bool:
        """True if playlist has a local entry matching this track."""
        if track.local_uri and track.local_uri in playlist.tracks:
            return True
        for ref in playlist.track_refs:
            if self._local_ref_matches_track(track, ref):
                return True
        return False

    def _genre_playlists(self) -> List[PlaylistData]:
        """Configured genre playlists (indices 2–7), or empty if not loaded."""
        if len(self.playlist_data) < 8:
            return []
        return self.playlist_data[2:8]

    def _find_genre_playlists_for_track(self, track: Track) -> List[str]:
        """Genre playlist names that already contain this track.

        Exactly one membership means the track is categorized (any genre is fine).
        """
        names: List[str] = []
        for playlist in self._genre_playlists():
            if track.is_local or not track.spotify_url:
                if self._local_ref_in_playlist(track, playlist):
                    names.append(playlist.name)
            elif track.spotify_url in playlist.tracks:
                names.append(playlist.name)
        return names

    def _assign_genres_from_playlists(self) -> None:
        """Set genre from existing genre-playlist membership (beats ChatGPT/cache).

        ChatGPT is only for tracks that are not in any genre playlist yet.
        """
        assigned = 0
        for track in self.main_tracks:
            membership = self._find_genre_playlists_for_track(track)
            if len(membership) == 1 and membership[0] in self.VALID_GENRES:
                genre = membership[0]
                if track.genre != genre:
                    self.cab.log(
                        f"SPOTIFY - Using playlist genre '{genre}' for "
                        f"'{track.name}' by {track.artist} "
                        f"(was '{track.genre or 'unset'}')",
                        level="debug",
                    )
                track.genre = genre
                self._genre_cache[self._genre_cache_key(track)] = genre
                assigned += 1
            elif len(membership) > 1:
                # Ambiguous membership — do not let AI pick a "correct" genre
                if track.genre not in membership:
                    track.genre = None
        if assigned:
            self.cab.log(
                f"SPOTIFY - Assigned genre from playlist membership for "
                f"{assigned} track(s)",
                level="info",
            )

    def _check_local_duplicates_across_playlists(self):
        """Flag local files that share title+artist+album across genre playlists."""
        if len(self.playlist_data) < 8:
            return

        genre_playlists = self.playlist_data[2:8]
        by_identity: Dict[Tuple[str, str, str], List[Tuple[str, PlaylistTrackRef]]] = {}
        for playlist in genre_playlists:
            for ref in playlist.track_refs:
                if not ref.is_local:
                    continue
                identity = self._local_identity(ref.name, ref.artist, ref.album)
                by_identity.setdefault(identity, []).append((playlist.name, ref))

        for identity, entries in by_identity.items():
            playlists = sorted({name for name, _ in entries})
            if len(playlists) > 1:
                ref = entries[0][1]
                self._add_song_problem(
                    ref, f"in more than one genre playlist ({', '.join(playlists)})"
                )

    def _add_track_to_playlist(self, playlist_id: str, track_url: str, playlist_name: str) -> bool:
        """Add a track to a playlist.

        Args:
            playlist_id: Spotify playlist ID
            track_url: Spotify track URL
            playlist_name: Playlist name for logging

        Returns:
            True if successful, False otherwise
        """
        track_id = self._extract_track_id(track_url)
        if not track_id:
            self.cab.log(
                f"SPOTIFY - Cannot add track to {playlist_name}: invalid URL {track_url}",
                level="info",
            )
            return False

        try:
            oauth_client = self._initialize_oauth_client()
            self._retry_api_call(
                lambda tid=track_id: oauth_client.playlist_add_items(playlist_id, [tid]),
                operation_name=f"Add track to '{playlist_name}'",
            )
            return True
        except SpotifyReauthorizationRequired:
            raise
        except Exception as e:
            self.cab.log(
                f"SPOTIFY - Failed to add track {track_url} to {playlist_name}: {str(e)}",
                level="info",
            )
            return False

    def _remove_track_from_playlist(
        self, playlist_id: str, track_url: str, playlist_name: str
    ) -> bool:
        """Remove a track from a playlist.

        Args:
            playlist_id: Spotify playlist ID
            track_url: Spotify track URL
            playlist_name: Playlist name for logging

        Returns:
            True if successful, False otherwise
        """
        track_id = self._extract_track_id(track_url)
        if not track_id:
            self.cab.log(
                f"SPOTIFY - Cannot remove track from {playlist_name}: invalid URL {track_url}",
                level="warning",
            )
            return False

        try:
            oauth_client = self._initialize_oauth_client()
            self._retry_api_call(
                lambda: oauth_client.playlist_remove_all_occurrences_of_items(
                    playlist_id, [track_id]
                ),
                operation_name=f"Remove track from '{playlist_name}'",
            )
            return True
        except SpotifyReauthorizationRequired:
            raise
        except Exception as e:
            self.cab.log(
                f"SPOTIFY - Failed to remove track {track_url} from {playlist_name}: {str(e)}",
                level="warning",
            )
            return False

    def _validate_genre_assignments(self):
        """Ensure Tyler Radio tracks that lack a genre playlist get one.

        If a track is already in any genre playlist, that membership is final —
        never compare against an AI genre or warn/move it to a different one.
        ChatGPT genres are only used when the track is in no genre playlist yet
        (catalog: add via API; local: flag only).
        """
        if len(self.playlist_data) < 8:
            self.cab.log(
                "SPOTIFY - Not enough playlists loaded for genre validation",
                level="warning",
            )
            return

        genre_playlists = self.playlist_data[2:8]  # Genre playlists

        genre_to_playlist: Dict[str, PlaylistData] = {}
        for playlist in genre_playlists:
            genre_to_playlist[playlist.name] = playlist

        for track in self.main_tracks:
            membership = self._find_genre_playlists_for_track(track)
            if membership:
                # Already categorized — trust Spotify playlists, never AI-correct
                if len(membership) == 1 and membership[0] in self.VALID_GENRES:
                    track.genre = membership[0]
                    self._genre_cache[self._genre_cache_key(track)] = membership[0]
                continue

            # Not in any genre playlist — need an AI/cache genre to place or flag
            if not track.genre or track.genre not in self.VALID_GENRES:
                continue

            expected_playlist = genre_to_playlist.get(track.genre)
            if not expected_playlist or not expected_playlist.playlist_id:
                self.cab.log(
                    f"SPOTIFY - No playlist found for genre '{track.genre}'",
                    level="warning",
                )
                continue

            # Local files: flag only (API cannot add local URIs)
            if track.is_local or not track.spotify_url:
                self._add_song_problem(
                    PlaylistTrackRef(
                        track.local_uri, track.name, track.artist, track.album, is_local=True
                    ),
                    f"in {self.playlist_data[0].name} but missing from '{track.genre}' "
                    "playlist (add it in the Spotify app)",
                )
                continue

            track_url = track.spotify_url
            if track_url in expected_playlist.tracks:
                continue

            self.cab.log(
                f"SPOTIFY - Adding track {track_url} to '{track.genre}' playlist",
                level="info",
            )
            success = self._add_track_to_playlist(
                expected_playlist.playlist_id, track_url, track.genre
            )
            if success:
                expected_playlist.tracks.append(track_url)
                expected_playlist.track_refs.append(
                    PlaylistTrackRef(
                        key=track_url,
                        name=track.name,
                        artist=track.artist,
                        album=track.album,
                        is_local=False,
                    )
                )
            else:
                self._add_song_problem(
                    PlaylistTrackRef(track_url, track.name, track.artist, track.album),
                    f"could not be added to '{track.genre}' playlist",
                )

    def _check_playlist_subset(self, subset: PlaylistData, superset: PlaylistData):
        """Verify that all tracks in subset appear in superset.

        Catalog tracks are compared by URL. Local files are compared by
        title + artist + album.
        """
        superset_urls = set(
            url for url in superset.tracks if self._extract_track_id(url)
        )
        superset_local = {
            self._local_identity(ref.name, ref.artist, ref.album)
            for ref in superset.track_refs
            if ref.is_local
        }

        refs = subset.track_refs or [
            PlaylistTrackRef(url, "", "", "") for url in subset.tracks
        ]
        for ref in refs:
            if ref.is_local:
                found = self._local_identity(ref.name, ref.artist, ref.album) in superset_local
            else:
                found = ref.key in superset_urls
            if not found:
                self._add_song_problem(ref, f"in {subset.name} but missing from {superset.name}")

    def _check_playlist_exclusion(self, excluded: PlaylistData, main_playlist: PlaylistData):
        """Verify that no tracks from excluded appear in main."""
        present = set(excluded.tracks) & set(main_playlist.tracks)
        refs_by_key = {ref.key: ref for ref in main_playlist.track_refs}
        for key in sorted(present):
            ref = refs_by_key.get(key) or PlaylistTrackRef(key, "", "", "")
            self._add_song_problem(ref, f"in {excluded.name} but still in {main_playlist.name}")

    def _is_git_repo(self, path: Path) -> bool:
        """Check if a path is a Git repository."""
        try:
            result = subprocess.run(
                ["git", "-C", str(path), "rev-parse", "--git-dir"],
                capture_output=True,
                text=True,
                check=False,
            )
            return result.returncode == 0
        except (subprocess.SubprocessError, OSError) as e:
            self.cab.log(f"SPOTIFY - Error checking Git repo: {str(e)}", level="debug")
            return False

    def _get_git_branch(self, path: Path) -> Optional[str]:
        """Get the current Git branch name."""
        try:
            result = subprocess.run(
                ["git", "-C", str(path), "rev-parse", "--abbrev-ref", "HEAD"],
                capture_output=True,
                text=True,
                check=True,
            )
            return result.stdout.strip()
        except subprocess.CalledProcessError as e:
            self.cab.log(f"SPOTIFY - Error getting Git branch: {str(e)}", level="error")
            return None

    def _git_has_changes(self, path: Path) -> bool:
        """Check if Git repository has uncommitted changes."""
        try:
            result = subprocess.run(
                ["git", "-C", str(path), "status", "--porcelain"],
                capture_output=True,
                text=True,
                check=True,
            )
            return bool(result.stdout.strip())
        except subprocess.CalledProcessError as e:
            self.cab.log(f"SPOTIFY - Error checking Git changes: {str(e)}", level="error")
            return False

    def _sync_with_remote(self, path: Path, context: str = "sync") -> None:
        """Sync local repository with remote, handling divergence by resetting main to origin/main.

        Args:
            path: Path to Git repository
            context: Context string for log messages (e.g., "commit", "prepare")

        Raises:
            subprocess.CalledProcessError: If sync fails and we're not on main branch
        """
        # Fetch latest changes first
        subprocess.run(
            ["git", "-C", str(path), "fetch", "origin"],
            capture_output=True,
            text=True,
            check=True,
        )

        # Try fast-forward pull first
        pull_result = subprocess.run(
            ["git", "-C", str(path), "pull", "--ff-only"],
            capture_output=True,
            text=True,
            check=False,
        )

        if pull_result.returncode != 0:
            # If fast-forward fails (divergent branches), reset to origin/main
            # This is safe for a backup repository where we want main to match remote
            current_branch = self._get_git_branch(path)
            if current_branch == "main":
                self.cab.log(
                    f"SPOTIFY - Branches diverged during {context}, "
                    f"resetting main to match origin/main",
                    level="warn",
                )
                subprocess.run(
                    ["git", "-C", str(path), "reset", "--hard", "origin/main"],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.cab.log("SPOTIFY - Reset main branch to match origin/main")
            else:
                # Not on main, can't safely reset - raise the error
                raise subprocess.CalledProcessError(
                    pull_result.returncode, "git pull", pull_result.stderr
                )

    def _git_commit(
        self, path: Path, message: str, skip_pull: bool = False, skip_push: bool = False
    ):
        """Commit changes in Git repository.

        Args:
            path: Path to Git repository
            message: Commit message
            skip_pull: If True, skip pulling before pushing
                (useful for new branches without upstream)
            skip_push: If True, skip pushing (useful when push will be done separately with -u flag)
        """
        try:
            subprocess.run(
                ["git", "-C", str(path), "add", "-A"],
                capture_output=True,
                text=True,
                check=True,
            )
            subprocess.run(
                ["git", "-C", str(path), "commit", "-m", message],
                capture_output=True,
                text=True,
                check=True,
            )
            # Pull latest changes before pushing to avoid conflicts (skip for new branches)
            if not skip_pull:
                # Check if current branch has upstream tracking
                branch_result = subprocess.run(
                    [
                        "git",
                        "-C",
                        str(path),
                        "rev-parse",
                        "--abbrev-ref",
                        "--symbolic-full-name",
                        "@{u}",
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if branch_result.returncode == 0:
                    # Branch has upstream, safe to pull
                    self._sync_with_remote(path, context="commit")
                # If no upstream, skip pull (will be set on push with -u)
            if not skip_push:
                subprocess.run(
                    ["git", "-C", str(path), "push"],
                    capture_output=True,
                    text=True,
                    check=True,
                )
            self.cab.log(f"SPOTIFY - Git commit successful: {message}")
        except subprocess.CalledProcessError as e:
            self.cab.log(f"SPOTIFY - Git commit failed: {e.stderr}", level="error")
            raise

    def prepare_git_repo(self):
        """Prepare Git repository before script execution."""
        log_path: str = self.cab.get("path", "log") or str(Path.home())
        self.log_path = Path(log_path)

        # Check if it's a Git repo
        if not self._is_git_repo(self.log_path):
            self.cab.log(
                f"SPOTIFY - {self.log_path} is not a Git repository",
                level="info",
            )
            return

        self.is_git_repo = True
        self.cab.log(f"SPOTIFY - Git repository detected at {self.log_path}")

        # Check current branch
        current_branch = self._get_git_branch(self.log_path)
        if current_branch is None:
            return

        # If on main branch and there are unsaved changes
        if current_branch == "main" and self._git_has_changes(self.log_path):
            today = datetime.date.today().strftime("%Y-%m-%d")
            hostname = socket.gethostname()
            new_branch = f"{hostname}-unsaved-changes-{today}"

            try:
                # Check if branch already exists
                branch_check = subprocess.run(
                    [
                        "git",
                        "-C",
                        str(self.log_path),
                        "show-ref",
                        "--verify",
                        "--quiet",
                        f"refs/heads/{new_branch}",
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )

                if branch_check.returncode == 0:
                    # Branch exists - stash changes, checkout, then commit on the branch
                    self.cab.log(
                        f"SPOTIFY - Branch {new_branch} already exists. "
                        f"Stashing changes and checking out.",
                        level="info",
                    )
                    # Stash current changes
                    subprocess.run(
                        [
                            "git",
                            "-C",
                            str(self.log_path),
                            "stash",
                            "push",
                            "-m",
                            f"Auto-stash before checkout to {new_branch}",
                        ],
                        capture_output=True,
                        text=True,
                        check=True,
                    )
                    # Checkout to existing branch
                    subprocess.run(
                        [
                            "git",
                            "-C",
                            str(self.log_path),
                            "checkout",
                            new_branch,
                        ],
                        capture_output=True,
                        text=True,
                        check=True,
                    )
                    # Apply stashed changes
                    stash_result = subprocess.run(
                        [
                            "git",
                            "-C",
                            str(self.log_path),
                            "stash",
                            "pop",
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    if stash_result.returncode != 0:
                        self.cab.log(
                            f"SPOTIFY - No stashed changes to apply "
                            f"(or stash conflict): {stash_result.stderr}",
                            level="info",
                        )
                    # Commit changes on the branch
                    if self._git_has_changes(self.log_path):
                        self._git_commit(
                            self.log_path,
                            f"Save unsaved changes from {hostname} on {today}",
                            skip_pull=True,
                            skip_push=True,
                        )
                else:
                    # Branch doesn't exist, create it
                    self.cab.log(
                        f"SPOTIFY - Unsaved changes detected on main branch. "
                        f"Creating branch: {new_branch}",
                        level="info",
                    )
                    subprocess.run(
                        [
                            "git",
                            "-C",
                            str(self.log_path),
                            "checkout",
                            "-b",
                            new_branch,
                        ],
                        capture_output=True,
                        text=True,
                        check=True,
                    )

                    # Commit changes (skip pull and push since this is a new branch
                    # without upstream)
                    # Push will be done separately with -u flag to set upstream
                    self._git_commit(
                        self.log_path,
                        f"Save unsaved changes from {hostname} on {today}",
                        skip_pull=True,
                        skip_push=True,
                    )

                # Push branch
                subprocess.run(
                    [
                        "git",
                        "-C",
                        str(self.log_path),
                        "push",
                        "-u",
                        "origin",
                        new_branch,
                    ],
                    capture_output=True,
                    text=True,
                    check=True,
                )

                self.cab.log(
                    f"SPOTIFY - Pushed unsaved changes to branch: {new_branch}",
                    level="warn",
                )

            except subprocess.CalledProcessError as e:
                self.cab.log(
                    f"SPOTIFY - Failed to save unsaved changes: {e.stderr}",
                    level="error",
                )
                raise

        # Checkout main and pull latest
        try:
            subprocess.run(
                ["git", "-C", str(self.log_path), "checkout", "main"],
                capture_output=True,
                text=True,
                check=True,
            )
            # Sync with remote (handles divergence automatically)
            self._sync_with_remote(self.log_path, context="prepare")
            self.cab.log("SPOTIFY - Checked out main branch and pulled latest changes")
        except subprocess.CalledProcessError as e:
            self.cab.log(
                f"SPOTIFY - Failed to checkout/pull main branch: {e.stderr}",
                level="error",
            )
            raise

    def _cleanup_oauth_port(self):
        """Cleanup function registered with atexit to free OAuth port on script exit."""
        if self._oauth_port:
            self._kill_processes_on_port(self._oauth_port)

    def _check_port_available(self, port: int) -> bool:
        """Check if a port is available."""
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", port))
                return True
        except OSError:
            return False

    def _kill_processes_on_port(self, port: int) -> bool:
        """Kill any processes using the specified port. Returns True if processes were killed."""
        try:
            # Find processes using the port
            result = subprocess.run(
                ["lsof", "-ti", f":{port}"],
                capture_output=True,
                text=True,
                check=False,
            )
            if result.returncode == 0 and result.stdout.strip():
                pids = result.stdout.strip().split("\n")
                killed_any = False
                for pid in pids:
                    pid = pid.strip()
                    if pid and pid.isdigit():
                        try:
                            # Check if it's a spotify_analytics process
                            ps_result = subprocess.run(
                                ["ps", "-p", pid, "-o", "args="],
                                capture_output=True,
                                text=True,
                                check=False,
                            )
                            if "spotify_analytics" in ps_result.stdout:
                                self.cab.log(
                                    f"SPOTIFY - Killing stale process {pid} using port {port}",
                                    level="info",
                                )
                                subprocess.run(
                                    ["kill", pid],
                                    capture_output=True,
                                    text=True,
                                    check=False,
                                )
                                killed_any = True
                        except Exception:
                            pass
                if killed_any:
                    # Wait a moment for the port to be released
                    time.sleep(1)
                    return True
            return False
        except FileNotFoundError:
            # lsof not available, try alternative method
            try:
                result = subprocess.run(
                    ["fuser", f"{port}/tcp"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if result.returncode == 0:
                    # fuser outputs PIDs, kill them
                    pids = result.stdout.strip().split()
                    for pid in pids:
                        if pid.isdigit():
                            subprocess.run(
                                ["kill", pid],
                                capture_output=True,
                                text=True,
                                check=False,
                            )
                    return True
            except FileNotFoundError:
                pass
            return False
        except Exception as e:
            self.cab.log(
                f"SPOTIFY - Error checking/killing processes on port {port}: {e}",
                level="debug",
            )
            return False

    @staticmethod
    def _is_invalid_grant_error(exc: Exception) -> bool:
        """Return True if the exception indicates an expired or revoked refresh token."""
        if isinstance(exc, SpotifyReauthorizationRequired):
            return True
        error_str = str(exc).lower()
        return "invalid_grant" in error_str or (
            isinstance(exc, SpotifyOauthError) and "invalid_grant" in error_str
        )

    def _is_headless_environment(self) -> bool:
        """Return True when OAuth must use manual URL paste instead of a local browser."""
        headless_env = os.environ.get("SPOTIPY_HEADLESS", "").lower()
        if headless_env in ("1", "true", "yes"):
            return True
        if headless_env in ("0", "false", "no"):
            return False

        open_browser_env = os.environ.get("SPOTIPY_OPEN_BROWSER", "").lower()
        if open_browser_env in ("0", "false", "no"):
            return True
        if open_browser_env in ("1", "true", "yes"):
            return False

        if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
            return False

        if os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"):
            return True

        if not sys.stdin.isatty():
            return True

        return False

    def _should_open_browser(self) -> bool:
        """Return True when spotipy should launch a browser or local redirect server."""
        if self._oauth_headless:
            return False
        return not self._is_headless_environment()

    def _require_interactive_terminal(self, action: str) -> bool:
        """Return False and log when stdin is unavailable for headless OAuth paste."""
        if sys.stdin.isatty():
            return True

        self.cab.log(
            f"SPOTIFY - {action} requires an interactive terminal to paste the redirect URL. "
            "SSH into the server and run: main.py --reauthorize",
            level="error",
        )
        return False

    def _log_headless_auth_instructions(self, auth_url: str) -> None:
        """Log instructions for completing OAuth on a headless server."""
        self.cab.log(
            "SPOTIFY - Headless authorization: open this URL in your browser:",
            level="info",
        )
        self.cab.log(auth_url, level="info")
        self.cab.log(
            "SPOTIFY - After authorizing, your browser will redirect to "
            f"{os.environ.get('SPOTIPY_REDIRECT_URI', 'http://127.0.0.1:8888')} "
            "and may show a connection error. Copy the full URL from your browser "
            "address bar and paste it at the prompt below.",
            level="info",
        )
        if sys.stdout.isatty():
            print(
                f"\nOpen this URL in your browser:\n{auth_url}\n\n"
                "After authorizing, paste the full redirect URL below "
                "(the page may not load — that is expected).\n"
            )

    def _prompt_for_redirect_url(self, auth_manager: SpotifyOAuth) -> str:
        """Prompt the user to paste the redirect URL after browser authorization."""
        auth_url = auth_manager.get_authorize_url()
        self._log_headless_auth_instructions(auth_url)

        if sys.stdout.isatty():
            print(
                "\nPaste the full redirect URL from your browser: ",
                end="",
                flush=True,
            )

        response = sys.stdin.readline().strip()
        if not response:
            raise SpotifyOauthError("No redirect URL provided")
        return response

    def _obtain_oauth_access_token(
        self,
        auth_manager: SpotifyOAuth,
        *,
        check_cache: bool = True,
    ) -> str:
        """Obtain an OAuth access token, using manual URL paste when headless."""
        auth_manager.open_browser = self._should_open_browser()

        if check_cache:
            cached = auth_manager.cache_handler.get_cached_token()
            token_info = auth_manager.validate_token(cached)
            if token_info is not None:
                return token_info["access_token"]

        if auth_manager.open_browser:
            token = auth_manager.get_access_token(as_dict=False, check_cache=False)
            if not token:
                raise SpotifyOauthError("No access token returned from Spotify OAuth")
            return token

        redirect_url = self._prompt_for_redirect_url(auth_manager)
        try:
            code = auth_manager.parse_response_code(redirect_url)
        except SpotifyOauthError as e:
            raise SpotifyOauthError(
                "Invalid redirect URL. Paste the full URL from your browser address bar, "
                f"including the 'code' parameter. {e}"
            ) from e

        token = auth_manager.get_access_token(code=code, check_cache=False)
        if not token:
            raise SpotifyOauthError("No access token returned from Spotify OAuth")
        return token

    def _get_oauth_config(self) -> Dict[str, Any]:
        """Load OAuth settings from cabinet and derive cache/port paths."""
        client_id = self.cab.get("spotipy", "client_id")
        client_secret = self.cab.get("spotipy", "client_secret")
        username = self.cab.get("spotipy", "username")

        if not client_id:
            raise ValueError("Spotify client_id is not set in cabinet")
        if not client_secret:
            raise ValueError("Spotify client_secret is not set in cabinet")
        if not username:
            raise ValueError("Spotify username is not set in cabinet")

        redirect_uri = os.environ.get("SPOTIPY_REDIRECT_URI", "http://127.0.0.1:8888")
        port_match = re.search(r":(\d+)", redirect_uri)
        redirect_port = int(port_match.group(1)) if port_match else 8888

        script_dir = Path(__file__).parent.absolute()
        cache_path = str(script_dir / f".cache-{username}")

        return {
            "client_id": client_id,
            "client_secret": client_secret,
            "username": username,
            "redirect_uri": redirect_uri,
            "redirect_port": redirect_port,
            "cache_path": cache_path,
            "scope": "playlist-modify-public playlist-modify-private",
        }

    def _set_oauth_env(self, config: Dict[str, Any]) -> None:
        """Set spotipy environment variables from OAuth config."""
        os.environ["SPOTIPY_CLIENT_ID"] = config["client_id"]
        os.environ["SPOTIPY_CLIENT_SECRET"] = config["client_secret"]
        os.environ["SPOTIPY_REDIRECT_URI"] = config["redirect_uri"]

    def _oauth_cache_exists(self, cache_path: str) -> bool:
        """Return True if the OAuth cache file exists and is non-empty."""
        cache_file = Path(cache_path)
        return cache_file.exists() and cache_file.stat().st_size > 0

    def _discard_oauth_cache(self, cache_path: str) -> None:
        """Remove the OAuth token cache file if it exists."""
        cache_file = Path(cache_path)
        if not cache_file.exists():
            return
        try:
            cache_file.unlink()
            self.cab.log(f"SPOTIFY - Discarded OAuth cache at {cache_path}", level="info")
        except OSError as e:
            self.cab.log(
                f"SPOTIFY - Failed to discard OAuth cache at {cache_path}: {e}",
                level="warning",
            )

    def _handle_invalid_grant(self) -> None:
        """Discard stale OAuth tokens and require interactive reauthorization."""
        config = self._get_oauth_config()
        self._discard_oauth_cache(config["cache_path"])
        self._oauth_client = None
        self.cab.log(REAUTHORIZE_MESSAGE, level="error")
        raise SpotifyReauthorizationRequired(REAUTHORIZE_MESSAGE)

    def _prepare_oauth_port(self, redirect_port: int) -> None:
        """Ensure the OAuth redirect port is available, killing stale processes if needed."""
        self._oauth_port = redirect_port

        if self._check_port_available(redirect_port):
            return

        self.cab.log(
            f"SPOTIFY - Port {redirect_port} is already in use. "
            "Attempting to kill stale spotify_analytics processes...",
            level="info",
        )
        killed = self._kill_processes_on_port(redirect_port)
        if killed:
            self.cab.log(
                f"SPOTIFY - Killed stale processes. Port {redirect_port} should now be available.",
                level="info",
            )
            return

        self.cab.log(
            f"SPOTIFY - Could not kill processes on port {redirect_port}. "
            "If OAuth fails, manually kill processes with: "
            f"lsof -ti:{redirect_port} | xargs kill",
            level="warning",
        )

    def _create_oauth_auth_manager(
        self,
        config: Dict[str, Any],
        *,
        open_browser: bool,
        show_dialog: bool,
    ) -> SpotifyOAuth:
        """Create a SpotifyOAuth manager with the given browser behavior."""
        return SpotifyOAuth(
            scope=config["scope"],
            redirect_uri=config["redirect_uri"],
            client_id=config["client_id"],
            client_secret=config["client_secret"],
            cache_path=config["cache_path"],
            open_browser=open_browser,
            show_dialog=show_dialog,
        )

    def _validate_oauth_session(
        self,
        auth_manager: SpotifyOAuth,
        *,
        check_cache: bool = True,
    ) -> spotipy.Spotify:
        """Obtain or refresh an access token and return an authenticated Spotify client."""
        try:
            token = self._obtain_oauth_access_token(auth_manager, check_cache=check_cache)
        except Exception as e:  # pylint: disable=broad-except
            if self._is_invalid_grant_error(e):
                self._handle_invalid_grant()
            raise

        if not token:
            raise SpotifyOauthError("No access token returned from Spotify OAuth")

        oauth_client = spotipy.Spotify(auth_manager=auth_manager)
        try:
            oauth_client.current_user()
        except Exception as e:  # pylint: disable=broad-except
            if self._is_invalid_grant_error(e):
                self._handle_invalid_grant()
            raise

        return oauth_client

    def _initialize_oauth_client(self) -> spotipy.Spotify:
        """Initialize Spotify client with OAuth authentication for playlist modifications."""
        if self._oauth_client is not None:
            return self._oauth_client

        redirect_port = 8888
        try:
            config = self._get_oauth_config()
            redirect_port = config["redirect_port"]
            has_cache = self._oauth_cache_exists(config["cache_path"])

            # Cron/headless with no token cache cannot complete OAuth; fail clearly
            # instead of prompting on an empty stdin ("No redirect URL provided").
            if not has_cache and not self._require_interactive_terminal(
                "OAuth authorization"
            ):
                self.cab.log(REAUTHORIZE_MESSAGE, level="error")
                raise SpotifyReauthorizationRequired(REAUTHORIZE_MESSAGE)

            needs_browser_auth = not has_cache and self._should_open_browser()

            if self._should_open_browser():
                self._prepare_oauth_port(redirect_port)

            self._set_oauth_env(config)

            auth_manager = self._create_oauth_auth_manager(
                config,
                open_browser=needs_browser_auth,
                show_dialog=False,
            )
            oauth_client = self._validate_oauth_session(auth_manager)
            self._oauth_client = oauth_client
            return oauth_client

        except SpotifyReauthorizationRequired:
            raise
        except OSError as e:
            error_str = str(e)
            error_code = getattr(e, "errno", None)
            if (
                "Address already in use" in error_str
                or "98" in error_str
                or error_code == errno.EADDRINUSE
            ):
                self.cab.log(
                    f"SPOTIFY - Port conflict detected: {error_str}",
                    level="error",
                )
                self.cab.log(
                    f"SPOTIFY - Port {redirect_port} is already in use. "
                    "This typically happens when:",
                    level="warning",
                )
                self.cab.log(
                    "  1. Another Spotify script instance is running simultaneously",
                    level="warning",
                )
                self.cab.log(
                    "  2. A previous script instance didn't clean up properly",
                    level="warning",
                )
                self.cab.log(
                    f"SPOTIFY - Solution: Wait a few seconds and try again, "
                    f"or run: lsof -ti:{redirect_port} | xargs kill",
                    level="warning",
                )
            raise
        except Exception as e:
            if self._is_invalid_grant_error(e):
                self._handle_invalid_grant()
            self.cab.log(f"SPOTIFY - Failed to initialize OAuth client: {str(e)}", level="error")
            raise

    def reauthorize(self) -> bool:
        """Discard cached OAuth tokens and complete a fresh interactive authorization flow."""
        self._oauth_client = None

        try:
            config = self._get_oauth_config()
        except ValueError as e:
            self.cab.log(f"SPOTIFY - Reauthorization failed: {e}", level="error")
            return False

        cache_path = config["cache_path"]
        redirect_port = config["redirect_port"]

        self.cab.log("SPOTIFY - Starting Spotify reauthorization flow", level="info")
        self.cab.log(
            f"SPOTIFY - Using redirect URI {config['redirect_uri']} "
            f"(must match Spotify app settings)",
            level="info",
        )
        self._discard_oauth_cache(cache_path)

        if not self._require_interactive_terminal("Reauthorization"):
            return False

        try:
            use_browser = self._should_open_browser()

            if use_browser:
                self._prepare_oauth_port(redirect_port)
                if not self._check_port_available(redirect_port):
                    self.cab.log(
                        f"SPOTIFY - Reauthorization failed: port {redirect_port} is still in use. "
                        f"Stop the conflicting process or run: "
                        f"lsof -ti:{redirect_port} | xargs kill",
                        level="error",
                    )
                    return False

            self._set_oauth_env(config)
            auth_manager = self._create_oauth_auth_manager(
                config,
                open_browser=use_browser,
                show_dialog=True,
            )

            if use_browser:
                self.cab.log(
                    "SPOTIFY - Opening browser for Spotify sign-in. "
                    "Complete authorization in the browser window.",
                    level="info",
                )
            else:
                self.cab.log(
                    "SPOTIFY - Running headless reauthorization "
                    "(manual URL paste required)",
                    level="info",
                )

            oauth_client = self._validate_oauth_session(auth_manager, check_cache=False)
            user = oauth_client.current_user()
            display_name = user.get("display_name") or config["username"]
            self._oauth_client = oauth_client
            self.cab.log(f"SPOTIFY - Reauthorization successful for {display_name}", level="info")
            return True

        except SpotifyReauthorizationRequired:
            return False
        except OSError as e:
            error_str = str(e)
            error_code = getattr(e, "errno", None)
            if (
                "Address already in use" in error_str
                or "98" in error_str
                or error_code == errno.EADDRINUSE
            ):
                self.cab.log(
                    f"SPOTIFY - Reauthorization failed: port {redirect_port} is in use ({e})",
                    level="error",
                )
            else:
                self.cab.log(f"SPOTIFY - Reauthorization failed: {e}", level="error")
            self._discard_oauth_cache(cache_path)
            return False
        except SpotifyOauthError as e:
            self._discard_oauth_cache(cache_path)
            if self._is_invalid_grant_error(e):
                self.cab.log(REAUTHORIZE_MESSAGE, level="error")
            else:
                self.cab.log(
                    f"SPOTIFY - Reauthorization failed during OAuth: {e}. "
                    "Verify redirect URI and app credentials in the Spotify dashboard.",
                    level="error",
                )
            return False
        except Exception as e:  # pylint: disable=broad-except
            self._discard_oauth_cache(cache_path)
            self.cab.log(f"SPOTIFY - Reauthorization failed: {e}", level="error")
            return False

    def _extract_track_id(self, url: str) -> Optional[str]:
        """Extract track ID from Spotify URL or spotify:track URI."""
        if not url:
            return None
        # https://open.spotify.com/track/TRACK_ID or spotify:track:TRACK_ID
        match = re.search(r"(?:track/|spotify:track:)([a-zA-Z0-9]+)", url)
        return match.group(1) if match else None

    def _record_last_success(self) -> str:
        """Record successful Last 25 Added update timestamp in cabinet.

        Returns:
            The timestamp string written to spotipy.last_success (YYYY-MM-DD HH:mm).
        """
        timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
        self.cab.put("spotipy", "last_success", timestamp)
        self.cab.log(f"SPOTIFY - Recorded last_success={timestamp}")
        return timestamp

    def update_last_25_added_playlist(self):
        """Update the 'Last 25 Added' playlist with the 25 most recently added tracks.

        Returns:
            bool: True if playlist was successfully updated, False otherwise.
        """
        if not self.main_tracks:
            self.cab.log(
                "SPOTIFY - No tracks available to update Last 25 Added playlist",
                level="error",
            )
            return False

        # Get playlist configuration (uses cached value if available)
        playlists = self._get_playlists()
        if not playlists or len(playlists) < 2:
            self.cab.log("SPOTIFY - Last 25 Added playlist not configured", level="error")
            return False

        # Get playlist[1] which should be the "Last 25 Added" playlist
        parsed = self._parse_playlist_config(playlists[1])
        if not parsed:
            self.cab.log(
                "SPOTIFY - Invalid playlist configuration for Last 25 Added",
                level="error",
            )
            return False

        playlist_id, playlist_name = parsed
        self.cab.log(f"SPOTIFY - Updating '{playlist_name}' with 25 most recently added tracks")

        # Filter tracks that have added_at timestamps and valid Spotify URLs
        # Note: Local files (empty spotify_url) cannot be added via API and are excluded
        local_file_count = sum(
            1 for track in self.main_tracks if track.added_at and not track.spotify_url
        )
        if local_file_count > 0:
            self.cab.log(
                f"SPOTIFY - Skipping {local_file_count} local file(s) (cannot be added via API)",
                level="info",
            )

        tracks_with_added_at = [
            track for track in self.main_tracks if track.added_at and track.spotify_url
        ]

        if not tracks_with_added_at:
            self.cab.log("SPOTIFY - No tracks with added_at timestamps found", level="error")
            return False

        # Sort by added_at (most recent first) - parse ISO 8601 timestamps
        def parse_timestamp(timestamp_str: str) -> datetime.datetime:
            try:
                # Handle ISO 8601 format with Z timezone
                return datetime.datetime.fromisoformat(timestamp_str.replace("Z", "+00:00"))
            except ValueError:
                # Fallback for different formats
                return datetime.datetime.min

        tracks_with_added_at.sort(
            key=lambda t: (parse_timestamp(t.added_at) if t.added_at else datetime.datetime.min),
            reverse=True,
        )

        # Get the 25 most recent tracks
        top_25_tracks = tracks_with_added_at[:25]

        # Extract track IDs from URLs
        track_ids = []
        for track in top_25_tracks:
            track_id = self._extract_track_id(track.spotify_url)
            if track_id:
                track_ids.append(track_id)
            else:
                self.cab.log(
                    f"SPOTIFY - Could not extract track ID from URL: {track.spotify_url}",
                    level="warning",
                )

        if not track_ids:
            self.cab.log(
                "SPOTIFY - No valid track IDs found for Last 25 Added playlist",
                level="error",
            )
            return False

        self.cab.log(f"SPOTIFY - Found {len(track_ids)} tracks to add to '{playlist_name}'")

        # Initialize OAuth client for playlist modification
        try:
            oauth_client = self._initialize_oauth_client()

            # Replace all items in the playlist with the new tracks (with retry logic)
            self._retry_api_call(
                lambda tids=track_ids: oauth_client.playlist_replace_items(playlist_id, tids),
                operation_name=f"Update playlist '{playlist_name}'",
            )

            self.cab.log(
                f"SPOTIFY - Successfully updated '{playlist_name}' with {len(track_ids)} tracks"
            )
            self._record_last_success()
            return True

        except SpotifyReauthorizationRequired:
            raise
        except Exception as e:
            self.cab.log(
                f"SPOTIFY - Failed to update Last 25 Added playlist: {str(e)}",
                level="error",
            )
            # Don't raise - allow script to continue even if playlist update fails
            self.cab.log("SPOTIFY - Continuing with remaining operations", level="info")
            return False

    def commit_updated_data(self):
        """Commit the updated spotify songs.json file."""
        if not self.is_git_repo:
            # Double-check if it's a Git repo (in case prepare_git_repo wasn't called)
            if self.log_path and self._is_git_repo(self.log_path):
                self.is_git_repo = True
            else:
                self.cab.log(
                    "SPOTIFY - Not a Git repository, skipping commit",
                    level="info",
                )
                return

        if not self._git_has_changes(self.log_path):
            self.cab.log("SPOTIFY - No changes to commit", level="info")
            return

        today = datetime.date.today().strftime("%Y-%m-%d")
        commit_message = f"Update spotify songs.json for {today}"

        try:
            self._git_commit(self.log_path, commit_message)
            self.cab.log("SPOTIFY - Successfully committed and pushed! 🎉")
        except subprocess.CalledProcessError as e:
            self.cab.log(
                f"SPOTIFY - Failed to commit changes: {str(e)}",
                level="error",
            )
            raise


def main():
    """Main entry point for the script."""
    parser = argparse.ArgumentParser(description="Spotify playlist analysis and backup tool")
    parser.add_argument(
        "--reauthorize",
        action="store_true",
        help=(
            "Discard cached Spotify OAuth tokens and complete a fresh browser sign-in "
            "(required when refresh tokens expire or are revoked). "
            "On headless servers, prints an authorization URL to paste in your browser."
        ),
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help=(
            "Force headless OAuth: print the authorization URL and paste the redirect URL "
            "instead of opening a local browser (also auto-detected over SSH)"
        ),
    )
    parser.add_argument(
        "--update-last-25-only",
        action="store_true",
        help="Only update the 'Last 25 Added' playlist (loads tracks from existing JSON)",
    )
    parser.add_argument(
        "--json-file",
        type=str,
        help=("Path to JSON file (only used with --update-last-25-only " "or --genres-only)"),
    )
    parser.add_argument(
        "--genres-only",
        action="store_true",
        help=(
            "Only update genres for tracks in existing JSON file "
            "(loads, validates/retries genres, saves, commits)"
        ),
    )
    parser.add_argument(
        "--reclassify-genre",
        type=str,
        help=(
            "Reclassify all tracks with the specified genre (e.g., 'Party and EDM'). "
            "Loads from JSON, reclassifies matching tracks, saves, commits."
        ),
    )

    args = parser.parse_args()

    cab = Cabinet()
    analyzer = SpotifyAnalyzer(cab)
    analyzer._oauth_headless = args.headless  # pylint: disable=protected-access

    try:
        if args.reauthorize:
            other_modes = [
                args.update_last_25_only,
                args.genres_only,
                bool(args.reclassify_genre),
            ]
            if any(other_modes):
                cab.log(
                    "SPOTIFY - --reauthorize cannot be combined with other modes",
                    level="error",
                )
                sys.exit(1)

            if not analyzer.reauthorize():
                sys.exit(1)
            sys.exit(0)

        playlist_update_success = False
        if args.reclassify_genre:
            # Reclassify tracks with a specific genre
            target_genre = args.reclassify_genre
            cab.log(f"SPOTIFY - Running in reclassify-genre mode for '{target_genre}'")

            # Validate the genre is valid
            if target_genre not in SpotifyAnalyzer.VALID_GENRES:
                valid_genres_str = ", ".join(SpotifyAnalyzer.VALID_GENRES)
                cab.log(
                    f"SPOTIFY - Invalid genre '{target_genre}'. "
                    f"Valid genres: {valid_genres_str}",
                    level="error",
                )
                sys.exit(1)

            # Prepare Git repository
            analyzer.prepare_git_repo()

            # Load genre cache from existing JSON (to avoid re-classifying other tracks)
            analyzer._load_genre_cache_from_json()  # pylint: disable=protected-access

            # Load tracks from existing JSON file
            analyzer._load_tracks_from_json(args.json_file)  # pylint: disable=protected-access

            # Find tracks with the target genre
            tracks_to_reclassify = [t for t in analyzer.main_tracks if t.genre == target_genre]

            if not tracks_to_reclassify:
                cab.log(
                    f"SPOTIFY - No tracks found with genre '{target_genre}'",
                    level="info",
                )
                sys.exit(0)

            cab.log(
                f"SPOTIFY - Found {len(tracks_to_reclassify)} tracks with genre "
                f"'{target_genre}' to reclassify",
                level="info",
            )

            # Clear their genres and remove from cache so they get reclassified
            for track in tracks_to_reclassify:
                track.genre = None
                cache_key = analyzer._genre_cache_key(track)  # pylint: disable=protected-access
                if cache_key in analyzer._genre_cache:  # pylint: disable=protected-access
                    del analyzer._genre_cache[cache_key]  # pylint: disable=protected-access

            # Reclassify using the existing validation/retry logic
            analyzer._validate_and_retry_genres()  # pylint: disable=protected-access

            # Save updated data
            analyzer._save_data()  # pylint: disable=protected-access

            # Commit updated data
            analyzer.commit_updated_data()

            cab.log(f"SPOTIFY - Reclassification of '{target_genre}' tracks completed successfully")
        elif args.genres_only:
            # Only update genres, skip all playlist processing
            cab.log("SPOTIFY - Running in genres-only mode")

            # Prepare Git repository before starting
            analyzer.prepare_git_repo()

            # Load genre cache from existing JSON
            analyzer._load_genre_cache_from_json()  # pylint: disable=protected-access

            # Load tracks from existing JSON file
            analyzer._load_tracks_from_json(args.json_file)  # pylint: disable=protected-access

            # Validate and retry genres for all tracks
            analyzer._validate_and_retry_genres()  # pylint: disable=protected-access

            # Save updated data
            analyzer._save_data()  # pylint: disable=protected-access

            # Commit updated data
            analyzer.commit_updated_data()

            cab.log("SPOTIFY - Genres-only update completed successfully")
        elif args.update_last_25_only:
            # Only update the playlist, skip all processing
            cab.log("SPOTIFY - Running in update-last-25-only mode")

            # Load tracks from existing JSON file
            analyzer._load_tracks_from_json(args.json_file)  # pylint: disable=protected-access

            # Update the playlist
            playlist_update_success = analyzer.update_last_25_added_playlist()

            if not playlist_update_success:
                cab.log(
                    "SPOTIFY - Playlist update failed in update-last-25-only mode",
                    level="error",
                )
                sys.exit(1)
        else:
            # Full processing mode
            # Prepare Git repository before starting
            analyzer.prepare_git_repo()

            # Run analysis and validation
            try:
                analyzer.analyze_playlists()
                analyzer.validate_playlists()
            finally:
                # Report what was found even if a later step fails
                analyzer.report_song_issues()

            # Update the "Last 25 Added" playlist with most recently added tracks
            playlist_update_success = analyzer.update_last_25_added_playlist()

            if not playlist_update_success:
                cab.log(
                    "SPOTIFY - Playlist update failed, but continuing with commit",
                    level="error",
                )

            # Commit updated data after validation
            analyzer.commit_updated_data()
    except SpotifyReauthorizationRequired:
        sys.exit(1)
    except Exception as e:
        logging.error("Analysis failed: %s", str(e))
        cab.log(f"SPOTIFY - Analysis failed: {str(e)}", level="error")
        raise


if __name__ == "__main__":
    main()
