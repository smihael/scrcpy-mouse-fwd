# scrcpy-mouse-fwd

Share a mouse, keyboard and text clipboard between KDE Plasma Wayland and Android. Move the pointer across the selected screen edge to switch to Android.

## Setup on Debian or Ubuntu

Use a Plasma Wayland session with InputCapture support. Enable USB debugging on Android, connect the device and approve the computer.

```bash
sudo apt install adb python3-gi libei1 xdg-desktop-portal xdg-desktop-portal-kde wl-clipboard
adb devices
./scrcpy-mouse-fwd --edge right --mouse --keyboard --clipboard
```

Approve the KDE capture prompt. Move back across the edge to return, press mouse Back or hold the wheel button for half a second. **Meta+Shift+Esc** releases capture in Plasma.

Type `pause`, `resume` or `quit` in the terminal. Clipboard sharing stays active while the pointer is on Linux, so pause before copying secrets.

## Flags

The default is mouse only. Combine the first three flags to choose what to share.

| Flag | Description |
|---|---|
| `--mouse` | Forward mouse movement, buttons and scrolling |
| `--keyboard` | Forward keystrokes |
| `--clipboard [DIRECTION]` | Sync text both ways, or specify `linux-to-android` or `off` |
| `--edge SIDE` | Choose `left` (default), `right`, `top` or `bottom` |
| `-s SERIAL`, `--serial SERIAL` | Select a device from `adb devices` |
| `--speed N` | Multiply pointer speed by 0.05–5 (default 1) |
| `--return-mode MODE` | Choose `auto` (default), `estimate` or `button` |
| `--span N` | Set the estimated crossing distance in mouse counts (default 1250) |
| `--server PATH` | Use a trusted scrcpy 5.2 server override |
| `--test-edge` | Test capture for four seconds without Android |
| `-h`, `--help` | Show all options |
