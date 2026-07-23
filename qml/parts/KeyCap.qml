import QtQuick
import AppTheme 1.0

/* A keyboard hint. Tells the truth: every cap shown has a real Shortcut. */
Rectangle {
    id: root
    property alias text: label.text

    implicitWidth: Math.max(18, label.implicitWidth + Theme.s2)
    implicitHeight: 18
    radius: 4
    color: "transparent"
    border.width: 1
    border.color: Theme.line

    Text {
        id: label
        anchors.centerIn: parent
        color: Theme.ink3
        font.family: Theme.fontMono
        font.pixelSize: Theme.sizeMicro
        renderType: Text.NativeRendering
    }
}
