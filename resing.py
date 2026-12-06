"""改词重唱：把翻唱人声的旋律搬到新歌词上，再交给 XB-SVCB 的声音模型重唱。

由 plugin.py 以 ``python resing.py --job job.json`` 启动，进度写进 job 里指定的
status.json，供插件页面轮询。

流程（全程本机，只有 edge-tts 需要联网）：

1. 读原歌词 LRC（时间轴）和新歌词 TXT（一行一句，行数要一致）；
2. 逐行把原唱人声切出来，提取它的音高曲线（pyworld）；
3. 用 edge-tts 把新歌词读出来，转成 16 kHz 单声道；
4. 用 pyworld 把 TTS 的频谱包络 + 原唱的音高曲线重新合成，得到“新词按原旋律唱”的人声；
5. 按 LRC 时间把每一行摆回时间轴，拼成完整人声；
6. 如果填了模型 ID，就调用本机 XB-SVCB 的 HTTP API 用该模型重推理一遍；
7. 如果填了伴奏，就把重唱人声和伴奏混成成品。

质量说明：这是“TTS 唱旋律 + 声音模型换音色”的近似方案，不是真正的歌声合成模型，
长音会有一点电子味；但音准、节奏跟随原唱，换音色后能听出是目标模型在唱新词。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import time
import traceback
import wave
from pathlib import Path
from typing import Any

import numpy as np

# ---------------------------------------------------------------- 状态文件


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------- 多语言
#
# 后台进程独立运行，不能 import plugin.py，所以这里自带一份三语字典。
# 语言从 job.json 的 lang 字段读（缺省 zh），state 枚举值保持不变。

LANGS = ("zh", "en", "ja")

_LANG = "zh"

_MSG: dict[str, dict[str, str]] = {
    "zh": {
        "stage.init": "初始化",
        "stage.started": "进程已启动",
        "stage.decode": "正在解码翻唱人声",
        "stage.keep_line": "第 {index}/{total} 行：保留原唱",
        "stage.line": "第 {index}/{total} 行：{text}",
        "stage.write_vocal": "正在写入改词人声",
        "stage.upload": "上传改词人声到 XB-SVCB",
        "stage.create_job": "创建重唱任务",
        "stage.queued_job": "XB-SVCB 任务 {job_id} 排队中",
        "stage.infer": "XB-SVCB 正在重推理",
        "stage.mix": "正在和伴奏混合",
        "stage.done": "完成",
        "stage.failed": "改词重唱失败",
        "err.no_vocal": "翻唱人声不存在",
        "err.not_found": "{label}不存在",
        "err.no_timeline": "LRC 里没有可用的时间轴",
        "err.line_mismatch": "新歌词行数和 LRC 对不上",
        "err.line_mismatch_msg": "LRC 有 {lrc} 行，新歌词有 {new} 行；请一行对一行。",
        "err.ffmpeg_missing": "没有找到 ffmpeg，无法处理音频。",
        "err.ffmpeg_failed": "ffmpeg 失败：{detail}",
        "err.wav16": "只支持 16-bit wav：{path}",
        "err.edge_failed": "edge-tts 合成失败（需要联网）：{error}",
        "err.api_status": "XB-SVCB 接口 {path} 返回 {status}：{text}",
        "err.api_timeout": "等待 XB-SVCB 重推理超时（>1 小时）",
        "err.rerun_failed": "XB-SVCB 重唱失败",
        "err.no_result_url": "XB-SVCB 任务完成但没有返回 result_url",
        "label.lrc": "LRC",
        "label.new_lyrics": "新歌词",
        "msg.keep_placeholder": "（保留原唱）",
        "msg.no_model": "没有填模型 ID，只生成了改词人声；要换音色请再跑一次翻唱。",
    },
    "en": {
        "stage.init": "Initialising",
        "stage.started": "Process started",
        "stage.decode": "Decoding the re-sung vocal",
        "stage.keep_line": "Line {index}/{total}: keep original",
        "stage.line": "Line {index}/{total}: {text}",
        "stage.write_vocal": "Writing the rewritten vocal",
        "stage.upload": "Uploading the rewritten vocal to XB-SVCB",
        "stage.create_job": "Creating the re-sing job",
        "stage.queued_job": "XB-SVCB job {job_id} is queued",
        "stage.infer": "XB-SVCB is re-inferring",
        "stage.mix": "Mixing with the instrumental",
        "stage.done": "Done",
        "stage.failed": "Rewritten re-sing failed",
        "err.no_vocal": "The re-sung vocal does not exist",
        "err.not_found": "{label} not found",
        "err.no_timeline": "The LRC has no usable timeline",
        "err.line_mismatch": "The new lyric lines do not match the LRC",
        "err.line_mismatch_msg": "The LRC has {lrc} lines and the new lyrics have {new}; please match them one to one.",
        "err.ffmpeg_missing": "ffmpeg was not found; the audio cannot be processed.",
        "err.ffmpeg_failed": "ffmpeg failed: {detail}",
        "err.wav16": "Only 16-bit wav is supported: {path}",
        "err.edge_failed": "edge-tts synthesis failed (network required): {error}",
        "err.api_status": "XB-SVCB API {path} returned {status}: {text}",
        "err.api_timeout": "Timed out waiting for XB-SVCB re-inference (>1 hour)",
        "err.rerun_failed": "XB-SVCB re-sing failed",
        "err.no_result_url": "The XB-SVCB job finished but did not return result_url",
        "label.lrc": "LRC",
        "label.new_lyrics": "new lyrics",
        "msg.keep_placeholder": "(keep original)",
        "msg.no_model": "No model ID was given, so only the rewritten vocal was generated; to change the voice, run a conversion again.",
    },
    "ja": {
        "stage.init": "初期化",
        "stage.started": "プロセスを起動しました",
        "stage.decode": "翻唱ボーカルをデコードしています",
        "stage.keep_line": "{index}/{total} 行目：原唱を保持",
        "stage.line": "{index}/{total} 行目：{text}",
        "stage.write_vocal": "改詞ボーカルを書き出しています",
        "stage.upload": "改詞ボーカルを XB-SVCB にアップロードしています",
        "stage.create_job": "重唱ジョブを作成しています",
        "stage.queued_job": "XB-SVCB ジョブ {job_id} が待機中です",
        "stage.infer": "XB-SVCB が再推論しています",
        "stage.mix": "伴奏とミックスしています",
        "stage.done": "完了",
        "stage.failed": "改詞重唱に失敗しました",
        "err.no_vocal": "翻唱ボーカルが存在しません",
        "err.not_found": "{label} が存在しません",
        "err.no_timeline": "LRC に使用できるタイムラインがありません",
        "err.line_mismatch": "新歌詞の行数が LRC と一致しません",
        "err.line_mismatch_msg": "LRC は {lrc} 行、新歌詞は {new} 行です。1 行ずつ対応させてください。",
        "err.ffmpeg_missing": "ffmpeg が見つからないため、音声を処理できません。",
        "err.ffmpeg_failed": "ffmpeg の実行に失敗しました：{detail}",
        "err.wav16": "16-bit wav のみ対応しています：{path}",
        "err.edge_failed": "edge-tts の合成に失敗しました（ネット接続が必要です）：{error}",
        "err.api_status": "XB-SVCB API {path} が {status} を返しました：{text}",
        "err.api_timeout": "XB-SVCB の再推論待ちがタイムアウトしました（1 時間超）",
        "err.rerun_failed": "XB-SVCB の重唱に失敗しました",
        "err.no_result_url": "XB-SVCB ジョブは完了しましたが result_url が返されませんでした",
        "label.lrc": "LRC",
        "label.new_lyrics": "新歌詞",
        "msg.keep_placeholder": "（原唱を保持）",
        "msg.no_model": "モデル ID が未指定のため、改詞ボーカルのみ生成しました。音色を変えるには、もう一度翻唱を実行してください。",
    },
}


def _set_lang(value: Any) -> str:
    global _LANG
    lang = str(value or "").strip().lower()
    if lang not in LANGS:
        lang = "zh"
    _LANG = lang
    return lang


def _t(key: str, **kw: Any) -> str:
    lang = _LANG if _LANG in LANGS else "zh"
    table = _MSG.get(lang) or _MSG["zh"]
    text = table.get(key) or _MSG["zh"].get(key) or key
    if not kw:
        return text
    try:
        return text.format(**kw)
    except (KeyError, IndexError, ValueError):
        return text


class Status:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: dict[str, Any] = {}
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(existing, dict):
                self.data.update(existing)
        except (OSError, ValueError):
            pass
        self.data.update(
            {
                "state": "running",
                "percent": 0,
                "stage": _t("stage.init"),
                "started_at": self.data.get("started_at") or _now(),
            }
        )

    def update(self, **fields: Any) -> None:
        self.data.update(fields)
        self.data["updated_at"] = _now()
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(temporary, self.path)


# ---------------------------------------------------------------- 音频工具


def _find_ffmpeg() -> str:
    env = os.environ.get("XB_SVCB_FFMPEG", "").strip()
    if env and Path(env).is_file():
        return env
    exe = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    starts = [Path(sys.executable).resolve(), Path(__file__).resolve()]
    for start in starts:
        for parent in list(start.parents)[:5]:
            for candidate in (
                parent / "tools" / "ffmpeg" / "bin" / exe,
                parent / "ffmpeg" / "bin" / exe,
                parent / "bin" / exe,
            ):
                if candidate.is_file():
                    return str(candidate)
    return shutil.which("ffmpeg") or ""


def _ffmpeg(args: list[str]) -> None:
    ffmpeg = _find_ffmpeg()
    if not ffmpeg:
        raise RuntimeError(_t("err.ffmpeg_missing"))
    completed = subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-y"] + args,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()[-400:]
        raise RuntimeError(_t("err.ffmpeg_failed", detail=detail or completed.returncode))


def _to_mono16k(src: Path, dst: Path) -> None:
    _ffmpeg(["-i", str(src), "-vn", "-ac", "1", "-ar", "16000", "-f", "wav", str(dst)])


def _read_wav(path: Path) -> tuple[np.ndarray, int]:
    with wave.open(str(path), "rb") as handle:
        frames = handle.readframes(handle.getnframes())
        rate = handle.getframerate()
        width = handle.getsampwidth()
        channels = handle.getnchannels()
    if width != 2:
        raise RuntimeError(_t("err.wav16", path=path))
    data = np.frombuffer(frames, dtype="<i2").astype(np.float64) / 32768.0
    if channels > 1:
        data = data.reshape(-1, channels).mean(axis=1)
    return data, rate


def _write_wav(path: Path, data: np.ndarray, rate: int) -> None:
    clipped = np.clip(data, -1.0, 1.0)
    pcm = (clipped * 32767.0).astype("<i2").tobytes()
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(pcm)


# ---------------------------------------------------------------- 歌词解析

_LRC_TIME = re.compile(r"\[(\d{1,3}):(\d{1,2}(?:\.\d{1,3})?)\]")


def _parse_lrc(path: Path) -> list[tuple[int, int, str]]:
    entries: list[tuple[int, str]] = []
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        stamps = _LRC_TIME.findall(raw)
        if not stamps:
            continue
        text = _LRC_TIME.sub("", raw).strip()
        if not text:
            continue
        for minutes, seconds in stamps:
            start = int(minutes) * 60000 + int(round(float(seconds) * 1000))
            entries.append((start, text))

    entries.sort(key=lambda item: item[0])
    lines: list[tuple[int, int, str]] = []
    for index, (start, text) in enumerate(entries):
        end = entries[index + 1][0] if index + 1 < len(entries) else start + 4000
        lines.append((start, max(end, start + 600), text))
    return lines


def _read_lyrics(path: Path) -> list[str]:
    lines = [
        line.strip()
        for line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
        if line.strip()
    ]
    return lines


def _rows_from_job(job: dict[str, Any]) -> list[dict[str, Any]]:
    """页面传来的逐行时间轴；空列表表示退回旧的 LRC + TXT 文件模式。"""
    raw = job.get("rows")
    rows: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return rows
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            start = int(item.get("start_ms") or 0)
            end = int(item.get("end_ms") or 0)
        except (TypeError, ValueError):
            continue
        text = str(item.get("text") or "").strip()
        raw_keep = item.get("keep")
        keep = bool(raw_keep) if raw_keep is not None else not text
        if end <= start:
            end = start + 600
        if not text and not keep:
            continue
        rows.append({"start_ms": max(0, start), "end_ms": end, "text": text, "keep": keep})
    rows.sort(key=lambda row: row["start_ms"])
    return rows


# ---------------------------------------------------------------- 音高搬运


def _resample_frames(matrix: np.ndarray, frames: int) -> np.ndarray:
    if len(matrix) == frames:
        return matrix
    index = np.linspace(0, len(matrix) - 1, frames).round().astype(int)
    return matrix[index]


def _resample_vector(values: np.ndarray, frames: int) -> np.ndarray:
    if len(values) == frames:
        return values
    source = np.linspace(0.0, 1.0, num=len(values), endpoint=True)
    target = np.linspace(0.0, 1.0, num=frames, endpoint=True)
    return np.interp(target, source, values)


def _melody_transfer(
    melody: np.ndarray, rate: int, speech: np.ndarray, target_ms: int, semitones: float
) -> np.ndarray:
    """把 speech 的音色套到 melody 的音高曲线上，时长对齐到 target_ms。"""
    import pyworld as pw

    target_samples = max(1, int(target_ms * rate / 1000))
    frames = max(1, int(target_ms / 5))

    if len(melody) < rate // 50:
        return np.zeros(target_samples, dtype=np.float64)

    f0_melody, _ = pw.harvest(np.ascontiguousarray(melody, dtype=np.float64), rate, frame_period=5.0)
    f0_speech, sp_speech, ap_speech = pw.wav2world(
        np.ascontiguousarray(speech, dtype=np.float64), rate
    )

    f0 = _resample_vector(f0_melody.astype(np.float64), frames)
    if semitones:
        f0 = f0 * (2.0 ** (float(semitones) / 12.0))
    f0 = np.where(f0 < 50.0, 0.0, f0)

    sp = _resample_frames(sp_speech, frames)
    ap = _resample_frames(ap_speech, frames)

    synthesized = pw.synthesize(
        np.ascontiguousarray(f0, dtype=np.float64),
        np.ascontiguousarray(sp, dtype=np.float64),
        np.ascontiguousarray(ap, dtype=np.float64),
        rate,
    )

    if len(synthesized) > target_samples:
        synthesized = synthesized[:target_samples]
    elif len(synthesized) < target_samples:
        synthesized = np.pad(synthesized, (0, target_samples - len(synthesized)))

    peak = float(np.max(np.abs(synthesized))) if len(synthesized) else 0.0
    if peak > 0:
        synthesized = synthesized / peak * 0.95
    return synthesized


# ---------------------------------------------------------------- 语音合成


async def _edge_save(text: str, voice: str, target: Path) -> None:
    import edge_tts

    communicate = edge_tts.Communicate(text, voice)
    await communicate.save(str(target))


def _say(text: str, voice: str, folder: Path, index: int) -> Path:
    mp3 = folder / f"tts-{index:04d}.mp3"
    wav = folder / f"tts-{index:04d}.wav"
    try:
        asyncio.run(_edge_save(text, voice, mp3))
    except Exception as exc:  # noqa: BLE001 - 联网失败要给清楚提示
        raise RuntimeError(
            _t("err.edge_failed", error=f"{type(exc).__name__}: {exc}")
        ) from exc
    _ffmpeg(["-i", str(mp3), "-vn", "-ac", "1", "-ar", "16000", "-f", "wav", str(wav)])
    try:
        mp3.unlink()
    except OSError:
        pass
    return wav


# ---------------------------------------------------------------- SVC 接口


class Api:
    def __init__(self, base: str, key: str) -> None:
        self.base = base.rstrip("/")
        self.key = key

    def _headers(self) -> dict[str, str]:
        return {"X-API-Key": self.key} if self.key else {}

    def _call(self, method: str, path: str, **kwargs: Any) -> Any:
        import requests

        url = self.base + path
        kwargs.setdefault("timeout", 60)
        response = requests.request(method, url, headers=self._headers(), **kwargs)
        if response.status_code >= 400:
            raise RuntimeError(
                _t(
                    "err.api_status",
                    path=path,
                    status=response.status_code,
                    text=response.text[:200],
                )
            )
        return response

    def health(self) -> dict[str, Any]:
        return self._call("GET", "/health", timeout=5).json()

    def models(self) -> dict[str, Any]:
        return self._call("GET", "/api/v1/models").json()

    def upload(self, path: Path) -> str:
        with path.open("rb") as handle:
            response = self._call(
                "POST",
                "/api/v1/uploads",
                files={"file": (path.name, handle, "audio/wav")},
                timeout=None,
            )
        return str(response.json()["upload_id"])

    def create_job(self, upload_id: str, model_id: str, pitch: int, device: str = "auto") -> str:
        api_device = {"auto": "auto", "cpu": "cpu", "nvidia": "cuda", "amd": "amd"}.get(device, "auto")
        response = self._call(
            "POST",
            "/api/v1/jobs",
            json={
                "source_upload_id": upload_id,
                "model_id": model_id,
                "params": {"pitch": pitch, "f0_method": "rmvpe", "device": api_device},
            },
        )
        return str(response.json()["id"])

    def wait(self, job_id: str, status: Status) -> dict[str, Any]:
        deadline = time.time() + 3600
        while time.time() < deadline:
            current = self._call("GET", f"/api/v1/jobs/{job_id}").json()
            state = str(current.get("status") or "")
            if state in ("done", "failed"):
                return current
            progress = current.get("progress")
            if isinstance(progress, (int, float)):
                status.update(percent=min(96, 86 + int(progress * 0.1)), stage=_t("stage.infer"))
            time.sleep(2)
        raise RuntimeError(_t("err.api_timeout"))

    def download(self, url: str, target: Path) -> None:
        response = self._call("GET", url, timeout=None)
        target.write_bytes(response.content)


# ---------------------------------------------------------------- 主流程


def _mix(vocal: Path, instrumental: Path, target: Path) -> None:
    _ffmpeg(
        [
            "-i",
            str(vocal),
            "-i",
            str(instrumental),
            "-filter_complex",
            "[0:a]volume=1.0[a];[1:a]volume=1.0[b];[a][b]amix=inputs=2:duration=longest:normalize=0",
            str(target),
        ]
    )


def run(job: dict[str, Any], status: Status) -> int:
    _set_lang(job.get("lang"))
    vocal_src = Path(str(job.get("vocal") or ""))
    if not vocal_src.is_file():
        status.update(state="error", stage=_t("err.no_vocal"), message=str(vocal_src), percent=0)
        return 2

    rows = _rows_from_job(job)
    keeps: list[bool] = []
    if rows:
        lines = [
            (row["start_ms"], row["end_ms"], row["text"] or _t("msg.keep_placeholder"))
            for row in rows
        ]
        new_lines = [row["text"] for row in rows]
        keeps = [bool(row["keep"]) for row in rows]
    else:
        lrc_path = Path(str(job.get("lrc") or ""))
        lyrics_path = Path(str(job.get("new_lyrics") or ""))
        for path, label in (
            (lrc_path, _t("label.lrc")),
            (lyrics_path, _t("label.new_lyrics")),
        ):
            if not path.is_file():
                status.update(
                    state="error",
                    stage=_t("err.not_found", label=label),
                    message=str(path),
                    percent=0,
                )
                return 2

        lines = _parse_lrc(lrc_path)
        if not lines:
            status.update(
                state="error",
                stage=_t("err.no_timeline"),
                message=str(lrc_path),
                percent=0,
            )
            return 2
        new_lines = _read_lyrics(lyrics_path)
        if len(new_lines) != len(lines):
            status.update(
                state="error",
                stage=_t("err.line_mismatch"),
                message=_t("err.line_mismatch_msg", lrc=len(lines), new=len(new_lines)),
                percent=0,
            )
            return 2
        keeps = [False] * len(lines)

    output_dir = Path(str(job.get("output_dir") or vocal_src.parent))
    output_dir.mkdir(parents=True, exist_ok=True)
    work = status.path.parent
    voice = str(job.get("voice") or "zh-CN-XiaoxiaoNeural")
    semitones = float(job.get("pitch") or 0)
    stem = vocal_src.stem

    status.update(percent=5, stage=_t("stage.decode"))
    source_wav = work / "vocal16k.wav"
    _to_mono16k(vocal_src, source_wav)
    audio, rate = _read_wav(source_wav)

    total_ms = max(end for _, end, _ in lines) + 1000
    canvas = np.zeros(int(total_ms * rate / 1000) + rate, dtype=np.float64)

    for index, (start, end, _) in enumerate(lines):
        text = new_lines[index]
        keep = keeps[index] if index < len(keeps) else False
        begin = int(start * rate / 1000)
        finish = min(len(audio), int(end * rate / 1000))
        if finish <= begin:
            continue

        if keep:
            # 这一行没改词：直接保留原唱旋律，不联网、不重合成。
            status.update(
                percent=8 + int(72 * index / max(len(lines), 1)),
                stage=_t("stage.keep_line", index=index + 1, total=len(lines)),
                line=index + 1,
                total=len(lines),
            )
            canvas[begin:finish] += audio[begin:finish]
            continue

        status.update(
            percent=8 + int(72 * index / max(len(lines), 1)),
            stage=_t("stage.line", index=index + 1, total=len(lines), text=text[:16]),
            line=index + 1,
            total=len(lines),
        )
        melody = audio[begin:finish]

        spoken = _say(text, voice, work, index)
        speech, _ = _read_wav(spoken)
        try:
            mixed = _melody_transfer(melody, rate, speech, end - start, semitones)
        finally:
            try:
                spoken.unlink()
            except OSError:
                pass

        canvas[begin : begin + len(mixed)] += mixed

    status.update(percent=82, stage=_t("stage.write_vocal"))
    rewritten = output_dir / f"{stem}_改词人声.wav"
    _write_wav(rewritten, canvas, rate)
    outputs = [str(rewritten)]

    model_id = str(job.get("model_id") or "").strip()
    instrumental = str(job.get("instrumental") or "").strip()
    final_vocal = rewritten

    if model_id:
        status.update(percent=86, stage=_t("stage.upload"))
        api = Api(str(job.get("api_base") or "http://127.0.0.1:8760"), str(job.get("api_key") or ""))
        upload_id = api.upload(rewritten)
        status.update(percent=88, stage=_t("stage.create_job"))
        job_id = api.create_job(upload_id, model_id, int(float(job.get("pitch") or 0)), str(job.get("device") or "auto"))
        status.update(percent=90, stage=_t("stage.queued_job", job_id=job_id))
        result = api.wait(job_id, status)
        if str(result.get("status")) != "done":
            raise RuntimeError(str(result.get("error") or _t("err.rerun_failed")))
        url = str(result.get("result_url") or "")
        if not url:
            raise RuntimeError(_t("err.no_result_url"))
        final_vocal = output_dir / f"{stem}_重唱人声.wav"
        api.download(url, final_vocal)
        outputs.append(str(final_vocal))

    if instrumental:
        inst = Path(instrumental)
        if inst.is_file():
            status.update(percent=97, stage=_t("stage.mix"))
            final = output_dir / f"{stem}_改词成品.wav"
            _mix(final_vocal, inst, final)
            outputs.append(str(final))

    status.update(
        percent=100,
        state="done",
        stage=_t("stage.done"),
        finished_at=_now(),
        lines=len(lines),
        outputs=outputs,
        message="" if model_id else _t("msg.no_model"),
    )

    for leftover in (source_wav,):
        try:
            leftover.unlink()
        except OSError:
            pass
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="XB-SVCB 改词重唱任务")
    parser.add_argument("--job", required=True)
    args = parser.parse_args(argv)

    job_path = Path(args.job).resolve()
    job = json.loads(job_path.read_text(encoding="utf-8"))
    _set_lang(job.get("lang"))
    status = Status(Path(job["status_path"]))

    status.update(pid=os.getpid(), state="running", percent=1, stage=_t("stage.started"))
    try:
        return run(job, status)
    except Exception as exc:  # noqa: BLE001 - 必须把失败写回状态文件
        traceback.print_exc()
        status.update(
            state="error",
            stage=_t("stage.failed"),
            message=f"{type(exc).__name__}: {exc}",
            finished_at=_now(),
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
