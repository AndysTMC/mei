/**
 * Frontend architectural invariants (checked on every `npm test` / `npm run check`):
 * - Zero package-level and file-level import cycles across `src/`.
 * - Strict 4-layer DAG (`{ shell, prefs } -> client -> domain`) with zero loose root `.ts` files in `src/`.
 * - `src/domain/` is 100% pure TypeScript (zero `gi://` or `resource://` imports).
 * - `src/client/` never imports UI toolkits (`gi://St`, `Clutter`, `Meta`, `Gtk`, `Adw`, `resource://`).
 * - `src/shell/` and `src/prefs/` never import each other.
 *
 * SPDX-License-Identifier: GPL-3.0-only
 */

import assert from 'node:assert/strict';
import { readdirSync, readFileSync } from 'node:fs';
import { dirname, join, relative, resolve } from 'node:path';
import test from 'node:test';

const SRC_ROOT = resolve('src');
const ALLOWED_LAYERS = new Set(['domain', 'client', 'shell', 'prefs']);
const ALLOWED_DEPS: Record<string, Set<string>> = {
    domain: new Set(),
    client: new Set(['domain']),
    shell: new Set(['client', 'domain']),
    prefs: new Set(['client', 'domain']),
};

function walkTs(dir: string): string[] {
    const out: string[] = [];
    for (const entry of readdirSync(dir, { withFileTypes: true })) {
        const full = join(dir, entry.name);
        if (entry.isDirectory()) out.push(...walkTs(full));
        else if (entry.name.endsWith('.ts')) out.push(full);
    }
    return out.sort();
}

function findCycles(graph: Map<string, Set<string>>): string[][] {
    const color = new Map<string, number>();
    const cycles: string[][] = [];

    const dfs = (node: string, stack: string[]): void => {
        color.set(node, 1);
        for (const next of [...(graph.get(node) ?? [])].sort()) {
            const state = color.get(next) ?? 0;
            if (state === 1) cycles.push([...stack.slice(stack.indexOf(next)), next]);
            else if (state === 0) dfs(next, [...stack, next]);
        }
        color.set(node, 2);
    };

    for (const node of [...graph.keys()].sort()) {
        if ((color.get(node) ?? 0) === 0) dfs(node, [node]);
    }
    return cycles;
}

function buildGraphs(): { pkgGraph: Map<string, Set<string>>; fileGraph: Map<string, Set<string>> } {
    const pkgGraph = new Map<string, Set<string>>();
    const fileGraph = new Map<string, Set<string>>();
    for (const file of walkTs(SRC_ROOT)) {
        const rel = relative(SRC_ROOT, file);
        const pkg = rel.includes('/') ? rel.split('/')[0] : rel;
        if (!pkgGraph.has(pkg)) pkgGraph.set(pkg, new Set());
        if (!fileGraph.has(rel)) fileGraph.set(rel, new Set());
        const source = readFileSync(file, 'utf8');
        for (const match of source.matchAll(/(?:from\s+|import\s*\(\s*)['"](\.[^'"]+)['"]/g)) {
            const target = relative(SRC_ROOT, resolve(dirname(file), match[1].replace(/\.js$/, '.ts')));
            const targetPkg = target.includes('/') ? target.split('/')[0] : target;
            if (target !== rel) fileGraph.get(rel)!.add(target);
            if (targetPkg !== pkg) pkgGraph.get(pkg)!.add(targetPkg);
        }
    }
    return { pkgGraph, fileGraph };
}

test('src/ has zero loose root files and zero TypeScript import cycles', () => {
    const rootEntries = readdirSync(SRC_ROOT, { withFileTypes: true });
    for (const entry of rootEntries) {
        assert.ok(entry.isDirectory(), `loose file in src/ root: ${entry.name}`);
        assert.ok(ALLOWED_LAYERS.has(entry.name), `unexpected top-level layer in src/: ${entry.name}`);
    }
    const { pkgGraph, fileGraph } = buildGraphs();
    assert.deepEqual(findCycles(pkgGraph), []);
    assert.deepEqual(findCycles(fileGraph), []);
});

test('src/ enforces the strict 4-layer DAG: { shell, prefs } -> client -> domain', () => {
    const { pkgGraph } = buildGraphs();
    for (const [layer, deps] of pkgGraph) {
        const allowed = ALLOWED_DEPS[layer];
        assert.ok(allowed, `unknown layer ${layer}`);
        for (const dep of deps) {
            assert.ok(allowed.has(dep), `forbidden dependency: src/${layer}/ -> src/${dep}/`);
        }
    }

    for (const file of walkTs(join(SRC_ROOT, 'domain'))) {
        const rel = relative(SRC_ROOT, file);
        const source = readFileSync(file, 'utf8');
        assert.doesNotMatch(source, /from\s+['"](gi|resource):\/\//, `${rel} must remain pure (zero gi:// imports)`);
    }

    for (const file of walkTs(join(SRC_ROOT, 'client'))) {
        const rel = relative(SRC_ROOT, file);
        const source = readFileSync(file, 'utf8');
        assert.doesNotMatch(
            source,
            /from\s+['"](gi:\/\/(St|Clutter|Meta|Shell|Gtk|Adw)\b|resource:\/\/)/,
            `${rel} must not depend on GNOME Shell or GTK4/Adwaita UI toolkits`,
        );
    }

    for (const file of walkTs(join(SRC_ROOT, 'prefs'))) {
        const rel = relative(SRC_ROOT, file);
        const source = readFileSync(file, 'utf8');
        assert.doesNotMatch(
            source,
            /from\s+['"]gi:\/\/(St|Clutter|Meta|Shell)\b/,
            `${rel} must not depend on GNOME Shell compositor bindings`,
        );
    }
});

test('every src/ TypeScript module has a standard doc header with SPDX license and ChatPopup uses inverted PopupDelegate', () => {
    for (const file of walkTs(SRC_ROOT)) {
        const rel = relative(SRC_ROOT, file);
        const source = readFileSync(file, 'utf8');
        assert.ok(source.trimStart().startsWith('/**'), `${rel} must start with a JSDoc module header`);
        assert.ok(source.slice(0, 1500).includes('SPDX-License-Identifier: GPL-3.0-only'),
            `${rel} must declare SPDX-License-Identifier: GPL-3.0-only`);
    }
    const popupSource = readFileSync(join(SRC_ROOT, 'shell/views/popup/chatPopup.ts'), 'utf8');
    assert.match(popupSource, /bindDelegate\(delegate:\s*PopupDelegate\)/);
    assert.doesNotMatch(popupSource, /implements\s+PopupDelegate/);
});
