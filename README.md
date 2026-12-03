# Hephaestus Fansubber

![Hephaestus Fansubber](assets/hephaestus.svg)

Hephaestus Fansubber adds seven tools for typesetting, timing and muxing to Aegisub on Windows.

| Tool    | What it does                                                                       |
| ------- | ---------------------------------------------------------------------------------- |
| Drawing | Convert images, SVG files and image sequences into ASS drawings.                   |
| Mask    | Select a surface, mask a sign and reconstruct the background behind it.            |
| Motion  | Track a region of the video and apply its motion to selected subtitle lines.       |
| Warp    | Adjust a sign's perspective or mesh across layers and restore its original events. |
| Timing  | Time dialogue, analyze speech, isolate vocals and export waveforms or keyframes.   |
| Blur    | Sample the video to match a sign's blur to its surroundings.                       |
| Muxing  | Combine video, audio, subtitles, chapters, fonts and other attachments in an MKV.  |

## Install

1. On Windows 10 or 11 x64, download `hephaestus.exe` from the [Windows release](https://github.com/Kiterowx/Fansub-Automatons/releases/latest) and close Aegisub.
2. Run the installer and choose **Install all**, or select individual tools. For Timing, select **Fast** or **Quality** to include vocal separation. **Install all** includes both profiles.
3. Choose **Open Aegisub**. The tools appear under **Automation → Hephaestus Fansubber → Automata**.

The installer shows the estimated download, the space needed to install the selected components and the free space on the destination drive.

The installer uses the copies of `curl.exe` and `tar.exe` supplied with Windows. Automatic detection uses a compatible 64-bit Aegisub build with LuaJIT and video frame access. For a portable Aegisub, choose its profile folder and use the existing copy. If the bundled editor reports a startup error in a deeply nested folder, choose a shorter installation path.

The default installation folder is `%LOCALAPPDATA%\Kiterow\Hephaestus`. The installer places the macro in `automation/autoload` and its Lua modules in `automation/include` under the selected Aegisub profile. The macro reads the installation location from `config/kite.Automatons.json`, launches the active executable and exchanges requests over a local Windows named pipe. Editors that need Aegisub video frames use shared memory.

To update, run the new executable, select the same Aegisub profile and installation folder, and choose **Update installed**. With all tools and both vocal profiles installed, choose **Update all**. The installer checks files by content and downloads missing or changed components. To resume a cancelled or interrupted download, run the same executable again and select the same installation folder. If the server does not accept a partial download, the installer restarts that file.

Shortcuts and favorites stay in your Aegisub profile. If a shortcut points to a renamed command, reassign it in Aegisub's hotkey settings.

When upgrading from the Python edition (1.2.0 or 1.2.1), the installer checks the new tools before removing files it recognizes from the previous runtime. It keeps projects, locally modified files and Python environments with additional packages. If a program has an old file open, close it and run the installer again.

This PowerShell command installs Drawing on its own.

```powershell
.\hephaestus.exe install --modules drawing 2>&1 | Out-Host
```

Use `install --modules timing` for speech detection, waveforms and keyframes. Add `--vocals fast`, `--vocals quality` or `--vocals fast,quality` to install vocal separation. Use `--home` to choose the installation folder and `--aegisub` to specify a portable Aegisub profile.

## Use

Select the subtitle lines you want to edit. Open the video for frame-based tools, then apply your changes in the tool window. **Edit → Undo** restores the previous subtitle events.

In Mask, choose **Magnetic lasso** and click along an edge to place anchors. Press Enter to finish the selection. Choose **Correct edge** to redraw part of an existing boundary. In Warp, select **Texture** and Alt-click a glyph to edit it individually. Drag a numeric slider to adjust its value or click its number to enter an exact value.

In Motion, drag the handles or choose **Pick four corners** and click around the sign. Right-click to undo the last point. In Blur, **Sample X (ASS)** and **Sample Y (ASS)** use the subtitle resolution.

Muxing reads the current subtitle events, including unsaved edits. Save changes to embedded fonts or graphics before muxing. To use only the chapters from another MKV, add the file, clear its track checkboxes and select it under **Chapters**. In **Muxing → Tagged release**, enter a release group or choose a saved one. A successful mux saves the group for next time.

Timing uses SCXvid for keyframe export. Vocal separation runs in its own Python and PyTorch environment. The fast profile uses MDX-Net and the quality profile uses BS-RoFormer. Speech detection runs on the CPU. Mask can also use CUDA or DirectML when available. With a compatible NVIDIA driver, the installer downloads the CUDA libraries for the selected tools. Use `install --device cpu` for a CPU installation.

## Build

Use Rust with the Windows x64 MSVC toolchain, the C++ build tools and the Windows SDK. In a developer PowerShell, set `HEPHAESTUS_RELEASE_PUBLIC_KEY` to the 64-digit hexadecimal public key of your Ed25519 signing pair. Run `.\build-native.ps1` to compile the application and the package builder. A native x64 MSVC build writes both executables to the Cargo target directory under `release`.

To package a release, run the commands below from the repository root with Python 3.13 x64. Set `$resources` to the active release directory of a full installation with CUDA. The recipes verify its native files, models and runtimes. The Aegisub recipe downloads the upstream build.

Set `$work` to an empty directory outside the repository, `$bin` to the Cargo directory containing the two compiled executables and `$signingKey` to your Ed25519 private key in PKCS#8 DER format. Set `$version` to the release version and `$releaseUrl` to the GitHub Releases download URL for its tag.

```powershell
python package_aegisub.py "$work/host"
python integrations/muxing/package.py "$work/mux.json" --installed $resources
python runtime_recipe.py "$work/timing.json" --installed $resources
python native_recipe.py "$work/recipe.json" --version $version --release-url $releaseUrl --resource-root $resources --components "$work/host/host.json" "$work/mux.json" "$work/timing.json"
& "$bin/hephaestus-pack.exe" "$bin/hephaestus.exe" "$work/recipe.json" $signingKey "$work/release"
```

Attach every file in `$work/release` to the release for that tag. The executable carries the signed manifest and a BLAKE3 digest for each installed file.

The FFmpeg sources and build recipes for the bundled binaries are available from [FFmpeg](https://github.com/FFmpeg/FFmpeg/tree/8dca1586f468bfcbb78ae3ed618af1361d9f140a) and [FFmpeg-Builds](https://github.com/FFmpeg-Builds/FFmpeg-Builds/tree/5031c6f1082414e53688d39e521849905071070d).

## License

Copyright © 2026 Kiterow. [MIT license](LICENSE).

This software is based in part on the work of the Independent JPEG Group. The installer places third-party notices in the `licenses` directory of the active release.
