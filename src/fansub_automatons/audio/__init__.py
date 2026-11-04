__version__ = "1.1.0"


def package_status():
    from fansub_automatons.media import status as tool_status
    from fansub_automatons.runtime import package_status as status, home
    result = status("Fansub Automatons / Auto Timing", ("numpy", "torch", "onnxruntime", "audio_separator", "silero_vad", "soundfile", "librosa"), __version__)
    result["tools"] = tool_status()
    if not result["tools"]["ffmpeg"]["ready"] or not result["tools"]["ffprobe"]["ready"]:
        result["ready"] = False
    result["model_directory"] = str(home() / "models/audio")
    result["keyframes_ready"] = bool(result["tools"]["scxvid"]["ready"] and result["tools"]["ffmpeg"]["ready"])
    return result


def cli():
    from .__main__ import main
    return main()
