"""改词重唱 · XB-SVCB 插件后端。

宿主 Worker 只有标准库；真正的处理交给带 pyworld / edge-tts 的解释器（默认
XB-SVCB 自带的 ``.venv-svc``）在后台跑 ``resing.py``，插件只负责校验参数、启动
进程、汇报进度、取消任务。

思路：拿翻唱后的人声当“旋律模板”，用 edge-tts 把新歌词读出来，再用 pyworld 把
TTS 的音色套到原旋律的音高曲线上，拼成新词人声；如果填了模型 ID，就调用本机
XB-SVCB 的 HTTP API 让该模型重推理，最后可选和伴奏混合。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

from xb_svcb_plugin import Plugin, PluginContext

PLUGIN_ID = "com.xbsvcb.lyrics-resing"
plugin = Plugin(PLUGIN_ID)

AUDIO_EXTS = (".wav", ".mp3", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wma", ".aif", ".aiff")

_JOB_ID = re.compile(r"^\d{8}-\d{6}$")

_STATE_LABELS = {
    "queued": "排队中",
    "running": "运行中",
    "done": "已完成",
    "error": "失败",
    "cancelled": "已取消",
}

# ------------------------------------------------------------------ 多语言
#
# 混合插件页面通过 runAction 传 values.lang（zh/en/ja）；返回给页面看的文本
# 一律走 _MSG + _t，字段名保持不变。旧的声明式动作（start_files /
# status_text / cancel_text / probe_env / list_models）已经不再暴露给用户，
# 保持原样，不参与翻译。

LANGS = ("zh", "en", "ja")

_MSG: dict[str, dict[str, str]] = {
    "zh": {
        "state.queued": "排队中",
        "state.running": "运行中",
        "state.done": "已完成",
        "state.error": "失败",
        "state.cancelled": "已取消",
        "device.auto": "自动（有显卡就用）",
        "device.auto.tip": "按软件设置自动选",
        "device.cpu": "CPU",
        "device.cpu.tip": "只用处理器，最稳",
        "device.nvidia": "NVIDIA 显卡（CUDA）",
        "device.nvidia.tip": "需要 CUDA 版 PyTorch",
        "device.amd": "AMD 显卡（ROCm）",
        "device.amd.tip": "需要 ROCm 版 PyTorch",
        "voice.zh-CN-XiaoxiaoNeural": "晓晓 · 女声（普通话）",
        "voice.zh-CN-YunxiNeural": "云希 · 男声（普通话）",
        "voice.zh-CN-YunjianNeural": "云健 · 男声（普通话）",
        "voice.zh-CN-XiaoyiNeural": "晓伊 · 女声（普通话）",
        "voice.zh-CN-YunyangNeural": "云扬 · 男声（新闻）",
        "voice.zh-CN-liaoning-XiaobeiNeural": "晓北 · 女声（东北）",
        "voice.zh-CN-shaanxi-XiaoniNeural": "晓妮 · 女声（陕西）",
        "voice.zh-TW-HsiaoChenNeural": "曉臻 · 女声（台湾）",
        "voice.zh-TW-YunJheNeural": "雲哲 · 男声（台湾）",
        "voice.zh-HK-HiuMaanNeural": "曉曼 · 女声（粤语）",
        "voice.zh-HK-WanLungNeural": "雲龍 · 男声（粤语）",
        "voice.en-US-AriaNeural": "Aria · 女声（英语）",
        "voice.ja-JP-NanamiNeural": "七海 · 女声（日语）",
        "probe.env": "✅ 处理环境：Python {python} / numpy {numpy} / pyworld {pyworld} / edge-tts {edge_tts}",
        "probe.api_online": "✅ XB-SVCB 接口在线（{count} 个模型）",
        "probe.api_offline": "⚠ XB-SVCB 接口没开：要自动重唱请到 资料库 → API 接入 → 启动服务；只生成改词人声不需要。",
        "probe.err.no_file": "文件不存在",
        "probe.err.timeout": "探测超时（>{seconds:.0f}s）",
        "probe.err.spawn": "无法启动：{error}",
        "probe.err.exit_code": "退出码 {code}",
        "probe.err.no_output": "没有输出",
        "probe.err.bad_json": "输出不是 JSON",
        "probe.err.missing": "缺少 {packages}（这个解释器里没装）",
        "probe.err.detail": "{detail}",
        "interp.head": "没有找到能用的处理环境（需要 numpy + pyworld + edge-tts + requests）。",
        "interp.hint": "XB-SVCB 自带的 G:\\XB-SVCB\\.venv-svc\\Scripts\\python.exe 一般就够用；",
        "interp.hint2": "也可以在“Python 解释器”里手动填一个装好这些包的 python.exe。",
        "interp.failure": "- {path}: {error}",
        "interp.no_candidate": "没有找到带 pyworld / edge-tts 的解释器",
        "interp.missing_pkg": "缺少 {name}",
        "job.bad_id": "任务号格式不对：{value}（应形如 20261205-140000）",
        "import.no_file": "LRC 文件不存在：{path}",
        "import.read_failed": "读取 LRC 失败：{error}",
        "import.need_source": "请先填 LRC 路径，或点“粘贴 LRC”。",
        "import.no_timeline": "LRC 里没有可用的时间轴；需要有 [mm:ss.xx] 这样的时间标记。",
        "import.source_pasted": "粘贴的 LRC",
        "import.source_file": "LRC 文件：{name}",
        "import.warn_missing_line": "第 {line} 行没有对应新歌词，先保留原文",
        "import.warn_extra_lines": "新歌词比 LRC 多 {count} 行，多出的没有放进来",
        "plan.empty": "时间轴是空的：先读 LRC，或点“加一行”手动添加。",
        "plan.note.keep": "保留原唱",
        "plan.note.too_long": "偏长",
        "plan.note.too_short": "偏短",
        "plan.note.ok": "合适",
        "plan.note.overlap": "重叠",
        "plan.warn_overlap": "第 {line} 行和上一行时间重叠",
        "plan.warn_after_end": "第 {line} 行起点超出音频时长",
        "start.need_vocal": "请先填写翻唱后的人声文件，例如 ...\\vocals.wav。",
        "start.vocal_missing": "人声文件不存在：{path}",
        "start.bad_format": "不支持的音频格式：{suffix}",
        "start.bad_pitch": "变调必须是整数半音，例如 0 / -2 / 3：{value}",
        "start.pitch_range": "变调范围是 -24 到 24 个半音。",
        "start.bad_device": "不支持的计算设备：{device}",
        "start.inst_missing": "伴奏文件不存在：{path}",
        "start.busy": "任务 {job_id} 仍在运行，请等它结束或先取消。",
        "start.source_manual": "手动指定",
        "start.source_work_inst": "自动用作品的伴奏",
        "mode.rewrite_mix": "重唱并混伴奏",
        "mode.resing": "只重唱",
        "mode.rewrite_only": "只生成改词人声",
        "source.none": "不重唱：只生成改词人声",
        "source.auto_work": "自动：作品用过的模型",
        "source.auto_default": "自动：软件默认模型",
        "source.manual_offline": "手动指定（接口没连上，交给后台任务校验）",
        "source.manual": "手动选择",
        "model.auto_need_api": "自动选模型需要 XB-SVCB 正在运行并开启 API 接入（{error}）。可以手动选一个模型，或选“不重唱”。",
        "model.empty": "模型列表是空的，请先在 XB-SVCB 里导入声音模型。",
        "model.no_convertible": "没有能直接翻唱的模型；SeedVC 需要参考音频，本插件不支持。",
        "model.index_range": "模型序号 {index} 超出范围（1-{count}）。",
        "model.seed_at_index": "第 {index} 个模型是 SeedVC，需要参考音频，本插件不支持；换一个或改用模型 ID。",
        "model.seed_by_id": "这个模型是 SeedVC，需要参考音频，本插件不支持。",
        "model.not_in_list": "模型列表里没有 {value}。可用模型：\n{listing}",
        "api.need_service": "要用模型重唱，需要先启动 XB-SVCB 的 API 服务：资料库 → API 接入 → 启动服务（默认 127.0.0.1:8760）。当前连不上：{error}。不想重唱就把模型选成“不重唱”。",
        "status.no_task": "还没有任务",
        "status.stale": "后台进程已不在运行，任务可能被终止；可以重新开始。",
        "cancel.none": "没有可取消的任务。",
        "cancel.not_found": "找不到任务 {job_id}。",
        "cancel.finished": "任务已经结束，不用取消。",
        "cancel.kill_failed": "结束进程失败：{error}",
        "cancel.still_running": "结束进程失败（PID {pid} 仍在运行）。",
        "cancel.stage": "已取消",
        "cancel.stored_message": "用户手动取消；中间文件可以删掉重跑。",
        "cancel.done_message": "已取消。",
        "reveal.no_dir": "还没有输出目录可以打开。",
        "reveal.not_found": "目录不存在：{path}",
        "reveal.open_failed": "打开目录失败：{error}",
        "launch.no_script": "插件包缺少 resing.py，请重新安装插件。",
        "launch.spawn_failed": "无法启动处理进程：{error}",
        "launch.stage_queued": "已排队",
        "launch.stage_started": "后台进程已启动",
    },
    "en": {
        "state.queued": "Queued",
        "state.running": "Running",
        "state.done": "Done",
        "state.error": "Failed",
        "state.cancelled": "Cancelled",
        "device.auto": "Auto (use GPU if available)",
        "device.auto.tip": "Uses the software's automatic choice",
        "device.cpu": "CPU",
        "device.cpu.tip": "CPU only, most stable",
        "device.nvidia": "NVIDIA GPU (CUDA)",
        "device.nvidia.tip": "Needs the CUDA build of PyTorch",
        "device.amd": "AMD GPU (ROCm)",
        "device.amd.tip": "Needs the ROCm build of PyTorch",
        "voice.zh-CN-XiaoxiaoNeural": "Xiaoxiao · Female (Mandarin)",
        "voice.zh-CN-YunxiNeural": "Yunxi · Male (Mandarin)",
        "voice.zh-CN-YunjianNeural": "Yunjian · Male (Mandarin)",
        "voice.zh-CN-XiaoyiNeural": "Xiaoyi · Female (Mandarin)",
        "voice.zh-CN-YunyangNeural": "Yunyang · Male (News)",
        "voice.zh-CN-liaoning-XiaobeiNeural": "Xiaobei · Female (Northeastern)",
        "voice.zh-CN-shaanxi-XiaoniNeural": "Xiaoni · Female (Shaanxi)",
        "voice.zh-TW-HsiaoChenNeural": "HsiaoChen · Female (Taiwan)",
        "voice.zh-TW-YunJheNeural": "YunJhe · Male (Taiwan)",
        "voice.zh-HK-HiuMaanNeural": "HiuMaan · Female (Cantonese)",
        "voice.zh-HK-WanLungNeural": "WanLung · Male (Cantonese)",
        "voice.en-US-AriaNeural": "Aria · Female (English)",
        "voice.ja-JP-NanamiNeural": "Nanami · Female (Japanese)",
        "probe.env": "✅ Processing environment: Python {python} / numpy {numpy} / pyworld {pyworld} / edge-tts {edge_tts}",
        "probe.api_online": "✅ XB-SVCB API is online ({count} models)",
        "probe.api_offline": "⚠ XB-SVCB API is not running: for automatic re-singing go to Library → API access → Start service; generating only the rewritten vocal does not need it.",
        "probe.err.no_file": "File not found",
        "probe.err.timeout": "Probe timed out (>{seconds:.0f}s)",
        "probe.err.spawn": "Could not start: {error}",
        "probe.err.exit_code": "Exit code {code}",
        "probe.err.no_output": "No output",
        "probe.err.bad_json": "Output is not JSON",
        "probe.err.missing": "Missing {packages} (not installed in this interpreter)",
        "probe.err.detail": "{detail}",
        "interp.head": "No usable processing environment was found (numpy + pyworld + edge-tts + requests are required). ",
        "interp.hint": "The bundled G:\\XB-SVCB\\.venv-svc\\Scripts\\python.exe is usually enough; ",
        "interp.hint2": "you can also enter a python.exe with these packages in “Python interpreter”.",
        "interp.failure": "- {path}: {error}",
        "interp.no_candidate": "No interpreter with pyworld / edge-tts was found",
        "interp.missing_pkg": "Missing {name}",
        "job.bad_id": "Invalid job ID: {value} (expected like 20261205-140000)",
        "import.no_file": "LRC file not found: {path}",
        "import.read_failed": "Failed to read the LRC: {error}",
        "import.need_source": "Fill in an LRC path first, or click “Paste LRC”.",
        "import.no_timeline": "The LRC has no usable timeline; it needs time tags like [mm:ss.xx].",
        "import.source_pasted": "Pasted LRC",
        "import.source_file": "LRC file: {name}",
        "import.warn_missing_line": "Line {line} has no matching new lyric; the original text is kept for now",
        "import.warn_extra_lines": "The new lyrics have {count} more lines than the LRC; the extra lines were skipped",
        "plan.empty": "The timeline is empty: load an LRC first, or click “Add line” to add rows manually.",
        "plan.note.keep": "Keep original",
        "plan.note.too_long": "Too long",
        "plan.note.too_short": "Too short",
        "plan.note.ok": "Good",
        "plan.note.overlap": "Overlap",
        "plan.warn_overlap": "Line {line} overlaps the previous line",
        "plan.warn_after_end": "Line {line} starts after the end of the audio",
        "start.need_vocal": "Fill in the re-sung vocal file first, e.g. ...\\vocals.wav.",
        "start.vocal_missing": "Vocal file not found: {path}",
        "start.bad_format": "Unsupported audio format: {suffix}",
        "start.bad_pitch": "Pitch must be whole semitones, e.g. 0 / -2 / 3: {value}",
        "start.pitch_range": "The pitch range is -24 to 24 semitones.",
        "start.bad_device": "Unsupported compute device: {device}",
        "start.inst_missing": "Instrumental file not found: {path}",
        "start.busy": "Job {job_id} is still running; wait for it to finish or cancel it first.",
        "start.source_manual": "Specified manually",
        "start.source_work_inst": "Automatically using the work's instrumental",
        "mode.rewrite_mix": "Re-sing and mix with the instrumental",
        "mode.resing": "Re-sing only",
        "mode.rewrite_only": "Generate the rewritten vocal only",
        "source.none": "No re-sing: generate the rewritten vocal only",
        "source.auto_work": "Auto: the model used by this work",
        "source.auto_default": "Auto: the software's default model",
        "source.manual_offline": "Specified manually (API unreachable; the background job will validate)",
        "source.manual": "Manually selected",
        "model.auto_need_api": "Automatic model selection needs XB-SVCB running with API access enabled ({error}). Pick a model manually, or choose “No re-sing”.",
        "model.empty": "The model list is empty; import voice models in XB-SVCB first.",
        "model.no_convertible": "No model can be used directly for conversion; SeedVC needs a reference audio, which this plugin does not support.",
        "model.index_range": "Model number {index} is out of range (1-{count}).",
        "model.seed_at_index": "Model {index} is SeedVC, which needs a reference audio and is not supported; choose another or use a model ID.",
        "model.seed_by_id": "This model is SeedVC, which needs a reference audio and is not supported.",
        "model.not_in_list": "Model {value} is not in the list. Available models:\n{listing}",
        "api.need_service": "To re-sing with a model, start the XB-SVCB API service first: Library → API access → Start service (default 127.0.0.1:8760). Currently unreachable: {error}. To skip re-singing, set the model to “No re-sing”.",
        "status.no_task": "No job yet",
        "status.stale": "The background process is no longer running; the job may have been terminated. You can start again.",
        "cancel.none": "There is no job to cancel.",
        "cancel.not_found": "Job {job_id} not found.",
        "cancel.finished": "The job has already finished; no need to cancel.",
        "cancel.kill_failed": "Failed to stop the process: {error}",
        "cancel.still_running": "Failed to stop the process (PID {pid} is still running).",
        "cancel.stage": "Cancelled",
        "cancel.stored_message": "Cancelled by the user; intermediate files can be deleted and the job rerun.",
        "cancel.done_message": "Cancelled.",
        "reveal.no_dir": "There is no output folder to open yet.",
        "reveal.not_found": "Folder not found: {path}",
        "reveal.open_failed": "Failed to open the folder: {error}",
        "launch.no_script": "The plugin package is missing resing.py; please reinstall the plugin.",
        "launch.spawn_failed": "Could not start the processing process: {error}",
        "launch.stage_queued": "Queued",
        "launch.stage_started": "Background process started",
    },
    "ja": {
        "state.queued": "待機中",
        "state.running": "実行中",
        "state.done": "完了",
        "state.error": "失敗",
        "state.cancelled": "キャンセル済み",
        "device.auto": "自動（GPU があれば使用）",
        "device.auto.tip": "ソフトの設定に従って自動選択",
        "device.cpu": "CPU",
        "device.cpu.tip": "CPU のみ、最も安定",
        "device.nvidia": "NVIDIA グラフィック（CUDA）",
        "device.nvidia.tip": "CUDA 版 PyTorch が必要",
        "device.amd": "AMD グラフィック（ROCm）",
        "device.amd.tip": "ROCm 版 PyTorch が必要",
        "voice.zh-CN-XiaoxiaoNeural": "暁暁・女性（普通話）",
        "voice.zh-CN-YunxiNeural": "雲希・男性（普通話）",
        "voice.zh-CN-YunjianNeural": "雲健・男性（普通話）",
        "voice.zh-CN-XiaoyiNeural": "暁伊・女性（普通話）",
        "voice.zh-CN-YunyangNeural": "雲揚・男性（ニュース）",
        "voice.zh-CN-liaoning-XiaobeiNeural": "暁北・女性（東北）",
        "voice.zh-CN-shaanxi-XiaoniNeural": "暁妮・女性（陝西）",
        "voice.zh-TW-HsiaoChenNeural": "曉臻・女性（台湾）",
        "voice.zh-TW-YunJheNeural": "雲哲・男性（台湾）",
        "voice.zh-HK-HiuMaanNeural": "曉曼・女性（広東語）",
        "voice.zh-HK-WanLungNeural": "雲龍・男性（広東語）",
        "voice.en-US-AriaNeural": "Aria・女性（英語）",
        "voice.ja-JP-NanamiNeural": "七海・女性（日本語）",
        "probe.env": "✅ 処理環境：Python {python} / numpy {numpy} / pyworld {pyworld} / edge-tts {edge_tts}",
        "probe.api_online": "✅ XB-SVCB API はオンラインです（モデル {count} 件）",
        "probe.api_offline": "⚠ XB-SVCB API が起動していません：自動で重唱するには ライブラリ → API 接続 → サービス開始 を実行してください。改詞ボーカルのみの生成には不要です。",
        "probe.err.no_file": "ファイルが存在しません",
        "probe.err.timeout": "調査がタイムアウトしました（>{seconds:.0f} 秒）",
        "probe.err.spawn": "起動できません：{error}",
        "probe.err.exit_code": "終了コード {code}",
        "probe.err.no_output": "出力がありません",
        "probe.err.bad_json": "出力が JSON ではありません",
        "probe.err.missing": "{packages} が不足しています（この環境にはインストールされていません）",
        "probe.err.detail": "{detail}",
        "interp.head": "使用できる処理環境が見つかりません（numpy + pyworld + edge-tts + requests が必要です）。",
        "interp.hint": "XB-SVCB 同梱の G:\\XB-SVCB\\.venv-svc\\Scripts\\python.exe で通常は事足ります。",
        "interp.hint2": "「Python インタープリタ」にこれらのパッケージを入れた python.exe を手動で指定することもできます。",
        "interp.failure": "- {path}：{error}",
        "interp.no_candidate": "pyworld / edge-tts が入ったインタープリタが見つかりません",
        "interp.missing_pkg": "{name} が不足しています",
        "job.bad_id": "ジョブ番号の形式が正しくありません：{value}（20261205-140000 の形式）",
        "import.no_file": "LRC ファイルが見つかりません：{path}",
        "import.read_failed": "LRC の読み込みに失敗しました：{error}",
        "import.need_source": "先に LRC パスを入力するか、「LRC を貼り付け」をクリックしてください。",
        "import.no_timeline": "LRC に使用できるタイムラインがありません。[mm:ss.xx] のようなタイムタグが必要です。",
        "import.source_pasted": "貼り付けた LRC",
        "import.source_file": "LRC ファイル：{name}",
        "import.warn_missing_line": "{line} 行目に対応する新歌詞がないため、元の歌詞を残します",
        "import.warn_extra_lines": "新歌詞が LRC より {count} 行多いため、余分な行は取り込んでいません",
        "plan.empty": "タイムラインが空です：先に LRC を読み込むか、「行を追加」で手動追加してください。",
        "plan.note.keep": "原唱を保持",
        "plan.note.too_long": "長すぎ",
        "plan.note.too_short": "短すぎ",
        "plan.note.ok": "適切",
        "plan.note.overlap": "重複",
        "plan.warn_overlap": "{line} 行目が前の行と時間的に重なっています",
        "plan.warn_after_end": "{line} 行目の開始位置が音声の長さを超えています",
        "start.need_vocal": "先に翻唱後のボーカルファイルを入力してください（例：...\\vocals.wav）。",
        "start.vocal_missing": "ボーカルファイルが見つかりません：{path}",
        "start.bad_format": "未対応の音声形式です：{suffix}",
        "start.bad_pitch": "変調は整数の半音で指定してください（例：0 / -2 / 3）：{value}",
        "start.pitch_range": "変調の範囲は -24〜24 半音です。",
        "start.bad_device": "未対応の計算デバイスです：{device}",
        "start.inst_missing": "伴奏ファイルが見つかりません：{path}",
        "start.busy": "ジョブ {job_id} はまだ実行中です。終了を待つか、先にキャンセルしてください。",
        "start.source_manual": "手動指定",
        "start.source_work_inst": "作品の伴奏を自動使用",
        "mode.rewrite_mix": "重唱して伴奏とミックス",
        "mode.resing": "重唱のみ",
        "mode.rewrite_only": "改詞ボーカルのみ生成",
        "source.none": "重唱なし：改詞ボーカルのみ生成",
        "source.auto_work": "自動：この作品で使用したモデル",
        "source.auto_default": "自動：ソフトのデフォルトモデル",
        "source.manual_offline": "手動指定（API に接続できないため、バックグラウンドで検証します）",
        "source.manual": "手動選択",
        "model.auto_need_api": "自動モデル選択には XB-SVCB の起動と API 接続の有効化が必要です（{error}）。手動でモデルを選ぶか、「重唱なし」を選択してください。",
        "model.empty": "モデル一覧が空です。先に XB-SVCB で音声モデルをインポートしてください。",
        "model.no_convertible": "そのまま翻唱に使えるモデルがありません。SeedVC は参照音声が必要なため、このプラグインでは未対応です。",
        "model.index_range": "モデル番号 {index} は範囲外です（1〜{count}）。",
        "model.seed_at_index": "{index} 番目のモデルは SeedVC で参照音声が必要なため未対応です。別のモデルを選ぶか、モデル ID を指定してください。",
        "model.seed_by_id": "このモデルは SeedVC で、参照音声が必要なため未対応です。",
        "model.not_in_list": "モデル一覧に {value} はありません。利用可能なモデル：\n{listing}",
        "api.need_service": "モデルで重唱するには、先に XB-SVCB の API サービスを起動してください：ライブラリ → API 接続 → サービス開始（既定 127.0.0.1:8760）。現在接続できません：{error}。重唱しない場合はモデルを「重唱なし」にしてください。",
        "status.no_task": "ジョブはまだありません",
        "status.stale": "バックグラウンドプロセスが動作していません。ジョブが中断された可能性があります。もう一度開始できます。",
        "cancel.none": "キャンセルできるジョブがありません。",
        "cancel.not_found": "ジョブ {job_id} が見つかりません。",
        "cancel.finished": "ジョブはすでに終了しています。キャンセルの必要はありません。",
        "cancel.kill_failed": "プロセスの終了に失敗しました：{error}",
        "cancel.still_running": "プロセスの終了に失敗しました（PID {pid} がまだ実行中です）。",
        "cancel.stage": "キャンセル済み",
        "cancel.stored_message": "ユーザーが手動でキャンセルしました。中間ファイルは削除して再実行できます。",
        "cancel.done_message": "キャンセルしました。",
        "reveal.no_dir": "開ける出力フォルダがまだありません。",
        "reveal.not_found": "フォルダが見つかりません：{path}",
        "reveal.open_failed": "フォルダを開けませんでした：{error}",
        "launch.no_script": "プラグインに resing.py がありません。再インストールしてください。",
        "launch.spawn_failed": "処理プロセスを起動できません：{error}",
        "launch.stage_queued": "待機中",
        "launch.stage_started": "バックグラウンドプロセスを起動しました",
    },
}


# 文件浏览 / 复制的文案（页面 browse / copyin 用）
_MSG_FILES: dict[str, dict[str, str]] = {
    "zh": {
        "browse.missing": "路径不存在：{path}",
        "browse.denied": "无法读取这个目录：{error}",
        "copyin.missing": "要复制的文件不存在：{path}",
        "copyin.failed": "复制失败：{error}",
    },
    "en": {
        "browse.missing": "Path not found: {path}",
        "browse.denied": "Cannot read this folder: {error}",
        "copyin.missing": "File to copy not found: {path}",
        "copyin.failed": "Copy failed: {error}",
    },
    "ja": {
        "browse.missing": "パスが存在しません：{path}",
        "browse.denied": "このフォルダーを読めません：{error}",
        "copyin.missing": "コピーするファイルが見つかりません：{path}",
        "copyin.failed": "コピーに失敗しました：{error}",
    },
}

for _files_lang, _files_table in _MSG_FILES.items():
    _MSG.setdefault(_files_lang, {}).update(_files_table)


def _lang(values: dict[str, Any] | None, ctx: PluginContext) -> str:
    lang = str((values or {}).get("lang") or "").strip().lower()
    if lang not in LANGS:
        lang = str(ctx.config.get("lang") or "zh").strip().lower()
    if lang not in LANGS:
        lang = "zh"
    ctx.config["lang"] = lang
    return lang


# ---------------------------------------------------- 内置播放器 文案

_MSG_PLAYER: dict[str, dict[str, str]] = {
    "zh": {
        "player.missing": "这个文件不存在：{path}",
        "player.bad_ext": "只能试听音频文件（wav / mp3 / flac 等）。",
        "player.no_server": "本地播放服务没有启动成功：{error}",
        "player.too_big": "文件太大（{mb} MB），不适合在插件里试听。",
    },
    "en": {
        "player.missing": "File not found: {path}",
        "player.bad_ext": "Only audio files (wav / mp3 / flac …) can be previewed.",
        "player.no_server": "The local playback service did not start: {error}",
        "player.too_big": "File is too large ({mb} MB) for in-plugin preview.",
    },
    "ja": {
        "player.missing": "ファイルが見つかりません：{path}",
        "player.bad_ext": "試聴できるのは音声ファイル（wav / mp3 / flac など）のみです。",
        "player.no_server": "ローカル再生サービスを起動できませんでした：{error}",
        "player.too_big": "ファイルが大きすぎます（{mb} MB）。プラグイン内の試聴には向いていません。",
    },
}

for _player_lang, _player_table in _MSG_PLAYER.items():
    _MSG.setdefault(_player_lang, {}).update(_player_table)

def _t(lang: str, key: str, **kw: Any) -> str:
    table = _MSG.get(lang) or _MSG["zh"]
    text = table.get(key) or _MSG["zh"].get(key) or key
    if not kw:
        return text
    try:
        return text.format(**kw)
    except (KeyError, IndexError, ValueError):
        return text


def _state_label(lang: str, state: Any) -> str:
    key = "state." + str(state or "")
    table = _MSG.get(lang) or _MSG["zh"]
    if key in table:
        return table[key]
    return str(state or "")


def _mode_label(lang: str, has_model: bool, has_instrumental: bool) -> str:
    if has_model and has_instrumental:
        return _t(lang, "mode.rewrite_mix")
    if has_model:
        return _t(lang, "mode.resing")
    return _t(lang, "mode.rewrite_only")


def _device_options(lang: str) -> list[dict[str, str]]:
    return [
        {
            "value": str(item.get("value") or ""),
            "label": _t(lang, "device." + str(item.get("value") or "")),
            "tip": _t(lang, "device." + str(item.get("value") or "") + ".tip"),
        }
        for item in _DEVICE_OPTIONS
    ]


def _probe_error(lang: str, info: dict[str, Any]) -> str:
    code = str(info.get("error_code") or "")
    if code:
        args = info.get("error_args")
        return _t(lang, "probe.err." + code, **(args if isinstance(args, dict) else {}))
    return str(info.get("error") or "")


def _probe_warnings(lang: str, info: dict[str, Any]) -> list[str]:
    if not info.get("ok"):
        return []
    warnings: list[str] = []
    for key, label in (
        ("has_numpy", "numpy"),
        ("has_pyworld", "pyworld"),
        ("has_edge", "edge-tts"),
        ("has_requests", "requests"),
    ):
        if not info.get(key):
            warnings.append(_t(lang, "interp.missing_pkg", name=label))
    return warnings

_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
_DETACHED = (
    subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    if os.name == "nt"
    else 0
)

# 只查“包在不在 / 版本多少”，不真正 import numpy / pyworld：冷启动太慢，
# 会超过宿主单次动作 30 秒的上限。
_PROBE_CODE = (
    "import json, sys, importlib.util, importlib.metadata\n"
    "def version(name):\n"
    "    try:\n"
    "        return importlib.metadata.version(name)\n"
    "    except Exception:\n"
    "        return ''\n"
    "def found(name):\n"
    "    try:\n"
    "        return importlib.util.find_spec(name) is not None\n"
    "    except Exception:\n"
    "        return False\n"
    "info = {\n"
    "    'python': sys.version.split()[0],\n"
    "    'executable': sys.executable,\n"
    "    'numpy': version('numpy'),\n"
    "    'pyworld': version('pyworld'),\n"
    "    'edge_tts': version('edge-tts'),\n"
    "    'requests': version('requests'),\n"
    "    'has_numpy': found('numpy'),\n"
    "    'has_pyworld': found('pyworld'),\n"
    "    'has_edge': found('edge_tts'),\n"
    "    'has_requests': found('requests'),\n"
    "}\n"
    "print(json.dumps(info, ensure_ascii=False))\n"
)


# --------------------------------------------------------------------- 工具


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _as_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    text = str(value).strip().lower()
    if text in ("", "none", "null"):
        return default
    if text in ("1", "true", "yes", "on", "y"):
        return True
    if text in ("0", "false", "no", "off", "n"):
        return False
    return default


def _as_path(raw: Any) -> Path | None:
    text = str(raw or "").strip().strip('"').strip("'")
    if not text:
        return None
    return Path(text).expanduser()


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, path)


def _jobs_root(ctx: PluginContext) -> Path:
    root = ctx.data_dir / "jobs"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _job_dir(ctx: PluginContext, job_id: str) -> Path:
    return _jobs_root(ctx) / job_id


def _latest_job(ctx: PluginContext) -> str:
    folders = sorted(
        (item for item in _jobs_root(ctx).iterdir() if item.is_dir() and _JOB_ID.match(item.name)),
        key=lambda item: item.name,
    )
    return folders[-1].name if folders else ""


def _tail(path: Path, limit: int = 1200) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    text = text.strip()
    return text[-limit:] if len(text) > limit else text


def _taskkill_path() -> str:
    root = os.environ.get("SystemRoot") or r"C:\Windows"
    candidate = Path(root) / "System32" / "taskkill.exe"
    return str(candidate) if candidate.is_file() else "taskkill"


def _resolve_job_id(raw: Any, ctx: PluginContext, lang: str = "zh") -> tuple[str, str]:
    text = str(raw or "").strip()
    if not text:
        return _latest_job(ctx), ""
    if not _JOB_ID.match(text):
        return "", _t(lang, "job.bad_id", value=text)
    return text, ""


def _status_path(ctx: PluginContext, job_id: str) -> Path:
    return _job_dir(ctx, job_id) / "status.json"


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True

    import ctypes

    still_active = 259
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x1000, False, int(pid))
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == still_active
    finally:
        kernel32.CloseHandle(handle)


def _merge_status(path: Path, **fields: Any) -> None:
    data = _read_json(path)
    data.update(fields)
    data["updated_at"] = _now()
    _write_json(path, data)


def _seconds_since(text: Any) -> float:
    try:
        return (datetime.now() - datetime.strptime(str(text), "%Y-%m-%d %H:%M:%S")).total_seconds()
    except (TypeError, ValueError):
        return 9999.0


# ----------------------------------------------------------------- 解释器探测


def _runtime_pythons(root: Path) -> list[Path]:
    """v1.0 的合并运行时：runtime.json 里的 python 映射 + runtimes/<stack>。"""
    paths: list[Path] = []

    def add(value: Any) -> None:
        if not value:
            return
        candidate = Path(str(value))
        if not candidate.is_absolute():
            candidate = root / candidate
        if candidate not in paths:
            paths.append(candidate)

    try:
        payload = json.loads((root / "runtime.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        payload = {}
    python_map = payload.get("python") if isinstance(payload, dict) else None
    if isinstance(python_map, dict):
        for value in python_map.values():
            add(value)
    for pattern in ("runtimes/*/Scripts/python.exe", "runtimes/*/bin/python", "runtimes/*/python.exe"):
        for candidate in sorted(root.glob(pattern)):
            add(candidate)
    return paths


def _app_roots(ctx: PluginContext) -> list[Path]:
    roots: list[Path] = []
    env_root = os.environ.get("XB_SVCB_HOME", "").strip()
    if env_root:
        roots.append(Path(env_root))

    starts = [Path(sys.executable).resolve(), Path(ctx.plugin_dir).resolve()]
    for start in starts:
        for parent in start.parents:
            if (
                (parent / "XB-SVCB.exe").is_file()
                or (parent / ".venv-svc").is_dir()
                or (parent / "runtime.json").is_file()
                or (parent / "runtimes").is_dir()
            ):
                roots.append(parent)
                break

    unique: list[Path] = []
    for root in roots:
        if root not in unique:
            unique.append(root)
    return unique


def _has_module(python: Path, module: str) -> bool:
    site = python.parent.parent / "Lib" / "site-packages"
    return (site / module).is_dir()


def _candidates(ctx: PluginContext, values: dict[str, Any]) -> list[tuple[Path, bool]]:
    ordered: list[tuple[Path, bool]] = []
    seen: list[str] = []

    def add(value: Any, strict: bool) -> None:
        if not value:
            return
        candidate = Path(str(value)).expanduser()
        key = os.path.normcase(os.path.abspath(str(candidate)))
        if key in seen:
            return
        seen.append(key)
        ordered.append((candidate, strict))

    explicit = str(values.get("interpreter") or "").strip()
    if explicit:
        add(explicit, False)
    stored = str(ctx.config.get("interpreter") or "").strip()
    if stored:
        add(stored, False)
    # v1.0 起每个插件有独立 venv：装了 pyworld + edge-tts 就直接用它。
    plugin_python = getattr(ctx, "python_executable", None)
    if plugin_python:
        candidate = Path(str(plugin_python))
        if (
            candidate.is_file()
            and _has_module(candidate, "pyworld")
            and _has_module(candidate, "edge_tts")
        ):
            add(candidate, True)

    for root in _app_roots(ctx):
        for candidate in _runtime_pythons(root):
            if (
                candidate.is_file()
                and _has_module(candidate, "pyworld")
                and _has_module(candidate, "edge_tts")
            ):
                add(candidate, True)
        for venv in (".venv-svc", ".venv-rvc", ".venv-ddsp", ".venv-vocal", ".venv-seedvc"):
            add(root / venv / "Scripts" / "python.exe", True)
        add(root / "tools" / "python312" / "python.exe", True)

    add(sys.executable, False)
    add(shutil.which("python"), True)
    return ordered


def _probe(python: Path, timeout: float = 25.0) -> dict[str, Any]:
    if not python.is_file():
        return {
            "ok": False,
            "path": str(python),
            "error_code": "no_file",
            "error": _t("zh", "probe.err.no_file"),
        }
    try:
        completed = subprocess.run(
            [str(python), "-I", "-c", _PROBE_CODE],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=_NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "path": str(python),
            "error_code": "timeout",
            "error_args": {"seconds": timeout},
            "error": _t("zh", "probe.err.timeout", seconds=timeout),
        }
    except OSError as exc:
        return {
            "ok": False,
            "path": str(python),
            "error_code": "spawn",
            "error_args": {"error": str(exc)},
            "error": _t("zh", "probe.err.spawn", error=str(exc)),
        }

    if completed.returncode != 0:
        lines = (completed.stderr or "").strip().splitlines()
        if lines:
            detail = lines[-1]
            return {
                "ok": False,
                "path": str(python),
                "error_code": "detail",
                "error_args": {"detail": detail},
                "error": detail,
            }
        return {
            "ok": False,
            "path": str(python),
            "error_code": "exit_code",
            "error_args": {"code": completed.returncode},
            "error": _t("zh", "probe.err.exit_code", code=completed.returncode),
        }
    lines = (completed.stdout or "").strip().splitlines()
    if not lines:
        return {
            "ok": False,
            "path": str(python),
            "error_code": "no_output",
            "error": _t("zh", "probe.err.no_output"),
        }
    try:
        info = json.loads(lines[-1])
    except ValueError:
        return {
            "ok": False,
            "path": str(python),
            "error_code": "bad_json",
            "error": _t("zh", "probe.err.bad_json"),
        }

    missing = [
        name
        for name, key in (
            ("numpy", "has_numpy"),
            ("pyworld", "has_pyworld"),
            ("edge_tts", "has_edge"),
            ("requests", "has_requests"),
        )
        if not info.get(key)
    ]
    if missing:
        packages = " / ".join(missing)
        return {
            "ok": False,
            "path": str(python),
            "error_code": "missing",
            "error_args": {"packages": packages},
            "error": _t("zh", "probe.err.missing", packages=packages),
        }
    info["ok"] = True
    info["path"] = str(python)
    return info


def _pick_interpreter(
    ctx: PluginContext, values: dict[str, Any], lang: str = "zh"
) -> Path:
    failures: list[str] = []
    tried = 0
    for python, strict in _candidates(ctx, values):
        if not python.is_file():
            continue
        if strict and not (_has_module(python, "pyworld") and _has_module(python, "edge_tts")):
            continue
        tried += 1
        info = _probe(python)
        if info.get("ok"):
            ctx.config["interpreter"] = str(python)
            ctx.save_config()
            return python
        failures.append(
            _t(lang, "interp.failure", path=python, error=_probe_error(lang, info))
        )
        if tried >= 3:
            break

    detail = "\n".join(failures) if failures else _t(lang, "interp.no_candidate")
    raise RuntimeError(
        _t(lang, "interp.head") + _t(lang, "interp.hint") + _t(lang, "interp.hint2")
        + "\n" + detail
    )


# ----------------------------------------------------------------- 接口探测


def _api_defaults(ctx: PluginContext) -> tuple[str, str]:
    base = "http://127.0.0.1:8760"
    key = ""
    for root in _app_roots(ctx):
        settings = root / ".xb_svcb" / "settings.json"
        if not settings.is_file():
            continue
        data = _read_json(settings)
        api = data.get("http_api") or {}
        port = api.get("port") or 8760
        key = str(api.get("api_key") or "")
        base = f"http://127.0.0.1:{port}"
        break
    return base, key


def _api_get(base: str, path: str, key: str, timeout: float = 5.0) -> Any:
    request = urllib.request.Request(base.rstrip("/") + path)
    if key:
        request.add_header("X-API-Key", key)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _short_error(exc: Any) -> str:
    text = str(exc).strip() or exc.__class__.__name__
    return text if len(text) <= 120 else text[:120] + "…"


def _api_health(base: str, key: str, timeout: float = 3.0) -> str:
    try:
        _api_get(base, "/health", key, timeout=timeout)
        return ""
    except Exception as exc:  # noqa: BLE001 - 连不上是常态，返回原因即可
        return _short_error(exc)


def _model_type(item: dict[str, Any]) -> str:
    for key in ("type", "kind", "engine", "framework", "provider"):
        value = item.get(key)
        if value:
            return str(value).lower()
    return ""


def _is_seed_model(item: dict[str, Any]) -> bool:
    text = " ".join(
        (_model_type(item), str(item.get("name") or ""), str(item.get("id") or ""))
    ).lower()
    return "seed" in text


def _is_convertible(item: dict[str, Any]) -> bool:
    """能不能直接拿“源音频 + 模型”跑翻唱：SeedVC 需要参考音频，排除。"""
    if _is_seed_model(item):
        return False
    kind = _model_type(item)
    if not kind:
        return True
    return any(token in kind for token in ("svc", "rvc", "so-vits", "sovits", "vits"))


def _model_name(item: dict[str, Any]) -> str:
    return str(item.get("name") or item.get("id") or "")


def _model_row(item: dict[str, Any]) -> str:
    return f"{item.get('id')}  {_model_name(item)}"


def _list_models(base: str, key: str) -> tuple[list[dict[str, Any]], str]:
    data = _api_get(base, "/api/v1/models", key, timeout=8.0)
    items = [item for item in (data.get("items") or []) if isinstance(item, dict)]
    return items, str(data.get("default_id") or "")


def _resolve_model(
    items: list[dict[str, Any]], default_id: str, spec: str, lang: str = "zh"
) -> tuple[str, str]:
    """把用户填的值解析成 (模型 ID, 模型名)。

    空 / auto / 默认 -> 自动挑：优先 default_id，其次第一个 SVC/RVC 模型；
    none / off / 不重唱 -> 不重唱，只出改词人声；
    数字 -> 模型列表里的序号（1 开始）；
    其它 -> 当成模型 ID。
    """
    text = spec.strip()
    lowered = text.lower()
    if lowered in ("none", "off", "0", "不重唱", "不用", "不改"):
        return "", ""

    def convertible(item: dict[str, Any]) -> bool:
        return _is_convertible(item)

    if lowered in ("", "auto", "default", "自动", "默认"):
        if not items:
            raise ValueError(_t(lang, "model.empty"))
        for item in items:
            if str(item.get("id")) == default_id and convertible(item):
                return str(item.get("id")), _model_name(item)
        for item in items:
            if convertible(item):
                return str(item.get("id")), _model_name(item)
        raise ValueError(_t(lang, "model.no_convertible"))

    if not items:
        # 接口连不上时，允许直接写模型 ID，交给后台任务去报错。
        return text, ""

    if text.isdigit():
        index = int(text)
        if not 1 <= index <= len(items):
            raise ValueError(_t(lang, "model.index_range", index=index, count=len(items)))
        item = items[index - 1]
        if not convertible(item):
            raise ValueError(_t(lang, "model.seed_at_index", index=index))
        return str(item.get("id")), _model_name(item)

    for item in items:
        if str(item.get("id")) == text:
            if not convertible(item):
                raise ValueError(_t(lang, "model.seed_by_id"))
            return str(item.get("id")), _model_name(item)

    listing = "\n".join(f"{index}. {_model_row(item)}" for index, item in enumerate(items, 1))
    raise ValueError(_t(lang, "model.not_in_list", value=text, listing=listing))


def _auto_models(ctx: PluginContext, values: dict[str, Any]) -> tuple[list[dict[str, Any]] | None, str, str]:
    """返回 (模型列表, default_id, 失败原因)；列表为 None 表示接口没连上。"""
    base, key = _api_defaults(ctx)
    base = str(values.get("api_base") or "").strip() or base
    key = str(values.get("api_key") or "").strip() or key
    try:
        items, default_id = _list_models(base, key)
        return items, default_id, ""
    except Exception as exc:  # noqa: BLE001 - 连不上是常见情况，交给调用方决定
        return None, "", f"{base}：{exc}"


# --------------------------------------------------------------------- 动作


@plugin.on_enable
def on_enable(ctx: PluginContext) -> None:
    ctx.config.setdefault("interpreter", "")
    ctx.config.setdefault("last_job", "")
    ctx.config.setdefault("voice", "zh-CN-XiaoxiaoNeural")
    ctx.save_config()


def _works_files(ctx: PluginContext) -> list[Path]:
    files: list[Path] = []
    for root in _app_roots(ctx):
        candidate = root / ".xb_svcb" / "works.json"
        if candidate.is_file():
            files.append(candidate)
    return files


def _load_works(ctx: PluginContext) -> list[dict[str, Any]]:
    works: list[dict[str, Any]] = []
    for path in _works_files(ctx):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, list):
            works.extend(item for item in data if isinstance(item, dict))
    works.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
    return works


def _work_paths(work: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    for key in (
        "vocals_path",
        "converted_path",
        "raw_converted_path",
        "output_path",
        "reference_vocals_path",
        "instrumental_path",
    ):
        value = work.get(key)
        if value:
            paths.append(str(value))
    for value in work.get("ai_vocal_paths") or []:
        if value:
            paths.append(str(value))
    return paths


def _match_work(vocal: Path, works: list[dict[str, Any]]) -> dict[str, Any]:
    """按人声路径找对应的翻唱作品：先比文件，再比所在目录。"""
    target = os.path.normcase(os.path.abspath(str(vocal)))
    target_dir = os.path.dirname(target)
    for work in works:
        for path in _work_paths(work):
            if os.path.normcase(os.path.abspath(path)) == target:
                return work
    for work in works:
        for path in _work_paths(work):
            if os.path.dirname(os.path.normcase(os.path.abspath(path))) == target_dir:
                return work
    return {}


def _write_models_to_manifest(ctx: PluginContext, items: list[dict[str, Any]]) -> str:
    """把模型列表写回插件清单的下拉选项，重开插件页就能直接选。"""
    if not items:
        return ""
    path = ctx.plugin_dir / "xb-svcb-plugin.json"
    data = _read_json(path)
    if not data:
        return ""

    options: list[dict[str, str]] = [
        {"label": "自动（优先作品的模型）", "value": "auto"},
        {"label": "不重唱（只出改词人声）", "value": "none"},
    ]
    for item in items:
        model_id = str(item.get("id") or "").strip()
        if not model_id:
            continue
        label = f"{_model_name(item)}（{model_id}）"
        if _is_seed_model(item):
            label += " · SeedVC 不支持"
        options.append({"label": label, "value": model_id})

    changed = False
    for page in data.get("pages") or []:
        if not isinstance(page, dict):
            continue
        for field in page.get("fields") or []:
            if isinstance(field, dict) and field.get("id") == "model_choice":
                field["type"] = "select"
                field["options"] = options
                field["default"] = str(field.get("default") or "auto")
                changed = True
    if not changed:
        return ""

    temporary = path.with_suffix(path.suffix + ".tmp")
    try:
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, path)
    except OSError as exc:
        try:
            temporary.unlink()
        except OSError:
            pass
        return f"（写入下拉选项失败：{exc}）"
    return "（已同步到“翻唱模型”下拉框，关掉再打开本插件页就能直接选）"


def _format_models(items: list[dict[str, Any]], default_id: str, limit: int | None = None) -> list[str]:
    rows: list[str] = []
    for index, item in enumerate(items[: limit or len(items)], 1):
        flags: list[str] = []
        if str(item.get("id")) == default_id:
            flags.append("默认")
        if _is_seed_model(item):
            flags.append("SeedVC·不支持")
        suffix = f"（{'，'.join(flags)}）" if flags else ""
        rows.append(f"{index}. {_model_row(item)}{suffix}")
    return rows


@plugin.action("probe_env")
def probe_env(ctx: PluginContext, values: dict[str, Any]) -> str:
    lines: list[str] = []
    try:
        python = _pick_interpreter(ctx, values)
        info = _probe(python)
        lines.append(f"✅ 解释器：{python}")
        lines.append(
            f"    Python {info.get('python')} / numpy {info.get('numpy')} / "
            f"pyworld {info.get('pyworld')} / edge-tts {info.get('edge_tts')}"
        )
    except RuntimeError as exc:
        return str(exc)

    base, key = _api_defaults(ctx)
    base = str(values.get("api_base") or "").strip() or base
    key = str(values.get("api_key") or "").strip() or key
    try:
        _api_get(base, "/health", key, timeout=3.0)
        items, default_id = _list_models(base, key)
        lines.append(f"✅ XB-SVCB 接口：{base}（{len(items)} 个模型）")
        if default_id:
            lines.append(f"    默认模型：{default_id}")
        lines.extend(f"    {row}" for row in _format_models(items, default_id, limit=8))
        try:
            model_id, model_name = _resolve_model(items, default_id, "")
            lines.append(f"    自动选择：{model_id}  {model_name}")
        except ValueError as exc:
            lines.append(f"    ⚠ 自动选择失败：{exc}")
        note = _write_models_to_manifest(ctx, items)
        if note:
            lines.append("    " + note)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        lines.append(f"⚠ XB-SVCB 接口连不上（{base}）：{exc}")
        lines.append(
            "    自动重唱要先开 API 服务：资料库 → API 接入 → 启动服务（默认 127.0.0.1:8760）；"
            "只生成改词人声不需要。"
        )

    works = _load_works(ctx)
    vocal = _as_path(values.get("vocal"))
    if vocal is not None:
        work = _match_work(vocal, works)
        if work:
            lines.append(
                f"✅ 人声匹配作品：{work.get('title') or work.get('id')} → "
                f"模型 {work.get('model')}（{work.get('model_id')}）"
            )
        else:
            lines.append("… 人声没匹配到作品，模型留空时会用默认模型。")
    return "\n".join(lines)


@plugin.action("list_models")
def list_models(ctx: PluginContext, values: dict[str, Any]) -> str:
    base, key = _api_defaults(ctx)
    base = str(values.get("api_base") or "").strip() or base
    key = str(values.get("api_key") or "").strip() or key

    items: list[dict[str, Any]] = []
    default_id = ""
    api_error = ""
    try:
        items, default_id = _list_models(base, key)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        api_error = _short_error(exc)

    parts: list[str] = []
    if items:
        entries = []
        for index, item in enumerate(items[:20], 1):
            flags = []
            if str(item.get("id")) == default_id:
                flags.append("默认")
            if _is_seed_model(item):
                flags.append("SeedVC不支持")
            suffix = f"（{'，'.join(flags)}）" if flags else ""
            entries.append(f"{index}) {_model_row(item)}{suffix}")
        parts.append(f"模型 {len(items)} 个（填序号或 ID）：" + "；".join(entries))
    else:
        parts.append(
            "取不到模型列表（"
            + (api_error or "接口未开启")
            + "）。要用模型重唱，得先启动 XB-SVCB 的 API 服务：资料库 → API 接入 → 启动服务"
            "（默认 127.0.0.1:8760），再点本按钮；也可以填 none 只生成改词人声。"
        )

    works = _load_works(ctx)
    if works:
        model_ids = [str(item.get("id")) for item in items]
        entries = []
        for index, work in enumerate(works[:5], 1):
            created = str(work.get("created_at") or "")[:16]
            title = str(work.get("title") or work.get("id") or "")[:16]
            model_id = str(work.get("model_id") or "")
            model_name = str(work.get("model") or "")
            mark = ""
            if items and model_id:
                mark = (
                    f"（序号 {model_ids.index(model_id) + 1}）"
                    if model_id in model_ids
                    else "（模型已不在列表里）"
                )
            entries.append(f"{index}) {created} {title} → {model_name}（{model_id}）{mark}")
        parts.append("最近作品：" + "；".join(entries))

    vocal = _as_path(values.get("vocal"))
    if vocal is not None:
        work = _match_work(vocal, works)
        if work:
            parts.append(
                f"这条人声匹配到作品「{work.get('title') or work.get('id')}」，"
                f"留空会自动用 {work.get('model')}（{work.get('model_id')}）。"
            )
        else:
            parts.append("这条人声没匹配到作品，留空会用软件默认模型。")

    parts.append("留空=自动（优先作品的模型）；none=不重唱。")
    if items:
        note = _write_models_to_manifest(ctx, items)
        if note:
            parts.append(note)
    return "\n".join(parts)


@plugin.action("start_files")
def start_files(ctx: PluginContext, values: dict[str, Any]) -> str:
    vocal = _as_path(values.get("vocal"))
    if vocal is None:
        raise ValueError("请先填写翻唱后的人声文件，例如 ...\\vocals.wav。")
    if not vocal.is_file():
        raise ValueError(f"人声文件不存在：{vocal}")
    if vocal.suffix.lower() not in AUDIO_EXTS:
        raise ValueError(f"不支持的音频格式：{vocal.suffix}")

    lrc = _as_path(values.get("lrc"))
    if lrc is None or not lrc.is_file():
        raise ValueError("请填写带时间轴的原歌词 LRC 文件。")
    lyrics = _as_path(values.get("new_lyrics"))
    if lyrics is None or not lyrics.is_file():
        raise ValueError("请填写新歌词 TXT 文件（一行一句）。")

    pitch_raw = str(values.get("pitch") or "0").strip()
    try:
        pitch = int(float(pitch_raw))
    except ValueError as exc:
        raise ValueError(f"变调必须是整数半音，例如 0 / -2 / 3：{pitch_raw}") from exc
    if not -24 <= pitch <= 24:
        raise ValueError("变调范围是 -24 到 24 个半音。")

    device = str(values.get("device") or "auto").strip().lower()
    if device == "cuda":
        device = "nvidia"
    if device not in ("auto", "cpu", "nvidia", "amd"):
        raise ValueError(f"不支持的计算设备：{device}")

    works = _load_works(ctx)
    work = _match_work(vocal, works)
    work_title = str(work.get("title") or work.get("id") or "")

    instrumental = _as_path(values.get("instrumental"))
    instrumental_source = "手动指定" if instrumental else ""
    if instrumental is None and work.get("instrumental_path"):
        candidate = Path(str(work["instrumental_path"]))
        if candidate.is_file():
            instrumental = candidate
            instrumental_source = f"自动用作品「{work_title}」的伴奏"
    if instrumental is not None and not instrumental.is_file():
        raise ValueError(f"伴奏文件不存在：{instrumental}")

    output_dir = _as_path(values.get("output_dir")) or vocal.parent
    output_dir.mkdir(parents=True, exist_ok=True)

    manual = str(values.get("model_id") or "").strip()
    choice = str(values.get("model_choice") or "auto").strip()
    if manual:
        spec = manual
    elif choice and choice.lower() not in ("auto", "", "自动", "默认"):
        spec = choice
    else:
        spec = ""
    auto_spec = spec.lower() in ("", "auto", "default", "自动", "默认")
    work_model_id = str(work.get("model_id") or "").strip()
    work_model_name = str(work.get("model") or "").strip()
    work_convertible = bool(work_model_id) and not _is_seed_model(
        {"name": work_model_name, "type": str(work.get("framework") or "")}
    )

    if spec.lower() in ("none", "off", "0", "不重唱", "不用", "不改"):
        model_id, model_name = "", ""
        model_source = "手动选择：不重唱"
    elif auto_spec and work_model_id and work_convertible:
        model_id, model_name = work_model_id, work_model_name
        model_source = f"自动：作品「{work_title}」用过的模型"
    else:
        items, default_id, error = _auto_models(ctx, values)
        if items is None:
            if auto_spec:
                raise RuntimeError(
                    "这条人声没有匹配到 XB-SVCB 的翻唱作品，自动选模型需要软件正在运行并开启 API 接入（"
                    + error
                    + "）。先打开软件，或在“翻唱模型”里填序号/模型 ID，或填 none 只生成改词人声。"
                )
            model_id, model_name = spec, ""
            model_source = "手动指定（接口没连上，交给后台任务校验）"
        else:
            model_id, model_name = _resolve_model(items, default_id, spec)
            model_source = "自动：软件默认模型" if auto_spec else "手动指定"

    if model_id:
        health_base, health_key = _api_defaults(ctx)
        health_base = str(values.get("api_base") or "").strip() or health_base
        health_key = str(values.get("api_key") or "").strip() or health_key
        problem = _api_health(health_base, health_key)
        if problem:
            raise RuntimeError(
                "要用模型重唱，需要先启动 XB-SVCB 的 API 服务：资料库 → API 接入 → 启动服务"
                "（默认 127.0.0.1:8760）。当前连不上："
                + problem
                + "。不想重唱就把“翻唱模型”填 none，只生成改词人声。"
            )

    current = str(ctx.config.get("last_job") or "")
    if current:
        data = _read_json(_status_path(ctx, current))
        if data.get("state") in ("queued", "running") and _pid_alive(int(data.get("pid") or 0)):
            raise ValueError(f"任务 {current} 仍在运行，请等它结束或先取消。")

    python = _pick_interpreter(ctx, values)
    script = ctx.plugin_dir / "resing.py"
    if not script.is_file():
        raise RuntimeError("插件包缺少 resing.py，请重新安装插件。")

    job_id = time.strftime("%Y%m%d-%H%M%S")
    while _job_dir(ctx, job_id).exists():
        time.sleep(0.2)
        job_id = time.strftime("%Y%m%d-%H%M%S")

    job_folder = _job_dir(ctx, job_id)
    job_folder.mkdir(parents=True, exist_ok=True)
    status_path = job_folder / "status.json"
    job_path = job_folder / "job.json"

    api_base, api_key = _api_defaults(ctx)
    api_base = str(values.get("api_base") or "").strip() or api_base
    api_key = str(values.get("api_key") or "").strip() or api_key

    job = {
        "job_id": job_id,
        "created_at": _now(),
        "vocal": str(vocal),
        "lrc": str(lrc),
        "new_lyrics": str(lyrics),
        "instrumental": str(instrumental or ""),
        "instrumental_source": instrumental_source,
        "model_id": model_id,
        "model_name": model_name,
        "model_source": model_source,
        "work_id": str(work.get("id") or ""),
        "work_title": work_title,
        "voice": str(values.get("voice") or "zh-CN-XiaoxiaoNeural").strip(),
        "pitch": pitch,
        "device": device,
        "output_dir": str(output_dir),
        "api_base": api_base,
        "api_key": api_key,
        "status_path": str(status_path),
    }
    _write_json(job_path, job)
    _write_json(
        status_path,
        {
            "job_id": job_id,
            "state": "queued",
            "stage": "已排队",
            "percent": 0,
            "message": "",
            "vocal": str(vocal),
            "model_id": model_id,
            "model_name": model_name,
            "model_source": model_source,
            "updated_at": _now(),
        },
    )

    environment = os.environ.copy()
    environment["PYTHONUTF8"] = "1"
    environment["PYTHONIOENCODING"] = "utf-8"

    log_path = job_folder / "resing.log"
    try:
        with open(log_path, "ab") as log_file:
            process = subprocess.Popen(
                [str(python), "-X", "utf8", str(script), "--job", str(job_path)],
                cwd=str(job_folder),
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                env=environment,
                creationflags=_DETACHED,
                close_fds=True,
            )
    except OSError as exc:
        raise RuntimeError(f"无法启动处理进程：{exc}") from exc

    _merge_status(
        status_path,
        job_id=job_id,
        state="running",
        stage="后台进程已启动",
        percent=1,
        pid=process.pid,
    )
    ctx.config["last_job"] = job_id
    ctx.save_config()

    mode = (
        f"重唱（{model_name or model_id}）" if model_id else "只生成改词人声"
    )
    device_label = {
        "auto": "自动",
        "cpu": "CPU",
        "nvidia": "NVIDIA GPU",
        "amd": "AMD GPU（交给软件自动选）",
    }[device]
    work_line = f"匹配作品：{work_title}（{work.get('id')}）\n" if work else ""
    instrumental_label = "无"
    if instrumental is not None:
        instrumental_label = instrumental.name + (
            f"（{instrumental_source}）" if instrumental_source else ""
        )
    return (
        f"已开始改词重唱：{job_id}\n"
        f"人声：{vocal.name}\n"
        f"新歌词：{lyrics.name}\n"
        f"输出目录：{output_dir}\n"
        f"{work_line}"
        f"模式：{mode}\n"
        f"模型来源：{model_source}\n"
        f"伴奏：{instrumental_label}\n"
        f"设备：{device_label}（只影响重唱那步）\n"
        f"变调：{pitch:+d} 半音，TTS 音色：{job['voice']}\n\n"
        "每一行都会单独做 TTS + 旋律搬运，行数多时比较慢；"
        "点“查看进度”看当前处理到第几行。"
    )


@plugin.action("status_text")
def status_text(ctx: PluginContext, values: dict[str, Any]) -> str:
    job_id, error = _resolve_job_id(values.get("job_id"), ctx)
    if not job_id:
        if error:
            return error
        return "还没有改词任务。填好三个路径后点“开始”。"

    folder = _job_dir(ctx, job_id)
    if not folder.is_dir():
        return f"找不到任务 {job_id}。"

    data = _read_json(_status_path(ctx, job_id))
    if not data:
        return f"任务 {job_id} 还没有写入状态。"

    state = str(data.get("state") or "unknown")
    lines = [
        f"任务 {job_id}",
        f"状态：{_STATE_LABELS.get(state, state)}  {data.get('percent', 0)}%",
        f"阶段：{data.get('stage', '')}",
    ]
    if data.get("line"):
        lines.append(f"进度：第 {data.get('line')}/{data.get('total')} 行")
    if data.get("model_id"):
        model_label = str(data.get("model_name") or "")
        model_id_text = str(data.get("model_id"))
        lines.append(
            f"模型：{model_label}（{model_id_text}）" if model_label else f"模型：{model_id_text}"
        )
        if data.get("model_source"):
            lines.append(f"模型来源：{data.get('model_source')}")

    if state in ("queued", "running") and not _pid_alive(int(data.get("pid") or 0)):
        age = _seconds_since(data.get("updated_at"))
        if age > 20:
            lines.append("⚠ 后台进程已不在运行，任务可能被系统或宿主终止；可以重新点“开始”。")
        else:
            lines.append("… 进程正在启动（加载 numpy / pyworld 需要几秒）")

    message = str(data.get("message") or "").strip()
    if message:
        lines.append(message)

    outputs = data.get("outputs") or []
    if outputs:
        lines.extend(["", "输出文件："])
        for item in outputs:
            lines.append(f"  {item}")

    log = _tail(folder / "resing.log", 900)
    if log and state != "done":
        lines.extend(["", "日志（末尾）：", log])
    return "\n".join(lines)


@plugin.action("cancel_text")
def cancel_text(ctx: PluginContext, values: dict[str, Any]) -> str:
    job_id, error = _resolve_job_id(values.get("job_id"), ctx)
    if not job_id:
        if error:
            return error
        return "没有可取消的任务。"

    data = _read_json(_status_path(ctx, job_id))
    if not data:
        return f"找不到任务 {job_id}。"

    state = str(data.get("state") or "")
    if state in ("done", "error", "cancelled"):
        return f"任务 {job_id} 已经结束（{_STATE_LABELS.get(state, state)}）。"

    pid = int(data.get("pid") or 0)
    if not pid or not _pid_alive(pid):
        _merge_status(
            _status_path(ctx, job_id),
            state="cancelled",
            stage="已取消",
            message="进程已自行退出，标记为已取消。",
            finished_at=_now(),
        )
        return f"任务 {job_id} 的进程已不在运行，已标记为已取消。"

    try:
        completed = subprocess.run(
            [_taskkill_path(), "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            creationflags=_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"结束进程失败：{exc}") from exc

    if _pid_alive(pid):
        detail = (completed.stderr or completed.stdout or "").strip()
        raise RuntimeError(f"结束进程失败（PID {pid} 仍在运行）{('：' + detail) if detail else ''}")

    _merge_status(
        _status_path(ctx, job_id),
        state="cancelled",
        stage="已取消",
        message="用户手动取消；中间文件可以删掉重跑。",
        finished_at=_now(),
    )
    return f"已结束任务 {job_id}（PID {pid}），状态标记为已取消。"


# ================================================ 混合插件（自定义页面用）动作
#
# 自定义页面通过 runAction 调这里的动作，返回的都是结构化 dict；页面不再显示
# 长文本。错误统一 raise ValueError / RuntimeError，宿主会把 message 抛给页面。

_VOICES: list[tuple[str, str]] = [
    ("zh-CN-XiaoxiaoNeural", "晓晓 · 女声（普通话）"),
    ("zh-CN-YunxiNeural", "云希 · 男声（普通话）"),
    ("zh-CN-YunjianNeural", "云健 · 男声（普通话）"),
    ("zh-CN-XiaoyiNeural", "晓伊 · 女声（普通话）"),
    ("zh-CN-YunyangNeural", "云扬 · 男声（新闻）"),
    ("zh-CN-liaoning-XiaobeiNeural", "晓北 · 女声（东北）"),
    ("zh-CN-shaanxi-XiaoniNeural", "晓妮 · 女声（陕西）"),
    ("zh-TW-HsiaoChenNeural", "曉臻 · 女声（台湾）"),
    ("zh-TW-YunJheNeural", "雲哲 · 男声（台湾）"),
    ("zh-HK-HiuMaanNeural", "曉曼 · 女声（粤语）"),
    ("zh-HK-WanLungNeural", "雲龍 · 男声（粤语）"),
    ("en-US-AriaNeural", "Aria · 女声（英语）"),
    ("ja-JP-NanamiNeural", "七海 · 女声（日语）"),
]

_DEVICE_OPTIONS: list[dict[str, str]] = [
    {"value": "auto", "label": "自动（有显卡就用）", "tip": "按软件设置自动选"},
    {"value": "cpu", "label": "CPU", "tip": "只用处理器，最稳"},
    {"value": "nvidia", "label": "NVIDIA 显卡（CUDA）", "tip": "需要 CUDA 版 PyTorch"},
    {"value": "amd", "label": "AMD 显卡（ROCm）", "tip": "需要 ROCm 版 PyTorch"},
]

_LRC_TIME = re.compile(r"\[(\d{1,3}):(\d{1,2}(?:\.\d{1,3})?)\]")

_PROBE_TTL = 600.0


def _ms_value(raw: Any, default: int = 0) -> int:
    """把毫秒数 / 秒数 / mm:ss.SSS 文本统一成非负毫秒。"""
    if isinstance(raw, bool):
        return default
    if isinstance(raw, (int, float)):
        return max(0, int(round(float(raw))))
    text = str(raw or "").strip().replace("，", "").replace("ms", "").strip()
    if not text:
        return default
    if re.fullmatch(r"\d+", text):
        return max(0, int(text))
    if re.fullmatch(r"\d+\.\d+", text):
        return max(0, int(round(float(text))))
    match = re.fullmatch(r"(?:(\d+):)?(\d{1,3})(?:\.(\d{1,3}))?", text)
    if match:
        minutes = int(match.group(1) or 0)
        seconds = int(match.group(2))
        fraction = (match.group(3) or "0").ljust(3, "0")[:3]
        return max(0, (minutes * 60 + seconds) * 1000 + int(fraction))
    return default


def _parse_lrc_text(text: str) -> list[dict[str, Any]]:
    entries: list[tuple[int, str]] = []
    for raw in text.splitlines():
        stamps = _LRC_TIME.findall(raw)
        if not stamps:
            continue
        body = _LRC_TIME.sub("", raw).strip()
        if not body:
            continue
        for minutes, seconds in stamps:
            start = int(minutes) * 60000 + int(round(float(seconds) * 1000))
            entries.append((start, body))
    entries.sort(key=lambda item: item[0])
    rows: list[dict[str, Any]] = []
    for index, (start, body) in enumerate(entries):
        end = entries[index + 1][0] if index + 1 < len(entries) else start + 4000
        rows.append({"start_ms": start, "end_ms": max(end, start + 600), "text": body})
    return rows


def _rows_payload(raw: Any) -> list[dict[str, Any]]:
    """页面传来的时间轴行：只保留有意义（有词或保留原唱）的行。"""
    rows: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return rows
    for item in raw:
        if not isinstance(item, dict):
            continue
        start = _ms_value(item.get("start_ms"))
        end = _ms_value(item.get("end_ms"), start + 1000)
        if end <= start:
            end = start + 600
        text = str(item.get("text") or "").strip()
        # 页面没显式给 keep 时，空新词就当成“保留原唱”。
        keep = _as_bool(item.get("keep"), not text)
        if not text and not keep:
            continue
        rows.append({"start_ms": start, "end_ms": end, "text": text, "keep": keep})
    rows.sort(key=lambda row: row["start_ms"])
    return rows


def _model_payload(item: dict[str, Any], default_id: str) -> dict[str, Any]:
    return {
        "id": str(item.get("id") or ""),
        "name": _model_name(item),
        "type": str(item.get("type") or item.get("engine") or ""),
        "framework": str(item.get("framework") or ""),
        "seed": _is_seed_model(item),
        "default": str(item.get("id") or "") == default_id,
    }


def _work_payload(work: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(work.get("id") or ""),
        "title": str(work.get("title") or work.get("name") or ""),
        "model": str(work.get("model") or ""),
        "model_id": str(work.get("model_id") or ""),
        "vocal_path": str(work.get("vocals_path") or work.get("vocal_path") or ""),
        "instrumental_path": str(work.get("instrumental_path") or ""),
        "created_at": str(work.get("created_at") or ""),
    }


def _api_payload(ctx: PluginContext, values: dict[str, Any]) -> dict[str, Any]:
    base, key = _api_defaults(ctx)
    base = str(values.get("api_base") or "").strip() or base
    key = str(values.get("api_key") or "").strip() or key
    payload: dict[str, Any] = {
        "base": base,
        "online": False,
        "error": "",
        "default_id": "",
        "count": 0,
        "models": [],
    }
    try:
        items, default_id = _list_models(base, key)
    except Exception as exc:  # noqa: BLE001 - 接口没开是常态
        payload["error"] = _short_error(exc)
        return payload
    payload.update(
        online=True,
        default_id=default_id,
        count=len(items),
        models=[_model_payload(item, default_id) for item in items],
    )
    return payload


def _interpreter_payload(
    ctx: PluginContext, values: dict[str, Any], lang: str = "zh"
) -> dict[str, Any]:
    cache = ctx.config.get("probe_cache") if isinstance(ctx.config.get("probe_cache"), dict) else {}
    cached_path = str(cache.get("path") or "")
    cached_at = float(cache.get("at") or 0)
    info: dict[str, Any] | None = None
    if cached_path and time.time() - cached_at < _PROBE_TTL and Path(cached_path).is_file():
        info = dict(cache.get("info") or {})
        info.setdefault("path", cached_path)
        info["cached"] = True
    if info is None:
        try:
            python = _pick_interpreter(ctx, values, lang)
        except RuntimeError as exc:
            message = str(exc)
            return {
                "ok": False,
                "path": "",
                "error": message,
                "warnings": [message],
                "cached": False,
            }
        info = dict(_probe(python))
        info["path"] = str(python)
        info["cached"] = False
        ctx.config["probe_cache"] = {"path": str(python), "at": time.time(), "info": info}
        ctx.save_config()
    # 缓存里存的是语言无关的 error_code / error_args，取出来时再按当前语言渲染。
    if info.get("ok"):
        info.pop("error", None)
    else:
        info["error"] = _probe_error(lang, info)
    info["warnings"] = _probe_warnings(lang, info)
    return info


def _status_payload(
    ctx: PluginContext, raw_job: Any = "", lang: str = "zh"
) -> dict[str, Any]:
    job_id, _error = _resolve_job_id(raw_job, ctx, lang)
    if not job_id:
        return {}
    folder = _job_dir(ctx, job_id)
    data = _read_json(_status_path(ctx, job_id))
    if not data:
        return {}
    state = str(data.get("state") or "unknown")
    pid = int(data.get("pid") or 0)
    alive = _pid_alive(pid) if pid else False
    stale = state in ("queued", "running") and not alive and _seconds_since(data.get("updated_at")) > 20
    running = state in ("queued", "running") and not stale
    job = _read_json(folder / "job.json")
    if job:
        mode = _mode_label(
            lang,
            bool(str(job.get("model_id") or "").strip()),
            bool(str(job.get("instrumental") or "").strip()),
        )
    else:
        mode = str(job.get("mode") or "")
    payload: dict[str, Any] = {
        "job_id": job_id,
        "state": state,
        "state_label": _state_label(lang, state),
        "percent": int(data.get("percent") or 0),
        "stage": str(data.get("stage") or ""),
        "line": int(data.get("line") or 0),
        "total": int(data.get("total") or 0),
        "outputs": [str(item) for item in (data.get("outputs") or [])],
        "message": str(data.get("message") or ""),
        "running": running,
        "started_at": str(data.get("created_at") or ""),
        "updated_at": str(data.get("updated_at") or ""),
        "finished_at": str(data.get("finished_at") or ""),
        "out_dir": str(job.get("output_dir") or ""),
        "log": _tail(folder / "resing.log", 1600),
        "mode": mode,
    }
    if stale:
        payload["message"] = payload["message"] or _t(lang, "status.stale")
    return payload


def _recent_jobs(ctx: PluginContext, lang: str = "zh", limit: int = 6) -> list[dict[str, Any]]:
    root = _jobs_root(ctx)
    if not root.is_dir():
        return []
    rows: list[dict[str, Any]] = []
    folders = sorted((item for item in root.glob("*") if item.is_dir()), key=lambda item: item.name, reverse=True)
    for folder in folders[:limit]:
        data = _read_json(folder / "status.json")
        if not data:
            continue
        state = str(data.get("state") or "")
        rows.append(
            {
                "job_id": folder.name,
                "state": state,
                "state_label": _state_label(lang, state),
                "percent": int(data.get("percent") or 0),
                "stage": str(data.get("stage") or ""),
                "created_at": str(data.get("created_at") or data.get("updated_at") or ""),
            }
        )
    return rows


def _voice_label(value: str, lang: str = "zh") -> str:
    key = "voice." + value
    table = _MSG.get(lang) or _MSG["zh"]
    if key in table:
        return table[key]
    for voice, label in _VOICES:
        if voice == value:
            return label
    return value


def _launch_job(
    ctx: PluginContext,
    python: Path,
    job_id: str,
    job_folder: Path,
    job: dict[str, Any],
    status_path: Path,
    lang: str = "zh",
) -> int:
    script = ctx.plugin_dir / "resing.py"
    if not script.is_file():
        raise RuntimeError(_t(lang, "launch.no_script"))
    _write_json(job_folder / "job.json", job)
    _write_json(
        status_path,
        {
            "job_id": job_id,
            "state": "queued",
            "stage": _t(lang, "launch.stage_queued"),
            "percent": 0,
            "message": "",
            "created_at": _now(),
            "vocal": str(job.get("vocal") or ""),
            "model_id": str(job.get("model_id") or ""),
            "model_name": str(job.get("model_name") or ""),
            "model_source": str(job.get("model_source") or ""),
            "updated_at": _now(),
        },
    )

    environment = os.environ.copy()
    environment["PYTHONUTF8"] = "1"
    environment["PYTHONIOENCODING"] = "utf-8"
    log_path = job_folder / "resing.log"
    try:
        with open(log_path, "ab") as log_file:
            process = subprocess.Popen(
                [str(python), "-X", "utf8", str(script), "--job", str(job_folder / "job.json")],
                cwd=str(job_folder),
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                env=environment,
                creationflags=_DETACHED,
                close_fds=True,
            )
    except OSError as exc:
        raise RuntimeError(_t(lang, "launch.spawn_failed", error=str(exc))) from exc

    _merge_status(
        status_path,
        job_id=job_id,
        state="running",
        stage=_t(lang, "launch.stage_started"),
        percent=1,
        pid=process.pid,
    )
    ctx.config["last_job"] = job_id
    ctx.save_config()
    return process.pid


def _new_job_id(ctx: PluginContext) -> str:
    job_id = time.strftime("%Y%m%d-%H%M%S")
    while _job_dir(ctx, job_id).exists():
        time.sleep(0.2)
        job_id = time.strftime("%Y%m%d-%H%M%S")
    return job_id


def _resolve_requested_model(
    ctx: PluginContext,
    values: dict[str, Any],
    work: dict[str, Any],
    lang: str = "zh",
) -> tuple[str, str, str]:
    """把页面的 model 值解析成 (模型 ID, 模型名, 来源说明)。"""
    spec = str(values.get("model") or "auto").strip()
    lowered = spec.lower()
    if lowered in ("none", "off", "0", "不重唱", "不用"):
        return "", "", _t(lang, "source.none")

    work_model_id = str(work.get("model_id") or "").strip()
    work_model_name = str(work.get("model") or "").strip()
    work_convertible = bool(work_model_id) and _is_convertible(
        {"name": work_model_name, "type": str(work.get("framework") or "")}
    )

    if lowered in ("", "auto", "default", "自动", "默认"):
        if work_convertible:
            return work_model_id, work_model_name, _t(lang, "source.auto_work")
        items, default_id, error = _auto_models(ctx, values)
        if items is None:
            raise RuntimeError(_t(lang, "model.auto_need_api", error=error))
        model_id, model_name = _resolve_model(items, default_id, "", lang)
        return model_id, model_name, _t(lang, "source.auto_default")

    items, default_id, _error = _auto_models(ctx, values)
    if items is None:
        return spec, "", _t(lang, "source.manual_offline")
    model_id, model_name = _resolve_model(items, default_id, spec, lang)
    return model_id, model_name, _t(lang, "source.manual")


def _require_api(
    ctx: PluginContext, values: dict[str, Any], model_id: str, lang: str = "zh"
) -> None:
    if not model_id:
        return
    base, key = _api_defaults(ctx)
    base = str(values.get("api_base") or "").strip() or base
    key = str(values.get("api_key") or "").strip() or key
    problem = _api_health(base, key)
    if problem:
        raise RuntimeError(_t(lang, "api.need_service", error=problem))


@plugin.action("state")
def state(ctx: PluginContext, values: dict[str, Any]) -> dict[str, Any]:
    lang = _lang(values, ctx)
    works = _load_works(ctx)
    last_job = _status_payload(ctx, values.get("job_id"), lang)
    return {
        "api": _api_payload(ctx, values),
        "works": [_work_payload(work) for work in works[:20]],
        "devices": _device_options(lang),
        "voices": [{"value": voice, "label": _voice_label(voice, lang)} for voice, _ in _VOICES],
        "interpreter": _interpreter_payload(ctx, values, lang),
        "last_job": last_job or None,
        "recent_jobs": _recent_jobs(ctx, lang),
        "defaults": {
            "voice": str(ctx.config.get("voice") or "zh-CN-XiaoxiaoNeural"),
            "device": "auto",
            "pitch": 0,
        },
    }


@plugin.action("import_lyrics")
def import_lyrics(ctx: PluginContext, values: dict[str, Any]) -> dict[str, Any]:
    lang = _lang(values, ctx)
    text = str(values.get("lrc_text") or "")
    path = _as_path(values.get("lrc_path"))
    source = ""
    if text.strip():
        rows = _parse_lrc_text(text)
        source = _t(lang, "import.source_pasted")
    elif path is not None:
        if not path.is_file():
            raise ValueError(_t(lang, "import.no_file", path=path))
        try:
            rows = _parse_lrc_text(path.read_text(encoding="utf-8-sig", errors="replace"))
        except OSError as exc:
            raise ValueError(_t(lang, "import.read_failed", error=exc)) from exc
        source = _t(lang, "import.source_file", name=path.name)
    else:
        raise ValueError(_t(lang, "import.need_source"))

    if not rows:
        raise ValueError(_t(lang, "import.no_timeline"))

    warnings: list[str] = []
    lyrics = str(values.get("lyrics_text") or "")
    if lyrics.strip():
        new_lines = [item.strip() for item in lyrics.splitlines() if item.strip()]
        for index, row in enumerate(rows):
            if index < len(new_lines):
                row["text"] = new_lines[index]
            else:
                warnings.append(_t(lang, "import.warn_missing_line", line=index + 1))
        if len(new_lines) > len(rows):
            warnings.append(
                _t(lang, "import.warn_extra_lines", count=len(new_lines) - len(rows))
            )

    total_ms = max(row["end_ms"] for row in rows)
    return {
        "lines": rows,
        "total_ms": total_ms,
        "source": source,
        "warnings": warnings,
    }


@plugin.action("models")
def models(ctx: PluginContext, values: dict[str, Any]) -> dict[str, Any]:
    _lang(values, ctx)
    works = _load_works(ctx)
    return {
        "api": _api_payload(ctx, values),
        "works": [_work_payload(work) for work in works[:20]],
    }


@plugin.action("probe")
def probe(ctx: PluginContext, values: dict[str, Any]) -> dict[str, Any]:
    lang = _lang(values, ctx)
    interpreter = _interpreter_payload(ctx, values, lang)
    api = _api_payload(ctx, values)
    messages: list[str] = []
    if interpreter.get("ok"):
        messages.append(
            _t(
                lang,
                "probe.env",
                python=interpreter.get("python") or "?",
                numpy=interpreter.get("numpy") or "?",
                pyworld=interpreter.get("pyworld") or "?",
                edge_tts=interpreter.get("edge_tts") or "?",
            )
        )
    elif interpreter.get("error"):
        messages.append("⚠ " + str(interpreter.get("error")).splitlines()[0])
    if api.get("online"):
        messages.append(_t(lang, "probe.api_online", count=api.get("count")))
    else:
        messages.append(_t(lang, "probe.api_offline"))
    return {"interpreter": interpreter, "api": api, "messages": messages}


@plugin.action("plan")
def plan(ctx: PluginContext, values: dict[str, Any]) -> dict[str, Any]:
    lang = _lang(values, ctx)
    rows = _rows_payload(values.get("rows"))
    if not rows:
        raise ValueError(_t(lang, "plan.empty"))
    total_ms = _ms_value(values.get("duration_ms")) or max(row["end_ms"] for row in rows)
    warnings: list[str] = []
    out: list[dict[str, Any]] = []
    previous_end = -1
    for index, row in enumerate(rows):
        start = int(row["start_ms"])
        end = int(row["end_ms"])
        text = str(row["text"])
        keep = bool(row["keep"])
        chars = len(re.sub(r"\s+", "", text))
        slot = max(0, end - start)
        if keep:
            estimate = 0
            note = _t(lang, "plan.note.keep")
        else:
            estimate = max(500, int(chars * 280 + 300))
            if slot < estimate * 0.8:
                note = _t(lang, "plan.note.too_long")
            elif slot > estimate * 1.9:
                note = _t(lang, "plan.note.too_short")
            else:
                note = _t(lang, "plan.note.ok")
        if start < previous_end:
            warnings.append(_t(lang, "plan.warn_overlap", line=index + 1))
            note = _t(lang, "plan.note.overlap")
        if start >= total_ms:
            warnings.append(_t(lang, "plan.warn_after_end", line=index + 1))
        previous_end = max(previous_end, end)
        out.append(
            {
                "index": index,
                "start_ms": start,
                "end_ms": end,
                "text": text,
                "keep": keep,
                "chars": chars,
                "slot_ms": slot,
                "est_ms": estimate,
                "note": note,
            }
        )
    return {"rows": out, "total_ms": total_ms, "warnings": warnings}


@plugin.action("start")
def start(ctx: PluginContext, values: dict[str, Any]) -> Any:
    lang = _lang(values, ctx)
    rows = _rows_payload(values.get("rows"))
    if not rows:
        # 兼容旧的“LRC + TXT 文件”调用方式。
        return start_files(ctx, values)

    vocal = _as_path(values.get("vocal"))
    if vocal is None:
        raise ValueError(_t(lang, "start.need_vocal"))
    if not vocal.is_file():
        raise ValueError(_t(lang, "start.vocal_missing", path=vocal))
    if vocal.suffix.lower() not in AUDIO_EXTS:
        raise ValueError(_t(lang, "start.bad_format", suffix=vocal.suffix))

    pitch_raw = str(values.get("pitch") or "0").strip()
    try:
        pitch = int(float(pitch_raw))
    except ValueError as exc:
        raise ValueError(_t(lang, "start.bad_pitch", value=pitch_raw)) from exc
    if not -24 <= pitch <= 24:
        raise ValueError(_t(lang, "start.pitch_range"))

    device = str(values.get("device") or "auto").strip().lower()
    if device == "cuda":
        device = "nvidia"
    if device not in ("auto", "cpu", "nvidia", "amd"):
        raise ValueError(_t(lang, "start.bad_device", device=device))

    voice = str(values.get("voice") or "zh-CN-XiaoxiaoNeural").strip() or "zh-CN-XiaoxiaoNeural"

    works = _load_works(ctx)
    work = _match_work(vocal, works)
    model_id, model_name, model_source = _resolve_requested_model(ctx, values, work, lang)
    _require_api(ctx, values, model_id, lang)

    instrumental = _as_path(values.get("instrumental"))
    instrumental_source = _t(lang, "start.source_manual") if instrumental else ""
    if instrumental is None and work.get("instrumental_path"):
        candidate = Path(str(work["instrumental_path"]))
        if candidate.is_file():
            instrumental = candidate
            instrumental_source = _t(lang, "start.source_work_inst")
    if instrumental is not None and not instrumental.is_file():
        raise ValueError(_t(lang, "start.inst_missing", path=instrumental))

    output_dir = _as_path(values.get("output_dir")) or vocal.parent
    output_dir.mkdir(parents=True, exist_ok=True)

    current = str(ctx.config.get("last_job") or "")
    if current:
        data = _read_json(_status_path(ctx, current))
        if data.get("state") in ("queued", "running") and _pid_alive(int(data.get("pid") or 0)):
            raise ValueError(_t(lang, "start.busy", job_id=current))

    python = _pick_interpreter(ctx, values, lang)
    job_id = _new_job_id(ctx)
    job_folder = _job_dir(ctx, job_id)
    job_folder.mkdir(parents=True, exist_ok=True)
    status_path = job_folder / "status.json"

    api_base, api_key = _api_defaults(ctx)
    api_base = str(values.get("api_base") or "").strip() or api_base
    api_key = str(values.get("api_key") or "").strip() or api_key

    mode = _mode_label(lang, bool(model_id), bool(instrumental))
    job = {
        "job_id": job_id,
        "created_at": _now(),
        "lang": lang,
        "vocal": str(vocal),
        "instrumental": str(instrumental or ""),
        "instrumental_source": instrumental_source,
        "model_id": model_id,
        "model_name": model_name,
        "model_source": model_source,
        "work_id": str(work.get("id") or ""),
        "work_title": str(work.get("title") or ""),
        "voice": voice,
        "pitch": pitch,
        "device": device,
        "output_dir": str(output_dir),
        "api_base": api_base,
        "api_key": api_key,
        "rows": rows,
        "mode": mode,
        "status_path": str(status_path),
    }
    _launch_job(ctx, python, job_id, job_folder, job, status_path, lang)
    ctx.config["voice"] = voice
    ctx.config["probe_cache"] = ctx.config.get("probe_cache")
    ctx.save_config()
    return {
        "job_id": job_id,
        "out_dir": str(output_dir),
        "mode": mode,
        "model_id": model_id,
        "model_name": model_name,
        "model_source": model_source,
        "voice": voice,
        "voice_label": _voice_label(voice, lang),
        "line_count": len(rows),
        "device": device,
    }


@plugin.action("status")
def status(ctx: PluginContext, values: dict[str, Any]) -> dict[str, Any]:
    lang = _lang(values, ctx)
    payload = _status_payload(ctx, values.get("job_id"), lang)
    if not payload:
        return {
            "job_id": "",
            "state": "idle",
            "state_label": _t(lang, "status.no_task"),
            "percent": 0,
            "stage": "",
            "running": False,
            "outputs": [],
            "log": "",
        }
    return payload


@plugin.action("cancel")
def cancel(ctx: PluginContext, values: dict[str, Any]) -> dict[str, Any]:
    lang = _lang(values, ctx)
    job_id, error = _resolve_job_id(values.get("job_id"), ctx, lang)
    if not job_id:
        raise ValueError(error or _t(lang, "cancel.none"))
    data = _read_json(_status_path(ctx, job_id))
    if not data:
        raise ValueError(_t(lang, "cancel.not_found", job_id=job_id))
    state_name = str(data.get("state") or "")
    if state_name in ("done", "error", "cancelled"):
        return {
            "job_id": job_id,
            "state": state_name,
            "state_label": _state_label(lang, state_name),
            "message": _t(lang, "cancel.finished"),
        }

    pid = int(data.get("pid") or 0)
    if pid and _pid_alive(pid):
        try:
            subprocess.run(
                [_taskkill_path(), "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                creationflags=_NO_WINDOW,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(_t(lang, "cancel.kill_failed", error=exc)) from exc
        if _pid_alive(pid):
            raise RuntimeError(_t(lang, "cancel.still_running", pid=pid))

    _merge_status(
        _status_path(ctx, job_id),
        state="cancelled",
        stage=_t(lang, "cancel.stage"),
        message=_t(lang, "cancel.stored_message"),
        finished_at=_now(),
    )
    return {
        "job_id": job_id,
        "state": "cancelled",
        "state_label": _state_label(lang, "cancelled"),
        "message": _t(lang, "cancel.done_message"),
    }


@plugin.action("reveal")
def reveal(ctx: PluginContext, values: dict[str, Any]) -> dict[str, Any]:
    lang = _lang(values, ctx)
    target = _as_path(values.get("path"))
    if target is None:
        job_id, _error = _resolve_job_id(values.get("job_id"), ctx, lang)
        if job_id:
            job = _read_json(_job_dir(ctx, job_id) / "job.json")
            target = _as_path(job.get("output_dir"))
    if target is None:
        raise ValueError(_t(lang, "reveal.no_dir"))
    if not target.exists():
        raise ValueError(_t(lang, "reveal.not_found", path=target))
    if target.is_file():
        target = target.parent
    try:
        if os.name == "nt":
            os.startfile(str(target))  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", str(target)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as exc:
        raise RuntimeError(_t(lang, "reveal.open_failed", error=exc)) from exc
    return {"path": str(target)}


# ===================================================== 文件浏览 / 复制（页面用）


def _drives() -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    if os.name == "nt":
        for letter in "CDEFGHIJKLMNOPQRSTUVWXYZAB":
            root = Path(f"{letter}:\\")
            try:
                if root.exists():
                    items.append({"label": f"{letter}:", "path": str(root)})
            except OSError:
                continue
    else:
        items.append({"label": "/", "path": "/"})
    home = Path.home()
    if home.is_dir():
        items.append({"label": "~", "path": str(home)})
    return items


@plugin.action("browse")
def browse(ctx: PluginContext, values: dict[str, Any]) -> dict[str, Any]:
    lang = _lang(values or {}, ctx)
    mode = str(values.get("mode") or "file").strip().lower()
    target = _as_path(values.get("path")) or Path.home()
    try:
        target = target.resolve()
    except OSError:
        pass
    if not target.exists():
        fallback = target.parent if target.parent.exists() else Path.home()
        return {
            "path": str(fallback),
            "entries": [],
            "drives": _drives(),
            "error": _t(lang, "browse.missing", path=str(target)),
        }
    if target.is_file():
        target = target.parent
    try:
        children = sorted(target.iterdir(), key=lambda item: (not item.is_dir(), item.name.lower()))
    except OSError as exc:
        return {"path": str(target), "entries": [], "drives": _drives(), "error": _t(lang, "browse.denied", error=str(exc))}
    entries: list[dict[str, Any]] = []
    for child in children:
        try:
            is_dir = child.is_dir()
            if not is_dir and mode == "dir":
                continue
            stat = child.stat()
            entries.append(
                {
                    "name": child.name,
                    "path": str(child),
                    "dir": is_dir,
                    "size": 0 if is_dir else int(stat.st_size),
                    "mtime": int(stat.st_mtime),
                }
            )
        except OSError:
            continue
        if len(entries) >= 500:
            break
    return {"path": str(target), "entries": entries, "drives": _drives(), "error": ""}


@plugin.action("copyin")
def copyin(ctx: PluginContext, values: dict[str, Any]) -> dict[str, Any]:
    lang = _lang(values or {}, ctx)
    source = _as_path(values.get("path"))
    if source is None or not source.is_file():
        raise ValueError(_t(lang, "copyin.missing", path=str(source or "")))
    folder = ctx.data_dir / "files"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / source.name
    index = 1
    while target.exists():
        target = folder / f"{source.stem}-{index}{source.suffix}"
        index += 1
    try:
        shutil.copy2(source, target)
    except OSError as exc:
        raise RuntimeError(_t(lang, "copyin.failed", error=str(exc))) from exc
    return {"path": str(target.resolve()), "source": str(source), "size": target.stat().st_size}


# ===================================================== 内置播放器（本地媒体服务）

AUDIO_SUFFIXES = {".wav", ".mp3", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wma", ".aif", ".aiff"}
MEDIA_CACHE: dict[str, Any] = {"port": 0}
PLAYER_TTL = 6 * 3600
PLAYER_MAX_MB = 1024


def _media_state_path(ctx: PluginContext) -> Path:
    return ctx.data_dir / "media.json"


def _media_secret_path(ctx: PluginContext) -> Path:
    return ctx.data_dir / "media.secret"


def _media_alive(port: int) -> bool:
    if not port:
        return False
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2.0) as response:
            return response.status == 200
    except Exception:  # noqa: BLE001
        return False


def _ensure_media_server(ctx: PluginContext, lang: str) -> int:
    state: dict[str, Any] = {}
    try:
        state = json.loads(_media_state_path(ctx).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    port = int(state.get("port") or MEDIA_CACHE.get("port") or 0)
    if port and _media_alive(port):
        MEDIA_CACHE["port"] = port
        return port
    script = ctx.plugin_dir / "media_server.py"
    if not script.is_file():
        raise RuntimeError(_t(lang, "player.no_server", error="media_server.py missing"))
    port_file = _media_state_path(ctx)
    try:
        port_file.unlink()
    except OSError:
        pass
    python = getattr(ctx, "python_executable", None) or sys.executable
    try:
        subprocess.Popen(
            [
                str(python),
                "-B",
                str(script),
                "--port-file",
                str(port_file),
                "--secret-file",
                str(_media_secret_path(ctx)),
                "--idle-timeout",
                "600",
                "--max-lifetime",
                "21600",
            ],
            cwd=str(ctx.data_dir),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            close_fds=True,
        )
    except OSError as exc:
        raise RuntimeError(_t(lang, "player.no_server", error=str(exc))) from exc
    for _ in range(50):
        time.sleep(0.2)
        try:
            state = json.loads(port_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        port = int(state.get("port") or 0)
        if port and _media_alive(port):
            MEDIA_CACHE["port"] = port
            return port
    raise RuntimeError(_t(lang, "player.no_server", error="timeout"))


def _sign_media(ctx: PluginContext, port: int, path: Path) -> str:
    try:
        secret = _media_secret_path(ctx).read_bytes().strip()
    except OSError:
        secret = b""
    if not secret:
        # 服务端会自己生成密钥；这里先触发一次，让它落盘
        _ensure_media_server(ctx, "zh")
        secret = _media_secret_path(ctx).read_bytes().strip()
    expires = int(time.time()) + PLAYER_TTL
    raw = f"{path}|{expires}".encode("utf-8")
    digest = hmac.new(secret, raw, hashlib.sha256).hexdigest()[:32]
    packed = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return f"{packed}.{digest}"


@plugin.action("player")
def player(ctx: PluginContext, values: dict[str, Any]) -> dict[str, Any]:
    """给页面返回一个可播放的本地音频地址（带签名，6 小时有效）。"""
    lang = _lang(values or {}, ctx)
    ctx.save_config()
    raw = str(values.get("path") or "").strip()
    if not raw:
        port = _ensure_media_server(ctx, lang)
        return {"ok": True, "server": True, "port": port}
    path = _as_path(raw)
    if path is None or not path.is_file():
        raise ValueError(_t(lang, "player.missing", path=str(path or "")))
    if path.suffix.lower() not in AUDIO_SUFFIXES:
        raise ValueError(_t(lang, "player.bad_ext"))
    size = path.stat().st_size
    if size > PLAYER_MAX_MB * 1024 * 1024:
        raise ValueError(_t(lang, "player.too_big", mb=f"{size / 1024 / 1024:.0f}"))
    port = _ensure_media_server(ctx, lang)
    token = _sign_media(ctx, port, path)
    return {
        "ok": True,
        "name": path.name,
        "path": str(path),
        "size": size,
        "url": f"http://127.0.0.1:{port}/media?t={urllib.parse.quote(token, safe='')}",
        "ttl": PLAYER_TTL,
    }


# ------------------------------------------------------------- 进程清理


def _kill_pid(pid: int) -> bool:
    if pid <= 0 or pid == os.getpid():
        return False
    try:
        completed = subprocess.run(
            [_taskkill_path(), "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            creationflags=_NO_WINDOW,
        )
        return completed.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _stop_media_server(ctx: PluginContext) -> list[int]:
    """结束本地媒体服务，并清掉状态文件。"""
    killed: list[int] = []
    try:
        state = json.loads(_media_state_path(ctx).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    pid = int((state or {}).get("pid") or 0)
    if pid and _kill_pid(pid):
        killed.append(pid)
    MEDIA_CACHE["port"] = 0
    try:
        _media_state_path(ctx).unlink()
    except OSError:
        pass
    return killed


@plugin.action("shutdown")
def shutdown(ctx: PluginContext, values: dict[str, Any]) -> dict[str, Any]:
    """结束本地媒体服务；顺带结束仍在跑的后台任务。"""
    killed = _stop_media_server(ctx)
    job_id, _error = _resolve_job_id("", ctx, "zh")
    if job_id:
        data = _read_json(_status_path(ctx, job_id))
        if str(data.get("state") or "") in ("queued", "running"):
            pid = int(data.get("pid") or 0)
            if pid and _pid_alive(pid):
                if _kill_pid(pid):
                    killed.append(pid)
                _merge_status(
                    _status_path(ctx, job_id),
                    state="cancelled",
                    stage="已结束",
                    message="插件关闭时自动结束。",
                    finished_at=_now(),
                )
    return {"ok": True, "killed": killed}


@plugin.on_disable
def on_disable(ctx: PluginContext) -> None:
    """禁用插件时结束媒体服务与后台任务。"""
    try:
        _stop_media_server(ctx)
    except Exception:  # noqa: BLE001
        pass
    try:
        job_id, _error = _resolve_job_id("", ctx, "zh")
        if job_id:
            data = _read_json(_status_path(ctx, job_id))
            if str(data.get("state") or "") in ("queued", "running"):
                pid = int(data.get("pid") or 0)
                if pid and _pid_alive(pid):
                    _kill_pid(pid)
    except Exception:  # noqa: BLE001
        pass
