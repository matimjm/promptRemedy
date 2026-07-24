import QtQuick
import AppTheme 1.0

/* Transient confirmation: key stored, codebase brief updated, validation error. */
Rectangle {
    id: root

    property string message: ""
    property color tint: Theme.ink

    function show(text, color) {
        root.message = text
        root.tint = color
        root.visible = true
        life.restart()
    }

    width: label.implicitWidth + Theme.s5
    height: 30
    radius: Theme.radiusControl
    color: Theme.raised
    border.width: 1
    border.color: Theme.line
    visible: false
    opacity: visible ? 1 : 0

    Behavior on opacity {
        NumberAnimation { duration: Theme.durBase; easing.type: Theme.easing }
    }

    Text {
        id: label
        anchors.centerIn: parent
        text: root.message
        color: root.tint
        font.family: Theme.fontText
        font.pixelSize: Theme.sizeCaption
        renderType: Text.NativeRendering
    }

    Timer {
        id: life
        interval: 2600
        onTriggered: root.visible = false
    }
}
