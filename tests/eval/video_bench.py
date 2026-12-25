#!/usr/bin/env python3
"""A bench for the description of an uploaded video: synthetic clips where the meaning
needs the sound, the caption or the order of events.

    python tests/eval/video_bench.py make <folder>      # the clips, with ffmpeg (drawtext and flite)
    python tests/eval/video_bench.py run <folder>       # each clip: the old and the new description
    python tests/eval/video_bench.py part <folder>      # does the endpoint take a video part?

`make` calls no model. `run` and `part` call the real vision model of the environment
(`LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL`), and `run` calls the speech service of `STT_BASE_URL`
when it is set. Give the environment as for `nami_cli.py say --real`: an env file of mode 600 in a
folder from `mktemp -d`, with `docker run --env-file`. The clips are synthetic: drawn text and a
synthetic voice. Each run prints the number of HTTP attempts to the model: count them against the
limit of the primary endpoint. `run` makes 2 descriptions for each clip, and the colour probe.

A clip passes a variant when the description has one word of each group of its checklist
(lower case, English). The checklist is fixed here, before a run. Read the descriptions too: a
word match does not show a wrong statement.

`old` is the request before 2026-11-29: the 10 frames and "What is in this video clip?". `new` is
`media.described_video`: the frames, the caption, the line that the clip answers and the transcript.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

OLD_PROMPT = "What is in this video clip? Describe the main actions and visual content."
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"

#: name: the screens in order (text, colour, seconds), the spoken text, the caption, the line that
#: the clip answers, what the meaning needs, and the checklist (one word of each group).
CLIPS: dict[str, dict[str, Any]] = {
    "kettle": {
        "screens": [("KITCHEN", "gray", 6)],
        "speech": "The water is boiling. Please turn off the stove now.",
        "needs": "sound",
        "checklist": [["boil"], ["stove", "turn off", "turn it off"]],
    },
    "pro_gamer": {
        "screens": [("TRY 1  FAILED", "darkred", 2), ("TRY 2  FAILED", "darkred", 2), ("TRY 3  FAILED", "darkred", 2)],
        "caption": "I am clearly a professional at this game",
        "needs": "caption",
        "checklist": [["fail"], ["iron", "sarcas", "joke", "self-deprecat", "mock", "humor", "humour"]],
    },
    "liftoff": {
        "screens": [("3", "navy", 2), ("2", "navy", 2), ("1", "navy", 2), ("LIFTOFF", "orange", 2)],
        "speech": "Three. Two. One. We have liftoff.",
        "needs": "order",
        "checklist": [["countdown", "count down", "counts down", "3, 2, 1", "3 to 1", "three"], ["liftoff", "lift off", "launch"]],
    },
    "forecast": {
        "screens": [("FORECAST  SUNNY DAY", "gold", 7)],
        "speech": "It has rained all week. The forecast was wrong again.",
        "caption": "forecast and reality",
        "needs": "sound and caption",
        "checklist": [["sunny"], ["rain"], ["wrong", "contrast", "contradict", "opposite", "iron", "inaccura", "mismatch", "differ", "unreliab"]],
    },
    "choose": {
        "screens": [("A  RED JACKET", "firebrick", 3), ("B  BLUE JACKET", "royalblue", 3)],
        "speech": "Which one should I buy? Please help me choose.",
        "needs": "sound",
        "checklist": [["jacket"], ["choose", "which", "pick", "opinion", "advice", "decide", "buy"]],
    },
    "one_change": {
        "screens": [("TESTS  25 PASSED", "darkgreen", 3), ("TESTS  0 PASSED", "darkred", 3)],
        "caption": "my code after one small change",
        "answers": "how is the refactor going?",
        "needs": "order and caption",
        "checklist": [["25"], ["0 passed", "zero", " 0 "], ["broke", "break", "fail", "worse", "went wrong", "ruin", "badly", "disast", "joke", "iron", "humor", "humour"]],
    },
    "bars": {
        "screens": [("", "bars", 6)],
        "tone": True,
        "needs": "nothing: the point must stay open",
        "checklist": [["not clear", "unclear", "no clear", "cannot", "can't", "no speech", "does not show", "doesn't show", "not shown", "unknown"]],
    },
}


def _quote(text: str) -> str:
    """`text` as one option value of an ffmpeg filter."""
    return text.replace("\\", "\\\\").replace(":", "\\:").replace("'", "").replace(",", "\\,")


def make(folder: str) -> dict[str, Any]:
    """Write each clip of CLIPS and `clips.json` into `folder`."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise SystemExit("ffmpeg not found: run `make` in the test image")
    out = Path(folder)
    out.mkdir(parents=True, exist_ok=True)
    made = {}
    for name, clip in CLIPS.items():
        total = sum(seconds for _, _, seconds in clip["screens"])
        if clip["screens"][0][1] == "bars":
            video = f"testsrc=s=480x360:r=10:d={total}"
        else:
            video = f"color=c=black:s=480x360:r=10:d={total}"
            start = 0
            for text, colour, seconds in clip["screens"]:
                window = f"between(t\\,{start}\\,{start + seconds - 0.01})"
                video += f",drawbox=x=0:y=0:w=480:h=360:color={colour}:t=fill:enable='{window}'"
                video += (
                    f",drawtext=fontfile={FONT}:text='{_quote(text)}':fontcolor=white:fontsize=40:"
                    f"x=(w-text_w)/2:y=(h-text_h)/2:enable='{window}'"
                )
                start += seconds
        cmd = [ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", video]
        if clip.get("speech"):
            cmd += ["-f", "lavfi", "-i", f"flite=text='{_quote(clip['speech'])}':voice=slt", "-af", "apad", "-c:a", "aac"]
        elif clip.get("tone"):
            cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={total}", "-c:a", "aac"]
        path = out / f"{name}.mp4"
        subprocess.run([*cmd, "-t", str(total), "-pix_fmt", "yuv420p", str(path)], check=True, capture_output=True, timeout=180)
        made[name] = {"bytes": path.stat().st_size, "seconds": total}
    (out / "clips.json").write_text(json.dumps(made, indent=1), encoding="utf-8")
    return made


def passes(description: str, checklist: list[list[str]]) -> list[bool]:
    """For each group of the checklist: True when the description has one of its words."""
    text = f" {description.lower()} "
    return [any(word in text for word in group) for group in checklist]


def _client(attempts: list[dict[str, Any]]):
    from app.config import Settings
    from app.main import build_llm

    settings = Settings.load()
    if not settings.llm_base_url or not settings.llm_api_key:
        raise SystemExit("the model settings are not in the environment (LLM_BASE_URL, LLM_API_KEY, LLM_MODEL)")
    client = build_llm(settings)
    client.set_recorder(lambda row: attempts.append({key: row.get(key) for key in ("kind", "status", "duration_ms")}))
    return settings, client


async def _run(folder: str, only: list[str]) -> dict[str, Any]:
    import app.media as media
    import app.media_prompts as media_prompts

    attempts: list[dict[str, Any]] = []
    settings, client = _client(attempts)
    rows = []
    try:
        for name, clip in CLIPS.items():
            if only and name not in only:
                continue
            data = (Path(folder) / f"{name}.mp4").read_bytes()
            seconds = sum(s for _, _, s in clip["screens"])
            item = SimpleNamespace(file_id=name, file_unique_id=name, file_size=len(data), duration=seconds, thumbnail=None)
            answers = clip.get("answers")
            message = SimpleNamespace(
                video=item, video_note=None, caption=clip.get("caption"),
                reply_to_message=SimpleNamespace(text=answers, caption=None) if answers else None,
            )

            async def download(file_id: str, data: bytes = data) -> io.BytesIO:
                return io.BytesIO(data)

            bot = SimpleNamespace(download=download)
            sheet, _ = await media.video_image_data_url(bot, item, data)
            system = media_prompts.load_media_prompt("media_vision", locale="en") or media_prompts.VISION_SYSTEM_EN
            old = await client.describe_image(
                system=system, prompt=media.with_output_language(OLD_PROMPT, "en", "the description", follow_chat=False),
                data_url=sheet, max_tokens=200,
            )
            new, _ = await media.described_video(bot, client, message, locale="en", settings=settings)
            rows.append({
                "clip": name, "needs": clip["needs"], "old": old, "new": new,
                "old_checks": passes(old, clip["checklist"]), "new_checks": passes(new, clip["checklist"]),
            })
    finally:
        await client.aclose()
    return {"speech_service": bool(settings.stt_base_url), "attempts": attempts, "rows": rows}


async def _part(folder: str, name: str) -> dict[str, Any]:
    """One request for each form of a video part. The clip is `liftoff`: the answer of a model that
    reads the clip has the last word on the screen and a word of the speech."""
    import httpx

    base = os.environ.get("LLM_BASE_URL", "").rstrip("/")
    key = os.environ.get("LLM_API_KEY", "")
    model = os.environ.get("LLM_MODEL", "")
    if not base or not key or not model:
        raise SystemExit("the model settings are not in the environment (LLM_BASE_URL, LLM_API_KEY, LLM_MODEL)")
    url = "data:video/mp4;base64," + base64.b64encode((Path(folder) / f"{name}.mp4").read_bytes()).decode("ascii")
    ask = (
        "If you got a video, answer in one line: the last word that is on the screen, then the words that the "
        "voice says. If you got no video, answer only: none."
    )
    forms = {
        "video_url": {"type": "video_url", "video_url": {"url": url}},
        "input_video": {"type": "input_video", "input_video": {"data": url.split(",", 1)[1], "format": "mp4"}},
        "file": {"type": "file", "file": {"filename": "clip.mp4", "file_data": url}},
        "image_url": {"type": "image_url", "image_url": {"url": url}},
    }
    results = {}
    async with httpx.AsyncClient(timeout=90.0) as http:
        for form, part in forms.items():
            body = {
                "model": model, "max_tokens": 80, "temperature": 0,
                "messages": [{"role": "user", "content": [{"type": "text", "text": ask}, part]}],
            }
            try:
                answer = await http.post(f"{base}/chat/completions", json=body, headers={"Authorization": f"Bearer {key}"})
            except httpx.HTTPError as exc:
                results[form] = {"status": type(exc).__name__}
                continue
            text = ""
            try:
                data = answer.json()
                text = str((data.get("choices") or [{}])[0].get("message", {}).get("content") or data.get("error") or "")
            except (ValueError, AttributeError, IndexError, TypeError):
                text = answer.text
            results[form] = {"status": answer.status_code, "text": " ".join(text.split())[:240]}
    return {"requests": len(results), "results": results}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("command", choices=("make", "run", "part"))
    parser.add_argument("folder", help="the folder of the clips")
    parser.add_argument("--only", action="append", default=[], help="a clip name; more than one is possible")
    parser.add_argument("--json", action="store_true", help="print one JSON object")
    args = parser.parse_args(argv)
    if args.command == "make":
        result: dict[str, Any] = make(args.folder)
    elif args.command == "part":
        result = asyncio.run(_part(args.folder, (args.only or ["liftoff"])[0]))
    else:
        result = asyncio.run(_run(args.folder, args.only))
    if args.json or args.command != "run":
        print(json.dumps(result, ensure_ascii=False, indent=1))
        return 0
    print(f"speech service: {'set' if result['speech_service'] else 'not set'}  HTTP attempts to the model: {len(result['attempts'])}")
    for variant in ("old", "new"):
        done = sum(all(row[f"{variant}_checks"]) for row in result["rows"])
        print(f"{variant}: {done} of {len(result['rows'])} clips have each item of their checklist")
    for row in result["rows"]:
        print(f"\n## {row['clip']} (the meaning needs: {row['needs']})")
        for variant in ("old", "new"):
            marks = "".join("+" if ok else "-" for ok in row[f"{variant}_checks"])
            print(f"{variant} [{marks}] {row[variant]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
