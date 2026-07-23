import QtQuick
import QtQuick.Layouts
import AppTheme 1.0

/*
 * The card's title band: identity, session control, window control.
 *
 * Chrome is deliberately quiet -- ink3 glyphs on no fill -- so it never
 * competes with the question below it. Icons are Segoe Fluent Icons codepoints
 * rather than emoji, which would render in colour and break the palette.
 */
Item {
    id: root

    property bool pinned: true
    property bool showEnd: false
    property bool settingsActive: false

    signal endRequested()
    signal pinToggled(bool value)
    signal settingsRequested()
    signal hideRequested()
    signal closeRequested()
    signal dragStarted()

    implicitHeight: 40

    component GlyphButton: Rectangle {
        id: btn
        required property string glyph
        property bool active: false
        property string tip: ""
        signal clicked()

        implicitWidth: 26
        implicitHeight: 26
        radius: Theme.radiusChip
        // Hover fills; `active` does NOT. The pin is on by default, and a
        // permanent chip in the title bar would make chrome the loudest thing
        // on a card whose whole job is to foreground one question. Active
        // state is carried by the glyph colour instead.
        color: mouse.containsMouse ? Theme.raised : "transparent"

        Behavior on color {
            ColorAnimation { duration: Theme.durFast; easing.type: Theme.easing }
        }

        Text {
            anchors.centerIn: parent
            text: btn.glyph
            font.family: Theme.fontIcon
            font.pixelSize: Theme.sizeMicro
            color: {
                if (btn.active)
                    return Theme.accent
                return mouse.containsMouse ? Theme.ink : Theme.ink3
            }
            renderType: Text.NativeRendering

            Behavior on color {
                ColorAnimation { duration: Theme.durFast; easing.type: Theme.easing }
            }
        }

        MouseArea {
            id: mouse
            anchors.fill: parent
            hoverEnabled: true
            onClicked: btn.clicked()
        }
    }

    RowLayout {
        anchors.fill: parent
        anchors.leftMargin: Theme.s5
        anchors.rightMargin: Theme.s2
        spacing: Theme.s2

        // Status dot: accent while a session is live, dim at rest.
        Rectangle {
            Layout.preferredWidth: 7
            Layout.preferredHeight: 7
            radius: 4
            color: root.showEnd ? Theme.accent : Theme.ink3

            Behavior on color {
                ColorAnimation { duration: Theme.durBase; easing.type: Theme.easing }
            }
        }

        Text {
            Layout.fillWidth: true
            text: "Wait-Time Optimizer"
            color: Theme.ink3
            font.family: Theme.fontText
            font.pixelSize: Theme.sizeCaption
            elide: Text.ElideRight
            renderType: Text.NativeRendering
        }

        Text {
            visible: root.showEnd
            text: "End"
            color: Theme.ink3
            font.family: Theme.fontText
            font.pixelSize: Theme.sizeCaption
            renderType: Text.NativeRendering
            leftPadding: Theme.s2
            rightPadding: Theme.s2

            MouseArea {
                anchors.fill: parent
                hoverEnabled: true
                onClicked: root.endRequested()
                onEntered: parent.color = Theme.ink
                onExited: parent.color = Theme.ink3
            }
        }

        // U+E718 Pinned / U+E77A Unpin
        GlyphButton {
            glyph: root.pinned ? "" : ""
            active: root.pinned
            onClicked: root.pinToggled(!root.pinned)
        }
        // U+E713 Settings
        GlyphButton {
            objectName: "settingsButton"
            glyph: ""
            active: root.settingsActive
            onClicked: root.settingsRequested()
        }
        // U+E921 ChromeMinimize
        GlyphButton {
            glyph: ""
            onClicked: root.hideRequested()
        }
        // U+E8BB ChromeClose
        GlyphButton {
            objectName: "closeButton"
            glyph: ""
            onClicked: root.closeRequested()
        }
    }

    // The whole band drags the window natively -- no geometry maths.
    DragHandler {
        target: null
        onActiveChanged: if (active) root.dragStarted()
    }
}
