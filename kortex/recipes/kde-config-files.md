---
title: Change a KDE or app setting in its config file
keywords: kde, plasma, kwin, config, kconfig, kwriteconfig6, kreadconfig6, setting, rc file
---
KDE apps keep settings in `~/.config/<name>rc` (Plasma-wide ones in `kdeglobals`).

1. Find the key. Many apps ship a schema with every group, key, type and default:
   `/usr/share/config.kcfg/*.kcfg` (grep for a word from the setting's label).
   Otherwise read the current file with `kreadconfig6 --file <name>rc --group <group> --key <key>`.
2. Read the current value first, so it can be put back.
3. Write it; `--notify` tells running apps that watch the file:

       kwriteconfig6 --file kwinrc --group Windows --key FocusPolicy --notify ClickToFocus

   Use `--type bool` for true/false values. `--delete` restores the default.
4. Apply. KWin: `busctl --user call org.kde.KWin /KWin org.kde.KWin reconfigure`.
   Most other apps read their file at startup: ask the user to restart the app.
5. Check with kreadconfig6.
