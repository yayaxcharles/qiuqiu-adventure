# -*- coding: utf-8 -*-
r"""球球大冒險配音：一個聲音（群組）的台詞併成一次 Gemini 請求，存整批原檔。

改寫自 E:\AI\voice-clone-v2\audio_gemini.py（原檔不動）：同一個模型、同一種讀金鑰方式、同一套卡住限時；
差別是用內建聲音＋風格提示（speech_metadata style），而且每一次真的送出的請求都記在 public/voice/requests_log.json
（只記時間、群組、字數、結果，不記金鑰），總數到 CAP（30）次就拒絕再送（以程式裡的 CAP 為準）。
撞牆規則（手冊〈06_影音工廠\聲音複製配音.md〉第 5 節）：等 5 分鐘只再試同一個請求一次，又撞就停下來等使用者說可以；
不探測額度；403、每日額度、預付額度用完連重試都不做。

用法（Gemini 的 venv）：
  E:\AI\gemini-tts-eval\venv\Scripts\python.exe tools\voice\voice_gen.py --group announcer [--ids a,b,c] [--try 1]
輸出：vids\_audio\voice_work\<群組>\try<N>\raw.wav（已轉 24 kHz 單聲道）＋ job.json（要切的每一句）
"""
import argparse, base64, datetime, json, os, re, subprocess, sys, threading, time, winreg
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
from google import genai

PROJ = Path(__file__).resolve().parents[2]
SCRIPT = PROJ / "public" / "voice" / "script.json"
LOG = PROJ / "public" / "voice" / "requests_log.json"
WORK = PROJ / "vids" / "_audio" / "voice_work"
MODEL = "gemini-3.8-flash-tts"
CAP = 30

p = argparse.ArgumentParser()
p.add_argument("--group", required=True)
p.add_argument("--ids", default="", help="只重生這幾句（逗號分隔）；空白＝整組")
p.add_argument("--try", dest="tryn", type=int, default=0)
a = p.parse_args()

S = json.loads(SCRIPT.read_text(encoding="utf-8"))
G = S["groups"][a.group]
lines = [l for l in S["lines"] if l["group"] == a.group]
if a.ids:
    want = a.ids.split(",")
    lines = [l for l in lines if l["id"] in want]
    assert len(lines) == len(want), f"找不到：{set(want) - {l['id'] for l in lines}}"


def end_punct(t):
    return t if re.search(r"[。！？!?…～〜]$", t) else t + "。"


text = "\n\n".join(end_punct(l["tts"]) for l in lines)
out_dir = WORK / a.group / f"try{a.tryn}"
out_dir.mkdir(parents=True, exist_ok=True)
raw = out_dir / "raw.wav"
if raw.exists():
    sys.exit(f"{raw} 已存在，換 --try 編號")


def load_log():
    return json.loads(LOG.read_text(encoding="utf-8")) if LOG.exists() else {"cap": CAP, "requests": []}


def log_request(kind, chars, result):
    d = load_log()
    d["requests"].append({"time": datetime.datetime.now().isoformat(timespec="seconds"), "group": a.group,
                          "role": G["name"], "try": a.tryn, "kind": kind, "chars": chars,
                          "lines": len(lines), "result": result})
    d["used"] = len(d["requests"])
    LOG.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")


def used():
    return len(load_log()["requests"])


with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
    API_KEY = winreg.QueryValueEx(k, "GEMINI_API_KEY")[0]
client = genai.Client(api_key=API_KEY)


def with_deadline(fn, secs):
    box = {}
    def run():
        try:
            box["r"] = fn()
        except Exception as e:
            box["e"] = e
    t = threading.Thread(target=run, daemon=True)
    t.start(); t.join(secs)
    if t.is_alive():
        raise TimeoutError(f"{secs} 秒沒回應")
    if "e" in box:
        raise box["e"]
    return box["r"]


content = {"type": "text", "text": text, "annotations": [{"type": "speech_metadata", "style": G["style"]}]}
print(f"{a.group}（{G['name']}／{G['voice']}）{len(lines)} 句、{len(text)} 字；已用 {used()}/{CAP} 次請求")
print(text)
# ---- 撞牆閘門（2026-10-10 使用者規則：等 5 分鐘只再試一次，又撞就停著等使用者；閘門檔格式同 audio_gemini.py）----
WALL = Path(os.environ.get("USERPROFILE", str(Path.home()))) / ".api_wall" / "gemini.json"
WALL_PAT = re.compile(r"429|RESOURCE_EXHAUSTED|403|PERMISSION_DENIED|per.?day|500|503|UNAVAILABLE", re.I)
NO_RETRY_PAT = re.compile(r"403|PERMISSION_DENIED|per.?day", re.I)  # 專案被限制、每日額度用完：連那一次重試都不做
WALL_WAIT = 300  # 秒


def wall_check():
    try:
        st = json.loads(WALL.read_text(encoding="utf-8"))
    except Exception:
        return
    if float(st.get("blocked_until", 0)) > time.time():
        if st.get("wait_for_user") or st.get("strikes") is None:
            sys.exit(f"Gemini 撞牆停著，等使用者說可以；這次不送任何請求（使用者說可以才把 {WALL} 改名保留）")
        sys.exit(f"Gemini 撞牆暫停中，到 {time.strftime('%m-%d %H:%M', time.localtime(st['blocked_until']))} 才准再試")


def wall_hit(msg, strikes):
    WALL.parent.mkdir(parents=True, exist_ok=True)
    WALL.write_text(json.dumps({"strikes": strikes, "wait_for_user": True, "blocked_until": time.time() + 100 * 365 * 86400,
                                "at": time.strftime("%Y-%m-%d %H:%M"), "reason": "voice_gen: " + (msg or "timeout")[:180]},
                               ensure_ascii=False), encoding="utf-8")


wall_check()
for attempt in range(2):  # 2026-10-10：最多試 2 次（等 5 分鐘重試 1 次）
    if used() >= CAP:
        sys.exit(f"已用滿 {CAP} 次請求，停止")
    try:
        t0 = time.time()
        it = with_deadline(lambda: client.interactions.create(
            model=MODEL,
            input=[{"type": "user_input", "content": [content]}],
            response_format={"type": "audio"},
            generation_config={"speech_config": [{"voice": G["voice"]}]}), 120)
        tmp = out_dir / "raw_src.wav"
        tmp.write_bytes(base64.b64decode(it.output_audio.data))
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(tmp), "-ar", "24000", "-ac", "1", str(raw)],
                       check=True)
        tmp.unlink()
        dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                                    str(raw)], capture_output=True, text=True).stdout)
        log_request("tts", len(text), f"ok {dur:.1f}s")
        print(f"完成：{dur:.1f} 秒，花 {time.time() - t0:.0f} 秒")
        break
    except Exception as e:
        msg = str(e)
        if isinstance(e, TimeoutError):
            log_request("tts", len(text), "timeout")
        else:
            log_request("tts", len(text), "error " + re.sub(r"\s+", " ", msg)[:120])
        if "402" in msg or "prepayment credits are depleted" in msg:
            sys.exit("Gemini 預付額度用完了")
        if isinstance(e, TimeoutError) or WALL_PAT.search(msg):
            if attempt == 0 and not NO_RETRY_PAT.search(msg):
                print(f"撞牆，等 5 分鐘只再試一次（不探測額度）：{msg[:160]}")
                client = genai.Client(api_key=API_KEY)
                time.sleep(WALL_WAIT)
                continue
            wall_hit(msg, attempt + 1)
            sys.exit(f"撞牆，停下來等使用者說可以（{WALL}）：{msg[:160]}")
        sys.exit(f"失敗：{msg[:300]}")
else:
    sys.exit("重試一次仍失敗")

job = {"group": a.group, "lang": G["lang"], "split": G["split"], "wav": str(raw),
       "lines": [{"id": l["id"], "tts": l["tts"]} for l in lines],
       "outs": [str(out_dir / "clips" / f"{l['id']}.wav") for l in lines]}
(out_dir / "clips").mkdir(exist_ok=True)
(out_dir / "job.json").write_text(json.dumps(job, ensure_ascii=False, indent=1), encoding="utf-8")
print(f"→ {out_dir}")
