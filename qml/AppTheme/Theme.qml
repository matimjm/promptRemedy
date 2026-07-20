pragma Singleton
import QtQuick

QtObject {
    id: theme

    readonly property color bg: "#202020"
    // Opaque floating-card fill: reads clearly as a foreground window, not a
    // translucent desktop backdrop (was a semi-transparent 0.82-alpha dark).
    readonly property color surface: "#26262b"
    readonly property color panel: "#2f2f34"
    readonly property color well: "#1a1a1a"
    readonly property color border: "#3f3f3f"
    // Crisp card edge so the centered panel stands off any wallpaper.
    readonly property color surfaceBorder: "#57575d"
    readonly property color ink: "#ffffff"
    readonly property color muted: "#a6a6ad"
    readonly property color accent: "#60cdff"
    readonly property color inkOnAccent: "#0b2436"
    readonly property color success: "#6ccb5f"
    readonly property color danger: "#ff99a4"
    // Free-tier badge (the recommended no-cost path).
    readonly property color freeTag: "#6ccb5f"

    readonly property int animMs: 150
    readonly property int surfaceRadius: 12
    readonly property int cardRadius: 8

    readonly property int expandedW: 460
    readonly property int expandedH: 600
}
