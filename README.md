# dictate

Press **Super+Space**, talk, and press it again: what you said is typed into whatever text box
has focus. It's a local, offline speech-to-text tool in the style of Wispr Flow, for
**Hyprland + Quickshell** and running [faster-whisper](https://github.com/SYSTRAN/faster-whisper).
It's built to stay fast on small GPUs (it was tuned on a 4 GB GTX 1650) and to use no RAM while idle.

While you talk, a small pill at the bottom centre of the screen shows a live spectrum of your voice.

## Install

```sh
curl -fsSL https://raw.githubusercontent.com/aditya-gupta-dev/dictate/main/install.sh | bash
```
or from a clone:
```sh
git clone https://github.com/aditya-gupta-dev/dictate && cd dictate && ./install.sh
```

The installer:
1. checks for `quickshell`, `pipewire` (`pw-record`) and `wtype`, and installs [uv](https://docs.astral.sh/uv/) if it's missing,
2. creates a Python 3.12 venv with faster-whisper, adding the cuBLAS 12 wheels when it finds an NVIDIA GPU (no system CUDA toolkit needed),
3. downloads the model and loads it once as a check,
4. links `~/.local/bin/dictate`, writes `~/.config/dictate/config.toml`, and prints the keybinds to add.

| option | |
|---|---|
| `--bind` | append the keybinds to your Hyprland config (`hyprland.lua`/`custom/keybinds.lua` or `hyprland.conf`) |
| `--cpu` | skip the CUDA wheels and run on the CPU |
| `--model NAME` | `tiny.en`, `base.en` (default), `small.en`, `distil-small.en`, or multilingual `base`, `small` |
| `--uninstall` | remove the launcher, venv and any keybinds it added (your config is kept) |

Requirements: Hyprland (other wlroots compositors with layer-shell should work too), Quickshell,
PipeWire, `wtype`. Optional: `wl-clipboard` (paste mode), and membership of the `input` group
(see below). On Arch: `sudo pacman -S --needed pipewire wtype wl-clipboard` and `yay -S quickshell-git`.

### Keybinds

`hyprland.conf`:
```ini
bind = SUPER, SPACE, exec, ~/.local/bin/dictate toggle
bind = SUPER SHIFT, SPACE, exec, ~/.local/bin/dictate cancel
# push-to-talk instead (hold to talk):
# bind  = SUPER, SPACE, exec, ~/.local/bin/dictate start
# bindr = SUPER, SPACE, exec, ~/.local/bin/dictate stop
```
Lua config (`hyprland.lua`):
```lua
hl.bind("SUPER + Space", hl.dsp.exec_cmd("$HOME/.local/bin/dictate toggle"), { description = "Dictate: speech to text" })
hl.bind("SUPER + SHIFT + Space", hl.dsp.exec_cmd("$HOME/.local/bin/dictate cancel"), { description = "Dictate: cancel" })
```

## Usage

```
dictate            # toggle: start, or stop, transcribe and type
dictate start|stop # push-to-talk
dictate cancel     # discard the current recording
dictate status
```
Click the pill to stop, or right-click it to cancel.

## Works with any Quickshell setup

The overlay runs as **its own short-lived Quickshell instance** (`qs -p overlay/shell.qml`). It
doesn't import or modify your shell config, so it works whatever shell you run on top of
Quickshell, and it never reloads it. It's a `WlrLayershell` overlay with `keyboardFocus: None`,
so focus stays in your text box.

**Theming:** the overlay reads a Material/matugen-style `colors.json` (`primary`,
`surface_container`, `on_surface`, `on_surface_variant`, `outline_variant`, `error`). The default
path is the one end-4's *illogical-impulse* (`ii`) writes. Point `theme_colors` in the config at
your own file; if there is none, it uses a neutral dark theme.

## How it works

- **No resident daemon.** Each dictation is a short-lived process, so idle RAM and VRAM are 0.
- When you press the key, `pw-record` starts first, followed by the overlay. The Whisper model
  loads in a background thread **while you talk**, including CUDA warm-up, which takes about 1–1.5 s
  and is hidden behind your speech.
- When you stop, leading and trailing silence is trimmed and whisper decodes greedily (`beam_size=1`, no
  temperature fallback, no timestamps). If no speech was detected, whisper is skipped, which avoids
  hallucinated "Thank you." output.
- The text is typed with `wtype` only after the physical Super, Ctrl, Alt and Shift keys are
  released. The key state is read from evdev, which needs the `input` group; without it, dictate
  waits a fixed 150 ms. This stops the typed text from triggering your Super+letter shortcuts.
- The model is never fetched from the network while you dictate (`HF_HUB_OFFLINE`).

### Reference numbers (GTX 1650 4 GB, Ryzen 5 4600H)

| model    | device        | decode an 8 s clip | VRAM    | peak RAM while active |
|----------|---------------|--------------------|---------|-----------------------|
| base.en  | cuda int8/f16 | 0.19–0.23 s        | ~180 MB | ~800 MB (CUDA/cuBLAS), freed on exit |
| small.en | cuda int8/f16 | ~0.5 s             | —       | ~960 MB |
| base.en  | cpu int8      | depends on CPU load | 0      | ~330 MB |

## Configuration

`~/.config/dictate/config.toml`. Every key is optional; see [`config.example.toml`](config.example.toml).
Useful ones: `model`, `device`, `initial_prompt` (vocabulary hints), `output = "paste"` (uses the
clipboard and restores it afterwards; terminals get Ctrl+Shift+V), `type_delay_ms` (if an app drops
characters), `silence_stop_seconds` (hands-free auto-stop), `audio_target` (pick a mic).

Log: `~/.local/state/dictate.log`.

## Testing without a mic or a desktop

```sh
# raw s16le 16 kHz mono in, text printed, no overlay, nothing typed
ffmpeg -i speech.wav -ac 1 -ar 16000 -f s16le clip.raw
DICTATE_TEST_AUDIO=clip.raw DICTATE_NO_OVERLAY=1 DICTATE_DRY_RUN=1 DICTATE_DEBUG=1 .venv/bin/python dictate.py
```

## License

MIT
