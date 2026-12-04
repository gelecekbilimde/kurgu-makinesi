"""Editor-neutral audio-aware cut planner and retake marker detector for Kurgu Makinesi.

Analyses source video/audio L/R channels at frame granularity together with an
optional compact Whisper island transcript and writes a standard ``cutplan.json``
that can be exported to Kdenlive, Shotcut, Adobe Premiere Pro, and CapCut.

Capabilities:
- Frame-level 48 kHz L/R acoustics: broadband dB, 2.5-10 kHz sibilant band
  (preserves soft S/Ş/Ç/F onsets), and 70-400 Hz voicing autocorrelation (trims
  trailing breaths)
- Silence-checked pre/post buffers with zero clip overlap
- Rotation-aware display geometry and QuickTime (.mov) VFR -> NTSC 29.97/59.94
  conform (prevents +0.1% cumulative drift in Premiere Pro while preserving
  wall-clock seconds for MLT/Kdenlive/Shotcut/CapCut)
- Compact island transcription (``condition_on_previous_text=False``) so long
  pauses never drop sentences
- Fuchsia suggested-cut markers: Turkish cue words, 5-letter stem overlap across
  clips, intra-clip word/phrase repeats, and swallowed stutters
"""

from __future__ import annotations

import difflib
import json
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .timeline import probe

_RETAKE_CUE_RE = re.compile(
    r"\b(?:bir daha|tekrar|boş ver|boşver|bunu demeyelim|pardon|olmadı|baştan)\b",
    re.IGNORECASE,
)
_TR_STOP = {
    "bir", "iki", "bu", "şu", "ve", "ile", "için", "de", "da", "ki", "mi", "mı", "mu", "mü",
    "ama", "fakat", "ancak", "yani", "gibi", "daha", "çok", "hem", "ise", "olarak", "olan",
    "var", "yok", "değil", "her", "kadar", "sonra", "önce", "veya", "ya", "peki", "bunu",
}


def _parse_rate(val: Optional[str]) -> float:
    if val and "/" in val:
        n, d = val.split("/", 1)
        return float(n) / float(d) if float(d) > 0 else 0.0
    return float(val or 0.0)


def probe_media_geometry(
    media_path: str | Path,
    *,
    conform_vfr_ntsc: bool = True,
) -> Tuple[int, int, float, float]:
    """Return (display_width, display_height, fps, duration_sec) for a source media file.

    Display width/height already account for QuickTime/MP4 rotation metadata via
    ``shared.timeline.probe()``. When ``conform_vfr_ntsc`` is True, VFR QuickTime
    ``.mov`` files with nominal 30/60 fps are conformed to 29.97/59.94 NTSC so
    late-video clips do not drift by +0.1% in Premiere Pro (while wall-clock
    cut timings remain accurate across Kdenlive, Shotcut, and CapCut).
    """
    p = str(media_path)
    info = probe(p)
    width, height = info.width or 1920, info.height or 1080
    fps = info.fps or 25.0
    duration = info.duration or 0.0

    if conform_vfr_ntsc and Path(p).suffix.lower() == ".mov":
        try:
            res = subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-select_streams",
                    "v:0",
                    "-show_entries",
                    "stream=r_frame_rate,avg_frame_rate",
                    "-of",
                    "json",
                    p,
                ],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if res.returncode == 0 and res.stdout:
                sdata = (json.loads(res.stdout).get("streams") or [{}])[0]
                r_fps = _parse_rate(sdata.get("r_frame_rate"))
                avg_fps = _parse_rate(sdata.get("avg_frame_rate"))
                if r_fps > 0 and avg_fps > 0:
                    if abs(r_fps - 30.0) < 0.05 and avg_fps < 29.9995:
                        fps = round(30000.0 / 1001.0, 5)
                    elif abs(r_fps - 60.0) < 0.05 and avg_fps < 59.999:
                        fps = round(60000.0 / 1001.0, 5)
        except (OSError, subprocess.TimeoutExpired, ValueError, json.JSONDecodeError):
            pass

    return width, height, fps, duration


def _voicing_autocorr(seg, sr: int) -> float:
    import numpy as np

    seg = seg - seg.mean()
    energy = float(np.dot(seg, seg))
    if energy <= 1e-10:
        return 0.0
    lo, hi = int(sr / 400), int(sr / 70)
    n = len(seg)
    spec = np.fft.rfft(seg, 2 * n)
    ac = np.fft.irfft(spec * np.conj(spec))[:n]
    if ac[0] <= 0:
        return 0.0
    ac = ac / ac[0]
    hi = min(hi, n - 1)
    return float(ac[lo:hi].max()) if hi > lo else 0.0


def decode_stereo_pcm(media_path: str | Path, sr: int = 48000):
    """Decode L/R stereo float32 PCM from video/audio via FFmpeg."""
    import numpy as np

    cmd = [
        "ffmpeg",
        "-v",
        "error",
        "-vn",
        "-i",
        str(media_path),
        "-ac",
        "2",
        "-ar",
        str(sr),
        "-f",
        "s16le",
        "-",
    ]
    proc = subprocess.run(cmd, capture_output=True, check=False)
    if proc.returncode != 0 or not proc.stdout:
        raise RuntimeError(f"FFmpeg audio decode failed for {media_path}")
    pcm = np.frombuffer(proc.stdout, dtype=np.int16).astype(np.float32) / 32768.0
    n_pairs = len(pcm) // 2
    return pcm[: n_pairs * 2].reshape(n_pairs, 2), sr


def compute_frame_acoustics(stereo_pcm, sr: int, fps: float, n_frames: int):
    """Compute per-frame (db, hf_db, voice) arrays from stereo L/R PCM."""
    import numpy as np

    spf = sr / fps
    db = np.full(n_frames, -120.0, dtype=np.float32)
    hf_db = np.full(n_frames, -120.0, dtype=np.float32)
    voice = np.zeros(n_frames, dtype=np.float32)

    win_len = max(64, int(round(spf)))
    freqs = np.fft.rfftfreq(win_len, d=1.0 / sr)
    hf_mask = (freqs >= 2500.0) & (freqs <= 10000.0)

    total_samples = len(stereo_pcm)
    for f in range(n_frames):
        a = int(round(f * spf))
        b = int(round((f + 1) * spf))
        if a < 0 or b > total_samples or b <= a:
            continue
        seg_lr = stereo_pcm[a:b]
        rms_l = float(np.sqrt(np.mean(seg_lr[:, 0] * seg_lr[:, 0])))
        rms_r = float(np.sqrt(np.mean(seg_lr[:, 1] * seg_lr[:, 1])))
        rms = max(rms_l, rms_r)
        db[f] = 20.0 * float(np.log10(rms + 1e-12))

        mono = seg_lr[:, 0] if rms_l >= rms_r else seg_lr[:, 1]
        if len(mono) >= 64:
            cur_freqs = hf_mask if len(mono) == win_len else (
                (np.fft.rfftfreq(len(mono), d=1.0 / sr) >= 2500.0)
                & (np.fft.rfftfreq(len(mono), d=1.0 / sr) <= 10000.0)
            )
            spec = np.fft.rfft(mono - mono.mean())
            if np.any(cur_freqs):
                hf_energy = float(np.sum(np.abs(spec[cur_freqs]) ** 2)) * (2.0 / (len(mono) ** 2))
                hf_rms = float(np.sqrt(max(hf_energy, 0.0)))
                hf_db[f] = 20.0 * float(np.log10(hf_rms + 1e-12))

            h = len(mono) // 2
            if h >= int(sr / 65):
                voice[f] = 0.5 * (_voicing_autocorr(mono[:h], sr) + _voicing_autocorr(mono[h:], sr))
            else:
                voice[f] = _voicing_autocorr(mono, sr)

    return db, hf_db, voice


def extract_frame_islands(
    db,
    hf_db,
    voice,
    fps: float,
    *,
    active_db: float = -45.5,
    sibilant_db: float = -49.5,
    pre_buffer: float = 0.18,
    post_buffer: float = 0.10,
    min_silence: float = 0.42,
    min_speech: float = 0.35,
    video_file: str = "",
) -> List[Dict[str, Any]]:
    """Build frame-exact speech clips preserving 100% of soft onsets while trimming tail breaths."""
    n_frames = len(db)
    if n_frames == 0:
        return []

    active = [(float(db[f]) >= active_db) or (float(hf_db[f]) >= sibilant_db) for f in range(n_frames)]

    runs: List[List[int]] = []
    f = 0
    while f < n_frames:
        if active[f]:
            start = f
            while f < n_frames and active[f]:
                f += 1
            runs.append([start, f])
        else:
            f += 1

    max_gap_f = max(2, int(round(min_silence * fps)))
    merged: List[List[int]] = []
    for r in runs:
        if merged and (r[0] - merged[-1][1]) < max_gap_f:
            merged[-1][1] = r[1]
        else:
            merged.append(r)

    min_speech_f = max(3, int(round(min_speech * fps)))
    pre_f = max(2, int(round(pre_buffer * fps)))
    post_f = max(1, int(round(post_buffer * fps)))
    tail_trim_max = int(round(0.45 * fps))

    refined: List[Tuple[int, int]] = []
    for a, b in merged:
        if (b - a) < min_speech_f:
            continue

        walk = 0
        while walk < 8 and a > 0 and (float(db[a - 1]) >= -53.0 or float(hf_db[a - 1]) >= -53.0):
            a -= 1
            walk += 1

        trimmed_t = 0
        while (
            trimmed_t < tail_trim_max
            and (b - a) > min_speech_f
            and float(db[b - 1]) < -36.5
            and float(voice[b - 1]) < 0.42
            and float(hf_db[b - 1]) < -47.5
        ):
            b -= 1
            trimmed_t += 1

        if (b - a) >= min_speech_f:
            refined.append((a, b))

    clips: List[Dict[str, Any]] = []
    for idx, (a, b) in enumerate(refined):
        prev_out_f = int(round(clips[-1]["out"] * fps)) if clips else 0
        next_a_f = refined[idx + 1][0] if idx + 1 < len(refined) else n_frames

        pa = a
        steps = 0
        while steps < pre_f and pa > prev_out_f and float(db[pa - 1]) < -32.0:
            pa -= 1
            steps += 1

        pb = min(n_frames, max(pa + 2, next_a_f - pre_f), b + post_f)
        if pb <= pa:
            continue
        clips.append(
            {
                "file": video_file,
                "in": round(pa / fps, 3),
                "out": round(pb / fps, 3),
                "in_f": pa,
                "out_f": pb,
                "chapter": 1,
            }
        )
    return clips


def transcribe_clips_compact(
    stereo_pcm,
    sr: int,
    clips: Sequence[Dict[str, Any]],
    *,
    language: str = "tr",
    model_name: str = "small",
) -> List[Dict[str, Any]]:
    """Transcribe kept speech islands in compact audio and preserve per-word source timings."""
    import numpy as np
    import whisper

    if not clips:
        return []

    target_sr = 16000
    step = max(1, sr // target_sr)
    mono_full = 0.5 * (stereo_pcm[:, 0] + stereo_pcm[:, 1])
    mono_16k = mono_full[::step].astype(np.float32)

    sep_samples = int(0.45 * target_sr)
    sep = np.zeros(sep_samples, dtype=np.float32)

    pieces: List[Any] = []
    island_spans: List[Tuple[float, float, int]] = []
    cursor = 0
    for idx, c in enumerate(clips):
        s_idx = max(0, int(round(c["in"] * target_sr)))
        e_idx = min(len(mono_16k), int(round(c["out"] * target_sr)))
        chunk = mono_16k[s_idx:e_idx]
        if len(chunk) == 0:
            continue
        c_start = cursor / target_sr
        pieces.append(chunk)
        cursor += len(chunk)
        c_end = cursor / target_sr
        island_spans.append((c_start, c_end, idx))
        pieces.append(sep)
        cursor += sep_samples

    if not pieces:
        return []

    compact_audio = np.concatenate(pieces)
    model = whisper.load_model(model_name)
    res = model.transcribe(
        compact_audio,
        language=language,
        condition_on_previous_text=False,
        word_timestamps=True,
        no_speech_threshold=0.85,
    )

    per_clip_words: List[List[Dict[str, Any]]] = [[] for _ in clips]
    for seg in res.get("segments", []):
        words = seg.get("words") or []
        if words:
            for w in words:
                ws_c = float(w.get("start", 0.0))
                we_c = float(w.get("end", ws_c))
                mid = 0.5 * (ws_c + we_c)
                tok = (w.get("word") or "").strip()
                if not tok:
                    continue
                best_span = None
                best_dist = 999.0
                for cs, ce, c_idx in island_spans:
                    if cs - 0.15 <= mid <= ce + 0.15:
                        best_span = (cs, ce, c_idx)
                        break
                    dist = min(abs(mid - cs), abs(mid - ce))
                    if dist < best_dist and dist <= 0.45:
                        best_dist = dist
                        best_span = (cs, ce, c_idx)
                if best_span is not None:
                    cs, ce, c_idx = best_span
                    c_in = clips[c_idx]["in"]
                    c_out = clips[c_idx]["out"]
                    src_ws = max(c_in, min(c_out, c_in + (ws_c - cs)))
                    src_we = max(src_ws, min(c_out, c_in + (we_c - cs)))
                    per_clip_words[c_idx].append(
                        {"word": tok, "start": round(src_ws, 3), "end": round(src_we, 3)}
                    )

    segments_out: List[Dict[str, Any]] = []
    for idx, c in enumerate(clips):
        wlist = per_clip_words[idx]
        txt = " ".join(w["word"] for w in wlist).strip()
        segments_out.append(
            {
                "clip_index": idx,
                "start": c["in"],
                "end": c["out"],
                "text": txt,
                "words": wlist,
            }
        )
    return segments_out


def _content_stems(text: str) -> List[str]:
    words = re.findall(r"[a-zçğıöşü0-9]+", text.lower())
    return [w[:5] for w in words if len(w) >= 3 and w not in _TR_STOP]


def _all_stems(text: str) -> List[str]:
    return [w[:5] for w in re.findall(r"[a-zçğıöşü0-9]+", text.lower()) if len(w) >= 2]


def _find_internal_repeat_span(seg: Dict[str, Any]) -> Optional[Tuple[float, float, str]]:
    """Return (src_start, src_end, reason) for intra-clip repeats or swallowed stutters."""
    words = seg.get("words") or []
    if len(words) >= 2:
        stems = [re.sub(r"[^a-zçğıöşü0-9]+", "", w["word"].lower())[:5] for w in words]
        # 1. Consecutive 1-word stutter ("algısından, algısından")
        for p in range(len(stems) - 1):
            if len(stems[p]) >= 4 and stems[p] == stems[p + 1]:
                return float(words[p]["start"]), float(words[p + 1]["start"]), "Klip içi kelime tekrarı"
        # 2. Multi-word phrase restart ("insansı olduğu ... insansı olduğu")
        if len(words) >= 4:
            for p in range(len(stems) - 3):
                if len(stems[p]) < 2 or len(stems[p + 1]) < 2:
                    continue
                pair = (stems[p], stems[p + 1])
                for q in range(p + 2, min(len(stems) - 1, p + 9)):
                    if (stems[q], stems[q + 1]) == pair:
                        return float(words[p]["start"]), float(words[q]["start"]), "Klip içi tekrar"

    # 3. Swallowed silent restart folded into an anomalously stretched word (>= 1.45s & >= 0.165s/letter)
    for w in words:
        w_dur = float(w.get("end", 0.0)) - float(w.get("start", 0.0))
        letters = len(re.findall(r"[a-zçğıöşü]", w.get("word", "").lower()))
        if w_dur >= 1.45 and letters >= 4 and (w_dur / letters) >= 0.165:
            return float(seg.get("start", w["start"])), float(w["end"]), f"Yutulmuş tekrar/takılma: {w['word']}"

    text = (seg.get("text") or "").strip()
    stems = _all_stems(text)
    for p in range(len(stems) - 1):
        if len(stems[p]) >= 4 and stems[p] == stems[p + 1]:
            return float(seg.get("start", 0.0)), float(seg.get("end", 0.0)), "Klip içi kelime tekrarı"
    if len(stems) >= 4:
        for p in range(len(stems) - 3):
            pair = (stems[p], stems[p + 1])
            for q in range(p + 2, min(len(stems) - 1, p + 9)):
                if (stems[q], stems[q + 1]) == pair:
                    return float(seg.get("start", 0.0)), float(seg.get("end", 0.0)), "Klip içi tekrar"
    return None


def build_speech_clips(
    silences: Sequence[Tuple[float, float]],
    duration: float,
    pre_buffer: float = 0.15,
    post_buffer: float = 0.15,
    min_speech: float = 0.35,
    video_file: str = "",
) -> List[Dict[str, Any]]:
    """Convert silence intervals into speech clips with pre/post audio buffers."""
    raw_speech: List[Tuple[float, float]] = []
    pos = 0.0
    for s, e in silences:
        s_clamped = min(max(0.0, s), duration)
        e_clamped = min(max(0.0, e), duration)
        if s_clamped > pos + 0.10:
            raw_speech.append((pos, s_clamped))
        pos = max(pos, e_clamped)
    if duration > pos + 0.10:
        raw_speech.append((pos, duration))

    raw_speech = [(s, e) for s, e in raw_speech if (e - s) >= min_speech]
    clips: List[Dict[str, Any]] = []
    for idx, (s, e) in enumerate(raw_speech):
        prev_out = clips[-1]["out"] if clips else 0.0
        next_s = raw_speech[idx + 1][0] if idx + 1 < len(raw_speech) else duration
        clip_in = round(max(0.0, s - pre_buffer, prev_out), 2)
        clip_out = round(min(e + post_buffer, max(clip_in + 0.05, next_s - pre_buffer), duration), 2)
        if clip_out <= clip_in:
            continue
        clips.append({"file": video_file, "in": clip_in, "out": clip_out, "chapter": 1})
    return clips


def _src_to_timeline(src_t: float, clips: Sequence[Dict[str, Any]]) -> float:
    tl = 0.0
    for c in clips:
        dur = c["out"] - c["in"]
        if c["in"] <= src_t <= c["out"]:
            return tl + (src_t - c["in"])
        if src_t < c["in"]:
            return tl
        tl += dur
    return tl


def detect_retake_markers_from_segments(
    segs: Sequence[Dict[str, Any]],
    clips: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Multi-rule retake detector across adjacent/near isolated clip texts."""
    markers: List[Dict[str, Any]] = []

    for i, seg in enumerate(segs):
        text = (seg.get("text") or "").strip()
        if not text:
            continue

        s = float(seg.get("start", 0.0))
        e = float(seg.get("end", s))
        reason: Optional[str] = None
        matched_with: Optional[str] = None

        if _RETAKE_CUE_RE.search(text):
            reason = "İpucu kelimesi"
        else:
            internal = _find_internal_repeat_span(seg)
            if internal is not None:
                s, e, reason = internal
            else:
                stems_a = _content_stems(text)
                all_a = _all_stems(text)
                if stems_a:
                    set_a = set(stems_a)
                    for j in range(i + 1, min(len(segs), i + 5)):
                        nxt = segs[j]
                        if float(nxt.get("start", 0.0)) - e > 16.0:
                            break
                        nxt_text = (nxt.get("text") or "").strip()
                        stems_b = _content_stems(nxt_text)
                        all_b = _all_stems(nxt_text)
                        if not stems_b:
                            continue
                        set_b = set(stems_b)
                        overlap = len(set_a & set_b)

                        # 1. Same opening word/stem (>= 4 chars) or 2-stem opening
                        open_match = (
                            (len(all_a) >= 2 and len(all_b) >= 2 and all_a[:2] == all_b[:2])
                            or (len(stems_a) >= 1 and len(stems_b) >= 1 and len(stems_a[0]) >= 4 and stems_a[0] == stems_b[0])
                        )
                        # 2. Content-stem overlap ratio
                        stem_match = overlap >= 2 and (overlap / min(len(set_a), len(set_b))) >= 0.45
                        # 3. Fuzzy sequence similarity on stems
                        seq_ratio = difflib.SequenceMatcher(
                            None, " ".join(stems_a), " ".join(stems_b)
                        ).ratio()

                        if open_match or stem_match or (overlap >= 2 and seq_ratio >= 0.52):
                            reason = "Tekrarlayan cümle"
                            matched_with = nxt_text[:80]
                            break

        if reason:
            tl_s = _src_to_timeline(s, clips)
            tl_e = _src_to_timeline(e, clips)
            dur = max(0.5, round(tl_e - tl_s, 2))
            note = f"{text[:90]} -> [{matched_with}]" if matched_with else text[:120]
            markers.append(
                {
                    "time": round(tl_s, 2),
                    "duration": dur,
                    "name": f"Tekrar önerisi ({reason})",
                    "color": "Fuchsia",
                    "note": note,
                }
            )
    return markers


def detect_retake_markers(
    transcript_json: str | Path,
    clips: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Read a transcript JSON and return Fuchsia suggested-cut markers."""
    data = json.loads(Path(transcript_json).read_text(encoding="utf-8"))
    segs = data.get("segments", [])
    return detect_retake_markers_from_segments(segs, clips)


def plan_cutplan(
    video_path: str | Path,
    out_json: str | Path,
    *,
    name: Optional[str] = None,
    transcript_json: Optional[str | Path] = None,
    transcribe: bool = False,
    language: str = "tr",
    whisper_model: str = "small",
    pre_buffer: float = 0.18,
    post_buffer: float = 0.10,
    noise_db: float = -45.5,
    min_silence: float = 0.42,
    min_speech: float = 0.35,
    conform_vfr_ntsc: bool = True,
) -> Path:
    """Analyze L/R audio frames + optional island-synced speech text and write cutplan.json."""
    vpath = Path(video_path).resolve()
    width, height, fps, duration = probe_media_geometry(
        vpath, conform_vfr_ntsc=conform_vfr_ntsc
    )
    if duration <= 0.0:
        raise RuntimeError(f"Could not determine duration for {vpath}")

    out_path = Path(out_json)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    stereo_pcm, sr = decode_stereo_pcm(vpath, sr=48000)
    n_frames = max(1, int(round(duration * fps)))
    db, hf_db, voice = compute_frame_acoustics(stereo_pcm, sr=sr, fps=fps, n_frames=n_frames)
    clips = extract_frame_islands(
        db,
        hf_db,
        voice,
        fps=fps,
        active_db=noise_db,
        pre_buffer=pre_buffer,
        post_buffer=post_buffer,
        min_silence=min_silence,
        min_speech=min_speech,
        video_file=str(vpath),
    )

    markers: List[Dict[str, Any]] = []
    if transcribe:
        island_segs = transcribe_clips_compact(
            stereo_pcm,
            sr=sr,
            clips=clips,
            language=language,
            model_name=whisper_model,
        )
        island_json = out_path.parent / "island_transcript.json"
        island_json.write_text(
            json.dumps({"segments": island_segs}, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        markers = detect_retake_markers_from_segments(island_segs, clips)
    elif transcript_json:
        markers = detect_retake_markers(transcript_json, clips)

    clean_clips = [
        {"file": c["file"], "in": c["in"], "out": c["out"], "chapter": c.get("chapter", 1)}
        for c in clips
    ]
    fps_out: float | int = round(fps) if abs(fps - round(fps)) < 0.005 else round(fps, 5)
    plan_name = name or re.sub(r"[^a-zA-Z0-9_]+", "_", vpath.stem).strip("_").lower() or "episode"
    cutplan = {
        "name": plan_name,
        "fps": fps_out,
        "width": width,
        "height": height,
        "clips": clean_clips,
        "markers": markers,
        "captions": [],
    }
    out_path.write_text(json.dumps(cutplan, indent=2, ensure_ascii=False), encoding="utf-8")
    return out_path
