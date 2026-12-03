/**
 * Minimal ambient declarations for Node's built-in test runner used by `tests/*.test.ts`,
 * keeping zero extra devDependencies while typechecking the full test suite.
 *
 * SPDX-License-Identifier: GPL-3.0-only
 */

declare module 'node:assert/strict' {
    interface Assert {
        (value: unknown, message?: string | Error): asserts value;
        ok(value: unknown, message?: string | Error): asserts value;
        equal<T>(actual: unknown, expected: T, message?: string | Error): asserts actual is T;
        notEqual(actual: unknown, expected: unknown, message?: string | Error): void;
        deepEqual<T>(actual: unknown, expected: T, message?: string | Error): asserts actual is T;
        notDeepEqual(actual: unknown, expected: unknown, message?: string | Error): void;
        match(value: string, regExp: RegExp, message?: string | Error): void;
        doesNotMatch(value: string, regExp: RegExp, message?: string | Error): void;
        throws(fn: () => unknown, error?: RegExp | ((err: unknown) => boolean) | object, message?: string | Error): void;
        rejects(
            fn: (() => Promise<unknown>) | Promise<unknown>,
            error?: RegExp | ((err: unknown) => boolean) | object,
            message?: string | Error
        ): Promise<void>;
        fail(message?: string | Error): never;
    }
    const assert: Assert;
    export default assert;
}

declare module 'node:test' {
    export default function test(name: string, fn: () => void | Promise<void>): void;
}

declare module 'node:fs' {
    export interface Dirent {
        name: string;
        isDirectory(): boolean;
        isFile(): boolean;
    }
    export function readFileSync(path: string | URL, encoding: 'utf8' | 'utf-8'): string;
    export function readFileSync(path: string | URL): Uint8Array;
    export function readdirSync(path: string | URL, options: { withFileTypes: true }): Dirent[];
}

declare module 'node:path' {
    export function dirname(p: string): string;
    export function join(...paths: string[]): string;
    export function relative(from: string, to: string): string;
    export function resolve(...paths: string[]): string;
}

declare module 'node:url' {
    export function fileURLToPath(url: string | URL): string;
}

declare const performance: { now(): number };
declare function structuredClone<T>(value: T): T;
