/**
 * Structured logger for Mei's Shell and preferences code.
 *
 * Writes to the journal through console only: the extension keeps no files of its own (the
 * runtime keeps the logs the popup shows). `__DEV__` (injected by esbuild) enables DEBUG output
 * and stack traces. Everything is redacted first.
 *
 * Log format:  [Mei:LEVEL] [Tag] message
 *
 * SPDX-License-Identifier: GPL-3.0-only
 */

import { redactSensitiveText } from '../../domain/state/redaction.js';

export const enum LogLevel {
    DEBUG = 0,
    INFO  = 1,
    WARN  = 2,
    ERROR = 3,
}

export const Tag = {
    Extension: 'Extension',
    UI:        'UI',
    Theme:     'Theme',
    Indicator: 'Indicator',
    Prefs:     'Prefs',
} as const;

export type TagName = (typeof Tag)[keyof typeof Tag];

export class Logger {
    /** Minimum level to log. Set to DEBUG manually when diagnosing locally. */
    static minLevel: LogLevel = LogLevel.INFO;

    static debug(tag: TagName, msg: string): void {
        if (this.minLevel > LogLevel.DEBUG || typeof __DEV__ === 'undefined' || !__DEV__) return;
        console.log(`[Mei:DEBUG] [${tag}] ${redactSensitiveText(msg)}`);
    }

    static info(tag: TagName, msg: string): void {
        if (this.minLevel > LogLevel.INFO) return;
        console.log(`[Mei:INFO]  [${tag}] ${redactSensitiveText(msg)}`);
    }

    static warn(tag: TagName, msg: string): void {
        if (this.minLevel > LogLevel.WARN) return;
        console.warn(`[Mei:WARN]  [${tag}] ${redactSensitiveText(msg)}`);
    }

    static error(tag: TagName, msg: string, err?: unknown): void {
        if (this.minLevel > LogLevel.ERROR) return;
        const suffix = err instanceof Error ? `: ${err.message}` : '';
        console.error(`[Mei:ERROR] [${tag}] ${redactSensitiveText(`${msg}${suffix}`)}`);
        if (typeof __DEV__ !== 'undefined' && __DEV__ && err instanceof Error && err.stack)
            console.error(redactSensitiveText(err.stack));
    }
}
