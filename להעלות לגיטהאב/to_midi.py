#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
המרת אודיו ל-MIDI באיכות גבוהה — Basic Pitch של Spotify.

שימוש:
  to_midi.py <audio> <outdir>                          — קובץ בודד, ערוץ אחד
  to_midi.py --multi <vocals> <drums> <bass> <other> <outdir> <name>
        — קובץ MIDI אחד מרובה ערוצים בסטנדרט General MIDI (מתאים לאורגן):
          ערוץ 1: מלודיה (קול)  ·  ערוץ 2: בס  ·  ערוץ 3: ליווי  ·  ערוץ 10: תופים
"""

import os
import sys

# הגדרות איכות מקסימלית ל-Basic Pitch
HQ = dict(
    onset_threshold=0.5,
    frame_threshold=0.3,
    minimum_note_length=70,       # מסנן "זמזומים" קצרצרים שהם רעש
    minimum_frequency=None,
    maximum_frequency=None,
    multiple_pitch_bends=False,
    melodia_trick=True,           # שיפור זיהוי מלודיה
)


def predict_notes(path, **overrides):
    from basic_pitch.inference import predict
    from basic_pitch import ICASSP_2022_MODEL_PATH
    params = dict(HQ)
    params.update(overrides)
    _, midi_data, _ = predict(path, ICASSP_2022_MODEL_PATH, **params)
    return midi_data


def estimate_tempo(path):
    """זיהוי קצב השיר כדי שהאורגן יקבל טמפו נכון."""
    try:
        import librosa
        y, sr = librosa.load(path, sr=22050, mono=True)
        tempo, _ = librosa.beat.beat_track(y=y, sr=sr)
        t = float(tempo)
        if 40 <= t <= 250:
            return round(t)
    except Exception:
        pass
    return 120


def transcribe_drums(path):
    """תמלול תופים: זיהוי היכן יש מכה, וסיווג לפי גובה הצליל —
    נמוך=בעיטה, בינוני=סנר, גבוה=היי-האט. מוחזר כרשימת (זמן, תו, עוצמה)."""
    import librosa
    import numpy as np

    y, sr = librosa.load(path, sr=22050, mono=True)
    if np.max(np.abs(y)) < 1e-4:
        return []

    onset_env = librosa.onset.onset_strength(y=y, sr=sr)
    onsets = librosa.onset.onset_detect(
        onset_envelope=onset_env, sr=sr, units="time",
        backtrack=False, delta=0.04, wait=2,
    )

    S = np.abs(librosa.stft(y))
    freqs = librosa.fft_frequencies(sr=sr)
    times = librosa.frames_to_time(np.arange(S.shape[1]), sr=sr)

    low = freqs < 150
    mid = (freqs >= 150) & (freqs < 1200)
    high = freqs >= 4000

    notes = []
    for t in onsets:
        idx = int(np.argmin(np.abs(times - t)))
        lo, hi = max(0, idx - 1), min(S.shape[1], idx + 3)
        frame = S[:, lo:hi].mean(axis=1)
        e_low = frame[low].sum()
        e_mid = frame[mid].sum()
        e_high = frame[high].sum()
        total = e_low + e_mid + e_high + 1e-9

        strength = float(onset_env[min(idx, len(onset_env) - 1)])
        vel = int(np.clip(60 + strength * 8, 60, 127))

        # בחירת התוף לפי פיזור האנרגיה
        if e_low / total > 0.45:
            pitch = 36  # bass drum
        elif e_high / total > 0.5:
            pitch = 42  # closed hi-hat
        else:
            pitch = 38  # snare
        notes.append((float(t), pitch, vel))
        # מכה חזקה עם גם בס וגם גבוהים = בעיטה + היי-האט יחד
        if pitch == 36 and e_high / total > 0.25:
            notes.append((float(t), 42, max(50, vel - 25)))
    return notes


def collect_notes(midi_data):
    notes = []
    for inst in midi_data.instruments:
        notes.extend(inst.notes)
    return notes


def single(src, out_dir):
    os.makedirs(out_dir, exist_ok=True)
    name = os.path.splitext(os.path.basename(src))[0]

    print("טוען את מודל Basic Pitch…", flush=True)
    print("מנתח את האודיו ומזהה תווים…", flush=True)
    midi_data = predict_notes(src)

    out_path = os.path.join(out_dir, name + ".mid")
    if os.path.exists(out_path):
        os.remove(out_path)
    midi_data.write(out_path)
    print(f"נשמר: {out_path}", flush=True)


def multi(vocals, drums, bass, other, out_dir, name):
    import pretty_midi

    os.makedirs(out_dir, exist_ok=True)

    print("טוען את מודל Basic Pitch…", flush=True)
    tempo = estimate_tempo(other if os.path.exists(other) else vocals)
    print(f"קצב מזוהה: {tempo} BPM", flush=True)

    out = pretty_midi.PrettyMIDI(initial_tempo=float(tempo))

    # ערוץ מלודיה — הקול
    print("מנתח: מלודיה (קול)…", flush=True)
    melody = pretty_midi.Instrument(program=73, name="Melody (Vocals)")  # Flute
    if os.path.exists(vocals):
        md = predict_notes(vocals, minimum_note_length=90)
        melody.notes = collect_notes(md)
    out.instruments.append(melody)

    # ערוץ בס
    print("מנתח: בס…", flush=True)
    bass_inst = pretty_midi.Instrument(program=33, name="Bass")  # Fingered Bass
    if os.path.exists(bass):
        md = predict_notes(bass, minimum_frequency=30.0, maximum_frequency=500.0)
        bass_inst.notes = collect_notes(md)
    out.instruments.append(bass_inst)

    # ערוץ ליווי
    print("מנתח: ליווי…", flush=True)
    accomp = pretty_midi.Instrument(program=0, name="Accompaniment")  # Piano
    if os.path.exists(other):
        md = predict_notes(other)
        accomp.notes = collect_notes(md)
    out.instruments.append(accomp)

    # ערוץ תופים (ערוץ 10 בסטנדרט GM)
    print("מנתח: תופים…", flush=True)
    drum_inst = pretty_midi.Instrument(program=0, is_drum=True, name="Drums")
    if os.path.exists(drums):
        for t, pitch, vel in transcribe_drums(drums):
            drum_inst.notes.append(pretty_midi.Note(
                velocity=vel, pitch=pitch, start=t, end=t + 0.1))
    out.instruments.append(drum_inst)

    out_path = os.path.join(out_dir, name + ".mid")
    if os.path.exists(out_path):
        os.remove(out_path)
    out.write(out_path)

    n_notes = sum(len(i.notes) for i in out.instruments)
    print(f"סהכ {n_notes} תווים ב-4 ערוצים", flush=True)
    print(f"נשמר: {out_path}", flush=True)


def main():
    if len(sys.argv) >= 8 and sys.argv[1] == "--multi":
        multi(*sys.argv[2:8])
    elif len(sys.argv) >= 3:
        single(sys.argv[1], sys.argv[2])
    else:
        print(__doc__)
        sys.exit(1)


if __name__ == "__main__":
    main()
