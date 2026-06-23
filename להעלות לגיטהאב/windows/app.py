#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
מפריד קול — הפרדת קול ממוסיקה והמרת אודיו ל-MIDI
מבוסס על Demucs (Meta) ו-Basic Pitch (Spotify) — חינמי וללא הגבלה.
חלון מקורי של Mac בעזרת pywebview.
"""

import json
import os
import subprocess
import threading
import traceback
import multiprocessing

import sys

# ===== ניתוב לתת-תהליכים כשרצים כ-.exe מקופל =====
# כשהאפליקציה ארוזה ע"י PyInstaller, אין python.exe נפרד — הקובץ עצמו הוא Python.
# מנגנון זה מאפשר לאותו .exe לשמש גם כאפליקציה הראשית וגם כתת-תהליך עבור demucs/MIDI.
if len(sys.argv) > 1 and sys.argv[1] == "--child":
    mode = sys.argv[2]
    if mode == "demucs":
        sys.argv = ["demucs"] + sys.argv[3:]
        from demucs.separate import main as demucs_main
        demucs_main()
        sys.exit(0)
    elif mode == "midi":
        sys.argv = ["to_midi"] + sys.argv[3:]
        # to_midi צריך להיות באותה תיקייה (PyInstaller --add-data)
        if getattr(sys, 'frozen', False):
            sys.path.insert(0, sys._MEIPASS)
        import to_midi
        to_midi.main()
        sys.exit(0)

IS_WIN = sys.platform.startswith("win")
IS_FROZEN = getattr(sys, 'frozen', False)

if IS_FROZEN:
    APP_DIR = os.path.dirname(sys.executable)
    VENV_PY = sys.executable  # נקרא לעצמנו עם --child
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))
    if IS_WIN:
        VENV_PY = os.path.join(APP_DIR, "venv", "Scripts", "python.exe")
    else:
        VENV_PY = os.path.join(APP_DIR, "venv", "bin", "python3")

NCPU = multiprocessing.cpu_count()

STATE = {
    "log": [],
    "busy": False,
    "file": "",
    "outdir": os.path.join(os.path.expanduser("~"), "Desktop", "מפריד קול - תוצאות"),
    "progress": 0,
    "stage": "",
    "quality": "high",  # high = htdemucs_ft (איכותי), fast = htdemucs (מהיר)
}
LOCK = threading.Lock()
WINDOW = None


def log(msg):
    with LOCK:
        STATE["log"].append(msg)


def set_progress(pct, stage=""):
    with LOCK:
        STATE["progress"] = min(100, max(0, int(pct)))
        if stage:
            STATE["stage"] = stage


def setup_ffmpeg():
    try:
        import imageio_ffmpeg
        ff = imageio_ffmpeg.get_ffmpeg_exe()
        ffdir = os.path.dirname(ff)
        os.environ["PATH"] = ffdir + os.pathsep + os.environ.get("PATH", "")
        link = os.path.join(ffdir, "ffmpeg")
        if not os.path.exists(link):
            try:
                os.symlink(ff, link)
            except OSError:
                pass
    except Exception:
        pass


# ---------- API שנחשף ל-JavaScript ----------

class Api:
    def get_state(self):
        with LOCK:
            return STATE.copy()

    def pick_file(self):
        result = WINDOW.create_file_dialog(
            dialog_type=10,  # OPEN_DIALOG
            allow_multiple=False,
            file_types=("Audio Files (*.mp3;*.wav;*.MP3;*.WAV)",)
        )
        if result and len(result) > 0:
            path = result[0]
            with LOCK:
                STATE["file"] = path
        return self.get_state()

    def pick_outdir(self):
        result = WINDOW.create_file_dialog(
            dialog_type=20,  # FOLDER_DIALOG
        )
        if result and len(result) > 0:
            with LOCK:
                STATE["outdir"] = result[0]
        return self.get_state()

    def open_outdir(self):
        os.makedirs(STATE["outdir"], exist_ok=True)
        if IS_WIN:
            os.startfile(STATE["outdir"])
        else:
            subprocess.Popen(["open", STATE["outdir"]])

    def set_quality(self, q):
        with LOCK:
            STATE["quality"] = q if q in ("high", "fast") else "high"
        return self.get_state()

    def run_action(self, kind):
        with LOCK:
            ok = not STATE["busy"] and STATE["file"] and os.path.isfile(STATE["file"])
            if ok:
                STATE["busy"] = True
        if ok:
            threading.Thread(target=run_job, args=(kind,), daemon=True).start()


# ---------- עבודות ----------

def do_separation(src, full_stems=False):
    out = STATE["outdir"]
    os.makedirs(out, exist_ok=True)
    name = os.path.splitext(os.path.basename(src))[0]
    quality = STATE["quality"]
    model = "htdemucs_ft" if quality == "high" else "htdemucs"
    if full_stems:
        log(f"🎛️ מפריד ל-4 ערוצים (קול/תופים/בס/ליווי): {os.path.basename(src)}")
    else:
        log(f"🎤 מפריד קול: {os.path.basename(src)}")
    if quality == "high":
        log("מצב איכות גבוהה — התוצאה נקייה יותר אבל לוקחת יותר זמן.")
    log("משתמש בכל ליבות המעבד של המחשב שלך. זה עשוי לקחת כמה דקות, סבלנות…")
    set_progress(0, "מפריד קול…")

    if IS_FROZEN:
        cmd = [VENV_PY, "--child", "demucs"]
    else:
        cmd = [VENV_PY, "-m", "demucs.separate"]
    cmd += ["-d", "cpu",
            "-j", str(max(1, NCPU // 2)),
            "-o", out, "-n", model, src]
    if not full_stems:
        cmd += ["--two-stems", "vocals"]
    if quality == "high":
        cmd += ["--overlap", "0.5"]
    env = dict(os.environ)
    env["OMP_NUM_THREADS"] = str(NCPU)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env)
    # במצב איכות גבוהה demucs מריץ 4 מודלים — נשקלל לסרגל אחד
    passes = 4 if quality == "high" else 1
    cur_pass = 0
    last_raw = 0
    last_logged = -10
    for line in proc.stdout:
        line = line.strip()
        if "Downloading" in line:
            log("מוריד את מודל ה-AI (חד-פעמי, כ-300MB)…")
            set_progress(0, "מוריד מודל…")
        if "%" in line:
            try:
                pct = float(line.split("%")[0].split("|")[0].strip().split()[-1])
                if pct < last_raw - 50 and cur_pass < passes - 1:
                    cur_pass += 1
                last_raw = pct
                total = (cur_pass * 100 + pct) / passes
                set_progress(total, "מפריד קול…")
                if total - last_logged >= 10:
                    last_logged = total
                    log(f"…{int(total)}%")
            except (ValueError, IndexError):
                pass
    proc.wait()
    if proc.returncode != 0:
        set_progress(0)
        raise RuntimeError("הפרדת הקול נכשלה.")

    stem_dir = os.path.join(out, model, name)
    if full_stems:
        stems = {}
        hebrew = {"vocals": "קול", "drums": "תופים", "bass": "בס", "other": "ליווי"}
        log("✅ ההפרדה הסתיימה! נוצרו:")
        for stem, heb in hebrew.items():
            src_wav = os.path.join(stem_dir, f"{stem}.wav")
            dst_wav = os.path.join(out, f"{name} - {heb}.wav")
            if os.path.exists(src_wav):
                os.replace(src_wav, dst_wav)
                stems[stem] = dst_wav
                log(f"📄 {os.path.basename(dst_wav)}")
        try:
            os.removedirs(stem_dir)
        except OSError:
            pass
        return stems

    nice_vocals = os.path.join(out, f"{name} - קול בלבד.wav")
    nice_music = os.path.join(out, f"{name} - מוסיקה בלבד.wav")
    v, m = os.path.join(stem_dir, "vocals.wav"), os.path.join(stem_dir, "no_vocals.wav")
    if os.path.exists(v):
        os.replace(v, nice_vocals)
    if os.path.exists(m):
        os.replace(m, nice_music)
    try:
        os.removedirs(stem_dir)
    except OSError:
        pass
    log("✅ הסתיים! נוצרו:")
    log(f"📄 {os.path.basename(nice_vocals)}")
    log(f"📄 {os.path.basename(nice_music)}")
    return nice_vocals, nice_music


def do_midi(src):
    out = STATE["outdir"]
    os.makedirs(out, exist_ok=True)
    name = os.path.splitext(os.path.basename(src))[0]
    log(f"🎹 ממיר ל-MIDI: {os.path.basename(src)}")
    set_progress(0, "ממיר ל-MIDI…")
    env = dict(os.environ)
    env["OMP_NUM_THREADS"] = str(NCPU)
    if IS_FROZEN:
        midi_cmd = [VENV_PY, "--child", "midi", src, out]
    else:
        midi_cmd = [VENV_PY, os.path.join(APP_DIR, "to_midi.py"), src, out]
    proc = subprocess.Popen(midi_cmd,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env)
    for line in proc.stdout:
        line = line.strip()
        if line.startswith("טוען"):
            set_progress(10, "טוען מודל MIDI…")
            log(line)
        elif line.startswith("מנתח"):
            set_progress(30, "מזהה תווים…")
            log(line)
        elif line.startswith("Predicting"):
            set_progress(50, "מנתח אודיו…")
        elif line.startswith("נשמר"):
            set_progress(95, "שומר MIDI…")
            log(line)
    proc.wait()
    if proc.returncode != 0:
        set_progress(0)
        raise RuntimeError("המרת ה-MIDI נכשלה.")
    set_progress(100, "הסתיים!")
    log(f"✅ נוצר קובץ MIDI: {name}.mid")


def do_multi_midi(stems, name):
    """קובץ MIDI אחד מרובה ערוצים (GM) מתוך 4 הערוצים המופרדים — לאורגן."""
    out = STATE["outdir"]
    log("🎹 בונה קובץ MIDI מרובה ערוצים לאורגן…")
    set_progress(0, "ממיר ל-MIDI…")
    env = dict(os.environ)
    env["OMP_NUM_THREADS"] = str(NCPU)
    if IS_FROZEN:
        cmd = [VENV_PY, "--child", "midi", "--multi"]
    else:
        cmd = [VENV_PY, os.path.join(APP_DIR, "to_midi.py"), "--multi"]
    cmd += [stems.get("vocals", ""), stems.get("drums", ""),
            stems.get("bass", ""), stems.get("other", ""),
            out, f"{name} - אורגן"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env)
    stage_pct = {"מלודיה": 15, "בס": 40, "ליווי": 60, "תופים": 85}
    for line in proc.stdout:
        line = line.strip()
        if line.startswith("טוען"):
            set_progress(5, "טוען מודל MIDI…")
            log(line)
        elif line.startswith("קצב"):
            log("🥁 " + line)
        elif line.startswith("מנתח:"):
            for key, pct in stage_pct.items():
                if key in line:
                    set_progress(pct, line.replace("מנתח: ", "מנתח "))
                    break
            log(line)
        elif line.startswith("סהכ"):
            log("🎼 " + line)
        elif line.startswith("נשמר"):
            set_progress(98, "שומר MIDI…")
            log(line)
    proc.wait()
    if proc.returncode != 0:
        set_progress(0)
        raise RuntimeError("בניית קובץ ה-MIDI נכשלה.")
    set_progress(100, "הסתיים!")
    log(f"✅ נוצר: {name} - אורגן.mid")
    log("ערוצים: 1=מלודיה · 2=בס · 3=ליווי · 10=תופים (תקן General MIDI)")


def run_job(kind):
    src = STATE["file"]
    set_progress(0, "")
    try:
        if kind == "separate":
            do_separation(src)
            set_progress(100, "הסתיים!")
        elif kind == "midi":
            do_midi(src)
        elif kind == "both":
            vocals, _ = do_separation(src)
            if os.path.exists(vocals):
                do_midi(vocals)
            log("🎉 הכל מוכן!")
            set_progress(100, "הסתיים!")
        elif kind == "organ":
            name = os.path.splitext(os.path.basename(src))[0]
            stems = do_separation(src, full_stems=True)
            do_multi_midi(stems, name)
            log("🎉 הכל מוכן! העבירו את הקובץ לאורגן.")
            set_progress(100, "הסתיים!")
    except Exception as e:
        log(f"❌ שגיאה: {e}")
        set_progress(0, "שגיאה")
        traceback.print_exc()
    finally:
        with LOCK:
            STATE["busy"] = False


# ---------- HTML ----------

HTML = """<!DOCTYPE html>
<html dir="rtl" lang="he">
<head>
<meta charset="utf-8">
<title>מפריד קול</title>
<style>
:root { color-scheme: light dark; }
* { box-sizing: border-box; margin: 0; padding: 0; }

body {
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  background: light-dark(#f5f5f7, #1d1d1f);
  color: light-dark(#1d1d1f, #f5f5f7);
  -webkit-user-select: none; user-select: none;
  overflow: hidden; height: 100vh;
  display: flex;
}

/* ===== כפתור תפריט ===== */
.menu-toggle {
  position: fixed; top: 10px; right: 10px; z-index: 100;
  width: 36px; height: 36px; border-radius: 8px; border: none;
  background: light-dark(#e8e8ed, #3a3a3c); color: inherit;
  font-size: 1.2em; cursor: pointer; display: flex;
  align-items: center; justify-content: center;
  transition: background .15s;
  box-shadow: 0 1px 3px rgba(0,0,0,.15);
}
.menu-toggle:hover { filter: brightness(1.1); }
body.sb-open .menu-toggle { right: 230px; }

/* ===== חלונית צדדית ===== */
.sidebar {
  width: 220px; min-width: 220px;
  background: light-dark(#e8e8ed, #2c2c2e);
  border-left: 1px solid light-dark(#d1d1d6, #3a3a3c);
  display: flex; flex-direction: column; padding: 16px 0;
  overflow-y: auto;
  transition: margin-right .25s ease, opacity .2s ease;
}
body:not(.sb-open) .sidebar {
  margin-right: -220px; opacity: 0; pointer-events: none;
}
.sidebar-title {
  font-size: .75em; font-weight: 600; letter-spacing: .06em;
  color: light-dark(#6e6e73, #8e8e93); padding: 0 14px 10px;
  text-transform: uppercase;
}
.nav-item {
  display: flex; align-items: center; gap: 10px;
  padding: 11px 14px; cursor: pointer; border: none;
  background: transparent; color: inherit; font-family: inherit;
  font-size: .93em; width: 100%; text-align: right;
  transition: background .15s;
  border-radius: 0;
}
.nav-item:hover { background: light-dark(rgba(0,0,0,.06), rgba(255,255,255,.07)); }
.nav-item.active {
  background: #0a84ff; color: #fff; font-weight: 600;
}
.nav-icon { font-size: 1.15em; flex-shrink: 0; }
.nav-label { flex: 1; }
.nav-badge {
  font-size: .72em; background: rgba(255,255,255,.25);
  padding: 1px 6px; border-radius: 8px;
}
.nav-item:not(.active) .nav-badge {
  background: light-dark(rgba(0,0,0,.1), rgba(255,255,255,.1));
}
.sidebar-sep {
  height: 1px; background: light-dark(#d1d1d6, #3a3a3c);
  margin: 8px 14px;
}

/* ===== תוכן ראשי ===== */
.main {
  flex: 1; overflow-y: auto; padding: 20px;
  display: flex; flex-direction: column; gap: 12px;
}
h1 { font-size: 1.35em; margin-bottom: 1px; }
.sub { color: light-dark(#6e6e73, #a1a1a6); font-size: .85em; margin-bottom: 4px; }
.card {
  background: light-dark(#fff, #2c2c2e); border-radius: 12px;
  padding: 14px; box-shadow: 0 1px 3px rgba(0,0,0,.08);
}
.card h2 { font-size: .88em; margin-bottom: 10px; color: light-dark(#6e6e73, #a1a1a6); font-weight: 500; }
.file-name {
  font-size: .85em; word-break: break-all; min-height: 1.2em;
  margin-top: 6px; color: light-dark(#1d1d1f, #e5e5ea);
}

/* ===== פאנלים (מצבי MIDI) ===== */
.panel { display: none; flex-direction: column; gap: 12px; }
.panel.visible { display: flex; }

/* ===== כפתורים ===== */
button {
  font-family: inherit; font-size: .92em; border: none; border-radius: 8px;
  padding: 9px 15px; cursor: pointer; margin: 2px;
  background: light-dark(#e8e8ed, #3a3a3c); color: inherit;
  transition: filter .15s;
}
button:hover { filter: brightness(1.08); }
button:active { filter: brightness(.92); }
button:disabled { opacity: .38; cursor: default; filter: none; }
.primary { background: #0a84ff; color: #fff; font-weight: 600; }
.action-btn {
  display: flex; align-items: center; gap: 10px;
  width: 100%; text-align: right; border-radius: 10px;
  padding: 13px 15px; margin: 0 0 6px;
  background: light-dark(#f2f2f7, #3a3a3c);
  font-size: .95em;
}
.action-btn:hover { filter: brightness(1.05); }
.action-btn .abicon { font-size: 1.3em; }
.action-btn .abtext { flex: 1; }
.action-btn .abtitle { font-weight: 600; font-size: .95em; }
.action-btn .abdesc { font-size: .8em; color: light-dark(#6e6e73, #a1a1a6); margin-top: 2px; }
.action-btn.primary { background: #0a84ff; }
.action-btn.primary .abdesc { color: rgba(255,255,255,.75); }

/* ===== איכות ===== */
.quality-row { display: flex; gap: 8px; }
.q-btn {
  flex: 1; padding: 10px 8px; border-radius: 10px; border: 2px solid transparent;
  background: light-dark(#f2f2f7, #3a3a3c); cursor: pointer;
  font-family: inherit; text-align: center; transition: all .15s;
}
.q-btn:hover { filter: brightness(1.06); }
.q-btn.sel { border-color: #0a84ff; background: light-dark(#e8f2ff, #1a3a5c); }
.q-btn .qicon { font-size: 1.2em; display: block; margin-bottom: 3px; }
.q-btn .qtitle { font-size: .88em; font-weight: 600; }
.q-btn .qdesc { font-size: .75em; color: light-dark(#6e6e73, #a1a1a6); }

/* ===== פרוגרס ===== */
.progress-wrap { display: none; }
.busy .progress-wrap { display: block; }
.progress-bar {
  width: 100%; height: 22px; border-radius: 11px; overflow: hidden;
  background: light-dark(#e8e8ed, #3a3a3c); position: relative;
}
.progress-fill {
  height: 100%; border-radius: 11px;
  background: linear-gradient(90deg, #0a84ff, #30d158);
  transition: width .4s ease; width: 0%;
}
.progress-text {
  position: absolute; inset: 0;
  display: flex; align-items: center; justify-content: center;
  font-size: .8em; font-weight: 600; color: #fff;
  text-shadow: 0 1px 2px rgba(0,0,0,.5);
}
.stage-label {
  margin-top: 4px; font-size: .82em; text-align: center;
  color: light-dark(#6e6e73, #a1a1a6);
}
.spinner {
  display: none; width: 14px; height: 14px; border-radius: 50%;
  border: 2px solid #0a84ff33; border-top-color: #0a84ff;
  animation: spin .7s linear infinite; vertical-align: middle; margin-inline-start: 5px;
}
@keyframes spin { to { transform: rotate(360deg); } }
.busy .spinner { display: inline-block; }

/* ===== יומן ===== */
#log {
  background: light-dark(#1d1d1f, #000); color: #98e07f; border-radius: 8px;
  padding: 10px; min-height: 110px; max-height: 200px; overflow-y: auto;
  font-size: .82em; line-height: 1.55; white-space: pre-wrap;
  -webkit-user-select: text; user-select: text;
}

/* ===== ערוצי MIDI ===== */
.ch-grid {
  display: grid; grid-template-columns: 1fr 1fr; gap: 8px;
}
.ch-card {
  border-radius: 8px; padding: 10px 12px;
  background: light-dark(#f2f2f7, #3a3a3c);
}
.ch-num { font-size: .72em; color: light-dark(#6e6e73, #a1a1a6); }
.ch-name { font-size: .9em; font-weight: 600; margin-top: 2px; }
.ch-gm { font-size: .76em; color: light-dark(#6e6e73, #a1a1a6); }
.ch-card.accent { background: light-dark(#e8f2ff, #1a3a5c); }
</style>
</head>
<body>

<button class="menu-toggle" onclick="toggleSidebar()" title="תפריט">☰</button>

<!-- חלונית צדדית -->
<nav class="sidebar">
  <div class="sidebar-title">מפריד קול</div>

  <button class="nav-item active" onclick="showPanel('home')">
    <span class="nav-icon">🏠</span><span class="nav-label">ראשי</span>
  </button>
  <button class="nav-item" onclick="showPanel('vocal')">
    <span class="nav-icon">🎤</span><span class="nav-label">הפרדת קול</span>
  </button>

  <div class="sidebar-sep"></div>
  <div class="sidebar-title" style="padding-top:6px">MIDI</div>

  <button class="nav-item" onclick="showPanel('midi-basic')">
    <span class="nav-icon">🎹</span><span class="nav-label">MIDI בסיסי</span>
  </button>
  <button class="nav-item" onclick="showPanel('midi-vocal')">
    <span class="nav-icon">🎤🎹</span><span class="nav-label">קול ל-MIDI</span>
  </button>
  <button class="nav-item" onclick="showPanel('midi-organ')">
    <span class="nav-icon">🎛️</span>
    <span class="nav-label">MIDI לאורגן</span>
    <span class="nav-badge">GM</span>
  </button>

  <div class="sidebar-sep"></div>

  <button class="nav-item" onclick="showPanel('settings')">
    <span class="nav-icon">⚙️</span><span class="nav-label">הגדרות</span>
  </button>
</nav>

<!-- תוכן ראשי -->
<div class="main">

  <!-- ===== ראשי ===== -->
  <div class="panel visible" id="panel-home">
    <div>
      <h1>🎵 מפריד קול</h1>
      <div class="sub">מבוסס על Demucs (Meta) ו-Basic Pitch (Spotify) · חינמי וללא הגבלה · רץ על ליבות המעבד שלך</div>
    </div>

    <div class="card">
      <h2>קובץ אודיו (MP3 / WAV)</h2>
      <button class="primary" onclick="pickFile()">📂 בחר קובץ…</button>
      <div class="file-name" id="file">לא נבחר קובץ</div>
    </div>

    <div class="card">
      <h2>פעולה מהירה</h2>
      <button class="action-btn primary" id="qb1" onclick="run('both')">
        <span class="abicon">🎤🎹</span>
        <span class="abtext">
          <div class="abtitle">הפרד קול + המר ל-MIDI</div>
          <div class="abdesc">הכי שימושי — קול בנפרד וגם קובץ MIDI</div>
        </span>
      </button>
      <button class="action-btn" id="qb2" onclick="run('organ')">
        <span class="abicon">🎛️</span>
        <span class="abtext">
          <div class="abtitle">MIDI מלא לאורגן</div>
          <div class="abdesc">4 ערוצים — מלודיה, בס, ליווי, תופים (General MIDI)</div>
        </span>
      </button>
    </div>

    <div class="card">
      <span class="spinner"></span>
      <div class="progress-wrap" style="display:block">
        <div class="progress-bar">
          <div class="progress-fill" id="pbar"></div>
          <div class="progress-text" id="ptxt">0%</div>
        </div>
        <div class="stage-label" id="stage"></div>
      </div>
    </div>

    <div class="card">
      <h2>יומן</h2>
      <div id="log">ברוכים הבאים! בחרו קובץ ובחרו פעולה.</div>
    </div>
  </div>

  <!-- ===== הפרדת קול ===== -->
  <div class="panel" id="panel-vocal">
    <div><h1>🎤 הפרדת קול</h1>
    <div class="sub">מפריד בין הזמר לכלים המוזיקליים</div></div>

    <div class="card">
      <h2>קובץ נבחר</h2>
      <div class="file-name" id="file2">לא נבחר קובץ</div>
      <button class="primary" style="margin-top:8px" onclick="pickFile()">📂 בחר קובץ…</button>
    </div>

    <div class="card">
      <button class="action-btn" id="vb1" onclick="run('separate')">
        <span class="abicon">🎤</span>
        <span class="abtext">
          <div class="abtitle">הפרד קול ממוסיקה</div>
          <div class="abdesc">מייצר: קול בלבד + מוסיקה בלבד (WAV)</div>
        </span>
      </button>
    </div>

    <div class="card">
      <span class="spinner"></span>
      <div class="progress-wrap" style="display:block">
        <div class="progress-bar">
          <div class="progress-fill" id="pbar2"></div>
          <div class="progress-text" id="ptxt2">0%</div>
        </div>
        <div class="stage-label" id="stage2"></div>
      </div>
    </div>
  </div>

  <!-- ===== MIDI בסיסי ===== -->
  <div class="panel" id="panel-midi-basic">
    <div><h1>🎹 MIDI בסיסי</h1>
    <div class="sub">מזהה תווים מקובץ אודיו ישירות</div></div>

    <div class="card">
      <h2>קובץ נבחר</h2>
      <div class="file-name" id="file3">לא נבחר קובץ</div>
      <button class="primary" style="margin-top:8px" onclick="pickFile()">📂 בחר קובץ…</button>
    </div>

    <div class="card">
      <button class="action-btn" id="mb1" onclick="run('midi')">
        <span class="abicon">🎹</span>
        <span class="abtext">
          <div class="abtitle">המר ל-MIDI</div>
          <div class="abdesc">מזהה תווים ישירות מהאודיו — מתאים לכלי סולו</div>
        </span>
      </button>
    </div>

    <div class="card">
      <span class="spinner"></span>
      <div class="progress-wrap" style="display:block">
        <div class="progress-bar">
          <div class="progress-fill" id="pbar3"></div>
          <div class="progress-text" id="ptxt3">0%</div>
        </div>
        <div class="stage-label" id="stage3"></div>
      </div>
    </div>
  </div>

  <!-- ===== קול ל-MIDI ===== -->
  <div class="panel" id="panel-midi-vocal">
    <div><h1>🎤🎹 קול ל-MIDI</h1>
    <div class="sub">מפריד קודם, אחר כך ממיר — הכי מדויק לשירה</div></div>

    <div class="card">
      <h2>קובץ נבחר</h2>
      <div class="file-name" id="file4">לא נבחר קובץ</div>
      <button class="primary" style="margin-top:8px" onclick="pickFile()">📂 בחר קובץ…</button>
    </div>

    <div class="card">
      <button class="action-btn primary" id="vb2" onclick="run('both')">
        <span class="abicon">🎤🎹</span>
        <span class="abtext">
          <div class="abtitle">הפרד קול + המר ל-MIDI</div>
          <div class="abdesc">שלב 1: מפריד קול · שלב 2: ממיר קול ל-MIDI</div>
        </span>
      </button>
    </div>

    <div class="card">
      <span class="spinner"></span>
      <div class="progress-wrap" style="display:block">
        <div class="progress-bar">
          <div class="progress-fill" id="pbar4"></div>
          <div class="progress-text" id="ptxt4">0%</div>
        </div>
        <div class="stage-label" id="stage4"></div>
      </div>
    </div>
  </div>

  <!-- ===== MIDI לאורגן ===== -->
  <div class="panel" id="panel-midi-organ">
    <div><h1>🎛️ MIDI לאורגן</h1>
    <div class="sub">קובץ MIDI מרובה ערוצים בתקן General MIDI</div></div>

    <div class="card">
      <h2>קובץ נבחר</h2>
      <div class="file-name" id="file5">לא נבחר קובץ</div>
      <button class="primary" style="margin-top:8px" onclick="pickFile()">📂 בחר קובץ…</button>
    </div>

    <div class="card">
      <h2>ערוצי הקובץ שייווצר</h2>
      <div class="ch-grid">
        <div class="ch-card accent">
          <div class="ch-num">ערוץ 1</div>
          <div class="ch-name">🎤 מלודיה</div>
          <div class="ch-gm">Flute (73)</div>
        </div>
        <div class="ch-card">
          <div class="ch-num">ערוץ 2</div>
          <div class="ch-name">🎸 בס</div>
          <div class="ch-gm">Fingered Bass (33)</div>
        </div>
        <div class="ch-card">
          <div class="ch-num">ערוץ 3</div>
          <div class="ch-name">🎹 ליווי</div>
          <div class="ch-gm">Piano (0)</div>
        </div>
        <div class="ch-card accent">
          <div class="ch-num">ערוץ 10</div>
          <div class="ch-name">🥁 תופים</div>
          <div class="ch-gm">General MIDI Drums</div>
        </div>
      </div>
    </div>

    <div class="card">
      <button class="action-btn primary" id="ob1" onclick="run('organ')">
        <span class="abicon">🎛️</span>
        <span class="abtext">
          <div class="abtitle">צור MIDI לאורגן</div>
          <div class="abdesc">מפריד ל-4 ערוצים ובונה קובץ MIDI מלא</div>
        </span>
      </button>
    </div>

    <div class="card">
      <span class="spinner"></span>
      <div class="progress-wrap" style="display:block">
        <div class="progress-bar">
          <div class="progress-fill" id="pbar5"></div>
          <div class="progress-text" id="ptxt5">0%</div>
        </div>
        <div class="stage-label" id="stage5"></div>
      </div>
    </div>
  </div>

  <!-- ===== הגדרות ===== -->
  <div class="panel" id="panel-settings">
    <div><h1>⚙️ הגדרות</h1></div>

    <div class="card">
      <h2>איכות הפרדה</h2>
      <div class="quality-row">
        <button class="q-btn sel" id="q-high" onclick="setQuality('high')">
          <span class="qicon">✨</span>
          <div class="qtitle">איכות גבוהה</div>
          <div class="qdesc">נקי יותר<br>איטי יותר</div>
        </button>
        <button class="q-btn" id="q-fast" onclick="setQuality('fast')">
          <span class="qicon">⚡</span>
          <div class="qtitle">מהיר</div>
          <div class="qdesc">פי 4 מהר<br>קצת פחות נקי</div>
        </button>
      </div>
    </div>

    <div class="card">
      <h2>תיקיית שמירה</h2>
      <div class="file-name" id="outdir" style="margin-bottom:8px"></div>
      <button onclick="pywebview.api.open_outdir()">📂 פתח תיקייה</button>
      <button onclick="pickOutdir()">שנה תיקייה…</button>
    </div>

    <div class="card">
      <h2>מידע</h2>
      <div style="font-size:.85em; line-height:1.7; color:light-dark(#3a3a3c,#c7c7cc)">
        <div>מנוע הפרדה: Demucs (Meta AI)</div>
        <div>מנוע MIDI: Basic Pitch (Spotify)</div>
        <div>מעבד: רץ על <strong id="ncpu-label">__NCPU__ ליבות</strong> של המחשב שלך</div>
        <div style="margin-top:6px;color:light-dark(#6e6e73,#8e8e93)">חינמי · פרטי · ללא אינטרנט</div>
      </div>
    </div>
  </div>

</div><!-- /main -->

<script>
let curPanel = 'home';

function toggleSidebar() {
  document.body.classList.toggle('sb-open');
}

function showPanel(name) {
  document.querySelectorAll('.panel').forEach(p => p.classList.remove('visible'));
  document.getElementById('panel-' + name).classList.add('visible');
  document.querySelectorAll('.nav-item').forEach(b => b.classList.remove('active'));
  const nav = [...document.querySelectorAll('.nav-item')].find(b =>
    b.getAttribute('onclick') && b.getAttribute('onclick').includes("'" + name + "'"));
  if (nav) nav.classList.add('active');
  curPanel = name;
  document.body.classList.remove('sb-open');
}

async function pickFile() {
  const s = await pywebview.api.pick_file();
  apply(s);
}
async function pickOutdir() {
  const s = await pywebview.api.pick_outdir();
  apply(s);
}
async function run(kind) {
  await pywebview.api.run_action(kind);
  refresh();
}
async function setQuality(q) {
  await pywebview.api.set_quality(q);
  document.getElementById('q-high').classList.toggle('sel', q === 'high');
  document.getElementById('q-fast').classList.toggle('sel', q === 'fast');
}

function setProgress(pbar, ptxt, stage, pct, stageText) {
  document.getElementById(pbar).style.width = pct + '%';
  document.getElementById(ptxt).textContent = pct + '%';
  document.getElementById(stage).textContent = stageText || '';
}

function apply(s) {
  const fname = s.file ? s.file.split('/').pop() : 'לא נבחר קובץ';
  for (const id of ['file','file2','file3','file4','file5'])
    document.getElementById(id).textContent = fname;
  document.getElementById('outdir').textContent = s.outdir;
  document.getElementById('log').textContent = s.log.join('\\n') || ' ';
  const logEl = document.getElementById('log');
  logEl.scrollTop = logEl.scrollHeight;
  const busy = s.busy;
  document.body.classList.toggle('busy', busy);
  setProgress('pbar','ptxt','stage', s.progress, s.stage);
  setProgress('pbar2','ptxt2','stage2', s.progress, s.stage);
  setProgress('pbar3','ptxt3','stage3', s.progress, s.stage);
  setProgress('pbar4','ptxt4','stage4', s.progress, s.stage);
  setProgress('pbar5','ptxt5','stage5', s.progress, s.stage);
  const dis = busy || !s.file;
  for (const id of ['qb1','qb2','vb1','vb2','mb1','ob1'])
    document.getElementById(id).disabled = dis;
}

async function refresh() {
  try { apply(await pywebview.api.get_state()); } catch(e) {}
}
setInterval(refresh, 800);
refresh();
</script>
</body>
</html>"""


def set_mac_appearance():
    """שם, אייקון ו-focus נכונים כשמפעילים דרך .app."""
    try:
        from AppKit import NSApplication, NSImage, NSApplicationActivationPolicyRegular
        from Foundation import NSBundle
        app = NSApplication.sharedApplication()
        # חיוני: מגדיר כ-GUI app רגיל ומביא לקדמה
        app.setActivationPolicy_(NSApplicationActivationPolicyRegular)
        app.activateIgnoringOtherApps_(True)
        bundle = NSBundle.mainBundle()
        info = bundle.localizedInfoDictionary() or bundle.infoDictionary()
        if info is not None:
            info["CFBundleName"] = "מפריד קול"
            info["CFBundleDisplayName"] = "מפריד קול"
        icns = os.path.join(APP_DIR, "מפריד קול.app", "Contents", "Resources", "AppIcon.icns")
        if os.path.exists(icns):
            img = NSImage.alloc().initWithContentsOfFile_(icns)
            if img:
                app.setApplicationIconImage_(img)
    except Exception:
        pass


def main():
    import webview

    setup_ffmpeg()
    set_mac_appearance()
    api = Api()

    global WINDOW
    WINDOW = webview.create_window(
        "מפריד קול",
        html=HTML.replace("__NCPU__", str(NCPU)),
        js_api=api,
        width=680,
        height=700,
        min_size=(520, 500),
    )
    webview.start()


if __name__ == "__main__":
    main()
