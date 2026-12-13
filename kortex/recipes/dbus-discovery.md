---
title: Find and call a D-Bus method
keywords: dbus, d-bus, busctl, method, property, service, interface, qdbus
---
Use `busctl --user` (qdbus6 can't show some types, such as `aas`).

1. Services: `busctl --user list --no-pager` (look for `org.kde.*` and the app's name).
2. Objects: `busctl --user tree org.kde.KWin --no-pager`
3. Methods and properties: `busctl --user introspect org.kde.KWin /KWin org.kde.KWin --no-pager`
   The SIGNATURE column gives argument types: `s` string, `i` int32, `u` uint32, `b` bool,
   `as` string array.
4. Read a property: `busctl --user get-property <service> <path> <interface> <property>`
5. Call: `busctl --user call <service> <path> <interface> <method> <signature> <args...>`
   e.g. `busctl --user call org.kde.KWin /KWin org.kde.KWin reconfigure`

Steps 1–4 are read-only and run without asking; a call asks for approval.
