import { build } from 'esbuild';

const isDev = process.argv.includes('--dev');

const common = {
    bundle: true,
    format: 'esm',
    platform: 'neutral',
    target: 'es2023',
    external: [
        'gi://*',
        'cairo', // GJS's own module, like gi://
        'resource://*',
    ],
    define: {
        '__DEV__': String(isDev),
    },
    // Keep production output human-readable and diffable (GNOME Extensions review guidelines, EGO-101);
    // __DEV__ dead-code elimination still strips all dev hooks in production builds.
    minify: false,
    sourcemap: isDev ? 'inline' : false,
};

// Build extension.js
await build({
    ...common,
    entryPoints: ['src/shell/extension.ts'],
    outfile: 'dist/extension.js',
});

// Build prefs.js
await build({
    ...common,
    entryPoints: ['src/prefs/prefs.ts'],
    outfile: 'dist/prefs.js',
});

// The drop window (decision 0027): standalone GJS helper process started by the extension.
await build({
    ...common,
    entryPoints: ['src/shell/dropWindow.ts'],
    outfile: 'dist/dropWindow.js',
    banner: { js: '#!/usr/bin/env -S gjs -m' },
});

const mode = isDev ? 'dev' : 'prod';
console.log(`Build complete (${mode}).`);
