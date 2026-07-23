import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import AppTheme 1.0

/*
 * Spend ceilings.
 *
 * The budget gate drops every priced deployment while the monthly ceiling is
 * $0, so this is the only control that can make a paid BYOK key reachable at
 * all. The badge states which of those two worlds you are in, plainly.
 */
Item {
    id: root

    implicitHeight: column.implicitHeight

    function resetFields() {
        monthlyField.text = Number(bridge.budgetMonthlyUsd).toFixed(2)
        dailyField.text = String(Math.round(bridge.budgetDailyTokensK))
    }

    Component.onCompleted: root.resetFields()

    Connections {
        target: bridge
        function onBudgetMonthlyUsdChanged() { root.resetFields() }
    }

    ColumnLayout {
        id: column
        anchors.left: parent.left
        anchors.right: parent.right
        spacing: Theme.s2

        RowLayout {
            Layout.fillWidth: true
            spacing: Theme.s2

            Rectangle {
                Layout.preferredWidth: stateLabel.implicitWidth + Theme.s2
                Layout.preferredHeight: 16
                radius: 4
                color: bridge.budgetMonthlyUsd > 0 ? "transparent" : Theme.freeTag
                border.width: bridge.budgetMonthlyUsd > 0 ? 1 : 0
                border.color: Theme.line
                Text {
                    id: stateLabel
                    anchors.centerIn: parent
                    text: bridge.budgetMonthlyUsd > 0 ? "BILLING ENABLED" : "ZERO SPEND"
                    color: bridge.budgetMonthlyUsd > 0 ? Theme.ink3 : Theme.inkOnAccent
                    font.family: Theme.fontText
                    font.pixelSize: 9
                    font.bold: true
                    renderType: Text.NativeRendering
                }
            }
            Item { Layout.fillWidth: true }
        }

        Text {
            Layout.fillWidth: true
            text: "While the monthly ceiling is $0 the gateway removes every "
                + "priced deployment before it opens a socket, so paid keys stay "
                + "unreachable. Raise it only if you intend to be billed."
            color: Theme.ink3
            font.family: Theme.fontText
            font.pixelSize: Theme.sizeMicro
            wrapMode: Text.WordWrap
            lineHeight: 1.35
            renderType: Text.NativeRendering
        }

        RowLayout {
            Layout.fillWidth: true
            spacing: Theme.s2
            Text {
                Layout.fillWidth: true
                text: "Monthly ceiling (USD)"
                color: Theme.ink2
                font.family: Theme.fontText
                font.pixelSize: Theme.sizeCaption
                renderType: Text.NativeRendering
            }
            TextField {
                id: monthlyField
                Layout.preferredWidth: 96
                horizontalAlignment: TextInput.AlignRight
                inputMethodHints: Qt.ImhFormattedNumbersOnly
                validator: DoubleValidator {
                    bottom: 0.0
                    top: 1000.0
                    decimals: 2
                    notation: DoubleValidator.StandardNotation
                }
            }
        }

        RowLayout {
            Layout.fillWidth: true
            spacing: Theme.s2
            Text {
                Layout.fillWidth: true
                text: "Daily tokens (thousands)"
                color: Theme.ink2
                font.family: Theme.fontText
                font.pixelSize: Theme.sizeCaption
                renderType: Text.NativeRendering
            }
            TextField {
                id: dailyField
                Layout.preferredWidth: 96
                horizontalAlignment: TextInput.AlignRight
                inputMethodHints: Qt.ImhDigitsOnly
                validator: IntValidator { bottom: 0; top: 100000 }
            }
        }

        RowLayout {
            Layout.fillWidth: true
            spacing: Theme.s2
            Button {
                text: "Save limits"
                highlighted: true
                // Never drop this binding: an empty field parses as
                // Number('') === 0 and would silently reset the ceiling.
                enabled: monthlyField.acceptableInput && dailyField.acceptableInput
                onClicked: bridge.setBudgetLimits(
                    Number(monthlyField.text), Number(dailyField.text))
            }
            Button {
                text: "Reset"
                flat: true
                onClicked: root.resetFields()
            }
            Item { Layout.fillWidth: true }
        }
    }
}
