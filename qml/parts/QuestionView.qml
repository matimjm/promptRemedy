import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import AppTheme 1.0

/*
 * The primary composition: one repo-specific question, its options, and the
 * two things you can do about it.
 *
 * Payload shape (backend/orchestrator.py::_load_question_payload):
 *   kind "mcq" | item_id | question_id | prompt (<=160 chars) | category |
 *   multi_select | why_this_matters (<=120 chars) |
 *   options[] { option_id, label (<=60 chars), profile_tag }
 */
Item {
    id: root

    property var question: ({})
    property int ordinal: 0             // which question of this session
    property bool committed: false      // accent pulse after Confirm

    readonly property var options: (question && question.options) || []
    readonly property bool multi: !!(question && question.multi_select)
    readonly property bool canConfirm: selectedIds.length > 0
    property var selectedIds: []

    signal confirmed(string questionId, var optionIds)
    signal skipped(string questionId)

    implicitHeight: column.implicitHeight

    function questionId() {
        return (root.question
            && (root.question.question_id || root.question.item_id)) || ""
    }

    // A new question must never inherit the previous question's picks: stale
    // ids would let Confirm submit option_ids belonging to another question.
    onQuestionChanged: selectedIds = []

    function toggleIndex(i) {
        if (i < 0 || i >= root.options.length)
            return
        const id = root.options[i].option_id
        let next = root.selectedIds.slice()
        if (root.multi) {
            const at = next.indexOf(id)
            if (at >= 0)
                next.splice(at, 1)
            else
                next.push(id)
        } else {
            next = [id]
        }
        root.selectedIds = next
    }

    function confirm() {
        if (root.canConfirm)
            root.confirmed(root.questionId(), root.selectedIds)
    }

    function skip() {
        root.skipped(root.questionId())
    }

    ColumnLayout {
        id: column
        width: parent.width
        spacing: 0

        ColumnLayout {
            Layout.fillWidth: true
            Layout.margins: Theme.s5
            Layout.bottomMargin: Theme.s3
            spacing: 0

            // -- Eyebrow: what kind of question, and how far through ---------
            RowLayout {
                Layout.fillWidth: true
                spacing: Theme.s2

                Text {
                    text: String((root.question && root.question.category) || "")
                        .toUpperCase().replace(/_/g, " ")
                    visible: text.length > 0
                    color: Theme.accent
                    font.family: Theme.fontText
                    font.pixelSize: Theme.sizeMicro
                    font.bold: true
                    font.letterSpacing: 1.2
                    renderType: Text.NativeRendering
                }
                Item { Layout.fillWidth: true }
                // A bare ordinal reads as a stray digit. The queue length is
                // not on the payload, so this says which question you are on
                // without implying a total it cannot know.
                Text {
                    text: root.ordinal > 0 ? "QUESTION " + root.ordinal : ""
                    visible: text.length > 0
                    color: Theme.ink3
                    font.family: Theme.fontText
                    font.pixelSize: Theme.sizeMicro
                    font.letterSpacing: 1.2
                    renderType: Text.NativeRendering
                }
            }

            Item { Layout.preferredHeight: Theme.s3 }

            // -- The question -------------------------------------------------
            Text {
                Layout.fillWidth: true
                text: (root.question && root.question.prompt) || ""
                color: Theme.ink
                font.family: Theme.fontDisplay
                font.pixelSize: Theme.sizeDisplay
                lineHeight: 1.25
                wrapMode: Text.WordWrap
                renderType: Text.NativeRendering
            }

            Item {
                Layout.preferredHeight: Theme.s2
                visible: whyText.visible
            }

            // -- Why it matters: present, but never loud ----------------------
            Text {
                id: whyText
                Layout.fillWidth: true
                text: (root.question && root.question.why_this_matters) || ""
                visible: text.length > 0
                color: Theme.ink3
                font.family: Theme.fontText
                font.pixelSize: Theme.sizeCaption
                lineHeight: 1.3
                wrapMode: Text.WordWrap
                renderType: Text.NativeRendering
            }

            Item { Layout.preferredHeight: Theme.s4 }

            // -- Options ------------------------------------------------------
            ColumnLayout {
                Layout.fillWidth: true
                spacing: 2

                Repeater {
                    model: root.options
                    delegate: OptionRow {
                        required property var modelData
                        required property int index
                        label: modelData.label || ""
                        ordinal: index + 1
                        selected: root.selectedIds.indexOf(modelData.option_id) >= 0
                        onToggled: root.toggleIndex(index)
                    }
                }
            }

            Text {
                Layout.fillWidth: true
                Layout.topMargin: Theme.s2
                visible: root.multi
                text: "Pick as many as apply."
                color: Theme.ink3
                font.family: Theme.fontText
                font.pixelSize: Theme.sizeMicro
                renderType: Text.NativeRendering
            }
        }

        Rectangle {
            Layout.fillWidth: true
            Layout.preferredHeight: 1
            color: Theme.line
        }

        // -- Actions ---------------------------------------------------------
        RowLayout {
            Layout.fillWidth: true
            Layout.margins: Theme.s3
            Layout.leftMargin: Theme.s4
            Layout.rightMargin: Theme.s4
            spacing: Theme.s2

            Button {
                objectName: "skipButton"
                text: "Skip"
                flat: true
                onClicked: root.skip()
            }
            KeyCap { text: "S" }

            Item { Layout.fillWidth: true }

            Button {
                objectName: "confirmButton"
                text: "Confirm"
                highlighted: true
                enabled: root.canConfirm
                onClicked: root.confirm()
            }
        }
    }
}
