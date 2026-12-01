"""Broadcast-style video assembly for MidWorld Daily.

Builds a title card, one scene per topic, and an outro, then joins them.
Everything is ffmpeg — no GPU, no paid service.

Two constraints shape this module.

Story photos receive a gradual, centered Ken Burns push-in in `render_scene`;
story video remains at its original framing.

Second: `drawbox` evaluates its geometry once, at filter setup, so anything
drawn with it is frozen for the whole clip. Moving elements are therefore
either `drawtext` (which re-evaluates per frame and carries its own box=
backing plate) or a colour source overlaid with eval=frame. Static furniture
stays on drawbox, which is cheaper.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
BUNDLED_FONT_DIR = os.path.join(BASE_DIR, "fonts")
_DEJAVU_DIR = "/usr/share/fonts/truetype/dejavu"
_DEJAVU_BOLD = os.path.join(_DEJAVU_DIR, "DejaVuSans-Bold.ttf")
_DEJAVU_REGULAR = os.path.join(_DEJAVU_DIR, "DejaVuSans.ttf")
_ANTON = os.path.join(BUNDLED_FONT_DIR, "Anton-Regular.ttf")
BOLD = next((path for path in (
    os.path.join(BUNDLED_FONT_DIR, "Anton-Bold.ttf"), _ANTON,
    _DEJAVU_BOLD,
) if os.path.exists(path)), _DEJAVU_BOLD)
REGULAR = next((path for path in (
    os.path.join(BUNDLED_FONT_DIR, "Inter-Regular.ttf"),
    os.path.join(BUNDLED_FONT_DIR, "Montserrat-Regular.ttf"),
    _ANTON, _DEJAVU_REGULAR,
) if os.path.exists(path)), _DEJAVU_REGULAR)
SUBTITLE_FONT_NAME = "Anton" if os.path.exists(_ANTON) else "DejaVu Sans"

W, H, FPS = 1920, 1080, 25    # Full HD: the sting and anchor are 1080p native
NAVY = "0x0A1428"
RED = "0xC8102E"
PALE = "0x9FB6D4"

# Caption styling lives in the .ass file itself (see ASS_HEAD in daily_news.py),
# which declares PlayResX/PlayResY so its numbers are real pixels. Overriding it
# here with force_style would drag back the 384x288 scaling problem.

ENC = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
       "-pix_fmt", "yuv420p", "-r", str(FPS),
       "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2"]
VIDEO_BITRATE_KBPS: int | None = None


def set_video_bitrate(target_kbps: int) -> None:
    global VIDEO_BITRATE_KBPS
    VIDEO_BITRATE_KBPS = max(1, int(target_kbps))


def _encoding_args() -> list[str]:
    if VIDEO_BITRATE_KBPS is None:
        return ENC
    return [
        "-c:v", "libx264", "-preset", "veryfast",
        "-b:v", f"{VIDEO_BITRATE_KBPS}k",
        "-maxrate", f"{int(VIDEO_BITRATE_KBPS * 1.12)}k",
        "-bufsize", f"{VIDEO_BITRATE_KBPS * 2}k",
        "-pix_fmt", "yuv420p", "-r", str(FPS),
        "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2",
    ]


def reencode_for_telegram(src: str, dst: str, target_mib: int = 42) -> None:
    duration = max(probe_duration(src), 1)
    target_kbps = max(
        100,
        int((target_mib * 1024 * 1024 * 8) / (duration * 1000)) - 192,
    )
    run([
        "ffmpeg", "-y", "-loglevel", "error", "-i", src,
        "-map", "0:v:0", "-map", "0:a?",
        "-c:v", "libx264", "-preset", "ultrafast",
        "-b:v", f"{target_kbps}k",
        "-maxrate", f"{int(target_kbps * 1.12)}k",
        "-bufsize", f"{int(target_kbps * 2.0)}k",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2",
        "-movflags", "+faststart", dst,
    ])


def run(cmd: list[str]) -> None:
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        tail = "\n".join((p.stderr or p.stdout or "").strip().splitlines()[-20:])
        raise RuntimeError(f"ffmpeg failed ({p.returncode}):\n{tail}")


def probe_duration(path: str) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", path],
        capture_output=True, text=True, check=True).stdout.strip()
    return float(out)


def _textfile(work: str, name: str, text: str) -> str:
    """drawtext reads its text from a file, sidestepping every escaping rule.

    Headlines contain colons, commas, apostrophes and percent signs — each of
    which means something inside a filtergraph.
    """
    path = os.path.join(work, name)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path.replace("\\", "/")


def _filter_path(path: str) -> str:
    """Escape a filesystem path for a quoted FFmpeg filter option."""
    return path.replace("\\", "/").replace(":", "\\:").replace("'", "\\'")


def probe_size(path: str) -> tuple[int, int]:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height", "-of", "csv=p=0:s=x", path],
        capture_output=True, text=True, check=True).stdout.strip()
    w, h = out.split("x")[:2]
    return int(w), int(h)


def framing(presenter: str, variant: int) -> str:
    """A locked-off camera angle. Cutting between these supplies the movement.

    Every crop is computed once and never animated, so there is nothing to
    judder. The subject sits right of centre in the source, so tighter framings
    bias that way rather than cropping the middle.
    """
    sw, sh = probe_size(presenter)
    ar = W / H
    fw = min(sw, int(sh * ar))          # widest 16:9 crop the source allows
    fh = int(fw / ar)

    # (fraction of the full frame, horizontal bias 0..1): wide, medium, close
    presets = [(1.00, 0.50), (0.82, 0.62), (0.68, 0.66), (0.88, 0.40)]
    scale, bias = presets[variant % len(presets)]

    cw = max(int(fw * scale) // 2 * 2, 320)
    ch = max(int(cw / ar) // 2 * 2, 180)
    x = max(0, min(int((sw - cw) * bias), sw - cw))
    y = max(0, min(int((sh - ch) * 0.42), sh - ch))   # keeps heads high
    return f"crop={cw}:{ch}:{x}:{y},scale={W}:{H},setsar=1"


# Trimming both ends of every synthesised sentence. edge-tts pads each clip with
# roughly a quarter-second of silence at the front and a third at the back, and
# because the bulletin is built one sentence at a time those pads stack at every
# join — measured at ~0.63s per sentence, close to a minute of dead air across a
# six-minute read. Trimming them and inserting a deliberate, much shorter gap is
# what makes the delivery sound continuous rather than stop-start.
TRIM = ("silenceremove=start_periods=1:start_silence=0:start_threshold=-50dB"
        ":detection=peak,areverse,"
        "silenceremove=start_periods=1:start_silence=0.15:start_threshold=-50dB"
        ":detection=peak,areverse")


def trim_silence(src: str, dst: str) -> float:
    """Strip leading/trailing silence, return the trimmed duration."""
    run(["ffmpeg", "-y", "-loglevel", "error", "-i", src,
         "-af", TRIM, "-ar", "48000", "-ac", "1", dst])
    return probe_duration(dst)


def trim_leading_silence(src: str, dst: str) -> str:
    """Remove only the TTS lead-in before using a fixed anchor lip-sync clip."""
    run(["ffmpeg", "-y", "-loglevel", "error", "-i", src,
         "-af", "silenceremove=start_periods=1:start_threshold=-45dB:"
               "detection=peak,asetpts=PTS-STARTPTS",
         "-c:a", "libmp3lame", "-q:a", "3", dst])
    return dst


def silence(work: str, seconds: float, name: str) -> str:
    path = os.path.join(work, name)
    run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
         "-i", "anullsrc=r=48000:cl=mono", "-t", f"{seconds:.3f}", path])
    return path


def pad_audio_tail(src: str, dst: str, seconds: float) -> str:
    """Add a beat of silence to the end of a narration clip.

    A newsreader finishes a story and holds for a moment before moving on.
    Segments joined back to back drop that beat and the bulletin feels rushed;
    a short trailing pause on each topic restores it. It also gives the scene
    crossfade clean silence to dissolve over, so no spoken word gets blended
    into the next story.
    """
    run(["ffmpeg", "-y", "-loglevel", "error", "-i", src,
         "-af", f"apad=pad_dur={seconds:.3f}",
         "-c:a", "libmp3lame", "-q:a", "3", dst])
    return dst


# The broadcast speech chain. Raw TTS comes out quiet and dynamically flat-
# footed — peaks well below full scale, energy that sags mid-sentence — which
# on a phone speaker reads as a weak, unfocused voice. Rolling off the rumble,
# adding a gentle presence EQ, compressing 2.8:1 and normalising to a loud
# broadcast target (-15 LUFS) gives the read the up-front presence of a
# transmitted signal. Applied once per finished narration, never per sentence
# (per-sentence normalisation would pump the level between lines).
SPEECH = ("highpass=f=75,"
          "equalizer=f=160:width_type=q:w=1.2:g=2,"
          "equalizer=f=3800:width_type=q:w=1.4:g=1.8,"
          "acompressor=threshold=-18dB:ratio=2.8:attack=10:release=180:makeup=3.5dB,"
          "loudnorm=I=-15:TP=-1.2:LRA=11")


def master_speech(src: str, dst: str) -> str:
    """Run a finished narration clip through the broadcast speech chain."""
    run(["ffmpeg", "-y", "-loglevel", "error", "-i", src,
         "-af", SPEECH, "-ar", "48000", dst])
    return dst


def join_audio(work: str, pieces: list[str], out: str) -> None:
    listing = os.path.join(work, os.path.basename(out) + ".txt")
    with open(listing, "w") as f:
        for p in pieces:
            f.write(f"file '{os.path.abspath(p)}'\n")
    run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
         "-i", listing, "-af", SPEECH,
         "-c:a", "libmp3lame", "-q:a", "3", out])


def _still_shot(image: str, out: str, seconds: float,
                zoom: float, px: float, py: float) -> str:
    """One locked-off full-frame shot of a still: scaled, cropped, no motion.

    zoom 1.0 is the whole picture filling the frame; a larger zoom is a tighter
    crop. px/py place the crop window across the leftover width/height
    (0 = left/top edge, 0.5 = centred, 1 = right/bottom edge).
    """
    vf = (f"scale={int(W * zoom)}:{int(H * zoom)}"
          f":force_original_aspect_ratio=increase,"
          f"crop={W}:{H}:(iw-ow)*{px:.2f}:(ih-oh)*{py:.2f},setsar=1")
    run(["ffmpeg", "-y", "-loglevel", "error", "-loop", "1", "-i", image,
         "-vf", vf, "-t", f"{seconds + 0.3:.2f}", "-r", str(FPS),
         "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", out])
    return out


def make_backdrop(work: str, image: str, name: str, seconds: float,
                  variant: int = 0) -> str:
    """A full-frame background from a still — locked off, nothing drifts.

    The story's own photograph fills the whole screen instead of sitting in a
    little over-the-shoulder panel. It used to carry a slow Ken Burns push-in,
    but however it was smoothed, a constantly creeping background reads as
    shaky and pulls the eye away from the anchor and the words — the viewer
    said as much — so the photograph now sits rock-still, like a broadcast
    full-screen graphic.

    A single frozen frame would go dead over a long story, so past ~15 seconds
    the still becomes a short sequence of DIFFERENT static framings — the full
    picture, then a tighter crop on its subject — dissolving slowly from one
    to the next. The view changes; nothing ever moves.
    """
    out = os.path.join(work, name)
    # the tighter framings bias toward the upper third, where a news
    # photograph's subject usually is; the variant alternates which side the
    # closest crop favours so consecutive topics aren't framed identically
    side = 0.33 if variant % 2 else 0.67
    framings = [(1.0, 0.5, 0.5), (1.22, 0.5, 0.3), (1.45, side, 0.35)]
    shots = max(1, min(3, int(round(seconds / 15))))
    if shots == 1:
        return _still_shot(image, out, seconds, *framings[variant % 3])
    fade = 0.8
    share = (seconds + fade * (shots - 1)) / shots
    parts = [_still_shot(image, os.path.join(work, f"{name}.s{j}.mp4"),
                         share, *framings[j])
             for j in range(shots)]
    try:
        _xfade_join(parts, out, fade)
        return out
    except RuntimeError as e:
        print(f"  framing join failed ({str(e)[:80]}) — single framing",
              file=sys.stderr)
        return _still_shot(image, out, seconds, *framings[0])


def _xfade_join(parts: list[str], out: str, fade: float = 0.6) -> None:
    """Join silent video clips, dissolving each into the next (no audio legs)."""
    durs = [probe_duration(p) for p in parts]
    inputs: list[str] = []
    for p in parts:
        inputs += ["-i", p]
    vf, acc, vp = [], durs[0], "0:v"
    for i in range(1, len(parts)):
        d = min(fade, durs[i], acc)
        off = max(acc - d, 0.0)
        vf.append(f"[{vp}][{i}:v]xfade=transition=fade:duration={d:.3f}"
                  f":offset={off:.3f}[v{i}]")
        acc = off + durs[i]
        vp = f"v{i}"
    run(["ffmpeg", "-y", "-loglevel", "error", *inputs,
         "-filter_complex", ";".join(vf), "-map", f"[{vp}]",
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
         "-pix_fmt", "yuv420p", "-r", str(FPS), out])


def make_backdrop_multi(work: str, images: list[str], name: str,
                        seconds: float, variant: int = 0) -> str:
    """A full-frame background that moves through SEVERAL stills in turn.

    A topic often tells two or three stories; holding one photograph for a
    minute both bores the eye and mislabels the later stories. Each image gets
    an equal share of the scene as a locked-off shot, dissolving into the
    next as the narration advances. Falls back to the first image alone if the
    join fails — a single still is still a working scene.
    """
    if len(images) == 1:
        return make_backdrop(work, images[0], name, seconds, variant)
    fade = 0.6
    share = (seconds + fade * (len(images) - 1)) / len(images)
    parts = [make_backdrop(work, img, f"{name}.{j}.mp4", share, variant + j)
             for j, img in enumerate(images)]
    out = os.path.join(work, name)
    try:
        _xfade_join(parts, out, fade)
        return out
    except RuntimeError as e:
        print(f"  multi-photo join failed ({str(e)[:80]}) — single photo",
              file=sys.stderr)
        return make_backdrop(work, images[0], f"solo_{name}", seconds, variant)


def make_video_backdrop(work: str, clip: str, name: str, seconds: float) -> str:
    """A sharp centered clip over a softened, full-frame version of itself.

    The blurred fill prevents vertical and 4:3 source video from getting black
    bars, while the sharp foreground preserves its original aspect ratio.
    """
    out = os.path.join(work, name)
    run(["ffmpeg", "-y", "-loglevel", "error",
         "-stream_loop", "-1", "-t", f"{seconds + 0.3:.2f}", "-i", clip, "-an",
         "-filter_complex",
         f"[0:v]split[bgsrc][fgsrc];"
         f"[bgsrc]scale={W}:{H}:force_original_aspect_ratio=increase,"
         f"crop={W}:{H},boxblur=25:5,eq=brightness=-0.22,setsar=1[bg];"
         f"[fgsrc]scale={W}:{H}:force_original_aspect_ratio=decrease:"
         f"force_divisible_by=2,setsar=1[fg];"
         f"[bg][fg]overlay=x=(W-w)/2:y=(H-h)/2,setsar=1[v]",
         "-map", "[v]",
         "-r", str(FPS), "-c:v", "libx264", "-preset", "veryfast",
         "-pix_fmt", "yuv420p", "-t", f"{seconds + 0.3:.2f}", out])
    return out


# ----------------------------------------------------------------------------
# Score. Synthesised note by note — no licensing, no download, identical every
# night, which is the point: a signature theme is what turns a daily video into
# a programme people recognise from the first second.
#
# Everything is in A minor at 126 bpm. The THEME (over the title and the
# anchor's greeting) is a driving eighth-note bass with timpani hits and a
# rising four-note motif; the UNDERSCORE (under the stories) is the same pulse
# stripped to a whisper — a ticking eighth, a walking quarter-note bass through
# Am-F-C-G and a low pad — so the show keeps momentum without the music ever
# competing with the voice (the sidechain in add_music handles the rest).
# ----------------------------------------------------------------------------
_BAR = 60.0 / 126 * 4                     # one 4/4 bar at 126 bpm  (~1.905s)
_E8, _Q4 = _BAR / 8, _BAR / 4


def _note(work: str, name: str, freq: float, dur: float, vol: float,
          bright: float = 0.35, attack: float = 0.008) -> str:
    """One plucked note: a sine with two harmonics and a fast decay."""
    path = os.path.join(work, name)
    if os.path.exists(path):
        return path
    graph = (f"sine=r=48000:frequency={freq:.2f}:duration={dur:.4f},"
             f"volume={vol:.3f}[a];"
             f"sine=r=48000:frequency={freq * 2:.2f},volume={vol * bright:.3f}[b];"
             f"sine=r=48000:frequency={freq * 3:.2f},volume={vol * bright * 0.4:.3f}[c];"
             f"[a][b][c]amix=inputs=3:normalize=0:duration=first,"
             f"afade=t=in:st=0:d={attack},"
             f"afade=t=out:st={attack:.3f}:d={max(dur - attack, 0.03):.4f},"
             f"aformat=channel_layouts=stereo")
    run(["ffmpeg", "-y", "-loglevel", "error", "-filter_complex", graph,
         "-t", f"{dur:.4f}", path])
    return path


def _rest(work: str, name: str, seconds: float) -> str:
    """Stereo silence for score tracks. The narration-gap silence() is MONO,
    and the concat demuxer stream-copies whatever format the first file has —
    mixing the two halves or doubles every following clip's duration."""
    path = os.path.join(work, name)
    run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
         "-i", "anullsrc=r=48000:cl=stereo", "-t", f"{seconds:.4f}", path])
    return path


def _seq(work: str, name: str, files: list[str]) -> str:
    """Concatenate note files (repeats welcome) into one track."""
    listing = os.path.join(work, f"{name}.txt")
    with open(listing, "w") as f:
        for p in files:
            f.write(f"file '{os.path.abspath(p)}'\n")
    path = os.path.join(work, name)
    run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
         "-i", listing, "-c", "copy", path])
    return path


def _mix(work: str, name: str, tracks: list[str], post: str = "") -> str:
    path = os.path.join(work, name)
    inputs: list[str] = []
    for t in tracks:
        inputs += ["-i", t]
    labels = "".join(f"[{i}:a]" for i in range(len(tracks)))
    graph = (f"{labels}amix=inputs={len(tracks)}:normalize=0:duration=longest"
             f"{',' + post if post else ''}")
    run(["ffmpeg", "-y", "-loglevel", "error", *inputs,
         "-filter_complex", graph, path])
    return path


def build_theme(work: str) -> str:
    """The opening signature (~9s): pulse, timpani, and a rising motif."""
    A2, F2, G2 = 110.0, 87.31, 98.0
    A3, E4 = 220.0, 329.63
    A4, C5, D5, E5 = 440.0, 523.25, 587.33, 659.26

    bass = {f: _note(work, f"tb{int(f)}.wav", f, _E8, 0.46, bright=0.6)
            for f in (A2, F2, G2)}
    bass_track = _seq(work, "theme_bass.wav",
                      [bass[A2]] * 16 + [bass[F2]] * 8 + [bass[G2]] * 8)

    ost = [_note(work, "to220.wav", A3, _E8, 0.14, bright=0.6),
           _note(work, "to330.wav", E4, _E8, 0.11, bright=0.6)]
    ost_track = _seq(work, "theme_ost.wav", ost * 16)

    # timpani plus a low noise impact — the drum needs skin, not just pitch
    hit = os.path.join(work, "timp.wav")
    run(["ffmpeg", "-y", "-loglevel", "error", "-filter_complex",
         f"sine=r=48000:frequency=58:duration={_BAR:.4f},volume=0.85,"
         f"afade=t=out:st=0.01:d={_BAR - 0.02:.4f},lowpass=f=180[k];"
         f"anoisesrc=r=48000:colour=pink:seed=3:duration=0.3,volume=0.5,"
         f"lowpass=f=900,afade=t=out:st=0.005:d=0.28[n];"
         f"[k][n]amix=inputs=2:normalize=0:duration=first,"
         f"aformat=channel_layouts=stereo", "-t", f"{_BAR:.4f}", hit])
    gap = _rest(work, "timp_gap.wav", _BAR)
    hit_track = _seq(work, "theme_hits.wav", [hit, gap, hit, gap])

    motif_files = [_rest(work, "motif_rest.wav", _BAR * 2)]
    for i, (f, d) in enumerate([(A4, _Q4), (C5, _Q4), (E5, _Q4), (D5, _Q4),
                                (C5, _Q4), (D5, _Q4), (E5, _Q4 * 2)]):
        motif_files.append(_note(work, f"tm{i}.wav", f, d, 0.30, bright=0.45,
                                 attack=0.015))
    # a held open fifth lands the theme
    tail = os.path.join(work, "theme_tail.wav")
    run(["ffmpeg", "-y", "-loglevel", "error", "-filter_complex",
         f"sine=r=48000:frequency={A4},volume=0.22[a];"
         f"sine=r=48000:frequency={E5},volume=0.17[b];"
         f"[a][b]amix=inputs=2:normalize=0,afade=t=in:st=0:d=0.05,"
         f"afade=t=out:st=0.3:d=1.3,aformat=channel_layouts=stereo",
         "-t", "1.6", tail])
    motif_files.append(tail)
    motif_track = _seq(work, "theme_motif.wav", motif_files)

    # hot master: drive it into a limiter so the theme actually LEADS the open
    # instead of murmuring under it; the underscore stays untouched and quiet
    return _mix(work, "theme.wav",
                [bass_track, ost_track, hit_track, motif_track],
                post="lowpass=f=5200,volume=2.2,"
                     "alimiter=limit=0.85:level=false,"
                     "afade=t=out:st=8.4:d=0.8")


def build_underscore(work: str) -> str:
    """~61s of quiet momentum for under the stories, loop-safe."""
    roots = [110.0, 87.31, 130.81, 98.0]          # Am, F, C, G — 2 bars each
    plucks = {r: _note(work, f"ub{int(r)}.wav", r, _Q4, 0.20, bright=0.3)
              for r in roots}
    bass_files: list[str] = []
    for r in roots:
        bass_files += [plucks[r]] * 8              # 8 quarters = 2 bars
    bass_track = _seq(work, "under_bass.wav", bass_files * 4)

    tick = os.path.join(work, "tick.wav")
    run(["ffmpeg", "-y", "-loglevel", "error", "-filter_complex",
         f"anoisesrc=r=48000:colour=pink:seed=7:duration={_E8:.4f},"
         f"highpass=f=3800,volume=0.055,"
         f"afade=t=out:st=0.004:d={_E8 - 0.01:.4f},"
         f"aformat=channel_layouts=stereo", "-t", f"{_E8:.4f}", tick])
    tick_track = _seq(work, "under_tick.wav", [tick] * 256)

    pad_files = []
    span = _BAR * 2
    for i, r in enumerate(roots):
        pad = os.path.join(work, f"upad{i}.wav")
        run(["ffmpeg", "-y", "-loglevel", "error", "-filter_complex",
             f"sine=r=48000:frequency={r},volume=0.30[a];"
             f"sine=r=48000:frequency={r * 1.5:.2f},volume=0.18[b];"
             f"sine=r=48000:frequency={r * 2:.2f},volume=0.10[c];"
             f"[a][b][c]amix=inputs=3:normalize=0,lowpass=f=480,"
             f"afade=t=in:st=0:d=0.4,afade=t=out:st={span - 0.5:.3f}:d=0.5,"
             f"aformat=channel_layouts=stereo", "-t", f"{span:.4f}", pad])
        pad_files.append(pad)
    pad_track = _seq(work, "under_pad.wav", pad_files * 4)

    return _mix(work, "underscore.wav", [bass_track, tick_track, pad_track],
                post="lowpass=f=6000")


def build_bed(work: str, seconds: float) -> str:
    """Theme, then the underscore looped to fill the bulletin."""
    theme = build_theme(work)
    under = build_underscore(work)
    t_len, u_len = probe_duration(theme), probe_duration(under)
    loops = max(int((seconds - t_len) / max(u_len, 1)) + 1, 1)
    bed = _seq(work, "bed.wav", [theme] + [under] * loops)
    return bed


def add_music(video_in: str, bed: str, out: str, level: float = 0.36) -> None:
    """Mix the bed under the finished bulletin, ducking it beneath the voice.

    sidechaincompress keys the music off the narration, so it lifts in the gaps
    and pulls back the moment anyone speaks. Measured on a real bulletin: the
    pauses go from near-silent to +16 dB while the speech level does not move at
    all. The video is stream-copied — only the audio is re-encoded.
    """
    graph = (f"[1:a]volume={level}[m];"
             f"[m][0:a]sidechaincompress=threshold=0.015:ratio=8"
             f":attack=15:release=500[duck];"
             f"[duck][0:a]amix=inputs=2:normalize=0:duration=first[out]")
    run(["ffmpeg", "-y", "-loglevel", "error", "-i", video_in,
         "-stream_loop", "-1", "-i", bed,
         "-filter_complex", graph, "-map", "0:v", "-map", "[out]",
         "-c:v", "copy", "-c:a", "aac", "-b:a", "128k",
         "-movflags", "+faststart", "-shortest", out])


# The anchor's corner-cam box, top-right below the chrome bar — the one large
# zone the lower-third (topic plate, headline, captions) never reaches.
CAM_W, CAM_H = 672, 378


def _inset_crop(src: str) -> str:
    """A head-high crop of the anchor (still or video), sized for the cam box.

    The source frames the subject a little right of centre, so the crop biases
    that way and keeps heads high rather than cropping the middle.
    """
    sw, sh = probe_size(src)
    cw = min(sw, int(sh * CAM_W / CAM_H))
    cw = max(int(cw * 0.86) // 2 * 2, 320)
    ch = max(int(cw * CAM_H / CAM_W) // 2 * 2, 180)
    x = max(0, min(int((sw - cw) * 0.52), sw - cw))
    y = max(0, min(int((sh - ch) * 0.24), sh - ch))       # heads high
    return f"crop={cw}:{ch}:{x}:{y},scale={CAM_W}:{CAM_H},setsar=1"


def _anchor_inset(presenter: str) -> str:
    return (f"[2:v]{_inset_crop(presenter)},"
            f"drawbox=x=0:y=0:w=iw:h=ih:color=white@0.9:t=3[ins]")


def anchor_loop(work: str, anchor: str, seconds: float, vf: str,
                name: str) -> str:
    """The animated anchor, framed by `vf` and looped to the scene length.

    The generated anchor clip runs about ten seconds; a scene runs far longer,
    and a hard loop jumps at the seam because the pose at the end never matches
    the start. Playing the clip forward and then in reverse makes the join
    continuous by construction, and motion this subtle (blinks, small head
    moves) reads naturally in either direction. The framing is applied BEFORE
    the reverse so only small frames are buffered.
    """
    pp = os.path.join(work, f"pp_{name}")
    run(["ffmpeg", "-y", "-loglevel", "error", "-i", anchor,
         "-filter_complex",
         f"[0:v]{vf},split[a][b];[b]reverse[r];[a][r]concat=n=2:v=1[v]",
         "-map", "[v]", "-an", "-c:v", "libx264", "-preset", "veryfast",
         "-crf", "20", "-pix_fmt", "yuv420p", "-r", str(FPS), pp])
    out = os.path.join(work, name)
    run(["ffmpeg", "-y", "-loglevel", "error",
         "-stream_loop", "-1", "-t", f"{seconds + 0.3:.2f}", "-i", pp,
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
         "-pix_fmt", "yuv420p", "-r", str(FPS),
         "-t", f"{seconds + 0.3:.2f}", out])
    return out


def render_scene(work: str, presenter: str, audio: str, srt: str, topic: str,
                 headline: str, brand: str, date_text: str, ticker: str,
                 variant: int, elapsed: float, total: float, out: str,
                 backdrop: str | None = None, credit: str = "",
                 anchor_video: str | None = None, badge: str = "",
                 backdrop_is_image: bool = False) -> None:
    """One topic.

    When the story has its own footage or photograph, that fills the screen
    with a slow move and the anchor rides along in a corner cam — the immersive
    layout. With no picture, the anchor holds the full frame instead (the
    fallback), so a topic with no usable image still renders cleanly.

    Over either base sit the same broadcast furniture: the top brand bar, a
    topic plate that slides in, the story headline, a scrolling ticker, the
    bulletin progress bar and the spoken captions.
    """
    seconds = probe_duration(audio)

    bf = _textfile(work, "brand.txt", brand)
    df = _textfile(work, "date.txt", date_text)
    tf = _textfile(work, f"topic{variant}.txt", topic.upper())
    hf = _textfile(work, f"head{variant}.txt", headline) if headline else ""
    kf = _textfile(work, "ticker.txt", ticker) if ticker else ""
    cf = _textfile(work, f"credit{variant}.txt", credit) if credit else ""
    bdg = _textfile(work, f"badge{variant}.txt", badge) if badge else ""

    subs = ""
    if srt and os.path.exists(srt) and os.path.getsize(srt) > 20:
        subs = (
            f",subtitles='{_filter_path(srt)}':"
            f"fontsdir='{_filter_path(BUNDLED_FONT_DIR)}':force_style="
            f"'FontName={SUBTITLE_FONT_NAME},Alignment=2,MarginV=240,Fontsize=22,"
            "PrimaryColour=&H00FFFFFF,OutlineColour=&H80000000,"
            "BorderStyle=1,Outline=2,Shadow=1'")

    def chrome(show_credit: bool) -> str:
        c = [
            f"drawbox=x=0:y=0:w=iw:h=78:color={NAVY}@0.94:t=fill",
            f"drawbox=x=0:y=78:w=iw:h=4:color={RED}:t=fill",
            f"drawtext=fontfile={BOLD}:textfile={bf}:fontcolor=white:fontsize=34:x=45:y=22",
            f"drawtext=fontfile={REGULAR}:textfile={df}:fontcolor={PALE}:fontsize=27:x=w-tw-45:y=26",
        ]
        # A stepped alpha ramp gives the lower third and captions a soft
        # gradient instead of a hard-edged solid scrim.
        for i in range(14):
            y = H - 322 + i * 23
            alpha = 0.04 + i * 0.032
            c.append(
                f"drawbox=x=0:y={y}:w=iw:h=23:"
                f"color=black@{alpha:.3f}:t=fill")
        # topic plate slides in over the first half second, then holds
        c.append(
            f"drawtext=fontfile={BOLD}:textfile={tf}:fontcolor=white:fontsize=38"
            f":box=1:boxcolor={RED}@0.96:boxborderw=22"
            f":x='-840+min(t/0.5\\,1)*882':y=771")
        if bdg:
            # a small white flag above the topic plate ("TOP STORY")
            c.append(
                f"drawtext=fontfile={BOLD}:textfile={bdg}:fontcolor={NAVY}"
                f":fontsize=24:box=1:boxcolor=white@0.95:boxborderw=10"
                f":x=48:y=718:alpha='min(max((t-0.4)/0.3\\,0)\\,1)'")
        if hf:
            # the story headline sits just under the topic plate; captions get
            # the clear band below it (see the ASS MarginV) so they never overlap
            c.append(
                f"drawtext=fontfile={BOLD}:textfile={hf}:fontcolor=white:fontsize=36"
                f":x=48:y=834:alpha='min(max((t-0.55)/0.4\\,0)\\,1)'")
        if show_credit and cf:
            # Commons licences require attribution, printed top-left under the bar
            c.append(
                f"drawtext=fontfile={REGULAR}:textfile={cf}:fontcolor=white@0.72"
                f":fontsize=20:box=1:boxcolor=black@0.42:boxborderw=8:x=45:y=96"
                f":alpha='min(max((t-0.8)/0.5\\,0)\\,1)'")
        if kf:
            # ticker scrolls at ~95 px/s — fast enough that whole-pixel steps are
            # invisible
            c.append(f"drawbox=x=0:y=ih-48:w=iw:h=40:color={NAVY}@0.96:t=fill")
            c.append(
                f"drawtext=fontfile={REGULAR}:textfile={kf}:fontcolor={PALE}"
                f":fontsize=24:y=H-40:x='w-mod(t*142\\,w+tw)'")
        # no fade-in from black here: the bulletin joins scenes with a
        # dissolve, and dissolving INTO a clip whose first frames are black
        # makes every topic change dip through darkness instead of blending
        # picture into picture
        return ",".join(c)

    prog = f"color=c={RED}@0.9:s={W}x8:r={FPS}:d={seconds + 1}"
    story_prog = f"color=c={RED}@0.9:s={W}x4:r={FPS}:d={seconds + 0.1}"

    # 1. Immersive: full-frame story footage + anchor corner cam. The cam is
    # the LIVING anchor when an animated anchor clip exists — a looping video
    # framed exactly like the still would have been — and the still otherwise.
    if backdrop and os.path.exists(backdrop):
        cam_in = ["-loop", "1", "-framerate", str(FPS), "-i", presenter]
        ins = _anchor_inset(presenter)
        if anchor_video and os.path.exists(anchor_video):
            try:
                loop = anchor_loop(work, anchor_video, seconds,
                                   _inset_crop(anchor_video),
                                   f"cam{variant}.mp4")
                cam_in = ["-i", loop]
                ins = (f"[2:v]drawbox=x=0:y=0:w=iw:h=ih"
                       f":color=white@0.9:t=3[ins]")
            except RuntimeError as e:
                print(f"  anchor loop failed ({str(e)[:80]}) — still cam",
                      file=sys.stderr)
        # a touch of shade under the bar gives the credit line contrast; the
        # lower-third scrim is drawn in chrome()
        if backdrop_is_image:
            final_frame = max(int(seconds * FPS) - 1, 1)
            zoom = f"min(1+0.04*on/{final_frame}\\,1.04)"
            motion = (f"scale=3840:2160:force_original_aspect_ratio=increase:"
                      f"flags=lanczos,crop=3840:2160,"
                      f"zoompan=z='{zoom}'"
                      f":x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
                      f":d=1:s={W}x{H}:fps={FPS},")
        else:
            motion = ""
        bg = (f"[0:v]{motion}drawbox=x=0:y=0:w=iw:h=180:"
              f"color=black@0.28:t=fill[bg]")
        bar = (f"[bg][3:v]overlay=x='W*(({elapsed}+t)/{max(total, 1)}-1)'"
               f":y=H-8:eval=frame[bgp]")
        # the cam slides in from the right and parks top-right below the bar
        cam = (f"[bgp][ins]overlay=eval=frame"
               f":x='W-min(t/0.5\\,1)*(w+36)':y=105[cam]")
        graph = (
            f"{ins};{bg};{bar};{cam};[cam]{chrome(True)}{subs}[decorated];"
            f"[decorated][4:v]overlay="
            f"x='-W+W*min(t/{max(seconds, 0.001):.3f}\\,1)'"
            f":y=H-322:eval=frame[v]")
        try:
            run(["ffmpeg", "-y", "-loglevel", "error",
                 "-i", backdrop,
                 "-i", audio,
                 *cam_in,
                 "-f", "lavfi", "-i", prog,
                 "-f", "lavfi", "-i", story_prog,
                 "-filter_complex", graph,
                 "-map", "[v]", "-map", "1:a", *_encoding_args(),
                 "-shortest", out])
            return
        except RuntimeError as e:
            print(f"  scene '{topic}' immersive render failed: {e}",
                  file=sys.stderr)

    # 2. Fallback: the anchor holds the full frame (no usable picture) — the
    # animated anchor looped and framed when available, the still otherwise.
    bar = (f"[bg][2:v]overlay=x='W*(({elapsed}+t)/{max(total, 1)}-1)'"
           f":y=H-8:eval=frame[p]")
    story_overlay = (
        f"[decorated][3:v]overlay="
        f"x='-W+W*min(t/{max(seconds, 0.001):.3f}\\,1)'"
        f":y=H-322:eval=frame[v]")
    plain = f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H}"
    if anchor_video and os.path.exists(anchor_video):
        try:
            loop = anchor_loop(work, anchor_video, seconds,
                               framing(anchor_video, variant),
                               f"full{variant}.mp4")
            graph = (
                f"[0:v]null[bg];{bar};[p]{chrome(False)}{subs}[decorated];"
                f"{story_overlay}")
            run(["ffmpeg", "-y", "-loglevel", "error",
                 "-i", loop,
                 "-i", audio,
                 "-f", "lavfi", "-i", prog,
                 "-f", "lavfi", "-i", story_prog,
                 "-filter_complex", graph,
                 "-map", "[v]", "-map", "1:a", *_encoding_args(),
                 "-shortest", out])
            return
        except RuntimeError as e:
            print(f"  scene '{topic}' animated-anchor render failed "
                  f"({str(e)[:100]}) — still anchor", file=sys.stderr)
    for label, base in (("framed", framing(presenter, variant)), ("plain", plain)):
        graph = (
            f"[0:v]{base}[bg];{bar};[p]{chrome(False)}{subs}[decorated];"
            f"{story_overlay}")
        try:
            run(["ffmpeg", "-y", "-loglevel", "error",
                 "-loop", "1", "-framerate", str(FPS), "-i", presenter,
                 "-i", audio,
                 "-f", "lavfi", "-i", prog,
                 "-f", "lavfi", "-i", story_prog,
                 "-filter_complex", graph,
                 "-map", "[v]", "-map", "1:a", *_encoding_args(),
                 "-shortest", out])
            return
        except RuntimeError as e:
            print(f"  scene '{topic}' {label} render failed: {e}", file=sys.stderr)
    raise RuntimeError(f"could not render scene: {topic}")


def render_headlines(work: str, items: list[tuple[str, str, str, float]],
                     out: str) -> None:
    """The spoken opening headlines — the anchor's VOICE over the pictures.

    Silent pictures before a bulletin read as a glitch; every real newsroom
    opens with voiced headlines ("Tonight: ...") over the footage, each shot
    held exactly as long as its line takes to say, then a quick dissolve to
    the next — the half-second pad on each shot gives the blend room without
    touching the spoken line. Each item is (backdrop, display text, narration
    wav, narration seconds); the wav is the anchor's own voice reading it.
    """
    chip = _textfile(work, "tonight.txt", "TONIGHT")
    parts = []
    for i, (backdrop, text, wav, dur) in enumerate(items):
        span = dur + 0.5
        # break the tease onto at most two lines so the type stays big
        words, lines, cur = text.split(), [], ""
        for w in words:
            if cur and len(cur) + len(w) + 1 > 34:
                lines.append(cur)
                cur = w
            else:
                cur = f"{cur} {w}".strip()
        if cur:
            lines.append(cur)
        hf = _textfile(work, f"hl{i}.txt", "\n".join(lines[:2]))
        piece = os.path.join(work, f"hl{i}.mp4")
        chain = ",".join([
            "drawbox=x=0:y=ih-400:w=iw:h=400:color=black@0.5:t=fill",
            f"drawtext=fontfile={BOLD}:textfile={chip}:fontcolor=white:fontsize=30"
            f":box=1:boxcolor={RED}@0.96:boxborderw=16:x=48:y=60",
            f"drawtext=fontfile={BOLD}:textfile={hf}:fontcolor=white:fontsize=54"
            f":line_spacing=14:x=48:y=790:alpha='min(t/0.25\\,1)'",
        ])
        run(["ffmpeg", "-y", "-loglevel", "error", "-i", backdrop, "-i", wav,
             "-filter_complex",
             f"[0:v]{chain}[v];[1:a]apad,aformat=channel_layouts=stereo[a]",
             "-map", "[v]", "-map", "[a]", *_encoding_args(),
             "-t", f"{span:.2f}", piece])
        parts.append(piece)
    crossfade_concat(parts, out, 0.35)


def _speech_onset(path: str) -> float:
    """Seconds of leading quiet before the first audible sound in a file."""
    p = subprocess.run(
        ["ffmpeg", "-i", path, "-af", "silencedetect=noise=-35dB:d=0.05",
         "-f", "null", "-"], capture_output=True, text=True)
    first_start = re.search(r"silence_start: (-?[0-9.]+)", p.stderr or "")
    first_end = re.search(r"silence_end: ([0-9.]+)", p.stderr or "")
    # leading silence shows up as a silence window starting at ~0; if the
    # first silence starts later, the audio begins immediately
    if first_start and float(first_start.group(1)) < 0.05 and first_end:
        return float(first_end.group(1))
    return 0.0


def render_anchor_talk(work: str, clip: str, voice: str, brand: str,
                       date_text: str, out: str) -> None:
    """The anchor on camera, actually speaking a fixed line — full frame.

    The clip is lip-synced to `voice` (the same edge-tts voice as the
    narration), and that mp3 is muxed over the video regardless of any audio
    the generator produced, so the man on screen always speaks in exactly the
    narration's voice. Only the brand bar rides on top — the moment is the
    anchor, not the furniture.

    Sync is MEASURED, not assumed: the generated clip's own audio track says
    when the mouth starts moving, the mp3 says when the voice starts, and the
    mux shifts the voice by the difference — so a generator that opens on a
    beat of composure before the first word no longer reads as bad dubbing.
    """
    seconds = probe_duration(clip)
    trimmed_voice = os.path.join(
        work, os.path.splitext(os.path.basename(out))[0] + "_leadtrim.mp3")
    trim_leading_silence(voice, trimmed_voice)
    voice = trimmed_voice
    sync = ""
    try:
        offset = _speech_onset(clip) - _speech_onset(voice)
        if offset > 0.04:
            sync = f"adelay={int(round(offset * 1000))}:all=1,"
            print(f"    anchor sync: voice delayed {offset:.2f}s to the mouth")
        elif offset < -0.04:
            sync = f"atrim=start={-offset:.3f},asetpts=PTS-STARTPTS,"
            print(f"    anchor sync: voice advanced {-offset:.2f}s to the mouth")
    except Exception:
        pass
    bf = _textfile(work, "brand.txt", brand)
    df = _textfile(work, "date.txt", date_text)
    chain = ",".join([
        f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1",
        f"drawbox=x=0:y=0:w=iw:h=78:color={NAVY}@0.94:t=fill",
        f"drawbox=x=0:y=78:w=iw:h=4:color={RED}:t=fill",
        f"drawtext=fontfile={BOLD}:textfile={bf}:fontcolor=white:fontsize=34:x=45:y=22",
        f"drawtext=fontfile={REGULAR}:textfile={df}:fontcolor={PALE}:fontsize=27:x=w-tw-45:y=26",
    ])
    run(["ffmpeg", "-y", "-loglevel", "error", "-i", clip, "-i", voice,
         "-filter_complex",
         f"[0:v]{chain}[v];[1:a]{sync}{SPEECH},apad,"
         f"aformat=channel_layouts=stereo[a]",
         "-map", "[v]", "-map", "[a]", *_encoding_args(),
         "-t", f"{seconds:.2f}", out])


def render_card(work: str, seconds: float, lines: list[tuple[str, int, str]],
                out: str, wipe: bool = True, bg_video: str | None = None,
                fade_out: bool = False) -> None:
    """Title or outro card: stacked text over a background.

    The background is the branded animated sting when one exists (looped to
    length and shaded so the lockup stays crisp — the text itself is always
    drawn here, never baked into generated footage, so it renders pin-sharp
    and never garbles), and the flat navy card otherwise. A sting that fails
    to decode degrades to the flat card rather than losing the bulletin.

    fade_out is for the FINAL card only: mid-bulletin cards hand over via the
    join's dissolve, and fading to black first would put a dark dip inside it.
    """
    y_title, y_rule = 360, 495
    parts = []
    for i, (text, size, color) in enumerate(lines):
        tf = _textfile(work, f"card_{os.path.basename(out)}_{i}.txt", text)
        y = y_title if i == 0 else y_rule + 60 + (i - 1) * 69
        fade = f":alpha='min(max((t-{0.3 + i * 0.25})/0.5\\,0)\\,1)'"
        parts.append(
            f"drawtext=fontfile={BOLD if size > 45 else REGULAR}:textfile={tf}"
            f":fontcolor={color}:fontsize={size}:x=(w-tw)/2:y={y}{fade}")
    if fade_out:
        parts.append(f"fade=t=out:st={max(seconds - 0.5, 0.1):.2f}:d=0.5")
    chain = ",".join(parts)

    rule = f"color=c={RED}:s=780x6:r={FPS}:d={seconds}"
    slide = (f"overlay=x='min(t/0.5\\,1)*((W-780)/2+780)-780'"
             f":y={y_rule}:eval=frame")

    if bg_video and os.path.exists(bg_video):
        # sting background: fill the frame, shade it under the text
        base = (f"scale={W}:{H}:force_original_aspect_ratio=increase,"
                f"crop={W}:{H},setsar=1,"
                f"drawbox=x=0:y=0:w=iw:h=ih:color={NAVY}@0.35:t=fill")
        inputs = ["-stream_loop", "-1", "-t", str(seconds), "-i", bg_video,
                  "-f", "lavfi", "-i", f"anullsrc=r=48000:cl=stereo:d={seconds}"]
        if wipe:
            inputs += ["-f", "lavfi", "-i", rule]
            graph = f"[0:v]{base}[b0];[b0][2:v]{slide}[b];[b]{chain}[v]"
        else:
            graph = f"[0:v]{base},{chain}[v]"
        try:
            run(["ffmpeg", "-y", "-loglevel", "error", *inputs,
                 "-filter_complex", graph,
                 "-map", "[v]", "-map", "1:a", *_encoding_args(),
                 "-t", str(seconds), out])
            return
        except RuntimeError as e:
            print(f"  sting card failed ({str(e)[:80]}) — flat card",
                  file=sys.stderr)

    inputs = ["-f", "lavfi", "-i", f"color=c={NAVY}:s={W}x{H}:r={FPS}:d={seconds}",
              "-f", "lavfi", "-i", f"anullsrc=r=48000:cl=stereo:d={seconds}"]
    if wipe:
        inputs += ["-f", "lavfi", "-i", rule]
        graph = f"[0:v][2:v]{slide}[b];[b]{chain}[v]"
    else:
        graph = f"[0:v]{chain}[v]"

    run(["ffmpeg", "-y", "-loglevel", "error", *inputs,
         "-filter_complex", graph,
         "-map", "[v]", "-map", "1:a", *_encoding_args(),
         "-t", str(seconds), out])


def concat(parts: list[str], out: str) -> None:
    listing = out + ".txt"
    with open(listing, "w") as f:
        for p in parts:
            f.write(f"file '{os.path.abspath(p)}'\n")
    try:
        run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
             "-i", listing, "-c", "copy", "-movflags", "+faststart", out])
    except RuntimeError:
        # stream copy is fussy about parameter drift between parts
        print("  concat copy failed, re-encoding", file=sys.stderr)
        run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
             "-i", listing, *_encoding_args(), "-movflags", "+faststart", out])


def crossfade_concat(parts: list[str], out: str, fade: float = 0.5) -> None:
    """Join the parts, dissolving each one into the next instead of hard-cutting.

    A hard cut between topics reads as abrupt — the picture and voice of one
    story snap straight into the next. A short crossfade (xfade for the picture,
    acrossfade for the sound) dissolves them, which is how a broadcast bulletin
    moves between stories. Paired with the trailing pause on each segment, the
    dissolve happens over silence and the incoming topic eases in.

    Every clip is re-encoded, and the whole thing degrades to a plain hard-cut
    join if the filter graph fails on any input — a finished bulletin matters
    more than the dissolve.
    """
    if len(parts) < 2 or fade <= 0:
        concat(parts, out)
        return
    try:
        durs = [probe_duration(p) for p in parts]
    except Exception as e:
        print(f"  crossfade: could not probe parts ({e}) — hard cut",
              file=sys.stderr)
        concat(parts, out)
        return

    inputs: list[str] = []
    for p in parts:
        inputs += ["-i", p]

    # one transition, everywhere: the plain dissolve. Slide wipes read as a
    # slideshow effect, and mixing transition styles is what makes a join feel
    # mechanical — a broadcast blends picture into picture the same way every
    # time and lets the content change, not the effect.
    vf, af, acc, vp, ap = [], [], durs[0], "0:v", "0:a"
    for i in range(1, len(parts)):
        # a clip shorter than the fade cannot dissolve cleanly; clamp so the
        # offset never runs past the accumulated timeline
        d = min(fade, durs[i], acc)
        off = max(acc - d, 0.0)
        vf.append(f"[{vp}][{i}:v]xfade=transition=fade"
                  f":duration={d:.3f}:offset={off:.3f}[v{i}]")
        # c2=nofade: the outgoing side of the overlap is the held-beat
        # silence, so only IT fades — the incoming voice enters at full level
        # while the outgoing picture is still dissolving away (a J-cut).
        # Fading the incoming side too soft-swallowed the first word of
        # every story.
        af.append(f"[{ap}][{i}:a]acrossfade=d={d:.3f}:c2=nofade[a{i}]")
        acc = off + durs[i]
        vp, ap = f"v{i}", f"a{i}"

    graph = ";".join(vf + af)
    try:
        run(["ffmpeg", "-y", "-loglevel", "error", *inputs,
             "-filter_complex", graph, "-map", f"[{vp}]", "-map", f"[{ap}]",
             *_encoding_args(), "-movflags", "+faststart", out])
    except RuntimeError as e:
        print(f"  crossfade failed ({str(e)[:150]}) — hard cut", file=sys.stderr)
        concat(parts, out)
