"""Export an annotated English replay without running the simulator."""
import bisect
import json
import subprocess
import sys
import tempfile
import textwrap
from datetime import datetime, timezone
from pathlib import Path

from .index import MOTIONS, fmt, prepare


def intervals(items, end):
    for i, (a, data) in enumerate(items):
        b = items[i+1][0] if i+1 < len(items) else end
        if a < b:
            yield a, b, data


SANS, MONO = "DejaVu Sans", "DejaVu Sans Mono"
WHITE, GREY, MINT, AMBER, BLUE = "F5F8FC", "AFC3D6", "54E5C4", "FFC477", "85BCFF"


def short_tz(dt):
    tz = (dt.tzname() or "").strip()
    if len(tz) > 5 and " " in tz:
        return "".join(word[0] for word in tz.split() if word).upper()
    return tz


class Page:
    """Timed boxes and labels on a 1920 × 1080 page, shared by the MP4 and the live view.

    Each item is visible for frames a <= n < b.
    """

    def __init__(self, end):
        self.end = end
        self.items = []

    def label(self, a, b, x, y, text, size=30, color=WHITE, font=SANS, bold=False, align=4):
        if a < b:
            self.items.append(dict(a=a, b=b, x=x, y=y, text=str(text), size=size, color=color,
                                   mono=font == MONO, bold=bool(bold), right=align == 6))

    def box(self, x, y, w, h, color, a=0, b=None, alpha="00"):
        b = self.end if b is None else b
        if a < b:
            item = dict(a=a, b=b, x=x, y=y, w=w, h=h, color=color)
            if alpha != "00":
                item["alpha"] = alpha
            self.items.append(item)

    def cross(self, cx, cy, r=7, t=2.2, color="859DB5", a=0, b=None):
        b = self.end if b is None else b
        if a < b:
            self.items.append(dict(a=a, b=b, x=cx, y=cy, r=r, t=t, color=color, cross=True))

    def flow(self, a, b, x, y, parts):
        if a < b and parts:
            self.items.append(dict(a=a, b=b, x=x, y=y, flow=list(parts)))


def clocks(d, count, end, frames=None, *, live=False):
    """The items that change with every frame."""
    page = Page(end)
    label, box = page.label, page.box
    fps, white, grey, mint, mono = d["fps"], WHITE, GREY, MINT, MONO
    previous = None
    stamps = [v[0] for v in d["gap"]]
    wall_points = [(0, d["start"])] + [(p["ms"], p["after"]) for p in d["pauses"]]
    jump = 0
    changes = []
    for n in range(count+1) if frames is None else frames:
        ms = min(d["duration"], round(n * 1000 / fps))
        b = n+1 if n < count else end
        while jump+1 < len(wall_points) and wall_points[jump+1][0] <= ms:
            jump += 1
        at, wall_ms = wall_points[jump]
        wall = datetime.fromtimestamp((wall_ms + ms - at) / 1000, tz=timezone.utc).astimezone()
        label(n, b, 1018, 43, wall.strftime("%H:%M:%S.%f")[:11], 37, white, mono, True)
        label(n, b, 1542, 43, fmt(ms), 34, mint, mono, True)
        if stamps and ms >= stamps[0]:
            gap = d["gap"][bisect.bisect_right(stamps, ms)-1][1]
            if gap != previous:
                changes.append((n, gap))
                previous = gap
        if not live and (n % 5 == 0 or n == count):
            box(0, 86, max(1, round(1920*n/count)), 6, mint, n, end if n==count else min(n+5, count))
    if changes:
        label(changes[0][0], end, 878, 1035, "Finger gap", 28, grey)
        for a, b, gap in intervals(changes, end):
            label(a, b, 1168, 1036, f"{gap:.1f} mm", 33, white, mono, True, 6)
    return page.items


def layout(d, count, end, *, live=False):
    """The items that change with events. A live page has no known duration or progress."""
    page = Page(end)
    label, box = page.label, page.box
    fps, white, grey, mint, amber, blue, mono = d["fps"], WHITE, GREY, MINT, AMBER, BLUE, MONO

    def index(ms):
        return (ms * fps + 999) // 1000

    box(0, 0, 1920, 92, "09131E")
    box(0, 992, 1200, 88, "09131E")
    box(32, 27, 7, 32, mint)
    header = [dict(text="SimpleRUA", size=30, color=white, bold=True, mono=False, gap=22)]
    if not live:
        header.append(dict(text="2×", size=35, color=mint, bold=True, mono=False, gap=20))
        label(0, end, 1698, 43, "/ "+fmt(d["duration"]), 31, grey, mono)
    if d.get("agent") == "codex":
        header.extend([
            dict(bar=True, w=2, h=30, color="334659", gap=20),
            dict(text="GPT-6.3-Astra", size=27, color=white, bold=True, mono=False, gap=12),
            dict(text="High", size=25, color=blue, bold=True, mono=False, gap=16),
            dict(cross=True, r=7, t=2.2, color="859DB5", gap=16),
            dict(text="Codex", size=27, color=white, bold=True, mono=False, gap=0),
        ])
    elif d.get("agent"):
        header.extend([
            dict(bar=True, w=2, h=30, color="334659", gap=20),
            dict(text=d["agent"], size=26, color=grey, bold=True, mono=False, gap=0),
        ])
    page.flow(0, end, 59, 43, header)
    run_id = d["run"][:30]
    box(0, 92, max(96, round(len(run_id) * 8.6) + 20), 24, "09131E", alpha="55")
    label(0, end, 10, 104, run_id, 16, "A5B8CC", mono)
    begin = datetime.fromtimestamp(d["start"]/1000, tz=timezone.utc).astimezone()
    label(0, end, 842, 44, begin.strftime("%Y-%m-%d"), 28, grey, mono)
    label(0, end, 1210, 46, short_tz(begin), 21, "8FA6BC", bold=True)
    label(0, end, 1395, 44, "Task time", 27, grey)
    box(0, 86, 1920, 6, "334659")

    goal = d.get("goal", True)
    if goal:
        label(0, end, 1232, 126, "Goal", 31, bold=True)
        for i, text in enumerate(textwrap.wrap(d.get("instruction", ""), 57, max_lines=3, placeholder="…")):
            label(0, end, 1232, 354+i*23, text, 21, white, mono)
    else:
        label(0, end, 1232, 126, "Task", 31, bold=True)
        for i, text in enumerate(textwrap.wrap(d["instruction"], 23, max_lines=8, placeholder="…")):
            label(0, end, 1232, 175+i*29, text, 24, white, mono)
    reports = [(index(e["ms"]), e) for e in d.get("evaluations", [])]
    for a, b, report in intervals(reports, end):
        values = [f"{k} {v}" for k, v in report["metrics"].items()]
        if report["success"] is not None:
            values.insert(0, "Success Yes" if report["success"] else "Success No")
        if report.get("reason"):
            values.append(report["reason"])
        for j, text in enumerate(textwrap.wrap("   ".join(values), 52, max_lines=2, placeholder="…")):
            label(a, b, 1232, 424+j*27, text, 23, blue, mono)
    for a, b, view in intervals([(index(v["ms"]), v) for v in d["views"]], end):
        label(a, b, 1568, 126, view["label"], 30, bold=True)
        label(a, b, 1888, 127, fmt(view["ms"]), 27, grey, mono, False, 6)
    agent_y = 442 if goal and not d.get("instruction") and not reports else 493
    label(0, end, 1232, agent_y, "Agent", 35, mint, bold=True)
    label(0, end, 1360, agent_y+1, "Public updates", 26, grey)
    notes = [(0, None)] + [(index(n["ms"]), n) for n in d["notes"]]
    for a, b, note in intervals(notes, end):
        if note is None:
            label(a, b, 1232, agent_y+44, "Waiting for the first update…", 28, grey)
            continue
        label(a, b, 1888, agent_y, fmt(note["ms"]), 29, mint, mono, False, 6)
        body = " ".join(note["text"].split())
        wrapped = textwrap.wrap(body, width=48, max_lines=5, placeholder="…")
        for j, s in enumerate(wrapped):
            label(a, b, 1232, agent_y+39+j*30, s, 25, white, mono)
    box(1232, 678, 656, 2, "324254")
    label(0, end, 1232, 714, "Tool calls", 30, bold=True)
    box(1216, 752, 688, 49, "20394A")
    box(1216, 752, 5, 49, mint)
    calls = d["calls"]
    steps = [(0, 0)] + [(index(e["ms"]), i+1) for i, e in enumerate(calls)]
    for a, b, i in intervals(steps, end):
        label(a, b, 1394, 714, f"{i}" if live else f"{i} / {len(calls)}", 28, grey, mono)
        c = calls[i-1] if i else {}
        done = min(count, index(c.get("done", d["duration"] if i else 0)))
        label(a, min(done,b), 1888, 714, "Running tool", 25, amber, align=6)
        label(max(a,done), min(count,b), 1888, 714, "Waiting for Agent", 25, grey, align=6)
        for j, call in enumerate(reversed(calls[max(0,i-6):i])):
            name, y = call["name"], 776+j*51
            color = amber if name in MOTIONS or name == "execute" else blue if name == "solve_ik" else mint
            label(a, b, 1232, y, fmt(call["ms"]), 27, white if j==0 else grey, mono)
            label(a, b, 1374, y, name[:16], 28, color, mono, j==0)
            detail = f"Motion #{call['step']}" if "step" in call else call["detail"]
            if len(call.get("steps", [])) > 1:
                detail = f"Motions #{call['steps'][0]}–{call['step']}"
            failed = min(b, index(call["done"])) if call.get("failed") else b
            label(a, failed, 1888, y, detail[:25], 24, white if j==0 else grey, mono, False, 6)
            label(max(a, failed), b, 1888, y, "Failed", 24, amber, mono, False, 6)
    label(count, end, 1888, 714, "Finished" if d["complete"] else "Interrupted", 26, amber, align=6)
    for a, b, m in intervals([(index(m["ms"]), m) for m in d["motions"]], end):
        stop = min(b, index(m.get("end", d["duration"])))
        label(a, b, 32, 1036, f"#{m['step']:02}  {m['name']}", 30, white, mono, True)
        label(a, stop, 304, 1036, "Moving", 28, amber)
        label(stop, b, 304, 1036, m.get("status", "Interrupted").capitalize(), 26, mint)
        targets = [(index(s["ms"]), s["target"]) for s in m.get("segments", [m])]
        for start, finish, text in intervals(targets, b):
            label(start, finish, 830, 1036, text[:28], 25, white, mono, False, 6)
    return page.items


def subtitles(d, path, count, end):
    """One output frame per source interval, presented at twice the camera rate."""
    fps = d["fps"]
    def stamp(n):
        cs = n * 100 // (2 * fps)
        return f"{cs//360000}:{cs//6000%60:02}:{cs//100%60:02}.{cs%100:02}"
    def bgr(rgb):
        return rgb[4:] + rgb[2:4] + rgb[:2]
    lines = [f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080
WrapStyle: 2
ScaledBorderAndShadow: yes
YCbCr Matrix: TV.709
[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Base,{SANS},30,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,4,0,0,0,1
[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"""]
    def _measure_px(text, size, bold, mono):
        try:
            from PIL import ImageFont
            candidates = (
                [r"C:\Windows\Fonts\DejaVuSansMono-Bold.ttf", r"C:\Windows\Fonts\consolab.ttf",
                 "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf"]
                if mono and bold else
                [r"C:\Windows\Fonts\DejaVuSansMono.ttf", r"C:\Windows\Fonts\consola.ttf",
                 "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"]
                if mono else
                [r"C:\Windows\Fonts\DejaVuSans-Bold.ttf", r"C:\Windows\Fonts\arialbd.ttf",
                 "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"]
                if bold else
                [r"C:\Windows\Fonts\DejaVuSans.ttf", r"C:\Windows\Fonts\arial.ttf",
                 "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"]
            )
            for font_path in candidates:
                if Path(font_path).is_file():
                    return ImageFont.truetype(font_path, round(size * 0.94)).getlength(text)
        except Exception:
            pass
        return len(text) * size * (0.56 if mono else 0.52)

    # Clocks come last, so that the progress bar covers its background.
    for item in layout(d, count, end) + clocks(d, count, end):
        a, b, x, y = (item[k] for k in ("a", "b", "x", "y"))
        if item.get("flow"):
            cx = float(x)
            for part in item["flow"]:
                pcolor = part["color"]
                gap = part.get("gap", 12)
                if part.get("bar"):
                    bw, bh = part["w"], part["h"]
                    bx, by = round(cx), round(y - bh / 2)
                    text = r"{\an7\pos(%d,%d)\p1\1c&H%s&}m 0 0 l %d 0 %d %d 0 %d" % (
                        bx, by, bgr(pcolor), bw, bw, bh, bh)
                    lines.append(f"Dialogue: 2,{stamp(a)},{stamp(b)},Base,,0,0,0,,{text}")
                    cx += bw + gap
                elif part.get("cross"):
                    r, t = part["r"], part["t"]
                    delta = round(t * 0.7071)
                    x0, y0, w = round(cx), round(y - r), 2 * r
                    for pts in (f"m {delta} 0 l {w} {w-delta} {w-delta} {w} 0 {delta}",
                                f"m {w-delta} 0 l {w} {delta} {delta} {w} 0 {w-delta}"):
                        text = r"{\an7\pos(%d,%d)\p1\1c&H%s&}%s" % (x0, y0, bgr(pcolor), pts)
                        lines.append(f"Dialogue: 2,{stamp(a)},{stamp(b)},Base,,0,0,0,,{text}")
                    cx += 2 * r + gap
                else:
                    safe = part["text"].translate(str.maketrans({"\\":"＼", "{":"｛", "}":"｝", "\n":" ", "\r":" "}))
                    text = r"{\an4\pos(%d,%d)\fn%s\fs%d\b%d\1c&H%s&}%s" % (
                        round(cx), y, MONO if part.get("mono") else SANS, part["size"],
                        1 if part.get("bold") else 0, bgr(pcolor), safe)
                    lines.append(f"Dialogue: 2,{stamp(a)},{stamp(b)},Base,,0,0,0,,{text}")
                    cx += _measure_px(part["text"], part["size"], part.get("bold", False), part.get("mono", False)) + gap
            continue
        color = item["color"]
        if item.get("cross"):
            r, t = item["r"], item["t"]
            delta = round(t * 0.7071)
            x0, y0, w = x - r, y - r, 2 * r
            for pts in (f"m {delta} 0 l {w} {w-delta} {w-delta} {w} 0 {delta}",
                        f"m {w-delta} 0 l {w} {delta} {delta} {w} 0 {w-delta}"):
                text = r"{\an7\pos(%d,%d)\p1\1c&H%s&}%s" % (x0, y0, bgr(color), pts)
                lines.append(f"Dialogue: 2,{stamp(a)},{stamp(b)},Base,,0,0,0,,{text}")
            continue
        if "w" in item:
            w, h = item["w"], item["h"]
            alpha = item.get("alpha", "00")
            z = 0
            text = r"{\an7\pos(%d,%d)\p1\1c&H%s&\1a&H%s&}m 0 0 l %d 0 %d %d 0 %d" % (
                x, y, bgr(color), alpha, w, w, h, h)
        else:
            safe = item["text"].translate(str.maketrans({"\\":"＼", "{":"｛", "}":"｝", "\n":" ", "\r":" "}))
            z, text = 2, r"{\an%d\pos(%d,%d)\fn%s\fs%d\b%d\1c&H%s&}%s" % (
                6 if item["right"] else 4, x, y, MONO if item["mono"] else SANS, item["size"],
                item["bold"], bgr(color), safe)
        lines.append(f"Dialogue: {z},{stamp(a)},{stamp(b)},Base,,0,0,0,,{text}")
    path.write_text("\n".join(lines)+"\n")


def export(run, dest, d):
    tmp = dest / "encode"
    tmp.mkdir()
    fps = 2 * d["fps"]
    count = (d["duration"] * d["fps"] + 999) // 1000
    end = count + 5 * fps
    subtitles(d, tmp / "overlay.ass", count, end)
    goal = d.get("goal", True)
    height = 180 if goal and d.get("instruction") else 240

    def scale(source, name):
        subprocess.run(["ffmpeg", "-v", "error", "-i", source, "-vf",
                        f"scale=320:{height}:force_original_aspect_ratio=decrease:flags=lanczos,"
                        f"pad=320:{height}:(ow-iw)/2:(oh-ih)/2:color=0x09131E,setsar=1",
                        "-pix_fmt", "rgb24", "-frames:v", "1", tmp / name], check=True)

    if goal:
        scale(run / "obs/goal.png", "goal.png")
    with (tmp / "images.ffconcat").open("w") as f:
        print("ffconcat version 1.0", file=f)
        views = [((v["ms"] * d["fps"] + 999) // 1000, v["file"]) for v in d["views"]]
        for a, b, name in intervals(views, end):
            source = run / "video/replay" if name.startswith("view-") else run / "obs"
            scale(source / name, f"{a}.png")
            print(f"file {a}.png\noption framerate {fps}\nduration {(b-a)/fps:.9f}", file=f)

    inputs = ["-i", run / "video/scene.mp4"]
    if goal:
        inputs.extend(["-i", "goal.png"])
    inputs.extend(["-safe", "0", "-f", "concat", "-i", "images.ffconcat"])
    refs = "[page][1:v]overlay=1232:156[ref];[ref][2:v]" if goal else "[page][1:v]"
    graph = (f"[0:v]settb=1/1000000,setpts=(PTS-STARTPTS)/2,fps={fps}:round=near,"
             f"tpad=stop_mode=clone:stop=-1,trim=end_frame={end},"
             "scale=1200:900:force_original_aspect_ratio=decrease:flags=lanczos:out_color_matrix=bt709,"
             "setsar=1,pad=1200:900:(ow-iw)/2:(oh-ih)/2:color=0x101B28,"
             "pad=1920:1080:0:92:color=0x101B28[page];"
             f"{refs}overlay=1568:156,"
             "ass=overlay.ass[out]")
    hw = Path("/dev/nvidia0").exists() and "h264_nvenc" in subprocess.check_output(
        ["ffmpeg", "-hide_banner", "-encoders"], text=True)
    encoder = (["h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", "16", "-b:v", "0"] if hw else
               ["libx264", "-preset", "veryfast", "-crf", "17"])
    subprocess.run(["ffmpeg", "-v", "error", "-filter_complex_threads", "6", *inputs, "-filter_complex", graph, "-map", "[out]",
                    "-c:v", *encoder, "-pix_fmt", "yuv420p", "-g", str(2 * fps), "-colorspace", "bt709",
                    "-movflags", "+faststart", "2x.mp4"], cwd=tmp, check=True)
    (tmp / "2x.mp4").replace(dest / "2x.mp4")


def build(run, *, require_mp4=True, show_context=True):
    run = run.resolve()
    dest = run / "video/replay"
    dest.mkdir(exist_ok=True)
    print(f"Building replay for {run}", flush=True)
    with tempfile.TemporaryDirectory(dir=dest) as folder:
        tmp = Path(folder)
        data = prepare(run, tmp)
        for asset in tmp.glob("view-*.png"):
            asset.replace(dest / asset.name)
        (tmp / "index.json").write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")))
        (tmp / "index.json").replace(dest / "index.json")
        # A failed optional encode must leave the web replay and any prior MP4 intact.
        error = dest / "export-error.txt"
        try:
            # Keep instructions and scores in the replay index even when hidden in the video.
            video = data if show_context else dict(data, instruction="", evaluations=[])
            export(run, tmp, video)
            (tmp / "2x.mp4").replace(dest / "2x.mp4")
        except (OSError, subprocess.CalledProcessError, RuntimeError) as exc:
            error.write_text(f"{type(exc).__name__}: {exc}\n")
            if require_mp4:
                raise
            print(f"2× MP4 export failed for {run}: {exc}. Web replay is available.", file=sys.stderr)
            return
        error.unlink(missing_ok=True)
    print(dest / "2x.mp4", flush=True)
