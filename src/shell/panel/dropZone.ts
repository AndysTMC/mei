/**
 * Dropping files or text from other apps on Mei's panel button (decision 0027).
 *
 * The Shell sees a Wayland drag pass over its actors (Meta.Dnd, through Main.xdndHandler) but never
 * gets its data, and a modal grab in the middle of a drag (Mei's popup opening) strands the drag. So
 * while a drag is over the button, a window of Mei's own (shell/dropWindow.ts) sits under it and takes
 * the drop. The button and the panel stop being pickable meanwhile, so the drag reaches the window
 * beneath them; the person sees only the button's highlight. The window is a dock (no focus, not in
 * the window list); its process starts when a drag begins and leaves when drags stop.
 *
 * SPDX-License-Identifier: GPL-3.0-only
 */

import type Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Meta from 'gi://Meta';
import type St from 'gi://St';
import * as DND from 'resource:///org/gnome/shell/ui/dnd.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

import { decodeDrop, MAX_DROP_LINE_BYTES, type Drop } from '../../domain/state/attachment.js';
import { Logger, Tag } from '../../client/glib/logger.js';

/** The drop arrives a few ms after the release (measured: 3–5 ms); past this there was none. */
const DROP_WAIT_MS = 1500;
/** The window's process stays this long after a drag, so the next drag finds it ready. */
const IDLE_EXIT_S = 120;
/** Once the window covers the button, the drag may wander this far before it has left. */
const SLACK_PX = 4;
/** Pre-warm the drop window only once a drag actually approaches Mei's button (EGO-102). */
const APPROACH_PX = 96;
/** Upper bound on queued stdin commands to a stalled drop helper. */
const MAX_PENDING_COMMANDS = 16;

interface Rect { x: number; y: number; width: number; height: number }

type State = 'idle' | 'dragging' | 'over' | 'dropping';

/** The drop window's process, started through Mutter so its window is known to be Mei's. */
class DropWindowProcess {
    readonly client: Meta.WaylandClient;
    private readonly _process: Gio.Subprocess;
    private _stdin: Gio.OutputStream | null;
    private readonly _stdout: Gio.InputStream;
    private readonly _readCancel = new Gio.Cancellable();
    private readonly _writeCancel = new Gio.Cancellable();
    private readonly _encoder = new TextEncoder();
    private readonly _decoder = new TextDecoder('utf-8');
    private _readChunks: Uint8Array[] = [];
    private _readBytes = 0;
    private _droppingOversizedLine = false;
    private readonly _pending: string[] = [];
    private _writing = false;
    private _closing = false;
    private _closeAfterWrite = false;
    private _exited = false;
    private _killTimeout = 0;

    constructor(script: string, onDrop: (drop: Drop) => void, onGone: () => void) {
        const launcher = new Gio.SubprocessLauncher({ flags: Gio.SubprocessFlags.STDIN_PIPE | Gio.SubprocessFlags.STDOUT_PIPE });
        launcher.setenv('GSK_RENDERER', 'cairo', true);
        this.client = Meta.WaylandClient.new_subprocess(global.context, launcher, ['gjs', '-m', script]);
        this._process = this.client.get_subprocess();
        this._stdin = this._process.get_stdin_pipe();
        this._stdout = this._process.get_stdout_pipe()!;
        this._process.wait_async(null, (_proc, res) => {
            try {
                this._process.wait_finish(res);
            } catch {
                // Process already reaped or terminated.
            }
            this._exited = true;
            this._clearKillTimeout();
            this._pending.length = 0;
            this._writeCancel.cancel();
            this._closeStdin();
        });
        this.client.connect('client-destroyed', () => {
            this._clearKillTimeout();
            onGone();
        });
        this._read(onDrop);
    }

    private _clearKillTimeout(): void {
        if (this._killTimeout) {
            GLib.source_remove(this._killTimeout);
            this._killTimeout = 0;
        }
    }

    private _read(onDrop: (drop: Drop) => void): void {
        // Bounded chunked reader so an oversized stdout frame cannot allocate unbounded memory (PERF-104).
        this._stdout.read_bytes_async(64 * 1024, GLib.PRIORITY_DEFAULT, this._readCancel, (_s, res) => {
            let chunk: Uint8Array;
            try {
                chunk = this._stdout.read_bytes_finish(res).toArray();
            } catch {
                return; // cancelled, or the process went away (client-destroyed says so)
            }
            if (chunk.length === 0) return;
            this._consumeStdoutChunk(chunk, onDrop);
            this._read(onDrop);
        });
    }

    private _consumeStdoutChunk(chunk: Uint8Array, onDrop: (drop: Drop) => void): void {
        let start = 0;
        for (let i = 0; i < chunk.length; i++) {
            if (chunk[i] !== 0x0a) continue; // '\n'
            const slice = chunk.subarray(start, i);
            start = i + 1;
            if (this._droppingOversizedLine) {
                this._droppingOversizedLine = false;
                this._readChunks = [];
                this._readBytes = 0;
                continue;
            }
            if (this._readBytes + slice.length > MAX_DROP_LINE_BYTES) {
                Logger.warn(Tag.UI, 'Ignored oversized line from drop window');
                this._readChunks = [];
                this._readBytes = 0;
                continue;
            }
            this._readChunks.push(slice);
            this._readBytes += slice.length;
            const joined = new Uint8Array(this._readBytes);
            let offset = 0;
            for (const part of this._readChunks) {
                joined.set(part, offset);
                offset += part.length;
            }
            this._readChunks = [];
            this._readBytes = 0;
            const line = this._decoder.decode(joined);
            const drop = decodeDrop(line);
            if (drop) onDrop(drop);
            else Logger.warn(Tag.UI, 'The drop window sent something that isn’t a drop; ignored');
        }
        if (start < chunk.length) {
            const tail = chunk.subarray(start);
            if (!this._droppingOversizedLine) {
                if (this._readBytes + tail.length > MAX_DROP_LINE_BYTES) {
                    Logger.warn(Tag.UI, 'Ignored oversized line from drop window');
                    this._droppingOversizedLine = true;
                    this._readChunks = [];
                    this._readBytes = 0;
                } else {
                    this._readChunks.push(tail);
                    this._readBytes += tail.length;
                }
            }
        }
    }

    send(command: string): void {
        if (this._closing || this._exited || !this._stdin) return;
        if (this._pending.length >= MAX_PENDING_COMMANDS) this._pending.shift();
        this._pending.push(command);
        this._pumpWrite();
    }

    private _pumpWrite(): void {
        if (this._writing) return;
        const stdin = this._stdin;
        if (!stdin || this._exited) {
            this._pending.length = 0;
            return;
        }
        const next = this._pending.shift();
        if (next === undefined) {
            if (this._closeAfterWrite) this._closeStdin();
            return;
        }
        this._writing = true;
        this._writeChunk(stdin, next, this._encoder.encode(`${next}\n`));
    }

    private _writeChunk(stdin: Gio.OutputStream, command: string, remaining: Uint8Array): void {
        if (this._exited || this._stdin !== stdin) {
            this._writing = false;
            return;
        }
        stdin.write_bytes_async(new GLib.Bytes(remaining), GLib.PRIORITY_DEFAULT, this._writeCancel, (_s, res) => {
            try {
                const written = stdin.write_bytes_finish(res);
                if (written <= 0) throw new Error('short write on drop helper pipe');
                if (written < remaining.length) {
                    this._writeChunk(stdin, command, remaining.subarray(written));
                    return;
                }
                this._writing = false;
                this._pumpWrite();
            } catch (e) {
                this._writing = false;
                this._pending.length = 0;
                if (!this._writeCancel.is_cancelled() && !this._exited)
                    Logger.warn(Tag.UI, `The drop window didn’t take “${command}”: ${(e as Error).message}`);
                if (this._closeAfterWrite) this._closeStdin();
            }
        });
    }

    private _closeStdin(): void {
        const stdin = this._stdin;
        if (!stdin) return;
        this._stdin = null;
        stdin.close_async(GLib.PRIORITY_DEFAULT, null, (_s, res) => {
            try {
                stdin.close_finish(res);
            } catch {
                // Already closed or peer exited.
            }
        });
    }

    quit(immediate = false): void {
        this._readCancel.cancel();
        this._clearKillTimeout();
        if (immediate) {
            this._closing = true;
            this._closeAfterWrite = false;
            this._pending.length = 0;
            this._writeCancel.cancel();
            this._closeStdin();
            if (!this._exited) this._process.force_exit();
            return;
        }
        if (!this._closing && !this._exited && this._stdin) {
            this._pending.push('quit');
            this._closing = true;
            this._closeAfterWrite = true;
            this._pumpWrite();
        } else {
            this._closing = true;
            this._closeStdin();
        }
        // It quits on "quit" or when its stdin closes; if it hangs, cancel pending writes and force exit.
        this._killTimeout = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, 2, () => {
            this._killTimeout = 0;
            this._pending.length = 0;
            this._writeCancel.cancel();
            this._closeStdin();
            if (!this._exited) this._process.force_exit();
            return GLib.SOURCE_REMOVE;
        });
    }
}

export class DropZone {
    /** Called with what was dropped on the button. */
    onDrop: ((drop: Drop) => void) | null = null;

    private _state: State = 'idle';
    private _process: DropWindowProcess | null = null;
    private readonly _exiting = new Set<DropWindowProcess>();
    private _rect: Rect | null = null;
    /** Actors made unpickable while the window sits under them, with what they were. */
    private _unpicked: [Clutter.Actor, boolean][] = [];
    private _dropTimeout = 0;
    private _idleTimeout = 0;
    private _destroyed = false;
    private readonly _monitor: DND.DragMonitor = { dragMotion: event => this._onMotion(event) };
    private _windowCreated: number;

    constructor(private readonly _anchor: St.Widget, private readonly _script: string) {
        Main.xdndHandler.connectObject('drag-begin', () => this._onBegin(), 'drag-end', () => this._onEnd(), this);
        this._windowCreated = global.display.connect('window-created', (_d: Meta.Display, w: Meta.Window) =>
            this._onWindowCreated(w));
    }

    /** Where the drop zone is, and where the button is; for the dev-build test hooks. */
    get debugState(): { state: State; button: Rect | null } {
        return { state: this._state, button: this._anchor.mapped ? actorRect(this._anchor) : null };
    }

    destroy(): void {
        if (this._destroyed) return;
        this._destroyed = true;
        Main.xdndHandler.disconnectObject(this);
        if (this._windowCreated) {
            global.display.disconnect(this._windowCreated);
            this._windowCreated = 0;
        }
        if (this._state !== 'idle') DND.removeDragMonitor(this._monitor);
        if (this._dropTimeout) {
            GLib.source_remove(this._dropTimeout);
            this._dropTimeout = 0;
        }
        this._clearIdle();
        this._hide();
        this._state = 'idle';
        for (const proc of this._exiting) proc.quit(true);
        this._exiting.clear();
        this._process?.quit(true);
        this._process = null;
    }

    private _onBegin(): void {
        if (this._state === 'dropping') this._finish();
        if (this._state !== 'idle') return;
        this._state = 'dragging';
        this._clearIdle();
        DND.addDragMonitor(this._monitor);
    }

    /** Launch the drop window helper lazily only when a drag nears Mei's button, never on unrelated drags (EGO-102). */
    private _ensureProcess(): boolean {
        if (this._process) return true;
        try {
            const proc = new DropWindowProcess(this._script, drop => this._onDropped(drop), () => {
                this._exiting.delete(proc);
                if (this._process === proc) this._onGone();
            });
            this._process = proc;
            return true;
        } catch (e) {
            Logger.warn(Tag.UI, `Drop window helper couldn't start: ${(e as Error).message}`);
            return false;
        }
    }

    private _onMotion(event: DND.DragEvent): DND.DragMotionResult {
        if (event.source !== Main.xdndHandler) return DND.DragMotionResult.CONTINUE;
        const button = this._anchor.mapped ? actorRect(this._anchor) : null;
        if (this._state === 'dragging' && button) {
            if (!this._process && inside(button, event.x, event.y, APPROACH_PX)) this._ensureProcess();
            if (inside(button, event.x, event.y, 0)) this._enter(button);
        } else if (this._state === 'over' && !(this._rect && inside(this._rect, event.x, event.y, SLACK_PX))) {
            this._leave();
        }
        return DND.DragMotionResult.CONTINUE;
    }

    /** The drag reached the button: highlight it and put the window under it. */
    private _enter(button: Rect): void {
        if (!this._ensureProcess()) return;
        this._state = 'over';
        this._rect = button;
        this._anchor.add_style_class_name('drop-target');
        this._unpick();
        this._process?.send(`show ${button.width} ${button.height}`);
    }

    private _leave(): void {
        this._state = 'dragging';
        this._hide();
    }

    /** The release ends the drag before the drop's data is read: keep the window until it has it. */
    private _onEnd(): void {
        DND.removeDragMonitor(this._monitor);
        if (this._state !== 'over') {
            this._finish();
            return;
        }
        this._state = 'dropping';
        this._dropTimeout = GLib.timeout_add(GLib.PRIORITY_DEFAULT, DROP_WAIT_MS, () => {
            this._dropTimeout = 0;
            this._finish();
            return GLib.SOURCE_REMOVE;
        });
    }

    private _onDropped(drop: Drop): void {
        if (this._state !== 'dropping' && this._state !== 'over') return; // a drop Mei didn't offer to take
        this._finish();
        this.onDrop?.(drop);
    }

    private _finish(): void {
        if (this._dropTimeout) GLib.source_remove(this._dropTimeout);
        this._dropTimeout = 0;
        this._hide();
        this._state = 'idle';
        this._clearIdle();
        this._idleTimeout = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, IDLE_EXIT_S, () => {
            this._idleTimeout = 0;
            const proc = this._process;
            this._process = null;
            if (proc) {
                this._exiting.add(proc);
                proc.quit(false);
            }
            return GLib.SOURCE_REMOVE;
        });
    }

    private _hide(): void {
        if (this._rect) this._process?.send('hide');
        this._rect = null;
        this._anchor.remove_style_class_name('drop-target');
        this._repick();
    }

    private _onGone(): void {
        this._process = null;
        if (this._dropTimeout) {
            GLib.source_remove(this._dropTimeout);
            this._dropTimeout = 0;
        }
        if (this._state === 'over' || this._state === 'dropping') {
            Logger.warn(Tag.UI, 'The drop window went away during a drag');
            this._state = this._state === 'dropping' ? 'idle' : 'dragging';
            this._hide();
        }
    }

    private _clearIdle(): void {
        if (this._idleTimeout) GLib.source_remove(this._idleTimeout);
        this._idleTimeout = 0;
    }

    /** The button and every reactive actor holding it, up to the Shell's UI group, let the drag through. */
    private _unpick(): void {
        if (this._unpicked.length) return;
        for (let a: Clutter.Actor | null = this._anchor; a && a !== Main.layoutManager.uiGroup; a = a.get_parent()) {
            if (!a.reactive) continue;
            this._unpicked.push([a, a.reactive]);
            a.reactive = false;
        }
    }

    private _repick(): void {
        for (const [actor, reactive] of this._unpicked) actor.reactive = reactive;
        this._unpicked = [];
    }

    /** Mei's own window: a dock over the button (no focus, no work-area limits, not in the window list). */
    private _onWindowCreated(window: Meta.Window): void {
        if (!this._process?.client.owns_window(window)) return;
        window.set_type(Meta.WindowType.DOCK);
        window.hide_from_window_list();
        const shown = window.connect('shown', () => {
            window.disconnect(shown);
            if (!this._destroyed && this._rect) window.move_frame(false, this._rect.x, this._rect.y);
        });
    }
}

function actorRect(actor: Clutter.Actor): Rect {
    const [x, y] = actor.get_transformed_position();
    const [width, height] = actor.get_transformed_size();
    return { x: Math.round(x), y: Math.round(y), width: Math.round(width), height: Math.round(height) };
}

function inside(r: Rect, x: number, y: number, slack: number): boolean {
    return x >= r.x - slack && x < r.x + r.width + slack && y >= r.y - slack && y < r.y + r.height + slack;
}
