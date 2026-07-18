pragma Singleton
import QtQuick

QtObject {
    id: theme

    readonly property color bg: "#202020"
    readonly property color panel: "#2b2b2b"
    readonly property color well: "#1a1a1a"
    readonly property color border: "#3f3f3f"
    readonly property color ink: "#ffffff"
    readonly property color muted: "#9d9d9d"
    readonly property color accent: "#60cdff"
    readonly property color inkOnAccent: "#0b2436"
    readonly property color success: "#6ccb5f"
    readonly property color danger: "#ff99a4"

    readonly property int animMs: 150
    readonly property int surfaceRadius: 12
    readonly property int cardRadius: 8

    readonly property int expandedW: 420
    readonly property int expandedH: 560
    readonly property int pillW: 200
    readonly property int pillH: 48
    readonly property int screenMargin: 24
}
