#!/usr/bin/env python3
"""
Einthusan-Radarr Sync Bridge

Checks Radarr wanted list → searches Einthusan → downloads matches

Usage:
    ./einthusan-radarr-sync.py              # Sync all missing movies
    ./einthusan-radarr-sync.py --dry-run    # Preview what would download
    ./einthusan-radarr-sync.py --lang tamil # Specify language
    ./einthusan-radarr-sync.py --limit 5    # Limit downloads per run

Requires: pip install requests beautifulsoup4
"""

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

import requests


# Configuration - load from environment or .env file
def _load_env() -> None:
    """Load .env file if present."""
    env_file = Path(__file__).parent / ".env"
    if env_file.exists():
        with open(env_file) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, _, value = line.partition("=")
                    # Strip quotes if present
                    value = value.strip().strip('"').strip("'")
                    os.environ.setdefault(key.strip(), value)


_load_env()

RADARR_URL = os.environ.get("RADARR_URL", "http://localhost:7878")
RADARR_API_KEY = os.environ.get("RADARR_API_KEY")
DOWNLOAD_DIR = Path(os.environ.get("DOWNLOAD_DIR", "/mnt/synology/shyamflix-media/movies"))
EINTHUSAN_SCRIPT = Path(__file__).parent / "einthusan-dl"
# Near-miss candidates, kept across runs to judge whether a smarter matcher is needed
BORDERLINE_LOG = Path(
    os.environ.get("BORDERLINE_LOG", Path.home() / "clawd" / "logs" / "einthusan-borderline.jsonl")
)

if not RADARR_API_KEY:
    print("❌ RADARR_API_KEY not set. Create a .env file or export the variable.")
    print("   See .env.example for reference.")
    sys.exit(1)

# Indian languages supported by Einthusan
INDIAN_LANGUAGES = {
    "tamil",
    "hindi",
    "telugu",
    "malayalam",
    "kannada",
    "bengali",
    "marathi",
    "punjabi",
}


def similarity(a: str, b: str) -> float:
    """Calculate string similarity ratio."""
    a = re.sub(r"[^\w\s]", "", a.lower())
    b = re.sub(r"[^\w\s]", "", b.lower())
    return SequenceMatcher(None, a, b).ratio()


ROMAN_NUMERALS = {"ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6"}


def sequel_numbers(title: str) -> set[str]:
    """Numbers in a title (digits or roman numerals), e.g. "Jailer 2" -> {"2"}."""
    words = re.sub(r"[^\w\s]", " ", title.lower()).split()
    return {ROMAN_NUMERALS.get(w, w) for w in words if w.isdigit() or w in ROMAN_NUMERALS}


def is_compatible(title: str, year: int | None, match: dict[str, Any]) -> bool:
    """Hard checks that fuzzy scoring can't express.

    "Jailer 2" (2026) scored 0.86 against "Jailer" (2023) and the first film got
    downloaded as the sequel. A different sequel number or a year more than one
    off (Einthusan years sometimes differ from TMDB by one) is never the same movie.
    """
    if year and match.get("year") and abs(match["year"] - year) > 1:
        return False
    return sequel_numbers(title) == sequel_numbers(match["title"])


def log_candidate(
    reason: str, title: str, year: int | None, lang: str, match: dict[str, Any], score: float
) -> None:
    """Append a near-miss to BORDERLINE_LOG. Never fails the sync."""
    entry = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "reason": reason,
        "radarr": {"title": title, "year": year},
        "einthusan": {
            "title": match["title"],
            "year": match.get("year"),
            "lang": lang,
            "url": match.get("url"),
        },
        "score": round(score, 3),
    }
    try:
        BORDERLINE_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(BORDERLINE_LOG, "a") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError as e:
        print(f"  ⚠️ Could not write borderline log: {e}")


def get_radarr_missing(indian_only: bool = True) -> list[dict[str, Any]]:
    """Get missing movies from Radarr.

    Args:
        indian_only: If True, only return movies with Indian language originals
    """
    headers = {"X-Api-Key": RADARR_API_KEY}

    # Get all movies
    resp = requests.get(f"{RADARR_URL}/api/v3/movie", headers=headers)
    resp.raise_for_status()
    movies = resp.json()

    missing = []
    for movie in movies:
        # Check if movie is missing (not downloaded)
        if not movie.get("hasFile", False):
            # Get language if available
            lang = None
            if movie.get("originalLanguage"):
                lang = movie["originalLanguage"].get("name", "").lower()

            # Skip non-Indian movies if filtering enabled
            if indian_only and lang not in INDIAN_LANGUAGES:
                continue

            # Convert Radarr path (/data/movies/...) to local path
            radarr_path = movie.get("path", "")
            local_path = radarr_path.replace("/data/movies", str(DOWNLOAD_DIR))

            missing.append(
                {
                    "id": movie["id"],
                    "title": movie["title"],
                    "year": movie.get("year"),
                    "imdbId": movie.get("imdbId"),
                    "tmdbId": movie.get("tmdbId"),
                    "folder": local_path,  # Movie's expected folder
                    "language": lang,
                    "path": movie.get("path"),
                }
            )

    return missing


def search_einthusan(
    title: str, year: int | None = None, lang: str = "tamil", min_score: float = 0.85
) -> dict[str, Any] | None:
    """Search Einthusan for a movie, return best match."""
    try:
        result = subprocess.run(
            [str(EINTHUSAN_SCRIPT), "--search", title, "--lang", lang],
            capture_output=True,
            text=True,
            timeout=30,
        )

        # Parse output
        matches: list[dict[str, Any]] = []
        for line in result.stdout.split("\n"):
            # Match lines like "  1. Movie Name (2024)"
            m = re.match(r"\s+\d+\.\s+(.+?)\s*\((\d{4})\)", line)
            if m:
                matches.append(
                    {
                        "title": m.group(1).strip(),
                        "year": int(m.group(2)),
                    }
                )
            # Match URL lines
            m = re.match(r"\s+(https://einthusan\.tv/movie/watch/[^\s]+)", line)
            if m and matches:
                matches[-1]["url"] = m.group(1)

        if not matches:
            return None

        # Find best match by title similarity and year
        best = None
        best_score = 0.0

        for match in matches:
            score = similarity(title, match["title"])
            if not is_compatible(title, year, match):
                # Only near-identical titles: a real match the gate wrongly blocked
                if score >= 0.75:
                    log_candidate("gate_rejected", title, year, lang, match, score)
                continue

            # Boost score if year matches
            if year and match.get("year") == year:
                score += 0.3
            elif year and abs(match.get("year", 0) - year) <= 1:
                score += 0.1

            if 0.6 <= score < min_score:
                log_candidate("borderline", title, year, lang, match, score)

            if score > best_score:
                best_score = score
                best = match

        # Only return if good enough match
        if best and best_score >= 0.6:
            best["score"] = best_score
            return best

        return None

    except Exception as e:
        print(f"  ⚠️ Search error: {e}")
        return None


def download_movie(url: str, output_dir: Path) -> bool:
    """Download movie from Einthusan."""
    try:
        result = subprocess.run(
            [str(EINTHUSAN_SCRIPT), "--url", url, "--output", str(output_dir)],
            capture_output=True,
            text=True,
            timeout=1800,  # 30 min timeout for large files
        )
        for line in result.stdout.splitlines():
            if "Tier:" in line or "✓ Downloaded:" in line or "✗" in line:
                print(f"   {line.strip()}")
        return "Downloaded:" in result.stdout
    except Exception as e:
        print(f"  ⚠️ Download error: {e}")
        return False


def trigger_radarr_scan(movie_id: int | None = None) -> bool:
    """Trigger Radarr to scan for new files. If movie_id provided, scans just that movie."""
    headers = {"X-Api-Key": RADARR_API_KEY}
    try:
        payload: dict[str, Any] = {"name": "RescanMovie"}
        if movie_id:
            payload["movieIds"] = [movie_id]
        resp = requests.post(f"{RADARR_URL}/api/v3/command", headers=headers, json=payload)
        return resp.status_code == 201
    except Exception:
        return False


def main() -> None:
    parser = argparse.ArgumentParser(description="Sync Radarr wanted list with Einthusan")
    parser.add_argument("--dry-run", action="store_true", help="Preview only, don't download")
    parser.add_argument(
        "--lang",
        nargs="+",
        default=["tamil", "hindi", "malayalam", "telugu"],
        help="Languages to search (default: tamil hindi malayalam telugu)",
    )
    parser.add_argument("--limit", type=int, default=0, help="Max downloads per run (0=unlimited)")
    parser.add_argument("--min-score", type=float, default=0.85, help="Minimum match score (0-1)")
    parser.add_argument(
        "--all-movies",
        action="store_true",
        help="Search all missing movies, not just Indian language",
    )
    args = parser.parse_args()

    languages = args.lang if isinstance(args.lang, list) else [args.lang]
    indian_only = not args.all_movies
    scope = "Indian" if indian_only else "all"
    print(f"🔍 Checking Radarr for missing {scope} movies (languages: {', '.join(languages)})...")

    # Get missing movies - by default only Indian language films
    missing = get_radarr_missing(indian_only=indian_only)

    if not missing:
        print("✓ No missing movies found")
        return

    print(f"📋 Found {len(missing)} missing movies\n")

    downloaded = 0
    for movie in missing:
        title = movie["title"]
        year = movie.get("year")
        radarr_lang = movie.get("language")

        print(f"🎬 {title} ({year or '?'})")

        # Search Einthusan across all specified languages
        best_match = None
        best_lang = None

        # Prioritize Radarr's detected language if it's in our search list
        search_order = list(languages)
        if radarr_lang and radarr_lang in search_order:
            search_order.remove(radarr_lang)
            search_order.insert(0, radarr_lang)

        for lang in search_order:
            match = search_einthusan(title, year, lang, args.min_score)
            if match:
                if best_match is None or match.get("score", 0) > best_match.get("score", 0):
                    best_match = match
                    best_lang = lang
                # If perfect match (>= 0.9), stop searching
                if match.get("score", 0) >= 0.9:
                    break

        if not best_match:
            print(f"   ❌ Not found on Einthusan ({', '.join(languages)})")
            continue

        score = best_match.get("score", 0)
        if score < args.min_score:
            print(
                f"   ⚠️ Low match: {best_match['title']} ({best_match['year']}) [{best_lang}] - score {score:.2f}"
            )
            continue

        print(
            f"   ✓ Found: {best_match['title']} ({best_match['year']}) [{best_lang}] - score {score:.2f}"
        )

        # Check if file already exists locally (prevents re-download before Radarr scan)
        movie_folder = Path(movie.get("folder", DOWNLOAD_DIR))
        match_title = re.sub(r"[^\w\s-]", "", best_match["title"]).replace(" ", ".")
        match_year = best_match.get("year", "")
        # Check both the movie folder and root folder
        existing = list(movie_folder.glob("*EINTHUSAN*.mp4")) if movie_folder.exists() else []
        existing += list(DOWNLOAD_DIR.glob(f"{match_title}.{match_year}.*EINTHUSAN*.mp4"))
        if existing:
            print(f"   ⏭️ Already downloaded: {existing[0].name}")
            continue

        if args.dry_run:
            print(f"   📦 Would download: {best_match['url']}")
            print(f"      → {movie_folder}/")
            continue

        # Download to movie's folder (creates folder if needed)
        print(f"   📥 Downloading to {movie_folder.name}/...")
        if download_movie(best_match["url"], movie_folder):
            print("   ✓ Downloaded!")
            downloaded += 1
            # Immediately tell Radarr to rescan this specific movie
            if trigger_radarr_scan(movie["id"]):
                print("   🔄 Radarr notified")
        else:
            print("   ❌ Download failed")

        # Check limit
        if args.limit > 0 and downloaded >= args.limit:
            print(f"\n⏸️ Reached download limit ({args.limit})")
            break

    if downloaded > 0:
        print(f"\n✓ Downloaded {downloaded} movie(s)")
        # Per-movie scans already triggered above, but do a final full scan as backup
        print("🔄 Final Radarr library scan...")
        if trigger_radarr_scan():
            print("✓ Done")
        else:
            print("⚠️ Could not trigger final scan")


if __name__ == "__main__":
    main()
