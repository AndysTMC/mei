/**
 * Shell-side connection to the Mei runtime over the session bus (ADR 0003).
 *
 * The first call D-Bus-activates the runtime. `Attach(after_seq)` resumes from the projection's
 * cursor; events that arrive while attaching are buffered and handed over after the reply, and
 * the projection drops anything it already has. When the runtime goes away we re-attach, which
 * also restarts it.
 *
 * SPDX-License-Identifier: GPL-3.0-only
 */

import Gio from 'gi://Gio';
import GLib from 'gi://GLib';

import { Logger, Tag } from '../glib/logger.js';
import { UiTimings } from '../../domain/contracts/constants.js';
import type { ConnectionStatus, Disposable, TransportCallOptions } from '../../domain/contracts/interfaces.js';
import {
    BUS_NAME,
    ERROR_PREFIX,
    INTERFACE,
    KNOWN_EVENTS,
    OBJECT_PATH,
    PROTOCOL_VERSION,
    type AttachReply,
    type Envelope,
    type HelloReply,
} from '../../domain/contracts/protocol.js';

export type { ConnectionStatus };

const CALL_TIMEOUT_MS = UiTimings.CALL_TIMEOUT_MS;

export interface CallOptions extends TransportCallOptions {
    flags?: Gio.DBusCallFlags;
}
const RECONNECT_FAST_MS = UiTimings.RECONNECT_FAST_MS;
const RECONNECT_SLOW_MS = UiTimings.RECONNECT_SLOW_MS;

export class RuntimeError extends Error {
    constructor(readonly code: string, message: string) {
        super(message);
    }
}

export class RuntimeClient implements Disposable {
    onEvent: ((event: Envelope) => void) | null = null;
    onAttached: ((reply: AttachReply, hello: HelloReply) => void) | null = null;
    onStatus: ((status: ConnectionStatus, detail?: string) => void) | null = null;

    private _subscription = 0;
    private _watch = 0;
    private _seenOwner = false;
    private _retryId = 0;
    private _attaching = false;
    private _buffer: Envelope[] = [];
    private _generation = 0;
    private _started = false;
    private _destroyed = false;
    private _owner: string | null = null;
    private _cancellable: Gio.Cancellable | null = null;
    private readonly _inFlight = new Set<(error: RuntimeError) => void>();
    /** Why this runtime can't be used (an event this extension doesn't know but must), until the next attach. */
    private _incompatible: string | null = null;

    /** `_bridge`: the Shell bridge's object path, offered in Hello; empty for clients without one. */
    constructor(private readonly _cursor: () => number, private readonly _bridge = '') {}

    /** The runtime's current unique bus name, while it is running. */
    get owner(): string | null {
        return this._owner;
    }

    start(): void {
        if (this._started || this._destroyed) return;
        this._started = true;
        this._cancellable = new Gio.Cancellable();
        this._subscription = Gio.DBus.session.signal_subscribe(
            BUS_NAME, INTERFACE, 'Event', OBJECT_PATH, null, Gio.DBusSignalFlags.NONE,
            (_conn, _sender, _path, _iface, _signal, params) => this._onSignal(params));
        this._watch = Gio.bus_watch_name(
            Gio.BusType.SESSION, BUS_NAME, Gio.BusNameWatcherFlags.NONE,
            (_conn, _name, owner) => {
                this._seenOwner = true;
                this._owner = owner;
            },
            () => {
                this._owner = null;
                this._onVanished();
            });
        void this._connect();
    }

    destroy(): void {
        this._destroyed = true;
        this._started = false;
        this._generation++;
        this._cancellable?.cancel();
        this._cancellable = null;
        if (this._subscription) Gio.DBus.session.signal_unsubscribe(this._subscription);
        if (this._watch) Gio.bus_unwatch_name(this._watch);
        if (this._retryId) GLib.source_remove(this._retryId);
        this._subscription = this._watch = this._retryId = 0;
        this._buffer = [];
        for (const reject of [...this._inFlight]) reject(new RuntimeError('Cancelled', 'runtime client closed'));
        this._inFlight.clear();
        // Tell the runtime to stop sending us events; never start it just to say goodbye. If it
        // isn't running there is nothing to detach from, so a failure only matters for debugging.
        Gio.DBus.session.call(
            BUS_NAME, OBJECT_PATH, INTERFACE, 'Detach', new GLib.Variant('(s)', ['{}']),
            new GLib.VariantType('(s)'), Gio.DBusCallFlags.NO_AUTO_START, CALL_TIMEOUT_MS, null,
            (conn, res) => {
                try {
                    conn!.call_finish(res);
                } catch (e) {
                    Logger.debug(Tag.Extension, `Detach: ${(e as Error).message}`);
                }
            });
    }

    /** Re-attach from the current cursor, e.g. after the projection saw a gap. */
    reattach(): void {
        void this._connect();
    }

    call<T>(method: string, args: object = {}, opts: CallOptions = {}): Promise<T> {
        if (this._destroyed) return Promise.reject(new RuntimeError('Cancelled', 'runtime client closed'));
        return new Promise((resolve, reject) => {
            const fail = (error: RuntimeError): void => {
                this._inFlight.delete(fail);
                reject(error);
            };
            this._inFlight.add(fail);
            Gio.DBus.session.call(
                BUS_NAME, OBJECT_PATH, INTERFACE, method, new GLib.Variant('(s)', [JSON.stringify(args)]),
                new GLib.VariantType('(s)'), opts.flags ?? Gio.DBusCallFlags.NONE, opts.timeoutMs ?? CALL_TIMEOUT_MS,
                this._cancellable,
                (conn, res) => {
                    if (!this._inFlight.delete(fail) || this._destroyed) return;
                    try {
                        const reply = conn!.call_finish(res).deepUnpack() as [string];
                        resolve(JSON.parse(reply[0]) as T);
                    } catch (e) {
                        reject(toRuntimeError(e));
                    }
                });
        });
    }

    private async _connect(): Promise<void> {
        if (this._destroyed) return;
        if (this._retryId) {
            GLib.source_remove(this._retryId);
            this._retryId = 0;
        }
        const generation = ++this._generation;
        this._attaching = true;
        this._buffer = [];
        this._incompatible = null;
        this.onStatus?.('connecting');
        let hello: HelloReply;
        let reply: AttachReply;
        try {
            hello = await this.call<HelloReply>('Hello', {
                client: { kind: 'shell', version: '1' },
                protocol: PROTOCOL_VERSION,
                ...(this._bridge ? { bridge: this._bridge } : {}),
            });
            if (generation !== this._generation) return;
            reply = await this.call<AttachReply>('Attach', { scope: 'all', after_seq: this._cursor() });
            if (generation !== this._generation) return;
        } catch (e) {
            if (generation !== this._generation) return;
            this._attaching = false;
            const err = e as RuntimeError;
            if (err.code === 'Unsupported') {
                this.onStatus?.('incompatible', err.message);
            } else if (err.code === 'ServiceUnknown') {
                this.onStatus?.('unavailable', "The Mei runtime isn't installed for this user.");
                this._scheduleReconnect(RECONNECT_SLOW_MS);
            } else {
                Logger.warn(Tag.Extension, `Runtime connection failed: ${err.message}`);
                this.onStatus?.('unavailable', err.message);
                this._scheduleReconnect(RECONNECT_SLOW_MS);
            }
            return;
        }
        this._attaching = false;
        // Replayed events pass the same check as live ones, and either stops the connection.
        for (const event of reply.events ?? []) this._check(event);
        if (this._incompatible) {
            this._buffer = [];
            this.onStatus?.('incompatible', this._incompatible);
            return;
        }
        // Isolate subscriber callbacks from transport error handling so UI errors never trigger reconnect loops (CR-H08).
        try {
            this.onAttached?.(reply, hello);
        } catch (e) {
            Logger.error(Tag.Extension, 'Runtime onAttached handler failed', e);
        }
        const buffered = this._buffer;
        this._buffer = [];
        for (const event of buffered) this._dispatchEvent(event);
        this.onStatus?.('connected');
    }

    private _dispatchEvent(event: Envelope): void {
        try {
            this.onEvent?.(event);
        } catch (e) {
            Logger.error(Tag.Extension, `Runtime event handler failed (${event.type})`, e);
        }
    }

    private _onSignal(params: GLib.Variant): void {
        let event: Envelope;
        try {
            event = JSON.parse((params.deepUnpack() as [string])[0]) as Envelope;
        } catch (e) {
            Logger.warn(Tag.Extension, `Ignoring malformed runtime event: ${e}`);
            return;
        }
        const was = this._incompatible;
        if (!this._check(event)) {
            if (!was && !this._attaching) this.onStatus?.('incompatible', this._incompatible!);
            return;
        }
        // Any other event a newer runtime sends goes on: the projection skips it but counts its seq, so
        // the next one isn't taken for a gap (which used to cost a re-attach each time).
        if (this._attaching) {
            this._buffer.push(event);
            return;
        }
        this._dispatchEvent(event);
    }

    /** False once an event this extension doesn't know is marked required: nothing more is applied
     * until a fresh attach, and the status says to update Mei. */
    private _check(event: Envelope): boolean {
        if (!this._incompatible && !KNOWN_EVENTS.has(event.type) && event.required)
            this._incompatible = `Unknown required event ${event.type}; update Mei.`;
        return this._incompatible === null;
    }

    private _onVanished(): void {
        // bus_watch_name reports "vanished" at once if the runtime isn't running yet; the Hello call
        // starts it. Only a name we've seen owned and then lost means the runtime went away.
        if (!this._seenOwner || this._destroyed) return;
        this._seenOwner = false;
        this.onStatus?.('connecting');
        this._scheduleReconnect(RECONNECT_FAST_MS);
    }

    private _scheduleReconnect(delayMs: number): void {
        if (this._retryId || this._destroyed) return;
        this._retryId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, delayMs, () => {
            this._retryId = 0;
            void this._connect();
            return GLib.SOURCE_REMOVE;
        });
    }
}

function toRuntimeError(error: unknown): RuntimeError {
    if (error instanceof GLib.Error) {
        const remote = Gio.DBusError.get_remote_error(error);
        Gio.DBusError.strip_remote_error(error);
        if (remote?.startsWith(ERROR_PREFIX)) return new RuntimeError(remote.slice(ERROR_PREFIX.length), error.message);
        if (remote === 'org.freedesktop.DBus.Error.ServiceUnknown') return new RuntimeError('ServiceUnknown', error.message);
        return new RuntimeError(remote ?? 'Transport', error.message);
    }
    return new RuntimeError('Unknown', error instanceof Error ? error.message : String(error));
}
