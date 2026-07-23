import QtQuick
import QtQuick.Templates as T
import AppTheme 1.0

/* Popup rows (the routing-profile list). Same row language as an option row. */
T.ItemDelegate {
    id: control

    implicitWidth: contentItem.implicitWidth + leftPadding + rightPadding
    implicitHeight: 34
    leftPadding: Theme.s3
    rightPadding: Theme.s3

    font.family: Theme.fontText
    font.pixelSize: Theme.sizeCaption

    contentItem: Text {
        text: control.text
        font: control.font
        color: control.highlighted || control.down ? Theme.ink : Theme.ink2
        verticalAlignment: Text.AlignVCenter
        elide: Text.ElideRight
        renderType: Text.NativeRendering
    }

    background: Rectangle {
        radius: Theme.radiusChip
        color: control.highlighted || control.down ? Theme.raised : "transparent"
    }
}
