# Fansub Automatons

English | [Español](README.es.md)

Fansub Automatons is the backend for [Hephaestus Fansubber](https://github.com/Kiterowx/Kite-Aegisub-Scripts), providing image, video and audio processing from Aegisub. Its tools share a Python package and runtime environment.

## Tools

| Tool | Backend features |
| --- | --- |
| Auto Drawing | Convert images, SVG files and image sequences to ASS drawings. |
| Auto Mask | Detect surfaces, create masks and reconstruct backgrounds. |
| Auto Motion | Track motion and generate tracking data for signs. |
| Auto Timing | Separate vocals, generate audio signals and waveforms, and extract keyframes. |

Hephaestus also includes Auto Blur, which runs its analysis within Aegisub.

## Requirements

- Windows x64 and 64-bit Aegisub with LuaJIT and Lua 5.2 compatibility.
- An Internet connection to download tools, libraries and models.
- The installer requires **6 GiB of free space for CPU** or **14 GiB for CUDA** to create a new environment. These figures include a 2 GiB reserve; models and working files need additional space.

The installer sets up Python 3.13.7, Python libraries, FFmpeg, FFprobe, SCXvid and Lua dependencies. It checks file integrity with SHA-256 and verifies Python Software Foundation signatures before using the interpreter.

## Installation

### From Aegisub

With Hephaestus Fansubber installed, open **Hephaestus Fansubber → Install → All automatons**. The installer downloads the latest stable release from this repository, verifies its SHA-256 checksum and sets up the shared environment. When it finishes, select **Automation → Rescan Autoload Dir**.

The Install menu also checks for new releases when a backend is already installed. Verified downloads are reused. A failed download leaves the installed environment available.

### Manual installation

1. Download and extract the Fansub Automatons package, or clone its repository. Close Aegisub before installing.
2. Open PowerShell in that folder and run:

   ```powershell
   .\Install.cmd
   ```

3. When installation finishes, open Aegisub and select **Automation → Rescan Autoload Dir**. The tools appear under **Hephaestus Fansubber → Automatons**.

Installation is per user and uses these default locations:

| Content | Folder |
| --- | --- |
| Python environment, tools and models | `%LOCALAPPDATA%\Kiterow\Fansub Automatons` |
| Aegisub scripts and modules | `%APPDATA%\Aegisub\automation` |

All subtitle projects for the same user share this environment. By default, Auto Mask models are stored in `models` and vocal separation models in `models\audio`, inside the environment folder.

For a portable profile, specify the folder that contains `automation`:

```powershell
.\Install.cmd --aegisub "D:\Aegisub"
```

The `auto` mode selects CPU or CUDA based on the NVIDIA driver. To select CPU explicitly during installation:

```powershell
.\Install.cmd --compute cpu
```

Use `--home` to choose a different location for the environment. Keep the same path for subsequent installations to reuse it; a different path creates a separate installation:

```powershell
.\Install.cmd --home "D:\Fansub Automatons"
```

## Using the tools in Aegisub

The **Hephaestus Fansubber** menu provides access to the tools and their settings:

| Menu | Purpose |
| --- | --- |
| Automatons | Open Auto Drawing, Auto Mask, Auto Motion, Auto Timing or Auto Blur. |
| Install | Install or repair the backend, media tools and Auto Mask models. |
| Check | Check component status. **Details** shows diagnostic information. |
| Configure | Choose the installation folder and select CPU or CUDA. |

Auto Mask downloads its models during installation. Vocal separation models are downloaded the first time each profile is used.

The Install menu keeps downloaded release packages in the user's installation folder. A package extracted manually can be removed after installation. The tools run from the installed environment.

## Updates and recovery

To update, open **Hephaestus Fansubber → Install → All automatons**, or run `Install.cmd` from the folder containing the new version. The installer reuses compatible components, checks the environment and activates the changes once verification is complete.

Hephaestus replaces the previous Auto macros. Recognized shortcuts are migrated, and replaced files are backed up to `Aegisub Maintenance\Fansub Automatons` in the Documents folder. Previous Python environments are kept.

If installation is interrupted, run `Install.cmd` again. The installer recovers pending activations before continuing. To check an existing installation, open **Hephaestus Fansubber → Check → All automatons**.

## License

The backend is distributed under the [MIT license](LICENSE). Lua dependencies retain their [original licenses](LICENSES/); the FFmpeg license is installed alongside its executables.
