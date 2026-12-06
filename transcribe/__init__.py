import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
from pathlib import Path


def log(msg: str):
    print()  # Ctrl+C时正确换行
    print(f"[transcribe] {msg}")


def kill_process_tree(proc):
    if proc and proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass


def run_cmd(cmd: str, shell: bool = False, capture_output: bool = False) -> str:
    """运行命令（支持可选 shell）"""
    result = subprocess.run(
        cmd if shell else shlex.split(cmd),
        shell=shell,
        capture_output=capture_output,
        text=True,
        start_new_session=True,
    )

    if result.returncode != 0:
        log(f"Error executing: {cmd}\n{result.stderr}")

    return result.stdout.strip() if capture_output and result.stdout else ""


def run_cmd_in_background(cmd: str):
    return subprocess.Popen(
        shlex.split(cmd),
        start_new_session=True,
    )


bg_process = None


def cleanup(signum, frame):
    """Ctrl+C时取消视频下载"""
    global bg_process
    if bg_process and bg_process.poll() is None:  # 后台进程正在运行
        kill_process_tree(bg_process)
        log("Downloading video canceled")
    sys.exit(0)


signal.signal(signal.SIGINT, cleanup)


def download_link(url_or_file: str) -> tuple[Path, Path]:
    """处理视频文件或http链接"""
    if re.match(r"^https?://", url_or_file):
        # 钥匙串读得到Chrome Safe Storage才用浏览器cookie；读不到（拒绝过/
        # agent环境）不带参数，由 ~/.config/yt-dlp/config 全局提供cookies.txt
        keychain_ok = subprocess.run(
            ["security", "find-generic-password", "-s", "Chrome Safe Storage", "-w"],
            capture_output=True,
        ).returncode == 0
        cookie_opt = "--cookies-from-browser chrome" if keychain_ok else ""
        yt = f"yt-dlp {cookie_opt}"
        title: str = run_cmd(
            f'{yt} --get-title "{url_or_file}"',
            capture_output=True,
        ).replace("/", ":")
        base_dir = Path.home() / "Downloads" / "output.transcribe"
        dir: Path = base_dir / title
        dir.mkdir(parents=True, exist_ok=True)
        audio_file: Path = dir / f"{title}.wav"

        if not audio_file.exists():
            log("Downloading audio")
            run_cmd(
                f'{yt} --extract-audio --audio-format wav -o "{audio_file}" "{url_or_file}"'
            )

        ext: str = run_cmd(
            f'{yt} --get-filename "{url_or_file}"', capture_output=True
        ).split(".")[-1]
        video_file = dir / f"{title}.{ext}"

        if not video_file.exists():
            log("Downloading video in background")
            global bg_process
            bg_process = run_cmd_in_background(
                f'{yt} "{url_or_file}" -o "{video_file}"'
            )
    else:
        video_file = audio_file = Path(url_or_file)

    return audio_file, video_file


def tool_transcribe(audio_file: Path, options: list[str]):
    script_dir = Path(__file__).resolve().parent
    os.environ["PATH"] = f"{script_dir}/bin:{os.environ['PATH']}"
    if audio_file.with_suffix(".srt").exists():
        return

    parakeet_path = shutil.which("parakeet-mlx")
    if parakeet_path:
        parakeet_transcribe(audio_file, options)
    else:
        ffmpeg_preprocess(audio_file)
        whisper_transcribe(audio_file.with_suffix(""), options)


def parakeet_transcribe(audio_file: Path, options: list[str]):
    """parakeet转录"""
    log("parakeet transcribing")
    audio_dir = audio_file.resolve().parent
    run_cmd(
        f'parakeet-mlx --max-duration 10 --output-dir "{audio_dir}" '
        f'{" ".join(shlex.quote(arg) for arg in options)} "{audio_file}"'
    )


def ffmpeg_preprocess(audio_file: Path):
    """ffmpeg预处理"""
    if audio_file.with_suffix(".srt").exists():
        return

    log("FFmpeg preprocessing")
    tmp_file = audio_file.with_suffix(".tmp.wav")
    run_cmd(f'ffmpeg -i "{audio_file}" -ar 16000 "{tmp_file}"')
    tmp_file.rename(audio_file.with_suffix(""))


def whisper_transcribe(audio_file_16k: Path, options: list[str]):
    """whisper转录"""
    log("Whisper transcribing")
    model_name = "large-v3-turbo"
    model_path = (
        Path.home()
        / ".cache"
        / "whisper-transcribe"
        / "models"
        / f"ggml-{model_name}.bin"
    )
    run_cmd(
        f'whisper-cpp -ml 200 -l auto -osrt -t 6 --prompt "Hello." -m "{model_path}" '
        f'{" ".join(shlex.quote(arg) for arg in options)} "{audio_file_16k}"'
    )
    audio_file_16k.unlink()


def translate_subtitles(audio_file: Path):
    """translate字幕"""
    script_dir = Path(__file__).resolve().parent
    glossary_file = script_dir / "config/glossary.csv"
    service = "siliconflow"

    frm, to = audio_file.with_suffix(".txt"), audio_file.with_suffix(".zh.txt")
    if frm.exists() and not to.exists():
        log("Translating txt")
        run_cmd(f'translate -s {service} -g "{glossary_file}" -i "{frm}" -o "{to}"')

    frm, to = audio_file.with_suffix(".srt"), audio_file.with_suffix(".zh.srt")
    if frm.exists() and not to.exists():
        log("Translating srt")
        run_cmd(
            f'subtitle-translate -s {service} -g "{glossary_file}" -i "{frm}" -o "{to}" -ab'
        )


def gen_tts(audio_file: Path):
    """edge-tts生成音频"""
    from .tts import srt_to_speech

    frm, to = audio_file.with_suffix(".zh.srt"), audio_file.with_suffix(".zh.mp3")
    if frm.exists() and not to.exists():
        log("Generating tts")
        srt_to_speech(frm, to)


def print_clickable_path(path: Path):
    uri = path.resolve().as_uri()
    # OSC 8 超链接转义序列格式:
    # \033]8;; {URL} \033\\ {显示文字} \033]8;; \033\\
    hyperlink = f"\033]8;;{uri}\033\\{path.name}\033]8;;\033\\"

    log(f"请按住Cmd并点击下方路径进行播放：\n{hyperlink}")


def merge_tts_audio(video_file: Path):
    """将音频合并到原视频"""
    target_file = video_file.with_suffix(".en-zh.mp4")
    if not target_file.exists():
        global bg_process
        if bg_process:
            log("Waiting for video download to finish")
            bg_process.wait()

        def get_audio_channel_options(total, default):
            options = []
            for i in range(total):
                disposition = "default" if i == default else "none"
                options.append(f"-map {i}:a -disposition:a:{i} {disposition}")
            return " ".join(options)

        log("Merging tts audio")
        tmp_file = video_file.with_suffix(".tmp.mp4")
        run_cmd(
            f'ffmpeg -y -i "{video_file}" -i "{video_file.with_suffix(".zh.mp3")}" '
            f"-map 0:v "
            f"{get_audio_channel_options(2, 1)} "
            f"-c:v copy -c:a aac "
            f'"{tmp_file}"'
        )
        shutil.move(tmp_file, target_file)
    print_clickable_path(target_file)


def main():
    if len(sys.argv) < 2:
        print("Usage: transcribe <video_file_or_http_link> [other_options]")
        sys.exit(1)

    audio_file, video_file = download_link(sys.argv[1])
    tool_transcribe(audio_file, sys.argv[2:])
    translate_subtitles(audio_file)
    gen_tts(audio_file)
    merge_tts_audio(video_file)


if __name__ == "__main__":
    main()
