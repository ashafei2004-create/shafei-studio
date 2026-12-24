#!/usr/bin/env python3
"""Shafei Studio reel editor: cut silences, transcribe, burn Arabic captions."""
import argparse, json, re, subprocess, sys
from pathlib import Path

FPS = 30


def run(cmd):
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if p.returncode:
        sys.exit("ffmpeg failed:\n" + p.stderr[-1500:])
    return p


def duration(path):
    out = run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)])
    return float(out.stdout.strip())


def speech_parts(path, noise, gap, pad):
    """Return the (start, end) parts to keep, snapped to whole frames."""
    log = run(["ffmpeg", "-hide_banner", "-i", str(path), "-vn", "-af",
               f"silencedetect=noise={noise}dB:d={gap}", "-f", "null", "-"]).stderr
    total = duration(path)
    starts = [max(0.0, float(x)) for x in re.findall(r"silence_start: (-?[\d.]+)", log)]
    ends = [float(x) for x in re.findall(r"silence_end: (-?[\d.]+)", log)]
    ends += [total] * (len(starts) - len(ends))
    parts, pos = [], 0.0
    for s, e in zip(starts, ends):
        parts.append((pos, s))
        pos = e
    parts.append((pos, total))
    merged = []
    for a, b in parts:
        if b - a < 0.12:
            continue
        a, b = max(0.0, a - pad), min(total, b + pad)
        a, b = round(a * FPS) / FPS, round(b * FPS) / FPS
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], b)
        else:
            merged.append((a, b))
    return merged, total


def cut(a):
    parts, total = speech_parts(a.video, a.noise, a.gap, a.pad)
    if not parts:
        sys.exit("No speech found. Try a lower --noise, for example -45.")
    kept = sum(e - s for s, e in parts)
    print(f"{total:.1f}s -> {kept:.1f}s, {len(parts)} parts")
    if a.dry_run:
        for s, e in parts:
            print(f"  {s:.2f} - {e:.2f}")
        return
    n = len(parts)
    frame = (f"fps={FPS},scale=1080:1920:force_original_aspect_ratio=increase,"
             f"crop=1080:1920:(iw-1080)*{a.focus}:(ih-1920)/2,setsar=1")
    graph = [f"[0:v]{frame},split={n}" + "".join(f"[v{i}]" for i in range(n)),
             f"[0:a]aresample=48000,asplit={n}" + "".join(f"[a{i}]" for i in range(n))]
    for i, (s, e) in enumerate(parts):
        fade = max(0, e - s - 0.01)
        graph.append(f"[v{i}]trim={s:.4f}:{e:.4f},setpts=PTS-STARTPTS[x{i}]")
        graph.append(f"[a{i}]atrim={s:.4f}:{e:.4f},asetpts=PTS-STARTPTS,"
                     f"afade=t=in:d=0.01,afade=t=out:st={fade:.4f}:d=0.01[y{i}]")
    graph.append("".join(f"[x{i}][y{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=1[v][m]")
    graph.append("[m]loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000[a]")
    run(["ffmpeg", "-y", "-i", str(a.video), "-filter_complex", ";".join(graph), "-map", "[v]", "-map", "[a]",
         "-c:v", "libx264", "-crf", "18", "-preset", "medium", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(a.out)])


def words(a):
    try:
        import numpy as np
        from faster_whisper import WhisperModel
    except ImportError:
        sys.exit("Missing package. Run: pip install faster-whisper")
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(a.video), "-ac", "1", "-ar", "16000",
                          "-f", "f32le", "-"], capture_output=True)
    if raw.returncode:
        sys.exit("Could not read the audio.")
    model = WhisperModel(a.model, compute_type="int8")
    segments, _ = model.transcribe(np.frombuffer(raw.stdout, np.float32), language="ar", word_timestamps=True)
    data = [{"text": w.word.strip(), "start": round(w.start, 2), "end": round(w.end, 2)}
            for s in segments for w in s.words]
    Path(a.out).write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"{len(data)} words -> {a.out}. Review the spelling before captions.")


def stamp(t):
    c = max(0, round(t * 100))
    return f"{c // 360000}:{c // 6000 % 60:02d}:{c // 100 % 60:02d}.{c % 100:02d}"


def ass_color(value):
    h = value.lstrip("#")
    return f"&H00{h[4:6]}{h[2:4]}{h[0:2]}".upper()


def captions(a):
    data = json.loads(Path(a.words).read_text(encoding="utf-8"))
    lines, line = [], []
    for w in data:
        if line and (len(line) >= a.per_line or w["start"] - line[-1]["end"] > 0.5
                     or line[-1]["text"][-1:] in ".؟!،?"):
            lines.append(line)
            line = []
        line.append(w)
    if line:
        lines.append(line)
    base, hot = ass_color(a.color), ass_color(a.highlight)
    head = ("[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\nWrapStyle: 0\n\n"
            "[V4+ Styles]\nFormat: Name,Fontname,Fontsize,PrimaryColour,OutlineColour,BackColour,Bold,"
            "BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding\n"
            f"Style: Main,{a.font},{a.size},{base},{ass_color(a.outline)},&H80000000,-1,1,6,0,2,110,110,560,-1\n\n"
            "[Events]\nFormat: Layer,Start,End,Style,Text\n")
    body = []
    for k, ln in enumerate(lines):
        limit = lines[k + 1][0]["start"] if k + 1 < len(lines) else ln[-1]["end"] + 0.4
        for i, w in enumerate(ln):
            end = ln[i + 1]["start"] if i + 1 < len(ln) else min(limit, w["end"] + 0.4)
            text = " ".join((f"{{\\c{hot}&}}{x['text']}{{\\c{base}&}}" if j == i else x["text"])
                            for j, x in enumerate(ln))
            body.append(f"Dialogue: 0,{stamp(w['start'])},{stamp(end)},Main,{text}")
    ass = Path(a.out).with_suffix(".ass")
    ass.write_text(head + "\n".join(body) + "\n", encoding="utf-8")
    safe = ass.resolve().as_posix().replace(":", "\\:").replace("'", "\\'")
    run(["ffmpeg", "-y", "-i", str(a.video), "-vf", f"ass='{safe}'", "-c:v", "libx264", "-crf", "19",
         "-preset", "medium", "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart", str(a.out)])
    print(f"{len(lines)} lines -> {a.out}")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(required=True)
    c = sub.add_parser("cut")
    c.add_argument("video"); c.add_argument("out")
    c.add_argument("--noise", type=float, default=-35)
    c.add_argument("--gap", type=float, default=0.45)
    c.add_argument("--pad", type=float, default=0.08)
    c.add_argument("--focus", type=float, default=0.5, help="0 left, 0.5 center, 1 right")
    c.add_argument("--dry-run", action="store_true")
    c.set_defaults(go=cut)
    w = sub.add_parser("words")
    w.add_argument("video"); w.add_argument("out"); w.add_argument("--model", default="small")
    w.set_defaults(go=words)
    s = sub.add_parser("captions")
    s.add_argument("video"); s.add_argument("words"); s.add_argument("out")
    s.add_argument("--font", default="Cairo"); s.add_argument("--size", type=int, default=84)
    s.add_argument("--color", default="#FFFFFF"); s.add_argument("--highlight", default="#F2B84B")
    s.add_argument("--outline", default="#18362F"); s.add_argument("--per-line", type=int, default=4)
    s.set_defaults(go=captions)
    a = p.parse_args()
    a.go(a)


if __name__ == "__main__":
    main()
