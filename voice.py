"""🎙 Озвучка для Reels/Stories (довгі тексти): Gemini 3.8 TTS → WAV + MP3 → Telegram. Запуск — з бота (voice.yml)."""
import base64, json, os, struct, subprocess, tempfile, time, urllib.request, urllib.error
from pathlib import Path

BOT = os.environ["BOT_TOKEN"]; CHAT = os.environ["CHAT"]
TEXT = os.environ.get("TEXT", "").strip(); VOICE = os.environ.get("VOICE", "Leda"); STYLE = os.environ.get("STYLE", "")
NAME = os.environ.get("NAME", "voiceover"); FILE_ID = os.environ.get("FILE_ID", "").strip()
KEYS = [k for k in dict.fromkeys([os.environ.get("GEMINI_KEY", ""), os.environ.get("GEMINI_KEY_BG", "")]) if k]
MODELS = ("gemini-3.8-flash-tts", "gemini-3.8-flash-lite-tts")


def tg(method, data=None, files=None):
    if files:
        b = "----vo" + str(time.time()).replace(".", "")
        body = b""
        for k, v in (data or {}).items():
            body += f"--{b}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode()
        for k, (fn, blob, mime) in files.items():
            body += f"--{b}\r\nContent-Disposition: form-data; name=\"{k}\"; filename=\"{fn}\"\r\nContent-Type: {mime}\r\n\r\n".encode() + blob + b"\r\n"
        body += f"--{b}--\r\n".encode()
        req = urllib.request.Request(f"https://api.telegram.org/bot{BOT}/{method}", data=body, headers={"Content-Type": f"multipart/form-data; boundary={b}"})
    else:
        req = urllib.request.Request(f"https://api.telegram.org/bot{BOT}/{method}", data=json.dumps(data).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read())


def wav_from_pcm(pcm, rate=24000):
    return b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16) + b"data" + struct.pack("<I", len(pcm)) + pcm


def tts():
    last = ""
    for model in MODELS:
        for key in KEYS:
            meta = True
            for _ in range(2):
                part = {"text": TEXT}
                if STYLE and meta:
                    part["speech_metadata"] = {"style": STYLE}
                body = {"contents": [{"parts": [part]}], "generationConfig": {"responseModalities": ["AUDIO"],
                        "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": VOICE}}}}}
                req = urllib.request.Request(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}",
                                             data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
                try:
                    with urllib.request.urlopen(req, timeout=240) as r:
                        j = json.loads(r.read())
                    d = j["candidates"][0]["content"]["parts"][0]["inlineData"]
                    raw = base64.b64decode(d["data"])
                    return (raw if raw[:4] == b"RIFF" else wav_from_pcm(raw)), model
                except urllib.error.HTTPError as e:
                    msg = e.read().decode(errors="ignore")[:400]; last = f"{model}: {e.code}"
                    print(last, msg[:200])
                    if e.code == 400 and "speech_metadata" in msg and meta:
                        meta = False; continue
                    break
                except Exception as e:
                    last = f"{model}: {e}"; print(last); break
    raise RuntimeError(last or "немає ключа")


def tg_file(fid):                                     # готовий WAV з чату (кнопка «🎵 Ще MP3») — без нової озвучки
    j = tg("getFile", {"file_id": fid})
    with urllib.request.urlopen(f"https://api.telegram.org/file/bot{BOT}/{j['result']['file_path']}", timeout=120) as r:
        return r.read()


def main():
    if FILE_ID:
        wav, model = tg_file(FILE_ID), "file"
        return finish(wav, model, mp3_only=True)
    if not TEXT:
        return
    try:
        wav, model = tts()
    except Exception as e:
        tg("sendMessage", {"chat_id": CHAT, "text": f"😕 Озвучка не вдалася ({str(e)[:80]}). Якщо це 429 — денний ліміт Google вичерпано, оновиться о 10:00. Спробуйте коротший текст або завтра."})
        return
    finish(wav, model)


def finish(wav, model, mp3_only=False):
    td = tempfile.mkdtemp()
    w, m, o = Path(td, "a.wav"), Path(td, "a.mp3"), Path(td, "a.ogg")
    w.write_bytes(wav)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(w), "-ar", "44100", "-b:a", "192k", str(m)], check=True)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(w), "-c:a", "libopus", "-b:a", "48k", str(o)], check=True)
    sec = (len(wav) - 44) / 48000
    cap = f"🎙 {VOICE} · {int(sec // 60)}:{int(sec % 60):02d} · для CapCut: WAV (без втрат) або MP3"
    tg("sendVoice", {"chat_id": CHAT, "caption": "▶️ Прослухати"}, {"voice": ("preview.ogg", o.read_bytes(), "audio/ogg")})
    if not mp3_only:
        tg("sendDocument", {"chat_id": CHAT, "caption": cap}, {"document": (f"{NAME}.wav", wav, "audio/wav")})
    tg("sendDocument", {"chat_id": CHAT, "caption": "MP3 192 kbps",
                        "reply_markup": json.dumps({"inline_keyboard": [[{"text": "🎛 Інший голос / стиль", "callback_data": "vo:vm"}, {"text": "📝 Новий текст", "callback_data": "vo:new"}]]})},
       {"document": (f"{NAME}.mp3", m.read_bytes(), "audio/mpeg")})
    print("ok", model, round(sec, 1), "s")


if __name__ == "__main__":
    main()
