import QtQuick
import QtQuick.Templates as T
import QtQuick.Window
import AppTheme 1.0

/* Routing-profile picker. Reads as a well, opens a flat hairline-bordered list. */
T.ComboBox {
    id: control

    implicitWidth: 200
    implicitHeight: Theme.controlHeight
    leftPadding: Theme.s3
    rightPadding: Theme.s5 + Theme.s3

    font.family: Theme.fontText
    font.pixelSize: Theme.sizeCaption

    delegate: ItemDelegate {
        required property var model
        required property int index
        width: ListView.view.width
        text: model[control.textRole] !== undefined
            ? model[control.textRole]
            : String(model)
        highlighted: control.highlightedIndex === index
    }

    contentItem: Text {
        text: control.displayText
        font: control.font
        color: Theme.ink
        verticalAlignment: Text.AlignVCenter
        elide: Text.ElideRight
        renderType: Text.NativeRendering
    }

    indicator: Text {
        x: control.width - width - Theme.s3
        y: (control.height - height) / 2
        // Segoe Fluent Icons "ChevronDown" (U+E70D). Written as an escape rather
        // than a literal private-use character so the source survives any
        // re-encoding of this file.
        text: ""
        font.family: Theme.fontIcon
        font.pixelSize: Theme.sizeMicro
        color: Theme.ink3
        renderType: Text.NativeRendering
    }

    background: Rectangle {
        radius: Theme.radiusControl
        color: Theme.raised
        border.width: 1
        border.color: control.activeFocus || control.down ? Theme.accent : Theme.line

        Behavior on border.color {
            ColorAnimation { duration: Theme.durFast; easing.type: Theme.easing }
        }
    }

    popup: T.Popup {
        y: control.height + Theme.s1
        width: control.width
        implicitHeight: Math.min(contentItem.implicitHeight + Theme.s2, 240)
        padding: Theme.s1

        contentItem: ListView {
            clip: true
            implicitHeight: contentHeight
            model: control.delegateModel
            currentIndex: control.highlightedIndex
            boundsBehavior: Flickable.StopAtBounds
            ScrollBar.vertical: ScrollBar {}
        }

        background: Rectangle {
            radius: Theme.radiusControl
            color: Theme.base
            border.width: 1
            border.color: Theme.line
        }
    }
}
