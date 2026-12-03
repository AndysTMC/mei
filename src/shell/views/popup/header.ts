/**
 * The popup's top bar. Compact mode shows Clear; expanded mode shows New chat and History instead.
 *
 * SPDX-License-Identifier: GPL-3.0-only
 */

import St from 'gi://St';

import { iconButton } from '../effects.js';

export interface HeaderActions {
    onClear(): void;
    onNewChat(): void;
    onHistory(): void;
    onToggleExpand(): void;
    onSettings(): void;
}

export class PopupHeader {
    readonly actor = new St.BoxLayout({ x_expand: true, style_class: 'mei-top-bar' });
    private readonly _clearBtn: St.Button;
    private readonly _newChatBtn: St.Button;
    private readonly _historyBtn: St.Button;
    private readonly _expandBtn: St.Button;
    private readonly _settingsBtn: St.Button;

    constructor(actions: HeaderActions) {
        this.actor.add_child(new St.Widget({ x_expand: true })); // pushes the actions to the right

        this._clearBtn = iconButton('edit-clear-all-symbolic', 'Clear current chat');
        this._clearBtn.connect('clicked', () => actions.onClear());
        this._newChatBtn = iconButton('document-edit-symbolic', 'Start new chat');
        this._newChatBtn.connect('clicked', () => actions.onNewChat());
        this._historyBtn = iconButton('document-open-recent-symbolic', 'Show chat history');
        this._historyBtn.connect('clicked', () => actions.onHistory());
        this._expandBtn = iconButton('view-fullscreen-symbolic', 'Expand chat');
        this._expandBtn.connect('clicked', () => actions.onToggleExpand());
        this._settingsBtn = iconButton('emblem-system-symbolic', 'Open Mei settings');
        this._settingsBtn.connect('clicked', () => actions.onSettings());
        for (const button of [this._clearBtn, this._newChatBtn, this._historyBtn, this._expandBtn, this._settingsBtn])
            this.actor.add_child(button);
        this.showModeButtons(false);
    }

    /** Which actions the mode offers. Changes at once when the mode toggles. */
    showModeButtons(expanded: boolean): void {
        this._clearBtn.visible = !expanded;
        this._newChatBtn.visible = expanded;
        this._historyBtn.visible = expanded;
    }

    /** The expand button's icon and name, updated once the content has faded out. */
    showExpandState(expanded: boolean): void {
        (this._expandBtn.child as St.Icon).icon_name = expanded ? 'view-restore-symbolic' : 'view-fullscreen-symbolic';
        this._expandBtn.accessible_name = expanded ? 'Collapse chat' : 'Expand chat';
    }
}
