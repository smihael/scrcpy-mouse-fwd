# scrcpy-mouse-fwd

Share a mouse, keyboard and text clipboard between Android and a KDE Plasma or GNOME Wayland desktop. Move the pointer across the selected screen edge to switch to Android.

Deskflow links computers, while this tool needs Android debugging enabled and an authorized ADB connection via USB, shared Wi-Fi, a portable hotspot or USB tethering.

## Setup on Debian or Ubuntu

Use a Wayland session with InputCapture support. Install the common dependencies and the line for your desktop.

```bash
sudo apt install adb python3-gi libei1 xdg-desktop-portal wl-clipboard
sudo apt install xdg-desktop-portal-kde  # KDE Plasma
sudo apt install xdg-desktop-portal-gnome gir1.2-gtk-3.0 xwayland  # GNOME
```

Test without Android using `./scrcpy-mouse-fwd --test-edge --edge right`.

```bash
adb devices
./scrcpy-mouse-fwd --edge right --mouse --keyboard --clipboard
```

Approve the desktop capture prompt. Move back across the edge to return, press mouse Back or hold the wheel button for half a second. **Super+Shift+Esc** releases capture by default.

Type `pause`, `resume` or `quit` in the terminal. GNOME uses XWayland for live clipboard updates. Without it, laptop text syncs on edge crossing. Clipboard sharing stays active while the pointer is on Linux, so pause before copying secrets.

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

## systemd user service

The service waits for ADB at login and after each disconnect, and your desktop may ask you to approve capture again.

```bash
install -Dm755 scrcpy-mouse-fwd ~/.local/bin/scrcpy-mouse-fwd
install -Dm644 scrcpy-mouse-fwd.service ~/.config/systemd/user/scrcpy-mouse-fwd.service
systemctl --user daemon-reload
systemctl --user enable scrcpy-mouse-fwd.service
systemctl --user restart --no-block scrcpy-mouse-fwd.service
```
