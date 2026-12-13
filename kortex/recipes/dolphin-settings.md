---
title: Change Dolphin's settings
keywords: dolphin, file manager, hidden files, dotfiles, tab bar, view mode, sorting, settings
---
Two places, depending on the setting.

**App settings** (tabs, start folder, status bar, confirmations): group `General` of `dolphinrc`.
Valid keys and defaults: `/usr/share/config.kcfg/dolphin_generalsettings.kcfg`.

    kreadconfig6 --file dolphinrc --group General --key AlwaysShowTabBar --default false
    kwriteconfig6 --file dolphinrc --group General --key AlwaysShowTabBar --type bool true

Dolphin reads these at startup: close and reopen it.

**View settings** (hidden files, view mode, sorting) are not in dolphinrc. Dolphin 26 stores
them as an extended attribute on a folder; with "same view for all folders" (the default,
`GlobalViewProps`) that folder is `~/.local/share/dolphin/view_properties/global`:

    getfattr --only-values -n user.kde.fm.viewproperties#1 .local/share/dolphin/view_properties/global

Hidden files are `HiddenFilesShown` under `[Settings]`. Don't rewrite the attribute; tell the
user to press Ctrl+H in Dolphin, which toggles hidden files and saves it.
