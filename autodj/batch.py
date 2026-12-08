"""Unified Discography & Artist Batch Mix Engine | Auto DJ Script.
==================================================================
Consolidates all 12 legacy root batch/diagnostic scripts (`make_artist_mixes.py`,
`run_artist_mix.py`, `run_filtered_mix.py`, `scan_ajja.py`, `select_ajja.py`,
`final_select.py`, `run_ajja_modern.py`, `verify_bpm.py`, `convert_to_mp3.py`, etc.)
into a single clean, testable module shared by both CLI (`--batch-artist` / `scripts/batch_mix.py`)
and the Web Dashboard (`/batch/scan` & `/batch/run`).
"""

from __future__ import annotations

import os
import re
import shutil
import time
from typing import Any

import numpy as np
import soundfile as sf

import config
from .analysis import get_camelot_key, get_musical_key, get_native_bpm
from .core import compile_master_set
from .utils import get_track_duration, set_below_normal_priority

ARTIST_BPM_PRESETS: dict[str, float] = {
    "1200 Micrograms": 145.0,
    "Ajja": 148.0,
    "Astrix": 145.0,
    "Avalon": 146.0,
    "Cosmosis": 146.0,
    "Electric Universe": 146.0,
    "Koxbox": 148.0,
    "Mad Tribe": 147.0,
    "Mekkanikka": 145.0,
    "Menog": 147.0,
    "Outsiders": 146.0,
    "Space Tribe": 148.0,
    "Tristan": 146.0,
}

DOWNTEMPO_MARKERS = (
    "chill",
    "ambient",
    "downtempo",
    "dub ",
    "(dub)",
    "acoustic",
    "interlude",
    "continuous mix",
    "full album",
)

YEAR_PATTERN = re.compile(r"\b(19[89]\d|20[0-3]\d)\b")


def slugify_name(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")
    return slug or "custom_batch"


def _extract_year_hint(path: str) -> int | None:
    """Extracts a 4-digit release year from parent folder or filename if present."""
    parent = os.path.basename(os.path.dirname(path))
    for text in (parent, os.path.basename(path)):
        m = YEAR_PATTERN.search(text)
        if m:
            return int(m.group(1))
    return None


def _normalize_title_stem(filename: str) -> str:
    """Normalizes track title stem (stripping leading track numbers) to deduplicate compilation copies."""
    stem = os.path.splitext(os.path.basename(filename))[0].lower()
    stem = re.sub(r"^\s*\d{1,3}[\s._-]+", "", stem)
    stem = re.sub(r"\s+", " ", stem).strip()
    return stem


def discover_candidate_files(
    library_dir: str,
    artist_query: str = "",
    extensions: list[str] | tuple[str, ...] | None = None,
    exclude_downtempo: bool = True,
    max_duration_sec: float = 900.0,
    min_duration_sec: float = 90.0,
    year_min: int | None = None,
    year_max: int | None = None,
) -> list[dict[str, Any]]:
    """Walks `library_dir` and filters candidate tracks by artist, duration, era, and title deduplication."""
    exts = tuple((e.lower() for e in (extensions or config.SUPPORTED_EXTENSIONS)))
    lib_abs = os.path.abspath(os.path.expanduser(library_dir))
    if not os.path.exists(lib_abs):
        return []

    q = artist_query.strip().lower()
    seen_stems: set[str] = set()
    candidates: list[dict[str, Any]] = []

    for root, _, files in os.walk(lib_abs):
        rel_root = os.path.relpath(root, lib_abs).lower()
        for fname in sorted(files):
            if not fname.lower().endswith(exts):
                continue
            full_path = os.path.join(root, fname)
            haystack = f"{rel_root} {fname.lower()}"
            if q and q not in haystack:
                continue

            if exclude_downtempo and any(tok in haystack for tok in DOWNTEMPO_MARKERS):
                continue

            year_val = _extract_year_hint(full_path)
            if year_min is not None and (year_val is None or year_val < year_min):
                continue
            if year_max is not None and (year_val is None or year_val > year_max):
                continue

            try:
                dur = get_track_duration(full_path)
            except Exception:
                continue

            if dur < min_duration_sec or (max_duration_sec > 0 and dur > max_duration_sec):
                continue

            stem_key = _normalize_title_stem(fname)
            if stem_key in seen_stems:
                continue
            seen_stems.add(stem_key)

            candidates.append(
                {
                    "path": full_path,
                    "file": fname,
                    "album": os.path.basename(root),
                    "year": year_val,
                    "duration_sec": round(dur, 1),
                }
            )
    return candidates


def scan_library_tracks(
    library_dir: str = "~/Music",
    artist_query: str = "",
    target_bpm: float | None = None,
    min_bpm: float | None = None,
    max_bpm: float | None = None,
    bpm_tolerance_pct: float = 0.20,
    max_tracks: int = 15,
    scan_limit: int = 80,
    exclude_downtempo: bool = True,
    max_duration_sec: float = 900.0,
    min_duration_sec: float = 5.0,
    year_min: int | None = None,
    year_max: int | None = None,
) -> dict[str, Any]:
    """Scans matching tracks in `library_dir`, detects BPM + Key via fast slice read, and ranks best matches."""
    preset_bpm = ARTIST_BPM_PRESETS.get(artist_query.strip())
    eff_target_bpm = float(target_bpm or preset_bpm or config.TARGET_BPM)

    if min_bpm is None and max_bpm is None:
        eff_min = eff_target_bpm * (1.0 - bpm_tolerance_pct)
        eff_max = eff_target_bpm * (1.0 + bpm_tolerance_pct)
    else:
        eff_min = float(min_bpm if min_bpm is not None else 60.0)
        eff_max = float(max_bpm if max_bpm is not None else 220.0)

    discovered = discover_candidate_files(
        library_dir=library_dir,
        artist_query=artist_query,
        exclude_downtempo=exclude_downtempo,
        max_duration_sec=max_duration_sec,
        min_duration_sec=min_duration_sec,
        year_min=year_min,
        year_max=year_max,
    )

    scanned: list[dict[str, Any]] = []
    for item in discovered[: max(1, int(scan_limit))]:
        fpath = item["path"]
        try:
            info = sf.info(fpath)
            sr = int(info.samplerate)
            if sr <= 0:
                continue
            # Read a 45s slice starting 20% into the track (avoids beatless intros!)
            total_frames = int(info.frames)
            start_frame = min(int(total_frames * 0.2), max(0, total_frames - sr * 45))
            frames_to_read = min(sr * 45, total_frames - start_frame)
            data, _ = sf.read(
                fpath,
                start=start_frame,
                frames=frames_to_read,
                dtype="float32",
                always_2d=False,
            )
            mono = np.mean(data, axis=1) if data.ndim == 2 else data
            bpm, _, _ = get_native_bpm(mono, sr)
            key = get_musical_key(mono, sr)
            camelot = get_camelot_key(key)
            enriched = {
                **item,
                "bpm": round(float(bpm), 1),
                "bpm_delta": round(float(bpm) - eff_target_bpm, 1),
                "key": f"{key} ({camelot})",
            }
            scanned.append(enriched)
        except Exception:
            continue

    matching = [t for t in scanned if eff_min <= t["bpm"] <= eff_max]
    matching.sort(key=lambda x: abs(x["bpm"] - eff_target_bpm))
    selected = matching[: max(1, int(max_tracks))]

    return {
        "artist_query": artist_query,
        "library_dir": os.path.abspath(os.path.expanduser(library_dir)),
        "target_bpm": eff_target_bpm,
        "min_bpm": round(eff_min, 1),
        "max_bpm": round(eff_max, 1),
        "discovered_count": len(discovered),
        "scanned_count": len(scanned),
        "matching_count": len(matching),
        "selected": selected,
        "all_scanned": scanned,
    }


def stage_tracks(
    selected_tracks: list[dict[str, Any]] | list[str],
    staging_dir: str = config.INPUT_FOLDER,
    clear_existing: bool = True,
) -> list[str]:
    """Copies `selected_tracks` into `staging_dir` nondestructively for mixing."""
    os.makedirs(staging_dir, exist_ok=True)
    if clear_existing:
        for existing in os.listdir(staging_dir):
            p = os.path.join(staging_dir, existing)
            if os.path.isfile(p):
                os.remove(p)

    staged_files: list[str] = []
    for entry in selected_tracks:
        src = entry["path"] if isinstance(entry, dict) else str(entry)
        if os.path.exists(src):
            dst = os.path.join(staging_dir, os.path.basename(src))
            if os.path.abspath(src) != os.path.abspath(dst):
                shutil.copy2(src, dst)
            staged_files.append(os.path.basename(dst))
    return staged_files


def run_batch_mix(
    artist_query: str,
    library_dir: str = "~/Music",
    target_bpm: float | None = None,
    end_bpm: float | None = None,
    min_bpm: float | None = None,
    max_bpm: float | None = None,
    max_tracks: int = 15,
    output_dir: str = "artist_mixes",
    output_name: str | None = None,
    bass_transition: str = "swap",
    archetype: str = "auto",
    reorder: bool = True,
    export_mp3: bool = False,
    exclude_downtempo: bool = True,
    max_duration_sec: float = 900.0,
    year_min: int | None = None,
    year_max: int | None = None,
    status_obj: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """End-to-end Discography/Artist Mix pipeline: Scan -> Stage -> Compile Master Set."""
    set_below_normal_priority()
    scan_res = scan_library_tracks(
        library_dir=library_dir,
        artist_query=artist_query,
        target_bpm=target_bpm,
        min_bpm=min_bpm,
        max_bpm=max_bpm,
        max_tracks=max_tracks,
        exclude_downtempo=exclude_downtempo,
        max_duration_sec=max_duration_sec,
        year_min=year_min,
        year_max=year_max,
    )
    selected = scan_res["selected"]
    if len(selected) < 2:
        raise ValueError(
            f"Need at least 2 matching tracks for '{artist_query}' (found {len(selected)} out of {scan_res['scanned_count']} scanned)."
        )

    staged = stage_tracks(selected, staging_dir=config.INPUT_FOLDER, clear_existing=True)
    os.makedirs(output_dir, exist_ok=True)
    slug = slugify_name(output_name or artist_query or "batch")
    output_file = os.path.join(output_dir, f"{slug}_mix.flac")

    class BatchArgs:
        input = config.INPUT_FOLDER
        output = output_file
        bpm = scan_res["target_bpm"]
        dbfs = config.TARGET_DBFS
        target_lufs = config.TARGET_LUFS
        lowpass = config.LOWPASS_CUTOFF
        highpass = config.HIGHPASS_CUTOFF
        transition_bars = config.TRANSITION_BARS
        beats_per_bar = config.BEATS_PER_BAR
        dry_run = False
        source_plugin = "local_folder"
        output_plugin = "local_file"
        mastering_intensity = 0.35
        dynamic_transitions = True
        genre_aware_mastering = True
        dynamic_energy_mastering = True
        adaptive_spectral_balancing = True
        below_normal_priority = True
        broadcast_mode = False
        stream_url = None

    BatchArgs.end_bpm = end_bpm
    BatchArgs.bass_transition = bass_transition
    BatchArgs.archetype = archetype
    BatchArgs.reorder = reorder
    BatchArgs.export_mp3 = export_mp3

    if status_obj is not None:
        status_obj["playlist"] = list(staged)
        status_obj["status"] = f"Batch Mixing {artist_query or slug} ({len(staged)} tracks)..."
        status_obj["progress"] = 0

    t0 = time.time()
    compile_master_set(BatchArgs(), status_obj=status_obj)
    elapsed = round(time.time() - t0, 1)

    duration_min = 0.0
    if os.path.exists(output_file):
        info = sf.info(output_file)
        if info.samplerate > 0:
            duration_min = round(info.frames / info.samplerate / 60.0, 2)

    return {
        "artist": artist_query,
        "output_file": output_file,
        "staged_tracks": staged,
        "selected": selected,
        "target_bpm": scan_res["target_bpm"],
        "duration_min": duration_min,
        "elapsed_sec": elapsed,
    }
