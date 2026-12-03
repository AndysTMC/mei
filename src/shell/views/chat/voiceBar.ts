/**
 * The Live bar (decision 0040): in Live, under the buttons, dots that follow how loud the person or
 * Mei is. The motion is voiceBarModel's; this draws it, in the popup's own text colour, only while
 * shown. With animations off in GNOME, the dots stay put and only brighten.
 *
 * SPDX-License-Identifier: GPL-3.0-only
 */

import Cairo from 'cairo';
import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import St from 'gi://St';

import { BAR_MAX, prefersReducedMotion, VoiceBarModel, type BarState, type Frame } from '../../../domain/state/voiceBarModel.js';

/** Room for the outline's 1px stroke, so the bar's edges line up with the buttons above. */
const MARGIN = 0.5;
const A11Y_INTERFACE_SCHEMA = 'org.gnome.desktop.a11y.interface';
const REDUCED_MOTION_KEY = 'reduced-motion';

function openA11ySettings(): Gio.Settings | null {
    const schema = Gio.SettingsSchemaSource.get_default()?.lookup(A11Y_INTERFACE_SCHEMA, true);
    if (!schema || !schema.has_key(REDUCED_MOTION_KEY)) return null;
    return new Gio.Settings({ schema_id: A11Y_INTERFACE_SCHEMA });
}

export class VoiceBar {
    readonly actor: St.DrawingArea;
    private _model: VoiceBarModel;
    private _timeline: Clutter.Timeline | null = null;
    private _frame: Frame | null = null;
    private readonly _stSettings = St.Settings.get();
    private readonly _a11ySettings: Gio.Settings | null;
    private _animSignal = 0;
    private _motionSignal = 0;

    constructor() {
        const scale = St.ThemeContext.get_for_stage(global.stage).scale_factor;
        this.actor = new St.DrawingArea({ style_class: 'mei-voice-bar', x_expand: true, height: (BAR_MAX + 2) * scale,
            visible: false, accessible_name: 'Listening' });
        this._a11ySettings = openA11ySettings();
        this._model = new VoiceBarModel(this._isReducedMotion());
        this._animSignal = this._stSettings.connect('notify::enable-animations', () => this._onMotionPreferenceChanged());
        if (this._a11ySettings) {
            this._motionSignal = this._a11ySettings.connect(`changed::${REDUCED_MOTION_KEY}`,
                () => this._onMotionPreferenceChanged());
        }
        this.actor.connect('repaint', () => this._draw());
        this.actor.connect('notify::mapped', () => this._sync());
        this.actor.connect('notify::width', () => {
            if (this._model.still && this.actor.visible && this.actor.mapped) this._renderStatic();
        });
        this.actor.connect('destroy', () => this._destroy());
    }

    /** What voice is doing; the accessible name says it in words. */
    setState(state: BarState, label: string): void {
        this._model.setState(state);
        this.actor.accessible_name = label;
        if (this._model.still && this.actor.visible && this.actor.mapped) this._renderStatic();
    }

    show(visible: boolean): void {
        // Shown again: the motion starts over, in the state voice is in now.
        if (visible && !this.actor.visible)
            this._model = new VoiceBarModel(this._isReducedMotion(), this._model.state);
        this.actor.visible = visible;
        this._sync();
    }

    /** How loud, every `stepMs`, from the runtime (`voice.level`). */
    push(source: 'mic' | 'mei', levels: number[], stepMs: number): void {
        if (this._model.still) return;
        this._model.push(source, levels, stepMs, GLib.get_monotonic_time() / 1000);
    }

    private _isReducedMotion(): boolean {
        const reduced = this._a11ySettings ? this._a11ySettings.get_string(REDUCED_MOTION_KEY) : null;
        return prefersReducedMotion(this._stSettings.enable_animations, reduced);
    }

    private _onMotionPreferenceChanged(): void {
        this._model.setStill(this._isReducedMotion());
        this._sync();
    }

    private _sync(): void {
        if (this.actor.visible && this.actor.mapped) {
            const scale = St.ThemeContext.get_for_stage(global.stage).scale_factor;
            this.actor.height = (BAR_MAX + 2) * scale;
            if (this._model.still) {
                this._stop();
                this._renderStatic();
            } else {
                this._start();
            }
        } else {
            this._stop();
        }
    }

    private _renderStatic(): void {
        const scale = St.ThemeContext.get_for_stage(global.stage).scale_factor;
        const width = Math.max(0, this.actor.width / scale - 2 * MARGIN);
        if (width <= 0) return;
        this._frame = this._model.staticFrame(width);
        this.actor.queue_repaint();
    }

    private _start(): void {
        if (this._timeline) return;
        this._timeline = new Clutter.Timeline({ actor: this.actor, duration: 1000, repeat_count: -1 });
        this._timeline.connect('new-frame', () => {
            const scale = St.ThemeContext.get_for_stage(global.stage).scale_factor;
            // The allocation: the surface's size is only known while painting (0 here).
            this._frame = this._model.frame(GLib.get_monotonic_time() / 1000, Math.max(0, this.actor.width / scale - 2 * MARGIN));
            this.actor.queue_repaint();
        });
        this._timeline.start();
    }

    private _stop(): void {
        this._timeline?.stop();
        this._timeline = null;
    }

    private _destroy(): void {
        this._stop();
        if (this._animSignal) {
            this._stSettings.disconnect(this._animSignal);
            this._animSignal = 0;
        }
        if (this._motionSignal && this._a11ySettings) {
            this._a11ySettings.disconnect(this._motionSignal);
            this._motionSignal = 0;
        }
    }

    private _draw(): void {
        const frame = this._frame;
        const cr = this.actor.get_context();
        const [surfaceWidth, surfaceHeight] = this.actor.get_surface_size();
        const scale = St.ThemeContext.get_for_stage(global.stage).scale_factor;
        const width = surfaceWidth / scale;
        const height = surfaceHeight / scale;
        if (frame) {
            cr.scale(scale, scale);
            const fg = this.actor.get_theme_node().get_foreground_color();
            const [r, g, b] = [fg.red / 255, fg.green / 255, fg.blue / 255];
            // On half pixels, so the 1px outline is crisp rather than spread over two rows.
            const top = Math.round((height - frame.height) / 2) + MARGIN;
            pill(cr, MARGIN, top, width - 2 * MARGIN, frame.height - 2 * MARGIN);
            // Outlined while the person talks or Mei thinks; filled, its dots cut out, while Mei speaks.
            cr.setSourceRGBA(r, g, b, 0.28 * (1 - frame.filled));
            cr.setLineWidth(1);
            cr.strokePreserve();
            cr.setSourceRGBA(r, g, b, 0.92 * frame.filled);
            cr.fill();
            for (const dot of frame.dots) {
                const x = MARGIN + dot.x - dot.width / 2;
                const y = height / 2 - dot.height / 2;
                pill(cr, x, y, dot.width, dot.height);
                cr.setOperator(Cairo.Operator.OVER);
                cr.setSourceRGBA(r, g, b, dot.alpha * (1 - frame.filled));
                cr.fillPreserve();
                cr.setOperator(Cairo.Operator.DEST_OUT);
                cr.setSourceRGBA(0, 0, 0, dot.alpha * frame.filled);
                cr.fill();
            }
        }
        cr.$dispose();
    }
}

/** A capsule: a rectangle whose short sides are half circles. */
function pill(cr: Cairo.Context, x: number, y: number, w: number, h: number): void {
    const r = Math.min(w, h) / 2;
    cr.newPath();
    cr.arc(x + w - r, y + r, r, -Math.PI / 2, 0);
    cr.arc(x + w - r, y + h - r, r, 0, Math.PI / 2);
    cr.arc(x + r, y + h - r, r, Math.PI / 2, Math.PI);
    cr.arc(x + r, y + r, r, Math.PI, 1.5 * Math.PI);
    cr.closePath();
}
